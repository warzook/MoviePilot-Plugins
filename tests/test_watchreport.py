"""
观影报告插件单元测试。

不依赖真实 Emby / 数据库：通过 __new__ 构造插件实例并注入假客户端与身份。
"""

from __future__ import annotations

import importlib.util
import sys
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
notify = sys.modules["watchreport_test_pkg.notify"]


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
    plugin._min_duration = 0
    plugin._user_mapping = {}
    plugin._black_libraries = []
    plugin._show_sidebar_nav = True
    plugin._show_dashboard = True
    plugin._library_cache = {}
    plugin._folders_cache = {}
    plugin._library_lock = mod.threading.Lock()
    plugin._push_image = True
    plugin._push_compact = False
    plugin._image_tokens = {}
    plugin._image_lock = mod.threading.Lock()
    plugin._image_cleanup_at = 0.0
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


def test_build_sql_min_duration():
    """最短播放时长：大于 0 时各统计查询追加有效时长阈值，0 或负数不追加。"""
    rng = agg.resolve_range("month", "2026-12-01")
    filtered = (
        agg.build_summary_sql(rng.start, rng.end, min_duration=120),
        agg.build_trend_sql(rng, min_duration=120),
        agg.build_heatmap_sql(rng, min_duration=120),
        agg.build_types_sql(rng, min_duration=120),
        agg.build_ranking_sql(rng, min_duration=120),
        agg.build_users_sql(rng, min_duration=120),
        agg.build_items_sql(rng, min_duration=120),
    )
    for sql in filtered:
        assert "(PlayDuration - PauseDuration) >= 120" in sql
    assert "(PlayDuration - PauseDuration) >=" not in agg.build_trend_sql(rng, min_duration=0)
    assert "(PlayDuration - PauseDuration) >=" not in agg.build_summary_sql(
        rng.start, rng.end, min_duration=-5
    )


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
            "min_duration": 120,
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
    assert plugin._min_duration == 120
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


def test_overview_and_ranking_apply_min_duration():
    """最短播放时长：概览与榜单的所有查询都带上阈值条件，表单默认值为 0。"""
    calls: List[str] = []

    def handler(sql: str):
        calls.append(sql)
        if "AS active_days" in sql:
            return True, {
                "colums": ["plays", "items", "active_days", "duration"],
                "results": [[1, 1, 1, 600]],
            }, ""
        if "ItemId AS item_id, ItemType AS item_type, ItemName" in sql:
            return True, {
                "colums": ["item_id", "item_type", "item_name", "plays", "duration"],
                "results": [["m1", "Movie", "沙丘 2", 1, 600]],
            }, ""
        return True, {"colums": [], "results": []}, ""

    plugin = _make_plugin(handler, _min_duration=120)
    plugin._resolve_identity = staticmethod(lambda token: ("admin", True))
    plugin._active_connection = lambda: mod.MediaConnection(
        name="Emby", type="emby", host="http://emby", api_key="key"
    )
    overview = plugin.api_overview(FakeToken(), period="month", date="2026-12-15", user="")
    assert overview["data"]["ok"] is True
    ranking = plugin.api_ranking(FakeToken(), period="month", date="2026-12-15", user="", limit=5)
    assert ranking["data"]["ok"] is True
    assert ranking["data"]["movies"][0]["title"] == "沙丘 2"
    assert calls
    assert all("(PlayDuration - PauseDuration) >= 120" in sql for sql in calls)

    plugin.init_plugin({"enabled": True})
    assert plugin._min_duration == 0
    plugin.init_plugin({"enabled": True, "min_duration": -1})
    assert plugin._min_duration == 0
    plugin.init_plugin({"enabled": True, "min_duration": 99999})
    assert plugin._min_duration == 3600
    assert plugin.get_form()[1]["min_duration"] == 0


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


# ------------------------------------------------------------------ 推送消息


class FakeMPUser:
    """最小 MoviePilot 用户对象。"""

    def __init__(self, name: str, *, is_active: bool = True, is_superuser: bool = False):
        self.name = name
        self.is_active = is_active
        self.is_superuser = is_superuser


def _fake_user_oper(users):
    """构造返回预设用户的 UserOper 替身。"""

    class _Oper:
        def list(self):
            return list(users)

    return _Oper()


