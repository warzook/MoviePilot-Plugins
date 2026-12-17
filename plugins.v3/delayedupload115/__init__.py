"""
115 延迟上传插件。

监控本地文件夹，发现新增（或内容变化）的文件，在其大小与修改时间稳定后，
按配置的延迟时间上传到 115 网盘指定文件夹；支持保留/忽略子目录结构、
上传成功后删除源文件（并清理空目录）。
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

from app.schemas.exception import StorageOperationUncertainError
from app.schemas.file import FileItem
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

# 插件数据 key：扫描状态、待上传队列与历史
_STATE_KEY = "state"
# 历史记录保留条数
_HISTORY_LIMIT = 100
# 单轮扫描最多上传的文件数，避免大文件长时间占用扫描线程
_MAX_UPLOADS_PER_SCAN = 2
# 单个文件最大上传尝试次数（含首次）
_MAX_ATTEMPTS = 3
# 失败后每次重试的基准间隔（秒），第 n 次失败后等待 n * 该值
_RETRY_DELAY_SECONDS = 60
# 配置项取值范围
_MIN_DELAY_MINUTES = 1
_MAX_DELAY_MINUTES = 10080
_MIN_STABLE_SECONDS = 0
_MAX_STABLE_SECONDS = 3600
_MIN_SCAN_MINUTES = 1
_MAX_SCAN_MINUTES = 60
# 忽略的隐藏目录/系统目录名
_IGNORED_DIR_NAMES = {
    "@eaDir",
    "#recycle",
    "@Recycle",
    "#Recycle",
    "System Volume Information",
    "$RECYCLE.BIN",
    ".Trash",
    ".Trashes",
    ".Spotlight-V100",
    ".fseventsd",
}
# 忽略的临时文件后缀（下载未完成）
_IGNORED_SUFFIXES = (
    ".!qb",
    ".part",
    ".tmp",
    ".crdownload",
    ".downloading",
    ".aria2",
    ".!ut",
    ".bc!",
    ".unwanted",
    ".partial",
)


def _create_u115_client() -> Any:
    """
    延迟导入并创建 115 存储适配器实例（WeakSingleton，与 MoviePilot 共用同一实例）。

    :return: U115Pan 实例
    """
    from app.modules.filemanager.storages.u115 import U115Pan

    return U115Pan()


def _as_bool(value: Any, default: bool = False) -> bool:
    """
    将配置值解析为布尔值。

    :param value: 原始配置值
    :param default: 无法解析时的默认值
    :return: 布尔值
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on", "是"}:
            return True
        if text in {"0", "false", "no", "off", "否"}:
            return False
    return default


def _bounded_int(value: Any, default: int, low: int, high: int) -> int:
    """
    将配置值解析为范围内的整数，非法值回退默认值。

    :param value: 原始配置值
    :param default: 默认值
    :param low: 允许的最小值
    :param high: 允许的最大值
    :return: 钳制后的整数
    """
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _normalize_remote_folder(raw: Any) -> str:
    """
    规范化 115 网盘内的绝对目录路径。

    :param raw: 用户填写的目标路径
    :return: 以 / 开头、无多余斜杠、无 . 与 .. 的 POSIX 路径
    """
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return "/"
    if not text.startswith("/"):
        text = "/" + text
    parts = [part for part in text.split("/") if part and part not in (".", "..")]
    return "/" + "/".join(parts) if parts else "/"


def _fingerprint(size: Any, mtime: Any) -> str:
    """
    生成文件版本指纹（大小 + 修改时间），用于判断文件是否变化或已处理。

    :param size: 文件大小（字节）
    :param mtime: 文件修改时间戳（秒）
    :return: 指纹字符串
    """
    return f"{int(size)}:{float(mtime):.3f}"


def _format_size(size: Any) -> str:
    """
    将字节数格式化为易读文本。

    :param size: 字节数
    :return: 形如 1.2 MB 的文本
    """
    try:
        value = float(size)
    except (TypeError, ValueError):
        return "-"
    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    index = 0
    while value >= 1024 and index < len(units) - 1:
        value /= 1024
        index += 1
    return f"{value:.1f} {units[index]}" if index else f"{int(value)} {units[0]}"


