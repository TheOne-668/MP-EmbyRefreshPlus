"""EmbyRefreshPlus 纯逻辑单测：不依赖 MoviePilot 运行时，app.* 全部打桩。"""
import importlib.util
import pathlib
import sys
import types


def _stub(name, **attrs):
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    sys.modules[name] = mod
    return mod


class _PluginBase:
    def __init__(self):
        self._data = {}

    def get_data(self, key):
        return self._data.get(key)

    def save_data(self, key, value):
        self._data[key] = value

    def get_config(self):
        return {}

    def update_config(self, config):
        pass

    def post_message(self, **kwargs):
        pass


class _EventManager:
    def register(self, _event_type):
        def deco(fn):
            return fn
        return deco


class _Logger:
    def __getattr__(self, _name):
        return lambda *a, **k: None


_stub("app")
_stub("app.application")
_stub("app.application.mediaserver", MediaServerHelper=object,
      get_mediaserver_configs=lambda: [])
_stub("app.core")
_stub("app.core.event", Event=object, eventmanager=_EventManager())
_stub("app.log", logger=_Logger())
_stub("app.modules")
_stub("app.modules.emby")
_stub("app.modules.emby.emby", Emby=object)
_stub("app.plugins", _PluginBase=_PluginBase)
class _Response:
    """模拟宿主 schemas.Response envelope：只允许 success/message/data。"""
    def __init__(self, success=True, message="", data=None):
        self.success, self.message, self.data = success, message, data


_stub("app.schemas", TransferInfo=dict, Response=_Response)
_stub("app.schemas.types",
      EventType=types.SimpleNamespace(TransferComplete="tc", PluginAction="pa"),
      MessageType=types.SimpleNamespace(Plugin="plugin"))
_stub("app.sdk")
_stub("app.sdk.network", RequestUtils=object)

_PLUGIN = pathlib.Path(__file__).resolve().parents[1] / "plugins.v3" / "embyrefreshplus" / "__init__.py"
_spec = importlib.util.spec_from_file_location("embyrefreshplus", _PLUGIN)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
EmbyRefreshPlus = _mod.EmbyRefreshPlus


def test_version_and_icon():
    import json
    pkg = json.loads((_PLUGIN.parents[2] / "package.v3.json").read_text(encoding="utf-8"))
    assert EmbyRefreshPlus.plugin_version == pkg["EmbyRefreshPlus"]["version"]
    assert EmbyRefreshPlus.get_render_mode() == ("vue", "dist/assets")
    # 裸文件名会从 MP 内置图标库取图显示拼图，必须是完整 raw URL
    assert EmbyRefreshPlus.plugin_icon == (
        "https://raw.githubusercontent.com/TheOne-668/MP-EmbyRefreshPlus/main/embyrefreshplus.png"
    )
    assert (_PLUGIN.parent / "embyrefreshplus.png").exists()


def test_parse_mappings_longest_first():
    mappings = EmbyRefreshPlus._parse_mappings(
        "# 注释\n/downloads/a => /media\n/downloads/a/b -> /media/b\n坏行\n")
    assert mappings == [("/downloads/a/b", "/media/b"), ("/downloads/a", "/media")]


def test_map_path():
    plugin = EmbyRefreshPlus()
    plugin._path_mappings = EmbyRefreshPlus._parse_mappings("/downloads/a => /media")
    assert plugin._map_path("/downloads/a/剧/Season 01") == "/media/剧/Season 01"
    assert plugin._map_path("/other") == ""


def test_debounce_wait():
    wait = EmbyRefreshPlus._debounce_wait
    assert wait(10, 0, 60) == 10
    assert wait(10, 55, 60) == 5
    assert wait(10, 70, 60) == 0


def test_retry_delay():
    assert [EmbyRefreshPlus._retry_delay(i) for i in range(4)] == [60, 300, 900, None]


