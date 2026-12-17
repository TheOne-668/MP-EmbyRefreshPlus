"""EmbyRefreshPlus：整理完成后精准通知 Emby 重扫对应目录，不做全库扫描。"""
from __future__ import annotations

import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.application.mediaserver import MediaServerHelper, get_mediaserver_configs
from app.core.event import Event, eventmanager
from app.log import logger
from app.modules.emby.emby import Emby
from app.plugins import _PluginBase
from app.schemas import TransferInfo
from app.schemas.types import EventType, MessageType
from app.sdk.network import RequestUtils


class EmbyRefreshPlus(_PluginBase):
    """监听整理完成事件，只让 Emby 重扫真正发生变化的那一个目录。"""

    plugin_name = "Emby精准刷新增强"
    plugin_desc = (
        "整理完成后通知 Emby 重扫对应目录：优先用配置的路径映射，"
        "其次按媒体身份取条目自身路径，都不依赖全库扫描。"
    )
    plugin_icon = "embyrefreshplus.png"
    plugin_version = "1.7.1"
    plugin_author = "TheOne-668"
    author_url = "https://github.com/TheOne-668"
    plugin_config_prefix = "embyrefreshplus_"
    plugin_order = 15
    auth_level = 1

    # 最近事件保留条数：页面只展示这些，够判断近期链路是否正常
    _RECENT_LIMIT = 20
    # 手动刷新命令对应的动作标识
    _ACTION_REFRESH = "emby_refresh_now"
    # 最近事件在插件数据里的键名
    _RECENT_KEY = "recent_events_v1"
    # 最近处理过的刷新请求：持久化保存，插件重载后可继续重放
    _LAST_KEY = "last_requests_v1"
    _LAST_LIMIT = 20
    # 失败重试 / 回查队列：持久化保存，插件重载或 MP 重启后继续
    _RETRY_KEY = "retry_queue_v1"
    _RETRY_LIMIT = 50
    # 失败退避：第 1/2/3 次重试分别等 1/5/15 分钟，之后记异常不再重试
    _RETRY_DELAYS = (60, 300, 900)
    # 防抖最长等待：持续批量整理时最迟这么久必须刷一次，不无限往后推
    _MAX_DELAY = 60
    # 通知成功后隔多久回查条目是否真的建出来
    _VERIFY_DELAY = 90

    def __init__(self) -> None:
        """初始化运行状态与内部缓存。"""
        super().__init__()
        self._enabled = False
        self._delay = 10
        self._max_delay = self._MAX_DELAY
        self._verify_delay = self._VERIFY_DELAY
        self._servers: list[str] = []
        self._ignored_paths = ["/media-115-CD2", "/media-115-strm"]
        self._path_mappings: list[tuple[str, str]] = []
        self._pending: dict[str, dict[str, dict[str, Any]]] = {}
        self._timers: dict[str, threading.Timer] = {}
        self._timer_tokens: dict[str, int] = {}
        self._last_requests: dict[str, dict[str, Any]] = {}
        self._pending_since: dict[str, float] = {}
        self._retry_queue: list[dict[str, Any]] = []
        self._retry_timer: Optional[threading.Timer] = None
        self._lock = threading.RLock()
        self._generation = 0

    def init_plugin(self, config: Optional[dict] = None) -> None:
        """读取配置并复位运行状态。

        :param config: 插件配置；为空时按全部默认值处理
        """
        self.stop_service()
        config = config or {}
        self._enabled = bool(config.get("enabled", False))
        try:
            self._delay = max(0, min(300, int(config.get("delay", 10))))
        except (TypeError, ValueError):
            self._delay = 10
        try:
            self._max_delay = max(self._delay, min(600, int(config.get("max_delay", self._MAX_DELAY))))
        except (TypeError, ValueError):
            self._max_delay = self._MAX_DELAY
        try:
            self._verify_delay = max(10, min(1800, int(config.get("verify_delay", self._VERIFY_DELAY))))
        except (TypeError, ValueError):
            self._verify_delay = self._VERIFY_DELAY
        self._servers = list(config.get("mediaservers") or [])
        paths = config.get("ignore_paths", ["/media-115-CD2", "/media-115-strm"])
        if isinstance(paths, str):
            paths = paths.splitlines()
        self._ignored_paths = [str(p).strip().rstrip("/") for p in paths if str(p).strip()]
        self._path_mappings = self._parse_mappings(config.get("path_mappings"))
        # 恢复上次处理过的刷新请求：插件重载后按钮仍能重放，而不是直接报「没有可刷新的路径」
        saved_requests = self.get_data(self._LAST_KEY) or {}
        if isinstance(saved_requests, dict):
            self._last_requests = {str(key): dict(value)
                                   for key, value in saved_requests.items()
                                   if isinstance(value, dict)}
        # 恢复失败重试 / 回查队列：上次没刷成或没回查完的，这次继续
        saved_queue = self.get_data(self._RETRY_KEY) or []
        if isinstance(saved_queue, list):
            self._retry_queue = [dict(item) for item in saved_queue
                                 if isinstance(item, dict) and item.get("server")]
        if self._enabled and self._retry_queue:
            self._schedule_retry_timer()
        # 表单上的「立即刷新 Emby」按钮只借表单这一侧执行，配置里的这些字段不参与运行逻辑；
        # refresh_now 为兜底：按钮不可用时勾选保存也会触发一次刷新，执行后自动复位。
        if config.get("refresh_now"):
            self._schedule_manual_refresh()

    def get_state(self) -> bool:
        """返回插件是否启用。

        :return: 启用时为 True
        """
        return self._enabled

    @staticmethod
    def get_command() -> list[dict[str, Any]]:
        """注册手动刷新命令，可在网页命令面板或聊天里一键触发。

        :return: 命令声明列表
        """
        return [{
            "cmd": "/embyrefresh",
            "event": EventType.PluginAction,
            "desc": "立即通知 Emby 重扫（可带路径参数）",
            "category": "管理",
            "data": {"action": EmbyRefreshPlus._ACTION_REFRESH},
        }]

    def get_api(self) -> list[dict[str, Any]]:
        """暴露状态与手动刷新接口，供页面或脚本调用。

        :return: 接口声明列表
        """
        return [
            {
                "path": "/status",
                "endpoint": self._api_status,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "刷新状态",
                "description": "返回插件开关、服务器、路径映射与最近事件",
            },
            {
                "path": "/refresh",
                "endpoint": self._api_refresh,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "手动刷新",
                "description": "立即通知 Emby 重扫；可传 path 指定目录，省略则重放最近一次整理",
            },
        ]

    def _api_status(self) -> dict[str, Any]:
        """返回插件运行状态摘要。

        :return: 含开关、服务器、映射与最近事件的字典
        """
        return {
            "success": True,
            "enabled": self._enabled,
            "delay": self._delay,
            "servers": list(self._servers),
            "mappings": [f"{source} => {target}" for source, target in self._path_mappings],
            "pending": sum(len(items) for items in self._pending.values()),
            "retry_queue": len(self._retry_queue),
            "recent": self._recent_events(limit=self._RECENT_LIMIT),
        }

    def _api_refresh(self, path: str = "") -> dict[str, Any]:
        """立即执行一次刷新通知。

        :param path: 可选，指定要重扫的目录；省略时重放最近一次整理事件
        :return: 执行结果与逐条明细
        """
        results = self._manual_refresh(path)
        return {"success": any(item.get("ok") for item in results) or bool(results),
                "results": results}

    def get_page(self) -> Optional[list[dict]]:
        """返回插件详情页：运行状态 + 最近事件 + 手动刷新方式。

        :return: Vuetify JSON 页面内容
        """
        recent = self._recent_events(limit=self._RECENT_LIMIT)
        ok_count = sum(1 for item in recent if item.get("ok"))
        mapping_lines = [f"{source} => {target}" for source, target in self._path_mappings]
        status_items = [
            ("插件开关", "已启用" if self._enabled else "已停用"),
            ("Emby 服务器", "、".join(self._servers) or "未选择"),
            ("刷新延迟", f"{self._delay} 秒（最长等待 {self._max_delay} 秒）"),
            ("重试/回查队列", f"{len(self._retry_queue)} 条"),
            ("忽略路径", "、".join(self._ignored_paths) or "未设置"),
            ("路径映射", "；".join(mapping_lines) or "未配置（按媒体身份定位）"),
            ("最近事件", f"{len(recent)} 条，成功 {ok_count} 条"),
        ]
        list_items = [
            {
                "component": "VListItem",
                "props": {"title": name, "subtitle": value},
            }
            for name, value in status_items
        ]
        event_items = []
        for item in recent:
            detail = item.get("detail") or ""
            title = item.get("path") or ""
            subtitle = (
                f"{item.get('at') or ''} · {item.get('method') or ''}"
                f" · {'成功' if item.get('ok') else '未执行'}"
                + (f" · {detail}" if detail else "")
            )
            event_items.append({
                "component": "VListItem",
                "props": {"title": title, "subtitle": subtitle},
            })
        if not event_items:
            event_items = [{
                "component": "VListItem",
                "props": {"title": "暂无事件", "subtitle": "整理完成后这里会显示命中方式与结果"},
            }]
        return [
            {
                "component": "VCard",
                "props": {"variant": "tonal", "class": "mb-4"},
                "content": [
                    {"component": "VCardTitle", "text": "运行状态"},
                    {"component": "VCardText", "content": [
                        {"component": "VList", "props": {"density": "compact"},
                         "content": list_items},
                    ]},
                ],
            },
            {
                "component": "VCard",
                "props": {"variant": "outlined", "class": "mb-4"},
                "content": [
                    {"component": "VCardTitle", "text": "最近事件"},
                    {"component": "VCardText", "content": [
                        {"component": "VList", "props": {"density": "compact"},
                         "content": event_items},
                    ]},
                ],
            },
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "title": "手动刷新",
                    "text": (
                        "打开「设置」页，点「立即刷新 Emby」按钮即可马上通知重扫；"
                        "也可以在聊天里发送 /embyrefresh，带参数时只刷新指定目录，例如 /embyrefresh "
                        "/downloads/影视中心（已整理）/07-国漫/斗破苍穹 (2017) {tmdb=79481}/Season 05"
                    ),
                },
            },
        ]

    def get_form(self) -> tuple[list[dict], dict[str, Any]]:
        """返回配置表单与默认配置。

        :return: (表单结构, 默认配置)
        """
        configs = get_mediaserver_configs()
        embys = [
            {"title": config.name, "value": config.name}
            for config in configs
            if config.name and config.type == "emby"
        ]
        fields = [
            {"component": "VSwitch", "props": {
                "model": "enabled", "label": "启用插件",
            }},
            {"component": "VSelect", "props": {
                "model": "mediaservers", "label": "Emby 媒体服务器",
                "items": embys, "multiple": True, "chips": True, "clearable": True,
            }},
            {"component": "VTextField", "props": {
                "model": "delay", "label": "刷新延迟（秒）", "type": "number",
            }},
            {"component": "VTextField", "props": {
                "model": "max_delay", "label": "防抖最长等待（秒）", "type": "number",
                "hint": "持续批量整理时最迟等这么久就先刷一次，不无限往后推。",
                "persistentHint": True,
            }},
            {"component": "VTextField", "props": {
                "model": "verify_delay", "label": "入库回查延迟（秒）", "type": "number",
                "hint": "通知 Emby 后隔这么久回查条目是否真的建出来；没建出来自动重试，失败按 1/5/15 分钟退避。",
                "persistentHint": True,
            }},
            {"component": "VTextarea", "props": {
                "model": "ignore_paths", "label": "忽略路径（每行一个）", "rows": 3,
                "autoGrow": True,
            }},
            {"component": "VTextarea", "props": {
                "model": "path_mappings",
                "label": "路径映射（每行一条：MP 路径 => Emby 路径）",
                "rows": 4, "autoGrow": True,
                "hint": "MP 与 Emby 看到的目录名不一致时使用，例如 "
                        "/downloads/影视中心（已整理） => /media。"
                        "命中后直接通知 Emby 重扫映射后的目录；未配置或未命中时按媒体身份定位。",
                "persistentHint": True,
            }},
            {"component": "VSwitch", "props": {
                "model": "refresh_now",
                "label": "保存后立即刷新一次（自动复位）",
                "hint": "浏览器直连按钮受限时用这个：勾选后点保存即触发一次刷新，随后自动复位。",
                "persistentHint": True,
            }},
            {"component": "VTextField", "props": {
                "model": "refresh_path",
                "label": "要刷新的路径（可留空）",
                "hint": "填 MP 侧路径，例如 "
                        "/downloads/影视中心（已整理）/07-国漫/斗破苍穹 (2017) {tmdb=79481}/Season 05；"
                        "留空则刷新排队中或最近一次的整理路径。",
                "persistentHint": True, "clearable": True,
            }},
            {"component": "VTextField", "props": {
                "model": "refresh_result", "label": "刷新结果", "readonly": True,
                "variant": "solo-filled", "density": "compact",
                "hint": "点上方按钮后在这里显示每一条通知的结果。",
                "persistentHint": True,
            }},
        ]
        # 「立即刷新 Emby」按钮：Vuetify JSON 表单没有统一的插件接口调用通道，
        # 这里用同源 fetch 调插件自己的 /refresh 接口，令牌按 cookie 与 localStorage
        # 的常见键名兜底读取；取不到令牌时仍会尝试，失败结果会写在 refresh_result 里。
        refresh_js = (
            "(function(){"
            "var t='';"
            # 前端把登录态放在 pinia 的 auth store 里并持久化到 localStorage，
            # 常见形态是 {"token":"..."}，因此先按 JSON 取 token，再退回裸值。
            "function tokenOf(v){if(!v)return '';try{var o=JSON.parse(v);"
            "var k=o&&(o.token||(o.state&&o.state.token));"
            "if(k)return String(k);}catch(e){}return '';}"
            "try{['auth','persist:auth','user','setting'].forEach(function(k){"
            "if(!t){t=tokenOf(window.localStorage.getItem(k));}});}catch(e){}"
            "try{var m=document.cookie.match(/(?:^|; )(?:token|jwt_token|access_token)=([^;]+)/);"
            "if(!t&&m){t=decodeURIComponent(m[1]);}}catch(e){}"
            "if(!t){try{['token','jwt_token','access_token'].forEach(function(k){"
            "var v=window.localStorage.getItem(k);"
            "if(!t&&v){t=tokenOf(v)||String(v).replace(/^\"|\"$/g,'');}});}catch(e){}}"
            # 兜底：扫一遍 localStorage，找带 token 字段的 JSON（持久化 store 名可能不同）
            "if(!t){try{for(var i=0;i<window.localStorage.length;i++){"
            "var k2=window.localStorage.key(i);"
            "var x=tokenOf(window.localStorage.getItem(k2));"
            "if(x){t=x;break;}}}catch(e){}}"
            "try{refresh_result='正在通知 Emby…';}catch(e){}"
            "var p='';try{p=(refresh_path||'').trim();}catch(e){}"
            "var u='/api/v1/plugin/EmbyRefreshPlus/refresh'"
            "+(p?('?path='+encodeURIComponent(p)):'');"
            "var h={'Content-Type':'application/json'};"
            "if(t){h.Authorization='Bearer '+t;}"
            "fetch(u,{method:'POST',headers:h,credentials:'include'})"
            ".then(function(r){return r.text().then(function(x){return {code:r.status,body:x};});})"
            ".then(function(o){var s='HTTP '+o.code;"
            "if(o.code===401){s='HTTP 401 · 未取到登录令牌，请改用下方「保存后立即刷新一次」开关';}"
            "else{try{var d=JSON.parse(o.body);"
            "if(d&&d.results){s=d.results.map(function(x){"
            "return (x.method||'')+' · '+(x.ok?'成功':'未执行')"
            "+(x.detail?(' · '+x.detail):'');}).join(' / ')||'没有可刷新的路径';}}catch(e){}}"
            "try{refresh_result=s;}catch(e){alert(s);}})"
            ".catch(function(e){try{refresh_result='刷新失败：'+e;}"
            "catch(x){alert('刷新失败：'+e);}});"
            "})()"
        )
        content = []
        for field in fields:
            content.append({
                "component": "VRow",
                "props": {"class": "mb-3", "dense": True},
                "content": [{
                    "component": "VCol",
                    "props": {"cols": 12},
                    "content": [field],
                }],
            })
        content.append({
            "component": "VRow",
            "props": {"class": "mb-2", "dense": True},
            "content": [{
                "component": "VCol",
                "props": {"cols": 12},
                "content": [
                    {
                        "component": "VBtn",
                        "props": {
                            "color": "primary", "variant": "flat",
                            "prependIcon": "mdi-refresh", "onClick": refresh_js,
                        },
                        "text": "立即刷新 Emby",
                    },
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "info", "variant": "tonal", "density": "compact",
                            "class": "mt-3",
                            "text": "点按钮会立即通知 Emby 重扫当前排队或最近一次整理的目录；"
                                    "也可以在聊天里发送 /embyrefresh。",
                        },
                    },
                ],
            }],
        })
        return [{"component": "VForm", "content": content}], {
            "enabled": False,
            "delay": 10,
            "max_delay": 60,
            "verify_delay": 90,
            "mediaservers": [],
            "ignore_paths": ["/media-115-CD2", "/media-115-strm"],
            "path_mappings": "",
            "refresh_now": False,
            "refresh_path": "",
            "refresh_result": "",
        }

    def _schedule_manual_refresh(self) -> None:
        """延迟执行一次手动刷新，并把「保存后立即刷新」开关复位。

        配置保存时插件刚完成初始化，媒体服务器配置可能还没就绪，
        因此用短延迟在后台线程里执行；执行后写回 refresh_now=False，
        避免下次重载重复触发。
        """

        def run() -> None:
            """后台执行一次刷新并复位开关。"""
            try:
                results = self._manual_refresh("")
                succeeded = sum(1 for item in results if item.get("ok"))
                logger.info(f"[EmbyRefreshPlus] 保存触发手动刷新：{succeeded}/{len(results)} 条成功")
            except Exception as err:  # noqa: BLE001 - 手动刷新失败不得影响插件加载
                logger.warning(f"[EmbyRefreshPlus] 保存触发手动刷新失败：{err}")
                return
            try:
                current = dict(self.get_config() or {})
                if current.get("refresh_now"):
                    current["refresh_now"] = False
                    self.update_config(current)
            except Exception as err:  # noqa: BLE001 - 复位失败只记日志
                logger.warning(f"[EmbyRefreshPlus] 复位刷新开关失败：{err}")

        timer = threading.Timer(1.0, run)
        timer.daemon = True
        timer.start()

    @staticmethod
    def _parse_mappings(raw: Any) -> list[tuple[str, str]]:
        """解析路径映射配置：每行 ``MP 路径 => Emby 路径``。

        支持 ``=>``、``->``、``=``、``:`` 四种分隔符；``#`` 开头的行与空行忽略。
        源路径按最长前缀优先匹配，避免短路径抢占。

        :param raw: 配置原文（多行字符串或已拆好的列表）
        :return: [(源路径, 目标路径)]，按源路径长度降序
        """
        lines: list[str] = []
        if isinstance(raw, str):
            lines = raw.splitlines()
        elif isinstance(raw, (list, tuple)):
            lines = [str(item) for item in raw]
        mappings: list[tuple[str, str]] = []
        for line in lines:
            text = str(line).strip()
            if not text or text.startswith("#"):
                continue
            for sep in ("=>", "->", "=", ":"):
                if sep in text:
                    source, _, target = text.partition(sep)
                    break
            else:
                continue
            source = source.strip().rstrip("/")
            target = target.strip().rstrip("/")
            if source and target and Path(source).is_absolute() and Path(target).is_absolute():
                mappings.append((source, target))
        return sorted(mappings, key=lambda item: len(item[0]), reverse=True)

    def _map_path(self, path: str) -> str:
        """把 MP 侧路径换成 Emby 侧可见路径。

        :param path: 整理后的目标路径（MP 视角）
        :return: 映射后的 Emby 路径；没有可用映射时为空字符串
        """
        candidate = Path(str(path)).as_posix().rstrip("/")
        for source, target in self._path_mappings:
            if candidate == source:
                return target
            if candidate.startswith(source + "/"):
                return target + candidate[len(source):]
        return ""

    def _is_ignored(self, path: str) -> bool:
        """判断路径是否在忽略列表中。

        :param path: 待判断路径
        :return: 命中忽略规则时为 True
        """
        candidate = Path(path).as_posix().rstrip("/")
        return any(candidate == prefix or candidate.startswith(prefix + "/")
                   for prefix in self._ignored_paths)

    @staticmethod
    def _read(source: Any, key: str) -> Any:
        """读取事件对象字段，兼容字典与对象两种形态。

        :param source: 事件里的 meta / mediainfo 等对象
        :param key: 字段名
        :return: 字段值；不存在时返回 None
        """
        if source is None:
            return None
        if isinstance(source, dict):
            return source.get(key)
        return getattr(source, key, None)

    @staticmethod
    def _plain(value: Any) -> str:
        """把枚举或普通值转成可比较的文本。

        :param value: 原始值
        :return: 文本结果；空值返回空字符串
        """
        if value is None:
            return ""
        return str(getattr(value, "value", value))

    @eventmanager.register(EventType.TransferComplete)
    def on_transfer_complete(self, event: Event) -> None:
        """收集整理完成事件，延迟后统一通知 Emby。

        :param event: 整理完成事件
        """
        if not self._enabled or not self._servers:
            return
        data = event.event_data or {}
        transfer: TransferInfo | dict | None = data.get("transferinfo")
        if not transfer:
            return
        target = (transfer.get("target_diritem") if isinstance(transfer, dict)
                  else transfer.target_diritem)
        path = target.get("path") if isinstance(target, dict) else getattr(target, "path", None)
        if not path:
            return
        path = Path(str(path)).as_posix()
        meta = data.get("meta")
        mediainfo = data.get("mediainfo")
        request = {
            "path": path,
            "emby_path": self._map_path(path),
            "title": (self._plain(self._read(meta, "title"))
                      or self._plain(self._read(mediainfo, "title"))).strip(),
            "year": self._plain(self._read(meta, "year")
                                or self._read(mediainfo, "year")).strip(),
            "type": (self._plain(self._read(meta, "type"))
                     or self._plain(self._read(mediainfo, "type"))).strip(),
            "media_source": self._plain(self._read(meta, "media_source")
                                        or self._read(mediainfo, "media_source")).strip(),
            "media_id": self._plain(self._read(meta, "media_id")
                                    or self._read(mediainfo, "media_id")).strip(),
        }
        logger.info(
            f"[EmbyRefreshPlus] 收到整理事件；路径：{path}；"
            f"身份：{request['title'] or '未知'}（{request['year'] or '—'}，"
            f"{request['type'] or '未知类型'}）"
            + (f"；映射为：{request['emby_path']}" if request["emby_path"] else ""))
        if self._is_ignored(path):
            logger.info(f"[EmbyRefreshPlus] 判断：忽略路径，跳过刷新：{path}")
            self._record_event(request, "忽略路径", False, "命中忽略列表")
            return
        with self._lock:
            for name in self._servers:
                if name not in self._pending_since:
                    self._pending_since[name] = time.monotonic()
                self._pending.setdefault(name, {})[path] = request
                old = self._timers.get(name)
                if old:
                    old.cancel()
                token = self._timer_tokens.get(name, 0) + 1
                self._timer_tokens[name] = token
                elapsed = time.monotonic() - self._pending_since[name]
                wait = self._debounce_wait(self._delay, elapsed, self._max_delay)
                timer = threading.Timer(wait, self._flush,
                                        args=(name, self._generation, token))
                timer.daemon = True
                self._timers[name] = timer
                timer.start()

    @eventmanager.register(EventType.PluginAction)
    def on_plugin_action(self, event: Event) -> None:
        """处理手动刷新命令。

        :param event: 插件动作事件，data.action 为手动刷新标识
        """
        data = event.event_data or {}
        if str(data.get("action") or "") != self._ACTION_REFRESH:
            return
        # 命令参数由宿放在 arg_str 中下发，例如 /embyrefresh <路径>
        arg = str(data.get("arg_str") or data.get("arg") or "").strip()
        results = self._manual_refresh(arg)
        succeeded = [item for item in results if item.get("ok")]
        if results:
            title = "Emby 手动刷新"
            lines = [f"{item.get('method')} · {'成功' if item.get('ok') else '未执行'}"
                     f" · {item.get('detail') or ''}".strip() for item in results]
            text = "\n".join(lines)
        else:
            title = "Emby 手动刷新"
            text = "没有可刷新的路径：队列为空，也没有可重放的最近整理事件。"
        logger.info(f"[EmbyRefreshPlus] 手动刷新：{len(succeeded)}/{len(results)} 条成功")
        self.post_message(mtype=MessageType.Plugin, title=title, text=text)

    def _manual_refresh(self, path: str = "") -> list[dict[str, Any]]:
        """立即执行一次刷新，供命令与接口复用。

        :param path: 可选，指定要重扫的目录；省略时优先用排队请求，其次重放最近一次
        :return: 逐条执行结果
        """
        requests: list[dict[str, Any]] = []
        if path:
            candidate = Path(str(path)).as_posix()
            requests.append({
                "path": candidate,
                "emby_path": self._map_path(candidate),
                "title": "", "year": "", "type": "",
                "media_source": "", "media_id": "",
            })
        else:
            with self._lock:
                for items in self._pending.values():
                    requests.extend(items.values())
                self._pending.clear()
                self._pending_since.clear()
                for timer in self._timers.values():
                    timer.cancel()
                self._timers.clear()
                self._timer_tokens.clear()
            if not requests:
                requests = [dict(item) for item in self._last_requests.values()]
        if not requests or not self._servers:
            return []
        results: list[dict[str, Any]] = []
        for server_name in self._servers:
            results.extend(self._process_requests(server_name, requests))
        return results

    def _flush(self, server_name: str, generation: int, token: int) -> None:
        """定时器回调：把排队路径统一通知 Emby。

        :param server_name: Emby 服务器名
        :param generation: 插件代次，重载后旧定时器自动失效
        :param token: 本次定时器令牌
        """
        with self._lock:
            if (generation != self._generation or not self._enabled
                    or token != self._timer_tokens.get(server_name)):
                return
            pending = self._pending.pop(server_name, {}) or {}
            self._pending_since.pop(server_name, None)
            self._timers.pop(server_name, None)
        requests = sorted(pending.values(), key=lambda item: str(item.get("path") or ""))
        self._process_requests(server_name, requests)

    def _process_requests(self, server_name: str,
                          requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """按「路径映射 → 媒体身份 → 条目刷新」的顺序通知 Emby。

        :param server_name: Emby 服务器名
        :param requests: 待处理的刷新请求
        :return: 逐条执行结果
        """
        if not requests:
            return []
        service = MediaServerHelper().get_services(
            type_filter="emby", name_filters=[server_name]).get(server_name)
        if not service or not isinstance(service.instance, Emby):
            logger.error(f"[EmbyRefreshPlus] 执行刷新：失败；无法取得 Emby 实例：{server_name}")
            for request in requests:
                self._record_event(request, "失败", False, f"无法取得 Emby 实例：{server_name}")
                self._enqueue_retry(server_name, request, "无法取得 Emby 实例")
            return [{"path": item.get("path"), "ok": False, "method": "失败",
                     "detail": f"无法取得 Emby 实例：{server_name}"} for item in requests]
        emby = service.instance
        folders = getattr(emby, "folders", []) or []
        results: list[dict[str, Any]] = []
        # 同一部剧可能同时存在于 CD2 库与 strm 库：按通知路径合并，每个目录只扫一次
        scan_targets: dict[str, dict[str, Any]] = {}
        for request in requests:
            path = str(request.get("path") or "")
            mapped = str(request.get("emby_path") or "")
            # 配了映射就先用映射后的目录：Emby 还没建条目时也能靠扫目录发现新文件
            if mapped and self._notify_media_updated(emby, mapped):
                detail = f"映射目录 {mapped}"
                logger.info(
                    f"[EmbyRefreshPlus] 执行重扫：成功；服务器：{server_name}；"
                    f"方式：路径映射；Emby 目录：{mapped}")
                self._record_event(request, "路径映射", True, detail)
                results.append({"path": path, "ok": True, "method": "路径映射", "detail": detail})
                self._schedule_verify(server_name, request)
                continue
            if mapped:
                logger.warning(
                    f"[EmbyRefreshPlus] 映射目录未被 Emby 接受，改用媒体身份定位：{mapped}")
            targets, source = self._resolve_targets(emby, request, folders)
            if not targets:
                logger.warning(
                    f"[EmbyRefreshPlus] 判断：未匹配到媒体库；路径：{path}；"
                    f"身份：{request.get('title') or '未知'}；不执行全库扫描")
                self._record_event(request, "未匹配", False, "Emby 中找不到对应条目或媒体库")
                results.append({"path": path, "ok": False, "method": "未匹配",
                                "detail": "Emby 中找不到对应条目或媒体库"})
                self._enqueue_retry(server_name, request, "未匹配到条目")
                continue
            for target in targets:
                label = str(target.get("label") or "")
                logger.info(f"[EmbyRefreshPlus] 判断：{source}命中 {label}；路径：{path}")
                scan_path = str(target.get("path") or "")
                key = scan_path or f"item:{target.get('item_id') or ''}"
                bucket = scan_targets.setdefault(key, {
                    "label": label, "path": scan_path,
                    "item_id": str(target.get("item_id") or ""),
                    "sources": [], "source": source, "request": request,
                })
                bucket["sources"].append(path)
        for target in scan_targets.values():
            label = target["label"]
            sources = target["sources"]
            scan_path = target["path"]
            request = target["request"]
            if scan_path and self._notify_media_updated(emby, scan_path):
                logger.info(
                    f"[EmbyRefreshPlus] 执行重扫：成功；服务器：{server_name}；"
                    f"目标：{label}；Emby 目录：{scan_path}；合并路径数：{len(sources)}")
                detail = f"{label} · {scan_path}"
                self._record_event(request, target["source"], True, detail)
                results.append({"path": sources[0], "ok": True,
                                "method": target["source"], "detail": detail})
                self._schedule_verify(server_name, request)
                continue
            if scan_path:
                logger.warning(
                    f"[EmbyRefreshPlus] Media/Updated 未被接受，改用条目刷新：{scan_path}")
            ok = self._refresh_item(emby, target["item_id"]) if target["item_id"] else False
            logger.info(
                f"[EmbyRefreshPlus] 执行刷新：{'成功' if ok else '失败'}；服务器：{server_name}；"
                f"目标：{label}；合并路径数：{len(sources)}")
            self._record_event(request, "条目刷新", ok, label)
            results.append({"path": sources[0], "ok": ok, "method": "条目刷新", "detail": label})
            if ok:
                self._schedule_verify(server_name, request)
            else:
                self._enqueue_retry(server_name, request, "条目刷新失败")
        self._remember_requests(requests)
        return results

    def _remember_requests(self, requests: list[dict[str, Any]]) -> None:
        """记住最近处理过的刷新请求，供插件重载后重放。

        只保留最近 ``_LAST_LIMIT`` 条，超出时淘汰最旧的；
        记录写入插件数据，重载后由 init_plugin 恢复。

        :param requests: 本次处理过的刷新请求
        """
        if not requests:
            return
        with self._lock:
            for request in requests:
                key = str(request.get("path") or "")
                if not key:
                    continue
                clean = {k: v for k, v in request.items() if not k.startswith("_")}
                self._last_requests[key] = clean
            if len(self._last_requests) > self._LAST_LIMIT:
                keep = list(self._last_requests.keys())[-self._LAST_LIMIT:]
                self._last_requests = {key: self._last_requests[key] for key in keep}
            payload = dict(self._last_requests)
        try:
            self.save_data(self._LAST_KEY, payload)
        except Exception as err:  # noqa: BLE001 - 持久化失败不影响本次刷新
            logger.warning(f"[EmbyRefreshPlus] 保存最近刷新路径失败：{err}")

    def _resolve_targets(self, emby: Emby, request: dict,
                         folders: list[dict]) -> tuple[list[dict], str]:
        """按媒体身份、路径、分类依次定位要通知的 Emby 条目。

        身份优先：整理目标在 `/downloads/...`，Emby 看到的是 115 挂载或 strm 路径，
        两边目录不同，只按路径匹配通常命中不了；改用标题/年份（有 TMDB 时优先）
        可以一次命中同一部剧的所有副本。

        :param emby: Emby 模块实例
        :param request: 刷新请求
        :param folders: Emby 媒体文件夹列表
        :return: (目标列表[{'label', 'item_id', 'path'}], 命中方式)
        """
        identity = self._identity_targets(emby, request)
        if identity:
            return identity, "媒体身份"
        # 有映射时按 Emby 侧路径做前缀与分类匹配，否则仍用整理目标路径
        path = str(request.get("emby_path") or request.get("path") or "")
        match = self._match_library(path, folders)
        if match:
            library_name, matched_path, item_id = match
            return [{"label": f"{library_name}媒体库（{matched_path}）",
                     "item_id": item_id, "path": matched_path}], "路径"
        category = self._match_category(path, folders)
        if category:
            library_name, item_id, matched_path = category
            return [{"label": f"{library_name}媒体库",
                     "item_id": item_id, "path": ""}], "分类"
        return [], ""

    def _identity_targets(self, emby: Emby, request: dict) -> list[dict]:
        """用标题/年份/类型（有 TMDB 身份时优先）查询 Emby 条目。

        每个命中项都带 Emby 侧的库内路径，调用方据此通知 Emby 重扫该目录。

        :param emby: Emby 模块实例
        :param request: 刷新请求
        :return: 目标列表[{'label', 'item_id', 'path'}]
        """
        title = str(request.get("title") or "").strip()
        kind = str(request.get("type") or "")
        include = {"电视剧": "Series", "电影": "Movie"}.get(kind)
        if not title or not include or not emby._host or not emby._apikey:
            return []
        params = {
            "IncludeItemTypes": include,
            "Fields": "ProductionYear,ProviderIds,Path",
            "Recursive": "true",
            "SearchTerm": title,
            "Limit": 20,
            "IncludeSearchTypes": "false",
            "api_key": emby._apikey,
        }
        try:
            res = RequestUtils(timeout=15).get_res(f"{emby._host}emby/Items", params=params)
            items = (res.json() or {}).get("Items") if res else None
        except Exception as err:  # noqa: BLE001 - 查询失败时退回路径匹配
            logger.warning(f"[EmbyRefreshPlus] 媒体身份查询失败：{err}")
            return []
        source = str(request.get("media_source") or "")
        tmdb = str(request.get("media_id") or "") if source == "themoviedb" else ""
        year = str(request.get("year") or "")
        return self._match_identity_items(items or [], title, year, tmdb)

    @staticmethod
    def _match_identity_items(items: list, title: str, year: str, tmdb: str) -> list[dict]:
        """从 Emby 查询结果里挑出与媒体身份一致的条目。

        有 TMDB 身份时以它为准：标题可能被改名、年份也可能被改写，都不能用来排除；
        没有 TMDB 时按标题精确匹配，年份不一致（且条目有年份）则排除。

        :param items: Emby /Items 返回的条目列表
        :param title: 整理事件标题
        :param year: 整理事件年份
        :param tmdb: TMDB ID；为空时按标题/年份匹配
        :return: 目标列表[{'label', 'item_id', 'path'}]
        """
        targets: list[dict] = []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            provider = str((item.get("ProviderIds") or {}).get("Tmdb") or "")
            if tmdb:
                if provider != tmdb:
                    continue
            else:
                if str(item.get("Name") or "") != title:
                    continue
                if year and str(item.get("ProductionYear") or "") not in ("", year):
                    continue
            item_id = str(item.get("Id") or "")
            if item_id:
                year_text = str(item.get("ProductionYear") or year or "")
                targets.append({
                    "label": f"{title}（{year_text}，{item_id}）",
                    "item_id": item_id,
                    "path": str(item.get("Path") or "").rstrip("/"),
                })
        return targets

    @staticmethod
    def _debounce_wait(delay: float, elapsed: float, max_delay: float) -> float:
        """计算防抖还要等多久：静默 delay 秒或总等待达到 max_delay，先到为准。

        :param delay: 静默防抖秒数
        :param elapsed: 本批第一个事件距今秒数
        :param max_delay: 最长总等待秒数
        :return: 还需等待秒数（不为负）
        """
        return max(0.0, min(float(delay), float(max_delay) - float(elapsed)))

    @classmethod
    def _retry_delay(cls, attempt: int) -> Optional[int]:
        """第 attempt 次失败后隔多久重试；超出退避表返回 None（不再重试）。

        :param attempt: 已失败次数（从 0 起）
        :return: 等待秒数；None 表示放弃并记异常
        """
        if 0 <= attempt < len(cls._RETRY_DELAYS):
            return cls._RETRY_DELAYS[attempt]
        return None

    def _enqueue_retry(self, server_name: str, request: dict, reason: str) -> None:
        """把失败请求放进退避重试队列；重试次数用完则记异常事件。

        :param server_name: Emby 服务器名
        :param request: 刷新请求（_attempt 为已失败次数）
        :param reason: 本次失败原因
        """
        attempt = int(request.get("_attempt") or 0)
        wait = self._retry_delay(attempt)
        if wait is None:
            logger.warning(
                f"[EmbyRefreshPlus] 重试已用完，记异常：{request.get('path')}；原因：{reason}")
            self._record_event(request, "异常", False, f"重试用完：{reason}")
            return
        entry_request = dict(request)
        entry_request["_attempt"] = attempt + 1
        self._queue_entry(server_name, entry_request, "retry", time.time() + wait)
        logger.info(
            f"[EmbyRefreshPlus] 已排重试（第 {attempt + 1} 次，{wait} 秒后）："
            f"{request.get('path')}；原因：{reason}")

    def _schedule_verify(self, server_name: str, request: dict) -> None:
        """通知成功后排一次入库回查；没有媒体身份时跳过（无从查起）。

        :param server_name: Emby 服务器名
        :param request: 刷新请求
        """
        if not str(request.get("title") or "").strip() or not str(request.get("type") or ""):
            logger.info(f"[EmbyRefreshPlus] 无媒体身份，跳过入库回查：{request.get('path')}")
            return
        self._queue_entry(server_name, dict(request), "verify",
                          time.time() + self._verify_delay)

    def _queue_entry(self, server_name: str, request: dict, kind: str, due_at: float) -> None:
        """写入重试/回查队列并持久化，同服务器同路径同类型只保留最新一条。

        :param server_name: Emby 服务器名
        :param request: 刷新请求
        :param kind: retry 或 verify
        :param due_at: 到期时间（epoch 秒）
        """
        with self._lock:
            path = str(request.get("path") or "")
            self._retry_queue = [
                item for item in self._retry_queue
                if not (item.get("server") == server_name
                        and item.get("kind") == kind
                        and str((item.get("request") or {}).get("path") or "") == path)
            ]
            self._retry_queue.append({
                "server": server_name, "kind": kind,
                "due_at": float(due_at), "request": dict(request),
            })
            del self._retry_queue[:-self._RETRY_LIMIT]
            payload = list(self._retry_queue)
        try:
            self.save_data(self._RETRY_KEY, payload)
        except Exception as err:  # noqa: BLE001 - 持久化失败不影响本次刷新
            logger.warning(f"[EmbyRefreshPlus] 保存重试队列失败：{err}")
        self._schedule_retry_timer()

    def _schedule_retry_timer(self) -> None:
        """按队列里最近到期时间设定时器。"""
        with self._lock:
            if self._retry_timer:
                self._retry_timer.cancel()
                self._retry_timer = None
            if not self._retry_queue or not self._enabled:
                return
            due = min(float(item.get("due_at") or 0) for item in self._retry_queue)
            wait = max(1.0, due - time.time())
            timer = threading.Timer(wait, self._run_due_queue, args=(self._generation,))
            timer.daemon = True
            self._retry_timer = timer
            timer.start()

    def _run_due_queue(self, generation: int) -> None:
        """到期执行重试/回查队列。

        :param generation: 插件代次，重载后旧定时器自动失效
        """
        now = time.time()
        with self._lock:
            if generation != self._generation or not self._enabled:
                return
            due_items = [item for item in self._retry_queue
                         if float(item.get("due_at") or 0) <= now]
            self._retry_queue = [item for item in self._retry_queue
                                 if float(item.get("due_at") or 0) > now]
            payload = list(self._retry_queue)
        try:
            self.save_data(self._RETRY_KEY, payload)
        except Exception as err:  # noqa: BLE001
            logger.warning(f"[EmbyRefreshPlus] 保存重试队列失败：{err}")
        for item in due_items:
            server_name = str(item.get("server") or "")
            request = dict(item.get("request") or {})
            try:
                if item.get("kind") == "verify":
                    self._verify_request(server_name, request)
                else:
                    logger.info(f"[EmbyRefreshPlus] 执行重试：{request.get('path')}")
                    self._process_requests(server_name, [request])
            except Exception as err:  # noqa: BLE001 - 单条失败不影响队列其余条目
                logger.warning(f"[EmbyRefreshPlus] 队列条目执行失败：{err}")
                self._enqueue_retry(server_name, request, f"队列执行异常：{err}")
        self._schedule_retry_timer()

    def _verify_request(self, server_name: str, request: dict) -> None:
        """回查条目是否真的建出来；没建出来走退避重试。

        :param server_name: Emby 服务器名
        :param request: 刷新请求
        """
        service = MediaServerHelper().get_services(
            type_filter="emby", name_filters=[server_name]).get(server_name)
        if not service or not isinstance(service.instance, Emby):
            self._enqueue_retry(server_name, request, "回查时无法取得 Emby 实例")
            return
        targets = self._identity_targets(service.instance, request)
        if targets:
            labels = "、".join(str(t.get("label") or "") for t in targets)
            logger.info(f"[EmbyRefreshPlus] 入库回查确认：{labels}")
            self._record_event(request, "回查确认", True, labels)
            return
        logger.warning(
            f"[EmbyRefreshPlus] 入库回查未找到条目：{request.get('title')}；将重试通知")
        self._record_event(request, "回查未确认", False, "Emby 中仍无对应条目")
        self._enqueue_retry(server_name, request, "回查未找到条目")

    @staticmethod
    def _match_library(target_path: str, folders: list[dict]) -> Optional[tuple[str, str, str]]:
        """按路径前缀匹配 Emby 媒体库，取最深的那个目录。

        :param target_path: 待匹配路径
        :param folders: Emby 媒体文件夹列表
        :return: (库名, 匹配目录, item_id)；未命中时返回 None
        """
        target = Path(target_path)
        best: Optional[tuple[int, str, str, str]] = None
        for folder in folders:
            if not isinstance(folder, dict):
                continue
            for candidate in [folder, *(folder.get("SubFolders") or [])]:
                if (not isinstance(candidate, dict)
                        or not candidate.get("Path") or not candidate.get("Id")):
                    continue
                try:
                    base = Path(str(candidate["Path"]))
                    if target == base or target.is_relative_to(base):
                        depth = len(base.parts)
                        if best is None or depth > best[0]:
                            best = (depth,
                                    str(folder.get("Name") or candidate.get("Name") or "媒体库"),
                                    str(base), str(candidate["Id"]))
                except (OSError, ValueError):
                    continue
        return (best[1], best[2], best[3]) if best else None

    @staticmethod
    def _match_category(path: str, folders: list[dict]) -> Optional[tuple[str, str, str]]:
        """按路径里的分类目录名匹配媒体库，作为兜底。

        :param path: 待匹配路径
        :param folders: Emby 媒体文件夹列表
        :return: (库名, item_id, 原始路径)；未命中时返回 None
        """
        posix = Path(path).as_posix()
        parts = [part for part in Path(path).parts if part]
        for folder in folders:
            if not isinstance(folder, dict):
                continue
            name = str(folder.get("Name") or "").strip()
            folder_id = folder.get("Id")
            if len(name) < 2 or not folder_id:
                continue
            for part in parts:
                if name in part:
                    return name, str(folder_id), posix
        return None

    @staticmethod
    def _notify_media_updated(emby: Emby, path: str) -> Optional[bool]:
        """告知 Emby 某个目录有新增文件，触发该目录重扫。

        只让 Emby 重读这一个目录，不触发全库扫描。

        :param emby: Emby 模块实例
        :param path: Emby 可见的目录路径
        :return: True 已受理；False 端点明确拒绝；None 请求异常或不可用
        """
        if not emby._host or not emby._apikey or not path:
            return None
        try:
            response = RequestUtils(timeout=20).post_res(
                f"{emby._host}emby/Library/Media/Updated",
                params={"api_key": emby._apikey},
                json={"Updates": [{"Path": path, "UpdateType": "Created"}]},
            )
        except Exception as err:  # noqa: BLE001 - 通知失败不影响后续兜底
            logger.warning(f"[EmbyRefreshPlus] Media/Updated 请求异常：{err}")
            return None
        if response is None:
            return None
        if response.status_code in (200, 204):
            return True
        logger.info(f"[EmbyRefreshPlus] Media/Updated 返回状态码 {response.status_code}")
        return False

    @staticmethod
    def _refresh_item(emby: Emby, item_id: str) -> bool:
        """刷新单个 Emby 条目；不调用全库刷新接口。

        :param emby: Emby 模块实例
        :param item_id: Emby 条目 ID
        :return: 请求被接受时为 True
        """
        if not emby._host or not emby._apikey or not item_id:
            return False
        response = RequestUtils(timeout=20).post_res(
            f"{emby._host}emby/Items/{item_id}/Refresh",
            params={"Recursive": "true", "api_key": emby._apikey},
        )
        return bool(response)

    def _recent_events(self, limit: int = 20) -> list[dict]:
        """读取最近事件记录（最新在前）。

        :param limit: 最多返回条数
        :return: 事件列表
        """
        try:
            records = self.get_data(self._RECENT_KEY) or []
        except Exception:  # noqa: BLE001 - 数据不可读时按空处理
            records = []
        if not isinstance(records, list):
            return []
        return list(reversed(records))[:max(1, int(limit))]

    def _record_event(self, request: dict, method: str, ok: bool, detail: str = "") -> None:
        """记录一次刷新结果，供详情页展示。

        :param request: 触发本次刷新的请求
        :param method: 命中方式或结论
        :param ok: 是否成功通知到 Emby
        :param detail: 补充说明，例如实际通知的 Emby 目录
        """
        try:
            records = self.get_data(self._RECENT_KEY) or []
        except Exception:  # noqa: BLE001 - 读取失败时重建记录
            records = []
        if not isinstance(records, list):
            records = []
        records.append({
            "at": datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S"),
            "path": str(request.get("path") or ""),
            "mapped": str(request.get("emby_path") or ""),
            "method": method,
            "ok": bool(ok),
            "detail": detail,
        })
        del records[:-self._RECENT_LIMIT]
        try:
            self.save_data(self._RECENT_KEY, records)
        except Exception as err:  # noqa: BLE001 - 记录失败不影响刷新
            logger.warning(f"[EmbyRefreshPlus] 保存最近事件失败：{err}")

    def stop_service(self) -> None:
        """停止插件后台服务并释放定时器。"""
        with self._lock:
            self._generation += 1
            for timer in self._timers.values():
                timer.cancel()
            self._timers.clear()
            self._timer_tokens.clear()
            self._pending.clear()
            self._pending_since.clear()
            if self._retry_timer:
                self._retry_timer.cancel()
                self._retry_timer = None
        self._enabled = False