def _push_handler(sql: str):
    """按 SQL 特征返回个人 / 全站统计结果。"""
    personal = "UserId = '" in sql
    if "AS active_days" in sql:
        row = [4, 3, 2, 600] if personal else [10, 8, 5, 3600]
        return True, {
            "colums": ["plays", "items", "active_days", "duration"],
            "results": [row],
        }, ""
    if "AS bucket" in sql:
        return True, {
            "colums": ["bucket", "plays", "duration"],
            "results": [["2026-12-22", 4, 600]],
        }, ""
    if "AS w" in sql:
        return True, {
            "colums": ["w", "h", "plays", "duration"],
            "results": [[5, 21, 4, 600]],
        }, ""
    if "AS item_type" in sql:
        return True, {
            "colums": ["item_type", "plays", "duration"],
            "results": [["Movie", 2, 400], ["Episode", 2, 200]],
        }, ""
    if "AS item_name" in sql:
        return True, {
            "colums": ["item_id", "item_type", "item_name", "plays", "duration"],
            "results": [
                ["m1", "Movie", "沙丘2", 2, 400],
                ["e1", "Episode", "繁花 - S01E01", 2, 200],
            ],
        }, ""
    return True, {"colums": [], "results": []}, ""


def test_push_cron_expressions():
    """推送 cron：日报每天、周报按周起始日、月报 1 日、年报 1 月 1 日。"""
    assert mod.build_push_cron("day", 9) == "0 9 * * *"
    assert mod.build_push_cron("week", 8, week_start=1) == "0 8 * * 1"
    assert mod.build_push_cron("week", 8, week_start=7) == "0 8 * * 0"
    assert mod.build_push_cron("month", 9) == "0 9 1 * *"
    assert mod.build_push_cron("year", 9) == "0 9 1 1 *"
    assert mod.build_push_cron("week", 99) == "0 23 * * 1"


def test_push_title_lead_and_formats():
    """推送标题、导语与时长/环比格式。"""
    week = mod.resolve_range("week", "2026-12-23", week_start=1)
    assert notify.push_title("week", week) == "🎬 观影周报 · 12.21 – 12.27"
    day = mod.resolve_range("day", "2026-12-29")
    assert notify.push_title("day", day) == "🎬 观影日报 · 12.29"
    month = mod.resolve_range("month", "2026-11-15")
    assert notify.push_title("month", month) == "🎬 观影月报 · 2026 年 11 月"
    year = mod.resolve_range("year", "2026-06-01")
    assert notify.push_title("year", year) == "🎬 年度观影报告 · 2026"

    assert notify.format_duration_short(3600 * 12 + 34 * 60) == "12h 34m"
    assert notify.format_duration_short(3600) == "1h"
    assert notify.format_duration_short(45 * 60) == "45m"
    assert notify.format_duration_cn(3600 * 12 + 34 * 60) == "12 小时 34 分"
    assert notify.format_duration_cn(0) == "0 分钟"
    assert notify.format_delta(1180, 1000) == "+18%"
    assert notify.format_delta(800, 1000) == "-20%"
    assert notify.format_delta(1000, 1000) == "持平"
    assert notify.format_delta(100, 0) == ""

    assert (
        notify.build_lead("week", "张三", 45240, 33600)
        == "张三 · 这周看了 12 小时 34 分，比上周多看了 3 小时 14 分。"
    )
    assert (
        notify.build_lead("week", "张三", 33600, 45240)
        == "张三 · 这周看了 9 小时 20 分，比上周少看了 3 小时 14 分。"
    )
    assert notify.build_lead("month", "张三", 3600, 0) == "张三 · 这个月看了 1 小时。"
    assert notify.build_lead("week", "张三", 0, 0) == "张三 · 这周还没有观影记录。"


