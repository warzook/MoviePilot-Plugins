"""
Emby / Jellyfin 的 Playback Report 查询客户端与连接发现。

所有网络请求经宿主 RequestUtils 发出，返回结构化结果，不抛出业务异常。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from app.sdk.logging import logger

_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SUPPORTED_TYPES = ("emby", "jellyfin")


def _request_utils(timeout: float):
    """
    延迟导入宿主 RequestUtils，避免模块导入期依赖站点扩展。

    :param timeout: 单次请求超时秒数
    :return: RequestUtils 实例
    """
    from app.sdk.network import RequestUtils

    return RequestUtils(timeout=timeout)


@dataclass(frozen=True)
class MediaConnection:
    """一个可用于观影统计的媒体服务器连接。"""

    name: str
    type: str
    host: str
    api_key: str


def normalize_host(value: Any) -> str:
    """把服务器地址规范化为不带尾部斜杠的 HTTP 基地址。"""
    host = str(value or "").strip()
    if not host:
        return ""
    if not host.startswith(("http://", "https://")):
        host = f"http://{host}"
    return host.rstrip("/")


def discover_connections(
    names: Optional[List[str]] = None,
    helper: Any = None,
) -> List[MediaConnection]:
    """
    从 MoviePilot 媒体服务器配置中发现 Emby / Jellyfin 连接。

    :param names: 需要过滤的服务器名称；为空表示全部
    :param helper: MediaServerHelper 实例（测试可注入）
    :return: 连接列表
    """
    wanted = {str(name).strip() for name in (names or []) if str(name).strip()}
    try:
        if helper is None:
            from app.sdk.services import MediaServerHelper

            helper = MediaServerHelper()
        services = helper.get_services()
    except (RuntimeError, TypeError, AttributeError) as error:
        logger.error(f"获取媒体服务器列表失败：{error}")
        return []

    connections: List[MediaConnection] = []
    for name, service in (services or {}).items():
        service_type = str(getattr(service, "type", "") or "").lower()
        if service_type not in _SUPPORTED_TYPES:
            continue
        if wanted and name not in wanted:
            continue
        config_obj = getattr(service, "config", None)
        config = getattr(config_obj, "config", None)
        config = config if isinstance(config, dict) else {}
        host = normalize_host(config.get("host"))
        api_key = str(config.get("apikey") or "").strip()
        if not host or not api_key:
            logger.warning(f"媒体服务器 {name} 缺少地址或 API Key，已跳过")
            continue
        connections.append(
            MediaConnection(
                name=str(name),
                type=service_type,
                host=host,
                api_key=api_key,
            )
        )
    return connections


class PlaybackReportClient:
    """通过 Playback Report 插件的自定义 SQL 接口读取播放记录。"""

    def __init__(self, connection: MediaConnection, timeout: float = 10.0) -> None:
        """
        绑定媒体服务器连接与请求超时。

        :param connection: 媒体服务器连接
        :param timeout: 单次请求超时秒数
        """
        self.connection = connection
        self._timeout = timeout

    def _prefixes(self) -> Tuple[str, ...]:
        """按服务器类型返回 API 前缀的尝试顺序。"""
        if self.connection.type == "jellyfin":
            return ("", "/emby")
        return ("/emby", "")

    def _url(self, prefix: str, path: str) -> str:
        """拼接服务器地址与接口路径。"""
        return f"{self.connection.host}{prefix}{path}"

    def query(self, sql: str) -> Tuple[bool, Any, str]:
        """
        执行一条只读自定义 SQL。

        :param sql: 完整 SQL 字符串（调用方负责构造与转义）
        :return: (是否成功, 返回体 JSON, 错误信息)
        """
        last_error = "无法连接媒体服务器"
        for prefix in self._prefixes():
            response = None
            try:
                response = _request_utils(self._timeout).post_res(
                    url=self._url(prefix, "/user_usage_stats/submit_custom_query"),
                    params={"api_key": self.connection.api_key},
                    data={"CustomQueryString": sql, "ReplaceUserId": False},
                )
                if response is None:
                    last_error = "无法连接媒体服务器"
                    continue
                if response.status_code not in (200, 204):
                    last_error = f"接口返回 HTTP {response.status_code}"
                    continue
                try:
                    payload = response.json()
                except Exception:
                    last_error = "接口返回非 JSON 数据"
                    continue
                if not isinstance(payload, dict):
                    last_error = "接口返回数据格式错误"
                    continue
                if payload.get("results") is None and payload.get("message"):
                    last_error = str(payload.get("message"))
                    continue
                return True, payload, ""
            except Exception as error:  # 网络异常统一降级为可读错误
                last_error = f"请求失败：{error}"
            finally:
                if response is not None:
                    response.close()
        return False, None, last_error

    def list_users(self) -> List[Dict[str, str]]:
        """读取媒体服务器的用户清单（用于把 UserId 映射为用户名）。"""
        for prefix in self._prefixes():
            response = None
            try:
                response = _request_utils(self._timeout).get_res(
                    url=self._url(prefix, "/Users"),
                    params={"api_key": self.connection.api_key},
                )
                if response is None or response.status_code not in (200, 204):
                    continue
                data = response.json() or []
                if not isinstance(data, list):
                    continue
                users: List[Dict[str, str]] = []
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    user_id = str(item.get("Id") or "").strip()
                    if not user_id:
                        continue
                    users.append(
                        {
                            "id": user_id,
                            "name": str(item.get("Name") or "").strip() or user_id,
                        }
                    )
                return users
            except Exception as error:
                logger.debug(f"读取媒体服务器用户失败：{error}")
            finally:
                if response is not None:
                    response.close()
        return []

    def item(self, item_id: str, user_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """
        读取单个媒体条目详情（用于把单集解析到剧集 SeriesId）。

        Emby / Jellyfin 的条目详情接口需要携带用户上下文，否则可能拿不到
        SeriesId；优先走 /Users/{userId}/Items/{itemId}，无用户时再退回通用路由。

        :param item_id: 媒体条目 ID
        :param user_id: 可选用户 ID，用于用户维度条目详情接口
        :return: 条目详情字典；失败返回 None
        """
        if not _ID_PATTERN.match(str(item_id or "")):
            return None
        routes: List[str] = []
        safe_user = str(user_id or "").strip()
        if _ID_PATTERN.match(safe_user):
            routes.append(f"/Users/{safe_user}/Items/{item_id}")
        routes.append(f"/Items/{item_id}")
        for route in routes:
            for prefix in self._prefixes():
                response = None
                try:
                    response = _request_utils(self._timeout).get_res(
                        url=self._url(prefix, route),
                        params={"api_key": self.connection.api_key},
                    )
                    if response is None or response.status_code not in (200, 204):
                        continue
                    data = response.json()
                    if isinstance(data, dict) and data:
                        return data
                except Exception as error:
                    logger.debug(f"读取条目 {item_id} 失败：{error}")
                finally:
                    if response is not None:
                        response.close()
        return None

    def virtual_folders(self) -> List[Dict[str, Any]]:
        """
        读取媒体库清单（名称、库条目 ID 与磁盘目录）。

        用于把播放记录条目反查到所属媒体库，以支持黑名单媒体库过滤。

        :return: 媒体库字典列表；失败返回空列表
        """
        for prefix in self._prefixes():
            response = None
            try:
                response = _request_utils(self._timeout).get_res(
                    url=self._url(prefix, "/Library/VirtualFolders"),
                    params={"api_key": self.connection.api_key},
                )
                if response is None or response.status_code not in (200, 204):
                    continue
                data = response.json() or []
                if isinstance(data, list):
                    return [item for item in data if isinstance(item, dict)]
            except Exception as error:
                logger.debug(f"读取媒体库清单失败：{error}")
            finally:
                if response is not None:
                    response.close()
        return []

    def ancestors(
        self, item_id: str, user_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        读取条目的祖先链，用于定位其所属媒体库。

        :param item_id: 媒体条目 ID
        :param user_id: 可选用户 ID
        :return: 祖先条目字典列表；失败返回空列表
        """
        if not _ID_PATTERN.match(str(item_id or "")):
            return []
        params: Dict[str, Any] = {"api_key": self.connection.api_key}
        safe_user = str(user_id or "").strip()
        if _ID_PATTERN.match(safe_user):
            params["userId"] = safe_user
        for prefix in self._prefixes():
            response = None
            try:
                response = _request_utils(self._timeout).get_res(
                    url=self._url(prefix, f"/Items/{item_id}/Ancestors"),
                    params=params,
                )
                if response is None or response.status_code not in (200, 204):
                    continue
                data = response.json() or []
                if isinstance(data, list):
                    return [item for item in data if isinstance(item, dict)]
            except Exception as error:
                logger.debug(f"读取条目 {item_id} 祖先链失败：{error}")
            finally:
                if response is not None:
                    response.close()
        return []

    def poster(
        self, item_id: str, max_width: int = 300, max_height: int = 450
    ) -> Tuple[bool, Optional[bytes], str]:
        """
        代理读取条目主图，避免把媒体服务器 API Key 暴露给浏览器。

        :param item_id: 媒体条目 ID
        :param max_width: 图片最大宽度
        :param max_height: 图片最大高度
        :return: (是否成功, 图片字节, Content-Type 或错误信息)
        """
        if not _ID_PATTERN.match(str(item_id or "")):
            return False, None, "非法的条目 ID"
        for prefix in self._prefixes():
            response = None
            try:
                response = _request_utils(self._timeout).get_res(
                    url=self._url(prefix, f"/Items/{item_id}/Images/Primary"),
                    params={
                        "api_key": self.connection.api_key,
                        "maxWidth": max_width,
                        "maxHeight": max_height,
                        "quality": 80,
                    },
                )
                if response is None or response.status_code not in (200, 204):
                    continue
                content = response.content
                if not content:
                    continue
                content_type = (
                    response.headers.get("Content-Type") or "image/jpeg"
                ).split(";")[0].strip()
                if not content_type.startswith("image/"):
                    content_type = "image/jpeg"
                return True, content, content_type
            except Exception as error:
                logger.debug(f"读取条目 {item_id} 海报失败：{error}")
            finally:
                if response is not None:
                    response.close()
        return False, None, "海报获取失败"
