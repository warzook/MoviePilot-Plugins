"""
观影报告插件单元测试。

不依赖真实 Emby / 数据库：通过 __new__ 构造插件实例并注入假客户端与身份。
"""

from __future__ import annotations

import importlib.util
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import HTTPException

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins.v3" / "watchreport"


def _load_plugin_module():
    """按包结构加载插件模块，保证相对导入可用。"""
    import sys

    parent = str(PLUGIN_DIR.parent)
    if parent not in sys.path:
        sys.path.insert(0, parent)
    spec = importlib.util.spec_from_file_location(
        "watchreport_test_pkg", PLUGIN_DIR / "__init__.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "watchreport_test_pkg"
    sys.modules["watchreport_test_pkg"] = module
    spec.loader.exec_module(module)
    return module


mod = _load_plugin_module()
agg = mod  # 聚合函数在插件入口中已导入


class FakeClient:
    """按 SQL 关键字返回预设结果的假 Playback Report 客户端。"""

    def __init__(self, handler):
        self.handler = handler
        self.queries: List[str] = []

    def query(self, sql: str):
        """记录 SQL 并交给 handler 返回 (ok, payload, error)。"""
        self.queries.append(sql)
        return self.handler(sql)

    def list_users(self):
        """返回预设用户列表。"""
        return [
            {"id": "u1", "name": "warzook"},
            {"id": "u2", "name": "Alice"},
        ]

    def item(self, item_id: str, user_id: Optional[str] = None):
        """单集条目返回 SeriesId，并记录用户上下文。"""
        self.item_calls = getattr(self, "item_calls", [])
        self.item_calls.append((item_id, user_id))
        return {"Id": item_id, "SeriesId": "series-1", "Type": "Episode"}

    def poster(self, item_id: str):
        """返回固定图片字节。"""
        return True, b"\xff\xd8\xff", "image/jpeg"

    def virtual_folders(self):
        """返回媒体库清单。"""
        return [
            {"Name": "电影", "ItemId": "lib-movies", "Locations": ["/media/movies"]},
            {"Name": "家庭录像", "ItemId": "lib-home", "Locations": ["/media/home"]},
        ]

    def ancestors(self, item_id: str, user_id: Optional[str] = None):
        """home 前缀条目归属家庭录像库，其余归属电影库。"""
        if item_id.startswith("home"):
            return [{"Id": "lib-home", "Name": "家庭录像"}]
        return [{"Id": "lib-movies", "Name": "电影"}]


def _make_plugin(handler=None, **overrides):
    """构造不触达宿主运行时的插件实例。"""
    plugin = mod.WatchReport.__new__(mod.WatchReport)
    plugin._cache = {}
    plugin._cache_lock = mod.threading.Lock()
    plugin._users_cache = {}
    plugin._probe_cache = {}
    plugin._series_cache = {}
    plugin._poster_cache = mod.OrderedDict()
    plugin._poster_lock = mod.threading.Lock()
    plugin._enabled = True
    plugin._mediaservers = []
    plugin._default_period = "month"
    plugin._week_start = 1
    plugin._cache_ttl = 300
    plugin._user_mapping = {}
    plugin._black_libraries = []
    plugin._show_sidebar_nav = True
    plugin._library_cache = {}
    plugin._folders_cache = {}
    plugin._library_lock = mod.threading.Lock()
    for key, value in overrides.items():
        setattr(plugin, key, value)
    if handler is not None:
        plugin._client = lambda connection: FakeClient(handler)
    return plugin


class FakeToken:
    """最小令牌载荷。"""

    def __init__(self, sub: int = 1):
        self.sub = sub


# ------------------------------------------------------------------ 周期边界


def test_resolve_range_day():
    """日维度：当天 0 点到次日 0 点，环比为前一天。"""
    rng = agg.resolve_range("day", "2026-12-29", now=datetime(2026, 12, 29, 14, 0))
    assert rng.start == datetime(2026, 12, 29)
    assert rng.end == datetime(2026, 12, 30)
    assert rng.prev_start == datetime(2026, 12, 28)
    assert rng.prev_end == datetime(2026, 12, 29)
    assert rng.days == 1
    assert rng.label == "2026年12月29日"
    assert rng.granularity == "hour"
    assert len(rng.trend_keys) == 24
    assert rng.trend_keys[0] == "0" and rng.trend_keys[-1] == "23"


def test_resolve_range_week_monday_and_sunday_start():
    """周维度：周一/周日两种起始日都落在正确的 7 天区间。"""
    monday = agg.resolve_range("week", "2026-12-29", week_start=1)
    assert monday.start == datetime(2026, 12, 28)  # 周一
    assert monday.end == datetime(2027, 1, 4)
    assert monday.days == 7
    assert monday.prev_start == datetime(2026, 12, 21)
    assert len(monday.trend_labels) == 7
    assert monday.trend_labels[0] == "周一"

    sunday = agg.resolve_range("week", "2026-12-29", week_start=7)
    assert sunday.start == datetime(2026, 12, 27)  # 周日
    assert sunday.end == datetime(2027, 1, 3)
    assert sunday.trend_labels[0] == "周日"


def test_resolve_range_month_and_year():
    """月/年维度：整月、整年及上一周期。"""
    month = agg.resolve_range("month", "2026-12-15")
    assert month.start == datetime(2026, 12, 1)
    assert month.end == datetime(2027, 1, 1)
    assert month.prev_start == datetime(2026, 11, 1)
    assert month.prev_end == datetime(2026, 12, 1)
    assert month.label == "2026年12月"
    assert len(month.trend_keys) == 31
    assert month.trend_labels[0] == "1日" and month.trend_labels[-1] == "31日"

    year = agg.resolve_range("year", "2026-06-01")
    assert year.start == datetime(2026, 1, 1)
    assert year.end == datetime(2027, 1, 1)
    assert year.prev_start == datetime(2025, 1, 1)
    assert year.label == "2026年"
    assert year.granularity == "month"
    assert year.trend_keys[0] == "2026-01" and year.trend_keys[-1] == "2026-12"


def test_resolve_range_fallbacks():
    """非法周期、日期、周起始日回退默认值。"""
    rng = agg.resolve_range("bogus", "not-a-date", week_start=99, now=datetime(2026, 3, 5, 8, 0))
    assert rng.period == "month"
    assert rng.anchor_date == date(2026, 3, 5)
    assert rng.start == datetime(2026, 3, 1)


def test_week_label_same_month_and_cross_month():
    """周标签：同月省略月份，跨月/跨年保留完整日期。"""
    same = agg.resolve_range("week", "2026-12-23", week_start=1)
    assert same.label == "2026年12月21日 – 27日"
    cross = agg.resolve_range("week", "2026-12-31", week_start=1)
    assert cross.label == "2026年12月28日 – 2027年01月03日"


# ------------------------------------------------------------------ SQL 构造


def test_build_sql_escapes_user_and_range():
    """SQL 边界：半开区间、用户转义、排除 UserList。"""
    rng = agg.resolve_range("month", "2026-12-01")
    sql = agg.build_trend_sql(rng, user_id="u'1", exclude_users=True)
    assert "DateCreated >= '2026-12-01 00:00:00'" in sql
    assert "DateCreated < '2027-01-01 00:00:00'" in sql
    assert "UserId = 'u''1'" in sql
    assert "UserId NOT IN (SELECT UserId FROM UserList)" in sql
    assert "GROUP BY bucket" in sql


def test_build_sql_granularity_and_columns():
    """不同周期使用不同分桶函数，各查询别名与解析列一致。"""
    day = agg.resolve_range("day", "2026-12-29")
    assert "strftime('%H', DateCreated)" in agg.build_trend_sql(day)
    month = agg.resolve_range("month", "2026-12-01")
    assert "strftime('%Y-%m-%d', DateCreated)" in agg.build_trend_sql(month)
    year = agg.resolve_range("year", "2026-01-01")
    assert "strftime('%Y-%m', DateCreated)" in agg.build_trend_sql(year)

    assert "COUNT(DISTINCT ItemId) AS items" in agg.build_summary_sql(
        month.start, month.end
    )
    heat = agg.build_heatmap_sql(month)
    assert "strftime('%w', DateCreated)" in heat and "GROUP BY w, h" in heat
    ranking = agg.build_ranking_sql(month)
    assert "ItemType IN ('Movie', 'Episode')" in ranking and "LIMIT 200" in ranking
    users = agg.build_users_sql(month)
    assert "GROUP BY UserId" in users


def test_build_sql_without_userlist():
    """exclude_users=False 时不带 UserList 子查询，用于降级重试。"""
    rng = agg.resolve_range("day", "2026-12-29")
    sql = agg.build_summary_sql(rng.start, rng.end, None, False)
    assert "UserList" not in sql


def test_build_sql_excludes_items():
    """黑名单条目：各统计查询都拼接去重排序后的 ItemId NOT IN 条件。"""
    rng = agg.resolve_range("month", "2026-12-01")
    summary = agg.build_summary_sql(rng.start, rng.end, exclude_items=["b", "a", "a"])
    assert "ItemId NOT IN ('a', 'b')" in summary
    for sql in (
        agg.build_trend_sql(rng, exclude_items=["x"]),
        agg.build_heatmap_sql(rng, exclude_items=["x"]),
        agg.build_types_sql(rng, exclude_items=["x"]),
        agg.build_ranking_sql(rng, exclude_items=["x"]),
        agg.build_users_sql(rng, exclude_items=["x"]),
    ):
        assert "ItemId NOT IN ('x')" in sql
    items_sql = agg.build_items_sql(rng)
    assert "SELECT DISTINCT ItemId AS item_id" in items_sql
    # 未配置黑名单时 SQL 不出现 NOT IN 条目条件
    assert "ItemId NOT IN" not in agg.build_trend_sql(rng)


# ------------------------------------------------------------------ 返回体解析与聚合


def test_parse_payload_columns_and_dict_rows():
    """兼容 colums 拼写、columns 与字典行两种返回形态。"""
    ok, rows, error = agg.parse_payload(
        {
            "colums": ["bucket", "plays", "duration"],
            "results": [["2026-12-01", 3, 120]],
        },
        ["bucket", "plays", "duration"],
    )
    assert ok and not error
    assert rows == [{"bucket": "2026-12-01", "plays": 3, "duration": 120}]

    ok, rows, _ = agg.parse_payload(
        {"columns": ["Bucket", "Plays"], "results": [{"BUCKET": "1", "plays": 2}]},
        ["bucket", "plays"],
    )
    assert ok and rows == [{"bucket": "1", "plays": 2}]


def test_parse_payload_error_cases():
    """缺少 results 时返回 message；非对象返回格式错误。"""
    ok, rows, error = agg.parse_payload({"message": "no such table"}, ["a"])
    assert not ok and rows == [] and "no such table" in error
    ok, _, error = agg.parse_payload(["bad"], ["a"])
    assert not ok and error == "返回数据格式错误"


def test_aggregate_trend_fills_all_buckets():
    """趋势聚合：零值补齐、小时前导零归一、越界桶忽略。"""
    day = agg.resolve_range("day", "2026-12-29")
    trend = agg.aggregate_trend(
        [
            {"bucket": "05", "plays": 2, "duration": 300},
            {"bucket": "21", "plays": 1, "duration": 600},
            {"bucket": "99", "plays": 9, "duration": 999},
        ],
        day,
    )
    assert len(trend["duration"]) == 24
    assert trend["duration"][5] == 300 and trend["count"][5] == 2
    assert trend["duration"][21] == 600 and trend["count"][21] == 1
    assert sum(trend["duration"]) == 900

    year = agg.resolve_range("year", "2026-01-01")
    ytrend = agg.aggregate_trend(
        [{"bucket": "2026-03", "plays": 4, "duration": 1000}], year
    )
    assert ytrend["duration"][2] == 1000 and ytrend["count"][2] == 4
    assert len(ytrend["labels"]) == 12


def test_aggregate_heatmap_monday_first():
    """热力聚合：SQLite 周日=0 映射为周一行 0、周日行 6。"""
    result = agg.aggregate_heatmap(
        [
            {"w": 0, "h": 20, "plays": 2, "duration": 120},  # 周日
            {"w": 1, "h": 21, "plays": 1, "duration": 60},  # 周一
            {"w": 6, "h": 10, "plays": 3, "duration": 90},  # 周六
        ]
    )
    assert result["duration"][6][20] == 120
    assert result["count"][6][20] == 2
    assert result["duration"][0][21] == 60
    assert result["duration"][5][10] == 90
    assert all(len(row) == 24 for row in result["duration"])


def test_aggregate_types_names_and_sort():
    """类型分布：映射中文名并按播放时长倒序。"""
    result = agg.aggregate_types(
        [
            {"item_type": "Episode", "plays": 2, "duration": 200},
            {"item_type": "Movie", "plays": 1, "duration": 500},
            {"item_type": "Audio", "plays": 3, "duration": 50},
        ]
    )
    assert [item["name"] for item in result] == ["电影", "剧集", "音乐"]
    assert result[0]["duration"] == 500 and result[0]["key"] == "movie"


def test_aggregate_ranking_merges_episodes():
    """榜单：单集按剧名合并，电影独立成条，按时长倒序截断。"""
    rows = [
        {"item_id": "m1", "item_type": "Movie", "item_name": "沙丘 2", "plays": 2, "duration": 600},
        {"item_id": "e1", "item_type": "Episode", "item_name": "漫长的季节 - S01E01", "plays": 1, "duration": 300},
        {"item_id": "e2", "item_type": "Episode", "item_name": "漫长的季节 - S01E02", "plays": 1, "duration": 400},
        {"item_id": "e3", "item_type": "Episode", "item_name": "繁花 - S01E01", "plays": 1, "duration": 200},
        {"item_id": "", "item_type": "Movie", "item_name": "坏数据", "plays": 9, "duration": 9999},
    ]
    ranked = agg.aggregate_ranking(rows, limit=1)
    assert len(ranked["movies"]) == 1
    assert ranked["movies"][0]["title"] == "沙丘 2"
    assert len(ranked["tvs"]) == 1
    assert ranked["tvs"][0]["title"] == "漫长的季节"
    assert ranked["tvs"][0]["duration"] == 700
    assert ranked["tvs"][0]["plays"] == 2
    assert ranked["tvs"][0]["item_id"] == "e2"  # 取时长最大的单集作为代表


def test_aggregate_users_maps_names():
    """用户聚合：未知 UserId 回退为原始 ID，并按总时长倒序。"""
    rows = [
        {"user_id": "u1", "plays": 2, "duration": 100},
        {"user_id": "u2", "plays": 1, "duration": 300},
        {"user_id": "u3", "plays": 5, "duration": 50},
    ]
    result = agg.aggregate_users(rows, {"u1": "warzook", "u2": "Alice"})
    assert [item["name"] for item in result] == ["Alice", "warzook", "u3"]


def test_build_kpis_prev_and_avg():
    """KPI：环比取上一周期，日均时长按周期天数计算。"""
    rng = agg.resolve_range("week", "2026-12-29", week_start=1)
    kpis = agg.build_kpis(
        {"duration": 7000, "plays": 12, "items": 9, "active_days": 5},
        {"duration": 3500, "plays": 6, "items": 4, "active_days": 3},
        rng,
    )
    assert kpis["duration"] == {"value": 7000, "prev": 3500}
    assert kpis["plays"] == {"value": 12, "prev": 6}
    assert kpis["active_days"] == {"value": 5, "total_days": 7}
    assert kpis["avg_per_day"]["value"] == 1000


# ------------------------------------------------------------------ 插件逻辑


def test_init_plugin_parses_config():
    """配置解析：服务器列表、映射文本、周起始与缓存 TTL 限制。"""
    plugin = _make_plugin()
    plugin.init_plugin(
        {
            "enabled": True,
            "mediaservers": "Emby 主库, Emby 备库，Emby 主库",
            "default_period": "week",
            "week_start": 7,
            "cache_ttl": 5,
            "user_mapping": "warzook => warzook\n# comment\nbob -> Bob\n=x",
            "black_library": "家庭录像，音乐",
            "show_sidebar_nav": False,
        }
    )
    assert plugin._enabled is True
    assert plugin._mediaservers == ["Emby 主库", "Emby 备库"]
    assert plugin._default_period == "week"
    assert plugin._week_start == 7
    assert plugin._cache_ttl == 30  # 低于下限时夹到 30
    assert plugin._user_mapping["warzook"] == "warzook"
    assert plugin._user_mapping["bob"] == "Bob"
    assert plugin._black_libraries == ["家庭录像", "音乐"]
    assert plugin._show_sidebar_nav is False


def test_sidebar_nav_only_when_enabled():
    """侧栏入口：启用且开启开关时才返回合法声明。"""
    plugin = _make_plugin()
    nav = plugin.get_sidebar_nav()
    assert len(nav) == 1
    item = nav[0]
    assert item["nav_key"] == "main"
    assert item["section"] in {"start", "discovery", "subscribe", "organize", "system"}
    assert item["permission"] in {"subscribe", "discovery", "search", "manage", "admin"}

    plugin._enabled = False
    assert plugin.get_sidebar_nav() == []
    plugin._enabled = True
    plugin._show_sidebar_nav = False
    assert plugin.get_sidebar_nav() == []


def test_resolve_viewer_permissions():
    """查看权限：普通用户被强制绑定到映射用户，忽略传入 user。"""
    plugin = _make_plugin()
    users = [{"id": "u1", "name": "warzook"}, {"id": "u2", "name": "Alice"}]

    assert plugin._resolve_viewer("admin", True, "", users) == (None, "全部用户", True)
    assert plugin._resolve_viewer("admin", True, "u2", users) == ("u2", "Alice", True)
    assert plugin._resolve_viewer("admin", True, "unknown", users) == (None, "全部用户", True)

    assert plugin._resolve_viewer("Alice", False, "u1", users) == ("u2", "Alice", True)
    assert plugin._resolve_viewer("nobody", False, "u1", users) == (None, "nobody", False)

    plugin._user_mapping = {"alice": "Alice"}
    assert plugin._resolve_viewer("alice", False, None, users) == ("u2", "Alice", True)


def test_query_falls_back_without_userlist():
    """查询在 UserList 表不存在时去掉排除条件重试。"""
    plugin = _make_plugin()
    calls = []

    def handler(sql: str):
        calls.append(sql)
        if "UserList" in sql:
            return False, None, "SQL logic error: no such table: UserList"
        return True, {"colums": ["plays", "duration"], "results": [[1, 60]]}, ""

    client = FakeClient(handler)
    ok, rows, error = plugin._query(
        client,
        lambda exclude: agg.build_summary_sql(
            datetime(2026, 12, 1), datetime(2027, 1, 1), None, exclude
        ),
        ["plays", "duration"],
    )
    assert ok and not error
    assert rows == [{"plays": 1, "duration": 60}]
    assert len(calls) == 2 and "UserList" not in calls[1]


def test_overview_flow_and_cache():
    """概览接口：组装完整数据，二次请求命中缓存，普通用户看不到他人数据。"""
    plugin = _make_plugin()
    handler_calls = []

    def handler(sql: str):
        handler_calls.append(sql)
        if "AS active_days" in sql:
            return True, {
                "colums": ["plays", "items", "active_days", "duration"],
                "results": [[4, 3, 2, 600]],
            }, ""
        if "AS bucket" in sql:
            return True, {
                "colums": ["bucket", "plays", "duration"],
                "results": [["2026-12-01", 4, 600]],
            }, ""
        if "AS w" in sql:
            return True, {
                "colums": ["w", "h", "plays", "duration"],
                "results": [[1, 20, 4, 600]],
            }, ""
        if "AS item_type" in sql:
            return True, {
                "colums": ["item_type", "plays", "duration"],
                "results": [["Movie", 4, 600]],
            }, ""
        if "AS user_id" in sql:
            return True, {
                "colums": ["user_id", "plays", "duration"],
                "results": [["u1", 4, 600]],
            }, ""
        return True, {"colums": [], "results": []}, ""

    plugin = _make_plugin(handler)
    plugin._resolve_identity = staticmethod(lambda token: ("admin", True))
    plugin._active_connection = lambda: mod.MediaConnection(
        name="Emby", type="emby", host="http://emby", api_key="key"
    )

    result = plugin.api_overview(FakeToken(), period="month", date="2026-12-15", user="")
    data = result["data"]
    assert data["ok"] is True
    assert data["period"] == "month"
    assert data["range"]["label"] == "2026年12月"
    assert data["kpis"]["duration"] == {"value": 600, "prev": 600}
    assert data["trend"]["duration"][0] == 600
    assert data["heatmap"]["duration"][0][20] == 600
    assert data["types"][0]["name"] == "电影"
    assert data["users"][0]["name"] == "warzook"
    assert data["cached"] is False
    query_count = len(handler_calls)

    again = plugin.api_overview(FakeToken(), period="month", date="2026-12-15", user="")
    assert again["data"]["cached"] is True
    assert len(handler_calls) == query_count  # 命中缓存，不再查询

    plugin._clear_cache()
    plugin._resolve_identity = staticmethod(lambda token: ("Alice", False))
    plugin._active_connection = lambda: mod.MediaConnection(
        name="Emby", type="emby", host="http://emby", api_key="key"
    )
    other = plugin.api_overview(FakeToken(), period="month", date="2026-12-15", user="u1")
    assert other["data"]["viewer"]["name"] == "Alice"
    assert other["data"]["viewer"]["user_id"] == "u2"  # 忽略传入的 u1
    assert other["data"]["users"] == []  # 普通用户不返回用户排行


def test_overview_unlinked_user():
    """普通用户未绑定媒体服务器账号时返回明确提示而不是全部数据。"""
    plugin = _make_plugin()
    plugin._resolve_identity = staticmethod(lambda token: ("nobody", False))
    plugin._active_connection = lambda: mod.MediaConnection(
        name="Emby", type="emby", host="http://emby", api_key="key"
    )
    result = plugin.api_overview(FakeToken(), period="month", date="2026-12-15", user="")
    data = result["data"]
    assert data["ok"] is False
    assert data["linked"] is False
    assert "未找到" in data["error"]


def test_ranking_resolves_series_poster():
    """榜单接口：剧集条目解析 SeriesId 作为海报条目，并带播放次数。"""
    plugin = _make_plugin()

    def handler(sql: str):
        return True, {
            "colums": ["item_id", "item_type", "item_name", "plays", "duration"],
            "results": [
                ["m1", "Movie", "沙丘 2", 2, 600],
                ["e1", "Episode", "漫长的季节 - S01E01", 1, 300],
                ["e2", "Episode", "漫长的季节 - S01E02", 1, 400],
            ],
        }, ""

    plugin = _make_plugin(handler)
    plugin._resolve_identity = staticmethod(lambda token: ("admin", True))
    plugin._active_connection = lambda: mod.MediaConnection(
        name="Emby", type="emby", host="http://emby", api_key="key"
    )
    result = plugin.api_ranking(FakeToken(), period="month", date="2026-12-15", user="", limit=5)
    data = result["data"]
    assert data["ok"] is True
    assert data["movies"][0]["poster_item_id"] == "m1"
    assert data["tvs"][0]["title"] == "漫长的季节"
    assert data["tvs"][0]["poster_item_id"] == "series-1"
    assert data["tvs"][0]["plays"] == 2
    assert data["tvs"][0]["duration"] == 700


def test_client_item_prefers_user_route(monkeypatch):
    """条目详情优先携带用户上下文，避免拿不到 SeriesId 退回单集剧照。"""
    import sys

    client_mod = sys.modules["watchreport_test_pkg.client"]
    calls: List[str] = []

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"Id": "e1", "SeriesId": "s1"}

        def close(self):
            pass

    class FakeUtils:
        def __init__(self, timeout):
            self.timeout = timeout

        def get_res(self, url, params=None):
            calls.append(url)
            if "/Users/u1/Items/e1" in url:
                return FakeResponse()
            return None

    monkeypatch.setattr(client_mod, "_request_utils", lambda timeout: FakeUtils(timeout))
    connection = client_mod.MediaConnection(
        name="Emby", type="emby", host="http://emby", api_key="key"
    )
    client = client_mod.PlaybackReportClient(connection)
    detail = client.item("e1", user_id="u1")
    assert detail["SeriesId"] == "s1"
    assert calls[0] == "http://emby/emby/Users/u1/Items/e1"


