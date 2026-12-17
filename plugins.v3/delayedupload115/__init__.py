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
# 上传失败后的重试间隔（秒）：第 1/2/3 次重试分别等待 10 分钟、30 分钟、1 小时
_RETRY_DELAYS_SECONDS = (10 * 60, 30 * 60, 60 * 60)
# 单个文件最大重试次数
_MAX_RETRIES = len(_RETRY_DELAYS_SECONDS)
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


def _format_short_time(timestamp: Any) -> str:
    """
    格式化 Unix 时间戳为不含秒的本地时间文本（用于紧凑列表）。

    :param timestamp: Unix 时间戳（秒）
    :return: 时间文本；无效时间返回 -
    """
    try:
        value = float(timestamp)
    except (TypeError, ValueError):
        return "-"
    if value <= 0:
        return "-"
    return time.strftime("%m-%d %H:%M", time.localtime(value))


def _format_duration(seconds: Any) -> str:
    """
    将秒数格式化为易读的耗时文本。

    :param seconds: 秒数
    :return: 形如 3 分 20 秒 的文本
    """
    try:
        total = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        return "-"
    if total < 60:
        return f"{total} 秒"
    if total < 3600:
        return f"{total // 60} 分 {total % 60} 秒"
    return f"{total // 3600} 小时 {(total % 3600) // 60} 分"


def _format_wait(seconds: Any) -> str:
    """
    将等待秒数格式化为易读的间隔文本。

    :param seconds: 秒数
    :return: 形如 10 分钟 / 30 分钟 / 1 小时 的文本
    """
    try:
        total = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        return "-"
    if total < 60:
        return f"{total} 秒"
    if total < 3600:
        return f"{max(1, (total + 59) // 60)} 分钟"
    hours = total / 3600
    if hours.is_integer():
        return f"{int(hours)} 小时"
    return f"{hours:.1f}".rstrip("0").rstrip(".") + " 小时"


def _same_local_day(timestamp: Any, now: float) -> bool:
    """
    判断时间戳是否与当前时间处于同一本地日期。

    :param timestamp: 待判断的时间戳（秒）
    :param now: 当前时间戳（秒）
    :return: 是否为同一天
    """
    try:
        value = float(timestamp)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    return time.strftime("%Y-%m-%d", time.localtime(value)) == time.strftime(
        "%Y-%m-%d", time.localtime(now)
    )


_HAIRLINE = "rgba(var(--v-border-color), var(--v-border-opacity))"
_MUTED_BG = "rgba(var(--v-theme-on-surface), 0.05)"
_MUTED_TEXT = "rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity))"
_TH_STYLE = (
    f"font-size:11px;font-weight:400;text-align:left;white-space:nowrap;"
    f"color:{_MUTED_TEXT};padding:0 12px 8px 0;"
    f"border-bottom:0.5px solid {_HAIRLINE};background:transparent;"
)
_TD_STYLE = (
    f"font-size:12px;padding:10px 12px 10px 0;"
    f"border-bottom:0.5px solid {_HAIRLINE};vertical-align:top;"
)


def _form_section_title(title: str, first: bool = False) -> dict:
    """
    构造配置表单的分组标题行（细分隔线 + 留白）。

    :param title: 分组标题文本
    :param first: 是否为第一个分组（避免多余的上边距）
    :return: Vuetify 组件字典
    """
    margin = "0" if first else "20px"
    return {
        "component": "VRow",
        "props": {"style": f"margin-top:{margin};margin-bottom:4px;"},
        "content": [
            {
                "component": "VCol",
                "props": {
                    "cols": 12,
                    "style": f"padding:0 0 8px;border-bottom:0.5px solid {_HAIRLINE};",
                },
                "content": [
                    {
                        "component": "VLabel",
                        "props": {"class": "text-subtitle-2 font-weight-medium"},
                        "text": title,
                    }
                ],
            }
        ],
    }


