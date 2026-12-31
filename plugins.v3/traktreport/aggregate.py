"""
Trakt 观影报告的周期边界与纯计算聚合。

只负责纯计算，不访问网络、SQLite 与宿主运行时，便于单元测试。
Trakt 没有实际播放秒数，时长为按标称 runtime 估算的值；因此排行榜、类型分布
与用户排行统一以「播放次数 plays」为第一排序键，避免估算时长带偏排名。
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
    """把日期转换为当天零点的无时区时间，供字符串比较。"""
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


def _to_int(value: Any) -> int:
    """把聚合值转换为非负整数。"""
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return 0
    return max(number, 0)


def _norm_bucket(value: Any, granularity: str) -> str:
    """把分桶值归一为趋势键格式。"""
    text = str(value or "")
    if granularity == "hour":
        try:
            return str(int(text))
        except ValueError:
            return ""
    if granularity == "month":
        return text[:7]
    return text[:10]


def filter_rows(
    rows: Iterable[Dict[str, Any]],
    start: datetime,
    end: datetime,
    exclude_items: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """按半开区间与条目黑名单筛选播放事实行。"""
    start_text = start.strftime("%Y-%m-%d %H:%M:%S")
    end_text = end.strftime("%Y-%m-%d %H:%M:%S")
    excluded = {
        str(item).strip() for item in (exclude_items or []) if str(item or "").strip()
    }
    result: List[Dict[str, Any]] = []
    for row in rows or []:
        date_text = str(row.get("watched_at_local") or row.get("DateCreated") or "")
        if not start_text <= date_text < end_text:
            continue
        item_id = str(row.get("item_id") or row.get("ItemId") or "")
        if excluded and item_id in excluded:
            continue
        result.append(row)
    return result


def aggregate_summary(rows: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    """从播放事实行计算总时长、播放次数、去重条目数与活跃天数。"""
    plays = 0
    duration = 0
    days = set()
    items = set()
    for row in rows or []:
        plays += 1
        duration += _to_int(row.get("duration"))
        date_text = str(row.get("watched_at_local") or row.get("DateCreated") or "")
        if len(date_text) >= 10:
            days.add(date_text[:10])
        item_id = str(row.get("item_id") or row.get("ItemId") or "")
        if item_id:
            items.add(item_id)
    return {
        "duration": duration,
        "plays": plays,
        "items": len(items),
        "active_days": len(days),
    }


def aggregate_trend(
    rows: Iterable[Dict[str, Any]], rng: PeriodRange
) -> Dict[str, List[Any]]:
    """把播放事实填充为与分桶等长的估算时长/次数序列。"""
    index_by_key = {key: index for index, key in enumerate(rng.trend_keys)}
    duration = [0] * len(rng.trend_keys)
    count = [0] * len(rng.trend_keys)
    for row in rows or []:
        date_text = str(row.get("watched_at_local") or row.get("DateCreated") or "")
        if rng.granularity == "hour":
            bucket = date_text[11:13]
        elif rng.granularity == "month":
            bucket = date_text[:7]
        else:
            bucket = date_text[:10]
        index = index_by_key.get(_norm_bucket(bucket, rng.granularity))
        if index is None:
            continue
        duration[index] += _to_int(row.get("duration"))
        count[index] += 1
    return {
        "labels": list(rng.trend_labels),
        "duration": duration,
        "count": count,
    }


def aggregate_heatmap(rows: Iterable[Dict[str, Any]]) -> Dict[str, List[List[int]]]:
    """把播放事实归并为「周一..周日 × 0..23 时」矩阵。"""
    duration = [[0] * 24 for _ in range(7)]
    count = [[0] * 24 for _ in range(7)]
    for row in rows or []:
        date_text = str(row.get("watched_at_local") or row.get("DateCreated") or "")
        if len(date_text) < 13:
            continue
        try:
            day = datetime.strptime(date_text[:10], "%Y-%m-%d")
            hour = int(date_text[11:13])
        except ValueError:
            continue
        if hour > 23:
            continue
        monday_index = day.weekday()
        duration[monday_index][hour] += _to_int(row.get("duration"))
        count[monday_index][hour] += 1
    return {"duration": duration, "count": count}


def aggregate_types(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """汇总媒体类型分布，按播放次数倒序，估算时长次之。"""
    merged: Dict[str, Dict[str, Any]] = {}
    for row in rows or []:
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
        entry["plays"] += 1
    return sorted(
        merged.values(), key=lambda item: (item["plays"], item["duration"]), reverse=True
    )


def aggregate_ranking(
    rows: Iterable[Dict[str, Any]], limit: int = 5
) -> Dict[str, List[Dict[str, Any]]]:
    """把电影、剧集按播放次数归并排行，剧集按「剧名 - SxxExx - 单集名」合并。"""
    safe_limit = max(1, min(int(limit or 5), 20))
    movies: Dict[str, Dict[str, Any]] = {}
    tvs: Dict[str, Dict[str, Any]] = {}
    for row in rows or []:
        item_id = str(row.get("item_id") or "").strip()
        item_type = str(row.get("item_type") or "").strip().lower()
        name = str(row.get("item_name") or "").strip()
        if not item_id or not name:
            continue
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
            entry = {
                "title": key,
                "item_id": item_id,
                "tmdb_id": row.get("tmdb_id"),
                "plays": 1,
                "duration": duration,
                "_best": (1, duration),
            }
            bucket[key] = entry
        else:
            entry["plays"] += 1
            entry["duration"] += duration
        current = (entry["plays"], duration)
        if current > entry["_best"]:
            entry["item_id"] = item_id
            entry["tmdb_id"] = row.get("tmdb_id") or entry.get("tmdb_id")
            entry["_best"] = current
    result: Dict[str, List[Dict[str, Any]]] = {}
    for name, bucket in (("movies", movies), ("tvs", tvs)):
        items = sorted(
            bucket.values(),
            key=lambda item: (item["plays"], item["duration"]),
            reverse=True,
        )[:safe_limit]
        result[name] = [
            {
                "title": item["title"],
                "item_id": item["item_id"],
                "tmdb_id": item["tmdb_id"],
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
    """把播放事实按用户汇总，按播放次数倒序。"""
    names = users_map or {}
    safe_limit = max(1, min(int(limit or 30), 100))
    merged: Dict[str, Dict[str, Any]] = {}
    for row in rows or []:
        user_id = str(row.get("user_id") or "").strip()
        if not user_id:
            continue
        entry = merged.setdefault(
            user_id,
            {
                "user_id": user_id,
                "name": names.get(user_id, user_id),
                "plays": 0,
                "duration": 0,
            },
        )
        entry["plays"] += 1
        entry["duration"] += _to_int(row.get("duration"))
    result = sorted(
        merged.values(), key=lambda item: (item["plays"], item["duration"]), reverse=True
    )
    return result[:safe_limit]


def build_kpis(
    current: Dict[str, int],
    previous: Dict[str, int],
    rng: PeriodRange,
) -> Dict[str, Dict[str, Any]]:
    """组合当前周期与上一周期数据，生成 KPI 原始数值（估算秒/次/个）。"""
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


def poster_cache_key(media_type: str, item_id: Any) -> str:
    """返回带媒体类型命名空间的海报键，避免电影与剧集同数字 ID 串号。"""
    safe_id = str(item_id or "").strip()
    kind = "tv" if str(media_type or "").strip().lower() in ("tv", "episode", "show") else "movie"
    return f"{kind}:{safe_id}" if safe_id else ""


def decorate_ranking(
    ranked: Dict[str, List[Dict[str, Any]]]
) -> Dict[str, List[Dict[str, Any]]]:
    """为榜单补充媒体类型与真实 TMDB ID；无 TMDB ID 时不出海报，不用 Trakt ID 冒充。"""
    for media_type, bucket in (("movie", "movies"), ("episode", "tvs")):
        for item in ranked.get(bucket) or []:
            item["item_type"] = media_type
            item["poster_item_id"] = item.get("tmdb_id")
    return ranked
