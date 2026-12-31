"""
用 TMDB 简体中文元数据把 Trakt 的英文电影 / 剧集 / 单集名称翻译为中文。

Trakt 公开历史 API 只返回英文（或原始语言）标题，不提供本地化字段；
本模块按 Trakt 条目自带的 TMDB ID 查询 zh-CN 标题，命中中文才替换，
查不到中文翻译时保留 Trakt 原名。zh-CN 主标题缺失时会再查 alternative_titles
找中文别名；查询结果（含「确认无中文译名」的负缓存）写入本地 SQLite，
避免重复请求 TMDB。
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, Optional

_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")

# 中文别名地区优先级：大陆简体优先，其次新加坡、香港、台湾
_ALT_REGION_RANK = {"CN": 0, "SG": 1, "HK": 2, "TW": 3}


def has_cjk(text: Any) -> bool:
    """判断字符串是否包含中日韩统一表意文字（用于确认命中中文标题）。"""
    return bool(_CJK.search(str(text or "")))


def _clean(text: Any) -> str:
    return str(text or "").strip()


def _int_or_none(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _pick_cjk_alternative(payload: Any, list_key: str) -> str:
    """从 TMDB alternative_titles 结果里挑选中文别名（大陆优先）。"""
    if not isinstance(payload, dict):
        return ""
    items = payload.get(list_key)
    if not isinstance(items, list):
        return ""
    best_rank: Optional[int] = None
    best_title = ""
    for entry in items:
        if not isinstance(entry, dict):
            continue
        title = _clean(entry.get("title"))
        if not has_cjk(title):
            continue
        region = _clean(entry.get("iso_3166_1")).upper()
        rank = _ALT_REGION_RANK.get(region, 9)
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best_title = title
    return best_title


class TitleLocalizer:
    """把单条 Trakt 播放事实中的英文标题替换为 TMDB 中文标题。"""

    def __init__(
        self,
        tmdb_get: Callable[..., Optional[Dict[str, Any]]],
        cache_get: Optional[Callable[[str], Optional[str]]] = None,
        cache_set: Optional[Callable[[str, str], None]] = None,
        language: str = "zh-CN",
    ) -> None:
        self._tmdb_get = tmdb_get
        self._cache_get = cache_get
        self._cache_set = cache_set
        self.language = language or "zh-CN"
        self._miss: set = set()

    def _safe_get(self, path: str, params: Dict[str, str]) -> Any:
        try:
            return self._tmdb_get(path, params=params)
        except Exception:
            return None

    def _cache_read(self, cache_key: str) -> Optional[str]:
        """返回缓存值：中文标题为命中，空串表示已知无中文译名的负缓存，None 为未缓存。"""
        if not self._cache_get:
            return None
        try:
            cached = self._cache_get(cache_key)
        except Exception:
            return None
        if cached is None:
            return None
        return _clean(cached)

    def _cache_write(self, cache_key: str, text: str) -> None:
        if not self._cache_set:
            return
        try:
            self._cache_set(cache_key, text)
        except Exception:
            pass

    def _lookup(
        self,
        cache_key: str,
        path: str,
        params: Dict[str, str],
        alt_path: Optional[str] = None,
        alt_key: str = "titles",
    ) -> str:
        """查询单个中文标题；主标题缺失中文时回退到 TMDB 中文别名。"""
        if cache_key in self._miss:
            return ""
        cached = self._cache_read(cache_key)
        if cached is not None:
            if not cached:
                self._miss.add(cache_key)
            return cached

        primary = self._safe_get(path, params=params)
        primary_ok = isinstance(primary, dict)
        title = ""
        if primary_ok:
            candidate = _clean(primary.get("title") or primary.get("name"))
            if has_cjk(candidate):
                title = candidate

        alt_ok = False
        if not title and alt_path:
            alt = self._safe_get(alt_path, params={"language": self.language})
            alt_ok = isinstance(alt, dict)
            if alt_ok:
                title = _pick_cjk_alternative(alt, alt_key)

        if title:
            self._cache_write(cache_key, title)
            return title

        self._miss.add(cache_key)
        # 仅在 TMDB 明确返回了数据（确认没有中文译名）时写负缓存；
        # 网络失败或超时不写，避免一次抖动让标题长期无法中文化。
        if primary_ok or alt_ok:
            self._cache_write(cache_key, "")
        return ""

    def localize(self, row: Dict[str, Any]) -> Dict[str, Any]:
        """返回补齐中文名后的显示字段，未命中中文时原样返回。"""
        result = {
            "title": _clean(row.get("title")),
            "item_name": _clean(row.get("item_name")),
            "episode_title": _clean(row.get("episode_title")) or None,
        }
        tmdb_id = _int_or_none(row.get("tmdb_id"))
        if not tmdb_id:
            return result
        params = {"language": self.language}
        media_type = str(row.get("media_type") or row.get("item_type") or "").strip().lower()
        year = _int_or_none(row.get("year"))
        if media_type == "movie":
            title = self._lookup(
                f"movie:{tmdb_id}",
                f"/movie/{tmdb_id}",
                params,
                alt_path=f"/movie/{tmdb_id}/alternative_titles",
                alt_key="titles",
            )
            if title:
                result["title"] = title
                result["item_name"] = f"{title} ({year})" if year else title
            return result
        if media_type == "episode":
            season = _int_or_none(row.get("season_number"))
            number = _int_or_none(row.get("episode_number"))
            if season is None or number is None:
                return result
            show_title = self._lookup(
                f"tv:{tmdb_id}",
                f"/tv/{tmdb_id}",
                params,
                alt_path=f"/tv/{tmdb_id}/alternative_titles",
                alt_key="results",
            )
            if not show_title:
                return result
            ep_title = self._lookup(
                f"ep:{tmdb_id}:{season}:{number}",
                f"/tv/{tmdb_id}/season/{season}/episode/{number}",
                params,
            ) or result["episode_title"]
            suffix = f" - {ep_title}" if ep_title else ""
            result["title"] = show_title
            result["item_name"] = f"{show_title} - S{season:02d}E{number:02d}{suffix}"
            result["episode_title"] = ep_title
            return result
        return result