def test_blacklisted_item_ids_filters_by_library():
    """黑名单解析：按条目祖先链命中媒体库，返回需要排除的条目 ID。"""
    plugin = _make_plugin(
        lambda sql: (
            True,
            {
                "colums": ["item_id", "item_type"],
                "results": [
                    ["home-1", "Movie"],
                    ["movie-1", "Movie"],
                    ["home-2", "Episode"],
                ],
            },
            "",
        )
    )
    plugin._black_libraries = ["家庭录像"]
    connection = mod.MediaConnection(
        name="Emby", type="emby", host="http://emby", api_key="key"
    )
    rng = agg.resolve_range("month", "2026-12-15")
    ids = plugin._blacklisted_item_ids(plugin._client(connection), connection, rng, None)
    assert ids == ["home-1", "home-2"]


def test_library_name_path_fallback():
    """祖先链未命中媒体库时，按媒体库目录前缀匹配条目路径。"""
    plugin = _make_plugin()

    class PathClient(FakeClient):
        def ancestors(self, item_id: str, user_id: Optional[str] = None):
            return []

        def item(self, item_id: str, user_id: Optional[str] = None):
            return {"Id": item_id, "Path": "/media/home/2026/录像.mkv"}

    client = PathClient(lambda sql: (True, {"colums": [], "results": []}, ""))
    folders = client.virtual_folders()
    name = plugin._library_name(client, "Emby", "x1", "u1", folders)
    assert name == "家庭录像"