def test_match_identity_tmdb_wins():
    items = [
        {"Id": "1", "Name": "改名剧", "ProductionYear": 1999,
         "ProviderIds": {"Tmdb": "123"}, "Path": "/media/改名剧"},
        {"Id": "2", "Name": "同名剧", "ProductionYear": 2024,
         "ProviderIds": {"Tmdb": "999"}, "Path": "/media/同名剧"},
    ]
    targets = EmbyRefreshPlus._match_identity_items(items, "同名剧", "2024", "123")
    assert [t["item_id"] for t in targets] == ["1"]


def test_match_identity_title_year():
    items = [
        {"Id": "1", "Name": "剧", "ProductionYear": 2023, "Path": "/a"},
        {"Id": "2", "Name": "剧", "ProductionYear": 2024, "Path": "/b"},
        {"Id": "3", "Name": "别的", "ProductionYear": 2024, "Path": "/c"},
    ]
    targets = EmbyRefreshPlus._match_identity_items(items, "剧", "2024", "")
    assert [t["item_id"] for t in targets] == ["2"]


def test_identity_search_title_from_folder_not_filename():
    """整理事件 title 是源文件名，回查搜索标题必须取整理目录名。"""
    request = {
        "path": "/downloads/影视中心（已整理）/07-国漫/妖神记 (2017) {tmdb=76806}/Season 01",
        "title": "妖神记.第一季.Tales.of.Demons.and.Gods.2017.S01E389.2160p.WEB-DL.HEVC.AAC-ZmWeb.mp4",
    }
    assert EmbyRefreshPlus._identity_search_title(request) == "妖神记"
    movie = {
        "path": "/downloads/影视中心（已整理）/04-华语电影/白鹿原 (2012) {tmdb=139162}",
        "title": "白鹿原.White.Deer.Plain.2012.HDR.2160p.WEB-DL.mkv",
    }
    assert EmbyRefreshPlus._identity_search_title(movie) == "白鹿原"


def test_identity_params_tmdb_direct():
    """有 TMDB ID 时按 ProviderId 精确查，不带 SearchTerm 过滤。"""
    params = EmbyRefreshPlus._identity_params("Series", "妖神记", "76806")
    assert params["AnyProviderIdEquals"] == "tmdb.76806"
    assert "SearchTerm" not in params
    params = EmbyRefreshPlus._identity_params("Movie", "白鹿原", "")
    assert params["SearchTerm"] == "白鹿原"
    assert "AnyProviderIdEquals" not in params


def test_retry_queue_persist_and_exhaust():
    plugin = EmbyRefreshPlus()
    plugin._enabled = True
    request = {"path": "/downloads/a", "title": "剧", "type": "电视剧"}
    plugin._enqueue_retry("示例Emby", request, "测试失败")
    assert len(plugin._retry_queue) == 1
    entry = plugin._retry_queue[0]
    assert entry["kind"] == "retry"
    assert entry["request"]["_attempt"] == 1
    assert plugin._data[EmbyRefreshPlus._RETRY_KEY] == plugin._retry_queue
    # 同路径重复排队只保留一条
    plugin._enqueue_retry("示例Emby", request, "再次失败")
    assert len(plugin._retry_queue) == 1
    # 次数用完记异常、不再入队
    plugin._retry_queue.clear()
    plugin._enqueue_retry("示例Emby", {**request, "_attempt": 3}, "最后失败")
    assert plugin._retry_queue == []
    recent = plugin._data[EmbyRefreshPlus._RECENT_KEY]
    assert recent[-1]["method"] == "异常"
    plugin.stop_service()


def test_verify_skips_without_identity():
    plugin = EmbyRefreshPlus()
    plugin._enabled = True
    plugin._schedule_verify("s", {"path": "/downloads/a", "title": "", "type": ""})
    assert plugin._retry_queue == []
    plugin._schedule_verify("s", {"path": "/downloads/a", "title": "剧", "type": "电视剧"})
    assert len(plugin._retry_queue) == 1
    assert plugin._retry_queue[0]["kind"] == "verify"
    plugin.stop_service()


