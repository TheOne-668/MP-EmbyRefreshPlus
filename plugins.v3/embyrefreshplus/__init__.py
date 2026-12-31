"""EmbyRefreshPlus：整理完成后精准通知 Emby 重扫对应目录，不做全库扫描。"""
from __future__ import annotations

import hashlib
import html
import json
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.application.mediaserver import MediaServerHelper, get_mediaserver_configs
from app.core.event import Event, eventmanager
from app.log import logger
from app.modules.emby.emby import Emby
from app.plugins import _PluginBase
from app.schemas import Response, TransferInfo
from app.schemas.types import EventType, MessageType
from app.sdk.network import RequestUtils


class EmbyRefreshPlus(_PluginBase):
    """监听整理完成事件，只让 Emby 重扫真正发生变化的那一个目录。"""

    plugin_name = "Emby精准刷新增强"
    plugin_desc = "整理完成后通知 Emby 精准重扫对应目录，不扫全库。"
    # 裸文件名会被 MP 前端从内置图标库 /plugin_icon/ 取，定制图不在里面会显示默认拼图；
    # 必须给完整 raw URL（仓库根目录图标），前端对 http 开头原样使用。
    plugin_icon = "https://raw.githubusercontent.com/TheOne-668/MP-EmbyRefreshPlus/main/embyrefreshplus.png"
    plugin_version = "1.9.0"
    plugin_author = "TheOne-668"
    author_url = "https://github.com/TheOne-668"
    plugin_config_prefix = "embyrefreshplus_"
    plugin_order = 15
    auth_level = 1

    # 持久化默认保留 30 天（设置页「历史保留（天）」可改 1–365）：
    # 批量整理一次几十集，20 条很快被冲掉；每条只有路径/时间/结果
    # 几百字节，一个月几百条也就几百 KB。
    _RETENTION_DAYS = 30
    _RETENTION_MIN = 1
    _RETENTION_MAX = 365
    # 防失控安全上限：正常由时间决定保留量，异常刷屏时不让插件数据无限涨
    _RECENT_LIMIT = 1000
    # 页面/接口只展示最近 100 条，避免一个月事件全渲染拖慢详情页
    _RECENT_DISPLAY_LIMIT = 100
    # 手动刷新命令对应的动作标识
    _ACTION_REFRESH = "emby_refresh_now"
    # 最近事件在插件数据里的键名
    _RECENT_KEY = "recent_events_v1"
    # 最近处理过的刷新请求：持久化保存，插件重载后可继续重放
    _LAST_KEY = "last_requests_v1"
    _LAST_LIMIT = 1000
    # 失败重试 / 回查队列：持久化保存，插件重载或 MP 重启后继续
    _RETRY_KEY = "retry_queue_v1"
    # 最近一次测试映射结果：详情页按钮无弹窗，结果存这里回显到页面
    _TEST_KEY = "last_test_mapping_v1"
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
        self._retention_days = self._RETENTION_DAYS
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
        self._last_test: dict[str, Any] = {}
        # 1.8.8 外部精准刷新接口（MpTtdLink 等插件统一经此通知）
        self._external_enabled = True
        self._external_bypass_ignore = True
        self._external_max_updates = 1000
        self._external_item_refresh = True

    @classmethod
    def _normalize_retention_days(cls, value: Any) -> int:
        """把配置里的保留天数收进 1–365，非法值回退默认 30 天。"""
        try:
            days = int(float(value))
        except (TypeError, ValueError):
            return cls._RETENTION_DAYS
        return max(cls._RETENTION_MIN, min(cls._RETENTION_MAX, days))

    @classmethod
    def _prune_recent_records(cls, records: list,
                              now: Optional[datetime] = None,
                              retention_days: Optional[int] = None) -> list[dict]:
        """按设置保留天数清理事件，另加安全上限防失控。

        :param records: 持久化事件列表（旧在前、新在后）
        :param now: 当前时间（上海时区），测试可注入
        :param retention_days: 保留天数，省略时用默认 30 天
        :return: 保留下来的事件列表
        """
        now = now or datetime.now(ZoneInfo("Asia/Shanghai"))
        days = cls._normalize_retention_days(
            cls._RETENTION_DAYS if retention_days is None else retention_days)
        cutoff = now - timedelta(days=days)
        kept = []
        for item in records:
            if not isinstance(item, dict):
                continue
            try:
                at = datetime.strptime(str(item.get("at") or ""),
                                       "%Y-%m-%d %H:%M:%S").replace(
                                           tzinfo=ZoneInfo("Asia/Shanghai"))
            except ValueError:
                kept.append(item)  # 时间解析不了的不误删，靠安全上限兜底
                continue
            if at >= cutoff:
                kept.append(item)
        return kept[-cls._RECENT_LIMIT:]

    @classmethod
    def _prune_last_requests(cls, requests: dict,
                             now_epoch: Optional[float] = None,
                             retention_days: Optional[int] = None) -> dict:
        """按设置保留天数清理刷新请求，另加安全上限防失控。

        旧版本条目没有 saved_at：首次加载时按当前时间补戳，
        从升级起再按保留天数留存，不直接丢掉可重放记录。

        :param requests: 路径 -> 请求 的持久化字典
        :param now_epoch: 当前 epoch 秒，测试可注入
        :param retention_days: 保留天数，省略时用默认 30 天
        :return: 保留下来的请求字典（旧在前、新在后）
        """
        now_epoch = time.time() if now_epoch is None else now_epoch
        days = cls._normalize_retention_days(
            cls._RETENTION_DAYS if retention_days is None else retention_days)
        cutoff = now_epoch - days * 86400
        kept: dict[str, dict[str, Any]] = {}
        for key, value in requests.items():
            if not isinstance(value, dict):
                continue
            item = dict(value)
            try:
                saved_at = float(item.get("saved_at") or 0)
            except (TypeError, ValueError):
                saved_at = 0
            if not saved_at:
                saved_at = now_epoch
                item["saved_at"] = saved_at
            if saved_at >= cutoff:
                kept[str(key)] = item
        if len(kept) > cls._LAST_LIMIT:
            keep = list(kept.keys())[-cls._LAST_LIMIT:]
            kept = {key: kept[key] for key in keep}
        return kept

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
        self._retention_days = self._normalize_retention_days(
            config.get("retention_days", self._RETENTION_DAYS))
        self._servers = list(config.get("mediaservers") or [])
        paths = config.get("ignore_paths", ["/media-115-CD2", "/media-115-strm"])
        if isinstance(paths, str):
            paths = paths.splitlines()
        self._ignored_paths = [str(p).strip().rstrip("/") for p in paths if str(p).strip()]
        self._path_mappings = self._parse_mappings(config.get("path_mappings"))
        self._external_enabled = bool(
            config.get("external_refresh_enabled", True))
        self._external_bypass_ignore = bool(
            config.get("external_bypass_ignore", True))
        try:
            self._external_max_updates = max(
                1, min(10000, int(config.get(
                    "external_max_updates", 1000))))
        except (TypeError, ValueError):
            self._external_max_updates = 1000
        self._external_item_refresh = bool(
            config.get("external_item_refresh", True))
        # 恢复上次处理过的刷新请求：插件重载后按钮仍能重放，而不是直接报「没有可刷新的路径」
        saved_requests = self.get_data(self._LAST_KEY) or {}
        if isinstance(saved_requests, dict):
            self._last_requests = self._prune_last_requests(saved_requests,
                                          retention_days=self._retention_days)
            if self._last_requests != saved_requests:
                try:
                    self.save_data(self._LAST_KEY, dict(self._last_requests))
                except Exception as err:  # noqa: BLE001
                    logger.warning(f"[EmbyRefreshPlus] 清理过期刷新请求失败：{err}")
        # 最近事件同样在加载时按保留天数清理，页面统计不含过期记录
        saved_recent = self.get_data(self._RECENT_KEY) or []
        if isinstance(saved_recent, list):
            pruned_recent = self._prune_recent_records(saved_recent,
                                           retention_days=self._retention_days)
            if pruned_recent != saved_recent:
                try:
                    self.save_data(self._RECENT_KEY, pruned_recent)
                except Exception as err:  # noqa: BLE001
                    logger.warning(f"[EmbyRefreshPlus] 清理过期最近事件失败：{err}")
        # 恢复失败重试 / 回查队列：上次没刷成或没回查完的，这次继续
        saved_queue = self.get_data(self._RETRY_KEY) or []
        if isinstance(saved_queue, list):
            self._retry_queue = [dict(item) for item in saved_queue
                                 if isinstance(item, dict) and item.get("server")]
        saved_test = self.get_data(self._TEST_KEY) or {}
        if isinstance(saved_test, dict):
            self._last_test = saved_test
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
                "path": "/test_mapping",
                "endpoint": self._api_test_mapping,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "测试路径映射",
                "description": "返回指定 MP 路径会映射到的 Emby 目录，不执行刷新",
            },
            {
                "path": "/queue_action",
                "endpoint": self._api_queue_action,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "重试队列操作",
                "description": "对队列条目立即重试或取消",
            },
            {
                "path": "/refresh",
                "endpoint": self._api_refresh,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "手动刷新",
                "description": "立即通知 Emby 重扫；可传 path 指定目录，省略则重放最近一次整理",
            },
            {
                "path": "/refresh_paths",
                "endpoint": self._api_refresh_paths,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "外部批量精准刷新",
                "description": "供 MpTtdLink 等插件统一通知 Emby：updates=[{path, update_type: Created|Deleted|Modified}]，source 标来源；只刷指定路径不全库扫",
            },
        ]

    def _api_status(self) -> Response:
        """返回插件运行状态摘要（MP 前端只认 success/message/data 三字段 envelope）。

        :return: data 含开关、服务器、映射与最近事件
        """
        available_servers: list[str] = []
        try:
            available_servers = [
                str(cfg.name) for cfg in (get_mediaserver_configs() or [])
                if getattr(cfg, "type", "") == "emby" and getattr(cfg, "name", "")
            ]
        except Exception:  # noqa: BLE001
            available_servers = list(self._servers)
        raw_recent = self._prune_recent_records(
            self.get_data(self._RECENT_KEY) or [],
            retention_days=self._retention_days)
        recent = list(reversed(raw_recent[-self._RECENT_DISPLAY_LIMIT:]))
        return Response(success=True, message="刷新状态", data={
            "enabled": self._enabled,
            "delay": self._delay,
            "max_delay": getattr(self, "_max_delay", 60),
            "verify_delay": getattr(self, "_verify_delay", 90),
            "enable_verify": getattr(self, "_verify_delay", 90) > 0,
            "notify": getattr(self, "_notify", False),
            "servers": list(self._servers),
            "available_servers": available_servers,
            "mappings": [f"{source} => {target}" for source, target in self._path_mappings],
            "pending": sum(len(items) for items in self._pending.values()),
            "retry_queue": len(self._retry_queue),
            "queue": self._queue_snapshot(),
            "retention_days": self._retention_days,
            "recent_total": len(raw_recent),
            "recent": recent,
            "external_refresh_enabled": self._external_enabled,
            "external_bypass_ignore": self._external_bypass_ignore,
            "external_max_updates": self._external_max_updates,
            "external_item_refresh": self._external_item_refresh,
            "version": self.plugin_version,
        })

    def _api_refresh(self, path: str = "") -> Response:
        """立即执行一次刷新通知。

        :param path: 可选，指定要重扫的目录；省略时重放最近一次整理事件
        :return: 执行结果与逐条明细
        """
        results = self._manual_refresh(path)
        ok = any(item.get("ok") for item in results)
        return Response(success=ok or bool(results),
                        message="已通知 Emby 刷新" if ok else "没有可刷新的路径",
                        data={"results": results})


    # ----- 1.8.8 外部批量精准刷新（统一通知入口）-----
    _EXTERNAL_ACTION = "emby_refresh_paths"
    _EXTERNAL_ACK_ACTION = "emby_refresh_paths_ack"

    def _normalize_external_updates(
            self, raw: Any) -> list[dict[str, str]]:
        """校验外部更新清单：只认绝对路径 + Created/Deleted/
        Modified，去重并限量；非法条目丢弃不报错。"""
        out: list[dict[str, str]] = []
        seen = set()
        items = raw if isinstance(raw, (list, tuple)) else []
        for item in items:
            if isinstance(item, str):
                path, utype = item, "Created"
            elif isinstance(item, dict):
                path = str(item.get("path") or item.get("Path") or "")
                utype = str(item.get("update_type")
                            or item.get("UpdateType") or "Created")
            else:
                continue
            path = Path(path.strip()).as_posix() if path.strip() else ""
            utype = utype.strip().capitalize()
            if utype not in ("Created", "Deleted", "Modified"):
                utype = "Created"
            if not path.startswith("/") or ".." in path.split("/"):
                continue
            if (not self._external_bypass_ignore
                    and self._is_ignored(path)):
                continue
            key = (path, utype)
            if key in seen:
                continue
            seen.add(key)
            out.append({"Path": path, "UpdateType": utype})
            if len(out) >= self._external_max_updates:
                break
        return out

    def refresh_paths_external(
            self, updates: Any, source: str = "",
            server_name: str = "") -> dict[str, Any]:
        """外部批量精准刷新核心：对选中 Emby 一次 Media/Updated
        提交全部 Created/Deleted（只刷指定路径，绝不全库扫）。
        返回 {ok, submitted, servers, detail}。"""
        normalized = self._normalize_external_updates(updates)
        result: dict[str, Any] = {
            "ok": False, "submitted": len(normalized),
            "servers": [], "detail": ""}
        if not self._enabled:
            result["detail"] = "EmbyRefreshPlus 未启用"
            return result
        if not self._external_enabled:
            result["detail"] = "外部精准刷新接口未开启（配置页开启）"
            return result
        if not normalized:
            result["detail"] = "无有效更新路径"
            return result
        servers = [server_name] if server_name else list(self._servers)
        if not servers:
            result["detail"] = "未配置 Emby 媒体服务器"
            return result
        created = sum(1 for u in normalized
                      if u["UpdateType"] == "Created")
        deleted = sum(1 for u in normalized
                      if u["UpdateType"] == "Deleted")
        for name in servers:
            service = MediaServerHelper().get_services(
                type_filter="emby", name_filters=[name]).get(name)
            if not service or not isinstance(service.instance, Emby):
                result["servers"].append(
                    {"server": name, "ok": False,
                     "detail": "无法取得 Emby 实例"})
                continue
            ok = self._notify_media_updated_batch(
                service.instance, normalized)
            # Media/Updated 对实时监控未就绪的挂载（如 CD2 FUSE）
            # 可能 204 但不处理：再按最深媒体库位置逐目录刷新
            # 条目，强制重扫该位置（Created 发现、Deleted 移除）。
            refreshed = []
            if self._external_item_refresh:
                refreshed = self._refresh_external_locations(
                    service.instance, normalized)
            if refreshed:
                ok = ok or any(x["ok"] for x in refreshed)
            result["servers"].append(
                {"server": name, "ok": bool(ok),
                 "detail": f"Created {created}、Deleted {deleted}",
                 "locations": refreshed})
            self._record_event(
                {"path": normalized[0]["Path"], "emby_path": "",
                 "title": str(source or "外部插件")},
                "外部精准刷新", bool(ok),
                f"来源 {source or '外部'}，提交 {len(normalized)} 条"
                f"（Created {created}、Deleted {deleted}）")
            logger.info(
                f"[EmbyRefreshPlus] 外部精准刷新：来源={source or '外部'}"
                f" 服务器={name} 提交={len(normalized)}"
                f"（Created {created}、Deleted {deleted}）"
                f" 结果={'成功' if ok else '失败'}")
        result["ok"] = any(x["ok"] for x in result["servers"])
        result["detail"] = (
            f"已提交 {len(normalized)} 条精准通知"
            if result["ok"] else "Emby 未接受精准通知")
        return result

    def _api_refresh_paths(
            self, payload: Optional[dict] = None,
            updates: Any = None, source: str = "",
            server: str = "") -> Response:
        """POST /refresh_paths：外部插件/脚本批量精准刷新。"""
        body = payload if isinstance(payload, dict) else {}
        raw_updates = updates if updates is not None \
            else body.get("updates")
        if raw_updates is None and body.get("paths"):
            raw_updates = body.get("paths")
        result = self.refresh_paths_external(
            raw_updates,
            source=str(source or body.get("source") or ""),
            server_name=str(server or body.get("server") or ""))
        return Response(success=bool(result["ok"]),
                        message=result["detail"], data=result)

    # Emby 单批实际删除 >=10 条返回 500（2026-12-23 实证），
    # 5 条分片稳定成功。
    _EXTERNAL_BATCH_SIZE = 5

    @classmethod
    def _notify_media_updated_batch(
            cls, emby: Emby, updates: list[dict[str, str]]) -> bool:
        """Media/Updated 分片提交批量 Created/Deleted（每片 5 条）。"""
        if not emby._host or not emby._apikey or not updates:
            return False
        all_ok = True
        for i in range(0, len(updates), cls._EXTERNAL_BATCH_SIZE):
            chunk = updates[i:i + cls._EXTERNAL_BATCH_SIZE]
            try:
                response = RequestUtils(timeout=30).post_res(
                    f"{emby._host}emby/Library/Media/Updated",
                    params={"api_key": emby._apikey},
                    json={"Updates": chunk})
            except Exception as err:  # noqa: BLE001
                logger.warning(
                    f"[EmbyRefreshPlus] 批量 Media/Updated 请求异常：{err}")
                all_ok = False
                continue
            if response is None:
                all_ok = False
                continue
            ok = response.status_code in (200, 204)
            logger.info(
                "[EmbyRefreshPlus] 批量 Media/Updated 返回状态码 "
                f"{response.status_code}（{len(chunk)} 条）")
            all_ok = all_ok and ok
        return all_ok

    def _refresh_external_locations(
            self, emby: Emby,
            updates: list[dict[str, str]]) -> list[dict[str, Any]]:
        """按最深媒体库位置逐目录刷新条目（只刷命中位置）。

        Media/Updated 依赖 Emby 实时监控处理，挂载监控未就绪时
        204 也不扫描；条目刷新强制重扫该位置目录，Created 能
        发现新文件、Deleted 能移除死条目。位置取 emby.folders
        的 SubFolder（单个库位置），不刷整个媒体库。"""
        folders = getattr(emby, "folders", []) or []
        targets: dict[str, str] = {}
        for u in updates:
            match = self._match_library(u["Path"], folders)
            if match:
                _name, matched_path, item_id = match
                if item_id:
                    targets[item_id] = matched_path
        out = []
        for item_id, matched_path in targets.items():
            ok = self._refresh_item(emby, item_id)
            logger.info(
                "[EmbyRefreshPlus] 外部精准刷新位置目录条目刷新："
                f"{matched_path} 结果={'成功' if ok else '失败'}")
            out.append({"path": matched_path, "ok": bool(ok)})
        return out

    def _queue_snapshot(self) -> list[dict[str, Any]]:
        """返回队列公开摘要，不暴露请求内部字段。"""
        now = time.time()
        rows = []
        for item in self._retry_queue:
            request = item.get("request") or {}
            due = float(item.get("due_at") or 0)
            rows.append({
                "id": self._queue_id(item),
                "server": item.get("server") or "",
                "kind": item.get("kind") or "retry",
                "path": request.get("path") or "",
                "title": request.get("title") or "",
                "attempt": int(request.get("_attempt") or 0),
                "due_in": max(0, int(due - now)),
            })
        return rows

    @staticmethod
    def _queue_id(item: dict) -> str:
        """队列条目稳定标识，旧持久化条目也能生成。"""
        if item.get("id"):
            return str(item["id"])
        request = item.get("request") or {}
        raw = "|".join(str(x or "") for x in (
            item.get("server"), item.get("kind"), item.get("due_at"),
            request.get("path"), request.get("_attempt")))
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]

    def _api_test_mapping(self, path: str = "") -> Response:
        """测试一条 MP 路径的映射结果，不通知 Emby。"""
        candidate = Path(str(path or "")).as_posix() if path else ""
        mapped = self._map_path(candidate) if candidate else ""
        message = (f"✓ 命中映射，Emby 将扫描：{mapped}" if mapped else
                   "未命中映射，将按媒体身份定位条目刷新，不扫全库")
        if not candidate:
            message = "没有可测试的路径：先有一次整理记录，或在设置页填路径测试"
        # 详情页按钮走 events 声明、无弹窗，结果持久化后在页面回显
        self._last_test = {"path": candidate, "mapped": mapped,
                           "message": message,
                           "at": datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")}
        try:
            self.save_data(self._TEST_KEY, self._last_test)
        except Exception as err:  # noqa: BLE001
            logger.warning(f"[EmbyRefreshPlus] 保存测试映射结果失败：{err}")
        return Response(success=bool(candidate), message=message,
                        data={"path": candidate, "mapped": mapped,
                              "matched": bool(mapped)})

    def _api_queue_action(self, entry_id: str = "", action: str = "") -> Response:
        """立即执行或取消一条重试/回查队列。"""
        with self._lock:
            item = next((x for x in self._retry_queue
                         if self._queue_id(x) == str(entry_id or "")), None)
            if not item:
                return Response(success=False, message="队列条目不存在，可能已执行", data={})
            self._retry_queue = [x for x in self._retry_queue if x is not item]
            payload = list(self._retry_queue)
        try:
            self.save_data(self._RETRY_KEY, payload)
        except Exception as err:
            logger.warning(f"[EmbyRefreshPlus] 保存重试队列失败：{err}")
        self._schedule_retry_timer()
        if action == "cancel":
            return Response(success=True, message="已取消该队列条目", data={})
        if action != "retry_now":
            return Response(success=False, message="未知队列操作", data={})
        server_name = str(item.get("server") or "")
        request = dict(item.get("request") or {})
        if item.get("kind") == "verify":
            self._verify_request(server_name, request)
            return Response(success=True, message="已立即回查", data={})
        results = self._process_requests(server_name, [request])
        return Response(success=any(x.get("ok") for x in results),
                        message="已立即重试", data={"results": results})

    @staticmethod
    def _event(endpoint: str, method: str = "post",
               params: Optional[dict] = None) -> dict:
        """详情页按钮事件声明。

        MP 详情页 PageRender 只认 events 声明（点击后调接口并刷新页面），
        props 里的 onClick 字符串不会执行，v1.8.0 的按钮因此点了没反应。
        """
        return {"click": {"api": f"plugin/EmbyRefreshPlus{endpoint}",
                          "method": method, "params": params or {}}}

    @staticmethod
    def _test_mapping_button(path: str, label: str = "测试映射",
                             small: bool = False) -> dict:
        """测试映射按钮：原地请求、原地显示结果，不走 events 整页刷新。

        PageRender 的 events 点击会先弹全屏「正在处理...」遮罩、再整页
        重拉 get_page 重渲染，视觉上就是闪一下（哥哥 2026-12-17 反馈）。
        测试映射是纯查询、不改变页面状态，没必要整页刷新：改用 html
        内嵌按钮自己 fetch 接口，结果写回按钮旁的 span，页面不动。
        令牌读取与设置页「立即刷新」同一套（pinia auth store / cookie）。
        """
        js = (
            "var b=this,s=b.nextElementSibling,t='';"
            "function tok(v){if(!v)return '';try{var o=JSON.parse(v);"
            "var k=o&&(o.token||(o.state&&o.state.token));"
            "if(k)return String(k);}catch(e){}return '';}"
            "try{for(var i=0;i<localStorage.length;i++){"
            "var x=tok(localStorage.getItem(localStorage.key(i)));"
            "if(x){t=x;break;}}}catch(e){}"
            "try{var m=document.cookie.match("
            "/(?:^|; )(?:token|jwt_token|access_token)=([^;]+)/);"
            "if(!t&&m)t=decodeURIComponent(m[1]);}catch(e){}"
            "var old=b.textContent;b.disabled=true;b.textContent='测试中…';"
            "var h={};if(t)h.Authorization='Bearer '+t;"
            "fetch('/api/v1/plugin/EmbyRefreshPlus/test_mapping?path='"
            "+encodeURIComponent(b.dataset.path||''),"
            "{headers:h,credentials:'include'})"
            ".then(function(r){return r.json();})"
            ".then(function(d){s.textContent=(d&&d.message)||'测试完成';})"
            ".catch(function(e){s.textContent='测试失败：'+e;})"
            ".finally(function(){b.disabled=false;b.textContent=old;});"
        )
        padding = "5px 14px" if small else "8px 18px"
        font = "13px" if small else "14px"
        return {
            "component": "span",
            "props": {"style": "display:inline-flex;align-items:center;"
                               "flex-wrap:wrap;gap:8px;margin-right:8px"},
            "html": (
                f'<button type="button" data-path="{html.escape(path, quote=True)}" '
                f'onclick="{html.escape(js, quote=True)}" '
                f'style="padding:{padding};border:0;border-radius:999px;'
                f'background:rgba(124,92,255,.22);color:#c4b5fd;'
                f'font-size:{font};font-weight:500;cursor:pointer">'
                f'{html.escape(label)}</button>'
                '<span style="font-size:13px;opacity:.85;'
                'word-break:break-all"></span>'
            ),
        }

    @staticmethod
    def get_render_mode() -> tuple[str, str]:
        """声明使用 Vue 3 联邦组件渲染详情页与配置页（v1.9.0 方案B升级）。"""
        return "vue", "dist/assets"

    def get_page(self) -> Optional[list[dict]]:
        """返回插件详情页：状态总览、流程、手动操作、队列与可筛选事件。

        :return: Vuetify JSON 页面内容
        """
        recent = self._recent_events(limit=self._RECENT_DISPLAY_LIMIT)
        recent_total = len(self._prune_recent_records(
            self.get_data(self._RECENT_KEY) or [],
            retention_days=self._retention_days))
        ok_count = sum(1 for item in recent if item.get("ok"))
        verify_count = sum(1 for item in recent if "回查" in str(item.get("method") or ""))
        retry_count = sum(1 for item in recent
                          if not item.get("ok") or "异常" in str(item.get("method") or ""))
        servers = "、".join(self._servers) or "未选择 Emby 服务器"
        state_text = "运行中" if self._enabled else "已停用"
        state_color = "success" if self._enabled else "warning"

        def chip(text: str, color: str = "primary") -> dict:
            return {"component": "VChip",
                    "props": {"size": "small", "variant": "tonal", "color": color,
                              "class": "mr-2 mb-2"},
                    "text": text}

        def stat(value: str, label: str, color: str = "") -> dict:
            return {"component": "VCol", "props": {"cols": 6, "sm": 3},
                    "content": [{"component": "VCard",
                                 "props": {"variant": "tonal", "class": "pa-3 text-center"},
                                 "content": [
                                     {"component": "div",
                                      "props": {"class": "text-h5 font-weight-bold",
                                                "style": f"color:{color}" if color else ""},
                                      "text": value},
                                     {"component": "div",
                                      "props": {"class": "text-caption text-medium-emphasis"},
                                      "text": label},
                                 ]}]}

        flow = []
        for index, label in enumerate([
                "MP 整理完成", f"防抖合并 {self._delay}s", "路径映射",
                "Emby 扫目录", f"{self._verify_delay}s 回查确认"], start=1):
            if index > 1:
                flow.append({"component": "span",
                             "props": {"class": "text-medium-emphasis mr-2 mb-2"},
                             "text": "→"})
            flow.append(chip(f"{index} {label}", "info" if index in (1, 5) else "primary"))

        # 详情页无输入框/弹窗：测试与刷新都以最近一次整理路径为对象，
        # 任意路径的测试在设置页「手动刷新」里填路径完成。
        recent_path = str(recent[0].get("path") or "") if recent else ""

        cards: list[dict] = [{
            "component": "VCard", "props": {"variant": "tonal", "class": "mb-4"},
            "content": [
                {"component": "VCardTitle",
                 "props": {"class": "d-flex align-center flex-wrap"},
                 "content": [
                     chip(f"● {state_text}", state_color),
                     {"component": "span", "text": servers},
                     {"component": "VSpacer"},
                     {"component": "VBtn",
                      "props": {"color": "primary", "variant": "flat",
                                "prependIcon": "mdi-refresh"},
                      "events": self._event("/refresh"),
                      "text": "立即刷新最近整理"},
                 ]},
                {"component": "VCardText", "content": [
                    {"component": "div", "props": {"class": "mb-3"}, "content": flow},
                    {"component": "VRow", "props": {"dense": True}, "content": [
                        stat(str(recent_total), f"近{self._retention_days}天事件"),
                        stat(str(ok_count), "成功", "#30d158"),
                        stat(str(len(self._retry_queue)), "重试 / 回查队列",
                             "#ff9f0a" if self._retry_queue else ""),
                        stat(f"{self._delay}s", f"延迟 · 最长等 {self._max_delay}s"),
                    ]},
                    {"component": "div", "props": {"class": "text-body-2 mt-3"},
                     "text": "路径映射：" + ("；".join(
                         f"{source} => {target}" for source, target in self._path_mappings)
                         or "未配置（按媒体身份定位）")},
                    {"component": "div",
                     "props": {"class": "text-body-2 text-medium-emphasis"},
                     "text": "忽略路径：" + ("、".join(self._ignored_paths) or "未设置")},
                ]},
            ],
        }, {
            "component": "VCard", "props": {"variant": "outlined", "class": "mb-4"},
            "content": [
                {"component": "VCardTitle", "text": "指定路径刷新 / 路径映射测试"},
                {"component": "VCardText", "content": [
                    {"component": "div",
                     "props": {"class": "text-body-2 text-medium-emphasis mb-3"},
                     "text": ("以最近一次整理路径为对象测试映射，结果显示在下方；"
                              "任意路径请到设置页「手动刷新」填路径测试。不盲刷、不扫全库。")},
                    {"component": "div",
                     "props": {"class": "text-body-2 mb-3",
                               "style": "word-break:break-all"},
                     "text": f"最近整理路径：{recent_path or '暂无整理记录'}"},
                    self._test_mapping_button(recent_path),
                    {"component": "VBtn",
                     "props": {"color": "primary", "variant": "flat",
                               "prependIcon": "mdi-refresh"},
                     "events": self._event("/refresh", "post",
                                           {"path": recent_path}),
                     "text": "刷新此路径"},
                    *([{"component": "VAlert",
                        "props": {"type": "success" if self._last_test.get("mapped") else "info",
                                  "variant": "tonal", "density": "compact",
                                  "class": "mt-3",
                                  "text": (f"测试结果（{self._last_test.get('at', '')}）："
                                           f"{self._last_test.get('message', '')}")}}]
                      if self._last_test else []),
                ]},
            ],
        }]

        if self._retry_queue:
            queue_panels = []
            for item in self._queue_snapshot():
                kind_text = "回查" if item["kind"] == "verify" else f"重试第 {item['attempt']} 次"
                due_text = "已到期" if item["due_in"] <= 0 else f"约 {max(1, item['due_in'] // 60)} 分钟后"
                queue_panels.append({
                    "component": "VExpansionPanel",
                    "content": [
                        {"component": "VExpansionPanelTitle",
                         "content": [chip(kind_text, "warning"),
                                     {"component": "span",
                                      "text": item["title"] or item["path"] or "队列条目"}]},
                        {"component": "VExpansionPanelText", "content": [
                            {"component": "div", "props": {"class": "text-body-2 mb-3"},
                             "text": f"{item['server']} · {due_text} · {item['path']}"},
                            {"component": "VBtn",
                             "props": {"size": "small", "color": "primary",
                                       "variant": "flat", "class": "mr-2"},
                             "events": self._event(
                                 "/queue_action", "post",
                                 {"entry_id": item["id"], "action": "retry_now"}),
                             "text": "立即重试"},
                            {"component": "VBtn",
                             "props": {"size": "small", "variant": "tonal"},
                             "events": self._event(
                                 "/queue_action", "post",
                                 {"entry_id": item["id"], "action": "cancel"}),
                             "text": "取消"},
                        ]},
                    ],
                })
            cards.append({
                "component": "VCard", "props": {"variant": "outlined", "class": "mb-4"},
                "content": [
                    {"component": "VCardTitle", "text": "重试 / 回查队列"},
                    {"component": "VCardText", "content": [
                        {"component": "VExpansionPanels",
                         "props": {"variant": "accordion", "multiple": True},
                         "content": queue_panels}]},
                ],
            })

        def event_kind(item: dict) -> str:
            method = str(item.get("method") or "")
            if "回查" in method:
                return "verify"
            if not item.get("ok") or "异常" in method or "未匹配" in method:
                return "retry"
            return "ok"

        def event_panel(item: dict) -> dict:
            kind = event_kind(item)
            tag, color = {
                "ok": ("成功", "success"),
                "verify": (str(item.get("method") or "回查"),
                           "success" if item.get("ok") else "warning"),
                "retry": (str(item.get("method") or "异常"), "error"),
            }[kind]
            path = str(item.get("path") or "")
            title = Path(path).parent.name if Path(path).name.lower().startswith("season") else Path(path).name
            detail_lines = [
                f"时间：{item.get('at') or ''}",
                f"方式：{item.get('method') or ''}",
                f"MP 路径：{path}",
            ]
            if item.get("mapped"):
                detail_lines.append(f"Emby 目录：{item['mapped']}")
            if item.get("detail"):
                detail_lines.append(f"结果：{item['detail']}")
            return {
                "component": "VExpansionPanel",
                "content": [
                    {"component": "VExpansionPanelTitle", "content": [
                        chip(tag, color),
                        {"component": "span", "text": title or path or "刷新事件"},
                    ]},
                    {"component": "VExpansionPanelText", "content": [
                        {"component": "div",
                         "props": {"class": "text-body-2 mb-3",
                                   "style": "white-space:pre-line;word-break:break-all"},
                         "text": "\n".join(detail_lines)},
                        {"component": "VBtn",
                         "props": {"size": "small", "color": "primary",
                                   "variant": "flat", "class": "mr-2"},
                         "events": self._event("/refresh", "post", {"path": path}),
                         "text": "重刷这一条"},
                        self._test_mapping_button(path, "测试这一条的映射",
                                                  small=True),
                    ]},
                ],
            }

        def event_list(kind: str) -> list[dict]:
            items = [item for item in recent if kind == "all" or event_kind(item) == kind]
            if not items:
                return [{"component": "VAlert",
                         "props": {"type": "info", "variant": "tonal",
                                   "text": "这一类暂无事件"}}]
            return [{"component": "VExpansionPanels",
                     "props": {"variant": "accordion", "multiple": True},
                     "content": [event_panel(item) for item in items]}]

        # PageRender 不绑定 model，页签筛选切不动；改成计数胶囊 + 全部列表
        cards.append({
            "component": "VCard", "props": {"variant": "outlined", "class": "mb-4"},
            "content": [
                {"component": "VCardTitle", "text": "最近事件"},
                {"component": "VCardText", "content": [
                    {"component": "div", "props": {"class": "mb-2"}, "content": [
                        chip(f"展示最近 {len(recent)} / 近{self._retention_days}天共 {recent_total}"),
                        chip(f"成功 {ok_count}", "success"),
                        chip(f"回查 {verify_count}", "info"),
                        chip(f"重试 / 异常 {retry_count}",
                             "error" if retry_count else "success"),
                    ]},
                    *event_list("all"),
                ]},
            ],
        })
        return cards

    def get_form(self) -> tuple[list[dict], dict[str, Any]]:
        """返回分组配置表单与默认配置。

        :return: (表单结构, 默认配置)
        """
        configs = get_mediaserver_configs()
        embys = [
            {"title": config.name, "value": config.name}
            for config in configs
            if config.name and config.type == "emby"
        ]

        def row(field: dict) -> dict:
            return {"component": "VRow", "props": {"class": "mb-3", "dense": True},
                    "content": [{"component": "VCol", "props": {"cols": 12},
                                 "content": [field]}]}

        def card(title: str, desc: str, content: list[dict]) -> dict:
            return {"component": "VCard",
                    "props": {"variant": "outlined", "class": "mb-4"},
                    "content": [
                        {"component": "VCardTitle", "text": title},
                        {"component": "VCardSubtitle",
                         "props": {"class": "text-wrap mb-3"}, "text": desc},
                        {"component": "VCardText", "content": content},
                    ]}

        # FormRender 把 on* 字符串包成 return (字符串)(event)，必须是函数表达式
        validate_js = (
            "() => {var d=Number(delay||0),m=Number(max_delay||0),"
            "v=Number(verify_delay||0);"
            "timing_result=(m>d&&v>=30?'✓ 时序合理：':'⚠ 建议调整：')"
            "+'整理完成 → 静默 '+d+'s → Emby 扫目录 → '+v+'s 后回查"
            " → 失败 1 / 5 / 15 分钟重试'"
            "+(m>d&&v>=30?'':'；最长等待应大于防抖延迟，回查建议至少 30 秒');}"
        )

        def preset(label: str, delay: int, max_delay: int, verify: int) -> dict:
            return {"component": "VBtn",
                    "props": {"size": "small", "variant": "tonal", "class": "mr-2 mb-2",
                              "onClick": (f"() => {{delay={delay};max_delay={max_delay};"
                                          f"verify_delay={verify};({validate_js})();}}")},
                    "text": label}

        # 「立即刷新 Emby」按钮借表单 JS 调插件自己的 /refresh 接口；
        # 令牌从 pinia 持久化 auth store / cookie 兜底读取。
        refresh_js = (
            "() => {var t='';"
            "function tokenOf(v){if(!v)return '';try{var o=JSON.parse(v);"
            "var k=o&&(o.token||(o.state&&o.state.token));if(k)return String(k);}catch(e){}return '';}"
            "try{for(var i=0;i<window.localStorage.length;i++){"
            "var x=tokenOf(window.localStorage.getItem(window.localStorage.key(i)));"
            "if(x){t=x;break;}}}catch(e){}"
            "try{var m=document.cookie.match(/(?:^|; )(?:token|jwt_token|access_token)=([^;]+)/);"
            "if(!t&&m)t=decodeURIComponent(m[1]);}catch(e){}"
            "try{refresh_result='正在通知 Emby…';}catch(e){}"
            "var p='';try{p=(refresh_path||'').trim();}catch(e){}"
            "var u='/api/v1/plugin/EmbyRefreshPlus/refresh'"
            "+(p?('?path='+encodeURIComponent(p)):'');"
            "var h={'Content-Type':'application/json'};if(t)h.Authorization='Bearer '+t;"
            "fetch(u,{method:'POST',headers:h,credentials:'include'})"
            ".then(function(r){return r.text().then(function(x){return {code:r.status,body:x};});})"
            ".then(function(o){var s='HTTP '+o.code;"
            "if(o.code===401)s='HTTP 401 · 未取到登录令牌，请改用「保存后立即刷新一次」开关';"
            "else{try{var d=JSON.parse(o.body);"
            "var rs=d&&((d.data&&d.data.results)||d.results);if(rs)s=rs.map(function(x){return (x.method||'')+' · '"
            "+(x.ok?'成功':'未执行')+(x.detail?(' · '+x.detail):'');}).join(' / ')"
            "||'没有可刷新的路径';}catch(e){}}"
            "try{refresh_result=s;}catch(e){alert(s);}})"
            ".catch(function(e){try{refresh_result='刷新失败：'+e;}"
            "catch(x){alert('刷新失败：'+e);}});}"
        )
        # 测试映射只用当前表单里未保存的映射文本计算，保存前就能看结果
        test_mapping_js = (
            "() => {var p='';try{p=(refresh_path||'').trim();}catch(e){}"
            "if(!p){refresh_result='先在「要刷新的路径」填一条 MP 侧目录，再点测试映射';return;}"
            "var lines=[];try{lines=String(path_mappings||'').split('\\n');}catch(e){}"
            "var best=null;lines.forEach(function(line){var parts=line.split(/=>|->/);"
            "if(parts.length<2)return;var a=parts[0].trim().replace(/\\/$/,'');"
            "var b=parts[1].trim().replace(/\\/$/,'');"
            "if(a&&(p===a||p.indexOf(a+'/')===0)&&(!best||a.length>best[0].length))best=[a,b];});"
            "refresh_result=best?('✓ 命中映射，Emby 将扫描：'+best[1]+p.slice(best[0].length))"
            ":('未命中映射：将按媒体身份定位 Emby 条目刷新，不扫全库');}"
        )

        content = [
            card("1. 基本", "先确认插件开着、通知哪台 Emby；其余保持推荐值即可。", [
                row({"component": "VSwitch", "props": {
                    "model": "enabled", "label": "启用插件",
                    "hint": "MP 整理完成后自动通知 Emby 精准扫目录；关闭后手动刷新也停用。",
                    "persistentHint": True}}),
                row({"component": "VSwitch", "props": {
                    "model": "external_refresh_enabled",
                    "label": "外部插件精准刷新接口（默认开）",
                    "hint": "MpTtdLink 等插件感知 CD2/115 变化后统一经本插件通知 Emby（Created/Deleted 批量精准刷新），不各刷各的；关闭后外部请求被拒。",
                    "persistentHint": True}}),
                row({"component": "VSwitch", "props": {
                    "model": "external_bypass_ignore",
                    "label": "外部显式请求绕过忽略路径（默认开）",
                    "hint": "忽略路径只挡整理事件自动刷新；外部插件明确指定的 CD2/STRM 路径仍通知 Emby。",
                    "persistentHint": True}}),
                row({"component": "VSwitch", "props": {
                    "model": "external_item_refresh",
                    "label": "外部更新逐目录条目刷新（默认开）",
                    "hint": "Media/Updated 对实时监控未就绪的挂载（如 CD2）可能不处理；开启后另按最深媒体库位置逐目录刷新条目，强制重扫该位置，Created 发现新文件、Deleted 移除死条目，不全库扫。",
                    "persistentHint": True}}),
                row({"component": "VTextField", "props": {
                    "model": "external_max_updates",
                    "label": "外部单次最多通知路径数（默认 1000）",
                    "type": "number", "hint": "1–10000，防异常刷屏。",
                    "persistentHint": True}}),
                row({"component": "VSelect", "props": {
                    "model": "mediaservers", "label": "Emby 媒体服务器",
                    "items": embys, "multiple": True, "chips": True, "clearable": True,
                    "hint": "只通知选中的服务器。", "persistentHint": True}}),
            ]),
            card("2. 刷新时序", "不用逐个理解秒数：先选预设，需要时再微调；改完点保存生效。", [
                {"component": "div", "props": {"class": "mb-2"}, "content": [
                    preset("极速追更 5 / 30 / 60", 5, 30, 60),
                    preset("推荐均衡 10 / 60 / 90", 10, 60, 90),
                    preset("批量整理 20 / 120 / 180", 20, 120, 180),
                    {"component": "VBtn",
                     "props": {"size": "small", "variant": "text", "class": "mb-2",
                               "onClick": "() => {delay=10;max_delay=60;verify_delay=90;("
                                          + validate_js + ")();}"},
                     "text": "恢复推荐值"},
                ]},
                {"component": "VRow", "props": {"dense": True}, "content": [
                    {"component": "VCol", "props": {"cols": 12, "sm": 4}, "content": [
                        {"component": "VTextField", "props": {
                            "model": "delay", "label": "防抖延迟（秒）", "type": "number",
                            "hint": "最后一集整理完再等这么久，合并批量通知。",
                            "persistentHint": True, "onBlur": validate_js}}]},
                    {"component": "VCol", "props": {"cols": 12, "sm": 4}, "content": [
                        {"component": "VTextField", "props": {
                            "model": "max_delay", "label": "最长等待（秒）", "type": "number",
                            "hint": "持续整理时最迟到点先刷，不无限往后推。",
                            "persistentHint": True, "onBlur": validate_js}}]},
                    {"component": "VCol", "props": {"cols": 12, "sm": 4}, "content": [
                        {"component": "VTextField", "props": {
                            "model": "verify_delay", "label": "入库回查（秒）", "type": "number",
                            "hint": "确认条目真的建出来；没有就自动重试。",
                            "persistentHint": True, "onBlur": validate_js}}]},
                ]},
                row({"component": "VTextField", "props": {
                    "model": "timing_result", "label": "时序预览", "readonly": True,
                    "variant": "solo-filled", "density": "compact"}}),
                {"component": "div", "props": {"class": "mb-2"}, "content": [
                    {"component": "VBtn",
                     "props": {"size": "small", "variant": "tonal",
                               "class": "mr-2 mb-2",
                               "onClick": f"() => {{retention_days={days};}}"},
                     "text": f"保留 {days} 天"}
                    for days in (7, 30, 90, 180)
                ]},
                row({"component": "VTextField", "props": {
                    "model": "retention_days", "label": "历史保留（天）",
                    "type": "number", "min": 1, "max": 365,
                    "hint": "最近事件与刷新请求保留天数，默认 30，可设 1–365；"
                            "改小保存后立即清掉更早记录，改大只影响今后"
                            "（已清掉的找不回）。详情页仍只展示最近 100 条。",
                    "persistentHint": True}}),
            ]),
            card("3. 路径规则", "MP 与 Emby 看到的目录名不同才需要映射；保存前可先测试一条真实路径。", [
                row({"component": "VTextarea", "props": {
                    "model": "path_mappings",
                    "label": "路径映射（每行一条：MP 路径 => Emby 路径）",
                    "rows": 4, "autoGrow": True,
                    "hint": "例如 /downloads/影视中心（已整理） => /media。"
                            "命中后直接通知 Emby 重扫映射后的目录；未命中时按媒体身份定位。",
                    "persistentHint": True}}),
                {"component": "VExpansionPanels",
                 "props": {"variant": "accordion", "class": "mb-3"},
                 "content": [{"component": "VExpansionPanel", "content": [
                     {"component": "VExpansionPanelTitle", "text": "高级：忽略路径"},
                     {"component": "VExpansionPanelText", "content": [
                         {"component": "VTextarea", "props": {
                             "model": "ignore_paths",
                             "label": "忽略路径（每行一个）", "rows": 3, "autoGrow": True,
                             "hint": "命中这些路径时不通知 Emby；没有特殊目录就留空。",
                             "persistentHint": True}},
                     ]},
                 ]}]},
            ]),
            card("4. 手动刷新", "这是立即执行的操作，不和上面的配置保存混在一起；留空则刷新最近一次整理目录。", [
                row({"component": "VTextField", "props": {
                    "model": "refresh_path", "label": "要刷新的路径（可留空）",
                    "hint": "填 MP 侧路径；留空则刷新排队中或最近一次的整理路径。"
                            "测试映射也用这一条路径。",
                    "persistentHint": True, "clearable": True}}),
                {"component": "div", "props": {"class": "mb-3"}, "content": [
                    {"component": "VBtn",
                     "props": {"variant": "tonal", "class": "mr-2",
                               "prependIcon": "mdi-map-marker-check-outline",
                               "onClick": test_mapping_js},
                     "text": "测试映射"},
                    {"component": "VBtn",
                     "props": {"color": "primary", "variant": "flat",
                               "prependIcon": "mdi-refresh", "onClick": refresh_js},
                     "text": "立即刷新 Emby"},
                ]},
                row({"component": "VTextField", "props": {
                    "model": "refresh_result", "label": "测试 / 刷新结果",
                    "readonly": True, "variant": "solo-filled", "density": "compact"}}),
                row({"component": "VSwitch", "props": {
                    "model": "refresh_now",
                    "label": "保存后立即刷新一次（自动复位）",
                    "hint": "浏览器直连按钮受限时用这个：勾选后点保存即触发一次刷新，随后自动复位。",
                    "persistentHint": True}}),
                {"component": "VAlert", "props": {
                    "type": "info", "variant": "tonal", "density": "compact",
                    "text": "也可以在聊天里发送 /embyrefresh，带参数时只刷新指定目录。"}},
            ]),
        ]
        return [{"component": "VForm", "content": content}], {
            "enabled": False,
            "delay": 10,
            "max_delay": 60,
            "verify_delay": 90,
            "retention_days": 30,
            "mediaservers": [],
            "ignore_paths": ["/media-115-CD2", "/media-115-strm"],
            "path_mappings": "",
            "external_refresh_enabled": True,
            "external_bypass_ignore": True,
            "external_max_updates": 1000,
            "external_item_refresh": True,
            "refresh_now": False,
            "refresh_path": "",
            "refresh_result": "",
            "timing_result": "✓ 时序合理：整理完成 → 静默 10s → Emby 扫目录 → 90s 后回查 → 失败 1 / 5 / 15 分钟重试",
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
        if str(data.get("action") or "") == self._EXTERNAL_ACTION:
            # 外部插件统一精准刷新：处理后回 ack（带 request_id），
            # 调用方据此确认是否已由本插件通知，失败再兜底。
            result = self.refresh_paths_external(
                data.get("updates"),
                source=str(data.get("source")
                           or data.get("source_plugin") or ""),
                server_name=str(data.get("server") or ""))
            try:
                eventmanager.send_event(EventType.PluginAction, {
                    "action": self._EXTERNAL_ACK_ACTION,
                    "request_id": str(data.get("request_id") or ""),
                    "ok": bool(result.get("ok")),
                    "submitted": result.get("submitted"),
                    "detail": result.get("detail") or "",
                    "source_plugin": "EmbyRefreshPlus",
                })
            except Exception as err:  # noqa: BLE001
                logger.warning(
                    f"[EmbyRefreshPlus] 外部刷新 ack 发送失败：{err}")
            return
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
                # 持久化保留多天后不能整段重放：只重放最近一次整理
                with self._lock:
                    self._last_requests = self._prune_last_requests(
                        self._last_requests,
                        retention_days=self._retention_days)
                    last = list(self._last_requests.values())[-1:]
                requests = [dict(item) for item in last]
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

        按设置保留天数留存（另加安全上限），记录写入插件数据，
        重载后由 init_plugin 恢复。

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
                clean["saved_at"] = time.time()
                self._last_requests.pop(key, None)  # 更新已有路径时移到最新
                self._last_requests[key] = clean
            self._last_requests = self._prune_last_requests(
                self._last_requests, retention_days=self._retention_days)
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
        kind = str(request.get("type") or "")
        include = {"电视剧": "Series", "电影": "Movie"}.get(kind)
        source = str(request.get("media_source") or "")
        tmdb = str(request.get("media_id") or "") if source == "themoviedb" else ""
        # 整理事件的 title 是源文件名（如「妖神记....S01E389....mp4」），
        # 拿它当 SearchTerm 搜 Emby 永远搜不到，回查会误判未入库、重试堆积。
        # 有 TMDB ID 时直接按 ProviderId 查；没有时用整理目录名（剧名）搜。
        title = self._identity_search_title(request)
        if (not title and not tmdb) or not include or not emby._host or not emby._apikey:
            return []
        params = self._identity_params(include, title, tmdb)
        params["api_key"] = emby._apikey
        try:
            res = RequestUtils(timeout=15).get_res(f"{emby._host}emby/Items", params=params)
            items = (res.json() or {}).get("Items") if res else None
        except Exception as err:  # noqa: BLE001 - 查询失败时退回路径匹配
            logger.warning(f"[EmbyRefreshPlus] 媒体身份查询失败：{err}")
            return []
        year = str(request.get("year") or "")
        return self._match_identity_items(items or [], title, year, tmdb)

    @staticmethod
    def _identity_search_title(request: dict) -> str:
        """从整理目录名提取可搜索的剧名/片名。

        目录形如「妖神记 (2017) {tmdb=76806}/Season 01」或电影目录
        「白鹿原 (2012) {tmdb=139162}」，剥掉年份与 tmdb 标记即是标题；
        目录不符合这个形态时退回事件 title（但它可能是源文件名）。

        :param request: 刷新请求
        :return: 搜索标题；提取不到时为空字符串
        """
        path = Path(str(request.get("path") or ""))
        folder = path.parent.name if path.name.lower().startswith("season") else path.name
        match = re.match(r"^(.*?)\s*(?:\(\d{4}\))?\s*(?:\{tmdb[=-]\d+\})?\s*$", folder)
        derived = (match.group(1) if match else folder).strip()
        if derived and ("{tmdb" in folder or re.search(r"\(\d{4}\)\s*$", folder)):
            return derived
        title = str(request.get("title") or "").strip()
        # 源文件名带视频扩展名，不能当标题搜
        if re.search(r"\.(mkv|mp4|avi|mov|wmv|flv|ts|m2ts|iso|strm)$", title, re.I):
            return derived
        return title or derived

    @staticmethod
    def _identity_params(include: str, title: str, tmdb: str) -> dict:
        """构造 Emby /Items 身份查询参数。

        有 TMDB ID 时用 AnyProviderIdEquals 精确查（实测 Emby 支持
        ``tmdb.<id>`` 形态），不再带 SearchTerm，避免标题对不上把条目过滤掉。

        :param include: IncludeItemTypes（Series/Movie）
        :param title: 搜索标题
        :param tmdb: TMDB ID；为空时按标题搜
        :return: 查询参数（不含 api_key）
        """
        params = {
            "IncludeItemTypes": include,
            "Fields": "ProductionYear,ProviderIds,Path",
            "Recursive": "true",
            "Limit": 20,
            "IncludeSearchTypes": "false",
        }
        if tmdb:
            params["AnyProviderIdEquals"] = f"tmdb.{tmdb}"
        else:
            params["SearchTerm"] = title
        return params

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
        if (not str(request.get("title") or "").strip()
                and not str(request.get("media_id") or "").strip()) \
                or not str(request.get("type") or ""):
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
                "id": hashlib.sha1(
                    f"{server_name}|{kind}|{due_at}|{path}".encode("utf-8")
                ).hexdigest()[:16],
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

    def _recent_events(self, limit: int = _RECENT_DISPLAY_LIMIT) -> list[dict]:
        """读取最近事件记录（最新在前，只含保留天数内）。

        :param limit: 最多返回条数（展示上限，持久化按保留天数留存）
        :return: 事件列表
        """
        try:
            records = self.get_data(self._RECENT_KEY) or []
        except Exception:  # noqa: BLE001 - 数据不可读时按空处理
            records = []
        if not isinstance(records, list):
            return []
        records = self._prune_recent_records(
            records, retention_days=self._retention_days)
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
        records = self._prune_recent_records(
            records, retention_days=self._retention_days)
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