def test_build_push_message_blocks_and_plain_text():
    """推送消息：分节、KPI、榜单、偏好与纯文本回退。"""
    rng = mod.resolve_range("week", "2026-12-23", week_start=1)
    kpis = {
        "duration": {"value": 45240, "prev": 33600},
        "plays": {"value": 38, "prev": 30},
        "items": {"value": 21, "prev": 18},
        "active_days": {"value": 6, "total_days": 7},
        "avg_per_day": {"value": 6462, "prev": 4800},
    }
    types = [{"name": "电影", "duration": 600}, {"name": "剧集", "duration": 400}]
    heatmap = {
        "duration": [[0] * 24 for _ in range(7)],
        "count": [[0] * 24 for _ in range(7)],
    }
    heatmap["duration"][4][21] = 900  # 周五 21 点
    trend = {
        "labels": ["周一", "周二", "周三", "周四", "周五", "周六", "周日"],
        "duration": [100, 200, 0, 0, 0, 500, 0],
        "count": [1] * 7,
    }
    ranking = {
        "movies": [{"title": "沙丘2", "duration": 9960, "plays": 2}],
        "tvs": [{"title": "繁花", "duration": 19200, "plays": 8}],
    }
    content, text = mod.build_push_message(
        "week",
        rng,
        "张三",
        kpis,
        types,
        heatmap,
        trend,
        ranking,
        link="https://mp.example.com/#/plugins",
    )
    assert content.title == "🎬 观影周报 · 12.21 – 12.27"
    blocks = [(block.title, block.text) for block in content.blocks]
    assert blocks[0] == (None, "张三 · 这周看了 12 小时 34 分，比上周多看了 3 小时 14 分。")
    assert ("📊 本周概览", None) in blocks
    assert ("⏱ 观影时长", "12h 34m · 较上周 +35%") in blocks
    assert ("▶ 播放次数", "38 次 · 日均 5.4 次") in blocks
    assert ("🎞 观看条目", "21 部") in blocks
    assert ("📅 活跃天数", "6 / 7 天") in blocks
    assert ("🎬 电影 Top 1", None) in blocks
    assert ("1. 沙丘2", "2h 46m · 2 次") in blocks
    assert ("📺 剧集 Top 1", None) in blocks
    assert ("1. 繁花", "5h 20m · 8 次") in blocks
    assert ("✨ 观影偏好", None) in blocks
    assert ("类型分布", "电影 60% · 剧集 40%") in blocks
    assert ("黄金时段", "周五 21:00–22:00") in blocks
    assert ("最投入的一天", "周六 · 8m") in blocks

    assert "🎬 观影周报 · 12.21 – 12.27" in text
    assert "【本周概览】" in text
    assert "⏱ 观影时长：12h 34m · 较上周 +35%" in text
    assert "【电影 Top 1】" in text
    assert "1. 沙丘2 — 2h 46m · 2 次" in text
    assert "查看完整报告：https://mp.example.com/#/plugins" in text

    from app.schemas.notification import NotificationTextFormat

    rendered = content.render(NotificationTextFormat.RICH_MARKDOWN)
    assert "## 🎬 观影周报" in rendered
    assert "### 📊 本周概览" in rendered
    assert "### 🎬 电影 Top 1" in rendered
    assert "沙丘2" in rendered


def test_build_push_message_day_omits_activity_and_empty_sections():
    """日报只保留 3 项 KPI；无榜单与偏好时不输出对应分节。"""
    rng = mod.resolve_range("day", "2026-12-29")
    kpis = {
        "duration": {"value": 7200, "prev": 3600},
        "plays": {"value": 3, "prev": 2},
        "items": {"value": 2, "prev": 1},
        "active_days": {"value": 1, "total_days": 1},
        "avg_per_day": {"value": 7200, "prev": 3600},
    }
    content, text = mod.build_push_message(
        "day",
        rng,
        "张三",
        kpis,
        [],
        {"duration": [], "count": []},
        {"labels": [], "duration": []},
        {"movies": [], "tvs": []},
        link="",
    )
    blocks = [(block.title, block.text) for block in content.blocks]
    titles = [block.title for block in content.blocks]
    assert "📅 活跃天数" not in titles
    assert "🎬 电影 Top 1" not in titles
    assert "✨ 观影偏好" not in titles
    assert ("▶ 播放次数", "3 次") in blocks
    assert "查看完整报告" not in text