def test_api_envelope_only_three_fields():
    """MP 前端校验 envelope 恰好三字段，多字段会报「服务器返回了无效响应」。"""
    plugin = EmbyRefreshPlus()
    plugin.init_plugin({"enabled": True, "mediaservers": ["TheOne（New）"],
                        "path_mappings": "/downloads/影视中心（已整理） => /media"})
    for resp in (plugin._api_status(),
                 plugin._api_test_mapping("/downloads/影视中心（已整理）/07-国漫/x"),
                 plugin._api_queue_action("不存在", "cancel")):
        assert set(vars(resp)) == {"success", "message", "data"}
        assert isinstance(resp.success, bool) and isinstance(resp.message, str)
    assert plugin._api_test_mapping(
        "/downloads/影视中心（已整理）/07-国漫/x").data["mapped"] == "/media/07-国漫/x"


def test_test_mapping_button_no_page_refresh():
    """测试映射按钮不能走 events：那会弹全屏遮罩+整页重渲染（闪烁）。

    改 html 内嵌按钮原地 fetch、结果写回旁边的 span。
    """
    btn = EmbyRefreshPlus._test_mapping_button('/downloads/a"b/剧')
    assert "events" not in btn
    assert "test_mapping?path=" in btn["html"]
    assert "nextElementSibling" in btn["html"]
    assert 'data-path="/downloads/a&quot;b/剧"' in btn["html"]


def test_retention_keeps_last_month_not_just_20():
    """持久化按时间保留近一个月：一个月内超过 100 条也不截断，展示只给最近 100。"""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    plugin = EmbyRefreshPlus()
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    records = [{"at": (now - timedelta(days=31)).strftime("%Y-%m-%d %H:%M:%S"),
                "path": "/old", "method": "路径映射", "ok": True}]
    records += [{"at": (now - timedelta(days=29, minutes=200 - i)).strftime(
        "%Y-%m-%d %H:%M:%S"), "path": f"/p{i}", "method": "路径映射", "ok": True}
        for i in range(150)]
    plugin.save_data(EmbyRefreshPlus._RECENT_KEY, records)
    plugin._record_event({"path": "/new"}, "路径映射", True)
    saved = plugin._data[EmbyRefreshPlus._RECENT_KEY]
    assert len(saved) == 151  # 31 天前的清掉，29 天前的 150 条全保留
    assert saved[-1]["path"] == "/new"
    assert len(plugin._recent_events()) == 100  # 展示上限 100
    assert plugin._recent_events()[0]["path"] == "/new"


def test_last_requests_retention_and_migration():
    """刷新请求近一个月保留；旧条目无 saved_at 时补戳不直接丢。"""
    import time as _time
    now = _time.time()
    requests = {
        "/old": {"path": "/old", "saved_at": now - 31 * 86400},
        "/legacy": {"path": "/legacy"},
        "/new": {"path": "/new", "saved_at": now - 29 * 86400},
    }
    kept = EmbyRefreshPlus._prune_last_requests(requests, now_epoch=now)
    assert list(kept) == ["/legacy", "/new"]
    assert kept["/legacy"]["saved_at"] == now


def test_retention_days_configurable():
    """历史保留天数可设置：默认 30，范围 1–365，非法值回退 30。"""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    norm = EmbyRefreshPlus._normalize_retention_days
    assert norm(7) == 7 and norm("90") == 90
    assert norm(0) == 1 and norm(9999) == 365
    assert norm(None) == 30 and norm("abc") == 30
    plugin = EmbyRefreshPlus()
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    records = [{"at": (now - timedelta(days=d)).strftime("%Y-%m-%d %H:%M:%S"),
                "path": f"/d{d}", "method": "路径映射", "ok": True}
               for d in (10, 3)]
    plugin.save_data(EmbyRefreshPlus._RECENT_KEY, records)
    plugin.init_plugin({"enabled": True, "retention_days": 7})
    assert plugin._retention_days == 7
    assert [r["path"] for r in plugin._data[EmbyRefreshPlus._RECENT_KEY]] == ["/d3"]
    assert plugin._api_status().data["retention_days"] == 7
    _form, defaults = plugin.get_form()
    assert defaults["retention_days"] == 30
    assert "历史保留（天）" in str(_form)
    plugin.stop_service()
