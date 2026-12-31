"""
Trakt 播放事实的 SQLite 存储、分钟幂等去重与增量同步。

对齐 Trakt 官方 #694（2026-03-01 起 watched_at 统一归零到 UTC 分钟，
按 item + watched_at 去重）；本地以 (media_type, item_id, UTC 分钟) 为幂等键，
并输出与 watchreport 聚合函数同构的行字典，不依赖 Emby / Playback Report。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .trakt_client import to_local_str, utc_iso
from .trakt_i18n import has_cjk

_DEFAULT_MOVIE_RUNTIME = 120
_DEFAULT_EPISODE_RUNTIME = 45
_OVERLAP_MINUTES = 2
_PAGE_SLEEP = 0.3
_TITLE_MISS_TTL_DAYS = 30

_SCHEMA = """
CREATE TABLE IF NOT EXISTS trakt_play (
    dedupe_key      TEXT PRIMARY KEY,
    history_id      TEXT NOT NULL,
    watched_at_utc  TEXT NOT NULL,
    watched_at_local TEXT NOT NULL,
    user_id         TEXT NOT NULL DEFAULT 'trakt',
    media_type      TEXT NOT NULL,
    item_id         TEXT NOT NULL,
    item_name       TEXT NOT NULL,
    title           TEXT NOT NULL,
    year            INTEGER,
    season_number   INTEGER,
    episode_number  INTEGER,
    episode_title   TEXT,
    trakt_id        INTEGER,
    tmdb_id         INTEGER,
    imdb_id         TEXT,
    runtime_minutes INTEGER,
    duration        INTEGER NOT NULL DEFAULT 0,
    duration_source TEXT NOT NULL DEFAULT 'estimated',
    action          TEXT,
    source          TEXT NOT NULL,
    synced_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trakt_play_time ON trakt_play(watched_at_local, user_id);
CREATE INDEX IF NOT EXISTS idx_trakt_play_item ON trakt_play(media_type, item_id);

CREATE TABLE IF NOT EXISTS trakt_sync_state (
    account         TEXT PRIMARY KEY,
    mode            TEXT NOT NULL DEFAULT 'public',
    last_watched_at TEXT,
    last_sync_at    TEXT,
    last_error      TEXT,
    backfill_done   INTEGER NOT NULL DEFAULT 0,
    total_rows      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS trakt_meta_cache (
    cache_key       TEXT PRIMARY KEY,
    runtime_minutes INTEGER,
    poster_path     TEXT,
    fetched_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trakt_title_cache (
    cache_key       TEXT PRIMARY KEY,
    title_text      TEXT NOT NULL,
    fetched_at      TEXT NOT NULL
);
"""


def utc_minute(text: Any) -> str:
    """按 Trakt #694 口径把时间截断到 UTC 分钟（秒/毫秒归零）。"""
    normalized = utc_iso(text)
    return normalized[:16] + ":00.000Z" if normalized else ""


def dedupe_key_of(row: Dict[str, Any]) -> str:
    """计算 Trakt #694 口径的分钟幂等键：项目 + UTC 分钟。"""
    media_type = str(row.get("media_type") or "").strip().lower()
    item_id = str(row.get("item_id") or "").strip()
    watched_at = utc_minute(row.get("watched_at_utc"))[:16]
    return f"{media_type}:{item_id}:{watched_at}"


def _to_int(value: Any) -> int:
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError):
        return 0


class TraktStore:
    """线程安全的本地 Trakt 历史库。"""

    def __init__(
        self,
        db_path: Path,
        tz_name: str = "",
        default_movie_runtime: int = _DEFAULT_MOVIE_RUNTIME,
        default_episode_runtime: int = _DEFAULT_EPISODE_RUNTIME,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.tz_name = tz_name
        self.default_movie_runtime = max(1, int(default_movie_runtime or _DEFAULT_MOVIE_RUNTIME))
        self.default_episode_runtime = max(1, int(default_episode_runtime or _DEFAULT_EPISODE_RUNTIME))
        self._lock = threading.RLock()
        with self._connection() as conn:
            conn.executescript(_SCHEMA)

    @contextmanager
    def _connection(self):
        """打开 SQLite 连接并在事务结束后始终关闭，避免连接泄漏。"""
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _resolve_runtime(
        self,
        conn: sqlite3.Connection,
        row: Dict[str, Any],
        runtime_resolver: Optional[Callable[[str, Optional[int], Optional[int], Optional[int]], Optional[int]]] = None,
    ) -> Tuple[int, str]:
        """按 API 标称片长、元信息缓存、本地媒体库、默认值的顺序估算时长（分钟）。"""
        api_runtime = _to_int(row.get("runtime_minutes"))
        if api_runtime > 0:
            return api_runtime, "nominal_api"
        media_type = str(row.get("media_type") or "")
        cache_key = f"movie:{row.get('tmdb_id')}" if media_type == "movie" else (
            f"episode:{row.get('item_id')}:{row.get('season_number')}:{row.get('episode_number')}"
        )
        cached = conn.execute(
            "SELECT runtime_minutes FROM trakt_meta_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        if cached and _to_int(cached["runtime_minutes"]) > 0:
            return _to_int(cached["runtime_minutes"]), "nominal_cache"
        if runtime_resolver:
            try:
                found = runtime_resolver(
                    media_type,
                    row.get("tmdb_id"),
                    row.get("season_number"),
                    row.get("episode_number"),
                )
                minutes = _to_int(found)
                if minutes > 0:
                    conn.execute(
                        "INSERT INTO trakt_meta_cache(cache_key, runtime_minutes, poster_path, fetched_at) "
                        "VALUES (?, ?, NULL, ?) "
                        "ON CONFLICT(cache_key) DO UPDATE SET "
                        "runtime_minutes = excluded.runtime_minutes, "
                        "fetched_at = excluded.fetched_at",
                        (cache_key, minutes, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                    )
                    return minutes, "nominal_library"
            except Exception:
                pass
        fallback = self.default_movie_runtime if media_type == "movie" else self.default_episode_runtime
        return fallback, "nominal_default"

    def upsert_rows(
        self,
        rows: Iterable[Dict[str, Any]],
        source: str = "api",
        runtime_resolver: Optional[Callable[[str, Optional[int], Optional[int], Optional[int]], Optional[int]]] = None,
        title_resolver: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> int:
        """把标准化历史行按分钟幂等键写入，返回实际新增条数。"""
        inserted = 0
        synced_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._connection() as conn:
            for raw_row in rows or []:
                row = dict(raw_row)
                watched_at_utc = utc_minute(row.get("watched_at_utc"))
                watched_at_local = to_local_str(watched_at_utc, self.tz_name)
                if not watched_at_utc or not watched_at_local:
                    continue
                key = dedupe_key_of(dict(row, watched_at_utc=watched_at_utc))
                if title_resolver:
                    try:
                        row.update(title_resolver(row))
                    except Exception:
                        pass
                minutes, duration_source = self._resolve_runtime(conn, row, runtime_resolver)
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO trakt_play ("
                    "dedupe_key, history_id, watched_at_utc, watched_at_local, user_id, "
                    "media_type, item_id, item_name, title, year, season_number, episode_number, "
                    "episode_title, trakt_id, tmdb_id, imdb_id, runtime_minutes, duration, "
                    "duration_source, action, source, synced_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        key,
                        str(row.get("history_id") or ""),
                        watched_at_utc,
                        watched_at_local,
                        str(row.get("user_id") or "trakt"),
                        str(row.get("media_type") or ""),
                        str(row.get("item_id") or ""),
                        str(row.get("item_name") or ""),
                        str(row.get("title") or ""),
                        row.get("year"),
                        row.get("season_number"),
                        row.get("episode_number"),
                        row.get("episode_title"),
                        row.get("trakt_id"),
                        row.get("tmdb_id"),
                        row.get("imdb_id"),
                        minutes,
                        minutes * 60,
                        duration_source,
                        row.get("action"),
                        source,
                        synced_at,
                    ),
                )
                inserted += cursor.rowcount
        return inserted

    def load_rows(
        self,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
        exclude_items: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        """
        读取播放事实并输出与 PlaybackActivity 同构的行字典。

        ItemType 使用 Movie / Episode，DateCreated 使用本地时间字符串，
        duration 为标称片长估算秒数（不是实际观看时长）。
        """
        clauses: List[str] = []
        params: List[Any] = []
        if start is not None:
            clauses.append("watched_at_local >= ?")
            params.append(start.strftime("%Y-%m-%d %H:%M:%S"))
        if end is not None:
            clauses.append("watched_at_local < ?")
            params.append(end.strftime("%Y-%m-%d %H:%M:%S"))
        excluded = sorted(
            {str(item).strip() for item in (exclude_items or []) if str(item or "").strip()}
        )
        if excluded:
            placeholders = ", ".join("?" for _ in excluded)
            clauses.append(f"item_id NOT IN ({placeholders})")
            params.extend(excluded)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM trakt_play {where} ORDER BY watched_at_local ASC, dedupe_key ASC"
        with self._lock, self._connection() as conn:
            records = [dict(row) for row in conn.execute(sql, params).fetchall()]
        result: List[Dict[str, Any]] = []
        for row in records:
            item_type = str(row.get("media_type") or "").lower()
            result.append(
                {
                    "DateCreated": row["watched_at_local"],
                    "UserId": row["user_id"],
                    "ItemId": row["item_id"],
                    "ItemType": "Movie" if item_type == "movie" else "Episode",
                    "ItemName": row["item_name"],
                    "watched_at_local": row["watched_at_local"],
                    "watched_at_utc": row["watched_at_utc"],
                    "user_id": row["user_id"],
                    "item_id": row["item_id"],
                    "item_type": item_type,
                    "item_name": row["item_name"],
                    "title": row["title"],
                    "tmdb_id": row["tmdb_id"],
                    "duration": _to_int(row["duration"]),
                    "duration_source": row["duration_source"],
                    "source": row["source"],
                    "history_id": row["history_id"],
                }
            )
        return result

    def get_state(self, account: str) -> Dict[str, Any]:
        """读取指定 Trakt 账号的同步水位。"""
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM trakt_sync_state WHERE account = ?", (account,)
            ).fetchone()
        return dict(row) if row else {
            "account": account,
            "mode": "public",
            "last_watched_at": None,
            "last_sync_at": None,
            "last_error": None,
            "backfill_done": 0,
            "total_rows": 0,
        }

    def save_state(
        self,
        account: str,
        *,
        last_watched_at: Optional[str] = None,
        last_error: Optional[str] = None,
        backfill_done: Optional[bool] = None,
        mode: str = "public",
    ) -> None:
        """更新同步状态；仅在批次全部成功时推进 last_watched_at。"""
        with self._lock, self._connection() as conn:
            current = conn.execute(
                "SELECT * FROM trakt_sync_state WHERE account = ?", (account,)
            ).fetchone()
            row = dict(current) if current else {
                "account": account,
                "mode": mode,
                "last_watched_at": None,
                "last_sync_at": None,
                "last_error": None,
                "backfill_done": 0,
                "total_rows": 0,
            }
            if last_watched_at is not None:
                row["last_watched_at"] = last_watched_at
            if backfill_done is not None:
                row["backfill_done"] = 1 if backfill_done else 0
            row["last_error"] = last_error
            row["last_sync_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            row["mode"] = mode
            row["total_rows"] = conn.execute("SELECT COUNT(1) FROM trakt_play").fetchone()[0]
            conn.execute(
                "INSERT OR REPLACE INTO trakt_sync_state ("
                "account, mode, last_watched_at, last_sync_at, last_error, backfill_done, total_rows"
                ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    row["account"],
                    row["mode"],
                    row["last_watched_at"],
                    row["last_sync_at"],
                    row["last_error"],
                    row["backfill_done"],
                    row["total_rows"],
                ),
            )

    def max_watched_at(self) -> str:
        """返回已落库的最大 UTC watched_at（用于 ZIP 导入后推进水位）。"""
        with self._lock, self._connection() as conn:
            row = conn.execute("SELECT MAX(watched_at_utc) AS max_at FROM trakt_play").fetchone()
        return str(row["max_at"] or "") if row else ""

    def watched_date_bounds(self) -> Tuple[str, str]:
        """返回已落库记录的本地日期范围（YYYY-MM-DD），供报告页展示覆盖区间。"""
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT MIN(substr(watched_at_local, 1, 10)) AS min_d, "
                "MAX(substr(watched_at_local, 1, 10)) AS max_d FROM trakt_play"
            ).fetchone()
        if not row:
            return "", ""
        return str(row["min_d"] or ""), str(row["max_d"] or "")

    def set_meta_cache(self, cache_key: str, *, runtime_minutes: Optional[int] = None, poster_path: Optional[str] = None) -> None:
        """缓存条目片长或海报路径；只更新非空字段，避免互相覆盖。"""
        with self._lock, self._connection() as conn:
            conn.execute(
                "INSERT INTO trakt_meta_cache(cache_key, runtime_minutes, poster_path, fetched_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(cache_key) DO UPDATE SET "
                "runtime_minutes = COALESCE(excluded.runtime_minutes, trakt_meta_cache.runtime_minutes), "
                "poster_path = COALESCE(excluded.poster_path, trakt_meta_cache.poster_path), "
                "fetched_at = excluded.fetched_at",
                (
                    cache_key,
                    runtime_minutes,
                    poster_path,
                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )

    def get_poster_path(self, cache_key: str) -> Optional[str]:
        """读取已缓存的 TMDB 海报路径，命中后无需再查详情接口。"""
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT poster_path FROM trakt_meta_cache WHERE cache_key = ?",
                (str(cache_key),),
            ).fetchone()
        return str(row["poster_path"]) if row and row["poster_path"] else None

    def get_runtime_minutes(self, cache_key: str) -> Optional[int]:
        """读取已缓存的标称片长（分钟）。"""
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT runtime_minutes FROM trakt_meta_cache WHERE cache_key = ?",
                (str(cache_key),),
            ).fetchone()
        minutes = _to_int(row["runtime_minutes"]) if row else 0
        return minutes if minutes > 0 else None

    def get_title_cache(self, cache_key: str) -> Optional[str]:
        """
        读取标题缓存：命中中文返回标题，空串表示已知无中文译名的负缓存，None 表示未缓存。

        负缓存超过 30 天后失效，允许 TMDB 后续补齐译名时重新查询。
        """
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT title_text, fetched_at FROM trakt_title_cache WHERE cache_key = ?",
                (str(cache_key),),
            ).fetchone()
        if not row:
            return None
        text = str(row["title_text"] or "").strip()
        if text:
            return text
        try:
            fetched = datetime.strptime(str(row["fetched_at"] or ""), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return ""
        if datetime.now() - fetched > timedelta(days=_TITLE_MISS_TTL_DAYS):
            return None
        return ""

    def has_unlocalized_rows(self) -> bool:
        """是否存在标题仍不含中文的记录（用于判断是否需要继续补全中文片名）。"""
        with self._lock, self._connection() as conn:
            rows = conn.execute("SELECT DISTINCT title FROM trakt_play").fetchall()
        return any(not has_cjk(row["title"] or "") for row in rows)

    def set_title_cache(self, cache_key: str, title_text: str) -> None:
        """缓存中文标题；空串表示 TMDB 暂无中文译名的负缓存。"""
        text = str(title_text or "").strip()
        with self._lock, self._connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO trakt_title_cache(cache_key, title_text, fetched_at) "
                "VALUES (?, ?, ?)",
                (str(cache_key), text, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            )

    def localize_existing(
        self,
        title_resolver: Callable[[Dict[str, Any]], Dict[str, Any]],
        should_stop: Optional[Callable[[], bool]] = None,
    ) -> int:
        """对已入库但仍是英文标题的记录补全中文名，返回实际更新条数。"""
        if not title_resolver:
            return 0
        with self._lock:
            with self._connection() as conn:
                rows = [
                    dict(row)
                    for row in conn.execute("SELECT * FROM trakt_play").fetchall()
                    if not has_cjk(row["title"] or "")
                ]
            updated = 0
            changed: List[Tuple[str, str, str, str]] = []
            for row in rows:
                if should_stop and should_stop():
                    break
                try:
                    fixed = title_resolver(row)
                except Exception:
                    continue
                title = str(fixed.get("title") or row["title"] or "")
                item_name = str(fixed.get("item_name") or row["item_name"] or "")
                episode_title = fixed.get("episode_title")
                if (
                    title == (row["title"] or "")
                    and item_name == (row["item_name"] or "")
                    and (episode_title or None) == (row["episode_title"] or None)
                ):
                    continue
                changed.append((title, item_name, episode_title, row["dedupe_key"]))
            if changed:
                with self._connection() as conn:
                    conn.executemany(
                        "UPDATE trakt_play SET title = ?, item_name = ?, episode_title = ? "
                        "WHERE dedupe_key = ?",
                        changed,
                    )
                updated = len(changed)
        return updated

    def sync_from_client(
        self,
        client: Any,
        account: str,
        *,
        backfill_days: int = 730,
        overlap_minutes: int = _OVERLAP_MINUTES,
        runtime_resolver: Optional[Callable[[str, Optional[int], Optional[int], Optional[int]], Optional[int]]] = None,
        title_resolver: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        """
        执行首次回填或重叠窗口增量同步；每页独立提交，失败不推进水位。

        :param backfill_days: 首次回填天数，0 表示全量
        :param overlap_minutes: 增量回退窗口（分钟），覆盖补记与跨分钟边界
        """
        state = self.get_state(account)
        if not state.get("backfill_done"):
            if int(backfill_days or 0) > 0:
                start_at = (datetime.now(timezone.utc) - timedelta(days=int(backfill_days))).strftime(
                    "%Y-%m-%dT%H:%M:00.000Z"
                )
            else:
                start_at = None
        else:
            last = utc_minute(state.get("last_watched_at"))
            if last:
                moment = datetime.fromisoformat(last.replace("Z", "+00:00")) - timedelta(
                    minutes=max(0, int(overlap_minutes))
                )
                start_at = moment.strftime("%Y-%m-%dT%H:%M:00.000Z")
            else:
                start_at = None

        inserted = 0
        max_at = utc_minute(state.get("last_watched_at"))
        try:
            for media_type in ("movie", "episode"):
                page = 1
                page_count = 1
                while page <= page_count:
                    rows, page_count = client.fetch_history_page(
                        media_type, start_at=start_at, page=page
                    )
                    inserted += self.upsert_rows(
                        rows,
                        source="api",
                        runtime_resolver=runtime_resolver,
                        title_resolver=title_resolver,
                    )
                    for row in rows:
                        candidate = utc_minute(row.get("watched_at_utc"))
                        if candidate and (not max_at or candidate > max_at):
                            max_at = candidate
                    page += 1
                    if page <= page_count:
                        sleep_fn(_PAGE_SLEEP)
            self.save_state(
                account,
                last_watched_at=max_at,
                last_error=None,
                backfill_done=True,
            )
            return {"ok": True, "inserted": inserted, "last_watched_at": max_at}
        except Exception as error:
            self.save_state(account, last_error=str(error))
            return {"ok": False, "inserted": inserted, "error": str(error)}
