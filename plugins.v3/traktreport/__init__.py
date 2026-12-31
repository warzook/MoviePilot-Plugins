"""
Trakt 观影报告：独立使用 Trakt 公开观看历史生成日/周/月/年报告。

不依赖 Emby / Jellyfin 的 Playback Report，也不修改「观影报告」插件；
数据经公开只读 API（Client ID + 用户名）或 ZIP 导出落库到插件本地 SQLite，
按 Trakt 分钟精度去重并增量同步。时长按标称片长估算，榜单按观看次数排序。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Dict, Iterable, List, Optional, Tuple

import pytz
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import Body, Depends, HTTPException, Query
from fastapi.responses import Response as FastAPIResponse

from app.db.oper.user import UserOper
from app.plugins import _PluginBase
from app.schemas.token import TokenPayload
from app.schemas.types import MessageType
from app.sdk.config import settings
from app.sdk.security import verify_token

from .aggregate import (
    PeriodRange,
    aggregate_heatmap,
    aggregate_ranking,
    aggregate_summary,
    aggregate_trend,
    aggregate_types,
    aggregate_users,
    build_kpis,
    decorate_ranking,
    filter_rows,
    normalize_period,
    poster_cache_key,
    normalize_week_start,
    resolve_range,
)
from .notify import (
    DEFAULT_TOP_LIMIT,
    PERIOD_NAMES,
    build_image_caption,
    build_push_cron,
    build_push_message,
    normalize_periods,
    normalize_push_hour,
)
from .trakt_client import TraktPublicClient, parse_export_zip
from .trakt_i18n import TitleLocalizer
from .trakt_store import TraktStore

_DEFAULT_CACHE_TTL = 300
_DEFAULT_LIMIT = 5
_DEFAULT_PUSH_HOUR = 9
_DEFAULT_BACKFILL_DAYS = 730
_DEFAULT_SYNC_INTERVAL = 60
_MAX_POSTER_CACHE = 120
_PREWARM_POSTER_LIMIT = 10
_PREWARM_RECENT_DAYS = 30
_PREWARM_SLEEP_SECONDS = 0.15
_POSTER_DISK_MAX = 600
_POSTER_CACHE_CONTROL = "private, max-age=3600"
_IMAGE_TOKEN_TTL = 3600
_IMAGE_RETENTION = 7 * 86400
_IMAGE_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_LOCALIZE_FIRST_RUN_BUDGET = 6.0


def _ok(data: Any, message: str = "") -> Dict[str, Any]:
    """构造插件 API 的统一成功响应。"""
    return {"success": True, "message": message, "data": data}


def _clamp_int(value: Any, minimum: int, maximum: int, fallback: int) -> int:
    """把配置值转换为限定范围内的整数。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(minimum, min(maximum, number))


