"""
观影报告：按日/周/月/年与用户维度，用图表展示 Emby / Jellyfin 观影统计。

数据来自 Emby / Jellyfin 的 Playback Report 插件自定义 SQL 接口，
后端负责周期边界、聚合与缓存，前端 Vue 联邦页面负责图表渲染。
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from typing import Annotated, Any, Dict, List, Optional, Tuple

import pytz
from fastapi import Depends, HTTPException, Query
from fastapi.responses import Response as FastAPIResponse

from app.db.oper.user import UserOper
from app.plugins import _PluginBase
from app.schemas.token import TokenPayload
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

_DEFAULT_CACHE_TTL = 300
_DEFAULT_LIMIT = 5
_MAX_POSTER_CACHE = 120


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
    plugin_version = "0.2.2"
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
    _user_mapping: Dict[str, str] = {}
    _black_libraries: List[str] = []
    _show_sidebar_nav: bool = True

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
        self._user_mapping = {}
        self._black_libraries = []
        self._show_sidebar_nav = True
        if not config:
            return
        self._enabled = bool(config.get("enabled"))
        self._mediaservers = _parse_name_list(config.get("mediaservers"))
        self._default_period = normalize_period(config.get("default_period"), "month")
        self._week_start = normalize_week_start(config.get("week_start", 1))
        self._cache_ttl = _clamp_int(
            config.get("cache_ttl"), 30, 3600, _DEFAULT_CACHE_TTL
        )
        self._user_mapping = _parse_user_mapping(config.get("user_mapping"))
        self._black_libraries = _parse_name_list(config.get("black_library"))
        self._show_sidebar_nav = bool(config.get("show_sidebar_nav", True))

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
                "user_mapping": "",
                "black_library": "",
                "show_sidebar_nav": True,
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
        )
        cached = self._cache_get(cache_key)
        if cached is not None:
            return list(cached)
        ok, rows, _ = self._query(
            client,
            lambda exclude: build_items_sql(rng, user_id, exclude),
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
                rng.start, rng.end, user_id, exclude, exclude_items
            ),
            ["plays", "items", "active_days", "duration"],
        )
        if not ok:
            return {"ok": False, "error": error}
        current = parse_summary(summary_rows)

        prev_ok, prev_rows, _ = self._query(
            client,
            lambda exclude: build_summary_sql(
                rng.prev_start, rng.prev_end, user_id, exclude, prev_exclude_items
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
            lambda exclude: build_trend_sql(rng, user_id, exclude, exclude_items),
            ["bucket", "plays", "duration"],
        )
        trend = aggregate_trend(trend_rows if trend_ok else [], rng)

        heat_ok, heat_rows, _ = self._query(
            client,
            lambda exclude: build_heatmap_sql(rng, user_id, exclude, exclude_items),
            ["w", "h", "plays", "duration"],
        )
        heatmap = aggregate_heatmap(heat_rows if heat_ok else [])

        types_ok, types_rows, _ = self._query(
            client,
            lambda exclude: build_types_sql(rng, user_id, exclude, exclude_items),
            ["item_type", "plays", "duration"],
        )
        types = aggregate_types(types_rows if types_ok else [])

        users_ranking: List[Dict[str, Any]] = []
        if is_admin and user_id is None:
            users_ok, user_rows, _ = self._query(
                client,
                lambda exclude: build_users_sql(rng, exclude, exclude_items),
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
        )
        cached = self._cache_get(cache_key)
        if cached is not None:
            return _ok(dict(cached, cached=True))
        exclude_items = self._blacklisted_item_ids(client, connection, rng, user_id)
        ok, rows, error = self._query(
            client,
            lambda exclude: build_ranking_sql(
                rng, user_id, exclude, exclude_items=exclude_items
            ),
            ["item_id", "item_type", "item_name", "plays", "duration"],
        )
        if not ok:
            return _ok({"ok": False, "error": error, "movies": [], "tvs": []})
        ranked = aggregate_ranking(rows, limit)
        for item in ranked["tvs"]:
            item["poster_item_id"] = self._poster_item_id(
                client, connection.name, "episode", item["item_id"]
            )
        for item in ranked["movies"]:
            item["poster_item_id"] = item["item_id"]
        data = {
            "ok": True,
            "movies": ranked["movies"],
            "tvs": ranked["tvs"],
            "cached": False,
        }
        self._cache_set(cache_key, data)
        return _ok(data)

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
        cache_key = ("users", connection.name, rng.period, rng.anchor_date.isoformat())
        cached = self._cache_get(cache_key)
        if cached is not None:
            return _ok(dict(cached, cached=True))
        exclude_items = self._blacklisted_item_ids(client, connection, rng, None)
        ok, rows, error = self._query(
            client,
            lambda exclude: build_users_sql(rng, exclude, exclude_items),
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