def test_push_config_and_service():
    """推送配置解析与定时服务注册。"""
    plugin = _make_plugin()
    plugin.init_plugin(
        {
            "enabled": True,
            "push_enabled": True,
            "push_periods": "year,week,week,bad",
            "push_hour": 30,
        }
    )
    assert plugin._push_enabled is True
    assert plugin._push_periods == ["week", "year"]
    assert plugin._push_hour == 23
    services = plugin.get_service()
    assert [item["id"] for item in services] == [
        "WatchReportPush_week",
        "WatchReportPush_year",
    ]
    week_trigger = str(services[0]["trigger"])
    assert "hour='23'" in week_trigger and "day_of_week='1'" in week_trigger
    assert services[0]["func_kwargs"] == {"period": "week"}
    year_trigger = str(services[1]["trigger"])
    assert "month='1'" in year_trigger and "day='1'" in year_trigger

    plugin.init_plugin(
        {"enabled": True, "push_enabled": False, "push_periods": ["week"]}
    )
    assert plugin.get_service() == []
    plugin.init_plugin(
        {"enabled": False, "push_enabled": True, "push_periods": ["week"]}
    )
    assert plugin.get_service() == []


def test_push_period_report_sends_user_and_admin_summary(monkeypatch):
    """定时推送：逐用户匹配发送个人报告，管理员未匹配时收到全站汇总。"""
    plugin = _make_plugin(_push_handler)
    plugin._push_enabled = True
    plugin._push_periods = ["week"]
    plugin._today = lambda: date(2026, 12, 29)
    plugin._report_link = lambda: "https://mp.example.com/#/plugins"
    plugin._active_connection = lambda: mod.MediaConnection(
        name="Emby", type="emby", host="http://emby", api_key="key"
    )
    fake_users = [
        FakeMPUser("warzook"),
        FakeMPUser("Alice"),
        FakeMPUser("admin", is_superuser=True),
        FakeMPUser("disabled", is_active=False),
    ]
    monkeypatch.setattr(mod, "UserOper", lambda: _fake_user_oper(fake_users))
    sent: List[Dict[str, Any]] = []
    plugin.post_message = lambda **kwargs: sent.append(kwargs)

    plugin._push_period_report("week")

    by_user = {item["username"]: item for item in sent}
    assert set(by_user) == {"warzook", "Alice", "admin"}
    assert by_user["warzook"]["title"].startswith("🎬 观影周报")
    assert by_user["warzook"]["rich_content"].title == by_user["warzook"]["title"]
    assert "【本周概览】" in by_user["warzook"]["text"]
    assert "查看完整报告" in by_user["warzook"]["text"]
    assert by_user["warzook"]["link"] == "https://mp.example.com/#/plugins"
    # 个人数据 600 秒
    assert "10m" in by_user["warzook"]["rich_content"].blocks[2].text
    # 管理员未匹配媒体服务器用户，收到全站汇总
    admin_content = by_user["admin"]["rich_content"]
    assert "全部用户" in admin_content.blocks[0].text
    assert "1h" in admin_content.blocks[2].text
    assert "disabled" not in by_user


def test_push_period_report_skips_without_data_or_disabled(monkeypatch):
    """定时推送：无数据、未选周期或关闭开关时不发送。"""
    plugin = _make_plugin(lambda sql: (True, {"colums": [], "results": []}, ""))
    plugin._push_enabled = True
    plugin._push_periods = ["week"]
    plugin._today = lambda: date(2026, 12, 29)
    plugin._report_link = lambda: ""
    plugin._active_connection = lambda: mod.MediaConnection(
        name="Emby", type="emby", host="http://emby", api_key="key"
    )
    monkeypatch.setattr(
        mod, "UserOper", lambda: _fake_user_oper([FakeMPUser("warzook")])
    )
    sent: List[Dict[str, Any]] = []
    plugin.post_message = lambda **kwargs: sent.append(kwargs)

    plugin._push_period_report("week")
    assert sent == []

    plugin._push_period_report("day")
    assert sent == []

    plugin._push_enabled = False
    plugin._push_period_report("week")
    assert sent == []