def test_overview_excludes_blacklisted_items():
    """配置黑名单媒体库后，概览查询均带条目排除条件且不影响返回结构。"""
    calls: List[str] = []

    def handler(sql: str):
        calls.append(sql)
        if "SELECT DISTINCT ItemId" in sql:
            return True, {
                "colums": ["item_id", "item_type"],
                "results": [["home-1", "Movie"], ["movie-1", "Movie"]],
            }, ""
        if "AS active_days" in sql:
            return True, {
                "colums": ["plays", "items", "active_days", "duration"],
                "results": [[1, 1, 1, 60]],
            }, ""
        if "AS bucket" in sql:
            return True, {
                "colums": ["bucket", "plays", "duration"],
                "results": [["2026-12-01", 1, 60]],
            }, ""
        if "AS w" in sql:
            return True, {
                "colums": ["w", "h", "plays", "duration"],
                "results": [[1, 20, 1, 60]],
            }, ""
        if "AS item_type" in sql:
            return True, {
                "colums": ["item_type", "plays", "duration"],
                "results": [["Movie", 1, 60]],
            }, ""
        if "AS user_id" in sql:
            return True, {
                "colums": ["user_id", "plays", "duration"],
                "results": [["u1", 1, 60]],
            }, ""
        return True, {"colums": [], "results": []}, ""

    plugin = _make_plugin(handler)
    plugin._black_libraries = ["家庭录像"]
    plugin._resolve_identity = staticmethod(lambda token: ("admin", True))
    plugin._active_connection = lambda: mod.MediaConnection(
        name="Emby", type="emby", host="http://emby", api_key="key"
    )
    result = plugin.api_overview(FakeToken(), period="month", date="2026-12-15", user="")
    assert result["data"]["ok"] is True
    assert result["data"]["kpis"]["duration"]["value"] == 60
    stats_sql = [sql for sql in calls if "SELECT DISTINCT ItemId" not in sql]
    assert stats_sql and all("ItemId NOT IN ('home-1')" in sql for sql in stats_sql)


def test_users_api_requires_admin():
    """用户排行接口：普通用户访问返回 403。"""
    plugin = _make_plugin()
    plugin._resolve_identity = staticmethod(lambda token: ("Alice", False))
    with pytest.raises(HTTPException) as exc:
        plugin.api_users(FakeToken(), period="month", date="2026-12-15")
    assert exc.value.status_code == 403


def test_poster_proxy_returns_image():
    """海报接口：返回图片字节与缓存头，不暴露 API Key。"""
    plugin = _make_plugin(lambda sql: (True, {"colums": [], "results": []}, ""))
    plugin._resolve_identity = staticmethod(lambda token: ("admin", True))
    plugin._active_connection = lambda: mod.MediaConnection(
        name="Emby", type="emby", host="http://emby", api_key="secret-key"
    )
    response = plugin.api_poster(FakeToken(), item_id="m1")
    assert response.body == b"\xff\xd8\xff"
    assert response.media_type == "image/jpeg"
    assert response.headers["cache-control"] == "private, max-age=86400"
    assert "secret-key" not in str(response.headers)
