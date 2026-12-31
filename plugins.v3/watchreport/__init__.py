"""
观影报告：按日/周/月/年与用户维度，用图表展示 Emby / Jellyfin 观影统计。

数据来自 Emby / Jellyfin 的 Playback Report 插件自定义 SQL 接口，
后端负责周期边界、聚合与缓存，前端 Vue 联邦页面负责图表渲染。
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Dict, List, Optional, Tuple

import pytz
from apscheduler.triggers.cron import CronTrigger
from fastapi import Body, Depends, HTTPException, Query
from fastapi.responses import Response as FastAPIResponse

from app.db.oper.user import UserOper
from app.plugins import _PluginBase
from app.schemas.token import TokenPayload
from app.schemas.types import MessageType
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.security import verify_token

from .aggregate import (
    PeriodRange,
    aggregate_heatmap,
    aggregate_ranking,
    aggregate_trend,
    aggregate_types,
    aggregate_users,
    build_heatmap_sql,
    build_items_sql,
    build_kpis,
    build_probe_sql,
    build_ranking_sql,
    build_summary_sql,
    build_trend_sql,
    build_types_sql,
    build_users_sql,
    normalize_period,
    normalize_week_start,
    parse_payload,
    parse_summary,
    resolve_range,
)
from .client import MediaConnection, PlaybackReportClient, discover_connections
from .notify import (
    DEFAULT_TOP_LIMIT,
    PERIOD_NAMES,
    build_image_caption,
    build_push_cron,
    build_push_message,
    normalize_periods,
    normalize_push_hour,
)

_DEFAULT_CACHE_TTL = 300
_DEFAULT_LIMIT = 5
_DEFAULT_PUSH_HOUR = 9
_DEFAULT_MIN_DURATION = 0
_MAX_POSTER_CACHE = 120
_IMAGE_TOKEN_TTL = 3600
_IMAGE_RETENTION = 7 * 86400
_IMAGE_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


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


def _parse_name_list(value: Any) -> List[str]:
    """把服务器名称配置（列表或逗号分隔文本）解析为去重列表。"""
    if isinstance(value, (list, tuple)):
        raw_items = [str(item) for item in value]
    else:
        raw_items = str(value or "").replace("，", ",").split(",")
    names: List[str] = []
    for item in raw_items:
        name = item.strip()
        if name and name not in names:
            names.append(name)
    return names


def _parse_user_mapping(value: Any) -> Dict[str, str]:
    """
    解析 MP 用户到媒体服务器用户的映射。

    每行一条：`mp_user => emby_user`，分隔符支持 `=>`、`->` 或 `=`。
    """
    mapping: Dict[str, str] = {}
    for raw_line in str(value or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        for separator in ("=>", "->", "="):
            if separator in line:
                left, right = line.split(separator, 1)
                mp_user = left.strip()
                server_user = right.strip()
                if mp_user and server_user:
                    mapping[mp_user] = server_user
                    mapping.setdefault(mp_user.lower(), server_user)
                break
    return mapping


class WatchReport(_PluginBase):
    """观影报告插件：图表化展示 Emby / Jellyfin 观影统计。"""

    plugin_name = "观影报告"
    plugin_desc = "按日/周/月/年与用户维度，用图表展示 Emby / Jellyfin 观影统计。"
    plugin_icon = (
        "https://raw.githubusercontent.com/warzook/MoviePilot-Plugins/"
        "main/icons/watchreport.png"
    )
    plugin_version = "0.7.0"
    plugin_author = "warzook"
    plugin_config_prefix = "watchreport_"
    plugin_order = 40
    auth_level = 1

    # 运行时配置
    _enabled: bool = False
    _mediaservers: List[str] = []
    _default_period: str = "month"
    _week_start: int = 1
    _cache_ttl: int = _DEFAULT_CACHE_TTL
    _min_duration: int = _DEFAULT_MIN_DURATION
    _user_mapping: Dict[str, str] = {}
    _black_libraries: List[str] = []
    _show_sidebar_nav: bool = True
    _show_dashboard: bool = True
    _push_enabled: bool = False
    _push_periods: List[str] = []
    _push_hour: int = _DEFAULT_PUSH_HOUR
    _push_image: bool = True
    _push_compact: bool = False

    def __init__(self) -> None:
        """初始化缓存与线程安全锁。"""
        super().__init__()
        self._cache: Dict[Tuple[Any, ...], Tuple[float, Any]] = {}
        self._cache_lock = threading.Lock()
        self._users_cache: Dict[str, Tuple[float, List[Dict[str, str]]]] = {}
        self._probe_cache: Dict[str, Tuple[float, Tuple[bool, str]]] = {}
        self._series_cache: Dict[str, str] = {}
        self._library_cache: Dict[str, Tuple[float, str]] = {}
        self._folders_cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
        self._library_lock = threading.Lock()
        self._poster_cache: "OrderedDict[Tuple[str, str], Tuple[bytes, str]]" = OrderedDict()
        self._poster_lock = threading.Lock()
        self._image_tokens: Dict[str, Tuple[str, float]] = {}
        self._image_lock = threading.Lock()
        self._image_cleanup_at: float = 0.0

    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """
        根据插件配置初始化运行参数。

        :param config: 插件配置字典
        """
        self.stop_service()
        self._enabled = False
        self._mediaservers = []
        self._default_period = "month"
        self._week_start = 1
        self._cache_ttl = _DEFAULT_CACHE_TTL
        self._min_duration = _DEFAULT_MIN_DURATION
        self._user_mapping = {}
        self._black_libraries = []
        self._show_sidebar_nav = True
        self._show_dashboard = True
        self._push_enabled = False
        self._push_periods = []
        self._push_hour = _DEFAULT_PUSH_HOUR
        self._push_image = True
        self._push_compact = False
        if not config:
            return
        self._enabled = bool(config.get("enabled"))
        self._mediaservers = _parse_name_list(config.get("mediaservers"))
        self._default_period = normalize_period(config.get("default_period"), "month")
        self._week_start = normalize_week_start(config.get("week_start", 1))
        self._cache_ttl = _clamp_int(
            config.get("cache_ttl"), 30, 3600, _DEFAULT_CACHE_TTL
        )
        self._min_duration = _clamp_int(
            config.get("min_duration"), 0, 3600, _DEFAULT_MIN_DURATION
        )
        self._user_mapping = _parse_user_mapping(config.get("user_mapping"))
        self._black_libraries = _parse_name_list(config.get("black_library"))
        self._show_sidebar_nav = bool(config.get("show_sidebar_nav", True))
        self._show_dashboard = bool(config.get("show_dashboard", True))
        self._push_enabled = bool(config.get("push_enabled"))
        self._push_periods = normalize_periods(config.get("push_periods"))
        self._push_hour = normalize_push_hour(
            config.get("push_hour"), _DEFAULT_PUSH_HOUR
        )
        self._push_image = bool(config.get("push_image", True))
        self._push_compact = bool(config.get("push_compact", False))

    def get_state(self) -> bool:
        """返回插件是否启用。"""
        return self._enabled

    def stop_service(self) -> None:
        """停止插件并清空所有内存缓存。"""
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
                "mediaservers": [],
                "default_period": "month",
                "week_start": 1,
                "cache_ttl": _DEFAULT_CACHE_TTL,
                "min_duration": _DEFAULT_MIN_DURATION,
                "user_mapping": "",
                "black_library": "",
                "show_sidebar_nav": True,
                "show_dashboard": True,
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

    def get_sidebar_nav(self) -> List[Dict[str, Any]]:
        """在启用时向主界面侧栏注册观影报告全页入口。"""
        if not self._enabled or not self._show_sidebar_nav:
            return []
        return [
            {
                "nav_key": "main",
                "title": "观影报告",
                "icon": "mdi-chart-box-outline",
                "section": "discovery",
                "permission": "subscribe",
                "order": 40,
            }
        ]

    def get_dashboard_meta(self) -> Optional[List[Dict[str, str]]]:
        """声明首页仪表板小组件：仅在插件启用且开启小组件开关时返回。"""
        if not self._enabled or not self._show_dashboard:
            return None
        return [{"key": "overview", "name": "观影报告 · 概览"}]

    def get_dashboard(
        self, key: str = "", **kwargs: Any
    ) -> Optional[Tuple[Dict[str, Any], Dict[str, Any], Optional[List[Dict[str, Any]]]]]:
        """首页仪表板小组件：Vue 模式下 elements 返回 None，由前端 Dashboard 组件渲染。"""
        if not self._enabled or not self._show_dashboard:
            return None
        if key and key != "overview":
            return None
        period_names = {"day": "日", "week": "周", "month": "月", "year": "年"}
        period = period_names.get(self._default_period, "月")
        return (
            {"cols": 12, "sm": 8, "md": 6},
            {
                "title": "观影报告 · 概览",
                "subtitle": f"默认统计维度：{period} · 点击查看完整报告",
                "refresh": max(60, self._cache_ttl),
                "border": True,
            },
            None,
        )

    def get_service(self) -> List[Dict[str, Any]]:
        """注册观影报告定时推送服务（日报 / 周报 / 月报 / 年报）。"""
        if not self._enabled or not self._push_enabled or not self._push_periods:
            return []
        services: List[Dict[str, Any]] = []
        for period in self._push_periods:
            cron = build_push_cron(period, self._push_hour, self._week_start)
            try:
                trigger = CronTrigger.from_crontab(cron)
            except Exception as exc:
                logger.warn(f"观影报告{PERIOD_NAMES[period]}推送任务创建失败：{exc}")
                continue
            services.append(
                {
                    "id": f"WatchReportPush_{period}",
                    "name": f"观影报告{PERIOD_NAMES[period]}推送",
                    "trigger": trigger,
                    "func": self._push_period_report,
                    "func_kwargs": {"period": period},
                }
            )
        return services

    def get_api(self) -> List[Dict[str, Any]]:
        """注册观影报告前端使用的插件 API。"""
        return [
            {
                "path": "/meta",
                "endpoint": self.api_meta,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "获取观影报告元信息",
            },
            {
                "path": "/overview",
                "endpoint": self.api_overview,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "获取观影概览与趋势",
            },
            {
                "path": "/ranking",
                "endpoint": self.api_ranking,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "获取电影与剧集榜单",
            },
            {
                "path": "/users",
                "endpoint": self.api_users,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "获取用户观影排行",
            },
            {
                "path": "/poster",
                "endpoint": self.api_poster,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "代理获取条目海报",
            },
            {
                "path": "/refresh",
                "endpoint": self.api_refresh,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "清除缓存并刷新",
            },
            {
                "path": "/push/test",
                "endpoint": self.api_push_test,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "发送一条测试推送消息",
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

    def _connections(self) -> List[MediaConnection]:
        """发现可用的 Emby / Jellyfin 连接。"""
        return discover_connections(self._mediaservers)

    def _active_connection(self) -> Optional[MediaConnection]:
        """返回当前使用的媒体服务器连接（配置优先，否则取第一个）。"""
        connections = self._connections()
        return connections[0] if connections else None

    @staticmethod
    def _client(connection: MediaConnection) -> PlaybackReportClient:
        """为连接创建 Playback Report 客户端。"""
        return PlaybackReportClient(connection, timeout=10.0)

    def _clear_cache(self) -> None:
        """清空全部内存缓存。"""
        with self._cache_lock:
            self._cache.clear()
        self._users_cache.clear()
        self._probe_cache.clear()
        self._series_cache.clear()
        with self._library_lock:
            self._library_cache.clear()
        self._folders_cache.clear()
        with self._poster_lock:
            self._poster_cache.clear()

    def _cache_get(self, key: Tuple[Any, ...]) -> Optional[Any]:
        """读取未过期的缓存项。"""
        if self._cache_ttl <= 0:
            return None
        with self._cache_lock:
            entry = self._cache.get(key)
            if not entry:
                return None
            expire_at, value = entry
            if expire_at < time.time():
                self._cache.pop(key, None)
                return None
            return value

    def _cache_set(self, key: Tuple[Any, ...], value: Any) -> None:
        """写入带过期时间的缓存项。"""
        if self._cache_ttl <= 0:
            return
        with self._cache_lock:
            if len(self._cache) >= 256:
                self._cache.clear()
            self._cache[key] = (time.time() + self._cache_ttl, value)

    def _cached_users(
        self, client: PlaybackReportClient, server_name: str
    ) -> List[Dict[str, str]]:
        """带 10 分钟缓存地读取媒体服务器用户列表。"""
        now = time.time()
        cached = self._users_cache.get(server_name)
        if cached and cached[0] > now:
            return cached[1]
        users = client.list_users()
        self._users_cache[server_name] = (now + 600, users)
        return users

    def _cached_libraries(
        self, client: PlaybackReportClient, server_name: str
    ) -> List[Dict[str, Any]]:
        """带 10 分钟缓存地读取媒体库清单（含库名、ItemId 与目录）。"""
        now = time.time()
        cached = self._folders_cache.get(server_name)
        if cached and cached[0] > now:
            return cached[1]
        folders = client.virtual_folders()
        self._folders_cache[server_name] = (now + 600, folders)
        return folders

    def _cached_library_names(
        self, client: PlaybackReportClient, server_name: str
    ) -> List[str]:
        """读取媒体库名称列表（供设置页选择黑名单媒体库）。"""
        names: List[str] = []
        for folder in self._cached_libraries(client, server_name):
            name = str(folder.get("Name") or "").strip()
            if name and name not in names:
                names.append(name)
        return names

    def _library_name(
        self,
        client: PlaybackReportClient,
        server_name: str,
        item_id: str,
        user_id: str,
        folders: List[Dict[str, Any]],
    ) -> str:
        """
        解析条目所属媒体库名称。

        先按祖先链命中媒体库 ItemId，再按媒体库目录前缀匹配条目路径兜底。

        :param client: Playback Report 客户端
        :param server_name: 服务器名称（缓存键）
        :param item_id: 媒体条目 ID
        :param user_id: 用户上下文（用于条目详情兜底）
        :param folders: 媒体库清单
        :return: 媒体库名称，无法解析时返回空串
        """
        key = f"{server_name}:{item_id}"
        now = time.time()
        with self._library_lock:
            cached = self._library_cache.get(key)
        if cached and cached[0] > now:
            return cached[1]
        name = ""
        if folders:
            ancestor_ids = {item_id}
            for ancestor in client.ancestors(item_id, user_id=user_id or None):
                ancestor_id = str(ancestor.get("Id") or "").strip()
                if ancestor_id:
                    ancestor_ids.add(ancestor_id)
            for folder in folders:
                folder_id = str(folder.get("ItemId") or "").strip()
                if folder_id and folder_id in ancestor_ids:
                    name = str(folder.get("Name") or "").strip()
                    break
            if not name:
                detail = client.item(item_id, user_id=user_id or None) or {}
                path = str(detail.get("Path") or "")
                if path:
                    normalized = path.replace("\\", "/").casefold()
                    matched_prefix = -1
                    for folder in folders:
                        for location in folder.get("Locations") or []:
                            prefix = (
                                str(location or "").replace("\\", "/").rstrip("/")
                            )
                            if not prefix:
                                continue
                            folded = prefix.casefold()
                            if (
                                normalized.startswith(f"{folded}/")
                                and len(folded) > matched_prefix
                            ):
                                matched_prefix = len(folded)
                                name = str(folder.get("Name") or "").strip()
        with self._library_lock:
            if len(self._library_cache) >= 4096:
                self._library_cache.clear()
            self._library_cache[key] = (now + 3600, name)
        return name

    def _blacklisted_item_ids(
        self,
        client: PlaybackReportClient,
        connection: MediaConnection,
        rng: PeriodRange,
        user_id: Optional[str] = None,
    ) -> List[str]:
        """
        计算指定周期内属于黑名单媒体库的条目 ID 列表。

        黑名单为空时直接返回空列表，不产生额外请求；结果与单个条目的
        媒体库归属均带缓存，刷新缓存时一并失效。

        :param client: Playback Report 客户端
        :param connection: 媒体服务器连接
        :param rng: 统计周期
        :param user_id: 可选用户 ID
        :return: 需要从统计中排除的条目 ID 列表
        """
        tokens = [name.casefold() for name in self._black_libraries if name.strip()]
        if not tokens:
            return []
        cache_key = (
            "blacklist",
            connection.name,
            rng.start.isoformat(),
            rng.end.isoformat(),
            user_id or "all",
            self._min_duration,
        )
        cached = self._cache_get(cache_key)
        if cached is not None:
            return list(cached)
        ok, rows, _ = self._query(
            client,
            lambda exclude: build_items_sql(
                rng, user_id, exclude, min_duration=self._min_duration
            ),
            ["item_id", "item_type"],
        )
        if not ok or not rows:
            self._cache_set(cache_key, [])
            return []
        folders = self._cached_libraries(client, connection.name)
        if not folders:
            self._cache_set(cache_key, [])
            return []
        detail_user = str(user_id or "").strip()
        if not detail_user:
            users = self._cached_users(client, connection.name)
            detail_user = str(users[0].get("id") or "") if users else ""
        item_ids: List[str] = []
        for row in rows:
            item_id = str(row.get("item_id") or "").strip()
            if item_id and item_id not in item_ids:
                item_ids.append(item_id)
        if not item_ids:
            self._cache_set(cache_key, [])
            return []

        def matches(item_id: str) -> bool:
            library = self._library_name(
                client, connection.name, item_id, detail_user, folders
            )
            if not library:
                return False
            folded = library.casefold()
            return any(token in folded for token in tokens)

        if len(item_ids) == 1:
            excluded = [item_id for item_id in item_ids if matches(item_id)]
        else:
            with ThreadPoolExecutor(max_workers=6) as pool:
                flags = list(pool.map(matches, item_ids))
            excluded = [
                item_id for item_id, hit in zip(item_ids, flags) if hit
            ]
        self._cache_set(cache_key, excluded)
        return excluded

    def _probe(
        self, client: PlaybackReportClient, connection: MediaConnection
    ) -> Tuple[bool, str]:
        """探测 Playback Report 是否可用（结果缓存 5 分钟）。"""
        now = time.time()
        cached = self._probe_cache.get(connection.name)
        if cached and cached[0] > now:
            return cached[1]
        ok, _, error = client.query(build_probe_sql())
        result = (True, "") if ok else (False, error or "Playback Report 不可用")
        self._probe_cache[connection.name] = (now + 300, result)
        return result

    def _query(
        self,
        client: PlaybackReportClient,
        builder: Any,
        expected_columns: List[str],
    ) -> Tuple[bool, List[Dict[str, Any]], str]:
        """
        执行查询并解析行数据；UserList 表不存在时去掉排除条件重试。

        :param client: Playback Report 客户端
        :param builder: 接收 exclude_users(bool) 返回 SQL 的函数
        :param expected_columns: 列名缺失时的兜底列顺序
        :return: (是否成功, 行字典列表, 错误信息)
        """
        ok, payload, error = client.query(builder(True))
        if not ok and "userlist" in str(error).lower():
            ok, payload, error = client.query(builder(False))
        if not ok:
            return False, [], error or "查询失败"
        return parse_payload(payload, expected_columns)

    @staticmethod
    def _resolve_identity(token: TokenPayload) -> Tuple[str, bool]:
        """
        重读账号状态，返回 (用户名, 是否管理员)。

        :param token: 已验证的令牌载荷
        :return: 用户名与管理员标记
        """
        if token is None or token.sub is None or token.sub <= 0:
            raise HTTPException(status_code=401, detail="请重新登录")
        user = UserOper().get_by_id(token.sub)
        if user is None or not user.is_active:
            raise HTTPException(status_code=401, detail="请重新登录")
        return str(user.name), bool(user.is_superuser)

    def _resolve_viewer(
        self,
        username: str,
        is_admin: bool,
        requested_user: Optional[str],
        users: List[Dict[str, str]],
    ) -> Tuple[Optional[str], str, bool]:
        """
        解析当前请求应当查看的媒体服务器用户。

        :return: (user_id 或 None 表示全部用户, 展示名, 是否已绑定)
        """
        valid_ids = {item["id"]: item["name"] for item in users}
        if is_admin:
            requested = str(requested_user or "").strip()
            if not requested or requested == "all":
                return None, "全部用户", True
            if requested in valid_ids:
                return requested, valid_ids[requested], True
            return None, "全部用户", True
        mapped_name = (
            self._user_mapping.get(username)
            or self._user_mapping.get(username.lower())
            or username
        )
        for user_id, name in valid_ids.items():
            if name == mapped_name or name.lower() == mapped_name.lower():
                return user_id, name, True
        return None, mapped_name, False

    def _poster_item_id(
        self,
        client: PlaybackReportClient,
        server_name: str,
        item_type: str,
        item_id: str,
    ) -> str:
        """剧集条目解析为所属剧集的 SeriesId，用于展示剧集海报。"""
        if item_type != "episode":
            return item_id
        key = f"{server_name}:{item_id}"
        cached = self._series_cache.get(key)
        if cached:
            return cached
        users = self._cached_users(client, server_name)
        detail_user = str(users[0].get("id") or "") if users else ""
        detail = client.item(item_id, user_id=detail_user or None) or {}
        series_id = str(detail.get("SeriesId") or "").strip()
        poster_id = series_id or item_id
        self._series_cache[key] = poster_id
        return poster_id

    # ------------------------------------------------------------------ API 实现

    def api_meta(
        self,
        token: Annotated[TokenPayload, Depends(verify_token)],
    ) -> Dict[str, Any]:
        """返回前端初始化所需的服务器、用户与数据源状态。"""
        username, is_admin = self._resolve_identity(token)
        payload: Dict[str, Any] = {
            "enabled": self._enabled,
            "is_admin": is_admin,
            "username": username,
            "server": None,
            "servers": [],
            "users": [],
            "libraries": [],
            "data_source": {"ok": False, "error": ""},
            "default_period": self._default_period,
            "week_start": self._week_start,
            "today": self._today().strftime("%Y-%m-%d"),
            "cache_ttl": self._cache_ttl,
        }
        connections = self._connections()
        payload["servers"] = [
            {"name": item.name, "type": item.type} for item in connections
        ]
        connection = connections[0] if connections else None
        if connection is None:
            payload["data_source"] = {
                "ok": False,
                "error": "未配置 Emby / Jellyfin 媒体服务器，请先在系统设置中添加",
            }
            return _ok(payload)
        payload["server"] = {"name": connection.name, "type": connection.type}
        client = self._client(connection)
        probe_ok, probe_error = self._probe(client, connection)
        payload["data_source"] = {"ok": probe_ok, "error": probe_error}
        payload["libraries"] = self._cached_library_names(client, connection.name)
        users = self._cached_users(client, connection.name)
        if is_admin:
            payload["users"] = users
        else:
            _, viewer_name, linked = self._resolve_viewer(username, False, None, users)
            payload["users"] = (
                [item for item in users if item["name"] == viewer_name] if linked else []
            )
            payload["viewer"] = {"name": viewer_name, "linked": linked}
        return _ok(payload)

    def api_overview(
        self,
        token: Annotated[TokenPayload, Depends(verify_token)],
        period: str = Query(default=""),
        date: str = Query(default=""),
        user: str = Query(default=""),
    ) -> Dict[str, Any]:
        """返回指定周期的 KPI、趋势、类型分布、时段热力与用户排行。"""
        username, is_admin = self._resolve_identity(token)
        connection = self._active_connection()
        if connection is None:
            return _ok({"ok": False, "error": "未配置 Emby / Jellyfin 媒体服务器"})
        client = self._client(connection)
        users = self._cached_users(client, connection.name)
        user_id, viewer_name, linked = self._resolve_viewer(
            username, is_admin, user, users
        )
        rng = resolve_range(
            period or self._default_period,
            date or self._today().strftime("%Y-%m-%d"),
            week_start=self._week_start,
        )
        if not linked:
            return _ok(
                {
                    "ok": False,
                    "linked": False,
                    "error": f"未找到与当前账号绑定的媒体服务器用户「{viewer_name}」，请联系管理员配置用户映射",
                    "server": connection.name,
                    "period": rng.period,
                    "date": rng.anchor_date.isoformat(),
                    "range": {
                        "label": rng.label,
                        "prev_label": rng.prev_label,
                        "days": rng.days,
                    },
                }
            )
        cache_key = (
            "overview",
            connection.name,
            rng.period,
            rng.anchor_date.isoformat(),
            user_id or "all",
            self._week_start,
            self._min_duration,
        )
        cached = self._cache_get(cache_key)
        if cached is not None:
            data = dict(cached)
            data["cached"] = True
            return _ok(data)

        data = self._build_overview(client, connection, rng, user_id, viewer_name, is_admin)
        if data.get("ok"):
            self._cache_set(cache_key, data)
        return _ok(data)

    def _build_overview(
        self,
        client: PlaybackReportClient,
        connection: MediaConnection,
        rng: PeriodRange,
        user_id: Optional[str],
        viewer_name: str,
        is_admin: bool,
    ) -> Dict[str, Any]:
        """执行概览所需的全部查询并组装返回结构。"""
        exclude_items = self._blacklisted_item_ids(client, connection, rng, user_id)
        prev_rng = replace(rng, start=rng.prev_start, end=rng.prev_end)
        prev_exclude_items = self._blacklisted_item_ids(
            client, connection, prev_rng, user_id
        )
        ok, summary_rows, error = self._query(
            client,
            lambda exclude: build_summary_sql(
                rng.start,
                rng.end,
                user_id,
                exclude,
                exclude_items,
                min_duration=self._min_duration,
            ),
            ["plays", "items", "active_days", "duration"],
        )
        if not ok:
            return {"ok": False, "error": error}
        current = parse_summary(summary_rows)

        prev_ok, prev_rows, _ = self._query(
            client,
            lambda exclude: build_summary_sql(
                rng.prev_start,
                rng.prev_end,
                user_id,
                exclude,
                prev_exclude_items,
                min_duration=self._min_duration,
            ),
            ["plays", "items", "active_days", "duration"],
        )
        previous = parse_summary(prev_rows) if prev_ok else {
            "duration": 0,
            "plays": 0,
            "items": 0,
            "active_days": 0,
        }

        trend_ok, trend_rows, _ = self._query(
            client,
            lambda exclude: build_trend_sql(
                rng, user_id, exclude, exclude_items, min_duration=self._min_duration
            ),
            ["bucket", "plays", "duration"],
        )
        trend = aggregate_trend(trend_rows if trend_ok else [], rng)

        heat_ok, heat_rows, _ = self._query(
            client,
            lambda exclude: build_heatmap_sql(
                rng, user_id, exclude, exclude_items, min_duration=self._min_duration
            ),
            ["w", "h", "plays", "duration"],
        )
        heatmap = aggregate_heatmap(heat_rows if heat_ok else [])

        types_ok, types_rows, _ = self._query(
            client,
            lambda exclude: build_types_sql(
                rng, user_id, exclude, exclude_items, min_duration=self._min_duration
            ),
            ["item_type", "plays", "duration"],
        )
        types = aggregate_types(types_rows if types_ok else [])

        users_ranking: List[Dict[str, Any]] = []
        if is_admin and user_id is None:
            users_ok, user_rows, _ = self._query(
                client,
                lambda exclude: build_users_sql(
                    rng, exclude, exclude_items, min_duration=self._min_duration
                ),
                ["user_id", "plays", "duration"],
            )
            if users_ok:
                users_map = {item["id"]: item["name"] for item in self._cached_users(client, connection.name)}
                users_ranking = aggregate_users(user_rows, users_map)

        return {
            "ok": True,
            "server": connection.name,
            "period": rng.period,
            "date": rng.anchor_date.isoformat(),
            "range": {
                "label": rng.label,
                "prev_label": rng.prev_label,
                "days": rng.days,
            },
            "viewer": {
                "name": viewer_name,
                "user_id": user_id,
                "all_users": user_id is None,
                "is_admin": is_admin,
            },
            "kpis": build_kpis(current, previous, rng),
            "trend": trend,
            "types": types,
            "heatmap": heatmap,
            "users": users_ranking,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "cached": False,
        }

    def api_ranking(
        self,
        token: Annotated[TokenPayload, Depends(verify_token)],
        period: str = Query(default=""),
        date: str = Query(default=""),
        user: str = Query(default=""),
        limit: int = Query(default=_DEFAULT_LIMIT, ge=1, le=10),
    ) -> Dict[str, Any]:
        """返回指定周期的电影 / 剧集 Top 榜单。"""
        username, is_admin = self._resolve_identity(token)
        connection = self._active_connection()
        if connection is None:
            return _ok({"ok": False, "error": "未配置 Emby / Jellyfin 媒体服务器"})
        client = self._client(connection)
        users = self._cached_users(client, connection.name)
        user_id, _, linked = self._resolve_viewer(username, is_admin, user, users)
        rng = resolve_range(
            period or self._default_period,
            date or self._today().strftime("%Y-%m-%d"),
            week_start=self._week_start,
        )
        if not linked:
            return _ok({"ok": False, "linked": False, "movies": [], "tvs": []})
        cache_key = (
            "ranking",
            connection.name,
            rng.period,
            rng.anchor_date.isoformat(),
            user_id or "all",
            limit,
            self._min_duration,
        )
        cached = self._cache_get(cache_key)
        if cached is not None:
            return _ok(dict(cached, cached=True))
        ranked, error = self._build_ranking(
            client, connection, rng, user_id, limit
        )
        if ranked is None:
            return _ok({"ok": False, "error": error, "movies": [], "tvs": []})
        data = {
            "ok": True,
            "movies": ranked["movies"],
            "tvs": ranked["tvs"],
            "cached": False,
        }
        self._cache_set(cache_key, data)
        return _ok(data)

    def _build_ranking(
        self,
        client: PlaybackReportClient,
        connection: MediaConnection,
        rng: PeriodRange,
        user_id: Optional[str],
        limit: int = _DEFAULT_LIMIT,
    ) -> Tuple[Optional[Dict[str, List[Dict[str, Any]]]], str]:
        """查询并归并电影 / 剧集榜单，供报告 API 与推送消息复用。"""
        exclude_items = self._blacklisted_item_ids(client, connection, rng, user_id)
        ok, rows, error = self._query(
            client,
            lambda exclude: build_ranking_sql(
                rng,
                user_id,
                exclude,
                exclude_items=exclude_items,
                min_duration=self._min_duration,
            ),
            ["item_id", "item_type", "item_name", "plays", "duration"],
        )
        if not ok:
            return None, error
        ranked = aggregate_ranking(rows, limit)
        for item in ranked["tvs"]:
            item["poster_item_id"] = self._poster_item_id(
                client, connection.name, "episode", item["item_id"]
            )
        for item in ranked["movies"]:
            item["poster_item_id"] = item["item_id"]
        return ranked, ""

    def api_users(
        self,
        token: Annotated[TokenPayload, Depends(verify_token)],
        period: str = Query(default=""),
        date: str = Query(default=""),
    ) -> Dict[str, Any]:
        """管理员查看指定周期的用户观影排行。"""
        _, is_admin = self._resolve_identity(token)
        if not is_admin:
            raise HTTPException(status_code=403, detail="仅管理员可查看用户排行")
        connection = self._active_connection()
        if connection is None:
            return _ok({"ok": False, "error": "未配置 Emby / Jellyfin 媒体服务器", "users": []})
        client = self._client(connection)
        rng = resolve_range(
            period or self._default_period,
            date or self._today().strftime("%Y-%m-%d"),
            week_start=self._week_start,
        )
        cache_key = (
            "users",
            connection.name,
            rng.period,
            rng.anchor_date.isoformat(),
            self._min_duration,
        )
        cached = self._cache_get(cache_key)
        if cached is not None:
            return _ok(dict(cached, cached=True))
        exclude_items = self._blacklisted_item_ids(client, connection, rng, None)
        ok, rows, error = self._query(
            client,
            lambda exclude: build_users_sql(
                rng, exclude, exclude_items, min_duration=self._min_duration
            ),
            ["user_id", "plays", "duration"],
        )
        if not ok:
            return _ok({"ok": False, "error": error, "users": []})
        users_map = {
            item["id"]: item["name"] for item in self._cached_users(client, connection.name)
        }
        data = {
            "ok": True,
            "users": aggregate_users(rows, users_map),
            "range": {"label": rng.label, "prev_label": rng.prev_label, "days": rng.days},
            "cached": False,
        }
        self._cache_set(cache_key, data)
        return _ok(data)

    def api_poster(
        self,
        token: Annotated[TokenPayload, Depends(verify_token)],
        item_id: str = Query(default=""),
    ) -> FastAPIResponse:
        """代理读取条目海报，前端不接触媒体服务器 API Key。"""
        self._resolve_identity(token)
        connection = self._active_connection()
        if connection is None:
            raise HTTPException(status_code=404, detail="未配置媒体服务器")
        safe_item_id = str(item_id or "").strip()
        cache_key = (connection.name, safe_item_id)
        with self._poster_lock:
            cached = self._poster_cache.get(cache_key)
            if cached is not None:
                self._poster_cache.move_to_end(cache_key)
        if cached is not None:
            content, content_type = cached
            return FastAPIResponse(
                content=content,
                media_type=content_type,
                headers={"Cache-Control": "private, max-age=86400"},
            )
        ok, content, detail = self._client(connection).poster(safe_item_id)
        if not ok or content is None:
            raise HTTPException(status_code=404, detail=detail or "海报获取失败")
        content_type = detail if detail.startswith("image/") else "image/jpeg"
        with self._poster_lock:
            self._poster_cache[cache_key] = (content, content_type)
            while len(self._poster_cache) > _MAX_POSTER_CACHE:
                self._poster_cache.popitem(last=False)
        return FastAPIResponse(
            content=content,
            media_type=content_type,
            headers={"Cache-Control": "private, max-age=86400"},
        )

    def api_refresh(
        self,
        token: Annotated[TokenPayload, Depends(verify_token)],
    ) -> Dict[str, Any]:
        """清除缓存，下一次请求将重新查询媒体服务器。"""
        self._resolve_identity(token)
        self._clear_cache()
        return _ok({"refreshed": True})

    # ------------------------------------------------------------------ 推送消息

    def _report_link(self) -> str:
        """返回报告详情页链接，供推送消息与纯文本回退共用。"""
        try:
            link = settings.MP_DOMAIN(
                f"#/plugins?tab=installed&id={self.__class__.__name__}"
            )
        except Exception:
            return ""
        return str(link or "")

    @staticmethod
    def _safe_int(value: Any) -> int:
        """把聚合值转换为非负整数。"""
        try:
            number = int(float(value))
        except (TypeError, ValueError):
            return 0
        return max(number, 0)

    def _match_server_user(
        self, username: str, users: List[Dict[str, str]]
    ) -> Optional[Tuple[str, str]]:
        """把 MoviePilot 用户名（经用户映射）匹配到媒体服务器用户。"""
        mapped = (
            self._user_mapping.get(username)
            or self._user_mapping.get(username.lower())
            or username
        )
        for item in users:
            user_id = str(item.get("id") or "").strip()
            name = str(item.get("name") or "").strip()
            if user_id and (name == mapped or name.lower() == mapped.lower()):
                return user_id, name
        return None

    def _active_mp_users(self) -> List[Any]:
        """读取启用中的 MoviePilot 用户列表。"""
        try:
            users = UserOper().list()
        except Exception as exc:
            logger.warn(f"观影报告推送读取用户失败：{exc}")
            return []
        return [user for user in users if getattr(user, "is_active", True)]

    # ------------------------------------------------------------------ 推送长图

    def _plugin_id(self) -> str:
        """返回插件实例 ID，用于拼接插件 API 路径。"""
        return str(getattr(self, "plugin_instance_id", "") or self.__class__.__name__)

    def _public_base(self) -> str:
        """返回 MoviePilot 对外访问地址；未配置 APP_DOMAIN 时返回空串。"""
        try:
            base = settings.MP_DOMAIN("")
        except Exception:
            return ""
        return str(base or "").rstrip("/")

    def _image_dir(self) -> Path:
        """推送长图落盘目录（插件数据目录下的 images）。"""
        directory = self.get_data_path() / "images"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _cleanup_images(self, directory: Path, now: float) -> None:
        """每小时最多清理一次超过保留期的长图文件。"""
        if now - self._image_cleanup_at < 3600:
            return
        self._image_cleanup_at = now
        try:
            for item in directory.glob("*.jpg"):
                if now - item.stat().st_mtime > _IMAGE_RETENTION:
                    item.unlink(missing_ok=True)
        except Exception as exc:
            logger.debug(f"观影报告长图清理失败：{exc}")

    def _publish_image(self, content: bytes, digest: str) -> str:
        """把长图写入插件数据目录，并生成带随机 token 的匿名访问地址。"""
        if not content:
            return ""
        base = self._public_base()
        if not base:
            return ""
        try:
            directory = self._image_dir()
            filename = f"{digest}.jpg"
            path = directory / filename
            if not path.exists():
                path.write_bytes(content)
            now = time.time()
            token = secrets.token_urlsafe(18)
            with self._image_lock:
                self._image_tokens = {
                    key: value
                    for key, value in self._image_tokens.items()
                    if value[1] > now
                }
                self._image_tokens[token] = (filename, now + _IMAGE_TOKEN_TTL)
            self._cleanup_images(directory, now)
            prefix = str(getattr(settings, "API_V1_STR", "/api/v1") or "/api/v1").rstrip("/")
            # 地址不带图片后缀：部分反代会把 *.jpg/*.png 结尾的路径当静态资源拦截，
            # 返回 nginx 404 导致通知渠道下载失败；api_image 同时兼容带与不带后缀。
            return f"{base}{prefix}/plugin/{self._plugin_id()}/image/{token}"
        except Exception as exc:
            logger.warn(f"观影报告长图发布失败：{exc}")
            return ""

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

    def _image_digest(self, data: Any, posters: Dict[str, bytes], style: str = "full") -> str:
        """按展示数据、图片样式与海报内容生成缓存摘要，避免重复渲染。"""
        payload = {
            "style": str(style or "full"),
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
            "footer_link": data.footer_link,
        }
        hasher = hashlib.sha1(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode(
                "utf-8"
            )
        )
        for key in sorted(posters):
            hasher.update(hashlib.sha1(posters[key] or b"").digest())
        return hasher.hexdigest()[:16]

    def _build_report_image(
        self,
        period: str,
        rng: PeriodRange,
        client: PlaybackReportClient,
        viewer_name: str,
        overview: Dict[str, Any],
        ranking: Dict[str, List[Dict[str, Any]]],
        link: str,
        compact: bool = False,
    ) -> str:
        """渲染并发布推送图片，返回匿名访问地址；失败或无外网域名时返回空串。

        :param compact: 为 True 时渲染 1200×675 横版精简图，否则渲染完整竖版长图
        """
        if not self._public_base():
            return ""
        try:
            from .image import (
                build_report_image_data,
                render_compact_image,
                render_report_image,
            )
        except Exception as exc:
            logger.warn(f"观影报告图片模块不可用：{exc}")
            return ""

        posters: Dict[str, bytes] = {}
        candidates = list((ranking or {}).get("movies") or [])[:DEFAULT_TOP_LIMIT] + list(
            (ranking or {}).get("tvs") or []
        )[:DEFAULT_TOP_LIMIT]
        for item in candidates:
            poster_id = str(item.get("poster_item_id") or item.get("item_id") or "").strip()
            if not poster_id or poster_id in posters:
                continue
            try:
                ok, content, _ = client.poster(poster_id)
            except Exception:
                ok, content = False, None
            if ok and content:
                posters[poster_id] = content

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
            directory = self._image_dir()
            path = directory / f"{digest}.jpg"
            if path.exists():
                content = path.read_bytes()
            elif compact:
                content = render_compact_image(data)
            else:
                content = render_report_image(data)
            return self._publish_image(content, digest)
        except Exception as exc:
            logger.warn(f"观影报告图片生成失败：{exc}")
            return ""

    def _send_push_for(
        self,
        period: str,
        rng: PeriodRange,
        client: PlaybackReportClient,
        connection: MediaConnection,
        user_id: Optional[str],
        viewer_name: str,
        username: str,
        link: str,
    ) -> bool:
        """为单个收件人生成并发送一条观影报告推送；无观看数据时跳过。"""
        overview = self._build_overview(
            client, connection, rng, user_id, viewer_name, False
        )
        if not overview.get("ok"):
            logger.warn(
                f"观影报告推送跳过（{username}）：{overview.get('error') or '统计失败'}"
            )
            return False
        kpis = overview.get("kpis") or {}
        duration = self._safe_int((kpis.get("duration") or {}).get("value"))
        plays = self._safe_int((kpis.get("plays") or {}).get("value"))
        if duration <= 0 and plays <= 0:
            return False
        ranking, _ = self._build_ranking(
            client, connection, rng, user_id, DEFAULT_TOP_LIMIT
        )
        ranking = ranking or {"movies": [], "tvs": []}
        content, text = build_push_message(
            period,
            rng,
            viewer_name,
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
                client,
                viewer_name,
                overview,
                ranking,
                link,
                compact=self._push_compact,
            )
        if image_url:
            # 方案 B：长图承载完整信息，消息只保留标题、一句导语与链接
            self.post_message(
                mtype=MessageType.Plugin,
                title=content.title,
                text=build_image_caption(period, viewer_name, kpis),
                image=image_url,
                link=link,
                username=username,
            )
            return True
        self.post_message(
            mtype=MessageType.Plugin,
            title=content.title,
            text=text,
            rich_content=content,
            link=link,
            username=username,
        )
        return True

    def _push_period_report(self, period: str) -> None:
        """
        定时推送指定周期的观影报告（推送刚结束的上一周期）。

        按 MoviePilot 启用用户逐个匹配媒体服务器用户并发送个人报告；
        管理员未匹配到媒体服务器用户时，额外发送一条全站汇总。
        """
        period = normalize_period(period)
        if (
            not self._enabled
            or not self._push_enabled
            or period not in self._push_periods
        ):
            return
        connection = self._active_connection()
        if connection is None:
            logger.warn("观影报告推送跳过：未配置 Emby / Jellyfin 媒体服务器")
            return
        client = self._client(connection)
        probe_ok, probe_error = self._probe(client, connection)
        if not probe_ok:
            logger.warn(f"观影报告推送跳过：Playback Report 不可用（{probe_error}）")
            return
        users = self._cached_users(client, connection.name)
        if not users:
            logger.warn("观影报告推送跳过：媒体服务器没有可用用户")
            return
        anchor = (self._today() - timedelta(days=1)).isoformat()
        rng = resolve_range(period, anchor, week_start=self._week_start)
        link = self._report_link()
        sent = 0
        admin_unlinked: Optional[str] = None
        for mp_user in self._active_mp_users():
            username = str(getattr(mp_user, "name", "") or "").strip()
            if not username:
                continue
            matched = self._match_server_user(username, users)
            if matched is None:
                if getattr(mp_user, "is_superuser", False):
                    admin_unlinked = username
                continue
            user_id, viewer_name = matched
            if self._send_push_for(
                period, rng, client, connection, user_id, viewer_name, username, link
            ):
                sent += 1
        if admin_unlinked:
            if self._send_push_for(
                period,
                rng,
                client,
                connection,
                None,
                "全部用户",
                admin_unlinked,
                link,
            ):
                sent += 1
        logger.info(
            f"观影报告{PERIOD_NAMES.get(period, period)}推送完成："
            f"{rng.label}，成功 {sent} 条"
        )

    def api_push_test(
        self,
        token: Annotated[TokenPayload, Depends(verify_token)],
        payload: Optional[Dict[str, Any]] = Body(default=None),
    ) -> Dict[str, Any]:
        """管理员立即发送一条当前周期的测试推送。"""
        username, is_admin = self._resolve_identity(token)
        if not is_admin:
            raise HTTPException(status_code=403, detail="仅管理员可发送测试推送")
        body = payload if isinstance(payload, dict) else {}
        requested = str(body.get("period") or "").strip()
        fallback = self._push_periods[0] if self._push_periods else "week"
        period = normalize_period(requested, fallback)
        connection = self._active_connection()
        if connection is None:
            return _ok({"sent": False, "error": "未配置 Emby / Jellyfin 媒体服务器"})
        client = self._client(connection)
        probe_ok, probe_error = self._probe(client, connection)
        if not probe_ok:
            return _ok(
                {"sent": False, "error": f"Playback Report 不可用：{probe_error}"}
            )
        users = self._cached_users(client, connection.name)
        matched = self._match_server_user(username, users)
        if matched:
            user_id, viewer_name = matched
        else:
            user_id, viewer_name = None, "全部用户"
        rng = resolve_range(
            period, self._today().isoformat(), week_start=self._week_start
        )
        sent = self._send_push_for(
            period,
            rng,
            client,
            connection,
            user_id,
            viewer_name,
            username,
            self._report_link(),
        )
        if not sent:
            return _ok({"sent": False, "error": "当前周期没有可推送的观影数据"})
        return _ok(
            {
                "sent": True,
                "period": period,
                "viewer": viewer_name,
                "range": rng.label,
            }
        )