def test_api_push_test_permissions_and_result(monkeypatch):
    """测试推送：仅管理员可用，立即发送当前周期报告。"""
    plugin = _make_plugin(_push_handler)
    plugin._push_enabled = True
    plugin._push_periods = ["week"]
    plugin._today = lambda: date(2026, 12, 29)
    plugin._report_link = lambda: "https://mp.example.com/#/plugins"
    plugin._active_connection = lambda: mod.MediaConnection(
        name="Emby", type="emby", host="http://emby", api_key="key"
    )
    monkeypatch.setattr(mod, "UserOper", lambda: _fake_user_oper([]))
    sent: List[Dict[str, Any]] = []
    plugin.post_message = lambda **kwargs: sent.append(kwargs)

    plugin._resolve_identity = staticmethod(lambda token: ("Alice", False))
    with pytest.raises(HTTPException) as exc:
        plugin.api_push_test(FakeToken(), payload={"period": "week"})
    assert exc.value.status_code == 403

    plugin._resolve_identity = staticmethod(lambda token: ("admin", True))
    result = plugin.api_push_test(FakeToken(), payload={"period": "week"})
    data = result["data"]
    assert data["sent"] is True
    assert data["period"] == "week"
    assert data["viewer"] == "全部用户"
    assert len(sent) == 1 and sent[0]["username"] == "admin"
    assert sent[0]["rich_content"].title.startswith("🎬 观影周报")


# ------------------------------------------------------------------ 推送长图（方案 B）


def _jpeg_bytes(color=(30, 60, 90), size=(60, 90)):
    """生成一张合法的 JPEG 字节，用于模拟媒体服务器海报。"""
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "JPEG")
    return buffer.getvalue()


def _image_module():
    """导入插件包内的长图渲染模块。"""
    import importlib

    return importlib.import_module("watchreport_test_pkg.image")


def _sample_image_data(**overrides):
    """构造一份周报长图数据（可覆盖字段）。"""
    img = _image_module()
    rng = mod.resolve_range("week", "2026-12-23", week_start=1)
    kpis = {
        "duration": {"value": 45240, "prev": 33600},
        "plays": {"value": 38, "prev": 30},
        "items": {"value": 21, "prev": 18},
        "active_days": {"value": 6, "total_days": 7},
        "avg_per_day": {"value": 6462, "prev": 4800},
    }
    trend = {
        "labels": ["周一", "周二", "周三", "周四", "周五", "周六", "周日"],
        "duration": [3600, 2700, 0, 5700, 9000, 14280, 9960],
        "count": [3, 2, 0, 4, 6, 9, 7],
    }
    types = [
        {"name": "电影", "duration": 27120},
        {"name": "剧集", "duration": 18120},
    ]
    heat = [[0] * 24 for _ in range(7)]
    heat[4][21] = 900
    heat[5][21] = 1200
    heat[5][20] = 700
    heat[6][21] = 500
    ranking = {
        "movies": [
            {"title": "沙丘 2", "item_id": "m1", "duration": 9960, "plays": 2},
            {"title": "奥本海默", "item_id": "m2", "duration": 7680, "plays": 1},
        ],
        "tvs": [
            {"title": "繁花", "item_id": "e1", "poster_item_id": "series-1", "duration": 19200, "plays": 8},
        ],
    }
    posters = {"m1": _jpeg_bytes(), "series-1": _jpeg_bytes((90, 40, 40))}
    kwargs = dict(
        period="week",
        rng=rng,
        viewer_name="张三",
        kpis=kpis,
        types=types,
        heatmap={"duration": heat},
        trend=trend,
        ranking=ranking,
        posters=posters,
        generated_at="2026.12.28 09:00 生成",
        footer_link="https://mp.example.com/#/plugins",
    )
    kwargs.update(overrides)
    return img.build_report_image_data(**kwargs)


def test_image_range_text_and_caption():
    """长图头部紧凑周期文案与图片推送导语文案。"""
    assert notify.image_range_text("day", mod.resolve_range("day", "2026-12-29")) == "12.29"
    assert notify.image_range_text("week", mod.resolve_range("week", "2026-12-23")) == "12.21 – 12.27"
    assert (
        notify.image_range_text("week", mod.resolve_range("week", "2026-12-30"))
        == "2026.12.28 – 2027.01.03"
    )
    assert notify.image_range_text("month", mod.resolve_range("month", "2026-11-15")) == "2026 年 11 月"
    assert notify.image_range_text("year", mod.resolve_range("year", "2026-06-01")) == "2026 年"
    caption = notify.build_image_caption(
        "week", "张三", {"duration": {"value": 45240, "prev": 33600}}
    )
    assert caption == "张三 · 这周看了 12 小时 34 分，比上周多看了 3 小时 14 分。"


