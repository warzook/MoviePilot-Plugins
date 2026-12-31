"""
观影报告推送图片的渲染与数据组装。

- 完整长图（方案 B）：1080 宽竖版 JPG，头部（标题 / 周期 / 用户 / 导语）→
  4 项 KPI → 观影趋势柱状图 → 电影 / 剧集 Top 3 海报 → 内容类型环形图 +
  7×24 时段热力图 → 偏好摘要 → 页脚。
- 精简推送图：1200×675 横版 JPG，只保留标题、导语、Top 3 海报与核心 KPI，
  重点突出观影 Top 3，适合作为推送首图。

只负责渲染与纯数据组装，不访问网络与宿主运行时，便于单元测试。
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .aggregate import WEEKDAY_NAMES, PeriodRange, normalize_period, poster_cache_key
from .notify import (
    PEAK_LABELS,
    PERIOD_NAMES,
    PERIOD_PHRASES,
    SECTION_PREFIX,
    build_lead,
    format_count,
    format_delta,
    format_duration_short,
    image_range_text,
)

try:  # Pillow 在 MoviePilot 运行环境中可用；缺失时由调用方降级为纯文字推送
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
except Exception:  # pragma: no cover - 仅在缺少 Pillow 时触发
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFilter = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]

W = 1080
PAD = 44
GAP = 22
KPI_H = 122
TREND_H = 344
ROW_H = 316
PREF_H = 104
RANK_PW = 250
RANK_PH = 375
RANK_GAP = 30
RANK_PITCH = 431
DONUT_W = 348
FOOTER_H = 70
COMPACT_W = 1200
COMPACT_H = 675
COMPACT_PAD = 56

ACCENT = (255, 90, 96)
ACCENT_BRIGHT = (255, 138, 142)
TEXT = (238, 247, 245)
TYPE_COLORS: Tuple[Tuple[int, int, int], ...] = (
    (255, 90, 96),
    (255, 184, 77),
    (167, 155, 255),
    (79, 168, 255),
)

DEFAULT_FONT_PATH = Path(__file__).resolve().parent / "res" / "NotoSansSC-VF.ttf"
_FONT_CACHE: Dict[Tuple[str, int, int], Any] = {}


def _rgba(color: Tuple[int, int, int], alpha: int) -> Tuple[int, int, int, int]:
    """把 RGB 颜色转为带透明度的 RGBA 元组。"""
    return (color[0], color[1], color[2], alpha)


def _to_int(value: Any) -> int:
    """把聚合值转换为非负整数。"""
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return 0
    return max(number, 0)


def _load_font(path: Path, size: int, weight: int):
    """加载字体并按字重轴设置粗细；可变字体不支持时回退默认字重。"""
    key = (str(path), int(size), int(weight))
    cached = _FONT_CACHE.get(key)
    if cached is not None:
        return cached
    font = ImageFont.truetype(str(path), int(size))
    try:
        font.set_variation_by_axes([int(weight)])
    except Exception:
        pass
    _FONT_CACHE[key] = font
    return font


def wrap_text(text: str, font: Any, max_width: float) -> List[str]:
    """按像素宽度对中英文混排文本做贪心换行。"""
    lines: List[str] = []
    for paragraph in str(text or "").splitlines() or [""]:
        current = ""
        for char in paragraph:
            trial = current + char
            if current and font.getlength(trial) > max_width:
                lines.append(current)
                current = char
            else:
                current = trial
        lines.append(current)
    return lines


def _vertical_gradient(size: Tuple[int, int], top, bottom) -> "Image.Image":
    """生成竖向线性渐变图。"""
    width, height = size
    image = Image.new("RGB", size)
    draw = ImageDraw.Draw(image)
    for y in range(height):
        ratio = y / max(1, height - 1)
        color = tuple(
            round(top[index] + (bottom[index] - top[index]) * ratio)
            for index in range(3)
        )
        draw.line([(0, y), (width, y)], fill=color)
    return image


def _add_glow(
    image: "Image.Image",
    center: Tuple[float, float],
    radius: float,
    color: Tuple[int, int, int],
    alpha: int = 90,
) -> None:
    """在 RGBA 图上叠加一团高斯模糊柔光。"""
    width, height = image.size
    mask = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(mask)
    cx, cy = center
    draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], fill=alpha)
    mask = mask.filter(ImageFilter.GaussianBlur(radius * 0.55))
    layer = Image.new("RGBA", (width, height), _rgba(color, 0))
    layer.putalpha(mask)
    image.alpha_composite(layer)


def _round_mask(size: Tuple[int, int], radius: int) -> "Image.Image":
    """生成圆角矩形蒙版。"""
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [0, 0, size[0] - 1, size[1] - 1], radius=radius, fill=255
    )
    return mask


@dataclass
class ReportImageData:
    """渲染一张观影报告长图所需的全部展示数据。"""

    period: str = "week"
    title: str = "观影周报"
    range_text: str = ""
    viewer: str = ""
    lead: str = ""
    generated_at: str = ""
    kpis: List[Dict[str, Any]] = field(default_factory=list)
    trend_labels: List[str] = field(default_factory=list)
    trend_duration: List[int] = field(default_factory=list)
    trend_sub: str = "按天 · 观看次数"
    movies: List[Dict[str, Any]] = field(default_factory=list)
    tvs: List[Dict[str, Any]] = field(default_factory=list)
    types: List[Dict[str, Any]] = field(default_factory=list)
    heatmap: List[List[int]] = field(default_factory=list)
    prefs: List[Tuple[str, str]] = field(default_factory=list)
    footer_link: str = ""


def _footer_text(link: str) -> str:
    """把报告链接转成页脚展示文案（只保留域名）。"""
    text = str(link or "").strip()
    if not text:
        return ""
    try:
        from urllib.parse import urlparse

        netloc = urlparse(text).netloc
    except Exception:
        netloc = ""
    return f"查看完整报告 · {netloc}" if netloc else "查看完整报告"


def _image_title(period: str) -> str:
    """长图主标题：观影日报 / 周报 / 月报 / 年度观影报告。"""
    if period == "year":
        return "年度观影报告"
    return f"观影{PERIOD_NAMES.get(period, '周报')}"


def _image_kpi_cards(period: str, rng: PeriodRange, kpis: Dict[str, Any]) -> List[Dict[str, Any]]:
    """把 KPI 原始数据转成 4 张卡片的展示文案。"""
    phrase = PERIOD_PHRASES[period]
    days = max(int(rng.days or 0), 1)

    duration = kpis.get("duration") or {}
    duration_delta = format_delta(duration.get("value"), duration.get("prev"))
    duration_sub = (
        f"{phrase['compare']} {duration_delta}" if duration_delta else ""
    )

    plays = _to_int((kpis.get("plays") or {}).get("value"))
    plays_prev = _to_int((kpis.get("plays") or {}).get("prev"))
    if period != "day":
        avg = plays / days
        avg_text = f"{avg:.1f}".rstrip("0").rstrip(".") if avg < 100 else str(round(avg))
        plays_sub = f"日均 {avg_text} 次"
    else:
        plays_delta = format_delta(plays, plays_prev)
        plays_sub = f"{phrase['compare']} {plays_delta}" if plays_delta else ""

    items = _to_int((kpis.get("items") or {}).get("value"))
    items_delta = format_delta(items, (kpis.get("items") or {}).get("prev"))
    items_sub = f"{phrase['compare']} {items_delta}" if items_delta else ""

    active = kpis.get("active_days") or {}
    active_value = _to_int(active.get("value"))
    total_days = max(_to_int(active.get("total_days")) or days, 1)
    active_sub = f"占比 {round(active_value / total_days * 100)}%"

    return [
        {
            "label": "估算时长",
            "value": format_duration_short(duration.get("value")),
            "sub": duration_sub,
            "positive": duration_delta.startswith("+"),
        },
        {
            "label": "观看次数",
            "value": format_count(plays),
            "sub": plays_sub,
            "positive": False,
        },
        {
            "label": "观看条目",
            "value": format_count(items),
            "sub": items_sub,
            "positive": False,
        },
        {
            "label": "活跃天数",
            "value": f"{active_value} / {total_days}",
            "sub": active_sub,
            "positive": False,
        },
    ]


def _image_prefs(
    period: str,
    types: Sequence[Dict[str, Any]],
    heatmap: Dict[str, Any],
    trend: Dict[str, Any],
) -> List[Tuple[str, str]]:
    """生成长图底部的偏好摘要：黄金时段、最投入的时段/天/月、最爱类型。"""
    prefs: List[Tuple[str, str]] = []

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
        prefs.append(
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
            prefs.append(
                (
                    PEAK_LABELS[period],
                    f"{labels[best_index]} · {_to_int(counts[best_index])} 次",
                )
            )

    type_rows = [
        (str(item.get("name") or "其他"), _to_int(item.get("plays")))
        for item in (types or [])
        if isinstance(item, dict) and _to_int(item.get("plays")) > 0
    ]
    total = sum(plays for _, plays in type_rows)
    if type_rows and total > 0:
        name, plays = max(type_rows, key=lambda pair: pair[1])
        prefs.append(("最爱类型", f"{name} · {round(plays / total * 100)}%"))

    return prefs[:3]


def _trend_subtitle(rng: PeriodRange) -> str:
    """趋势卡片副标题：按小时 / 按天 / 按月。"""
    if rng.granularity == "hour":
        return "按小时 · 观看次数"
    if rng.granularity == "month":
        return "按月 · 观看次数"
    return "按天 · 观看次数"


def build_report_image_data(
    period: Any,
    rng: PeriodRange,
    viewer_name: str,
    kpis: Dict[str, Any],
    types: Sequence[Dict[str, Any]],
    heatmap: Dict[str, Any],
    trend: Dict[str, Any],
    ranking: Dict[str, Any],
    posters: Optional[Dict[str, bytes]] = None,
    generated_at: str = "",
    footer_link: str = "",
    top_limit: int = 3,
) -> ReportImageData:
    """把概览、榜单与海报字节组装为长图渲染数据。"""
    normalized = normalize_period(period, rng.period)
    poster_map = posters or {}
    safe_limit = max(1, min(int(top_limit or 3), 5))

    def _rank_items(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for row in (rows or [])[:safe_limit]:
            title = str(row.get("title") or "").strip()
            if not title:
                continue
            poster_id = str(row.get("poster_item_id") or "").strip()
            media_type = "tv" if row.get("item_type") == "episode" else "movie"
            poster_key = poster_cache_key(media_type, poster_id)
            items.append(
                {
                    "title": title,
                    "duration": _to_int(row.get("duration")),
                    "plays": _to_int(row.get("plays")),
                    "poster": poster_map.get(poster_key) if poster_key else None,
                }
            )
        return items

    duration = kpis.get("duration") or {}
    lead = build_lead(
        normalized, viewer_name, duration.get("value"), duration.get("prev")
    )
    return ReportImageData(
        period=normalized,
        title=_image_title(normalized),
        range_text=image_range_text(normalized, rng),
        viewer=str(viewer_name or ""),
        lead=lead,
        generated_at=str(generated_at or ""),
        kpis=_image_kpi_cards(normalized, rng, kpis),
        trend_labels=[str(item) for item in ((trend or {}).get("labels") or [])],
        trend_duration=[_to_int(item) for item in ((trend or {}).get("count") or [])],
        trend_sub=_trend_subtitle(rng),
        movies=_rank_items((ranking or {}).get("movies") or []),
        tvs=_rank_items((ranking or {}).get("tvs") or []),
        types=[
            {"name": str(item.get("name") or "其他"), "duration": _to_int(item.get("plays"))}
            for item in (types or [])
            if isinstance(item, dict)
        ],
        heatmap=[
            [_to_int(value) for value in row]
            for row in ((heatmap or {}).get("count") or [])
            if isinstance(row, (list, tuple))
        ],
        prefs=_image_prefs(normalized, types, heatmap, trend),
        footer_link=_footer_text(footer_link),
    )


def _truncate_text(text: str, font: Any, max_width: float) -> str:
    """文本超出最大宽度时截断并补省略号。"""
    if font.getlength(text) <= max_width:
        return text
    suffix = "…"
    while text and font.getlength(text + suffix) > max_width:
        text = text[:-1]
    return f"{text}{suffix}" if text else ""


class ReportImageRenderer:
    """把 ReportImageData 画成一张竖版长图。"""

    def __init__(self, data: ReportImageData, font_path: Optional[Path] = None) -> None:
        self.data = data
        self.font_path = Path(font_path) if font_path else DEFAULT_FONT_PATH

    # ------------------------------------------------------------------ 基础绘制

    def font(self, size: int, weight: int = 400):
        """按字号与字重取字体（带缓存）。"""
        return _load_font(self.font_path, int(size), int(weight))

    def fit_size(self, text: str, max_width: float, size: int, weight: int = 400, min_size: int = 12) -> int:
        """在不超过最大宽度的前提下尽量保留字号。"""
        current = int(size)
        while current > min_size and self.font(current, weight).getlength(text) > max_width:
            current -= 1
        return current

    @staticmethod
    def overlay(size: Tuple[int, int]):
        """创建透明叠加层，避免半透明色直接覆盖像素。"""
        return Image.new("RGBA", size, (0, 0, 0, 0))

    def ranking_rows(self) -> List[Tuple[str, List[Dict[str, Any]]]]:
        """按电影 / 剧集返回需要展示的榜单行。"""
        rows: List[Tuple[str, List[Dict[str, Any]]]] = []
        for label, items in (("电影", self.data.movies), ("剧集", self.data.tvs)):
            chosen = [item for item in (items or [])[:3] if item.get("title")]
            if chosen:
                rows.append((f"{label} Top {len(chosen)}", chosen))
        return rows

    def type_slices(self) -> Tuple[List[Tuple[str, int]], int]:
        """内容类型切片：最多 4 段，超出部分合并为「其他」。"""
        rows = [
            (str(item.get("name") or "其他"), _to_int(item.get("duration")))
            for item in (self.data.types or [])
            if _to_int(item.get("duration")) > 0
        ]
        if len(rows) > 4:
            rows = rows[:3] + [("其他", sum(duration for _, duration in rows[3:]))]
        return rows, sum(duration for _, duration in rows)

    def measure(self) -> Dict[str, Any]:
        """计算各区块的纵向位置与最终画布高度。"""
        lead_lines = (
            wrap_text(self.data.lead, self.font(18), W - 2 * PAD)
            if self.data.lead
            else []
        )
        header_h = 206 + max(0, len(lead_lines) - 1) * 28
        plan: Dict[str, Any] = {
            "lead_lines": lead_lines,
            "header_h": header_h,
        }
        y = PAD + header_h
        plan["kpi_y"] = y
        y += KPI_H + GAP
        plan["trend_y"] = y
        y += TREND_H + GAP
        rows = self.ranking_rows()
        if rows:
            plan["rank_y"] = y
            plan["rank_h"] = 68 + len(rows) * RANK_PITCH
            y += plan["rank_h"] + GAP
        plan["row_y"] = y
        y += ROW_H + GAP
        if self.data.prefs:
            plan["pref_y"] = y
            y += PREF_H + GAP
        bottom = y - GAP
        plan["foot_y"] = bottom + 34
        plan["height"] = plan["foot_y"] + FOOTER_H
        return plan

    # ------------------------------------------------------------------ 海报

    def _placeholder_art(self, title: str, width: int, height: int):
        """海报缺失时的占位卡：深色渐变 + 首字。"""
        art = _vertical_gradient((width, height), (26, 60, 74), (10, 22, 32)).convert("RGBA")
        _add_glow(art, (width * 0.5, height * 0.4), width * 0.5, ACCENT, 70)
        layer = self.overlay((width, height))
        draw = ImageDraw.Draw(layer)
        glyph = title[:1] if title else "影"
        font = self.font(round(width * 0.34), 700)
        box = draw.textbbox((0, 0), glyph, font=font)
        draw.text(
            (
                width / 2 - (box[2] - box[0]) / 2 - box[0],
                height * 0.42 - (box[3] - box[1]) / 2 - box[1],
            ),
            glyph,
            font=font,
            fill=_rgba(TEXT, 150),
        )
        art.alpha_composite(layer)
        return art

    def _poster_art(self, item: Dict[str, Any], width: int, height: int):
        """读取真实海报字节并居中裁切为 2:3；失败时退回占位卡。"""
        raw = item.get("poster")
        if raw:
            try:
                image = Image.open(io.BytesIO(raw)).convert("RGB")
                src_w, src_h = image.size
                target = width / height
                current = src_w / max(src_h, 1)
                if current > target:
                    crop_w = int(round(src_h * target))
                    left = (src_w - crop_w) // 2
                    image = image.crop((left, 0, left + crop_w, src_h))
                elif current < target:
                    crop_h = int(round(src_w / target))
                    top = (src_h - crop_h) // 2
                    image = image.crop((0, top, src_w, top + crop_h))
                return image.resize((width, height), Image.LANCZOS).convert("RGBA")
            except Exception:
                pass
        return self._placeholder_art(str(item.get("title") or ""), width, height)

    def draw_poster(self, item: Dict[str, Any], rank: int, width: int, height: int):
        """绘制单张海报：图片 + 底部压暗 + 排名角标 + 片名与时长。"""
        scale = width / 164
        title = str(item.get("title") or "").strip() or "未知"
        meta = (
            f"{format_count(item.get('plays'))} 次 · "
            f"约 {format_duration_short(item.get('duration'))}"
        )
        art = self._poster_art(item, width, height)
        layer = self.overlay((width, height))
        draw = ImageDraw.Draw(layer)

        # 底部压暗：起点提前到 25% 高度、最高 alpha 245、曲线更陡，
        # 让亮色海报上的片名也能与背景拉开对比度
        start = int(height * 0.25)
        for y in range(start, height):
            ratio = (y - start) / max(1, height - start)
            draw.line(
                [(0, y), (width, y)],
                fill=(0, 0, 0, int(245 * (ratio ** 1.2))),
            )

        # 排名角标
        pad = round(8 * scale)
        badge = round(24 * scale)
        draw.rounded_rectangle(
            [pad, pad, pad + badge, pad + badge],
            radius=round(8 * scale),
            fill=(0, 0, 0, 150),
        )
        rank_font = self.font(round(14 * scale), 700)
        rank_text = str(rank)
        box = draw.textbbox((0, 0), rank_text, font=rank_font)
        draw.text(
            (
                pad + badge / 2 - (box[2] - box[0]) / 2 - box[0],
                pad + badge / 2 - (box[3] - box[1]) / 2 - box[1],
            ),
            rank_text,
            font=rank_font,
            fill=(255, 255, 255, 255),
        )

        # 片名与「时长 · 次数」
        title_font = self.font(round(14 * scale), 600)
        meta_font = self.font(round(11 * scale), 400)
        text_x = round(10 * scale)
        lines = wrap_text(title, title_font, width - text_x * 2)
        if len(lines) > 2:
            lines = lines[:2]
            lines[1] = lines[1][:-1] + "…"
        line_h = round(18 * scale)
        meta_y = height - round(34 * scale)
        base_y = meta_y - round(6 * scale) - len(lines) * line_h
        items = [
            ((text_x, base_y + index * line_h), line, title_font, (255, 255, 255, 255))
            for index, line in enumerate(lines)
        ]
        items.append(((text_x, meta_y), meta, meta_font, (255, 255, 255, 230)))

        # 文字投影：先画一层偏移的模糊黑影，再叠白色文字，亮色/复杂海报上更清晰
        shadow = self.overlay((width, height))
        shadow_draw = ImageDraw.Draw(shadow)
        shadow_dy = max(2, round(2 * scale))
        shadow_blur = max(2, round(2.6 * scale))
        for (px, py), text, font_obj, _ in items:
            shadow_draw.text((px, py + shadow_dy), text, font=font_obj, fill=(0, 0, 0, 235))
        layer.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(shadow_blur)))
        for (px, py), text, font_obj, color in items:
            draw.text((px, py), text, font=font_obj, fill=color)

        art.alpha_composite(layer)
        return art

    # ------------------------------------------------------------------ 各区块

    def draw_header(self, base, draw, plan: Dict[str, Any]) -> None:
        """绘制头部：品牌、标题、周期、用户胶囊与导语。"""
        data = self.data
        x = PAD
        y = PAD
        draw.ellipse([x, y + 4, x + 12, y + 16], fill=_rgba(ACCENT, 255))
        draw.text((x + 20, y), "MoviePilot · 观影报告", font=self.font(14, 500), fill=_rgba(TEXT, 190))
        if data.generated_at:
            gen_font = self.font(13)
            gen_w = gen_font.getlength(data.generated_at)
            draw.text((W - PAD - gen_w, y + 2), data.generated_at, font=gen_font, fill=_rgba(TEXT, 115))

        title_font = self.font(58, 700)
        draw.text((x, y + 34), data.title, font=title_font, fill=TEXT)

        range_y = y + 116
        range_font = self.font(22)
        draw.text((x, range_y), data.range_text, font=range_font, fill=_rgba(TEXT, 190))
        if data.viewer:
            chip_font = self.font(14, 600)
            chip_w = chip_font.getlength(data.viewer) + 28
            chip_x = x + range_font.getlength(data.range_text) + 22
            draw.rounded_rectangle(
                [chip_x, range_y - 4, chip_x + chip_w, range_y + 30],
                radius=17,
                fill=_rgba((255, 255, 255), 24),
                outline=_rgba((255, 255, 255), 46),
            )
            box = draw.textbbox((0, 0), data.viewer, font=chip_font)
            draw.text(
                (chip_x + 14 - box[0], range_y + 6 - box[1]),
                data.viewer,
                font=chip_font,
                fill=_rgba(TEXT, 245),
            )

        lead_font = self.font(18)
        for index, line in enumerate(plan.get("lead_lines") or []):
            draw.text((x, y + 164 + index * 28), line, font=lead_font, fill=_rgba(TEXT, 205))

    def draw_kpis(self, draw, y: int) -> None:
        """绘制 4 张 KPI 卡片。"""
        inner_x = PAD + 24
        inner_w = W - 2 * PAD - 48
        gap = 14
        card_w = (inner_w - gap * 3) / 4
        for index, card in enumerate(self.data.kpis[:4]):
            kx = inner_x + index * (card_w + gap)
            draw.text((kx, y + 20), str(card.get("label") or ""), font=self.font(13), fill=_rgba(TEXT, 140))
            value = str(card.get("value") or "—")
            value_size = self.fit_size(value, card_w - 6, 34, 700, 22)
            draw.text((kx, y + 44), value, font=self.font(value_size, 700), fill=TEXT)
            sub = str(card.get("sub") or "")
            if sub:
                color = _rgba(ACCENT_BRIGHT, 235) if card.get("positive") else _rgba(TEXT, 135)
                sub_size = self.fit_size(sub, card_w - 6, 12, 400, 10)
                draw.text((kx, y + 92), sub, font=self.font(sub_size), fill=color)

    def draw_trend(self, draw, y: int) -> None:
        """绘制观影趋势柱状图（自动适配 7 天 / 24 小时 / 28-31 天 / 12 个月）。"""
        data = self.data
        tx = PAD + 28
        self._section_title(draw, tx, y + 24, "观影趋势", data.trend_sub)
        labels = data.trend_labels
        values = data.trend_duration
        count = min(len(labels), len(values))
        chart_top = y + 78
        chart_bottom = y + TREND_H - 46
        chart_h = chart_bottom - chart_top
        chart_w = W - 2 * PAD - 56
        if count <= 0:
            empty_font = self.font(14)
            text = "暂无趋势数据"
            draw.text(
                (tx + chart_w / 2 - empty_font.getlength(text) / 2, chart_top + chart_h / 2 - 10),
                text,
                font=empty_font,
                fill=_rgba(TEXT, 120),
            )
            return

        for step in range(4):
            gy = chart_top + chart_h * step / 3
            draw.line([(tx, gy), (tx + chart_w, gy)], fill=_rgba((255, 255, 255), 20), width=1)

        slot = chart_w / count
        bar_w = max(4, min(54, slot * 0.56))
        max_value = max(values[:count]) if count else 0
        if max_value <= 0:
            empty_font = self.font(14)
            text = "暂无趋势数据"
            draw.text(
                (tx + chart_w / 2 - empty_font.getlength(text) / 2, chart_top + chart_h / 2 - 10),
                text,
                font=empty_font,
                fill=_rgba(TEXT, 120),
            )
            return

        label_step = 1 if count <= 12 else (3 if count <= 24 else 5)
        label_size = 13 if count <= 12 else 11
        day_font = self.font(label_size)
        for index in range(count):
            value = values[index]
            bx = tx + slot * index + slot / 2
            if value <= 0:
                draw.rounded_rectangle(
                    [bx - bar_w / 2, chart_bottom - 4, bx + bar_w / 2, chart_bottom],
                    radius=2,
                    fill=_rgba((255, 255, 255), 34),
                )
            else:
                bar_h = max(6.0, chart_h * value / max_value * 0.94)
                is_max = value == max_value
                color = _rgba(ACCENT, 255) if is_max else _rgba(ACCENT, 130)
                draw.rounded_rectangle(
                    [bx - bar_w / 2, chart_bottom - bar_h, bx + bar_w / 2, chart_bottom],
                    radius=min(8, bar_w / 2),
                    fill=color,
                )
                if is_max:
                    # trend_duration 实际承载的是分桶观看次数（见 build_report_image_data）
                    label = f"{_to_int(value)} 次"
                    label_font = self.font(13, 600)
                    label_w = label_font.getlength(label)
                    draw.text(
                        (bx - label_w / 2, chart_bottom - bar_h - 26),
                        label,
                        font=label_font,
                        fill=_rgba(ACCENT_BRIGHT, 255),
                    )
            if index % label_step == 0 or (index == count - 1 and count > 12):
                label = labels[index]
                draw.text(
                    (bx - day_font.getlength(label) / 2, chart_bottom + 14),
                    label,
                    font=day_font,
                    fill=_rgba(TEXT, 165),
                )

    def _section_title(self, draw, x: int, y: int, title: str, sub: str = "", width: int = W - 2 * PAD - 56) -> None:
        """绘制卡片标题：左侧强调条 + 标题 + 右侧副标题。"""
        draw.rounded_rectangle([x, y + 4, x + 4, y + 22], radius=2, fill=_rgba(ACCENT, 255))
        draw.text((x + 14, y), title, font=self.font(20, 600), fill=TEXT)
        if sub:
            sub_font = self.font(12)
            draw.text(
                (x + width - sub_font.getlength(sub), y + 8),
                sub,
                font=sub_font,
                fill=_rgba(TEXT, 120),
            )

    def draw_ranking(self, base, draw, y: int, rows: List[Tuple[str, List[Dict[str, Any]]]]) -> None:
        """绘制 Top 榜单：电影 / 剧集各一行竖版海报。"""
        tx = PAD + 28
        prefix = SECTION_PREFIX.get(self.data.period, "本周")
        labels = [label for label, items in rows if items]
        sub = " · ".join(labels) if labels else "电影 · 剧集"
        self._section_title(draw, tx, y + 24, f"{prefix} Top 榜单", sub)
        row_top = y + 66
        inner_w = W - 2 * PAD
        for row_index, (label, items) in enumerate(rows):
            ly = row_top + row_index * RANK_PITCH
            draw.rounded_rectangle([PAD + 28, ly + 4, PAD + 32, ly + 20], radius=2, fill=_rgba(ACCENT, 255))
            draw.text((PAD + 42, ly), label, font=self.font(16, 600), fill=_rgba(TEXT, 230))
            py = ly + 32
            count = len(items)
            total_w = count * RANK_PW + (count - 1) * RANK_GAP
            gx = PAD + (inner_w - total_w) / 2
            for col, item in enumerate(items):
                art = self.draw_poster(item, col + 1, RANK_PW, RANK_PH)
                base.paste(
                    art,
                    (int(gx + col * (RANK_PW + RANK_GAP)), int(py)),
                    _round_mask((RANK_PW, RANK_PH), 14),
                )

    def draw_types(self, base, draw, x: int, y: int) -> None:
        """绘制内容类型环形图与图例。"""
        self._section_title(draw, x + 24, y + 24, "内容类型")
        slices, total = self.type_slices()
        ring = 164
        rx = int(x + (DONUT_W - ring) / 2)
        ry = int(y + 60)
        ring_img = Image.new("RGBA", (ring, ring), (0, 0, 0, 0))
        rd = ImageDraw.Draw(ring_img)
        if total <= 0 or not slices:
            rd.ellipse([0, 0, ring - 1, ring - 1], fill=_rgba((255, 255, 255), 40))
            rd.ellipse([26, 26, ring - 27, ring - 27], fill=(0, 0, 0, 0))
            base_empty = True
        else:
            base_empty = False
            angle = -90.0
            for index, (_, duration) in enumerate(slices):
                sweep = 360.0 * duration / total
                color = TYPE_COLORS[index % len(TYPE_COLORS)]
                rd.pieslice(
                    [0, 0, ring - 1, ring - 1],
                    start=angle,
                    end=angle + sweep,
                    fill=_rgba(color, 255),
                )
                angle += sweep
            rd.ellipse([26, 26, ring - 27, ring - 27], fill=(0, 0, 0, 0))
        base.alpha_composite(ring_img, (rx, ry))

        if base_empty:
            text = "暂无类型数据"
            font = self.font(13)
            draw.text(
                (x + DONUT_W / 2 - font.getlength(text) / 2, y + 132),
                text,
                font=font,
                fill=_rgba(TEXT, 130),
            )
            return

        top_name, top_duration = slices[0]
        top_pct = round(top_duration / total * 100)
        center_text = f"{top_name} {top_pct}%"
        center_size = self.fit_size(center_text, ring - 66, 20, 700, 12)
        center_font = self.font(center_size, 700)
        draw.text(
            (x + DONUT_W / 2 - center_font.getlength(center_text) / 2, ry + ring / 2 - 21),
            center_text,
            font=center_font,
            fill=TEXT,
        )
        sub_text = format_duration_short(top_duration)
        sub_font = self.font(12)
        draw.text(
            (x + DONUT_W / 2 - sub_font.getlength(sub_text) / 2, ry + ring / 2 + 10),
            sub_text,
            font=sub_font,
            fill=_rgba(TEXT, 150),
        )

        legend_font = self.font(13, 600)
        pct_font = self.font(13)
        for index, (name, duration) in enumerate(slices[:4]):
            col = index % 2
            row = index // 2
            lx = x + 40 + col * 146
            ly = y + 240 + row * 24
            color = TYPE_COLORS[index % len(TYPE_COLORS)]
            draw.ellipse([lx, ly + 5, lx + 10, ly + 15], fill=_rgba(color, 255))
            draw.text((lx + 18, ly), name, font=legend_font, fill=_rgba(TEXT, 230))
            pct = f"{round(duration / total * 100)}%"
            draw.text((lx + 84, ly), pct, font=pct_font, fill=_rgba(TEXT, 150))

    def draw_heatmap(self, draw, x: int, y: int, width: int) -> None:
        """绘制 7×24 观看时段热力图。"""
        self._section_title(draw, x + 24, y + 24, "观看时段", "周一至周日 · 0–23 时", width=width - 48)
        heat = self.data.heatmap or []
        grid_x0 = x + 24 + 38
        grid_y0 = y + 78
        cell, gap = 19, 3
        max_value = 0
        for row in heat:
            for value in row:
                max_value = max(max_value, _to_int(value))
        day_font = self.font(12)
        days = ("一", "二", "三", "四", "五", "六", "日")
        for r in range(7):
            cy = grid_y0 + r * (cell + gap)
            day_w = day_font.getlength(days[r])
            draw.text((grid_x0 - 14 - day_w, cy + 1), days[r], font=day_font, fill=_rgba(TEXT, 130))
            row = heat[r] if r < len(heat) and isinstance(heat[r], (list, tuple)) else []
            for c in range(24):
                value = _to_int(row[c]) if c < len(row) else 0
                cx = grid_x0 + c * (cell + gap)
                if value <= 0 or max_value <= 0:
                    fill = _rgba((255, 255, 255), 20)
                else:
                    fill = _rgba(ACCENT, int(36 + 200 * value / max_value))
                draw.rounded_rectangle([cx, cy, cx + cell, cy + cell], radius=4, fill=fill)

        hour_font = self.font(11)
        for hour in (0, 6, 12, 18, 23):
            cx = grid_x0 + hour * (cell + gap)
            label = str(hour)
            draw.text(
                (cx + cell / 2 - hour_font.getlength(label) / 2, grid_y0 + 7 * (cell + gap) + 8),
                label,
                font=hour_font,
                fill=_rgba(TEXT, 115),
            )

    def draw_prefs(self, draw, y: int) -> None:
        """绘制偏好摘要：黄金时段 / 最投入的时段 / 最爱类型。"""
        prefs = self.data.prefs[:3]
        if not prefs:
            return
        inner_x = PAD + 24
        col_w = (W - 2 * PAD - 48) / 3
        for index, (label, value) in enumerate(prefs):
            px = inner_x + index * col_w
            if index > 0:
                draw.line(
                    [(px - 12, y + 24), (px - 12, y + PREF_H - 24)],
                    fill=_rgba((255, 255, 255), 24),
                    width=1,
                )
            draw.text((px, y + 24), str(label), font=self.font(13), fill=_rgba(TEXT, 140))
            value_text = str(value)
            value_size = self.fit_size(value_text, col_w - 28, 24, 700, 15)
            draw.text((px, y + 48), value_text, font=self.font(value_size, 700), fill=TEXT)

    def draw_footer(self, draw, y: int) -> None:
        """绘制页脚：品牌与报告链接文案。"""
        draw.line([(PAD, y), (W - PAD, y)], fill=_rgba((255, 255, 255), 24), width=1)
        draw.ellipse([PAD, y + 26, PAD + 10, y + 36], fill=_rgba(ACCENT, 255))
        draw.text((PAD + 18, y + 21), "MoviePilot · 观影报告", font=self.font(13), fill=_rgba(TEXT, 180))
        if self.data.footer_link:
            font = self.font(13)
            draw.text(
                (W - PAD - font.getlength(self.data.footer_link), y + 21),
                self.data.footer_link,
                font=font,
                fill=_rgba(TEXT, 130),
            )

    # ------------------------------------------------------------------ 入口

    def render(self):
        """渲染整张长图并返回 PIL Image。"""
        if Image is None:
            raise RuntimeError("缺少 Pillow，无法渲染观影报告长图")
        if not self.font_path.exists():
            raise RuntimeError(f"缺少报告字体文件：{self.font_path}")
        plan = self.measure()
        height = plan["height"]
        base = _vertical_gradient((W, height), (11, 18, 26), (13, 32, 40)).convert("RGBA")
        _add_glow(base, (140, 40), 360, ACCENT, 40)
        _add_glow(base, (1040, height * 0.62), 420, (79, 168, 255), 26)
        _add_glow(base, (1000, height - 60), 320, ACCENT, 26)

        rows = self.ranking_rows()

        # 卡片底板
        cards = self.overlay((W, height))
        cd = ImageDraw.Draw(cards)
        card_fill = _rgba((255, 255, 255), 14)
        card_line = _rgba((255, 255, 255), 26)
        cd.rounded_rectangle([PAD, plan["kpi_y"], W - PAD, plan["kpi_y"] + KPI_H], radius=22, fill=card_fill, outline=card_line, width=1)
        cd.rounded_rectangle([PAD, plan["trend_y"], W - PAD, plan["trend_y"] + TREND_H], radius=22, fill=card_fill, outline=card_line, width=1)
        if rows:
            cd.rounded_rectangle([PAD, plan["rank_y"], W - PAD, plan["rank_y"] + plan["rank_h"]], radius=22, fill=card_fill, outline=card_line, width=1)
        row_y = plan["row_y"]
        cd.rounded_rectangle([PAD, row_y, PAD + DONUT_W, row_y + ROW_H], radius=22, fill=card_fill, outline=card_line, width=1)
        heat_x = PAD + DONUT_W + 24
        cd.rounded_rectangle([heat_x, row_y, W - PAD, row_y + ROW_H], radius=22, fill=card_fill, outline=card_line, width=1)
        if self.data.prefs:
            cd.rounded_rectangle([PAD, plan["pref_y"], W - PAD, plan["pref_y"] + PREF_H], radius=22, fill=card_fill, outline=card_line, width=1)
        base.alpha_composite(cards)

        # 内容层
        content = self.overlay((W, height))
        draw = ImageDraw.Draw(content)
        self.draw_header(base, draw, plan)
        self.draw_kpis(draw, plan["kpi_y"])
        self.draw_trend(draw, plan["trend_y"])
        if rows:
            self.draw_ranking(base, draw, plan["rank_y"], rows)
        self.draw_types(base, draw, PAD, row_y)
        self.draw_heatmap(draw, heat_x, row_y, W - 2 * PAD - DONUT_W - 24)
        if self.data.prefs:
            self.draw_prefs(draw, plan["pref_y"])
        self.draw_footer(draw, plan["foot_y"])
        base.alpha_composite(content)
        return base.convert("RGB")


class CompactImageRenderer(ReportImageRenderer):
    """把 ReportImageData 画成一张 1200×675 的横版精简推送图（突出 Top 3 海报）。"""

    def compact_top(self) -> Tuple[List[Dict[str, Any]], str]:
        """合并电影 / 剧集榜单，按观看次数取 Top 3，并返回实际出现的类型文案。"""
        rows: List[Tuple[str, Dict[str, Any]]] = []
        for label, items in (("电影", self.data.movies), ("剧集", self.data.tvs)):
            for item in items or []:
                if item.get("title"):
                    rows.append((label, item))
        rows.sort(
            key=lambda pair: (
                _to_int(pair[1].get("plays")),
                _to_int(pair[1].get("duration")),
            ),
            reverse=True,
        )
        chosen = rows[:3]
        labels: List[str] = []
        for label, _ in chosen:
            if label not in labels:
                labels.append(label)
        return [item for _, item in chosen], " · ".join(labels)

    def _chip(self, draw, x: int, y: int, text: str, size: int = 14, height: int = 30, pad_x: int = 13) -> int:
        """绘制胶囊标签并返回其宽度。"""
        font = self.font(size, 600)
        width = int(font.getlength(text) + pad_x * 2)
        draw.rounded_rectangle(
            [x, y, x + width, y + height],
            radius=height / 2,
            fill=_rgba((255, 255, 255), 24),
            outline=_rgba((255, 255, 255), 46),
            width=1,
        )
        box = draw.textbbox((0, 0), text, font=font)
        draw.text(
            (
                int(x + pad_x - box[0]),
                int(y + height / 2 - (box[3] - box[1]) / 2 - box[1]),
            ),
            text,
            font=font,
            fill=_rgba(TEXT, 245),
        )
        return width

    def _compact_section_title(self, draw, x: int, y: int, title: str, sub: str, width: int) -> None:
        """精简图的区块标题：强调条 + 标题 + 右侧类型副标题。"""
        draw.rounded_rectangle([x, y + 4, x + 4, y + 24], radius=2, fill=_rgba(ACCENT, 255))
        draw.text((x + 14, y), title, font=self.font(21, 600), fill=TEXT)
        if sub:
            sub_font = self.font(13)
            draw.text(
                (x + width - sub_font.getlength(sub), y + 7),
                sub,
                font=sub_font,
                fill=_rgba(TEXT, 120),
            )

    def render(self):
        """渲染横版精简推送图并返回 PIL Image。"""
        if Image is None:
            raise RuntimeError("缺少 Pillow，无法渲染观影报告图片")
        if not self.font_path.exists():
            raise RuntimeError(f"缺少报告字体文件：{self.font_path}")

        width, height, px = COMPACT_W, COMPACT_H, COMPACT_PAD
        canvas = _vertical_gradient((width, height), (11, 18, 26), (13, 32, 40)).convert("RGBA")
        _add_glow(canvas, (width * 0.12, -height * 0.1), width * 0.34, ACCENT, 46)
        _add_glow(canvas, (width * 0.95, height * 1.02), width * 0.3, (79, 168, 255), 30)

        top_items, top_label = self.compact_top()

        # 三张竖版海报（260×390），Top 1 加强调细描边
        pw, ph, gap, py = 260, 390, 34, 204
        if top_items:
            total = len(top_items) * pw + (len(top_items) - 1) * gap
            gx = (width - total) // 2
            for index, item in enumerate(top_items):
                art = self.draw_poster(item, index + 1, pw, ph)
                if index == 0:
                    ring = self.overlay((pw, ph))
                    ImageDraw.Draw(ring).rounded_rectangle(
                        [0, 0, pw - 1, ph - 1],
                        radius=16,
                        outline=_rgba(ACCENT, 150),
                        width=2,
                    )
                    art.alpha_composite(ring)
                canvas.paste(art, (gx + index * (pw + gap), py), _round_mask((pw, ph), 16))

        layer = self.overlay((width, height))
        draw = ImageDraw.Draw(layer)

        # 品牌行
        draw.ellipse([px, 39, px + 10, 49], fill=_rgba(ACCENT, 255))
        draw.text((px + 18, 34), "MoviePilot · 观影报告", font=self.font(14, 500), fill=_rgba(TEXT, 190))
        if self.data.generated_at:
            gen_font = self.font(13)
            draw.text(
                (width - px - gen_font.getlength(self.data.generated_at), 35),
                self.data.generated_at,
                font=gen_font,
                fill=_rgba(TEXT, 115),
            )

        # 标题 + 周期 + 用户胶囊
        title_font = self.font(46, 700)
        draw.text((px, 54), self.data.title, font=title_font, fill=TEXT)
        title_w = title_font.getlength(self.data.title)
        meta_font = self.font(20)
        meta_x = int(px + title_w + 26)
        draw.text((meta_x, 74), self.data.range_text, font=meta_font, fill=_rgba(TEXT, 190))
        chip_x = meta_x + int(meta_font.getlength(self.data.range_text)) + 18
        if self.data.viewer:
            chip_font = self.font(14, 600)
            viewer = _truncate_text(self.data.viewer, chip_font, max(60, width - px - chip_x - 26))
            self._chip(draw, chip_x, 68, viewer, size=14, height=30)

        # 导语
        if self.data.lead:
            lead_font = self.font(self.fit_size(self.data.lead, width - px * 2, 17, 400, 13))
            draw.text((px, 122), self.data.lead, font=lead_font, fill=_rgba(TEXT, 205))

        # Top 3 标题
        prefix = SECTION_PREFIX.get(self.data.period, "本周")
        self._compact_section_title(
            draw, px, 164, f"{prefix} Top 3", top_label, width - px * 2
        )

        if not top_items:
            empty_font = self.font(16)
            text = "暂无观看榜单"
            draw.text(
                (
                    width / 2 - empty_font.getlength(text) / 2,
                    py + ph / 2 - 10,
                ),
                text,
                font=empty_font,
                fill=_rgba(TEXT, 130),
            )

        # 底部：精简 KPI + 链接
        fy = 620
        x = px
        short_kpis = list(self.data.kpis or [])[:3]
        for index, card in enumerate(short_kpis):
            label_font = self.font(12)
            label = str(card.get("label") or "")
            draw.text((x, fy + 6), label, font=label_font, fill=_rgba(TEXT, 130))
            x += int(label_font.getlength(label)) + 8
            value_font = self.font(17, 600)
            value = str(card.get("value") or "—")
            draw.text((x, fy + 1), value, font=value_font, fill=TEXT)
            x += int(value_font.getlength(value)) + 22
            if index != len(short_kpis) - 1:
                draw.line(
                    [(x - 11, fy + 7), (x - 11, fy + 21)],
                    fill=_rgba((255, 255, 255), 30),
                    width=1,
                )
        if self.data.footer_link:
            foot_font = self.font(13)
            draw.text(
                (width - px - foot_font.getlength(self.data.footer_link), fy + 4),
                self.data.footer_link,
                font=foot_font,
                fill=_rgba(TEXT, 130),
            )

        canvas.alpha_composite(layer)
        return canvas.convert("RGB")


def render_compact_image(data: ReportImageData, font_path: Optional[Path] = None) -> bytes:
    """渲染 1200×675 横版精简推送图并编码为 JPEG 字节。"""
    renderer = CompactImageRenderer(data, font_path=font_path)
    image = renderer.render()
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=90, optimize=True, progressive=True)
    return buffer.getvalue()


def render_report_image(data: ReportImageData, font_path: Optional[Path] = None) -> bytes:
    """渲染长图并编码为 JPEG 字节。"""
    renderer = ReportImageRenderer(data, font_path=font_path)
    image = renderer.render()
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=88, optimize=True, progressive=True)
    return buffer.getvalue()
