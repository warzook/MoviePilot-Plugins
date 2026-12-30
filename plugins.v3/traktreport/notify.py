"""
观影报告推送消息的排版与定时规则。

只负责纯计算：周期标题、导语、KPI/榜单/偏好条目、富文本结构化通知
（MoviePilot NotificationContent）与纯文本回退、推送 cron 表达式。
不访问网络与宿主运行时，便于单元测试。
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    from app.schemas.message import NotificationBlock, NotificationContent
except ImportError:  # 脱离 MoviePilot 运行时做纯计算单测时的轻量替代
    from dataclasses import dataclass, field

    @dataclass
    class NotificationBlock:
        title: str = ""
        text: str = ""

    @dataclass
    class NotificationContent:
        title: str = ""
        blocks: List[NotificationBlock] = field(default_factory=list)

from .aggregate import PERIODS, PeriodRange, normalize_period, normalize_week_start

WEEKDAY_NAMES: Tuple[str, ...] = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
PERIOD_NAMES: Dict[str, str] = {
    "day": "日报",
    "week": "周报",
    "month": "月报",
    "year": "年度报告",
}
PERIOD_PHRASES: Dict[str, Dict[str, str]] = {
    "day": {"current": "昨天", "previous": "前一天", "compare": "较前一天"},
    "week": {"current": "这周", "previous": "上周", "compare": "较上周"},
    "month": {"current": "这个月", "previous": "上月", "compare": "较上月"},
    "year": {"current": "这一年", "previous": "去年", "compare": "较去年"},
}
SECTION_PREFIX: Dict[str, str] = {
    "day": "昨日",
    "week": "本周",
    "month": "本月",
    "year": "年度",
}
PEAK_LABELS: Dict[str, str] = {
    "day": "最投入的时段",
    "week": "最投入的一天",
    "month": "最投入的一天",
    "year": "最投入的月份",
}
DEFAULT_TOP_LIMIT = 3


def normalize_periods(value: Any) -> List[str]:
    """把推送周期配置（列表或逗号分隔文本）归一为有序去重列表。"""
    if isinstance(value, (list, tuple, set)):
        raw_items = [str(item) for item in value]
    else:
        raw_items = str(value or "").replace("，", ",").split(",")
    selected = {item.strip().lower() for item in raw_items if str(item or "").strip()}
    return [period for period in PERIODS if period in selected]


def normalize_push_hour(value: Any, fallback: int = 9) -> int:
    """把推送小时归一为 0~23，非法值回退默认值。"""
    try:
        hour = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(0, min(23, hour))


def build_push_cron(period: Any, hour: Any = 9, week_start: Any = 1) -> str:
    """
    生成推送任务的 cron 表达式（5 段，分 时 日 月 周）。

    推送的是刚结束的上一周期：日报每天、周报在每周起始日、月报每月 1 日、
    年报每年 1 月 1 日。
    """
    normalized = normalize_period(period)
    safe_hour = normalize_push_hour(hour)
    if normalized == "day":
        return f"0 {safe_hour} * * *"
    if normalized == "week":
        # cron 周字段：0=周日、1=周一 ... 6=周六
        dow = normalize_week_start(week_start) % 7
        return f"0 {safe_hour} * * {dow}"
    if normalized == "month":
        return f"0 {safe_hour} 1 * *"
    return f"0 {safe_hour} 1 1 *"


def _to_int(value: Any) -> int:
    """把聚合值转换为非负整数。"""
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return 0
    return max(number, 0)


def format_duration_short(seconds: Any) -> str:
    """把秒数压缩为 `12h 34m` 形式的紧凑时长。"""
    minutes = round(_to_int(seconds) / 60)
    hours, rest = divmod(minutes, 60)
    if hours > 0:
        return f"{hours}h {rest}m" if rest > 0 else f"{hours}h"
    return f"{rest}m"


def format_duration_cn(seconds: Any) -> str:
    """把秒数格式化为 `12 小时 34 分` 形式的中文时长。"""
    minutes = round(_to_int(seconds) / 60)
    hours, rest = divmod(minutes, 60)
    if hours > 0:
        return f"{hours} 小时 {rest} 分" if rest > 0 else f"{hours} 小时"
    return f"{rest} 分钟"


def format_count(value: Any) -> str:
    """格式化整数计数（千分位）。"""
    return f"{_to_int(value):,}"


def format_delta(current: Any, previous: Any) -> str:
    """返回相对上一周期的百分比变化文案；无上期数据时返回空串。"""
    cur = _to_int(current)
    prev = _to_int(previous)
    if prev <= 0:
        return ""
    pct = round((cur - prev) / prev * 100)
    if pct == 0:
        return "持平"
    return f"{pct:+d}%"


def push_title(period: Any, rng: PeriodRange) -> str:
    """按周期生成推送消息标题。"""
    normalized = normalize_period(period, rng.period)
    start = rng.start
    last = (rng.end - timedelta(days=1)).date()
    if normalized == "day":
        return f"🎬 观影日报 · {start.month}.{start.day}"
    if normalized == "week":
        if start.year == last.year:
            return (
                f"🎬 观影周报 · {start.month}.{start.day} – "
                f"{last.month}.{last.day}"
            )
        return (
            f"🎬 观影周报 · {start.year}.{start.month}.{start.day} – "
            f"{last.year}.{last.month}.{last.day}"
        )
    if normalized == "month":
        return f"🎬 观影月报 · {start.year} 年 {start.month} 月"
    return f"🎬 年度观影报告 · {start.year}"


def image_range_text(period: Any, rng: PeriodRange) -> str:
    """生成报告长图头部的紧凑周期文案（如 `12.21 – 12.27`）。"""
    normalized = normalize_period(period, rng.period)
    start = rng.start
    last = (rng.end - timedelta(days=1)).date()
    if normalized == "day":
        return f"{start.month:02d}.{start.day:02d}"
    if normalized == "week":
        if start.year == last.year:
            return f"{start.month:02d}.{start.day:02d} – {last.month:02d}.{last.day:02d}"
        return (
            f"{start.year}.{start.month:02d}.{start.day:02d} – "
            f"{last.year}.{last.month:02d}.{last.day:02d}"
        )
    if normalized == "month":
        return f"{start.year} 年 {start.month} 月"
    return f"{start.year} 年"


def build_image_caption(period: Any, viewer_name: str, kpis: Dict[str, Any]) -> str:
    """生成随长图一起发送的简短文案（一句导语，含环比）。"""
    duration = (kpis or {}).get("duration") or {}
    return build_lead(period, viewer_name, duration.get("value"), duration.get("prev"))


def build_lead(period: Any, viewer_name: str, duration: Any, prev_duration: Any) -> str:
    """生成导语：按 Trakt 标称片长估算本周期观看时长，并给出环比。"""
    normalized = normalize_period(period)
    phrase = PERIOD_PHRASES[normalized]
    current = _to_int(duration)
    previous = _to_int(prev_duration)
    if current <= 0:
        return f"{viewer_name} · {phrase['current']}还没有观影记录。"
    head = f"{viewer_name} · {phrase['current']}看了约 {format_duration_cn(current)}（按片长估算）"
    diff = current - previous
    if previous <= 0 or diff == 0:
        return f"{head}。"
    if diff > 0:
        return f"{head}，比{phrase['previous']}多约 {format_duration_cn(diff)}。"
    return f"{head}，比{phrase['previous']}少约 {format_duration_cn(-diff)}。"


def build_kpi_items(
    period: Any, kpis: Dict[str, Any], days: int
) -> List[Tuple[str, str]]:
    """生成概览 KPI 条目（标题，正文）。"""
    normalized = normalize_period(period)
    phrase = PERIOD_PHRASES[normalized]
    safe_days = max(int(days or 0), 1)

    duration = kpis.get("duration") or {}
    duration_text = format_duration_short(duration.get("value"))
    delta = format_delta(duration.get("value"), duration.get("prev"))
    if delta:
        duration_text = f"{duration_text} · {phrase['compare']} {delta}"

    plays = _to_int((kpis.get("plays") or {}).get("value"))
    plays_text = f"{format_count(plays)} 次"
    if normalized != "day":
        avg = plays / safe_days
        avg_text = f"{avg:.1f}".rstrip("0").rstrip(".") if avg < 100 else str(round(avg))
        plays_text = f"{plays_text} · 日均 {avg_text} 次"

    items = _to_int((kpis.get("items") or {}).get("value"))
    items_text = f"{format_count(items)} 部"

    entries: List[Tuple[str, str]] = [
        ("⏱ 估算时长", duration_text),
        ("▶ 观看次数", plays_text),
        ("🎞 观看条目", items_text),
    ]
    if normalized != "day":
        active = _to_int((kpis.get("active_days") or {}).get("value"))
        entries.append(("📅 活跃天数", f"{active} / {safe_days} 天"))
    return entries


def build_ranking_sections(
    ranking: Dict[str, Any], limit: int = DEFAULT_TOP_LIMIT
) -> List[Tuple[str, List[Tuple[str, str]]]]:
    """生成电影与剧集 Top 榜单分节；没有数据的榜单不返回。"""
    safe_limit = max(1, min(int(limit or DEFAULT_TOP_LIMIT), 10))
    sections: List[Tuple[str, List[Tuple[str, str]]]] = []
    for key, label in (("movies", "🎬 电影"), ("tvs", "📺 剧集")):
        rows = (ranking.get(key) or [])[:safe_limit]
        if not rows:
            continue
        items: List[Tuple[str, str]] = []
        for index, row in enumerate(rows, start=1):
            title = str(row.get("title") or "").strip()
            if not title:
                continue
            text = (
                f"{format_count(row.get('plays'))} 次 · "
                f"约 {format_duration_short(row.get('duration'))}"
            )
            items.append((f"{index}. {title}", text))
        if items:
            sections.append((f"{label} Top {len(items)}", items))
    return sections


def build_pref_items(
    period: Any,
    types: Iterable[Dict[str, Any]],
    heatmap: Dict[str, Any],
    trend: Dict[str, Any],
) -> List[Tuple[str, str]]:
    """生成观影偏好摘要：类型分布、黄金时段、最投入的时段/天/月。"""
    normalized = normalize_period(period)
    entries: List[Tuple[str, str]] = []

    type_rows = [
        (str(item.get("name") or "其他"), _to_int(item.get("plays")))
        for item in (types or [])
        if isinstance(item, dict)
    ]
    total = sum(plays for _, plays in type_rows)
    if total > 0:
        parts = [
            f"{name} {round(plays / total * 100)}%"
            for name, plays in type_rows[:3]
            if plays > 0
        ]
        if parts:
            entries.append(("类型分布", " · ".join(parts)))

    heat = (heatmap or {}).get("count") or []
    best_day, best_hour, best_value = -1, -1, 0
    for day_index, row in enumerate(heat):
        if not isinstance(row, (list, tuple)):
            continue
        for hour_index, value in enumerate(row):
            amount = _to_int(value)
            if amount > best_value:
                best_day, best_hour, best_value = day_index, hour_index, amount
    if best_value > 0 and 0 <= best_day < len(WEEKDAY_NAMES) and 0 <= best_hour < 24:
        entries.append(
            (
                "黄金时段",
                f"{WEEKDAY_NAMES[best_day]} {best_hour:02d}:00–{(best_hour + 1) % 24:02d}:00",
            )
        )

    counts = (trend or {}).get("count") or []
    labels = (trend or {}).get("labels") or []
    if counts and len(counts) == len(labels):
        best_index = max(range(len(counts)), key=lambda index: _to_int(counts[index]))
        if _to_int(counts[best_index]) > 0:
            entries.append(
                (
                    PEAK_LABELS[normalized],
                    f"{labels[best_index]} · {_to_int(counts[best_index])} 次",
                )
            )
    return entries


def _plain_section(title: str) -> str:
    """把带 emoji 的分节标题转为纯文本方括号标题。"""
    text = "".join(char for char in str(title) if char not in "🎬📺📊✨⏱▶🎞📅")
    return f"【{text.strip()}】"


def _plain_block(title: str, text: str) -> str:
    """纯文本条目：`标题：正文`。"""
    return f"{title}：{text}" if text else title


def build_push_message(
    period: Any,
    rng: PeriodRange,
    viewer_name: str,
    kpis: Dict[str, Any],
    types: Iterable[Dict[str, Any]],
    heatmap: Dict[str, Any],
    trend: Dict[str, Any],
    ranking: Dict[str, Any],
    link: str = "",
    top_limit: int = DEFAULT_TOP_LIMIT,
) -> Tuple[NotificationContent, str]:
    """
    构建一条观影报告推送消息。

    :return: (结构化富文本内容, 纯文本回退)
    """
    normalized = normalize_period(period, rng.period)
    title = push_title(normalized, rng)
    duration = kpis.get("duration") or {}
    lead = build_lead(
        normalized, viewer_name, duration.get("value"), duration.get("prev")
    )
    kpi_items = build_kpi_items(normalized, kpis, rng.days)
    ranking_sections = build_ranking_sections(ranking, top_limit)
    pref_items = build_pref_items(normalized, types, heatmap, trend)
    overview_title = f"📊 {SECTION_PREFIX[normalized]}概览"

    blocks: List[NotificationBlock] = [NotificationBlock(text=lead)]
    blocks.append(NotificationBlock(title=overview_title))
    for item_title, item_text in kpi_items:
        blocks.append(NotificationBlock(title=item_title, text=item_text))
    for section_title, items in ranking_sections:
        blocks.append(NotificationBlock(title=section_title))
        for item_title, item_text in items:
            blocks.append(NotificationBlock(title=item_title, text=item_text))
    if pref_items:
        blocks.append(NotificationBlock(title="✨ 观影偏好"))
        for item_title, item_text in pref_items:
            blocks.append(NotificationBlock(title=item_title, text=item_text))
    content = NotificationContent(title=title, blocks=blocks)

    plain_parts: List[str] = [
        title,
        f"{rng.label} · {viewer_name}" if viewer_name else rng.label,
        lead,
        _plain_section(overview_title)
        + "\n"
        + "\n".join(_plain_block(item_title, item_text) for item_title, item_text in kpi_items),
    ]
    for section_title, items in ranking_sections:
        plain_parts.append(
            _plain_section(section_title)
            + "\n"
            + "\n".join(
                f"{item_title} — {item_text}" if item_text else item_title
                for item_title, item_text in items
            )
        )
    if pref_items:
        plain_parts.append(
            _plain_section("✨ 观影偏好")
            + "\n"
            + "\n".join(
                _plain_block(item_title, item_text)
                for item_title, item_text in pref_items
            )
        )
    if link:
        plain_parts.append(f"查看完整报告：{link}")
    return content, "\n\n".join(plain_parts)