def test_build_report_image_data():
    """长图数据：标题、KPI、趋势、榜单、偏好与页脚文案。"""
    data = _sample_image_data()
    assert data.period == "week"
    assert data.title == "观影周报"
    assert data.range_text == "12.21 – 12.27"
    assert data.viewer == "张三"
    assert "12 小时 34 分" in data.lead
    assert data.trend_sub == "按天 · 观看时长"
    assert [card["label"] for card in data.kpis] == ["观影时长", "播放次数", "观看条目", "活跃天数"]
    assert data.kpis[0] == {"label": "观影时长", "value": "12h 34m", "sub": "较上周 +35%", "positive": True}
    assert data.kpis[1]["sub"] == "日均 5.4 次"
    assert data.kpis[2]["value"] == "21"
    assert data.kpis[3]["value"] == "6 / 7"
    assert len(data.movies) == 2 and data.movies[0]["poster"] is not None
    assert data.tvs[0]["title"] == "繁花" and data.tvs[0]["poster"] is not None
    assert data.prefs[0] == ("黄金时段", "周六 21:00–22:00")
    assert data.prefs[1] == ("最投入的一天", "周六 · 3h 58m")
    assert data.prefs[2] == ("最爱类型", "电影 · 60%")
    assert data.footer_link == "查看完整报告 · mp.example.com"

    day_data = _sample_image_data(period="day", rng=mod.resolve_range("day", "2026-12-29"))
    assert day_data.title == "观影日报"
    assert day_data.trend_sub == "按小时 · 观看时长"
    assert day_data.prefs[1][0] == "最投入的时段"
    year_data = _sample_image_data(period="year", rng=mod.resolve_range("year", "2026-06-01"))
    assert year_data.title == "年度观影报告"
    assert year_data.trend_sub == "按月 · 观看时长"


def test_report_image_render_jpeg():
    """长图渲染：输出 1080 宽 JPEG，缺海报 / 空数据 / 日报 24 小时都能渲染。"""
    import io

    from PIL import Image

    img = _image_module()
    data = _sample_image_data()
    content = img.render_report_image(data)
    assert content[:2] == b"\xff\xd8"
    image = Image.open(io.BytesIO(content))
    assert image.size[0] == 1080
    assert image.size[1] > 1800
    assert len(content) > 20 * 1024

    # 没有海报字节时退回占位卡；没有榜单 / 偏好时高度缩短
    bare = _sample_image_data(posters={})
    bare_image = Image.open(io.BytesIO(img.render_report_image(bare)))
    assert bare_image.size[0] == 1080

    empty = _sample_image_data(
        ranking={"movies": [], "tvs": []},
        types=[],
        heatmap={"duration": []},
        trend={"labels": [], "duration": []},
        posters={},
    )
    empty_image = Image.open(io.BytesIO(img.render_report_image(empty)))
    assert empty_image.size[0] == 1080
    assert empty_image.size[1] < image.size[1]

    # 日报 24 根柱子
    day_rng = mod.resolve_range("day", "2026-12-29")
    day = _sample_image_data(
        period="day",
        rng=day_rng,
        trend={
            "labels": [f"{hour}时" for hour in range(24)],
            "duration": [600 if hour == 21 else 0 for hour in range(24)],
        },
    )
    day_image = Image.open(io.BytesIO(img.render_report_image(day)))
    assert day_image.size[0] == 1080


def test_poster_text_scrim_and_shadow():
    """海报文字可读性：亮色海报底部强压暗，片名与时长带模糊投影。"""
    import io

    from PIL import Image

    img = _image_module()
    renderer = img.ReportImageRenderer(_sample_image_data())
    buffer = io.BytesIO()
    Image.new("RGB", (250, 375), (255, 255, 255)).save(buffer, "JPEG")
    art = renderer.draw_poster(
        {
            "title": "亮色海报",
            "duration": 3600,
            "plays": 2,
            "poster": buffer.getvalue(),
        },
        1,
        250,
        375,
    ).convert("RGB")
    # 顶部保持海报原色，底部被强压暗到接近黑色
    assert min(art.getpixel((240, 10))) > 190
    assert max(art.getpixel((12, 370))) < 80