def _format_time(timestamp: Any) -> str:
    """
    格式化 Unix 时间戳为本地时间文本。

    :param timestamp: Unix 时间戳（秒）
    :return: 时间文本；无效时间返回 -
    """
    try:
        value = float(timestamp)
    except (TypeError, ValueError):
        return "-"
    if value <= 0:
        return "-"
    return time.strftime("%m-%d %H:%M:%S", time.localtime(value))


class DelayedUpload115(_PluginBase):
    """
    监控本地文件夹并将新增文件延迟上传到 115 指定文件夹。
    """

    plugin_name = "115延迟上传"
    plugin_desc = "监控本地文件夹，新增文件稳定后延迟指定时间上传到 115 网盘指定文件夹。"
    plugin_icon = (
        "https://raw.githubusercontent.com/jxxghp/MoviePilot-Frontend/"
        "refs/heads/v3/src/assets/images/misc/u115.png"
    )
    plugin_version = "0.1.0"
    plugin_author = "warzook"
    plugin_config_prefix = "delayedupload115_"
    plugin_order = 30
    auth_level = 1

    # 运行时配置
    _enabled: bool = False
    _monitor_dir: str = ""
    _target_folder: str = "/"
    _delay_minutes: int = 30
    _stable_seconds: int = 30
    _scan_interval_minutes: int = 1
    _keep_structure: bool = True
    _delete_after_upload: bool = False
    _upload_existing: bool = False

    # 扫描锁与内存状态
    _scan_lock: Optional[threading.Lock] = None
    _state: Optional[Dict[str, Any]] = None

    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """
        根据插件配置初始化监控参数并加载持久化的待上传状态。

        :param config: 插件配置字典
        """
        self.stop_service()
        config = config or {}
        self._enabled = _as_bool(config.get("enabled"))
        raw_dir = str(config.get("monitor_dir") or "").strip()
        self._monitor_dir = raw_dir
        self._target_folder = _normalize_remote_folder(config.get("target_folder"))
        self._delay_minutes = _bounded_int(
            config.get("delay_minutes"), 30, _MIN_DELAY_MINUTES, _MAX_DELAY_MINUTES
        )
        self._stable_seconds = _bounded_int(
            config.get("stable_seconds"), 30, _MIN_STABLE_SECONDS, _MAX_STABLE_SECONDS
        )
        self._scan_interval_minutes = _bounded_int(
            config.get("scan_interval_minutes"), 1, _MIN_SCAN_MINUTES, _MAX_SCAN_MINUTES
        )
        self._keep_structure = _as_bool(config.get("keep_structure"), True)
        self._delete_after_upload = _as_bool(config.get("delete_after_upload"), False)
        self._upload_existing = _as_bool(config.get("upload_existing"), False)
        self._scan_lock = threading.Lock()
        self._state = self._load_state(self._monitor_dir) if self._monitor_dir else None
        if self._monitor_dir and not Path(self._monitor_dir).is_absolute():
            logger.warn(
                f"【115延迟上传】监控目录不是绝对路径：{self._monitor_dir}（请填写容器内绝对路径）"
            )

    def get_state(self) -> bool:
        """
        返回插件启用状态。

        :return: 是否启用
        """
        return self._enabled

    def get_service(self) -> Optional[List[Dict[str, Any]]]:
        """
        注册后台定时扫描服务。

        :return: 定时服务列表；未启用时为空
        """
        if not self._enabled:
            return []
        return [
            {
                "id": f"{self.__class__.__name__}Scan",
                "name": "115延迟上传扫描",
                "trigger": "interval",
                "func": self._scan_tick,
                "kwargs": {"minutes": self._scan_interval_minutes},
            }
        ]

    def get_api(self) -> List[Dict[str, Any]]:
        """
        返回插件 API 列表（本插件无额外 API）。

        :return: 空列表
        """
        return []

    def stop_service(self) -> None:
        """
        停止插件运行：清除内存状态与运行标志，不中断已开始上传的文件。
        """
        self._enabled = False
        self._state = None

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        """
        返回插件配置表单与默认配置。

        :return: Vuetify 表单结构、默认配置字典
        """
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "enabled", "label": "启用插件"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "delay_minutes",
                                            "label": "延迟上传时间（分钟）",
                                            "placeholder": "30",
                                            "type": "number",
                                            "hint": "文件稳定后等待多久再上传，1~10080",
                                            "persistentHint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "stable_seconds",
                                            "label": "文件稳定等待（秒）",
                                            "placeholder": "30",
                                            "type": "number",
                                            "hint": "修改时间超过该秒数无变化才算稳定，0~3600",
                                            "persistentHint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "scan_interval_minutes",
                                            "label": "扫描间隔（分钟）",
                                            "placeholder": "1",
                                            "type": "number",
                                            "hint": "后台扫描监控目录的频率，1~60",
                                            "persistentHint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "monitor_dir",
                                            "label": "监控目录（容器内绝对路径）",
                                            "placeholder": "/downloads/待上传115",
                                            "hint": "MoviePilot 容器内可见的绝对路径，例如 /downloads/115待传",
                                            "persistentHint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "target_folder",
                                            "label": "115 目标文件夹路径",
                                            "placeholder": "/待整理",
                                            "hint": "115 网盘内的绝对路径；不存在会自动逐级创建，填 / 表示根目录",
                                            "persistentHint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "keep_structure",
                                            "label": "保留子目录结构",
                                            "hint": "开启后按监控目录内的相对子目录在 115 对应创建目录",
                                            "persistentHint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "delete_after_upload",
                                            "label": "上传成功后删除源文件",
                                            "hint": "上传成功后删除本地文件，并清理空的子目录（不删除监控根目录）",
                                            "persistentHint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "upload_existing",
                                            "label": "同时上传已有文件",
                                            "hint": "关闭时只上传启用后新出现的文件；开启后目录中已有文件也会排队上传",
                                            "persistentHint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": (
                                                "工作方式：定时扫描监控目录 → 新文件大小/修改时间稳定后进入待上传队列 → "
                                                "延迟到期后按「目标路径/子目录/文件名」上传到 115（同名文件跳过）。"
                                                "依赖系统设置中已登录的 115 存储，无需单独填 Cookie。"
                                                "失败会自动重试 3 次，超过上限的文件会在插件页面列出，重新下载/替换该文件后可再次触发。"
                                            ),
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "monitor_dir": "",
            "target_folder": "/",
            "delay_minutes": 30,
            "stable_seconds": 30,
            "scan_interval_minutes": 1,
            "keep_structure": True,
            "delete_after_upload": False,
            "upload_existing": False,
        }

    def get_page(self) -> Optional[List[dict]]:
        """
        返回插件详情页：配置概览、待上传/观察中队列、失败文件与最近记录。

        :return: Vuetify 页面结构
        """
        if not self._enabled:
            return [
                {
                    "component": "VAlert",
                    "props": {
                        "type": "warning",
                        "variant": "tonal",
                        "text": "插件未启用，请先在配置中启用。",
                    },
                }
            ]
        if not self._monitor_dir:
            return [
                {
                    "component": "VAlert",
                    "props": {
                        "type": "warning",
                        "variant": "tonal",
                        "text": "尚未配置监控目录，请填写容器内绝对路径并保存。",
                    },
                }
            ]

        state = self.get_data(_STATE_KEY)
        if not isinstance(state, dict):
            state = {}
        now = time.time()
        watching = state.get("watching") or {}
        pending = state.get("pending") or {}
        failed = state.get("failed") or {}
        history = state.get("history") or []
        current = state.get("current")

        content: List[dict] = []
        summary = (
            f"监控目录：{self._monitor_dir}　|　115 目标目录：{self._target_folder}　|　"
            f"延迟：{self._delay_minutes} 分钟　|　稳定等待：{self._stable_seconds} 秒　|　"
            f"扫描间隔：{self._scan_interval_minutes} 分钟　|　"
            f"保留子目录：{'是' if self._keep_structure else '否'}　|　"
            f"上传后删除源文件：{'是' if self._delete_after_upload else '否'}"
        )
        content.append(
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "text": summary,
                },
            }
        )
        status_text = (
            f"最后扫描：{_format_time(state.get('last_scan'))}　|　"
            f"待上传：{len(pending)}　|　观察中：{len(watching)}　|　失败：{len(failed)}"
        )
        if state.get("baseline_done") is False:
            status_text += "　|　尚未建立初始文件基线，等待首次扫描"
        if state.get("last_error"):
            content.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "warning",
                        "variant": "tonal",
                        "class": "mt-3",
                        "text": f"最近错误：{state.get('last_error')}",
                    },
                }
            )
        content.append(
            {
                "component": "VCard",
                "props": {"variant": "tonal", "class": "mt-3"},
                "content": [
                    {"component": "VCardTitle", "text": "运行状态"},
                    {"component": "VCardText", "text": status_text},
                ],
            }
        )

        if isinstance(current, dict) and current.get("path"):
            content.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "info",
                        "variant": "tonal",
                        "class": "mt-3",
                        "text": (
                            f"正在上传：{current.get('name')}（开始于 {_format_time(current.get('started'))}）"
                        ),
                    },
                }
            )

        # 待上传队列（含观察中的文件）
        queue_rows: List[List[str]] = []
        for path, item in sorted(
            pending.items(), key=lambda pair: float(pair[1].get("due_at", 0))
        ):
            remaining = float(item.get("due_at", 0)) - now
            if remaining > 0:
                minutes = max(1, int((remaining + 59) // 60))
                wait_text = f"等待约 {minutes} 分钟"
            else:
                wait_text = "已到期，等待下一轮扫描"
            attempts = int(item.get("attempts") or 0)
            queue_rows.append(
                [
                    item.get("rel_parent") or "-",
                    Path(path).name,
                    _format_size(item.get("size")),
                    wait_text,
                    f"{attempts}/{_MAX_ATTEMPTS}" if attempts else "-",
                    str(item.get("last_error") or ""),
                ]
            )
        for path, watch in sorted(
            watching.items(), key=lambda pair: float(pair[1].get("first_seen", 0))
        ):
            queue_rows.append(
                [
                    self._relative_parent(Path(path)) or "-",
                    Path(path).name,
                    _format_size(watch.get("size")),
                    "等待文件稳定",
                    "-",
                    "",
                ]
            )
        content.append(
            self._card_with_table(
                f"待上传队列（{len(queue_rows)}）",
                ["子目录", "文件名", "大小", "状态", "重试", "最近错误"],
                queue_rows,
                empty_text="暂无待上传文件。新文件出现后会先在这里显示“等待文件稳定”，随后进入延迟等待。",
            )
        )

        if failed:
            failed_rows = [
                [
                    self._relative_parent(Path(path)) or "-",
                    Path(path).name,
                    _format_time(item.get("time")),
                    str(item.get("message") or ""),
                ]
                for path, item in sorted(
                    failed.items(), key=lambda pair: float(pair[1].get("time", 0)), reverse=True
                )
            ]
            content.append(
                self._card_with_table(
                    f"失败文件（{len(failed)}）",
                    ["子目录", "文件名", "时间", "失败原因"],
                    failed_rows,
                    empty_text="",
                )
            )

        history_rows = []
        for entry in list(reversed(history))[:30]:
            action = entry.get("action")
            action_text = {"uploaded": "上传成功", "skipped": "跳过", "failed": "失败"}.get(
                str(action), str(action)
            )
            history_rows.append(
                [
                    _format_time(entry.get("time")),
                    action_text,
                    Path(str(entry.get("path") or "")).name,
                    str(entry.get("message") or ""),
                ]
            )
        content.append(
            self._card_with_table(
                f"最近记录（最多显示 30 条，共保留 {_HISTORY_LIMIT} 条）",
                ["时间", "结果", "文件名", "说明"],
                history_rows,
                empty_text="暂无上传记录。",
            )
        )
        return content

    @staticmethod
    def _card_with_table(
        title: str, headers: List[str], rows: List[List[str]], empty_text: str
    ) -> dict:
        """
        构造带表格的 Vuetify 卡片。

        :param title: 卡片标题
        :param headers: 表头文本列表
        :param rows: 行数据（每行为与表头等长的文本列表）
        :param empty_text: 无数据时的提示文本
        :return: Vuetify 组件字典
        """
        body: List[dict] = []
        if rows:
            body.append(
                {
                    "component": "VTable",
                    "props": {"density": "compact", "hover": True},
                    "content": [
                        {
                            "component": "thead",
                            "content": [
                                {
                                    "component": "tr",
                                    "content": [
                                        {"component": "th", "text": header} for header in headers
                                    ],
                                }
                            ],
                        },
                        {
                            "component": "tbody",
                            "content": [
                                {
                                    "component": "tr",
                                    "content": [
                                        {"component": "td", "text": str(cell)} for cell in row
                                    ],
                                }
                                for row in rows
                            ],
                        },
                    ],
                }
            )
        elif empty_text:
            body.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": empty_text}})
        return {
            "component": "VCard",
            "props": {"variant": "tonal", "class": "mt-3"},
            "content": [
                {"component": "VCardTitle", "text": title},
                {"component": "VCardText", "content": body},
            ],
        }

    def _load_state(self, monitor_dir: str) -> Dict[str, Any]:
        """
        读取持久化状态；监控目录变化时重建状态（保留空历史）。

        :param monitor_dir: 当前配置的监控目录
        :return: 状态字典
        """
        raw = self.get_data(_STATE_KEY)
        state: Dict[str, Any]
        if isinstance(raw, dict) and raw.get("monitor_dir") == monitor_dir:
            state = raw
        else:
            state = {
                "monitor_dir": monitor_dir,
                "baseline_done": False,
                "watching": {},
                "pending": {},
                "processed": {},
                "failed": {},
                "history": [],
                "last_scan": 0,
                "last_error": "",
                "current": None,
            }
        for key, default in (
            ("watching", {}),
            ("pending", {}),
            ("processed", {}),
            ("failed", {}),
            ("history", []),
            ("last_scan", 0),
            ("last_error", ""),
        ):
            state.setdefault(key, default)
        state.setdefault("baseline_done", False)
        # 上次中断的上传不可能仍在进行，重建实例时清空
        state["current"] = None
        return state

    def _scan_tick(self, *args: Any, **kwargs: Any) -> None:
        """
        后台定时服务入口：串行执行一轮扫描，捕获并记录异常。
        """
        if not self._enabled:
            return
        lock = self._scan_lock
        if lock is None:
            return
        if not lock.acquire(blocking=False):
            logger.info("【115延迟上传】上一轮扫描尚未结束，跳过本轮")
            return
        try:
            self._scan_once(time.time())
        except Exception as err:  # pylint: disable=broad-except
            logger.error(f"【115延迟上传】扫描异常: {err}")
            state = self._state
            if isinstance(state, dict):
                state["last_error"] = f"扫描异常: {err}"
                state["current"] = None
                try:
                    self.save_data(_STATE_KEY, state)
                except Exception:  # pylint: disable=broad-except
                    pass
        finally:
            lock.release()

    def _scan_once(self, now: float) -> None:
        """
        执行一轮扫描：发现新文件、推进稳定/延迟状态、上传到期文件并持久化状态。

        :param now: 当前时间戳（秒），便于测试注入
        """
        state = self._state
        if not isinstance(state, dict):
            return
        root = Path(self._monitor_dir)
        if not root.is_absolute():
            state["last_error"] = "监控目录必须是容器内绝对路径"
            self.save_data(_STATE_KEY, state)
            return
        if not root.is_dir():
            state["last_error"] = f"监控目录不存在或不可访问: {root}"
            self.save_data(_STATE_KEY, state)
            return

        files = self._list_files(root)

        # 首次扫描：如不处理既有文件，则把当前文件记为基线并返回
        if not state.get("baseline_done"):
            if not self._upload_existing:
                for path, info in files.items():
                    state["processed"][path] = _fingerprint(info["size"], info["mtime"])
                state["baseline_done"] = True
                state["last_scan"] = now
                state["last_error"] = ""
                self.save_data(_STATE_KEY, state)
                logger.info(
                    f"【115延迟上传】已建立初始基线，忽略目录中已有 {len(files)} 个文件；"
                    f"之后新增或变化的文件将延迟上传"
                )
                return
            state["baseline_done"] = True

        processed: Dict[str, str] = state["processed"]
        watching: Dict[str, Dict[str, Any]] = state["watching"]
        pending: Dict[str, Dict[str, Any]] = state["pending"]
        failed: Dict[str, Dict[str, Any]] = state["failed"]

        # 清理已不存在的文件记录
        for path in list(processed):
            if path not in files:
                processed.pop(path, None)
        for path in list(watching):
            if path not in files:
                watching.pop(path, None)
        for path in list(pending):
            if path not in files:
                pending.pop(path, None)
                logger.info(f"【115延迟上传】文件已不存在，移出待上传队列: {path}")
        for path in list(failed):
            if path not in files:
                failed.pop(path, None)

        delay_seconds = self._delay_minutes * 60
        for path, info in files.items():
            size = info["size"]
            mtime = info["mtime"]
            rel_parent = info["rel_parent"]
            fingerprint = _fingerprint(size, mtime)

            if processed.get(path) == fingerprint:
                # 已处理且文件版本未变化
                continue
            if path in processed and processed[path] != fingerprint:
                # 同名文件被替换为新版本
                processed.pop(path, None)
                failed.pop(path, None)

            if path in pending:
                item = pending[path]
                if _fingerprint(item.get("size"), item.get("mtime")) != fingerprint:
                    # 延迟期间文件仍在变化，重新计时
                    item.update(
                        size=size,
                        mtime=mtime,
                        rel_parent=rel_parent,
                        due_at=now + delay_seconds,
                        last_error="",
                    )
                continue

            if path in watching:
                watch = watching[path]
                if _fingerprint(watch.get("size"), watch.get("mtime")) != fingerprint:
                    # 大小或修改时间变化，重新开始稳定观察
                    watching[path] = {"size": size, "mtime": mtime, "first_seen": now}
                    continue
                stable_since = max(float(mtime), float(watch.get("first_seen") or now))
                if now - stable_since < self._stable_seconds:
                    continue
                watching.pop(path, None)
                pending[path] = {
                    "size": size,
                    "mtime": mtime,
                    "rel_parent": rel_parent,
                    "due_at": now + delay_seconds,
                    "attempts": 0,
                    "last_error": "",
                }
                logger.info(
                    f"【115延迟上传】发现新文件 {Path(path).name}，将在 {self._delay_minutes} 分钟后上传"
                )
            else:
                watching[path] = {"size": size, "mtime": mtime, "first_seen": now}

        # 处理到期的待上传文件
        due_paths = sorted(
            (path for path, item in pending.items() if float(item.get("due_at", 0)) <= now),
            key=lambda path: float(pending[path].get("due_at", 0)),
        )
        for path in due_paths[:_MAX_UPLOADS_PER_SCAN]:
            self._process_upload(path, pending[path], state, now)

        state["last_scan"] = now
        state["last_error"] = ""
        self.save_data(_STATE_KEY, state)

    def _list_files(self, root: Path) -> Dict[str, Dict[str, Any]]:
        """
        递归列出监控目录下的可处理文件（忽略隐藏文件、系统目录与下载临时后缀）。

        :param root: 监控目录
        :return: 绝对路径字符串 → {size, mtime, rel_parent} 映射
        """
        files: Dict[str, Dict[str, Any]] = {}
        for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
            dirnames[:] = [
                name
                for name in dirnames
                if not name.startswith(".")
                and name not in _IGNORED_DIR_NAMES
                and not (Path(dirpath) / name).is_symlink()
            ]
            for name in filenames:
                if name.startswith("."):
                    continue
                if name.lower().endswith(_IGNORED_SUFFIXES):
                    continue
                file_path = Path(dirpath) / name
                if file_path.is_symlink() or not file_path.is_file():
                    continue
                try:
                    stat = file_path.stat()
                except OSError:
                    continue
                rel = self._relative_parent(file_path)
                files[str(file_path)] = {
                    "size": stat.st_size,
                    "mtime": stat.st_mtime,
                    "rel_parent": rel,
                }
        return files

    def _relative_parent(self, file_path: Path) -> str:
        """
        计算文件相对于监控目录的父目录（POSIX 格式，顶层文件为空字符串）。

        :param file_path: 文件绝对路径
        :return: 相对父目录；不在监控目录内时为空字符串
        """
        try:
            rel = file_path.parent.relative_to(Path(self._monitor_dir))
        except (ValueError, TypeError):
            return ""
        return "" if rel == Path(".") else rel.as_posix()

    def _process_upload(
        self, path: str, item: Dict[str, Any], state: Dict[str, Any], now: float
    ) -> None:
        """
        对单个到期文件执行上传，并根据结果更新待上传队列、失败记录与历史。

        :param path: 本地文件绝对路径
        :param item: 待上传条目
        :param state: 插件状态字典
        :param now: 当前时间戳（秒）
        """
        local_path = Path(path)
        try:
            stat = local_path.stat()
        except OSError:
            state["pending"].pop(path, None)
            return
        fingerprint = _fingerprint(stat.st_size, stat.st_mtime)
        if fingerprint != _fingerprint(item.get("size"), item.get("mtime")):
            # 上传前发现文件仍有变化，回到延迟计时
            item.update(
                size=stat.st_size,
                mtime=stat.st_mtime,
                due_at=now + self._delay_minutes * 60,
                last_error="",
            )
            logger.info(f"【115延迟上传】{local_path.name} 在等待期间发生变化，重新计算延迟")
            return

        rel_parent = self._relative_parent(local_path)
        state["current"] = {"path": path, "name": local_path.name, "started": now}
        self.save_data(_STATE_KEY, state)

        status, message = self._upload_to_115(local_path, rel_parent)
        state["current"] = None

        entry: Dict[str, Any] = {
            "time": now,
            "path": path,
            "name": local_path.name,
            "action": "failed",
            "message": message,
        }
        if status == "uploaded":
            state["processed"][path] = fingerprint
            state["pending"].pop(path, None)
            state["failed"].pop(path, None)
            entry["action"] = "uploaded"
            self._record_history(state, entry)
            logger.info(f"【115延迟上传】上传成功: {local_path.name} -> {message}")
            if self._delete_after_upload:
                self._delete_local_file(local_path, state)
        elif status == "skipped":
            state["processed"][path] = fingerprint
            state["pending"].pop(path, None)
            state["failed"].pop(path, None)
            entry["action"] = "skipped"
            self._record_history(state, entry)
            logger.info(f"【115延迟上传】跳过 {local_path.name}: {message}")
        elif status == "uncertain":
            # 写入结果不确定：不自动重试，交由人工核对
            state["processed"][path] = fingerprint
            state["pending"].pop(path, None)
            state["failed"][path] = {
                "name": local_path.name,
                "message": message,
                "time": now,
                "size": stat.st_size,
                "mtime": stat.st_mtime,
            }
            self._record_history(state, entry)
            logger.error(f"【115延迟上传】{local_path.name} 上传结果不确定: {message}")
        else:
            attempts = int(item.get("attempts") or 0) + 1
            item["attempts"] = attempts
            item["last_error"] = message
            self._record_history(state, entry)
            if attempts >= _MAX_ATTEMPTS:
                state["pending"].pop(path, None)
                state["processed"][path] = fingerprint
                state["failed"][path] = {
                    "name": local_path.name,
                    "message": message,
                    "time": now,
                    "size": stat.st_size,
                    "mtime": stat.st_mtime,
                }
                logger.error(
                    f"【115延迟上传】{local_path.name} 上传失败已达上限（{attempts} 次）: {message}"
                )
            else:
                retry_seconds = _RETRY_DELAY_SECONDS * attempts
                item["due_at"] = now + retry_seconds
                logger.warn(
                    f"【115延迟上传】{local_path.name} 上传失败（第 {attempts} 次），"
                    f"{retry_seconds} 秒后重试: {message}"
                )
        self.save_data(_STATE_KEY, state)

    def _upload_to_115(self, local_path: Path, rel_parent: str) -> Tuple[str, str]:
        """
        将本地文件上传到 115 目标目录（按配置拼接相对子目录）。

        :param local_path: 本地文件路径
        :param rel_parent: 相对于监控目录的父目录（POSIX 字符串）
        :return: (状态, 说明)；状态为 uploaded / skipped / failed / uncertain
        """
        try:
            u115 = _create_u115_client()
        except Exception as err:  # pylint: disable=broad-except
            return "failed", f"初始化 115 存储失败: {err}"
        try:
            if not u115.check():
                return "failed", "115 未登录或授权已失效，请在系统设置中重新登录 115"
        except Exception as err:  # pylint: disable=broad-except
            return "failed", f"115 授权检查失败: {err}"

        folder = PurePosixPath(self._target_folder)
        if self._keep_structure and rel_parent:
            folder = folder / rel_parent
        folder_str = folder.as_posix()

        try:
            if folder_str == "/":
                # 115 根目录使用 cid=0
                dir_item = FileItem(storage="u115", fileid="0", path="/", name="/", type="dir")
            else:
                dir_item = u115.get_folder(Path(folder_str))
        except Exception as err:  # pylint: disable=broad-except
            return "failed", f"获取 115 目标目录失败（{folder_str}）: {err}"
        if not dir_item or getattr(dir_item, "type", None) != "dir":
            return "failed", f"115 目标目录不可用: {folder_str}"
        if folder_str != "/" and not getattr(dir_item, "fileid", None):
            return "failed", f"115 目标目录缺少文件标识: {folder_str}"

        remote_dir = Path(getattr(dir_item, "path", None) or folder_str)
        remote_path = remote_dir / local_path.name
        try:
            if u115.get_item(remote_path) is not None:
                return "skipped", f"115 已存在同名文件: {remote_path.as_posix()}"
        except Exception as err:  # pylint: disable=broad-except
            logger.debug(f"【115延迟上传】查询目标文件是否存在失败 {remote_path}: {err}")

        try:
            uploaded = u115.upload(dir_item, local_path, local_path.name)
        except StorageOperationUncertainError as err:
            return "uncertain", f"上传结果不确定（{remote_path.as_posix()}），请人工核对: {err}"
        except Exception as err:  # pylint: disable=broad-except
            return "failed", f"上传到 115 异常: {err}"
        if not uploaded:
            return "failed", "115 上传返回空结果"
        return "uploaded", remote_path.as_posix()

    def _delete_local_file(self, local_path: Path, state: Dict[str, Any]) -> None:
        """
        上传成功后删除源文件并逐级清理空的子目录（不删除监控根目录）。

        :param local_path: 已上传的本地文件路径
        :param state: 插件状态字典（清理已删除文件的处理记录）
        """
        try:
            local_path.unlink()
        except OSError as err:
            logger.warn(f"【115延迟上传】删除源文件失败 {local_path}: {err}")
            return
        state["processed"].pop(str(local_path), None)

        root = Path(self._monitor_dir)
        parent = local_path.parent
        while parent != root and root in parent.parents:
            try:
                parent.rmdir()
            except OSError:
                break
            logger.info(f"【115延迟上传】已清理空目录: {parent}")
            parent = parent.parent

    @staticmethod
    def _record_history(state: Dict[str, Any], entry: Dict[str, Any]) -> None:
        """
        向状态内的历史记录追加一条并截断到上限。

        :param state: 插件状态字典
        :param entry: 历史条目
        """
        history = state.setdefault("history", [])
        history.append(entry)
        if len(history) > _HISTORY_LIMIT:
            del history[: len(history) - _HISTORY_LIMIT]