class DelayedUpload115(_PluginBase):
    """
    监控本地文件夹并将新增文件延迟上传到 115 指定文件夹。
    """

    plugin_name = "115延迟上传"
    plugin_desc = "监控本地文件夹，新增文件稳定后延迟指定时间上传到 115 网盘指定文件夹。"
    plugin_icon = (
        "https://raw.githubusercontent.com/warzook/MoviePilot-Plugins/"
        "main/icons/delayedupload115.png"
    )
    plugin_version = "0.1.5"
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
        return (
            [
                {
                    "component": "VForm",
                    "content": [
                        _form_section_title("运行控制", first=True),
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
                                                "model": "enabled",
                                                "label": "启用插件",
                                                "hint": "关闭后停止后台扫描",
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
                                            "component": "VTextField",
                                            "props": {
                                                "model": "scan_interval_minutes",
                                                "label": "扫描间隔",
                                                "suffix": "分钟",
                                                "placeholder": "1",
                                                "type": "number",
                                                "min": _MIN_SCAN_MINUTES,
                                                "max": _MAX_SCAN_MINUTES,
                                                "step": 1,
                                                "hint": f"范围 {_MIN_SCAN_MINUTES}~{_MAX_SCAN_MINUTES}",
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
                                            "component": "VTextField",
                                            "props": {
                                                "model": "stable_seconds",
                                                "label": "稳定等待",
                                                "suffix": "秒",
                                                "placeholder": "30",
                                                "type": "number",
                                                "min": _MIN_STABLE_SECONDS,
                                                "max": _MAX_STABLE_SECONDS,
                                                "step": 1,
                                                "hint": f"范围 {_MIN_STABLE_SECONDS}~{_MAX_STABLE_SECONDS}，期间无变化才算稳定",
                                                "persistentHint": True,
                                            },
                                        }
                                    ],
                                },
                            ],
                        },
                        _form_section_title("上传设置"),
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
                                                "label": "监控目录",
                                                "placeholder": "/downloads/待上传115",
                                                "hint": "容器内绝对路径，例如 /downloads/115待传",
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
                                                "label": "115 目标文件夹",
                                                "placeholder": "/待整理",
                                                "hint": "115 内绝对路径，不存在会自动创建，/ 表示根目录",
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
                                            "component": "VTextField",
                                            "props": {
                                                "model": "delay_minutes",
                                                "label": "延迟上传",
                                                "suffix": "分钟",
                                                "placeholder": "30",
                                                "type": "number",
                                                "min": _MIN_DELAY_MINUTES,
                                                "max": _MAX_DELAY_MINUTES,
                                                "step": 1,
                                                "hint": f"范围 {_MIN_DELAY_MINUTES}~{_MAX_DELAY_MINUTES}，文件稳定后等待多久再上传",
                                                "persistentHint": True,
                                            },
                                        }
                                    ],
                                },
                            ],
                        },
                        _form_section_title("行为选项"),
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
                                                "hint": "按相对子目录在 115 建立对应目录",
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
                                                "hint": "同时清理空的子目录（不删监控根目录）",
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
                                                "hint": "关闭时只处理启用后新增或变化的文件",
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
                                            "component": "div",
                                            "props": {
                                                "class": "text-caption text-medium-emphasis",
                                                "style": "line-height:1.6;",
                                            },
                                            "text": (
                                                "工作方式：定时扫描监控目录，文件稳定后延迟指定时间，按"
                                                "「目标路径/子目录/文件名」上传到 115（同名跳过）。"
                                                "依赖系统设置中已登录的 115 存储；"
                                                "失败自动重试 3 次，超过上限的文件会在插件页列出，替换文件后可重新触发。"
                                            ),
                                        }
                                    ],
                                }
                            ],
                        },
                    ],
                }
            ],
            {
                "enabled": False,
                "monitor_dir": "",
                "target_folder": "/",
                "delay_minutes": 30,
                "stable_seconds": 30,
                "scan_interval_minutes": 1,
                "keep_structure": True,
                "delete_after_upload": False,
                "upload_existing": False,
            },
        )

    def get_page(self) -> Optional[List[dict]]:
        """
        返回插件详情页（轻量单面板布局）：状态条、概览指标带、正在上传、
        待上传队列、失败文件、最近记录与页脚折叠配置摘要。

        :return: Vuetify 页面结构
        """
        if not self._enabled:
            return [self._alert("插件未启用，请先在配置中启用。", "warning", margin=False)]
        if not self._monitor_dir:
            return [
                self._alert("尚未配置监控目录，请填写容器内绝对路径并保存。", "warning", margin=False)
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

        # 顶部：插件名 + 运行状态胶囊
        if state.get("last_error"):
            status_pill = self._pill("最近异常", "warning")
        elif state.get("baseline_done") is not True:
            status_pill = self._pill("等待首次扫描", "info")
        else:
            status_pill = self._pill("监控中", "success")
        content.append(
            {
                "component": "div",
                "props": {"style": "display:flex;align-items:center;gap:10px;"},
                "content": [
                    {
                        "component": "div",
                        "props": {"style": "flex:1;min-width:0;font-size:15px;font-weight:500;"},
                        "text": self.plugin_name,
                    },
                    status_pill,
                ],
            }
        )

        if state.get("last_error"):
            content.append(self._notice(f"最近错误：{state.get('last_error')}", "error"))
        if state.get("baseline_done") is not True:
            content.append(self._notice("尚未建立初始文件基线，等待首次扫描。", "info"))

        # 运行概览标题与最后扫描时间
        content.append(
            {
                "component": "div",
                "props": {"style": "display:flex;align-items:baseline;gap:10px;margin-top:18px;"},
                "content": [
                    {
                        "component": "div",
                        "props": {"style": "font-size:13px;font-weight:500;"},
                        "text": "运行概览",
                    },
                    {
                        "component": "div",
                        "props": {"style": f"margin-left:auto;font-size:11px;color:{_MUTED_TEXT};"},
                        "text": f"最后扫描 {_format_time(state.get('last_scan'))}",
                    },
                ],
            }
        )

        pending_note = "暂无等待任务"
        if pending:
            earliest = min(float(item.get("due_at", 0)) for item in pending.values()) - now
            if earliest <= 0:
                pending_note = "已到期，等待下一轮扫描"
            else:
                pending_note = f"最早约 {max(1, int((earliest + 59) // 60))} 分钟后"
        today_uploaded = sum(
            1
            for entry in history
            if entry.get("action") == "uploaded" and _same_local_day(entry.get("time"), now)
        )
        content.append(
            self._metric_strip(
                [
                    self._metric_cell(
                        "待上传",
                        len(pending),
                        pending_note,
                        "info",
                        "mdi-cloud-upload-outline",
                    ),
                    self._metric_cell(
                        "观察中",
                        len(watching),
                        "等待大小与时间稳定",
                        "warning",
                        "mdi-file-eye-outline",
                    ),
                    self._metric_cell(
                        "失败",
                        len(failed),
                        "处理后自动重新排队",
                        "error" if failed else None,
                        "mdi-alert-circle-outline",
                    ),
                    self._metric_cell(
                        "今日成功",
                        today_uploaded,
                        "按最近记录统计",
                        "success" if today_uploaded else None,
                        "mdi-check-circle-outline",
                    ),
                ]
            )
        )

        # 正在上传提示条
        if isinstance(current, dict) and current.get("path"):
            started = float(current.get("started") or now)
            current_path = Path(str(current.get("path")))
            rel_parent = self._relative_parent(current_path)
            dest_folder = PurePosixPath(self._target_folder)
            if self._keep_structure and rel_parent:
                dest_folder = dest_folder / rel_parent
            dest_path = (dest_folder / current_path.name).as_posix()
            content.append(
                {
                    "component": "div",
                    "props": {
                        "style": (
                            f"margin-top:14px;border:0.5px solid {_HAIRLINE};"
                            "border-radius:12px;padding:12px 14px;"
                            "display:flex;gap:12px;align-items:stretch;"
                        )
                    },
                    "content": [
                        {
                            "component": "div",
                            "props": {
                                "style": (
                                    "width:3px;flex:none;border-radius:2px;"
                                    "background:rgb(var(--v-theme-info));"
                                )
                            },
                        },
                        {
                            "component": "div",
                            "props": {"style": "flex:1;min-width:0;"},
                            "content": [
                                {
                                    "component": "div",
                                    "props": {
                                        "style": "display:flex;align-items:center;gap:10px;"
                                    },
                                    "content": [
                                        {
                                            "component": "VIcon",
                                            "props": {
                                                "size": 18,
                                                "color": "info",
                                                "style": "flex:none;",
                                            },
                                            "text": "mdi-cloud-upload-outline",
                                        },
                                        {
                                            "component": "div",
                                            "props": {"style": "flex:1;min-width:0;"},
                                            "content": [
                                                {
                                                    "component": "div",
                                                    "props": {
                                                        "title": current_path.name,
                                                        "style": (
                                                            "font-size:13px;font-weight:500;"
                                                            "line-height:1.4;overflow:hidden;"
                                                            "text-overflow:ellipsis;"
                                                            "white-space:nowrap;"
                                                        ),
                                                    },
                                                    "text": current_path.name,
                                                },
                                                {
                                                    "component": "div",
                                                    "props": {
                                                        "title": dest_path,
                                                        "style": (
                                                            f"font-size:11px;line-height:1.4;"
                                                            f"margin-top:2px;color:{_MUTED_TEXT};"
                                                            "overflow:hidden;text-overflow:ellipsis;"
                                                            "white-space:nowrap;"
                                                        ),
                                                    },
                                                    "text": f"正在上传至 {dest_path}",
                                                },
                                            ],
                                        },
                                        {
                                            "component": "div",
                                            "props": {
                                                "style": (
                                                    f"flex:none;font-size:11px;white-space:nowrap;"
                                                    f"color:{_MUTED_TEXT};"
                                                )
                                            },
                                            "text": f"已用时 {_format_duration(now - started)}",
                                        },
                                    ],
                                },
                                {
                                    "component": "VProgressLinear",
                                    "props": {
                                        "indeterminate": True,
                                        "color": "info",
                                        "height": 4,
                                        "rounded": True,
                                        "style": "margin-top:10px;",
                                    },
                                },
                            ],
                        },
                    ],
                }
            )

        # 待上传队列（含观察中的文件）
        queue_rows: List[List[dict]] = []
        for path, item in sorted(
            pending.items(), key=lambda pair: float(pair[1].get("due_at", 0))
        ):
            remaining = float(item.get("due_at", 0)) - now
            attempts = int(item.get("attempts") or 0)
            error_text = str(item.get("last_error") or "")
            file_note = ""
            if attempts > 0:
                if remaining > 0:
                    due_text = f"约 {_format_wait(remaining)}后重试"
                else:
                    due_text = "等待下一轮扫描重试"
                status_pill = self._pill("重试中", "warning")
                if error_text:
                    file_note = f"上次失败：{error_text}"
            elif remaining > 0:
                minutes = max(1, int((remaining + 59) // 60))
                due_text = f"约 {minutes} 分钟后上传"
                status_pill = self._pill("延迟等待", "info")
            else:
                due_text = "等待下一轮扫描"
                status_pill = self._pill("已到期", "success")
            queue_rows.append(
                [
                    {
                        "component": "td",
                        "props": {"style": _TD_STYLE + "white-space:nowrap;"},
                        "content": [status_pill],
                    },
                    self._file_cell(
                        Path(path).name, str(item.get("rel_parent") or ""), file_note
                    ),
                    self._cell(_format_size(item.get("size")), "white-space:nowrap;", muted=True),
                    self._cell(due_text, "white-space:nowrap;"),
                    self._cell(
                        f"{attempts}/{_MAX_RETRIES}" if attempts else "—",
                        "white-space:nowrap;",
                        muted=True,
                    ),
                ]
            )
        for path, watch in sorted(
            watching.items(), key=lambda pair: float(pair[1].get("first_seen", 0))
        ):
            queue_rows.append(
                [
                    {
                        "component": "td",
                        "props": {"style": _TD_STYLE + "white-space:nowrap;"},
                        "content": [self._pill("等待稳定", None)],
                    },
                    self._file_cell(Path(path).name, self._relative_parent(Path(path))),
                    self._cell(_format_size(watch.get("size")), "white-space:nowrap;", muted=True),
                    self._cell(
                        f"稳定后延迟 {self._delay_minutes} 分钟",
                        "white-space:nowrap;",
                        muted=True,
                    ),
                    self._cell("—", "white-space:nowrap;", muted=True),
                ]
            )

        content.append(
            self._section_header(
                "待上传队列",
                badge=str(len(queue_rows)),
                right="按到期时间排序" if queue_rows else "",
            )
        )
        if queue_rows:
            content.append(
                self._grid_table(
                    ["状态", "文件", "大小", "预计上传", "重试"],
                    ["96px", "", "76px", "132px", "48px"],
                    queue_rows,
                )
            )
        else:
            content.append(
                self._empty_placeholder(
                    "mdi-cloud-upload-outline",
                    "暂无待上传文件",
                    "新文件出现后会先显示“等待稳定”，随后进入延迟等待。",
                )
            )

        # 失败文件
        if failed:
            content.append(
                self._section_header("失败文件", badge=str(len(failed)), badge_tone="error")
            )
            failed_items = sorted(
                failed.items(), key=lambda pair: float(pair[1].get("time", 0)), reverse=True
            )
            for path, item in failed_items:
                name = Path(path).name
                parent = self._relative_parent(Path(path))
                left_content: List[dict] = [
                    {
                        "component": "div",
                        "props": {
                            "title": name,
                            "style": (
                                "font-size:13px;font-weight:500;line-height:1.4;"
                                "overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"
                            ),
                        },
                        "text": name,
                    }
                ]
                if parent:
                    left_content.append(
                        {
                            "component": "div",
                            "props": {
                                "title": parent,
                                "style": (
                                    f"font-size:11px;line-height:1.4;margin-top:2px;"
                                    f"color:{_MUTED_TEXT};overflow:hidden;"
                                    "text-overflow:ellipsis;white-space:nowrap;"
                                ),
                            },
                            "text": parent,
                        }
                    )
                left_content.append(
                    {
                        "component": "div",
                        "props": {
                            "style": (
                                "font-size:11px;line-height:1.5;margin-top:3px;"
                                "color:rgb(var(--v-theme-error));word-break:break-word;"
                            )
                        },
                        "text": str(item.get("message") or ""),
                    }
                )
                content.append(
                    {
                        "component": "div",
                        "props": {
                            "style": (
                                f"display:flex;gap:12px;align-items:flex-start;"
                                f"padding:10px 0;border-bottom:0.5px solid {_HAIRLINE};"
                            )
                        },
                        "content": [
                            {
                                "component": "div",
                                "props": {"style": "flex:1;min-width:0;"},
                                "content": left_content,
                            },
                            {
                                "component": "div",
                                "props": {
                                    "style": (
                                        f"flex:none;font-size:11px;line-height:1.5;"
                                        f"white-space:nowrap;color:{_MUTED_TEXT};"
                                    )
                                },
                                "text": _format_time(item.get("time")),
                            },
                        ],
                    }
                )
            content.append(
                {
                    "component": "div",
                    "props": {
                        "style": (
                            f"margin-top:10px;background:{_MUTED_BG};border-radius:8px;"
                            "padding:9px 12px;font-size:11px;line-height:1.6;"
                        )
                    },
                    "content": [
                        {
                            "component": "span",
                            "props": {"style": "font-weight:500;"},
                            "text": "处理建议",
                        },
                        {
                            "component": "span",
                            "props": {"class": "text-medium-emphasis"},
                            "text": (
                                "　先确认 115 登录、网络与存储空间正常；结果不确定的文件"
                                "请先到 115 核对是否已存在，再替换或删除本地文件重新排队。"
                            ),
                        },
                    ],
                }
            )

        # 最近记录
        recent = list(reversed(history))[:20]
        content.append(
            self._section_header(
                "最近记录",
                badge=f"最近 {len(recent)} / 共 {len(history)} 条",
                right=f"最多保留 {_HISTORY_LIMIT} 条",
            )
        )
        if not recent:
            content.append(
                {
                    "component": "div",
                    "props": {"class": "text-caption text-medium-emphasis", "style": "padding:10px 0;"},
                    "text": "暂无上传记录。",
                }
            )
        else:
            for entry in recent:
                action = str(entry.get("action") or "")
                action_label, action_tone = {
                    "uploaded": ("上传成功", "success"),
                    "skipped": ("跳过", "info"),
                    "failed": ("失败", "error"),
                }.get(action, (action or "-", None))
                detail_name = Path(str(entry.get("path") or "")).name
                message = str(entry.get("message") or "")
                detail_content: List[dict] = [
                    {
                        "component": "div",
                        "props": {
                            "title": detail_name,
                            "style": (
                                "font-size:12px;line-height:1.4;overflow:hidden;"
                                "text-overflow:ellipsis;white-space:nowrap;"
                            ),
                        },
                        "text": detail_name,
                    }
                ]
                if message:
                    detail_content.append(
                        {
                            "component": "div",
                            "props": {
                                "title": message,
                                "style": (
                                    f"font-size:11px;line-height:1.4;margin-top:2px;"
                                    f"color:{_MUTED_TEXT};overflow:hidden;"
                                    "text-overflow:ellipsis;white-space:nowrap;"
                                ),
                            },
                            "text": message,
                        }
                    )
                content.append(
                    {
                        "component": "div",
                        "props": {
                            "style": (
                                f"display:flex;gap:10px;align-items:flex-start;"
                                f"padding:8px 0;border-bottom:0.5px solid {_HAIRLINE};"
                            )
                        },
                        "content": [
                            {
                                "component": "div",
                                "props": {
                                    "style": (
                                        f"flex:none;width:86px;font-size:11px;"
                                        f"line-height:1.5;white-space:nowrap;color:{_MUTED_TEXT};"
                                    )
                                },
                                "text": _format_short_time(entry.get("time")),
                            },
                            {
                                "component": "div",
                                "props": {"style": "flex:none;width:82px;"},
                                "content": [self._pill(action_label, action_tone, dot=False)],
                            },
                            {
                                "component": "div",
                                "props": {"style": "flex:1;min-width:0;"},
                                "content": detail_content,
                            },
                        ],
                    }
                )

        # 页脚：折叠的当前配置
        config_rows = [
            ("监控目录", self._monitor_dir),
            ("115 目标文件夹", self._target_folder),
            ("延迟上传", f"{self._delay_minutes} 分钟"),
            ("稳定等待", f"{self._stable_seconds} 秒"),
            ("扫描间隔", f"{self._scan_interval_minutes} 分钟"),
            ("保留子目录结构", "是" if self._keep_structure else "否"),
            ("上传成功后删除源文件", "是" if self._delete_after_upload else "否"),
            ("同时上传已有文件", "是" if self._upload_existing else "否"),
        ]
        config_table_rows = []
        for label, value in config_rows:
            config_table_rows.append(
                {
                    "component": "tr",
                    "content": [
                        {
                            "component": "th",
                            "props": {
                                "scope": "row",
                                "style": (
                                    f"text-align:left;font-weight:400;white-space:nowrap;"
                                    f"vertical-align:top;padding:4px 12px 4px 0;color:{_MUTED_TEXT};"
                                ),
                            },
                            "text": label,
                        },
                        {
                            "component": "td",
                            "props": {
                                "style": "padding:4px 0;vertical-align:top;word-break:break-all;"
                            },
                            "text": str(value),
                        },
                    ],
                }
            )
        content.append(
            {
                "component": "VExpansionPanels",
                "props": {
                    "variant": "accordion",
                    "flat": True,
                    "style": (
                        f"margin-top:16px;border-top:0.5px solid {_HAIRLINE};"
                    ),
                },
                "content": [
                    {
                        "component": "VExpansionPanel",
                        "content": [
                            {
                                "component": "VExpansionPanelTitle",
                                "text": f"当前配置（{len(config_rows)} 项）",
                            },
                            {
                                "component": "VExpansionPanelText",
                                "content": [
                                    {
                                        "component": "table",
                                        "props": {
                                            "style": (
                                                "width:100%;border-collapse:collapse;"
                                                "font-size:12px;line-height:1.5;"
                                            )
                                        },
                                        "content": [
                                            {
                                                "component": "tbody",
                                                "content": config_table_rows,
                                            }
                                        ],
                                    }
                                ],
                            },
                        ],
                    }
                ],
            }
        )

        return [
            {
                "component": "VCard",
                "props": {
                    "variant": "outlined",
                    "style": (
                        f"border:0.5px solid {_HAIRLINE};border-radius:16px;"
                        "background:rgb(var(--v-theme-surface));"
                    ),
                },
                "content": [
                    {
                        "component": "VCardText",
                        "props": {"style": "padding:20px 24px 16px;"},
                        "content": content,
                    }
                ],
            }
        ]

    @staticmethod
    def _alert(
        text: str,
        alert_type: str,
        margin: bool = True,
        title: Optional[str] = None,
    ) -> dict:
        """
        构造提示条组件（用于插件未启用/未配置等前置状态提示）。

        :param text: 提示文本
        :param alert_type: VAlert 类型（info / warning / error / success）
        :param margin: 是否添加上边距
        :param title: 可选标题
        :return: Vuetify 组件字典
        """
        props: Dict[str, Any] = {"type": alert_type, "variant": "tonal", "text": text}
        if margin:
            props["class"] = "mt-3"
        if title:
            props["title"] = title
        return {"component": "VAlert", "props": props}

    @staticmethod
    def _pill(label: str, tone: Optional[str] = None, dot: bool = True) -> dict:
        """
        构造轻量胶囊标签，可选带状态圆点；颜色仅使用宿主语义色。

        :param label: 标签文本
        :param tone: 语义色（primary/info/success/warning/error），None 为中性灰
        :param dot: 是否显示前置圆点
        :return: span 组件字典
        """
        if tone:
            background = f"rgba(var(--v-theme-{tone}), 0.10)"
            color = f"rgb(var(--v-theme-{tone}))"
        else:
            background = "rgba(var(--v-theme-on-surface), 0.06)"
            color = _MUTED_TEXT
        style = (
            "display:inline-flex;align-items:center;gap:5px;font-size:11px;"
            "line-height:1.4;padding:2px 8px;border-radius:999px;white-space:nowrap;"
            f"vertical-align:middle;background:{background};color:{color};"
        )
        children: List[dict] = []
        if dot:
            children.append(
                {
                    "component": "span",
                    "props": {
                        "style": f"width:5px;height:5px;border-radius:50%;background:{color};flex:none;"
                    },
                }
            )
        children.append({"component": "span", "text": label})
        return {"component": "span", "props": {"style": style}, "content": children}

    def _section_header(
        self,
        title: str,
        badge: str = "",
        badge_tone: Optional[str] = None,
        right: str = "",
    ) -> dict:
        """
        构造区块标题行：标题、数量徽标与可选的右侧说明。

        :param title: 区块标题
        :param badge: 可选徽标文本
        :param badge_tone: 徽标语义色
        :param right: 可选右侧说明文本
        :return: div 组件字典
        """
        children: List[dict] = [
            {
                "component": "span",
                "props": {"style": "font-size:13px;font-weight:500;"},
                "text": title,
            }
        ]
        if badge:
            if badge_tone:
                badge_bg = f"rgba(var(--v-theme-{badge_tone}), 0.10)"
                badge_color = f"rgb(var(--v-theme-{badge_tone}))"
            else:
                badge_bg = "rgba(var(--v-theme-on-surface), 0.06)"
                badge_color = _MUTED_TEXT
            children.append(
                {
                    "component": "span",
                    "props": {
                        "style": (
                            "font-size:11px;line-height:1.4;padding:1px 7px;"
                            f"border-radius:999px;white-space:nowrap;background:{badge_bg};"
                            f"color:{badge_color};"
                        )
                    },
                    "text": badge,
                }
            )
        if right:
            children.append(
                {
                    "component": "span",
                    "props": {"style": f"margin-left:auto;font-size:11px;white-space:nowrap;color:{_MUTED_TEXT};"},
                    "text": right,
                }
            )
        return {
            "component": "div",
            "props": {"style": "display:flex;align-items:center;gap:8px;margin-top:20px;margin-bottom:8px;"},
            "content": children,
        }

    @staticmethod
    def _metric_cell(
        label: str,
        value: int,
        note: str,
        tone: Optional[str] = None,
        icon: str = "",
    ) -> dict:
        """
        构造概览统计卡片（沿用宿主 app-card-colorful 卡片壳与语义强调色）。

        :param label: 指标名称
        :param value: 指标数值
        :param note: 数值下方的简短说明
        :param tone: 语义色（primary/info/success/warning/error），None 时使用中性灰强调色
        :param icon: 标题左侧的 Material Design 图标名
        :return: div 组件字典
        """
        accent = tone or "on-surface"
        head_children: List[dict] = []
        if icon:
            icon_props: Dict[str, Any] = {"size": "x-small"}
            if tone:
                icon_props["color"] = tone
            head_children.append(
                {
                    "component": "VIcon",
                    "props": icon_props,
                    "text": icon,
                }
            )
        head_children.append({"component": "span", "text": label})
        value_style = "margin-top:8px;font-size:1.25rem;font-weight:700;line-height:1;letter-spacing:0;"
        if tone:
            value_style += f"color:rgb(var(--v-theme-{tone}));"
        return {
            "component": "div",
            "props": {
                "class": "app-card-shell app-card-colorful",
                "style": f"--app-card-accent-rgb: var(--v-theme-{accent});padding:10px 12px;min-width:0;",
            },
            "content": [
                {
                    "component": "div",
                    "props": {
                        "style": (
                            "display:flex;align-items:center;gap:6px;min-width:0;"
                            f"color:{_MUTED_TEXT};font-size:.75rem;font-weight:600;"
                            "line-height:1.25;overflow:hidden;text-overflow:ellipsis;"
                            "white-space:nowrap;"
                        )
                    },
                    "content": head_children,
                },
                {
                    "component": "div",
                    "props": {"style": value_style},
                    "text": str(value),
                },
                {
                    "component": "div",
                    "props": {
                        "style": (
                            f"margin-top:4px;color:{_MUTED_TEXT};font-size:.72rem;"
                            "line-height:1.25;white-space:nowrap;overflow:hidden;"
                            "text-overflow:ellipsis;"
                        )
                    },
                    "text": note,
                },
            ],
        }

    @staticmethod
    def _metric_strip(cells: List[dict]) -> dict:
        """
        构造自适应换行的概览统计卡片网格。

        :param cells: 指标卡片列表
        :return: div 组件字典
        """
        return {
            "component": "div",
            "props": {
                "style": (
                    "display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));"
                    "gap:8px;margin-top:10px;"
                )
            },
            "content": cells,
        }

    @staticmethod
    def _notice(text: str, tone: str = "info") -> dict:
        """
        构造轻量内联提示条（非 VAlert 灰底块）。

        :param text: 提示文本
        :param tone: 语义色
        :return: div 组件字典
        """
        return {
            "component": "div",
            "props": {
                "style": (
                    f"margin-top:12px;padding:8px 12px;border-radius:8px;font-size:12px;"
                    f"line-height:1.5;background:rgba(var(--v-theme-{tone}), 0.08);"
                    f"color:rgb(var(--v-theme-{tone}));"
                )
            },
            "text": text,
        }

    @staticmethod
    def _empty_placeholder(icon: str, title: str, hint: str) -> dict:
        """
        构造虚线边框的空态占位块。

        :param icon: 图标名
        :param title: 空态标题
        :param hint: 补充说明
        :return: div 组件字典
        """
        return {
            "component": "div",
            "props": {
                "style": (
                    "margin-top:10px;border:1px dashed rgba(var(--v-border-color), 0.24);"
                    "border-radius:12px;padding:22px 16px;text-align:center;"
                )
            },
            "content": [
                {
                    "component": "VIcon",
                    "props": {"size": 26, "class": "text-medium-emphasis"},
                    "text": icon,
                },
                {
                    "component": "div",
                    "props": {"class": "text-body-2 font-weight-medium", "style": "margin-top:6px;"},
                    "text": title,
                },
                {
                    "component": "div",
                    "props": {"class": "text-caption text-medium-emphasis", "style": "margin-top:2px;"},
                    "text": hint,
                },
            ],
        }

    @staticmethod
    def _cell(text: Any, extra_style: str = "", muted: bool = False) -> dict:
        """
        构造表格普通单元格。

        :param text: 单元格文本
        :param extra_style: 追加的内联样式
        :param muted: 是否使用弱化文字颜色
        :return: td 组件字典
        """
        props: Dict[str, Any] = {"style": _TD_STYLE + extra_style}
        if muted:
            props["class"] = "text-medium-emphasis"
        return {"component": "td", "props": props, "text": str(text)}

    @staticmethod
    def _file_cell(name: str, parent: str = "", note: str = "") -> dict:
        """
        构造文件名单元格：主行文件名，次行子目录与可选错误说明。

        :param name: 文件名
        :param parent: 相对子目录（为空则不显示）
        :param note: 可选错误说明（例如上次失败原因）
        :return: td 组件字典
        """
        content: List[dict] = [
            {
                "component": "div",
                "props": {
                    "title": name,
                    "style": (
                        "font-size:13px;font-weight:500;line-height:1.4;overflow:hidden;"
                        "text-overflow:ellipsis;white-space:nowrap;"
                    ),
                },
                "text": name,
            }
        ]
        if parent:
            content.append(
                {
                    "component": "div",
                    "props": {
                        "title": parent,
                        "style": (
                            f"font-size:11px;line-height:1.4;margin-top:2px;color:{_MUTED_TEXT};"
                            "overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"
                        ),
                    },
                    "text": parent,
                }
            )
        if note:
            content.append(
                {
                    "component": "div",
                    "props": {
                        "title": note,
                        "style": (
                            "font-size:11px;line-height:1.4;margin-top:2px;"
                            "color:rgb(var(--v-theme-error));overflow:hidden;"
                            "text-overflow:ellipsis;white-space:nowrap;"
                        ),
                    },
                    "text": note,
                }
            )
        return {"component": "td", "props": {"style": _TD_STYLE}, "content": content}

    @staticmethod
    def _grid_table(
        headers: List[str], widths: List[str], rows: List[List[dict]]
    ) -> dict:
        """
        构造带横向滚动的细线表格（列宽固定，文件名列自适应）。

        :param headers: 表头文本列表
        :param widths: 与表头等长的列宽列表（空字符串表示自适应列）
        :param rows: 行数据（每行为单元格字典列表）
        :return: div 组件字典
        """
        col_components: List[dict] = []
        for width in widths:
            col: Dict[str, Any] = {"component": "col"}
            if width:
                col["props"] = {"style": f"width:{width};"}
            col_components.append(col)
        return {
            "component": "div",
            "props": {"style": "overflow-x:auto;"},
            "content": [
                {
                    "component": "table",
                    "props": {
                        "style": (
                            "width:100%;min-width:560px;border-collapse:collapse;"
                            "table-layout:fixed;"
                        )
                    },
                    "content": [
                        {"component": "colgroup", "content": col_components},
                        {
                            "component": "thead",
                            "content": [
                                {
                                    "component": "tr",
                                    "content": [
                                        {
                                            "component": "th",
                                            "props": {"scope": "col", "style": _TH_STYLE},
                                            "text": header,
                                        }
                                        for header in headers
                                    ],
                                }
                            ],
                        },
                        {
                            "component": "tbody",
                            "content": [
                                {"component": "tr", "content": row} for row in rows
                            ],
                        },
                    ],
                }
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
            if attempts > _MAX_RETRIES:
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
                    f"【115延迟上传】{local_path.name} 上传失败已达上限（共尝试 {attempts} 次）: {message}"
                )
            else:
                retry_seconds = _RETRY_DELAYS_SECONDS[attempts - 1]
                item["due_at"] = now + retry_seconds
                logger.warn(
                    f"【115延迟上传】{local_path.name} 上传失败（第 {attempts} 次），"
                    f"{_format_wait(retry_seconds)}后重试: {message}"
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