def test_compact_image_render():
    """精简推送图：1200×675 横版 JPEG，合并电影/剧集取 Top 3，空榜单也能出图。"""
    import io

    from PIL import Image

    img = _image_module()
    data = _sample_image_data()
    renderer = img.CompactImageRenderer(data)
    top, label = renderer.compact_top()
    assert [item["title"] for item in top] == ["繁花", "沙丘 2", "奥本海默"]
    assert label == "剧集 · 电影"

    content = img.render_compact_image(data)
    assert content[:2] == b"\xff\xd8"
    image = Image.open(io.BytesIO(content))
    assert image.size == (1200, 675)
    assert len(content) > 15 * 1024

    # 只有剧集时副标题只显示剧集；榜单为空时退回占位提示
    tv_only = _sample_image_data(ranking={"movies": [], "tvs": data.tvs}, posters={})
    top_only, label_only = img.CompactImageRenderer(tv_only).compact_top()
    assert [item["title"] for item in top_only] == ["繁花"]
    assert label_only == "剧集"

    empty = _sample_image_data(ranking={"movies": [], "tvs": []}, posters={})
    empty_image = Image.open(io.BytesIO(img.render_compact_image(empty)))
    assert empty_image.size == (1200, 675)


def test_publish_image_and_anonymous_endpoint(tmp_path):
    """长图发布：写入数据目录并返回匿名 token 地址，端点校验 token 与过期时间。"""
    plugin = _make_plugin()
    plugin._image_dir = lambda: tmp_path
    plugin._public_base = lambda: "https://mp.example.com"
    plugin._plugin_id = lambda: "WatchReport"

    content = b"\xff\xd8\xfffake-jpeg"
    url = plugin._publish_image(content, "abc123def456")
    assert url.startswith("https://mp.example.com/api/v1/plugin/WatchReport/image/")
    # 地址不能带图片后缀，避免被反代按静态资源规则拦截
    assert not url.endswith((".jpg", ".png", ".webp"))
    token = url.rsplit("/", 1)[-1]
    assert len(token) >= 16
    assert (tmp_path / "abc123def456.jpg").read_bytes() == content

    response = plugin.api_image(token)
    assert response.body == content
    assert response.media_type == "image/jpeg"
    # 兼容历史带 .jpg 后缀的地址
    assert plugin.api_image(token + ".jpg").body == content

    # 相同摘要复用同一文件
    url2 = plugin._publish_image(content, "abc123def456")
    assert url2 != url

    with pytest.raises(HTTPException) as exc:
        plugin.api_image("short")
    assert exc.value.status_code == 404

    with pytest.raises(HTTPException) as exc:
        plugin.api_image("unknown-token-123")
    assert exc.value.status_code == 404

    # 过期 token 失效
    plugin._image_tokens[token] = ("abc123def456.jpg", 0.0)
    with pytest.raises(HTTPException) as exc:
        plugin.api_image(token)
    assert exc.value.status_code == 404

    # 未配置外网域名时不发布
    plugin._public_base = lambda: ""
    assert plugin._publish_image(content, "abc123def456") == ""


