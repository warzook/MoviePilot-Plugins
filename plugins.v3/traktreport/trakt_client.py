"""
Trakt 公开只读历史客户端与数据导出解析。

不发起 OAuth、不占免费账号的 Community App 名额：只需自建应用的 Client ID
与 Trakt 用户名（Trakt 资料需设为公开）。所有请求经宿主 RequestUtils 发出。
"""

from __future__ import annotations

import io
import json
import time
import zipfile
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

_API_BASE = "https://api.trakt.tv"
_MAX_LIMIT = 100
_MAX_RETRIES = 3
_DEFAULT_BACKOFF = 1.0


def _request_utils(timeout: float):
    """延迟导入宿主 RequestUtils，避免模块导入期依赖站点扩展。"""
    from app.sdk.network import RequestUtils

    return RequestUtils(timeout=timeout)


def utc_iso(text: Any) -> str:
    """把 Trakt 的 watched_at 归一为 UTC ISO8601 字符串（保留分钟精度）。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def to_local_str(watched_at_utc: str, tz_name: str = "") -> str:
    """
    把 UTC watched_at 转为插件统计使用的本地时间字符串。

    必须与 aggregate 的半开区间和小时热力图使用同一时区，否则趋势整体偏移。
    """
    raw = utc_iso(watched_at_utc)
    if not raw:
        return ""
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    configured = tz_name
    if not configured:
        try:
            from app.sdk.config import settings

            configured = str(getattr(settings, "TZ", "") or "")
        except Exception:
            configured = ""
    zone = None
    try:
        import pytz

        zone = pytz.timezone(configured or "Asia/Shanghai")
    except Exception:
        pass
    if zone is None:
        try:
            from zoneinfo import ZoneInfo

            zone = ZoneInfo(configured or "Asia/Shanghai")
        except Exception:
            zone = timezone.utc
    return parsed.astimezone(zone).strftime("%Y-%m-%d %H:%M:%S")


def _int_or_none(value: Any) -> Optional[int]:
    """把可空数值安全转换为整数。"""
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _ids(item: Dict[str, Any]) -> Dict[str, Any]:
    """读取 Trakt 条目的外部 ID 字典。"""
    ids = item.get("ids") if isinstance(item, dict) else None
    return ids if isinstance(ids, dict) else {}


def normalize_entry(
    entry: Dict[str, Any], media_type: str, source: str = "api"
) -> Optional[Dict[str, Any]]:
    """把 Trakt history 条目（API 或 ZIP JSON）转为统一的播放事实字典。"""
    if not isinstance(entry, dict):
        return None
    watched_at_utc = utc_iso(entry.get("watched_at"))
    if not watched_at_utc:
        return None
    history_id = str(entry.get("id") or "").strip()
    action = str(entry.get("action") or "").strip() or None
    if media_type == "movie":
        movie = entry.get("movie") if isinstance(entry.get("movie"), dict) else {}
        title = str(movie.get("title") or "").strip()
        if not title:
            return None
        ids = _ids(movie)
        tmdb_id = _int_or_none(ids.get("tmdb"))
        trakt_id = _int_or_none(ids.get("trakt"))
        item_id = str(tmdb_id or trakt_id or "")
        if not item_id:
            return None
        year = _int_or_none(movie.get("year"))
        return {
            "history_id": history_id,
            "watched_at_utc": watched_at_utc,
            "media_type": "movie",
            "item_id": item_id,
            "item_name": f"{title} ({year})" if year else title,
            "title": title,
            "year": year,
            "season_number": None,
            "episode_number": None,
            "episode_title": None,
            "trakt_id": trakt_id,
            "tmdb_id": tmdb_id,
            "imdb_id": str(ids.get("imdb") or "") or None,
            "runtime_minutes": _int_or_none(movie.get("runtime")),
            "action": action,
            "source": source,
        }
    if media_type == "episode":
        episode = entry.get("episode") if isinstance(entry.get("episode"), dict) else {}
        show = entry.get("show") if isinstance(entry.get("show"), dict) else {}
        show_title = str(show.get("title") or "").strip()
        season = _int_or_none(episode.get("season"))
        number = _int_or_none(episode.get("number"))
        if not show_title or season is None or number is None:
            return None
        ids = _ids(show)
        tmdb_id = _int_or_none(ids.get("tmdb"))
        trakt_id = _int_or_none(ids.get("trakt"))
        item_id = str(tmdb_id or trakt_id or "")
        if not item_id:
            return None
        episode_title = str(episode.get("title") or "").strip()
        return {
            "history_id": history_id,
            "watched_at_utc": watched_at_utc,
            "media_type": "episode",
            "item_id": item_id,
            "item_name": f"{show_title} - S{season:02d}E{number:02d} - {episode_title}",
            "title": show_title,
            "year": _int_or_none(show.get("year")),
            "season_number": season,
            "episode_number": number,
            "episode_title": episode_title or None,
            "trakt_id": trakt_id,
            "tmdb_id": tmdb_id,
            "imdb_id": str(ids.get("imdb") or "") or None,
            "runtime_minutes": _int_or_none(episode.get("runtime")),
            "action": action,
            "source": source,
        }
    return None


class TraktPublicClient:
    """调用 Trakt 公开用户历史 API，按分钟精度分页读取。"""

    def __init__(
        self,
        client_id: str,
        username: str,
        timeout: float = 12.0,
        request_fn: Optional[Callable[..., Any]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.client_id = str(client_id or "").strip()
        self.username = str(username or "").strip()
        self.timeout = max(1.0, float(timeout or 12.0))
        self._request_fn = request_fn
        self._sleep = sleep_fn

    def _headers(self) -> Dict[str, str]:
        return {
            "trakt-api-version": "2",
            "trakt-api-key": self.client_id,
            "Content-Type": "application/json",
            "User-Agent": "MoviePilot-TraktReport/1.0",
        }

    def _request(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        """发送一次 GET 请求，遇到 429 按响应头退避重试。"""
        if not self.client_id or not self.username:
            raise ValueError("请配置 Trakt Client ID 与用户名")
        fn = self._request_fn
        if fn is None:
            fn = _request_utils(self.timeout).get_res
        url = f"{_API_BASE}{path}"
        for attempt in range(_MAX_RETRIES + 1):
            response = fn(
                url=url,
                params=params,
                headers=self._headers(),
                timeout=self.timeout,
            )
            if response is None:
                raise RuntimeError(f"Trakt 请求无响应：{path}")
            try:
                status = int(getattr(response, "status_code", 0) or 0)
                headers = getattr(response, "headers", {}) or {}
                if status == 429 and attempt < _MAX_RETRIES:
                    self._sleep(self._retry_delay(headers, attempt))
                    continue
                if status >= 400 or status == 0:
                    raise RuntimeError(f"Trakt 请求失败（HTTP {status}）：{path}")
                content = getattr(response, "json", None)
                payload = content() if callable(content) else response
                if isinstance(payload, str):
                    payload = json.loads(payload)
                return payload, headers
            finally:
                close = getattr(response, "close", None)
                if callable(close):
                    close()
        raise RuntimeError(f"Trakt 请求持续限流：{path}")

    @staticmethod
    def _retry_delay(headers: Dict[str, Any], attempt: int) -> float:
        """计算 429 退避等待秒数，优先遵循 Retry-After / X-Ratelimit-Reset。"""
        try:
            retry_after = float(headers.get("Retry-After") or 0)
        except (TypeError, ValueError):
            retry_after = 0.0
        try:
            reset = float(headers.get("X-Ratelimit-Reset") or 0)
        except (TypeError, ValueError):
            reset = 0.0
        return max(retry_after, reset, _DEFAULT_BACKOFF * (2 ** attempt))

    def fetch_history_page(
        self,
        media_type: str,
        start_at: Optional[str] = None,
        page: int = 1,
        limit: int = _MAX_LIMIT,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """
        读取一页公开观看历史。

        :param media_type: movies | episodes
        :param start_at: UTC ISO8601 起点（含边界，按分钟截断）
        :return: (标准化播放事实列表, 总页数)
        """
        kind = "movies" if media_type == "movie" else "episodes"
        params: Dict[str, Any] = {
            "extended": "full",
            "page": max(1, int(page or 1)),
            "limit": max(1, min(int(limit or _MAX_LIMIT), _MAX_LIMIT)),
        }
        if start_at:
            params["start_at"] = utc_iso(start_at)[:16] + ":00.000Z"
        payload, headers = self._request(f"/users/{self.username}/history/{kind}", params)
        if not isinstance(payload, list):
            return [], 1
        try:
            page_count = int(headers.get("X-Pagination-Page-Count") or 1)
        except (TypeError, ValueError):
            page_count = 1
        rows: List[Dict[str, Any]] = []
        for entry in payload:
            row = normalize_entry(entry, media_type, source="api")
            if row:
                rows.append(row)
        return rows, max(1, page_count)


def parse_export_json(payload: Any, source: str = "zip") -> List[Dict[str, Any]]:
    """解析 Trakt 导出的 history JSON（列表或嵌套字典结构）。"""
    raw_items: List[Dict[str, Any]] = []
    if isinstance(payload, list):
        raw_items = [item for item in payload if isinstance(item, dict)]
    elif isinstance(payload, dict):
        for key, value in payload.items():
            if key in ("movies", "episodes") and isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        raw_items.append(dict(item, _type="movie" if key == "movies" else "episode"))
            elif isinstance(value, list):
                raw_items.extend(item for item in value if isinstance(item, dict))
    rows: List[Dict[str, Any]] = []
    for entry in raw_items:
        explicit = str(entry.get("_type") or "").strip()
        media_type = explicit
        if media_type != "movie" and media_type != "episode":
            if isinstance(entry.get("movie"), dict):
                media_type = "movie"
            elif isinstance(entry.get("episode"), dict):
                media_type = "episode"
            else:
                continue
        row = normalize_entry(entry, media_type, source=source)
        if row:
            rows.append(row)
    return rows


def parse_export_zip(data: Any) -> List[Dict[str, Any]]:
    """解析导出的 ZIP（字节/文件对象/路径），提取其中所有历史 JSON。"""
    if isinstance(data, (str, bytes)) and not isinstance(data, str):
        buffer = io.BytesIO(data)
    elif isinstance(data, str):
        buffer = open(data, "rb")
    else:
        buffer = data
    rows: List[Dict[str, Any]] = []
    try:
        with zipfile.ZipFile(buffer) as archive:
            for name in archive.namelist():
                if not name.lower().endswith(".json"):
                    continue
                try:
                    payload = json.loads(archive.read(name).decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError, KeyError):
                    continue
                rows.extend(parse_export_json(payload, source="zip"))
    finally:
        if isinstance(data, str) and hasattr(buffer, "close"):
            buffer.close()
    return rows
