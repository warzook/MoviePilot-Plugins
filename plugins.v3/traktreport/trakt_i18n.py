"""
用 TMDB 简体中文元数据把 Trakt 的英文电影 / 剧集 / 单集名称翻译为中文。

Trakt 公开历史 API 只返回英文（或原始语言）标题，不提供本地化字段；
本模块按 Trakt 条目自带的 TMDB ID 查询 zh-CN 标题，命中中文才替换，
查不到中文翻译时保留 Trakt 原名。查询结果缓存到本地 SQLite，避免重复请求。
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, Optional

_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")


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

    def _lookup(self, cache_key: str, path: str, params: Dict[str, str]) -> str:
        """查询单个中文标题；仅命中中文时写缓存，失败或回退英文不缓存。"""
        if cache_key in self._miss:
            return ""
        if self._cache_get:
            try:
                cached = _clean(self._cache_get(cache_key))
                if cached:
                    return cached
            except Exception:
                pass
        try:
            detail = self._tmdb_get(path, params=params)
        except Exception:
            self._miss.add(cache_key)
            return ""
        if not isinstance(detail, dict):
            return ""
        title = _clean(detail.get("title") or detail.get("name"))
        if not has_cjk(title):
            self._miss.add(cache_key)
            return ""
        if self._cache_set:
            try:
                self._cache_set(cache_key, title)
            except Exception:
                pass
        return title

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
            title = self._lookup(f"movie:{tmdb_id}", f"/movie/{tmdb_id}", params)
            if title:
                result["title"] = title
                result["item_name"] = f"{title} ({year})" if year else title
            return result
        if media_type == "episode":
            season = _int_or_none(row.get("season_number"))
            number = _int_or_none(row.get("episode_number"))
            if season is None or number is None:
                return result
            show_title = self._lookup(f"tv:{tmdb_id}", f"/tv/{tmdb_id}", params)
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