def test_send_push_with_report_image_and_fallback(tmp_path):
    """开启长图时发送图片消息（无 rich_content）；无外网域名时退回文字富文本。"""
    import io

    from PIL import Image

    plugin = _make_plugin(_push_handler)
    plugin._image_dir = lambda: tmp_path
    plugin._public_base = lambda: "https://mp.example.com"
    plugin._plugin_id = lambda: "WatchReport"
    sent: List[Dict[str, Any]] = []
    plugin.post_message = lambda **kwargs: sent.append(kwargs)
    connection = mod.MediaConnection(name="Emby", type="emby", host="http://emby", api_key="key")
    client = FakeClient(_push_handler)
    rng = mod.resolve_range("week", "2026-12-23", week_start=1)

    assert plugin._send_push_for("week", rng, client, connection, "u1", "张三", "warzook", "https://mp.example.com/#/plugins")
    assert len(sent) == 1
    message = sent[0]
    assert message["title"].startswith("🎬 观影周报")
    assert message["image"].startswith("https://mp.example.com/api/v1/plugin/WatchReport/image/")
    assert "rich_content" not in message
    assert message["text"].startswith("张三 · 这周看了")
    assert "查看完整报告" not in message["text"]
    files = list(tmp_path.glob("*.jpg"))
    assert len(files) == 1
    assert files[0].read_bytes()[:2] == b"\xff\xd8"

    # 未配置外网域名：退回原来的富文本消息
    plugin._public_base = lambda: ""
    sent.clear()
    assert plugin._send_push_for("week", rng, client, connection, "u1", "张三", "warzook", "https://mp.example.com/#/plugins")
    assert len(sent) == 1
    assert sent[0]["rich_content"].title == sent[0]["title"]
    assert "image" not in sent[0]

    # 关闭长图开关：同样走富文本
    plugin._push_image = False
    sent.clear()
    plugin._public_base = lambda: "https://mp.example.com"
    assert plugin._send_push_for("week", rng, client, connection, "u1", "张三", "warzook", "")
    assert len(sent) == 1
    assert "image" not in sent[0]
    assert sent[0]["rich_content"].title.startswith("🎬 观影周报")

    # 开启精简推送图：改为发送 1200×675 横版精简图，且与完整长图分别缓存
    plugin._push_image = True
    plugin._push_compact = True
    sent.clear()
    assert plugin._send_push_for("week", rng, client, connection, "u1", "张三", "warzook", "https://mp.example.com/#/plugins")
    assert len(sent) == 1
    assert sent[0]["image"].startswith("https://mp.example.com/api/v1/plugin/WatchReport/image/")
    assert "rich_content" not in sent[0]
    files = sorted(tmp_path.glob("*.jpg"))
    assert len(files) == 2
    sizes = {Image.open(io.BytesIO(path.read_bytes())).size for path in files}
    assert (1200, 675) in sizes
    assert any(width == 1080 for width, _ in sizes)


def test_push_config_image_toggle():
    """长图开关默认开启可显式关闭；精简推送图开关默认关闭可显式开启。"""
    plugin = _make_plugin()
    plugin.init_plugin({"enabled": True, "push_enabled": True, "push_periods": ["week"]})
    assert plugin._push_image is True
    assert plugin._push_compact is False
    plugin.init_plugin({"enabled": True, "push_enabled": True, "push_periods": ["week"], "push_image": False})
    assert plugin._push_image is False
    plugin.init_plugin(
        {
            "enabled": True,
            "push_enabled": True,
            "push_periods": ["week"],
            "push_compact": True,
        }
    )
    assert plugin._push_compact is True
    form_defaults = plugin.get_form()[1]
    assert form_defaults["push_compact"] is False


def test_dashboard_hook_declares_overview_widget():
    """首页小组件：启用且开关开启时声明元信息，返回 Vue 模式三元组（elements=None）。"""
    plugin = _make_plugin()
    plugin._default_period = "week"
    plugin._cache_ttl = 300
    assert plugin.get_dashboard_meta() == [{"key": "overview", "name": "观影报告 · 概览"}]
    cols, attrs, elements = plugin.get_dashboard("overview")
    assert cols == {"cols": 12, "sm": 8, "md": 6}
    assert attrs["title"] == "观影报告 · 概览"
    assert attrs["refresh"] == 300
    assert "周" in attrs["subtitle"]
    assert elements is None
    assert plugin.get_dashboard("other") is None


def test_dashboard_hook_respects_enabled_and_toggle():
    """插件未启用或关闭首页小组件开关时不声明、不返回小组件。"""
    plugin = _make_plugin()
    plugin._show_dashboard = False
    assert plugin.get_dashboard_meta() is None
    assert plugin.get_dashboard("overview") is None
    plugin._show_dashboard = True
    plugin._enabled = False
    assert plugin.get_dashboard_meta() is None
    assert plugin.get_dashboard() is None


def test_dashboard_config_toggle_defaults():
    """首页小组件开关默认开启，可显式关闭。"""
    plugin = _make_plugin()
    plugin.init_plugin({"enabled": True})
    assert plugin._show_dashboard is True
    plugin.init_plugin({"enabled": True, "show_dashboard": False})
    assert plugin._show_dashboard is False
    assert plugin.get_form()[1]["show_dashboard"] is True
