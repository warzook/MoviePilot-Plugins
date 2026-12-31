"""
观影报告的周期边界计算、SQL 构造与结果聚合。

只负责纯计算，不访问网络与宿主运行时，便于单元测试。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date as DateType
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

PERIODS: Tuple[str, ...] = ("day", "week", "month", "year")
WEEKDAY_NAMES: Tuple[str, ...] = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
TYPE_NAMES: Dict[str, str] = {
    "movie": "电影",
    "episode": "剧集",
    "audio": "音乐",
    "music": "音乐",
}
TREND_GRANULARITY: Dict[str, str] = {
    "day": "hour",
    "week": "day",
    "month": "day",
    "year": "month",
}


@dataclass(frozen=True)
class PeriodRange:
    """一个统计周期的起止时间、环比周期与趋势分桶定义。"""

    period: str
    anchor_date: DateType
    start: datetime
    end: datetime
    prev_start: datetime
    prev_end: datetime
    days: int
    label: str
    prev_label: str
    granularity: str
    trend_keys: Tuple[str, ...]
    trend_labels: Tuple[str, ...]


def normalize_period(value: Any, default: str = "month") -> str:
    """把外部传入的周期值归一为 day/week/month/year。"""
    period = str(value or "").strip().lower()
    return period if period in PERIODS else default


def normalize_week_start(value: Any) -> int:
    """把周起始日归一为 1(周一)~7(周日)，非法值回退周一。"""
    try:
        week_start = int(value)
    except (TypeError, ValueError):
        return 1
    if week_start < 1 or week_start > 7:
        return 1
    return week_start


def parse_anchor_date(value: Any, fallback: DateType) -> DateType:
    """解析 YYYY-MM-DD 日期，空值或非法格式回退到 fallback。"""
    text = str(value or "").strip()
    if not text:
        return fallback
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return fallback


def _month_start(day: DateType) -> DateType:
    """返回所在月份的第一天。"""
    return day.replace(day=1)


def _add_months(day: DateType, months: int) -> DateType:
    """在月份维度上加减，返回目标月第一天。"""
    total = day.year * 12 + (day.month - 1) + months
    year, month = divmod(total, 12)
    return DateType(year, month + 1, 1)


def _as_datetime(day: DateType) -> datetime:
    """把日期转换为当天零点的无时区时间，供 SQL 字符串比较。"""
    return datetime(day.year, day.month, day.day)


def _format_label(period: str, start: datetime, end: datetime) -> str:
    """按周期生成中文区间标签。"""
    last = (end - timedelta(days=1)).date()
    if period == "day":
        return f"{start.year}年{start.month:02d}月{start.day:02d}日"
    if period == "week":
        if start.year == last.year and start.month == last.month:
            return f"{start.year}年{start.month:02d}月{start.day:02d}日 – {last.day:02d}日"
        return (
            f"{start.year}年{start.month:02d}月{start.day:02d}日 – "
            f"{last.year}年{last.month:02d}月{last.day:02d}日"
        )
    if period == "month":
        return f"{start.year}年{start.month:02d}月"
    return f"{start.year}年"


def _build_trend_buckets(
    period: str, start: datetime, end: datetime
) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """按周期粒度生成趋势分桶键与展示标签。"""
    if period == "day":
        keys = tuple(str(hour) for hour in range(24))
        labels = tuple(f"{hour}时" for hour in range(24))
        return keys, labels
    if period == "year":
        keys = tuple(f"{start.year}-{month:02d}" for month in range(1, 13))
        labels = tuple(f"{month}月" for month in range(1, 13))
        return keys, labels
    keys_list: List[str] = []
    labels_list: List[str] = []
    cursor = start.date()
    last = (end - timedelta(days=1)).date()
    while cursor <= last:
        keys_list.append(cursor.strftime("%Y-%m-%d"))
        if period == "week":
            labels_list.append(WEEKDAY_NAMES[cursor.weekday()])
        else:
            labels_list.append(f"{cursor.day}日")
        cursor += timedelta(days=1)
    return tuple(keys_list), tuple(labels_list)


def resolve_range(
    period: Any,
    date_str: Any = None,
    *,
    week_start: Any = 1,
    now: Optional[datetime] = None,
) -> PeriodRange:
    """
    计算指定周期、指定日期的统计区间及环比区间。

    :param period: day/week/month/year
    :param date_str: YYYY-MM-DD 锚点日期，缺省取 now 当天
    :param week_start: 周起始日，1=周一 ... 7=周日
    :param now: 当前时间（测试可注入）
    :return: 周期区间对象
    """
    normalized = normalize_period(period)
    current = now or datetime.now()
    anchor = parse_anchor_date(date_str, current.date())
    week_start = normalize_week_start(week_start)

    if normalized == "day":
        start_day = anchor
        end_day = anchor + timedelta(days=1)
        prev_start_day = anchor - timedelta(days=1)
        prev_end_day = anchor
    elif normalized == "week":
        offset = (anchor.weekday() - (week_start - 1)) % 7
        start_day = anchor - timedelta(days=offset)
        end_day = start_day + timedelta(days=7)
        prev_start_day = start_day - timedelta(days=7)
        prev_end_day = start_day
    elif normalized == "month":
        start_day = _month_start(anchor)
        end_day = _add_months(start_day, 1)
        prev_start_day = _add_months(start_day, -1)
        prev_end_day = start_day
    else:
        start_day = DateType(anchor.year, 1, 1)
        end_day = DateType(anchor.year + 1, 1, 1)
        prev_start_day = DateType(anchor.year - 1, 1, 1)
        prev_end_day = start_day

    start = _as_datetime(start_day)
    end = _as_datetime(end_day)
    prev_start = _as_datetime(prev_start_day)
    prev_end = _as_datetime(prev_end_day)
    trend_keys, trend_labels = _build_trend_buckets(normalized, start, end)
    return PeriodRange(
        period=normalized,
        anchor_date=anchor,
        start=start,
        end=end,
        prev_start=prev_start,
        prev_end=prev_end,
        days=(end_day - start_day).days,
        label=_format_label(normalized, start, end),
        prev_label=_format_label(normalized, prev_start, prev_end),
        granularity=TREND_GRANULARITY[normalized],
        trend_keys=trend_keys,
        trend_labels=trend_labels,
    )


def sql_quote(value: Any) -> str:
    """转义 SQL 字符串字面量中的单引号。"""
    return str(value).replace("'", "''")


def _sql_datetime(value: datetime) -> str:
    """把无时区时间格式化为 PlaybackActivity 使用的比较字符串。"""
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _where(
    start: datetime,
    end: datetime,
    user_id: Optional[str] = None,
    exclude_users: bool = True,
    exclude_items: Optional[Iterable[str]] = None,
    min_duration: int = 0,
) -> str:
    """拼装公共 WHERE 条件（半开区间 + 可选用户 + 排除隐藏用户、黑名单条目与过短播放）。"""
    clauses = [
        f"DateCreated >= '{_sql_datetime(start)}'",
        f"DateCreated < '{_sql_datetime(end)}'",
    ]
    if user_id:
        clauses.append(f"UserId = '{sql_quote(user_id)}'")
    if exclude_users:
        clauses.append("UserId NOT IN (SELECT UserId FROM UserList)")
    excluded = sorted(
        {str(item).strip() for item in (exclude_items or []) if str(item or "").strip()}
    )
    if excluded:
        quoted = ", ".join(f"'{sql_quote(item)}'" for item in excluded)
        clauses.append(f"ItemId NOT IN ({quoted})")
    try:
        threshold = int(min_duration or 0)
    except (TypeError, ValueError):
        threshold = 0
    if threshold > 0:
        # 只统计有效观看时长达到阈值的记录，过滤误点 / 试看等只播了一两分钟的痕迹
        clauses.append(f"(PlayDuration - PauseDuration) >= {threshold}")
    return " AND ".join(clauses)


def build_summary_sql(
    start: datetime,
    end: datetime,
    user_id: Optional[str] = None,
    exclude_users: bool = True,
    exclude_items: Optional[Iterable[str]] = None,
    min_duration: int = 0,
) -> str:
    """构造汇总指标查询：播放次数、条目数、活跃天数与总时长。"""
    return (
        "SELECT COUNT(1) AS plays, "
        "COUNT(DISTINCT ItemId) AS items, "
        "COUNT(DISTINCT strftime('%Y-%m-%d', DateCreated)) AS active_days, "
        "SUM(PlayDuration - PauseDuration) AS duration "
        "FROM PlaybackActivity "
        f"WHERE {_where(start, end, user_id, exclude_users, exclude_items, min_duration)}"
    )


def build_trend_sql(
    rng: PeriodRange,
    user_id: Optional[str] = None,
    exclude_users: bool = True,
    exclude_items: Optional[Iterable[str]] = None,
    min_duration: int = 0,
) -> str:
    """构造趋势查询：日按小时、周/月按天、年按月分桶。"""
    if rng.granularity == "hour":
        bucket = "strftime('%H', DateCreated)"
    elif rng.granularity == "month":
        bucket = "strftime('%Y-%m', DateCreated)"
    else:
        bucket = "strftime('%Y-%m-%d', DateCreated)"
    return (
        f"SELECT {bucket} AS bucket, "
        "COUNT(1) AS plays, "
        "SUM(PlayDuration - PauseDuration) AS duration "
        "FROM PlaybackActivity "
        f"WHERE {_where(rng.start, rng.end, user_id, exclude_users, exclude_items, min_duration)} "
        "GROUP BY bucket ORDER BY bucket"
    )


def build_heatmap_sql(
    rng: PeriodRange,
    user_id: Optional[str] = None,
    exclude_users: bool = True,
    exclude_items: Optional[Iterable[str]] = None,
    min_duration: int = 0,
) -> str:
    """构造 7×24 时段热力查询（SQLite %w：0=周日）。"""
    return (
        "SELECT CAST(strftime('%w', DateCreated) AS INTEGER) AS w, "
        "CAST(strftime('%H', DateCreated) AS INTEGER) AS h, "
        "COUNT(1) AS plays, "
        "SUM(PlayDuration - PauseDuration) AS duration "
        "FROM PlaybackActivity "
        f"WHERE {_where(rng.start, rng.end, user_id, exclude_users, exclude_items, min_duration)} "
        "GROUP BY w, h"
    )


def build_types_sql(
    rng: PeriodRange,
    user_id: Optional[str] = None,
    exclude_users: bool = True,
    exclude_items: Optional[Iterable[str]] = None,
    min_duration: int = 0,
) -> str:
    """构造媒体类型分布查询。"""
    return (
        "SELECT ItemType AS item_type, "
        "COUNT(1) AS plays, "
        "SUM(PlayDuration - PauseDuration) AS duration "
        "FROM PlaybackActivity "
        f"WHERE {_where(rng.start, rng.end, user_id, exclude_users, exclude_items, min_duration)} "
        "GROUP BY ItemType"
    )


def build_ranking_sql(
    rng: PeriodRange,
    user_id: Optional[str] = None,
    exclude_users: bool = True,
    limit: int = 200,
    exclude_items: Optional[Iterable[str]] = None,
    min_duration: int = 0,
) -> str:
    """构造电影/剧集排行查询，取较宽候选集后再在内存中归并剧集。"""
    safe_limit = max(1, min(int(limit or 200), 500))
    return (
        "SELECT ItemId AS item_id, ItemType AS item_type, ItemName AS item_name, "
        "COUNT(1) AS plays, "
        "SUM(PlayDuration - PauseDuration) AS duration "
        "FROM PlaybackActivity "
        f"WHERE {_where(rng.start, rng.end, user_id, exclude_users, exclude_items, min_duration)} "
        "AND ItemType IN ('Movie', 'Episode') "
        "GROUP BY ItemId, ItemType, ItemName "
        f"ORDER BY duration DESC LIMIT {safe_limit}"
    )


def build_users_sql(
    rng: PeriodRange,
    exclude_users: bool = True,
    exclude_items: Optional[Iterable[str]] = None,
    min_duration: int = 0,
) -> str:
    """构造按用户汇总的查询。"""
    return (
        "SELECT UserId AS user_id, "
        "COUNT(1) AS plays, "
        "SUM(PlayDuration - PauseDuration) AS duration "
        "FROM PlaybackActivity "
        f"WHERE {_where(rng.start, rng.end, None, exclude_users, exclude_items, min_duration)} "
        "GROUP BY UserId ORDER BY duration DESC"
    )


def build_items_sql(
    rng: PeriodRange,
    user_id: Optional[str] = None,
    exclude_users: bool = True,
    exclude_items: Optional[Iterable[str]] = None,
    min_duration: int = 0,
) -> str:
    """构造周期内出现过的条目清单，用于解析所属媒体库并应用黑名单。"""
    return (
        "SELECT DISTINCT ItemId AS item_id, ItemType AS item_type "
        "FROM PlaybackActivity "
        f"WHERE {_where(rng.start, rng.end, user_id, exclude_users, exclude_items, min_duration)}"
    )


def build_probe_sql() -> str:
    """构造用于探测 Playback Report 是否可用的轻量查询。"""
    return "SELECT DateCreated FROM PlaybackActivity LIMIT 1"


def parse_payload(
    payload: Any, expected_columns: Iterable[str]
) -> Tuple[bool, List[Dict[str, Any]], str]:
    """
    把 Playback Report 的返回体解析为小写列名的字典列表。

    :param payload: submit_custom_query 返回的 JSON 对象
    :param expected_columns: 列名缺失时的兜底列顺序
    :return: (是否成功, 行字典列表, 错误信息)
    """
    if not isinstance(payload, dict):
        return False, [], "返回数据格式错误"
    columns = payload.get("colums")
    if columns is None:
        columns = payload.get("columns")
    results = payload.get("results")
    if results is None:
        message = payload.get("message") or "未返回观影数据"
        return False, [], str(message)
    if not isinstance(results, list):
        return False, [], "返回数据格式错误"
    fallback = [str(name) for name in expected_columns]
    column_names = [str(name) for name in columns] if isinstance(columns, list) and columns else fallback
    rows: List[Dict[str, Any]] = []
    for row in results:
        if isinstance(row, dict):
            rows.append({str(key).lower(): value for key, value in row.items()})
            continue
        if not isinstance(row, (list, tuple)):
            continue
        names = column_names if len(column_names) == len(row) else fallback
        if len(names) != len(row):
            continue
        rows.append({name.lower(): row[index] for index, name in enumerate(names)})
    return True, rows, ""


def _to_int(value: Any) -> int:
    """把聚合值转换为非负整数。"""
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return 0
    return max(number, 0)


def _norm_bucket(value: Any, granularity: str) -> str:
    """把 SQL 分桶值归一为趋势键格式。"""
    text = str(value or "")
    if granularity == "hour":
        try:
            return str(int(text))
        except ValueError:
            return ""
    if granularity == "month":
        return text[:7]
    return text[:10]


def aggregate_trend(
    rows: Iterable[Dict[str, Any]], rng: PeriodRange
) -> Dict[str, List[Any]]:
    """把趋势查询结果填充为与分桶等长的时长/次数序列。"""
    index_by_key = {key: index for index, key in enumerate(rng.trend_keys)}
    duration = [0] * len(rng.trend_keys)
    count = [0] * len(rng.trend_keys)
    for row in rows:
        key = _norm_bucket(row.get("bucket"), rng.granularity)
        index = index_by_key.get(key)
        if index is None:
            continue
        duration[index] += _to_int(row.get("duration"))
        count[index] += _to_int(row.get("plays"))
    return {
        "labels": list(rng.trend_labels),
        "duration": duration,
        "count": count,
    }


def aggregate_heatmap(rows: Iterable[Dict[str, Any]]) -> Dict[str, List[List[int]]]:
    """把热力查询结果归并为「周一..周日 × 0..23 时」矩阵。"""
    duration = [[0] * 24 for _ in range(7)]
    count = [[0] * 24 for _ in range(7)]
    for row in rows:
        weekday = _to_int(row.get("w")) % 7
        hour = _to_int(row.get("h"))
        if hour > 23:
            continue
        # SQLite %w：0=周日；转换为周一=0、周日=6
        monday_index = (weekday + 6) % 7
        duration[monday_index][hour] += _to_int(row.get("duration"))
        count[monday_index][hour] += _to_int(row.get("plays"))
    return {"duration": duration, "count": count}


def aggregate_types(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """汇总媒体类型分布，按播放时长倒序。"""
    merged: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        key = str(row.get("item_type") or "other").strip().lower() or "other"
        entry = merged.setdefault(
            key,
            {
                "key": key,
                "name": TYPE_NAMES.get(key, "其他"),
                "duration": 0,
                "plays": 0,
            },
        )
        entry["duration"] += _to_int(row.get("duration"))
        entry["plays"] += _to_int(row.get("plays"))
    return sorted(merged.values(), key=lambda item: item["duration"], reverse=True)


def aggregate_ranking(
    rows: Iterable[Dict[str, Any]], limit: int = 5
) -> Dict[str, List[Dict[str, Any]]]:
    """把条目排行按电影、剧集归并，剧集按「剧名」合并多集播放记录。"""
    safe_limit = max(1, min(int(limit or 5), 20))
    movies: Dict[str, Dict[str, Any]] = {}
    tvs: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        item_id = str(row.get("item_id") or "").strip()
        item_type = str(row.get("item_type") or "").strip().lower()
        name = str(row.get("item_name") or "").strip()
        if not item_id or not name:
            continue
        plays = _to_int(row.get("plays"))
        duration = _to_int(row.get("duration"))
        if item_type == "movie":
            key = name
            bucket = movies
        elif item_type == "episode":
            key = name.split(" - ")[0].strip() if " - " in name else name
            bucket = tvs
        else:
            continue
        entry = bucket.get(key)
        if entry is None:
            bucket[key] = {
                "title": key,
                "item_id": item_id,
                "plays": plays,
                "duration": duration,
            }
        else:
            entry["plays"] += plays
            entry["duration"] += duration
            if duration > entry.get("_best", -1):
                entry["item_id"] = item_id
        bucket[key]["_best"] = max(bucket[key].get("_best", -1), duration)
    result: Dict[str, List[Dict[str, Any]]] = {}
    for name, bucket in (("movies", movies), ("tvs", tvs)):
        items = sorted(
            bucket.values(), key=lambda item: (item["duration"], item["plays"]), reverse=True
        )[:safe_limit]
        result[name] = [
            {
                "title": item["title"],
                "item_id": item["item_id"],
                "plays": item["plays"],
                "duration": item["duration"],
            }
            for item in items
        ]
    return result


def aggregate_users(
    rows: Iterable[Dict[str, Any]],
    users_map: Optional[Dict[str, str]] = None,
    limit: int = 30,
) -> List[Dict[str, Any]]:
    """把按用户汇总结果映射为可展示的用户排行。"""
    names = users_map or {}
    safe_limit = max(1, min(int(limit or 30), 100))
    result: List[Dict[str, Any]] = []
    for row in rows:
        user_id = str(row.get("user_id") or "").strip()
        if not user_id:
            continue
        result.append(
            {
                "user_id": user_id,
                "name": names.get(user_id, user_id),
                "plays": _to_int(row.get("plays")),
                "duration": _to_int(row.get("duration")),
            }
        )
    result.sort(key=lambda item: (item["duration"], item["plays"]), reverse=True)
    return result[:safe_limit]


def parse_summary(rows: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    """从汇总查询结果中读取总时长、播放次数、条目数与活跃天数。"""
    for row in rows:
        return {
            "duration": _to_int(row.get("duration")),
            "plays": _to_int(row.get("plays")),
            "items": _to_int(row.get("items")),
            "active_days": _to_int(row.get("active_days")),
        }
    return {"duration": 0, "plays": 0, "items": 0, "active_days": 0}


def build_kpis(
    current: Dict[str, int],
    previous: Dict[str, int],
    rng: PeriodRange,
) -> Dict[str, Dict[str, Any]]:
    """组合当前周期与上一周期数据，生成 KPI 原始数值（秒/次/个）。"""
    days = max(rng.days, 1)
    prev_days = max((rng.prev_end - rng.prev_start).days, 1)
    return {
        "duration": {"value": current["duration"], "prev": previous["duration"]},
        "plays": {"value": current["plays"], "prev": previous["plays"]},
        "items": {"value": current["items"], "prev": previous["items"]},
        "active_days": {"value": current["active_days"], "total_days": days},
        "avg_per_day": {
            "value": current["duration"] / days,
            "prev": previous["duration"] / prev_days,
        },
    }