class TraktReport(_PluginBase):
    """Trakt 观影报告插件：基于公开历史生成日/周/月/年统计与推送。"""

    plugin_name = "Trakt 观影报告"
    plugin_desc = "独立读取 Trakt 公开观看历史，生成日/周/月/年报告与推送，不影响现有观影报告插件。"
    plugin_icon = (
        "https://raw.githubusercontent.com/warzook/MoviePilot-Plugins/"
        "main/icons/traktreport.png"
    )
    plugin_version = "0.1.7"
    plugin_author = "warzook"
    plugin_config_prefix = "traktreport_"
    plugin_order = 41
    auth_level = 1

    _enabled: bool = False
    _trakt_username: str = ""
    _trakt_client_id: str = ""
    _backfill_days: int = _DEFAULT_BACKFILL_DAYS
    _sync_interval: int = _DEFAULT_SYNC_INTERVAL
    _default_movie_runtime: int = 120
    _default_episode_runtime: int = 45
    _localize_titles: bool = True
    _prewarm_posters: bool = True
    _exclude_items: List[str] = []
    _default_period: str = "month"
    _week_start: int = 1
    _cache_ttl: int = _DEFAULT_CACHE_TTL
    _show_sidebar_nav: bool = True
    _push_enabled: bool = False
    _push_periods: List[str] = []
    _push_hour: int = _DEFAULT_PUSH_HOUR
    _push_image: bool = True
    _push_compact: bool = False

    def __init__(self) -> None:
        """初始化缓存、锁与图片令牌容器。"""
        super().__init__()
        self._store_instance: Optional[TraktStore] = None
        self._cache: "OrderedDict[Tuple[Any, ...], Tuple[float, Any]]" = OrderedDict()
        self._cache_lock = threading.RLock()
        self._poster_cache: "OrderedDict[str, Tuple[bytes, str]]" = OrderedDict()
        self._poster_lock = threading.RLock()
        self._image_lock = threading.RLock()
        self._image_tokens: Dict[str, Tuple[str, float]] = {}
        self._image_cleanup_at: float = 0.0
        self._sync_lock = threading.RLock()
        self._prewarm_lock = threading.Lock()
        self._prewarm_stop = threading.Event()
        self._prewarm_thread: Optional[threading.Thread] = None
        self._localize_lock = threading.Lock()
        self._localize_stop = threading.Event()
        self._localize_thread: Optional[threading.Thread] = None
        self._localize_attempted = False

    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """读取并校验插件配置。"""
        self.stop_service()
        self._prewarm_stop = threading.Event()
        self._prewarm_thread = None
        self._localize_stop = threading.Event()
        self._localize_thread = None
        self._localize_attempted = False
        self._enabled = False
        self._trakt_username = ""
        self._trakt_client_id = ""
        self._backfill_days = _DEFAULT_BACKFILL_DAYS
        self._sync_interval = _DEFAULT_SYNC_INTERVAL
        self._default_movie_runtime = 120
        self._default_episode_runtime = 45
        self._localize_titles = True
        self._prewarm_posters = True
        self._exclude_items = []
        self._default_period = "month"
        self._week_start = 1
        self._cache_ttl = _DEFAULT_CACHE_TTL
        self._show_sidebar_nav = True
        self._push_enabled = False
        self._push_periods = []
        self._push_hour = _DEFAULT_PUSH_HOUR
        self._push_image = True
        self._push_compact = False
        self._store_instance = None
        if not config:
            return
        self._enabled = bool(config.get("enabled"))
        self._trakt_username = str(config.get("trakt_username") or "").strip()
        self._trakt_client_id = str(config.get("trakt_client_id") or "").strip()
        self._backfill_days = _clamp_int(
            config.get("trakt_backfill_days"), 0, 36500, _DEFAULT_BACKFILL_DAYS
        )
        self._sync_interval = _clamp_int(
            config.get("trakt_sync_interval"), 5, 1440, _DEFAULT_SYNC_INTERVAL
        )
        self._default_movie_runtime = _clamp_int(
            config.get("default_movie_runtime"), 1, 600, 120
        )
        self._default_episode_runtime = _clamp_int(
            config.get("default_episode_runtime"), 1, 300, 45
        )
        self._localize_titles = bool(config.get("localize_titles", True))
        self._prewarm_posters = bool(config.get("prewarm_posters", True))
        raw_exclude = config.get("exclude_items") or ""
        if isinstance(raw_exclude, (list, tuple)):
            self._exclude_items = [str(item).strip() for item in raw_exclude if str(item).strip()]
        else:
            self._exclude_items = [
                part.strip()
                for part in str(raw_exclude).replace("，", ",").split(",")
                if part.strip()
            ]
        self._default_period = normalize_period(config.get("default_period"), "month")
        self._week_start = normalize_week_start(config.get("week_start", 1))
        self._cache_ttl = _clamp_int(config.get("cache_ttl"), 30, 3600, _DEFAULT_CACHE_TTL)
        self._show_sidebar_nav = bool(config.get("show_sidebar_nav", True))
        self._push_enabled = bool(config.get("push_enabled"))
        self._push_periods = normalize_periods(config.get("push_periods"))
        self._push_hour = normalize_push_hour(config.get("push_hour"), _DEFAULT_PUSH_HOUR)
        self._push_image = bool(config.get("push_image", True))
        self._push_compact = bool(config.get("push_compact", False))
        self._schedule_prewarm()
        self._schedule_localize()

    def get_state(self) -> bool:
        """返回插件是否启用。"""
        return self._enabled

    def stop_service(self) -> None:
        """停止服务并清空内存缓存。"""
        self._prewarm_stop.set()
        self._localize_stop.set()
        self._clear_cache()

    @staticmethod
    def get_render_mode() -> Tuple[str, str]:
        """声明使用 Vue 联邦前端，构建产物位于插件目录 dist/assets。"""
        return "vue", "dist/assets"

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        """Vue 模式下仅返回配置默认值，配置界面由 Config 组件实现。"""
        return (
            None,
            {
                "enabled": False,
                "trakt_username": "",
                "trakt_client_id": "",
                "trakt_backfill_days": _DEFAULT_BACKFILL_DAYS,
                "trakt_sync_interval": _DEFAULT_SYNC_INTERVAL,
                "default_movie_runtime": 120,
                "default_episode_runtime": 45,
                "localize_titles": True,
                "prewarm_posters": True,
                "exclude_items": "",
                "default_period": "month",
                "week_start": 1,
                "cache_ttl": _DEFAULT_CACHE_TTL,
                "show_sidebar_nav": True,
                "push_enabled": False,
                "push_periods": ["week"],
                "push_hour": _DEFAULT_PUSH_HOUR,
                "push_image": True,
                "push_compact": False,
            },
        )

    def get_page(self) -> Optional[List[dict]]:
        """Vue 模式下详情页由前端 Page 组件实现。"""
        return None

    def get_dashboard(
        self, key: str = "", **kwargs
    ) -> Optional[Tuple[Dict[str, Any], Dict[str, Any], Optional[List[dict]]]]:
        """注册观影速览仪表盘组件，界面由前端 Vue Dashboard 组件渲染。"""
        if not self._enabled:
            return None
        return (
            {"cols": 12, "sm": 6, "md": 6},
            {
                "title": "Trakt 观影报告",
                "subtitle": "本期观影速览",
                "refresh": 300,
                "border": True,
            },
            None,
        )

    def get_sidebar_nav(self) -> List[Dict[str, Any]]:
        """在启用时向侧栏注册 Trakt 观影报告全页入口。"""
        if not self._enabled or not self._show_sidebar_nav:
            return []
        return [
            {
                "nav_key": "main",
                "title": "Trakt 观影报告",
                "icon": "mdi-chart-timeline-variant-shimmer",
                "section": "discovery",
                "permission": "subscribe",
                "order": 41,
            }
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        """注册 Trakt 定时同步与日/周/月/年推送服务。"""
        if not self._enabled:
            return []
        services: List[Dict[str, Any]] = []
        if self._trakt_username and self._trakt_client_id:
            services.append(
                {
                    "id": "TraktReportSync",
                    "name": "Trakt 观影历史同步",
                    "trigger": IntervalTrigger(minutes=self._sync_interval),
                    "func": self._sync,
                    "func_kwargs": {},
                }
            )
        if self._push_enabled and self._push_periods:
            for period in self._push_periods:
                cron = build_push_cron(period, self._push_hour, self._week_start)
                try:
                    trigger = CronTrigger.from_crontab(cron)
                except Exception:
                    continue
                services.append(
                    {
                        "id": f"TraktReportPush_{period}",
                        "name": f"Trakt 观影报告{PERIOD_NAMES[period]}推送",
                        "trigger": trigger,
                        "func": self._push_period_report,
                        "func_kwargs": {"period": period},
                    }
                )
        return services

    def get_api(self) -> List[Dict[str, Any]]:
        """注册前端与匿名长图访问所需的插件 API。"""
        return [
            {
                "path": "/meta",
                "endpoint": self.api_meta,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "获取 Trakt 数据源与同步状态",
            },
            {
                "path": "/overview",
                "endpoint": self.api_overview,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "获取观影概览、趋势与热力图",
            },
            {
                "path": "/ranking",
                "endpoint": self.api_ranking,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "获取电影与剧集观看次数榜单",
            },
            {
                "path": "/users",
                "endpoint": self.api_users,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "获取账号观影汇总",
            },
            {
                "path": "/poster",
                "endpoint": self.api_poster,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "代理获取 TMDB 海报",
            },
            {
                "path": "/refresh",
                "endpoint": self.api_refresh,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "清除缓存",
            },
            {
                "path": "/sync",
                "endpoint": self.api_sync,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "立即执行一次 Trakt 增量同步",
            },
            {
                "path": "/localize",
                "endpoint": self.api_localize,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "按 TMDB 简体中文补全已入库的英文片名",
            },
            {
                "path": "/import_zip",
                "endpoint": self.api_import_zip,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "从 Trakt 导出的 ZIP 导入历史",
            },
            {
                "path": "/push/test",
                "endpoint": self.api_push_test,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "立即发送一条测试推送",
            },
            {
                "path": "/image/{token}",
                "endpoint": self.api_image,
                "methods": ["GET"],
                "allow_anonymous": True,
                "summary": "匿名读取推送报告长图",
            },
        ]

    # ------------------------------------------------------------------ 基础工具

    @staticmethod
    def _today():
        """按系统时区设置返回今天日期。"""
        try:
            return datetime.now(pytz.timezone(str(settings.TZ))).date()
        except Exception:
            return datetime.now().date()

    @staticmethod
    def _resolve_identity(token: TokenPayload) -> Tuple[str, bool]:
        """重读账号状态，返回 (用户名, 是否管理员)。"""
        if token is None or token.sub is None or token.sub <= 0:
            raise HTTPException(status_code=401, detail="请重新登录")
        user = UserOper().get_by_id(token.sub)
        if user is None or not user.is_active:
            raise HTTPException(status_code=401, detail="请重新登录")
        return str(user.name), bool(user.is_superuser)

    def _clear_cache(self) -> None:
        """清空全部内存缓存。"""
        with self._cache_lock:
            self._cache.clear()
        with self._poster_lock:
            self._poster_cache.clear()

    # ------------------------------------------------------------------ 海报缓存与预热

    def _poster_dir(self) -> Path:
        """海报磁盘缓存目录，跨重启复用，避免每次打开报告页重新拉 TMDB。"""
        directory = self.get_data_path() / "posters"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _poster_disk_path(self, cache_key: str) -> Path:
        """按 movie:{id} / tv:{id} 命名空间落盘，电影与剧集同数字 ID 互不覆盖。"""
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", str(cache_key or ""))
        return self._poster_dir() / f"{safe}.jpg"

    def _remember_poster(self, cache_key: str, content: bytes, content_type: str = "image/jpeg") -> None:
        """写入内存 LRU 海报缓存。"""
        with self._poster_lock:
            self._poster_cache[cache_key] = (content, content_type)
            self._poster_cache.move_to_end(cache_key)
            while len(self._poster_cache) > _MAX_POSTER_CACHE:
                self._poster_cache.popitem(last=False)

    def _write_poster_disk(self, cache_key: str, content: bytes) -> None:
        """原子写入海报磁盘缓存。"""
        temp: Optional[Path] = None
        try:
            target = self._poster_disk_path(cache_key)
            temp = target.with_name(f".{target.name}.{threading.get_ident()}.tmp")
            temp.write_bytes(content)
            os.replace(temp, target)
        except OSError:
            if temp is not None:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass

    def _prune_poster_disk(self, directory: Path) -> None:
        """海报文件超出上限时按修改时间删除最旧的。"""
        try:
            files = sorted(directory.glob("*.jpg"), key=lambda item: item.stat().st_mtime)
        except OSError:
            return
        for item in files[: max(0, len(files) - _POSTER_DISK_MAX)]:
            try:
                item.unlink()
            except OSError:
                continue

    def _fetch_poster(
        self, media_type: str, safe_id: str
    ) -> Tuple[Optional[Tuple[bytes, str]], str]:
        """按 movie/tv 命名空间读取海报：内存 → 磁盘 → TMDB 元数据与图片，成功即落盘。"""
        cache_key = poster_cache_key(media_type, safe_id)
        if not cache_key:
            return None, "无效条目 ID"
        with self._poster_lock:
            cached = self._poster_cache.get(cache_key)
            if cached:
                self._poster_cache.move_to_end(cache_key)
        if cached:
            return cached, ""
        try:
            disk_path = self._poster_disk_path(cache_key)
            if disk_path.is_file() and disk_path.stat().st_size > 0:
                content = disk_path.read_bytes()
                self._remember_poster(cache_key, content)
                return (content, "image/jpeg"), ""
        except OSError:
            pass
        store = self._store()
        try:
            poster_path = store.get_poster_path(cache_key)
        except Exception:
            poster_path = None
        if not poster_path:
            detail = self._tmdb_get(f"/{media_type}/{safe_id}")
            poster_path = str((detail or {}).get("poster_path") or "")
            if not poster_path:
                return None, "海报不存在"
            try:
                store.set_meta_cache(cache_key, poster_path=poster_path)
            except Exception:
                pass
        response = None
        try:
            from app.sdk.network import RequestUtils

            response = RequestUtils(timeout=8.0).get_res(
                url=f"https://image.tmdb.org/t/p/w342{poster_path}"
            )
            if response is None or response.status_code != 200:
                return None, "海报获取失败"
            content = response.content
        except Exception:
            return None, "海报获取失败"
        finally:
            if response is not None:
                close = getattr(response, "close", None)
                if callable(close):
                    close()
        self._remember_poster(cache_key, content)
        self._write_poster_disk(cache_key, content)
        return (content, "image/jpeg"), ""

    def _prewarm_candidates(self, limit: int = _PREWARM_POSTER_LIMIT) -> List[Tuple[str, str]]:
        """汇总最近 30 天与默认周期榜单的 (media_type, tmdb_id)，作为海报预热清单。"""
        rows = self._all_rows(self._exclude_items)
        if not rows:
            return []
        now = datetime.now()
        ranges: List[Tuple[datetime, datetime]] = [
            (now - timedelta(days=_PREWARM_RECENT_DAYS), now + timedelta(days=1))
        ]
        try:
            default_rng = resolve_range(
                self._default_period, now=now, week_start=self._week_start
            )
            ranges.append((default_rng.start, default_rng.end))
        except Exception:
            pass
        seen: set = set()
        result: List[Tuple[str, str]] = []
        for start, end in ranges:
            ranked = decorate_ranking(aggregate_ranking(filter_rows(rows, start, end), limit))
            for bucket, media_type in (("movies", "movie"), ("tvs", "tv")):
                for item in ranked.get(bucket) or []:
                    tmdb_id = str(item.get("poster_item_id") or "").strip()
                    if not tmdb_id.isdigit():
                        continue
                    key = poster_cache_key(media_type, tmdb_id)
                    if key in seen:
                        continue
                    seen.add(key)
                    result.append((media_type, tmdb_id))
        return result

    def _schedule_prewarm(self) -> None:
        """后台预热常用榜单海报到磁盘缓存，避免报告页逐张等待 TMDB。"""
        if not self._prewarm_posters:
            return
        if not self._enabled or not self._trakt_username or not self._trakt_client_id:
            return
        with self._prewarm_lock:
            if self._prewarm_thread is not None and self._prewarm_thread.is_alive():
                return
            self._prewarm_stop = threading.Event()
            stop_event = self._prewarm_stop
            thread = threading.Thread(
                target=self._run_prewarm,
                args=(stop_event,),
                name="TraktReportPrewarm",
                daemon=True,
            )
            self._prewarm_thread = thread
            thread.start()

    def _run_prewarm(self, stop_event: threading.Event) -> None:
        """按预热清单串行拉取海报并落盘，可被 stop_service 提前中止。"""
        try:
            candidates = self._prewarm_candidates()
        except Exception:
            return
        for media_type, tmdb_id in candidates:
            if stop_event.is_set():
                return
            try:
                self._fetch_poster(media_type, tmdb_id)
            except Exception:
                pass
            if stop_event.wait(_PREWARM_SLEEP_SECONDS):
                return
        try:
            self._prune_poster_disk(self._poster_dir())
        except Exception:
            pass

    # ------------------------------------------------------------------ 中文片名自动补全

    def _has_unlocalized_rows(self) -> bool:
        """是否存在已入库但标题仍不含中文的记录。"""
        return self._store().has_unlocalized_rows()

    def _schedule_localize(self) -> None:
        """后台补全已入库记录的英文标题，不阻塞配置保存或报告请求。"""
        if not self._localize_titles or not self._enabled:
            return
        with self._localize_lock:
            if self._localize_thread is not None and self._localize_thread.is_alive():
                return
            self._localize_stop = threading.Event()
            stop_event = self._localize_stop
            thread = threading.Thread(
                target=self._run_localize,
                args=(stop_event,),
                name="TraktReportLocalize",
                daemon=True,
            )
            self._localize_thread = thread
            thread.start()

    def _run_localize(self, stop_event: threading.Event) -> None:
        """串行补全中文片名，完成后清理报告缓存让下一次请求读到中文。"""
        try:
            resolver = self._title_resolver()
            if not resolver:
                return
            updated = self._store().localize_existing(
                resolver, should_stop=stop_event.is_set
            )
            self._localize_attempted = True
            if updated:
                self._clear_cache()
        except Exception:
            return

    def _ensure_localized(self) -> None:
        """
        首次打开报告时在时间预算内同步补全中文标题，保证榜单尽量直接显示中文；
        预算用尽后交给后台线程继续补全。
        """
        if not self._localize_titles or not self._enabled or self._localize_attempted:
            return
        resolver = self._title_resolver()
        if not resolver:
            return
        deadline = time.time() + _LOCALIZE_FIRST_RUN_BUDGET
        try:
            updated = self._store().localize_existing(
                resolver, should_stop=lambda: time.time() >= deadline
            )
        except Exception:
            return
        self._localize_attempted = True
        if updated:
            self._clear_cache()
        # 预算耗尽仍有剩余记录时，交给后台线程继续，避免拖慢首屏
        if self._has_unlocalized_rows():
            self._schedule_localize()

    def _cache_get(self, key: Tuple[Any, ...]) -> Optional[Any]:
        """读取未过期的内存缓存。"""
        now = time.time()
        with self._cache_lock:
            item = self._cache.get(key)
            if item is None:
                return None
            expires, value = item
            if expires <= now:
                self._cache.pop(key, None)
                return None
            self._cache.move_to_end(key)
            return value

    def _cache_set(self, key: Tuple[Any, ...], value: Any) -> None:
        """写入带 TTL 的内存缓存。"""
        with self._cache_lock:
            self._cache[key] = (time.time() + self._cache_ttl, value)
            self._cache.move_to_end(key)
            while len(self._cache) > 120:
                self._cache.popitem(last=False)

    def _timezone(self) -> str:
        """返回插件统计使用的本地时区名称。"""
        try:
            return str(settings.TZ or "Asia/Shanghai")
        except Exception:
            return "Asia/Shanghai"

    def _store(self) -> TraktStore:
        """懒加载插件本地 SQLite 历史库。"""
        if self._store_instance is None:
            self._store_instance = TraktStore(
                self.get_data_path() / "trakt.db",
                tz_name=self._timezone(),
                default_movie_runtime=self._default_movie_runtime,
                default_episode_runtime=self._default_episode_runtime,
            )
        return self._store_instance

    def _client(self) -> TraktPublicClient:
        """构造公开只读 Trakt 客户端。"""
        return TraktPublicClient(self._trakt_client_id, self._trakt_username)

    def _tmdb_get(
        self, path: str, params: Optional[Dict[str, Any]] = None
    ) -> Optional[Dict[str, Any]]:
        """按需读取 TMDB 元数据（片长、海报路径与中文标题），失败静默降级。"""
        api_key = str(getattr(settings, "TMDB_API_KEY", "") or "").strip()
        if not api_key:
            return None
        domain = str(getattr(settings, "TMDB_API_DOMAIN", "api.themoviedb.org") or "api.themoviedb.org")
        url = f"https://{domain.strip('/')}/3{path}"
        query = {"api_key": api_key}
        if params:
            query.update(params)
        response = None
        try:
            from app.sdk.network import RequestUtils

            response = RequestUtils(timeout=6.0).get_res(url=url, params=query)
            if response is None or response.status_code != 200:
                return None
            payload = response.json()
            return payload if isinstance(payload, dict) else None
        except Exception:
            return None
        finally:
            if response is not None:
                close = getattr(response, "close", None)
                if callable(close):
                    close()

    def _runtime_resolver(
        self, media_type: str, tmdb_id: Optional[int], season: Optional[int], episode: Optional[int]
    ) -> Optional[int]:
        """当 Trakt 未提供片长时，按 TMDB 补查标称片长（分钟）。"""
        if not tmdb_id:
            return None
        if media_type == "movie":
            detail = self._tmdb_get(f"/movie/{tmdb_id}")
            minutes = detail.get("runtime") if detail else None
            if minutes:
                self._store().set_meta_cache(f"movie:{tmdb_id}", runtime_minutes=int(minutes))
            return int(minutes) if minutes else None
        if season is None or episode is None:
            return None
        detail = self._tmdb_get(f"/tv/{tmdb_id}/season/{season}/episode/{episode}")
        minutes = detail.get("runtime") if detail else None
        return int(minutes) if minutes else None

    def _title_resolver(self):
        """返回按 TMDB zh-CN 补全电影/剧集/单集中文名的解析器；关闭时返回 None。"""
        if not self._localize_titles:
            return None
        store = self._store()
        return TitleLocalizer(
            self._tmdb_get,
            cache_get=store.get_title_cache,
            cache_set=store.set_title_cache,
        ).localize

    def _sync(self, force: bool = False) -> Dict[str, Any]:
        """执行一次增量同步；成功后清理报告缓存。"""
        if not self._enabled or not self._trakt_username or not self._trakt_client_id:
            return {"ok": False, "error": "请先配置 Trakt 用户名与 Client ID"}
        with self._sync_lock:
            result = self._store().sync_from_client(
                self._client(),
                self._trakt_username,
                backfill_days=0 if force else self._backfill_days,
                runtime_resolver=self._runtime_resolver,
                title_resolver=self._title_resolver(),
            )
            if result.get("ok"):
                self._clear_cache()
                self._schedule_prewarm()
                self._schedule_localize()
            return result

    def _import_zip_bytes(self, data: Any) -> Dict[str, Any]:
        """解析并导入 Trakt 导出的 ZIP 历史。"""
        rows = parse_export_zip(data)
        if not rows:
            return {"ok": False, "inserted": 0, "error": "未在 ZIP 中找到可用的 Trakt 观看历史 JSON"}
        inserted = self._store().upsert_rows(
            rows, source="zip", title_resolver=self._title_resolver()
        )
        max_at = self._store().max_watched_at()
        if max_at:
            self._store().save_state(
                self._trakt_username or "trakt",
                last_watched_at=max_at,
                last_error=None,
                backfill_done=True,
            )
        self._clear_cache()
        self._schedule_prewarm()
        self._schedule_localize()
        return {"ok": True, "inserted": inserted, "total": len(rows), "last_watched_at": max_at}

    def _all_rows(self, exclude_items: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
        """读取全部已落库的播放事实行。"""
        return self._store().load_rows(exclude_items=exclude_items)

    def _blacklist(self) -> List[str]:
        """返回按 TMDB ID 配置的项目黑名单。"""
        return list(self._exclude_items)

    # ------------------------------------------------------------------ 统计组装

    def _build_overview(
        self, rng: PeriodRange, exclude_items: Optional[Iterable[str]] = None
    ) -> Dict[str, Any]:
        """组装概览 KPI、趋势、热力图与类型分布。"""
        rows = self._all_rows(exclude_items)
        current = aggregate_summary(filter_rows(rows, rng.start, rng.end))
        prev_rng = replace(rng, start=rng.prev_start, end=rng.prev_end)
        previous = aggregate_summary(filter_rows(rows, prev_rng.start, prev_rng.end))
        period_rows = filter_rows(rows, rng.start, rng.end)
        return {
            "ok": True,
            "server": self._trakt_username or "Trakt",
            "period": rng.period,
            "date": rng.anchor_date.isoformat(),
            "range": {
                "label": rng.label,
                "prev_label": rng.prev_label,
                "days": rng.days,
            },
            "viewer": {
                "name": self._trakt_username or "Trakt",
                "user_id": "trakt",
                "all_users": False,
                "is_admin": False,
            },
            "duration_estimated": True,
            "kpis": build_kpis(current, previous, rng),
            "trend": aggregate_trend(period_rows, rng),
            "types": aggregate_types(period_rows),
            "heatmap": aggregate_heatmap(period_rows),
            "users": [],
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "cached": False,
        }

    def _build_ranking(
        self, rng: PeriodRange, limit: int = _DEFAULT_LIMIT,
        exclude_items: Optional[Iterable[str]] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """按观看次数归并电影与剧集榜单。"""
        rows = filter_rows(self._all_rows(exclude_items), rng.start, rng.end)
        return decorate_ranking(aggregate_ranking(rows, limit))

    # ------------------------------------------------------------------ API 实现

    def api_meta(
        self, token: Annotated[TokenPayload, Depends(verify_token)]
    ) -> Dict[str, Any]:
        """返回 Trakt 数据源、同步水位与前端初始化信息。"""
        self._resolve_identity(token)
        ready = bool(self._enabled and self._trakt_username and self._trakt_client_id)
        state = self._store().get_state(self._trakt_username or "trakt") if ready else {}
        coverage_start, coverage_end = (
            self._store().watched_date_bounds() if ready else ("", "")
        )
        return _ok(
            {
                "enabled": self._enabled,
                "is_admin": False,
                "username": self._trakt_username or "Trakt",
                "server": {"name": self._trakt_username or "Trakt", "type": "trakt"},
                "servers": [],
                "users": [],
                "libraries": [],
                "duration_estimated": True,
                "data_source": {
                    "ok": ready,
                    "error": "" if ready else "请先填写 Trakt 用户名与 Client ID 并启用插件",
                },
                "sync_state": {
                    "last_sync_at": state.get("last_sync_at"),
                    "last_watched_at": state.get("last_watched_at"),
                    "last_error": state.get("last_error"),
                    "backfill_done": bool(state.get("backfill_done")),
                    "total_rows": state.get("total_rows", 0),
                },
                "coverage": {"start": coverage_start, "end": coverage_end},
                "sync_interval": self._sync_interval,
                "default_period": self._default_period,
                "week_start": self._week_start,
                "today": self._today().strftime("%Y-%m-%d"),
                "cache_ttl": self._cache_ttl,
            }
        )

    def api_overview(
        self,
        token: Annotated[TokenPayload, Depends(verify_token)],
        period: str = Query(default=""),
        date: str = Query(default=""),
    ) -> Dict[str, Any]:
        """返回指定周期概览与趋势。"""
        self._resolve_identity(token)
        self._schedule_prewarm()
        self._ensure_localized()
        rng = resolve_range(
            period or self._default_period,
            date or self._today().strftime("%Y-%m-%d"),
            week_start=self._week_start,
        )
        key = ("overview", rng.period, rng.anchor_date.isoformat())
        cached = self._cache_get(key)
        if cached is not None:
            return _ok(dict(cached, cached=True))
        data = self._build_overview(rng, self._blacklist())
        self._cache_set(key, data)
        return _ok(data)

    def api_ranking(
        self,
        token: Annotated[TokenPayload, Depends(verify_token)],
        period: str = Query(default=""),
        date: str = Query(default=""),
        limit: int = Query(default=_DEFAULT_LIMIT, ge=1, le=10),
    ) -> Dict[str, Any]:
        """返回电影与剧集 Top 榜单。"""
        self._resolve_identity(token)
        rng = resolve_range(
            period or self._default_period,
            date or self._today().strftime("%Y-%m-%d"),
            week_start=self._week_start,
        )
        key = ("ranking", rng.period, rng.anchor_date.isoformat(), limit)
        cached = self._cache_get(key)
        if cached is not None:
            return _ok(dict(cached, cached=True))
        ranked = self._build_ranking(rng, limit, self._blacklist())
        data = {"ok": True, **ranked, "duration_estimated": True, "cached": False}
        self._cache_set(key, data)
        return _ok(data)

    def api_users(
        self,
        token: Annotated[TokenPayload, Depends(verify_token)],
        period: str = Query(default=""),
        date: str = Query(default=""),
    ) -> Dict[str, Any]:
        """返回单账号周期汇总（Trakt 公开历史只有一个用户视角）。"""
        _, is_admin = self._resolve_identity(token)
        if not is_admin:
            raise HTTPException(status_code=403, detail="仅管理员可查看用户排行")
        rng = resolve_range(
            period or self._default_period,
            date or self._today().strftime("%Y-%m-%d"),
            week_start=self._week_start,
        )
        rows = filter_rows(self._all_rows(self._blacklist()), rng.start, rng.end)
        users = aggregate_users(rows, {"trakt": self._trakt_username or "Trakt"})
        return _ok(
            {
                "ok": True,
                "users": users,
                "range": {"label": rng.label, "prev_label": rng.prev_label, "days": rng.days},
            }
        )

    def api_poster(
        self,
        token: Annotated[TokenPayload, Depends(verify_token)],
        item_id: str = Query(default=""),
        media_type: str = Query(default="movie"),
    ) -> FastAPIResponse:
        """代理读取 TMDB 海报；movie / tv 是独立 ID 命名空间，严禁跨类型回退。"""
        self._resolve_identity(token)
        safe_id = str(item_id or "").strip()
        if not safe_id.isdigit():
            raise HTTPException(status_code=404, detail="无效条目 ID")
        preferred = "tv" if str(media_type or "").strip().lower() in ("tv", "episode", "show") else "movie"
        result, error = self._fetch_poster(preferred, safe_id)
        if not result:
            raise HTTPException(status_code=404, detail=error or "海报不存在")
        content, content_type = result
        return FastAPIResponse(
            content=content,
            media_type=content_type,
            headers={"Cache-Control": _POSTER_CACHE_CONTROL},
        )

    def api_refresh(
        self, token: Annotated[TokenPayload, Depends(verify_token)]
    ) -> Dict[str, Any]:
        """清除内存缓存，下次请求重新聚合本地库。"""
        self._resolve_identity(token)
        self._clear_cache()
        return _ok({"refreshed": True})

    def api_sync(
        self, token: Annotated[TokenPayload, Depends(verify_token)]
    ) -> Dict[str, Any]:
        """立即执行一次 Trakt 增量同步。"""
        self._resolve_identity(token)
        result = self._sync()
        return _ok(result, "" if result.get("ok") else str(result.get("error") or "同步失败"))

    def api_localize(
        self, token: Annotated[TokenPayload, Depends(verify_token)]
    ) -> Dict[str, Any]:
        """按 TMDB 简体中文补全已入库的英文电影/剧集/单集名称。"""
        self._resolve_identity(token)
        store = self._store()
        resolver = TitleLocalizer(
            self._tmdb_get,
            cache_get=store.get_title_cache,
            cache_set=store.set_title_cache,
        ).localize
        updated = store.localize_existing(resolver)
        if updated:
            self._clear_cache()
        return _ok({"ok": True, "updated": updated})

    def api_import_zip(
        self,
        token: Annotated[TokenPayload, Depends(verify_token)],
        zip_path: str = Body(default=""),
        zip_base64: str = Body(default=""),
    ) -> Dict[str, Any]:
        """导入 Trakt 导出的 ZIP（本地文件路径或 base64 内容）。"""
        self._resolve_identity(token)
        raw: Any = ""
        if str(zip_base64 or "").strip():
            try:
                raw = base64.b64decode(str(zip_base64).strip())
            except Exception:
                raise HTTPException(status_code=400, detail="base64 内容无效")
        elif str(zip_path or "").strip():
            raw = str(zip_path).strip()
        else:
            raise HTTPException(status_code=400, detail="请提供 ZIP 文件路径或 base64 内容")
        try:
            result = self._import_zip_bytes(raw)
        except (OSError, ValueError, IOError) as error:
            raise HTTPException(status_code=400, detail=f"ZIP 读取失败：{error}")
        return _ok(result, "" if result.get("ok") else str(result.get("error") or "导入失败"))

    def api_push_test(
        self,
        token: Annotated[TokenPayload, Depends(verify_token)],
        payload: Optional[Dict[str, Any]] = Body(default=None),
    ) -> Dict[str, Any]:
        """管理员立即发送一条测试推送：优先当前周期，无数据时回退上一周期。"""
        _, is_admin = self._resolve_identity(token)
        if not is_admin:
            raise HTTPException(status_code=403, detail="仅管理员可发送测试推送")
        if not self._enabled or not self._trakt_username:
            return _ok({"sent": False, "error": "请先启用插件并填写 Trakt 用户名与 Client ID"})
        body = payload if isinstance(payload, dict) else {}
        fallback = self._push_periods[0] if self._push_periods else "week"
        period = normalize_period(str(body.get("period") or "").strip(), fallback)
        rng = resolve_range(period, self._today().isoformat(), week_start=self._week_start)
        try:
            result = self._deliver_period_report(period, rng)
            fallback_previous = False
            if not result.get("sent"):
                prev_anchor = (rng.start.date() - timedelta(days=1)).isoformat()
                prev_rng = resolve_range(period, prev_anchor, week_start=self._week_start)
                result = self._deliver_period_report(period, prev_rng)
                fallback_previous = bool(result.get("sent"))
            if not result.get("sent"):
                return _ok(
                    {
                        "sent": False,
                        "error": f"当前周期与上一周期（{rng.prev_label}）都没有观看数据，无法生成测试推送",
                    }
                )
        except Exception as error:  # noqa: BLE001 - 推送异常需要回传前端提示
            return _ok({"sent": False, "error": f"测试推送发送失败：{error}"})
        sent = dict(result)
        sent.update(
            {
                "period": period,
                "viewer": self._trakt_username,
                "fallback_previous": fallback_previous,
            }
        )
        return _ok(sent)

    # ------------------------------------------------------------------ 推送与长图

    def _report_link(self) -> str:
        """返回报告详情页链接，供推送消息与纯文本回退共用。"""
        try:
            return str(
                settings.MP_DOMAIN(f"#/plugins?tab=installed&id={self.__class__.__name__}")
                or ""
            )
        except Exception:
            return ""

    def _plugin_id(self) -> str:
        """返回插件实例 ID，用于拼接插件 API 路径。"""
        return str(getattr(self, "plugin_instance_id", "") or self.__class__.__name__)

    def _public_base(self) -> str:
        """返回 MoviePilot 对外访问地址；未配置时返回空串。"""
        try:
            return str(settings.MP_DOMAIN("") or "").rstrip("/")
        except Exception:
            return ""

    def _image_dir(self) -> Path:
        """推送长图落盘目录。"""
        directory = self.get_data_path() / "images"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _cleanup_images(self, directory: Path, now: float) -> None:
        """清理超过保留期的长图文件。"""
        if now - self._image_cleanup_at < 3600:
            return
        self._image_cleanup_at = now
        for item in directory.glob("*.jpg"):
            if now - item.stat().st_mtime > _IMAGE_RETENTION:
                item.unlink(missing_ok=True)

    def _publish_image(self, content: bytes, digest: str) -> str:
        """把长图写入插件数据目录，并生成带随机 token 的匿名访问地址。"""
        if not content or not self._public_base():
            return ""
        filename = f"{digest}.jpg"
        path = self._image_dir() / filename
        if not path.exists():
            path.write_bytes(content)
        now = time.time()
        token = secrets.token_urlsafe(18)
        with self._image_lock:
            self._image_tokens = {
                key: value for key, value in self._image_tokens.items() if value[1] > now
            }
            self._image_tokens[token] = (filename, now + _IMAGE_TOKEN_TTL)
        self._cleanup_images(self._image_dir(), now)
        prefix = str(getattr(settings, "API_V1_STR", "/api/v1") or "/api/v1").rstrip("/")
        return f"{self._public_base()}{prefix}/plugin/{self._plugin_id()}/image/{token}"

    def api_image(self, token: str) -> FastAPIResponse:
        """匿名读取推送长图：凭随机 token 访问，1 小时有效。"""
        raw = str(token or "")
        if raw.lower().endswith(".jpg"):
            raw = raw[:-4]
        if not _IMAGE_TOKEN_PATTERN.match(raw):
            raise HTTPException(status_code=404, detail="图片不存在或已过期")
        now = time.time()
        with self._image_lock:
            entry = self._image_tokens.get(raw)
            if entry and entry[1] <= now:
                self._image_tokens.pop(raw, None)
                entry = None
        if not entry:
            raise HTTPException(status_code=404, detail="图片不存在或已过期")
        try:
            content = (self._image_dir() / entry[0]).read_bytes()
        except Exception:
            raise HTTPException(status_code=404, detail="图片不存在或已过期")
        return FastAPIResponse(
            content=content,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @staticmethod
    def _image_digest(data: Any, posters: Dict[str, bytes], style: str = "full") -> str:
        """按展示数据与海报内容生成缓存摘要，避免重复渲染。"""
        payload = {
            "style": style,
            "period": data.period,
            "title": data.title,
            "range_text": data.range_text,
            "viewer": data.viewer,
            "lead": data.lead,
            "generated_at": data.generated_at,
            "kpis": data.kpis,
            "trend_labels": data.trend_labels,
            "trend_duration": data.trend_duration,
            "trend_sub": data.trend_sub,
            "movies": [
                {key: value for key, value in item.items() if key != "poster"}
                for item in data.movies
            ],
            "tvs": [
                {key: value for key, value in item.items() if key != "poster"}
                for item in data.tvs
            ],
            "types": data.types,
            "heatmap": data.heatmap,
            "prefs": data.prefs,
            "posters": {
                key: hashlib.sha256(value).hexdigest() for key, value in sorted(posters.items())
            },
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:24]

    def _build_report_image(
        self,
        period: str,
        rng: PeriodRange,
        viewer_name: str,
        overview: Dict[str, Any],
        ranking: Dict[str, Any],
        link: str,
        compact: bool = False,
    ) -> str:
        """渲染并发布推送图片，失败时返回空串降级为纯文字推送。"""
        if not self._public_base():
            return ""
        try:
            from .image import build_report_image_data, render_compact_image, render_report_image
        except Exception:
            return ""
        posters: Dict[str, bytes] = {}
        candidates = list((ranking or {}).get("movies") or [])[:DEFAULT_TOP_LIMIT] + list(
            (ranking or {}).get("tvs") or []
        )[:DEFAULT_TOP_LIMIT]
        for item in candidates:
            poster_id = str(item.get("poster_item_id") or "").strip()
            if not poster_id:
                continue
            media_type = "tv" if item.get("item_type") == "episode" else "movie"
            poster_key = poster_cache_key(media_type, poster_id)
            if poster_key in posters:
                continue
            result, _ = self._fetch_poster(media_type, poster_id)
            if result:
                posters[poster_key] = result[0]
        try:
            data = build_report_image_data(
                period,
                rng,
                viewer_name,
                overview.get("kpis") or {},
                overview.get("types") or [],
                overview.get("heatmap") or {},
                overview.get("trend") or {},
                ranking or {"movies": [], "tvs": []},
                posters=posters,
                generated_at=datetime.now().strftime("%Y.%m.%d %H:%M 生成"),
                footer_link=link,
                top_limit=DEFAULT_TOP_LIMIT,
            )
            style = "compact" if compact else "full"
            digest = self._image_digest(data, posters, style=style)
            path = self._image_dir() / f"{digest}.jpg"
            if path.exists():
                content = path.read_bytes()
            elif compact:
                content = render_compact_image(data)
            else:
                content = render_report_image(data)
            return self._publish_image(content, digest)
        except Exception:
            return ""

    def _push_period_report(self, period: str) -> None:
        """定时推送上一周期的 Trakt 观影报告；推送前先补一次轻量增量同步。"""
        if not self._enabled or not self._push_enabled or not self._trakt_username:
            return
        self._sync()
        normalized = normalize_period(period)
        anchor = (self._today() - timedelta(days=1)).isoformat()
        rng = resolve_range(normalized, anchor, week_start=self._week_start)
        self._deliver_period_report(normalized, rng)

    def _deliver_period_report(
        self, period: str, rng: PeriodRange
    ) -> Dict[str, Any]:
        """按当前推送配置发送指定周期的报告，返回是否送达与送达形式。"""
        overview = self._build_overview(rng, self._blacklist())
        kpis = overview.get("kpis") or {}
        if not kpis.get("plays", {}).get("value") and not kpis.get("duration", {}).get("value"):
            return {"sent": False, "range": rng.label}
        ranking = self._build_ranking(rng, DEFAULT_TOP_LIMIT, self._blacklist())
        link = self._report_link()
        content, text = build_push_message(
            period,
            rng,
            self._trakt_username,
            kpis,
            overview.get("types") or [],
            overview.get("heatmap") or {},
            overview.get("trend") or {},
            ranking,
            link=link,
            top_limit=DEFAULT_TOP_LIMIT,
        )
        image_url = ""
        if self._push_image:
            image_url = self._build_report_image(
                period,
                rng,
                self._trakt_username,
                overview,
                ranking,
                link,
                compact=self._push_compact,
            )
        if image_url:
            self.post_message(
                mtype=MessageType.Plugin,
                title=content.title,
                text=build_image_caption(period, self._trakt_username, kpis),
                image=image_url,
                link=link,
                username=self._trakt_username,
            )
            return {
                "sent": True,
                "range": rng.label,
                "image": True,
                "compact": bool(self._push_compact),
                "image_fallback": False,
            }
        self.post_message(
            mtype=MessageType.Plugin,
            title=content.title,
            text=text,
            rich_content=content,
            link=link,
            username=self._trakt_username,
        )
        return {
            "sent": True,
            "range": rng.label,
            "image": False,
            "compact": False,
            "image_fallback": bool(self._push_image),
        }
