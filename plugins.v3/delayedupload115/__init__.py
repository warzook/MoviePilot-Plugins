"""
115 延迟上传插件。

监控本地文件夹，发现新增（或内容变化）的文件，在其大小与修改时间稳定后，
按配置的延迟时间上传到 115 网盘指定文件夹；支持保留/忽略子目录结构、
上传成功后删除源文件（并清理空目录）。
"""

from __future__ import annotations

import hashlib
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

from app.sdk.notification import (
    NotificationBlock,
    NotificationContent,
    NotificationField,
    PluginNotificationSample,
    PluginNotificationType,
)

from app.schemas.exception import StorageOperationUncertainError
from app.schemas.file import FileItem
from app.schemas.types import MessageType
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

# 插件通知类型（通知模板中以 notice.type 区分）
_NOTICE_TYPE = "scan_result"
# 插件通知标题
_NOTICE_TITLE = "115延迟上传结果"
# 单个事件在通知中展示的最大长度
_NOTICE_MESSAGE_LIMIT = 200
# 每轮后台补齐旧历史记录文件大小时最多查询 115 的条数
_HISTORY_SIZE_BACKFILL_LIMIT = 10
# 上传阶段展示：阶段 -> (标签, 色调, 说明)
_UPLOAD_PHASE_META = {
    "checking": ("校验中", "warning", "正在计算校验值 / 秒传校验"),
    "uploading": ("正在上传", "info", ""),
    "verifying": ("校验中", "warning", "上传完成，等待 115 校验确认"),
}
# 115 秒传 preid 读取的文件前缀字节数
_CHECK_PREFIX_BYTES = 128 * 1024 * 1024

# 插件数据 key：扫描状态、待上传队列与历史
_STATE_KEY = "state"
# 历史记录默认保留条数
_HISTORY_LIMIT = 100
# 上传失败后的重试间隔（秒）：依次等待 30 分钟、1.5 小时、3 小时、6 小时、12 小时
_RETRY_DELAYS_SECONDS = (30 * 60, 90 * 60, 180 * 60, 360 * 60, 720 * 60)
# 单个文件最大重试次数
_MAX_RETRIES = len(_RETRY_DELAYS_SECONDS)
# 同一轮扫描内允许同时上传的文件数
_MAX_CONCURRENT_UPLOADS = 2
# 配置项取值范围
_MIN_DELAY_MINUTES = 1
_MAX_DELAY_MINUTES = 10080
_MIN_STABLE_SECONDS = 0
_MAX_STABLE_SECONDS = 3600
_MIN_SCAN_MINUTES = 1
_MAX_SCAN_MINUTES = 60
_MIN_QPS_LIMIT = 1
_MAX_QPS_LIMIT = 10
_DEFAULT_QPS_LIMIT = 1
_MIN_HISTORY_LIMIT = 10
_MAX_HISTORY_LIMIT = 1000
# 115 目标目录解析结果缓存有效期（秒）
_FOLDER_CACHE_TTL = 300.0
# 触发 115 风控/限流后的冷却暂停时长（秒）
_RISK_COOLDOWN_SECONDS = 600
# 115 风控/限流相关错误关键字
_RISK_LIMIT_HINTS = (
    "已达到当前访问上限",
    "访问上限",
    "触发限流",
    "检索出错",
    "请求过于频繁",
    "请求频率过高",
)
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


class _QpsLimiter:
    """
    简单 QPS 限速器：保证相邻调用间隔不小于 1/qps 秒。
    """

    def __init__(self, qps: float = _DEFAULT_QPS_LIMIT) -> None:
        self._lock = threading.Lock()
        self._min_interval = 1.0 / max(float(qps), 0.1)
        self._next_at = 0.0

    def set_qps(self, qps: float) -> None:
        """
        更新限速速率。

        :param qps: 每秒允许的最大请求数
        """
        with self._lock:
            self._min_interval = 1.0 / max(float(qps), 0.1)

    def acquire(self) -> None:
        """
        获取一个调用名额，必要时阻塞等待到允许发起下一次请求。
        """
        with self._lock:
            now = time.monotonic()
            wait = self._next_at - now
            if wait > 0:
                self._next_at += self._min_interval
            else:
                self._next_at = now + self._min_interval
                wait = 0.0
        if wait > 0:
            time.sleep(wait)


# 全局 115 开放接口限速器：插件所有请求共用，避免并发上传或失败重试时瞬时请求过多触发风控
_API_QPS_LIMITER = _QpsLimiter(_DEFAULT_QPS_LIMIT)


def _apply_api_throttle(client: Any) -> Any:
    """
    为 115 客户端实例包装 `_request_api`，在每次开放接口请求前经过全局 QPS 限速。

    同一实例只包装一次；客户端未实现 `_request_api` 时原样返回。

    :param client: 115 存储适配器实例
    :return: 已包装（或原样返回）的客户端实例
    """
    original = getattr(client, "_request_api", None)
    if original is None or getattr(client, "_du115_qps_wrapped", False):
        return client

    def throttled_request(*args: Any, **kwargs: Any) -> Any:
        _API_QPS_LIMITER.acquire()
        return original(*args, **kwargs)

    try:
        client._request_api = throttled_request
        client._du115_qps_wrapped = True
    except Exception:  # pylint: disable=broad-except
        return client
    return client


# 当前线程正在进行的上传追踪栈（记录 upload/init 是否返回秒传 status=2）
_UPLOAD_RAPID_TRACK = threading.local()


def _begin_upload_rapid_track() -> Dict[str, Any]:
    """
    开始追踪当前线程的一次上传是否命中 115 秒传。

    :return: 本次上传的追踪帧（rapid 标记）
    """
    frame: Dict[str, Any] = {"rapid": False}
    frames = getattr(_UPLOAD_RAPID_TRACK, "frames", None)
    if not isinstance(frames, list):
        frames = []
        _UPLOAD_RAPID_TRACK.frames = frames
    frames.append(frame)
    return frame


def _end_upload_rapid_track(frame: Dict[str, Any]) -> bool:
    """
    结束当前线程的上传追踪并返回是否命中秒传。

    :param frame: `_begin_upload_rapid_track` 返回的追踪帧
    :return: 命中 115 秒传时返回 True
    """
    frames = getattr(_UPLOAD_RAPID_TRACK, "frames", None)
    if isinstance(frames, list):
        for index in range(len(frames) - 1, -1, -1):
            if frames[index] is frame:
                frames.pop(index)
                break
    return bool(frame.get("rapid"))


def _mark_current_upload_rapid() -> None:
    """将当前线程正在追踪的上传标记为命中 115 秒传。"""
    frames = getattr(_UPLOAD_RAPID_TRACK, "frames", None)
    if isinstance(frames, list) and frames:
        frames[-1]["rapid"] = True


def _mark_rapid_upload_from_response(
    args: Tuple[Any, ...], kwargs: Dict[str, Any], result: Any
) -> None:
    """
    识别 115 `upload/init` 响应中的秒传结果（data.status == 2）并标记当前上传。

    :param args: `_request_api` 位置参数
    :param kwargs: `_request_api` 关键字参数
    :param result: `_request_api` 返回值
    """
    frames = getattr(_UPLOAD_RAPID_TRACK, "frames", None)
    if not isinstance(frames, list) or not frames:
        return
    endpoint = args[1] if len(args) > 1 else kwargs.get("endpoint")
    if endpoint != "/open/upload/init":
        return
    data = result.get("data") if isinstance(result, dict) else None
    if isinstance(data, dict) and str(data.get("status")) == "2":
        frames[-1]["rapid"] = True


def _ensure_upload_init_watch(client: Any) -> None:
    """
    为 115 客户端实例安装/刷新 upload/init 秒传观察器（不改动主程序类）。

    插件热重载后共享的 115 实例可能仍持有旧模块安装的包装，其闭包引用旧模块的
    线程局部追踪状态，导致新模块上传的秒传标记丢失；因此每次上传前都用当前模块
    重新包装，并复用首次记录的原始调用链避免包装层层嵌套。多线程上传各自通过
    线程局部追踪帧隔离。

    :param client: 115 存储适配器实例
    """
    current = getattr(client, "_request_api", None)
    if not callable(current):
        return
    base = getattr(client, "_du115_request_api_base", None)
    if not callable(base):
        base = current
        try:
            client._du115_request_api_base = base
        except Exception:  # pylint: disable=broad-except
            return

    def watched_request(*args: Any, **kwargs: Any) -> Any:
        result = base(*args, **kwargs)
        _mark_rapid_upload_from_response(args, kwargs, result)
        return result

    try:
        client._request_api = watched_request
        client._du115_upload_watch = True
    except Exception:  # pylint: disable=broad-except
        return


def _is_risk_limit_message(message: str) -> bool:
    """
    判断上传失败信息是否由 115 风控/限流导致。

    :param message: 上传结果说明
    :return: 属于风控/限流错误时返回 True
    """
    text = str(message or "")
    return any(hint in text for hint in _RISK_LIMIT_HINTS)


def _u115_cooldown_until(client: Any) -> float:
    """
    读取 MoviePilot 内置 115 适配器的风控冷却截止时间（未冷却或字段不存在返回 0）。

    :param client: 115 存储适配器实例
    :return: 冷却截止时间戳（秒）；未处于冷却中返回 0.0
    """
    try:
        until = float(getattr(client, "_limit_until", 0) or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return until if until > time.time() else 0.0


def _create_u115_client() -> Any:
    """
    延迟导入并创建 115 存储适配器实例（WeakSingleton，与 MoviePilot 共用同一实例）。

    :return: U115Pan 实例
    """
    from app.modules.filemanager.storages.u115 import U115Pan

    return _apply_api_throttle(U115Pan())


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


def _normalize_local_dir(raw: Any) -> str:
    """
    规范化本地监控目录路径（去除首尾空白/引号，以及多余的末尾斜杠）。

    :param raw: 用户填写的本地目录
    :return: 规范化后的路径字符串
    """
    text = str(raw or "").strip().strip('"').strip("'")
    if not text:
        return ""
    return os.path.normpath(text)


def _parse_mappings(raw: Any) -> List[Dict[str, str]]:
    """
    解析目录映射配置文本：每行 `本地目录 => 115 目标文件夹`。

    分隔符支持 `=>`、`->` 与 `|`；省略分隔符时 115 目标文件夹默认为 `/`。
    空行与 # 开头的注释行会被忽略；同一本地目录重复出现时以最后一条为准。

    :param raw: 多行映射配置文本
    :return: [{"local": 本地目录, "target": 115 目标目录}, ...]
    """
    mappings: List[Dict[str, str]] = []
    index_by_local: Dict[str, int] = {}
    for line in str(raw or "").splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        local = text
        target = "/"
        for sep in ("=>", "->", "|"):
            if sep in text:
                local, target = text.split(sep, 1)
                break
        local_dir = _normalize_local_dir(local)
        if not local_dir:
            continue
        mapping = {"local": local_dir, "target": _normalize_remote_folder(target)}
        if local_dir in index_by_local:
            mappings[index_by_local[local_dir]] = mapping
        else:
            index_by_local[local_dir] = len(mappings)
            mappings.append(mapping)
    return mappings


def _format_mappings(mappings: List[Dict[str, str]]) -> str:
    """
    将目录映射列表格式化为多行配置文本（用于表单默认值）。

    :param mappings: 目录映射列表
    :return: 每行一条 `本地目录 => 115 目标目录` 的文本
    """
    return "\n".join(f"{item['local']} => {item['target']}" for item in mappings)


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


def _upload_hashes_cached(u115: Any, local_path: Path) -> bool:
    """
    判断新版 115 适配器是否已缓存该文件的上传摘要（命中时不会重新计算摘要）。

    :param u115: 115 存储客户端实例
    :param local_path: 本地源文件
    :return: 已缓存摘要时返回 True；无法判断或未缓存时返回 False
    """
    try:
        module = sys.modules.get(type(u115).__module__)
        identity_cls = getattr(module, "U115UploadFileIdentity", None)
        state_getter = getattr(u115, "_upload_state", None)
        if identity_cls is None or not callable(getattr(identity_cls, "of", None)):
            return False
        if not callable(state_getter):
            return False
        identity = identity_cls.of(local_path)
        return bool(state_getter().load_hashes(identity))
    except Exception:  # pylint: disable=broad-except
        return False


def _read_upload_progress(path: str) -> Optional[Dict[str, Any]]:
    """
    读取 MoviePilot 运行时的传输进度快照（115 存储适配器按分片写入）。

    :param path: 本地文件绝对路径（与 115 适配器的进度键一致）
    :return: 进度快照字典；模块不可用或无记录时返回 None
    """
    try:
        from app.foundation.crypto import HashUtils
        from app.runtime.progress import ProgressHelper

        snapshot = ProgressHelper(HashUtils.md5(path)).get()
    except Exception:  # pylint: disable=broad-except
        return None
    return snapshot if isinstance(snapshot, dict) else None


def _reset_upload_progress(path: str) -> None:
    """
    清空指定路径遗留的进度快照，避免失败重试时先显示上一次的进度。

    :param path: 本地文件绝对路径
    """
    try:
        from app.foundation.crypto import HashUtils
        from app.runtime.progress import ProgressHelper

        ProgressHelper(HashUtils.md5(path)).end(text="", value=0)
    except Exception:  # pylint: disable=broad-except
        pass


def _start_check_progress(path: str) -> Any:
    """
    开始写入上传前校验阶段的进度快照（计算文件摘要 / 秒传校验）。

    :param path: 本地文件绝对路径（与 115 适配器的进度键一致）
    :return: 进度对象；运行环境不可用时返回 None
    """
    try:
        from app.foundation.crypto import HashUtils
        from app.runtime.progress import ProgressHelper

        helper = ProgressHelper(HashUtils.md5(path))
        helper.start()
        helper.update(value=0, text="校验 0%")
        return helper
    except Exception:  # pylint: disable=broad-except
        return None


def _update_check_progress(helper: Any, percent: float) -> None:
    """
    更新校验阶段进度百分比；进度对象不可用时忽略。

    :param helper: 进度对象
    :param percent: 校验完成百分比（0-100）
    """
    if helper is None:
        return
    try:
        value = max(0.0, min(100.0, float(percent)))
        helper.update(value=value, text=f"校验 {round(value)}%")
    except Exception:  # pylint: disable=broad-except
        pass


def _report_check_progress(helper: Any, start: float, end: float, ratio: float) -> None:
    """
    按阶段区间 [start, end] 与完成比例换算并写入校验进度。

    :param helper: 进度对象
    :param start: 本阶段起始百分比
    :param end: 本阶段结束百分比
    :param ratio: 本阶段完成比例（0-1）
    """
    if helper is None:
        return
    try:
        value = max(0.0, min(1.0, float(ratio)))
    except (TypeError, ValueError):
        value = 0.0
    _update_check_progress(helper, start + (end - start) * value)


def _format_speed(bytes_per_second: Any) -> str:
    """
    将每秒字节数格式化为易读的上传速度文本。

    :param bytes_per_second: 每秒字节数
    :return: 形如 3.4 MB/s 的文本；无效或非正值返回空字符串
    """
    try:
        speed = float(bytes_per_second)
    except (TypeError, ValueError):
        return ""
    if speed <= 0:
        return ""
    return f"{_format_size(speed)}/s"


def _format_elapsed(seconds: Any) -> str:
    """
    将上传耗时格式化为易读文本（不足 1 秒单独提示）。

    :param seconds: 耗时秒数
    :return: 形如 不足 1 秒 / 12 秒 / 1 分 5 秒 的文本；无效值返回空字符串
    """
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return ""
    if value < 1:
        return "不足 1 秒"
    return _format_duration(value)


def _format_wait(seconds: Any) -> str:
    """
    将等待秒数格式化为易读的间隔文本。

    :param seconds: 秒数
    :return: 形如 30 分钟 / 1 小时 30 分钟 / 3 小时 的文本
    """
    try:
        total = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        return "-"
    if total < 60:
        return f"{total} 秒"
    minutes = max(1, (total + 59) // 60)
    hours, rest = divmod(minutes, 60)
    if hours and rest:
        return f"{hours} 小时 {rest} 分钟"
    if hours:
        return f"{hours} 小时"
    return f"{rest} 分钟"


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


# 详情页「失败」指标最多展示的失败记录条数
_FAILED_METRIC_LIMIT = 50


def _size_bytes(value: Any) -> int:
    """
    将记录中的文件大小转换为非负字节数。

    :param value: 原始大小值
    :return: 字节数；无效时返回 0
    """
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _history_entry_size(entry: Dict[str, Any], processed: Any) -> int:
    """
    读取历史记录的文件大小，旧记录缺少 size 时依次从已处理指纹与本地文件补齐。

    :param entry: 历史记录条目
    :param processed: 状态中的已处理指纹字典（值为「大小:修改时间」）
    :return: 字节数；无法获取时返回 0
    """
    size = _size_bytes(entry.get("size"))
    if size > 0:
        return size
    path = str(entry.get("path") or "")
    if not path:
        return 0
    if isinstance(processed, dict):
        fingerprint = processed.get(path)
        if isinstance(fingerprint, str):
            try:
                value = int(fingerprint.split(":", 1)[0].strip())
            except ValueError:
                value = 0
            if value > 0:
                return value
    try:
        return max(0, Path(path).stat().st_size)
    except OSError:
        return 0


def _state_overview(state: Any, now: float) -> Dict[str, int]:
    """
    统计详情页指标卡与通知共用的全局概览数据。

    :param state: 插件状态字典
    :param now: 当前时间戳（秒）
    :return: 含各项数量与对应文件总大小的指标字典
    """
    data = state if isinstance(state, dict) else {}
    watching = data.get("watching") if isinstance(data.get("watching"), dict) else {}
    pending = data.get("pending") if isinstance(data.get("pending"), dict) else {}
    failed = data.get("failed") if isinstance(data.get("failed"), dict) else {}
    processed = data.get("processed") if isinstance(data.get("processed"), dict) else {}
    history = data.get("history") if isinstance(data.get("history"), list) else []
    today_uploaded = 0
    today_uploaded_size = 0
    for entry in history:
        if (
            not isinstance(entry, dict)
            or entry.get("action") != "uploaded"
            or not _same_local_day(entry.get("time"), now)
        ):
            continue
        today_uploaded += 1
        today_uploaded_size += _history_entry_size(entry, processed)
    retrying = 0
    pending_size = 0
    retrying_size = 0
    for item in pending.values():
        if not isinstance(item, dict):
            continue
        try:
            attempts = int(item.get("attempts") or 0)
        except (TypeError, ValueError):
            attempts = 0
        item_size = _size_bytes(item.get("size"))
        pending_size += item_size
        if attempts > 0:
            retrying += 1
            retrying_size += item_size
    failed_entries = 0
    failed_size = retrying_size
    for item in failed.values():
        if not isinstance(item, dict):
            continue
        failed_entries += 1
        if failed_entries <= _FAILED_METRIC_LIMIT:
            failed_size += _size_bytes(item.get("size"))
    watching_size = sum(
        _size_bytes(item.get("size"))
        for item in watching.values()
        if isinstance(item, dict)
    )
    return {
        "today_uploaded": today_uploaded,
        "today_uploaded_size": today_uploaded_size,
        "pending": len(pending),
        "pending_size": pending_size,
        "watching": len(watching),
        "watching_size": watching_size,
        "failed": retrying + min(failed_entries, _FAILED_METRIC_LIMIT),
        "failed_size": failed_size,
    }


class DelayedUpload115(_PluginBase):
    """
    监控本地文件夹并将新增文件延迟上传到 115 指定文件夹。

    支持「仅秒传」模式：仅尝试 115 秒传，不实际传输文件内容。
    """

    plugin_name = "115延迟上传"
    plugin_desc = "监控本地文件夹，新增文件稳定后延迟指定时间上传到 115 网盘指定文件夹。"
    plugin_icon = (
        "https://raw.githubusercontent.com/warzook/MoviePilot-Plugins/"
        "main/icons/delayedupload115.png"
    )
    plugin_version = "1.1.2"
    plugin_author = "warzook"
    plugin_config_prefix = "delayedupload115_"
    plugin_order = 30
    auth_level = 1

    # 运行时配置
    _enabled: bool = False
    # 目录映射：本地监控目录 -> 115 目标文件夹（一一对应）
    _mappings: List[Dict[str, str]] = []
    _monitor_dir: str = ""
    _target_folder: str = "/"
    _delay_minutes: int = 30
    _stable_seconds: int = 30
    _scan_interval_minutes: int = 1
    _keep_structure: bool = True
    _delete_after_upload: bool = False
    _upload_existing: bool = False
    # 仅秒传模式：开启后只尝试 115 秒传，不实际传输文件内容
    _rapid_only: bool = False
    # 一次性开关：保存配置后立即执行一轮扫描，随后自动关闭
    _onlyonce: bool = False
    # 通知开关：仅当扫描产生上传结果变化时推送
    _notify: bool = False
    # 富文本通知：开启时附带结构化内容，关闭时仅发送纯文本
    _rich_notify: bool = True
    # 侧栏入口：开启时在 MoviePilot 主界面侧边栏显示插件入口
    _show_sidebar_nav: bool = True
    # 首页仪表板小组件：开启时在首页提供「115延迟上传 · 概览」卡片
    _show_dashboard: bool = True
    # 历史记录最多保留条数
    _history_limit: int = _HISTORY_LIMIT

    # 扫描锁与内存状态
    _scan_lock: Optional[threading.Lock] = None
    _state: Optional[Dict[str, Any]] = None
    # 状态读写锁：扫描线程与上传工作线程互斥修改 state
    _state_lock: Optional[threading.RLock] = None
    _size_backfill_running: bool = False
    # 已提交上传（含排队中）尚未结束：path -> 待上传条目
    _inflight: Optional[Dict[str, Dict[str, Any]]] = None
    # 上传完成事件缓冲：每轮扫描时合并推送一条通知
    _notice_events: Optional[List[Dict[str, Any]]] = None
    # 持久上传执行器（最多同时上传 _MAX_CONCURRENT_UPLOADS 个）
    _upload_executor: Optional[ThreadPoolExecutor] = None
    # 同步上传模式（测试用）：提交后等待本轮任务完成并按到期顺序应用结果
    _sync_uploads: bool = False
    # 上传线程安全保护与运行态跟踪
    _upload_lock: Optional[threading.Lock] = None
    # 正在上传中的文件：path -> {path, name, started, size, root, rel_parent, target}
    _active_uploads: Optional[Dict[str, Dict[str, Any]]] = None
    # 每个上传文件的速度采样：path -> {percent, time, speed}
    _speed_tracks: Optional[Dict[str, Dict[str, Any]]] = None
    # 上传运行时代次：stop_service 时递增，旧任务完成后不再写入状态
    _upload_generation: int = 0
    # 115 开放接口最大 QPS（插件侧限速）
    _qps_limit: int = _DEFAULT_QPS_LIMIT
    # 115 目标目录解析缓存：目标目录 -> (过期时间, dir_item)
    _folder_cache: Optional[Dict[str, Tuple[float, Any]]] = None
    # 风控/限流暂停上传截止时间（时间戳，秒）
    _risk_pause_until: float = 0.0

    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """
        根据插件配置初始化监控参数并加载持久化的待上传状态。

        :param config: 插件配置字典
        """
        # 配置热更新时保留进行中的上传运行态（线程池、排队任务与进度跟踪），
        # 避免重复创建上传线程池导致并发数超过上限、同一文件被重复上传
        config = config or {}
        self._enabled = _as_bool(config.get("enabled"))
        raw_mappings = str(config.get("monitor_mappings") or "").strip()
        if raw_mappings:
            self._mappings = _parse_mappings(raw_mappings)
        else:
            # 兼容旧版单目录配置（monitor_dir / target_folder）
            legacy_dir = _normalize_local_dir(config.get("monitor_dir"))
            if legacy_dir:
                self._mappings = [
                    {
                        "local": legacy_dir,
                        "target": _normalize_remote_folder(config.get("target_folder")),
                    }
                ]
            else:
                self._mappings = []
        self._monitor_dir = self._mappings[0]["local"] if self._mappings else ""
        self._target_folder = self._mappings[0]["target"] if self._mappings else "/"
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
        self._rapid_only = _as_bool(config.get("rapid_only"), False)
        self._qps_limit = _bounded_int(
            config.get("qps_limit"), _DEFAULT_QPS_LIMIT, _MIN_QPS_LIMIT, _MAX_QPS_LIMIT
        )
        self._onlyonce = _as_bool(config.get("onlyonce"))
        self._notify = _as_bool(config.get("notify"), False)
        self._rich_notify = _as_bool(config.get("rich_notify"), True)
        self._show_sidebar_nav = _as_bool(config.get("show_sidebar_nav"), True)
        self._show_dashboard = _as_bool(config.get("show_dashboard"), True)
        self._history_limit = _bounded_int(
            config.get("history_limit"),
            _HISTORY_LIMIT,
            _MIN_HISTORY_LIMIT,
            _MAX_HISTORY_LIMIT,
        )
        if self._scan_lock is None:
            self._scan_lock = threading.Lock()
        if self._state_lock is None:
            self._state_lock = threading.RLock()
        if self._upload_lock is None:
            self._upload_lock = threading.Lock()
        if self._inflight is None:
            self._inflight = {}
        if self._notice_events is None:
            self._notice_events = []
        if self._active_uploads is None:
            self._active_uploads = {}
        if self._speed_tracks is None:
            self._speed_tracks = {}
        if self._folder_cache is None:
            self._folder_cache = {}
        _API_QPS_LIMITER.set_qps(self._qps_limit)
        if self._upload_executor is None:
            self._upload_executor = ThreadPoolExecutor(
                max_workers=_MAX_CONCURRENT_UPLOADS, thread_name_prefix="du115-upload"
            )
        with self._state_lock:
            self._state = self._load_state() if self._mappings else None
            if self._trim_history(self._state):
                self.save_data(_STATE_KEY, self._state)
        for mapping in self._mappings:
            local_dir = mapping["local"]
            if local_dir and not Path(local_dir).is_absolute():
                logger.warn(
                    f"【115延迟上传】监控目录不是绝对路径：{local_dir}（请填写容器内绝对路径）"
                )
        if self._onlyonce:
            # 先关闭一次性开关并写回配置，避免下次重启重复触发
            self._onlyonce = False
            self._persist_config()
            if self._mappings:
                logger.info("【115延迟上传】收到立即扫描请求，即将执行一轮扫描")
                self._schedule_once_scan()

    def _persist_config(self) -> None:
        """
        将当前运行配置写回插件配置，用于关闭一次性开关「立即扫描一次」。
        """
        self.update_config(
            {
                "enabled": self._enabled,
                "monitor_mappings": _format_mappings(self._mappings),
                "delay_minutes": self._delay_minutes,
                "stable_seconds": self._stable_seconds,
                "scan_interval_minutes": self._scan_interval_minutes,
                "keep_structure": self._keep_structure,
                "delete_after_upload": self._delete_after_upload,
                "upload_existing": self._upload_existing,
                "rapid_only": self._rapid_only,
                "qps_limit": self._qps_limit,
                "notify": self._notify,
                "rich_notify": self._rich_notify,
                "show_sidebar_nav": self._show_sidebar_nav,
                "show_dashboard": self._show_dashboard,
                "history_limit": self._history_limit,
                "onlyonce": False,
            }
        )

    def _schedule_once_scan(self) -> None:
        """
        在短暂延迟后执行一轮即时扫描，避免阻塞插件配置保存请求。
        """
        timer = threading.Timer(3.0, self._run_once_scan)
        timer.daemon = True
        timer.start()

    def _run_once_scan(self) -> None:
        """
        立即扫描一次：复用带锁的扫描入口，插件未启用时也可手动触发。
        """
        self._scan_tick(force=True)

    @staticmethod
    def _notice_counts(events: List[Dict[str, Any]]) -> Dict[str, int]:
        """
        统计扫描事件中各上传结果的数量。

        可重试的失败计入 retrying，仅达到重试上限的最终失败计入 failed；
        `uploaded` 为本轮上传成功总数（含秒传），其中秒传成功数另计入 `rapid`；
        「已存在跳过」不进入通知，因此不参与统计。

        :param events: 本轮扫描产生的事件列表
        :return: 按动作分类的数量字典
        """
        counts = {
            "uploaded": 0,
            "rapid": 0,
            "failed": 0,
            "retrying": 0,
            "uncertain": 0,
        }
        for event in events:
            action = str(event.get("action") or "")
            if action == "failed":
                if event.get("retry_seconds") is not None:
                    counts["retrying"] += 1
                else:
                    counts["failed"] += 1
            elif action == "uploaded":
                counts["uploaded"] += 1
                if event.get("rapid"):
                    counts["rapid"] += 1
            elif action in counts:
                counts[action] += 1
        return counts

    @staticmethod
    def _event_source(event: Dict[str, Any], show_source: bool) -> str:
        """
        多监控目录时生成事件来源标签（目录名/相对子目录）。

        :param event: 单个事件字典
        :param show_source: 是否显示来源标签
        :return: 来源文本，单目录或无法识别时为空字符串
        """
        if not show_source:
            return ""
        root = str(event.get("root") or "")
        rel_parent = str(event.get("rel_parent") or "")
        parts = [part for part in (Path(root).name if root else "", rel_parent) if part]
        return "/".join(parts)

    @staticmethod
    def _remote_folder(path: str) -> str:
        """
        提取 115 目标路径所在目录。

        通知条目已用标题展示文件名，正文只需给出所在目录，避免文件名重复出现。

        :param path: 115 远端 POSIX 路径
        :return: 目录路径；无法提取时为空字符串
        """
        text = str(path or "").strip()
        if not text:
            return ""
        parent = PurePosixPath(text).parent.as_posix()
        return "" if parent in ("", ".") else parent

    def _uncertain_detail(self, message: str) -> str:
        """
        精简单个「结果不确定」事件的通知说明，保留目标目录与异常原因。

        :param message: 上传结果说明
        :return: 通知用说明文本
        """
        prefix = "上传结果不确定（"
        marker = "），请人工核对"
        index = message.find(marker, len(prefix)) if message.startswith(prefix) else -1
        if index > 0:
            folder = self._remote_folder(message[len(prefix) : index].strip())
            reason = message[index + len(marker) :].lstrip(":： ").strip()
            if folder:
                detail = f"上传结果不确定，请人工核对：{folder}"
                return f"{detail}（{reason}）" if reason else detail
        return message

    def _event_detail(self, event: Dict[str, Any], show_source: bool) -> str:
        """
        生成单条事件在通知中的可读说明。

        :param event: 单个事件字典
        :param show_source: 是否附带来源标签
        :return: 事件说明文本
        """
        action = str(event.get("action") or "")
        message = str(event.get("message") or "")
        if action == "failed":
            attempts = int(event.get("attempts") or 1)
            retry_seconds = event.get("retry_seconds")
            if retry_seconds:
                detail = f"第 {attempts} 次失败，{_format_wait(retry_seconds)}后重试：{message}"
            else:
                detail = f"已达重试上限（共尝试 {attempts} 次）：{message}"
        elif action == "uploaded":
            folder = self._remote_folder(message)
            detail = f"已上传至 {folder}" if folder else message
        elif action == "uncertain":
            detail = self._uncertain_detail(message)
        else:
            detail = message
        if len(detail) > _NOTICE_MESSAGE_LIMIT:
            detail = detail[: _NOTICE_MESSAGE_LIMIT - 1] + "…"
        source = self._event_source(event, show_source)
        return f"[{source}] {detail}" if source else detail

    def _build_notification_content(
        self,
        events: List[Dict[str, Any]],
        pending_count: int,
        now: Optional[float] = None,
        footer: Optional[str] = None,
        overview: Optional[Dict[str, int]] = None,
    ) -> NotificationContent:
        """
        将本轮扫描事件转换为渠道无关的结构化通知。

        :param events: 本轮扫描产生的事件列表
        :param pending_count: 当前待上传队列数量
        :param now: 通知时间戳（秒），省略时使用当前时间
        :param footer: 自定义页脚，省略时使用时间与来源
        :param overview: 全局概览指标（今日成功/待上传/观察中/失败），省略时按默认值展示
        :return: 结构化通知内容
        """
        counts = self._notice_counts(events)
        roots = {str(event.get("root") or "") for event in events if event.get("root")}
        show_source = len(roots) > 1
        processed = counts["uploaded"]
        summary = overview or {}
        fields = [
            NotificationField(
                "🟢 今日成功", str(int(summary.get("today_uploaded", 0) or 0))
            ),
            NotificationField(
                "🔵 待上传", str(int(summary.get("pending", pending_count) or 0))
            ),
            NotificationField(
                "🟠 观察中", str(int(summary.get("watching", 0) or 0))
            ),
            NotificationField("🔴 失败", str(int(summary.get("failed", 0) or 0))),
            NotificationField("秒传成功", str(counts["rapid"])),
            NotificationField(
                "上传成功", str(counts["uploaded"] - counts["rapid"])
            ),
            NotificationField("上传失败", str(counts["failed"])),
            NotificationField("结果不确定", str(counts["uncertain"])),
            NotificationField("当前待上传", str(pending_count)),
            NotificationField("本轮完成", str(processed)),
        ]
        blocks: List[NotificationBlock] = []
        groups = (
            ("failed", "❌ 上传失败"),
            ("retrying", "⏳ 重试中"),
            ("uncertain", "⚠️ 结果不确定"),
            ("rapid", "⚡ 秒传成功"),
            ("uploaded", "✅ 上传成功"),
        )
        for action, label in groups:
            if action == "failed":
                rows = [
                    event
                    for event in events
                    if event.get("action") == "failed"
                    and event.get("retry_seconds") is None
                ]
            elif action == "retrying":
                rows = [
                    event
                    for event in events
                    if event.get("action") == "failed"
                    and event.get("retry_seconds") is not None
                ]
            elif action == "rapid":
                rows = [
                    event
                    for event in events
                    if event.get("action") == "uploaded" and event.get("rapid")
                ]
            elif action == "uploaded":
                rows = [
                    event
                    for event in events
                    if event.get("action") == "uploaded" and not event.get("rapid")
                ]
            else:
                rows = [event for event in events if event.get("action") == action]
            if not rows:
                continue
            # 每个状态分组都合并为一条默认折叠的明细块，展开后仍可查看全部文件
            details = [
                f"{event.get('name') or '未知文件'}："
                f"{self._event_detail(event, show_source)}"
                for event in rows
            ]
            blocks.append(
                NotificationBlock(
                    title=f"{label} · {len(rows)}",
                    text="\n".join(details),
                    collapsed=True,
                )
            )
        timestamp = time.time() if now is None else now
        footer_text = footer or f"{_format_time(timestamp)} · 来源：{self.plugin_name}"
        return NotificationContent(
            title=_NOTICE_TITLE, fields=fields, blocks=blocks, footer=footer_text
        )

    @staticmethod
    def _build_template_vars(
        events: List[Dict[str, Any]],
        pending_count: int,
        plain_text: str,
        overview: Optional[Dict[str, int]] = None,
    ) -> Dict[str, Any]:
        """
        构造通知模板的顶层变量，取值均为可序列化的 JSON 数据。

        :param events: 本轮扫描产生的事件列表
        :param pending_count: 当前待上传队列数量
        :param plain_text: 纯文本通知正文
        :param overview: 全局概览指标（今日成功/待上传/观察中/失败）
        :return: 模板变量字典
        """
        counts = DelayedUpload115._notice_counts(events)
        summary = overview or {}
        return {
            "uploaded": counts["uploaded"],
            "rapid": counts["rapid"],
            "normal_uploaded": counts["uploaded"] - counts["rapid"],
            "failed": counts["failed"],
            "retrying": counts["retrying"],
            "uncertain": counts["uncertain"],
            "pending": pending_count,
            "today_uploaded": int(summary.get("today_uploaded", 0) or 0),
            "watching": int(summary.get("watching", 0) or 0),
            "failed_total": int(summary.get("failed", 0) or 0),
            "events": [
                {
                    "name": str(event.get("name") or ""),
                    "action": str(event.get("action") or ""),
                    "rapid": bool(event.get("rapid")),
                    "message": str(event.get("message") or "")[:_NOTICE_MESSAGE_LIMIT],
                }
                for event in events
            ],
            "text": plain_text,
        }

    def _notify_scan_results(
        self, events: List[Dict[str, Any]], state: Dict[str, Any], now: float
    ) -> None:
        """
        扫描产生上传结果变化时发送通知；无变化不发送。

        :param events: 本轮扫描产生的事件列表（同一批上传结果合并为一条通知）
        :param state: 插件状态字典
        :param now: 当前时间戳（秒）
        """
        if not self._notify or not events:
            return
        pending_count = len(state.get("pending") or {})
        overview = _state_overview(state, now)
        content = self._build_notification_content(
            events, pending_count, now, overview=overview
        )
        plain_text = content.plain_text()
        payload: Dict[str, Any] = {
            "mtype": MessageType.Plugin,
            "title": _NOTICE_TITLE,
            "text": plain_text,
            "notice_type": _NOTICE_TYPE,
            "template_vars": self._build_template_vars(
                events, pending_count, plain_text, overview
            ),
        }
        if self._rich_notify:
            payload["rich_content"] = content
        try:
            self.post_message(**payload)
        except Exception as err:  # pylint: disable=broad-except
            logger.error(f"【115延迟上传】发送通知失败: {err}")

    def get_notification_types(self) -> List[PluginNotificationType]:
        """
        声明插件通知类型与预览样本，供通知模板设置页展示和试发。

        :return: 插件通知类型列表
        """
        sample_events = [
            {
                "name": "示例电影.mkv",
                "action": "uploaded",
                "rapid": True,
                "message": "/待整理/示例电影.mkv",
                "root": "/downloads/待上传115",
                "rel_parent": "",
            },
            {
                "name": "示例纪录片.mkv",
                "action": "uploaded",
                "message": "/待整理/示例纪录片.mkv",
                "root": "/downloads/待上传115",
                "rel_parent": "",
            },
            {
                "name": "示例剧集.mkv",
                "action": "failed",
                "message": "上传到 115 异常: 网络超时",
                "root": "/downloads/待上传115",
                "rel_parent": "S01",
                "attempts": 1,
                "retry_seconds": 600,
            },
        ]
        sample_overview = {
            "today_uploaded": 2,
            "pending": 2,
            "watching": 1,
            "failed": 1,
        }
        sample_content = self._build_notification_content(
            sample_events,
            pending_count=2,
            footer=f"示例数据 · 来源：{self.plugin_name}",
            overview=sample_overview,
        )
        sample_text = sample_content.plain_text()
        return [
            PluginNotificationType(
                type=_NOTICE_TYPE,
                name="上传结果通知",
                description="扫描过程中有文件上传成功或失败时发送结果汇总",
                sample=PluginNotificationSample(
                    title=_NOTICE_TITLE,
                    text=sample_text,
                    content=sample_content,
                    variables=self._build_template_vars(
                        sample_events, 2, sample_text, sample_overview
                    ),
                ),
            )
        ]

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
        返回前端详情页与操作按钮使用的插件 API。

        :return: API 路由声明列表
        """
        return [
            {
                "path": "/state",
                "endpoint": self.api_state,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "获取延迟上传运行状态",
            },
            {
                "path": "/scan_now",
                "endpoint": self.api_scan_now,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "立即执行一轮扫描",
            },
        ]

    def _register_active_upload(self, info: Dict[str, Any]) -> None:
        """
        登记一个正在上传的文件，供状态接口向前端展示并发上传进度。

        :param info: 上传信息（路径、文件名、开始时间、大小与目标目录等）
        """
        active = self._active_uploads
        if active is None:
            return
        path = str(info.get("path") or "")
        if not path:
            return
        lock = self._upload_lock
        if lock is None:
            active[path] = info
            return
        with lock:
            active[path] = info

    def _unregister_active_upload(self, path: str) -> None:
        """
        注销已结束上传的文件。

        :param path: 本地文件绝对路径
        """
        active = self._active_uploads
        if active is None:
            return
        lock = self._upload_lock
        if lock is None:
            active.pop(path, None)
            return
        with lock:
            active.pop(path, None)

    def _clear_upload_state(self) -> None:
        """
        清空运行中的上传跟踪与速度采样（扫描异常结束时兜底）。
        """
        active = self._active_uploads
        tracks = self._speed_tracks
        lock = self._upload_lock
        if lock is None:
            if isinstance(active, dict):
                active.clear()
            if isinstance(tracks, dict):
                tracks.clear()
            return
        with lock:
            if isinstance(active, dict):
                active.clear()
            if isinstance(tracks, dict):
                tracks.clear()

    def _active_upload_snapshot(self) -> List[Dict[str, Any]]:
        """
        获取当前正在上传的文件列表快照（按开始时间排序）。

        :return: 上传信息字典列表
        """
        active = self._active_uploads
        if not active:
            return []
        lock = self._upload_lock
        if lock is None:
            items = [dict(item) for item in active.values()]
        else:
            with lock:
                items = [dict(item) for item in active.values()]
        items.sort(key=lambda item: float(item.get("started") or 0))
        return items

    @staticmethod
    def _update_speed_track(
        tracks: Dict[str, Dict[str, Any]], path: str, percent: float, size: int, now: float
    ) -> None:
        """
        根据相邻两次进度采样更新某个文件的上传速度。

        :param tracks: 各文件的速度采样字典
        :param path: 本地文件绝对路径
        :param percent: 当前百分比（0-100）
        :param size: 文件大小（字节）
        :param now: 当前时间戳（秒）
        """
        track = tracks.get(path)
        if not isinstance(track, dict):
            tracks[path] = {"percent": percent, "time": now, "speed": 0.0}
            return
        prev_percent = float(track.get("percent") or 0)
        prev_time = float(track.get("time") or now)
        if percent > prev_percent and now > prev_time:
            track["speed"] = (percent - prev_percent) / 100.0 * size / (now - prev_time)
            track["percent"] = percent
            track["time"] = now

    def _upload_activity(self, path: str, size: int, now: float) -> Dict[str, Any]:
        """
        结合传输进度快照判断当前处于校验还是上传阶段，并计算已上传量与速度。

        :param path: 本地文件绝对路径
        :param size: 文件大小（字节）
        :param now: 当前时间戳（秒）
        :return: 阶段、百分比、已上传量与速度等展示字段
        """
        phase = "checking"
        percent: Optional[float] = None
        snapshot = _read_upload_progress(path)
        if isinstance(snapshot, dict):
            try:
                value = float(snapshot.get("value") or 0)
            except (TypeError, ValueError):
                value = 0.0
            snapshot_text = str(snapshot.get("text") or "")
            if snapshot.get("enable") and snapshot_text.startswith("校验"):
                # 上传前校验（计算摘要 / 秒传校验）也上报进度百分比
                phase = "checking"
                percent = max(0.0, min(100.0, value))
            elif snapshot.get("enable"):
                phase = "uploading"
                percent = max(0.0, min(100.0, value))
            elif value >= 100:
                phase = "verifying"
                percent = 100.0

        percent_text = ""
        uploaded_text = ""
        speed_text = ""
        if percent is not None:
            percent_text = f"{min(100, round(percent))}%"
            if size > 0:
                uploaded = int(size * percent / 100)
                uploaded_text = f"{_format_size(uploaded)} / {_format_size(size)}"
        if phase == "uploading" and percent is not None and size > 0:
            tracks = self._speed_tracks
            if tracks is None:
                tracks = {}
                self._speed_tracks = tracks
            lock = self._upload_lock
            if lock is None:
                self._update_speed_track(tracks, path, percent, size, now)
            else:
                with lock:
                    self._update_speed_track(tracks, path, percent, size, now)
            track = tracks.get(path)
            speed_text = _format_speed(track.get("speed") if isinstance(track, dict) else 0)

        phase_label, phase_tone, phase_note = _UPLOAD_PHASE_META[phase]
        return {
            "phase": phase,
            "phase_label": phase_label,
            "phase_tone": phase_tone,
            "phase_note": phase_note,
            "percent": None if percent is None else round(percent, 1),
            "percent_text": percent_text,
            "uploaded_text": uploaded_text,
            "speed_text": speed_text,
        }

    def _current_info(self, current: Dict[str, Any], now: float) -> Dict[str, Any]:
        """
        将单个正在上传的文件信息整理为前端展示所需的字段。

        :param current: 正在上传的文件记录
        :param now: 当前时间戳（秒）
        :return: 前端上传卡片展示信息
        """
        started = float(current.get("started") or now)
        current_path = Path(str(current.get("path")))
        cur_root = current.get("root")
        cur_rel = current.get("rel_parent")
        if cur_rel is None:
            cur_rel = self._relative_parent(current_path, cur_root)
        cur_target = current.get("target")
        if not cur_target:
            cur_mapping = self._mapping_for_root(cur_root) or self._mapping_for_path(
                current_path
            )
            cur_target = cur_mapping["target"] if cur_mapping else "/"
        dest_folder = PurePosixPath(cur_target)
        if self._keep_structure and cur_rel:
            dest_folder = dest_folder / cur_rel
        cur_size = int(current.get("size") or 0)
        if cur_size <= 0:
            try:
                cur_size = current_path.stat().st_size
            except OSError:
                cur_size = 0
        activity = self._upload_activity(str(current.get("path")), cur_size, now)
        return {
            "key": str(current.get("path") or ""),
            "name": current_path.name,
            "dest": (dest_folder / current_path.name).as_posix(),
            "elapsed": _format_duration(now - started),
            "size_text": _format_size(cur_size) if cur_size > 0 else "",
            **activity,
        }

    def api_state(self) -> Dict[str, Any]:
        """
        返回前端详情页所需的运行状态快照（文本已在后端格式化）。

        :return: 统一响应结构
        """
        raw = self.get_data(_STATE_KEY)
        state = raw if isinstance(raw, dict) else {}
        now = time.time()
        risk_pause_until = float(self._risk_pause_until or 0.0)
        risk_paused = risk_pause_until > now
        watching = state.get("watching") if isinstance(state.get("watching"), dict) else {}
        pending = state.get("pending") if isinstance(state.get("pending"), dict) else {}
        failed = state.get("failed") if isinstance(state.get("failed"), dict) else {}
        processed = state.get("processed") if isinstance(state.get("processed"), dict) else {}
        history = state.get("history") if isinstance(state.get("history"), list) else []
        current = state.get("current") if isinstance(state.get("current"), dict) else None

        if not self._enabled:
            status_key, status_label, status_tone = "disabled", "已停用", "neutral"
        elif risk_paused:
            status_key, status_label, status_tone = "cooldown", "风控冷却", "warning"
        elif state.get("last_error"):
            status_key, status_label, status_tone = "warning", "最近异常", "warning"
        elif state.get("baseline_done") is not True:
            status_key, status_label, status_tone = "waiting", "等待首次扫描", "info"
        else:
            status_key, status_label, status_tone = "monitoring", "监控中", "success"

        pending_note = "暂无等待任务"
        if risk_paused:
            pending_note = (
                f"115 风控冷却中，约 {_format_wait(max(60.0, risk_pause_until - now))}后恢复"
            )
        elif pending:
            due_values = [
                float(item.get("due_at", 0))
                for item in pending.values()
                if isinstance(item, dict)
            ]
            earliest = (min(due_values) if due_values else 0) - now
            if earliest <= 0:
                pending_note = "已到期，等待下一轮扫描"
            else:
                pending_note = f"最早约 {_format_wait(max(60.0, earliest))}后"


        queue: List[Dict[str, Any]] = []
        for path, item in sorted(
            pending.items(),
            key=lambda pair: float((pair[1] or {}).get("due_at", 0))
            if isinstance(pair[1], dict)
            else 0,
        ):
            if not isinstance(item, dict):
                continue
            remaining = float(item.get("due_at", 0)) - now
            attempts = int(item.get("attempts") or 0)
            error_text = str(item.get("last_error") or "")
            note = ""
            if attempts > 0:
                due_text = (
                    f"约 {_format_wait(remaining)}后重试"
                    if remaining > 0
                    else "等待下一轮扫描重试"
                )
                item_status_label, item_status_tone = "重试中", "warning"
                if error_text:
                    note = f"上次失败：{error_text}"
            elif remaining > 0:
                due_text = f"约 {_format_wait(remaining)}后上传"
                item_status_label, item_status_tone = "延迟等待", "info"
            else:
                due_text = "等待下一轮扫描"
                item_status_label, item_status_tone = "等待上传", "success"
            queue.append(
                {
                    "key": f"pending:{path}",
                    "name": Path(path).name,
                    "parent": self._upload_dest_parent(
                        Path(path), item.get("root"), item.get("rel_parent")
                    ),
                    "size": _format_size(item.get("size")),
                    "due": due_text,
                    "retry": f"{attempts}/{_MAX_RETRIES}" if attempts else "—",
                    "status_label": item_status_label,
                    "status_tone": item_status_tone,
                    "note": note,
                }
            )
        for path, watch in sorted(
            watching.items(),
            key=lambda pair: float((pair[1] or {}).get("first_seen", 0))
            if isinstance(pair[1], dict)
            else 0,
        ):
            if not isinstance(watch, dict):
                continue
            queue.append(
                {
                    "key": f"watch:{path}",
                    "name": Path(path).name,
                    "parent": self._upload_dest_parent(Path(path), watch.get("root")),
                    "size": _format_size(watch.get("size")),
                    "due": f"稳定后延迟 {_format_wait(self._delay_minutes * 60)}",
                    "retry": "—",
                    "status_label": "等待稳定",
                    "status_tone": "warning",
                    "note": "",
                }
            )

        failed_files: List[Dict[str, Any]] = []
        retry_pairs = sorted(
            (
                (path, item)
                for path, item in pending.items()
                if isinstance(item, dict) and int(item.get("attempts") or 0) > 0
            ),
            key=lambda pair: float(pair[1].get("due_at", 0)),
        )
        for path, item in retry_pairs:
            attempts = int(item.get("attempts") or 0)
            remaining = float(item.get("due_at", 0)) - now
            retry_text = (
                f"约 {_format_wait(remaining)}后重试"
                if remaining > 0
                else "等待下一轮扫描重试"
            )
            failed_files.append(
                {
                    "key": f"retry:{path}",
                    "name": Path(path).name,
                    "parent": self._upload_dest_parent(
                        Path(path), item.get("root"), item.get("rel_parent")
                    ),
                    "time": _format_time(
                        item.get("last_failed_at") or item.get("due_at")
                    ),
                    "message": str(item.get("last_error") or ""),
                    "status_label": f"重试中 {attempts}/{_MAX_RETRIES}",
                    "status_tone": "warning",
                    "retry_text": retry_text,
                }
            )
        failed_pairs = [
            (path, item)
            for path, item in failed.items()
            if isinstance(item, dict)
        ]
        failed_pairs.sort(key=lambda pair: float(pair[1].get("time", 0)), reverse=True)
        for path, item in failed_pairs[:50]:
            uncertain = item.get("kind") == "uncertain"
            failed_files.append(
                {
                    "key": f"failed:{path}",
                    "name": Path(path).name,
                    "parent": self._upload_dest_parent(Path(path), item.get("root")),
                    "time": _format_time(item.get("time")),
                    "message": str(item.get("message") or ""),
                    "status_label": "结果不确定" if uncertain else "上传失败",
                    "status_tone": "warning" if uncertain else "error",
                    "retry_text": "",
                }
            )

        recent: List[Dict[str, Any]] = []
        for entry in list(reversed(history))[: self._history_limit]:
            if not isinstance(entry, dict):
                continue
            action = str(entry.get("action") or "")
            rapid = action == "uploaded" and bool(entry.get("rapid"))
            if action == "uploaded":
                action_label, action_tone = (
                    ("秒传成功", "rapid") if rapid else ("上传成功", "success")
                )
            else:
                action_label, action_tone = {
                    "skipped": ("跳过", "info"),
                    "failed": ("上传失败", "error"),
                }.get(action, (action or "-", "neutral"))
            elapsed = entry.get("elapsed")
            entry_size = _history_entry_size(entry, processed)
            recent.append(
                {
                    "key": f"history:{entry.get('time')}:{entry.get('path')}",
                    "action_label": action_label,
                    "action_tone": action_tone,
                    "rapid": rapid,
                    "name": Path(str(entry.get("path") or "")).name,
                    "message": str(entry.get("message") or ""),
                    "time": _format_short_time(entry.get("time")),
                    "size": _format_size(entry_size) if entry_size > 0 else "",
                    "elapsed": "" if elapsed is None else _format_elapsed(elapsed),
                }
            )

        currents = [
            self._current_info(item, now) for item in self._active_upload_snapshot()
        ]
        if not currents and current and current.get("path"):
            # 兼容旧状态文件里尚未结束的上传记录
            currents = [self._current_info(current, now)]
        current_info = currents[0] if currents else None

        overview = _state_overview(state, now)
        return {
            "success": True,
            "message": "",
            "data": {
                "plugin_version": self.plugin_version,
                "enabled": self._enabled,
                "status": status_key,
                "status_label": status_label,
                "status_tone": status_tone,
                "last_scan_text": _format_time(state.get("last_scan")),
                "last_scan_ts": state.get("last_scan") or 0,
                "last_error": str(state.get("last_error") or ""),
                "baseline_done": state.get("baseline_done") is True,
                "mappings": list(self._mappings),
                "metrics": {
                    "today_uploaded": overview["today_uploaded"],
                    "today_uploaded_size": (
                        _format_size(overview["today_uploaded_size"])
                        if overview["today_uploaded"]
                        and overview["today_uploaded_size"] > 0
                        else ""
                    ),
                    "pending": overview["pending"],
                    "pending_size": (
                        _format_size(overview["pending_size"])
                        if overview["pending"] and overview["pending_size"] > 0
                        else ""
                    ),
                    "pending_note": pending_note,
                    "watching": overview["watching"],
                    "watching_size": (
                        _format_size(overview["watching_size"])
                        if overview["watching"] and overview["watching_size"] > 0
                        else ""
                    ),
                    "failed": overview["failed"],
                    "failed_size": (
                        _format_size(overview["failed_size"])
                        if overview["failed"] and overview["failed_size"] > 0
                        else ""
                    ),
                },
                "current": current_info,
                "currents": currents,
                "settings": {
                    "delay_minutes": self._delay_minutes,
                    "stable_seconds": self._stable_seconds,
                    "scan_interval_minutes": self._scan_interval_minutes,
                    "rapid_only": self._rapid_only,
                    "qps_limit": self._qps_limit,
                },
                "queue": queue,
                "failed_files": failed_files,
                "history": recent,
                "history_total": len(history),
                "history_limit": self._history_limit,
                "config_rows": self._config_rows(),
            },
        }

    def api_scan_now(self) -> Dict[str, Any]:
        """
        手动触发一轮立即扫描（后台线程执行，避免阻塞接口）。

        :return: 统一响应结构
        """
        if self._scan_lock is None or self._state is None:
            return {"success": False, "message": "插件尚未初始化", "data": None}
        if not self._enabled:
            return {"success": False, "message": "插件未启用，请先在设置中启用", "data": None}
        if not self._mappings:
            return {"success": False, "message": "尚未配置目录映射", "data": None}
        timer = threading.Timer(0.1, self._run_once_scan)
        timer.daemon = True
        timer.start()
        return {"success": True, "message": "已触发立即扫描", "data": {"scheduled": True}}

    def _config_rows(self) -> List[Dict[str, str]]:
        """
        生成当前生效配置的展示行（配置页折叠区）。

        :return: 配置项列表
        """
        if not self._mappings:
            rows: List[Tuple[str, str]] = [
                ("监控目录", "未设置"),
                ("115 目标文件夹", "未设置"),
            ]
        elif len(self._mappings) == 1:
            rows = [
                ("监控目录", self._mappings[0]["local"]),
                ("115 目标文件夹", self._mappings[0]["target"]),
            ]
        else:
            rows = [
                (f"目录映射 {index}", f"{mapping['local']} → {mapping['target']}")
                for index, mapping in enumerate(self._mappings, 1)
            ]
        rows += [
            ("延迟上传", f"{self._delay_minutes} 分钟"),
            ("稳定等待", f"{self._stable_seconds} 秒"),
            ("扫描间隔", f"{self._scan_interval_minutes} 分钟"),
            ("接口限速", f"{self._qps_limit} 次/秒"),
            ("保留子目录结构", "是" if self._keep_structure else "否"),
            ("上传成功后删除源文件", "是" if self._delete_after_upload else "否"),
            ("同时上传已有文件", "是" if self._upload_existing else "否"),
            ("仅秒传模式", "是" if self._rapid_only else "否"),
            ("显示侧栏入口", "是" if self._show_sidebar_nav else "否"),
            ("显示首页小组件", "是" if self._show_dashboard else "否"),
            ("发送通知", "是" if self._notify else "否"),
            ("富文本通知", "是" if self._rich_notify else "否"),
            ("历史记录上限", f"{self._history_limit} 条"),
        ]
        result: List[Dict[str, str]] = []
        for label, value in rows:
            text = str(value)
            tone = "error" if text in ("", "否", "未设置", "-") else "success"
            result.append({"label": label, "value": text, "tone": tone})
        return result

    def stop_service(self) -> None:
        """
        停止插件运行：清除内存状态与运行标志，不中断已开始上传的文件。
        """
        self._enabled = False
        self._upload_generation += 1
        self._risk_pause_until = 0.0
        self._state = None
        executor = self._upload_executor
        if executor is not None:
            # 取消尚未开始的排队任务；已开始的上传让其自然结束（不再写回状态）
            executor.shutdown(wait=False, cancel_futures=True)
            self._upload_executor = None
        inflight = self._inflight
        if isinstance(inflight, dict):
            inflight.clear()
        events = self._notice_events
        if isinstance(events, list):
            events.clear()
        self._clear_upload_state()

    @staticmethod
    def get_render_mode() -> Tuple[str, str]:
        """
        声明使用 Vue 联邦前端，构建产物位于插件目录 dist/assets。

        :return: (渲染模式, 构建产物相对路径)
        """
        return "vue", "dist/assets"

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        """
        Vue 渲染模式下不再下发 Vuetify 表单结构，仅返回配置默认值；
        宿主会合并已保存配置后，作为 initial-config 注入前端 Config 组件。

        :return: (None, 默认配置字典)
        """
        return (
            None,
            {
                "enabled": False,
                "monitor_mappings": _format_mappings(self._mappings),
                "delay_minutes": 30,
                "stable_seconds": 30,
                "scan_interval_minutes": 1,
                "keep_structure": True,
                "delete_after_upload": False,
                "upload_existing": False,
                "rapid_only": False,
                "qps_limit": _DEFAULT_QPS_LIMIT,
                "notify": False,
                "rich_notify": True,
                "show_sidebar_nav": True,
                "show_dashboard": True,
                "history_limit": _HISTORY_LIMIT,
                "onlyonce": False,
            },
        )

    def get_page(self) -> Optional[List[dict]]:
        """
        Vue 渲染模式下数据页由前端 Page 组件实现，不再下发 Vuetify 页面结构。

        :return: None
        """
        return None

    def get_sidebar_nav(self) -> List[Dict[str, Any]]:
        """
        向主界面侧栏注册「115延迟上传」全页入口（可在设置中关闭）。

        :return: 侧栏导航项列表；未启用或关闭侧栏入口时为空
        """
        if not self._enabled or not self._show_sidebar_nav:
            return []
        return [
            {
                "nav_key": "main",
                "title": self.plugin_name,
                "icon": "mdi-cloud-upload-outline",
                "section": "organize",
                "permission": "manage",
                "order": 46,
            }
        ]

    def get_dashboard_meta(self) -> Optional[List[Dict[str, str]]]:
        """声明首页仪表板小组件：仅在插件启用且开启小组件开关时返回。"""
        if not self._enabled or not self._show_dashboard:
            return None
        return [{"key": "overview", "name": "115延迟上传 · 概览"}]

    def get_dashboard(
        self, key: str = "", **kwargs: Any
    ) -> Optional[Tuple[Dict[str, Any], Dict[str, Any], Optional[List[Dict[str, Any]]]]]:
        """首页仪表板小组件：Vue 模式下 elements 返回 None，由前端 Dashboard 组件渲染。"""
        if not self._enabled or not self._show_dashboard:
            return None
        if key and key != "overview":
            return None
        mapping_count = len(self._mappings)
        if mapping_count:
            subtitle = f"{mapping_count} 个目录映射 · 延迟 {self._delay_minutes} 分钟"
        else:
            subtitle = "尚未配置目录映射"
        if self._rapid_only:
            subtitle += " · 仅秒传"
        return (
            {"cols": 12, "sm": 8, "md": 6},
            {
                "title": "115延迟上传 · 概览",
                "subtitle": subtitle,
                "refresh": 30,
                "border": True,
            },
            None,
        )

    def _mapping_for_root(self, root: Optional[str]) -> Optional[Dict[str, str]]:
        """
        根据本地监控根目录查找对应的目录映射。

        :param root: 本地监控目录
        :return: 目录映射字典；未找到返回 None
        """
        if not root:
            return None
        for mapping in self._mappings:
            if mapping["local"] == root:
                return mapping
        return None

    def _root_for_path(self, path: Any) -> Optional[str]:
        """
        找出文件所属的最具体（路径最长）的本地监控根目录。

        :param path: 文件路径
        :return: 匹配到的本地监控目录；不在任何监控目录内返回 None
        """
        try:
            candidate = Path(str(path))
        except (TypeError, ValueError):
            return None
        best: Optional[str] = None
        for mapping in self._mappings:
            root = mapping["local"]
            try:
                candidate.relative_to(Path(root))
            except (ValueError, TypeError):
                continue
            if best is None or len(root) > len(best):
                best = root
        return best

    def _mapping_for_path(self, path: Any) -> Optional[Dict[str, str]]:
        """
        查找文件路径对应的目录映射。

        :param path: 文件路径
        :return: 目录映射字典；未找到返回 None
        """
        return self._mapping_for_root(self._root_for_path(path))

    def _display_parent(
        self,
        file_path: Path,
        root: Optional[str] = None,
        rel_parent: Optional[str] = None,
    ) -> str:
        """
        构造队列/失败列表展示用的父路径：单目录显示相对子目录，
        多目录时附带监控目录名以便区分来源。

        :param file_path: 文件路径
        :param root: 所属监控目录（可选）
        :param rel_parent: 已知的相对父目录（可选）
        :return: 展示用父路径文本
        """
        root_str = root or self._root_for_path(str(file_path)) or ""
        rel = rel_parent if rel_parent is not None else self._relative_parent(
            file_path, root_str or None
        )
        if not root_str or len(self._mappings) <= 1:
            return rel
        base = Path(root_str).name or root_str
        return f"{base}/{rel}" if rel else base

    def _upload_dest_parent(
        self,
        file_path: Path,
        root: Optional[str] = None,
        rel_parent: Optional[str] = None,
    ) -> str:
        """
        构造队列/失败列表展示用的上传目标目录，与上传卡片中的「正在上传至」路径保持一致。

        :param file_path: 文件路径
        :param root: 所属监控目录（可选）
        :param rel_parent: 已知的相对父目录（可选）
        :return: 115 目标目录路径文本；缺少映射配置时回退为本地相对展示路径
        """
        root_str = root or self._root_for_path(str(file_path)) or ""
        rel = rel_parent if rel_parent is not None else self._relative_parent(
            file_path, root_str or None
        )
        mapping = self._mapping_for_root(root_str) or self._mapping_for_path(file_path)
        target = str((mapping or {}).get("target") or "").strip()
        if not target:
            return self._display_parent(file_path, root_str or None, rel)
        folder = PurePosixPath(target)
        if self._keep_structure and rel:
            folder = folder / rel
        return folder.as_posix()

    def _load_state(self) -> Dict[str, Any]:
        """
        读取持久化状态；旧版单目录状态迁移为按监控根目录记录基线。

        :return: 状态字典
        """
        raw = self.get_data(_STATE_KEY)
        state: Dict[str, Any]
        if isinstance(raw, dict):
            state = raw
        else:
            state = {
                "monitor_dir": "",
                "baseline_done": False,
                "baselines": {},
                "watching": {},
                "pending": {},
                "processed": {},
                "failed": {},
                "history": [],
                "last_scan": 0,
                "last_error": "",
                "current": None,
            }
        roots = [mapping["local"] for mapping in self._mappings]
        baselines = state.get("baselines")
        if not isinstance(baselines, dict):
            baselines = {}
            old_dir = _normalize_local_dir(state.get("monitor_dir"))
            if old_dir and state.get("baseline_done") is True and old_dir in roots:
                baselines[old_dir] = True
        state["baselines"] = {root: bool(baselines.get(root)) for root in roots}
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
        state["monitor_dir"] = roots[0] if roots else ""
        state["baseline_done"] = bool(roots) and all(state["baselines"].values())
        # 上次中断的上传不可能仍在进行，重建实例时清空
        state["current"] = None
        return state

    def _scan_tick(self, *args: Any, force: bool = False, **kwargs: Any) -> None:
        """
        后台定时服务入口：串行执行一轮扫描，捕获并记录异常。

        :param force: 为 True 时忽略插件启用状态，用于「立即扫描一次」
        """
        if not self._enabled and not force:
            return
        lock = self._scan_lock
        if lock is None:
            return
        if not lock.acquire(blocking=False):
            logger.info("【115延迟上传】上一轮扫描尚未结束，跳过本轮")
            return
        try:
            self._scan_once(time.time())
            self._schedule_history_size_backfill()
        except Exception as err:  # pylint: disable=broad-except
            logger.error(f"【115延迟上传】扫描异常: {err}")
            self._clear_upload_state()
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
        执行一轮扫描：按目录映射发现新文件、推进稳定/延迟状态、提交到期文件上传并合并推送通知。

        :param now: 当前时间戳（秒），便于测试注入
        """
        lock = self._state_lock
        if lock is None:
            self._scan_once_locked(now)
        else:
            with lock:
                self._scan_once_locked(now)
        self._flush_upload_notifications(now)

    def _scan_once_locked(self, now: float) -> None:
        """
        持状态锁执行扫描与上传任务提交。

        :param now: 当前时间戳（秒）
        """
        state = self._state
        if not isinstance(state, dict):
            return
        mappings = self._mappings
        if not mappings:
            state["last_error"] = "尚未配置目录映射"
            self.save_data(_STATE_KEY, state)
            return

        errors: List[str] = []
        valid_roots: List[str] = []
        unavailable_roots: List[str] = []
        # path -> {size, mtime, rel_parent, root}；嵌套目录取最具体的监控根目录
        files: Dict[str, Dict[str, Any]] = {}
        for mapping in mappings:
            root_str = mapping["local"]
            root = Path(root_str)
            if not root.is_absolute():
                errors.append(f"监控目录必须是容器内绝对路径: {root_str}")
                unavailable_roots.append(root_str)
                continue
            if not root.is_dir():
                errors.append(f"监控目录不存在或不可访问: {root}")
                unavailable_roots.append(root_str)
                continue
            valid_roots.append(root_str)
            for path, info in self._list_files(root).items():
                existing = files.get(path)
                if existing is None or len(root_str) > len(str(existing.get("root") or "")):
                    files[path] = {
                        "size": info["size"],
                        "mtime": info["mtime"],
                        "rel_parent": info["rel_parent"],
                        "root": root_str,
                    }

        if not valid_roots:
            state["last_error"] = "；".join(errors) if errors else "没有可用的监控目录"
            state["baseline_done"] = False
            state["last_scan"] = now
            self.save_data(_STATE_KEY, state)
            return

        processed: Dict[str, str] = state["processed"]
        watching: Dict[str, Dict[str, Any]] = state["watching"]
        pending: Dict[str, Dict[str, Any]] = state["pending"]
        failed: Dict[str, Dict[str, Any]] = state["failed"]
        baselines: Dict[str, bool] = state["baselines"]

        def _under_unavailable(path: str) -> bool:
            for root_str in unavailable_roots:
                try:
                    Path(path).relative_to(Path(root_str))
                    return True
                except (ValueError, TypeError):
                    continue
            return False

        # 清理已不存在的文件记录（暂时不可访问的监控目录保留其记录）
        for path in list(processed):
            if path not in files and not _under_unavailable(path):
                processed.pop(path, None)
        for path in list(watching):
            if path not in files and not _under_unavailable(path):
                watching.pop(path, None)
        for path in list(pending):
            if path not in files and not _under_unavailable(path):
                pending.pop(path, None)
                logger.info(f"【115延迟上传】文件已不存在，移出待上传队列: {path}")
        for path in list(failed):
            if path not in files and not _under_unavailable(path):
                failed.pop(path, None)

        # 每个监控根目录独立建立基线（新增目录时只对它做基线处理）
        baseline_skipped = set()
        for root_str in valid_roots:
            if baselines.get(root_str):
                continue
            if not self._upload_existing:
                count = 0
                for path, info in files.items():
                    if info["root"] == root_str:
                        processed[path] = _fingerprint(info["size"], info["mtime"])
                        count += 1
                baselines[root_str] = True
                baseline_skipped.add(root_str)
                logger.info(
                    f"【115延迟上传】已建立初始基线（{root_str}），忽略目录中已有 {count} 个文件；"
                    f"之后新增或变化的文件将延迟上传"
                )
            else:
                baselines[root_str] = True
        state["baseline_done"] = all(baselines.get(item["local"]) for item in mappings)

        delay_seconds = self._delay_minutes * 60
        for path, info in files.items():
            root_str = info["root"]
            if root_str in baseline_skipped:
                continue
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
                        root=root_str,
                        due_at=now + delay_seconds,
                        last_error="",
                    )
                else:
                    # 映射调整（如新增嵌套映射）时同步最新归属
                    item["rel_parent"] = rel_parent
                    item["root"] = root_str
                continue

            if path in watching:
                watch = watching[path]
                if _fingerprint(watch.get("size"), watch.get("mtime")) != fingerprint:
                    # 大小或修改时间变化，重新开始稳定观察
                    watching[path] = {
                        "size": size,
                        "mtime": mtime,
                        "root": root_str,
                        "first_seen": now,
                    }
                    continue
                watch["root"] = root_str
                stable_since = max(float(mtime), float(watch.get("first_seen") or now))
                if now - stable_since < self._stable_seconds:
                    continue
                watching.pop(path, None)
                pending[path] = {
                    "size": size,
                    "mtime": mtime,
                    "rel_parent": rel_parent,
                    "root": root_str,
                    "due_at": now + delay_seconds,
                    "attempts": 0,
                    "last_error": "",
                }
                logger.info(
                    f"【115延迟上传】发现新文件 {Path(path).name}（{root_str}），"
                    f"将在 {_format_wait(delay_seconds)}后上传"
                )
            else:
                watching[path] = {
                    "size": size,
                    "mtime": mtime,
                    "root": root_str,
                    "first_seen": now,
                }

        # 处理到期的待上传文件（跳过暂时不可访问目录中的条目与已提交上传中的条目）
        inflight = self._inflight if isinstance(self._inflight, dict) else {}
        risk_pause_until = float(self._risk_pause_until or 0.0)
        if risk_pause_until > now:
            # 115 风控/限流冷却中：本轮不提交新上传，到期文件保留在队列等待恢复
            due_paths: List[str] = []
        else:
            due_paths = sorted(
                (
                    path
                    for path, item in pending.items()
                    if path in files
                    and float(item.get("due_at", 0)) <= now
                    and path not in inflight
                ),
                key=lambda path: float(pending[path].get("due_at", 0)),
            )
        state["last_scan"] = now
        state["last_error"] = "；".join(errors)

        # 到期文件提交到持久上传执行器（最多同时 2 个），扫描线程不再等待上传结束，
        # 后续扫描仍可继续提交新到期文件；上传结果由工作线程回写，通知在下轮扫描合并发送。
        submitted: List[Tuple[str, Any]] = []
        executor = self._upload_executor
        generation = self._upload_generation
        for path in due_paths:
            item = pending.get(path)
            if not isinstance(item, dict):
                continue
            inflight[path] = item
            if executor is not None:
                submitted.append(
                    (
                        path,
                        executor.submit(
                            self._run_upload_job, path, item, state, generation
                        ),
                    )
                )
            else:
                result = self._perform_upload(path, item)
                self._finish_upload_job(path, item, state, result, now)
        if self._sync_uploads and submitted:
            # 同步模式（测试）：等待本轮任务完成后按到期顺序应用结果
            results = [
                (path, pending.get(path), future.result())
                for path, future in submitted
            ]
            for path, item, result in results:
                if isinstance(item, dict):
                    self._finish_upload_job(path, item, state, result, now)
        self.save_data(_STATE_KEY, state)

    def _list_files(self, root: Path) -> Dict[str, Dict[str, Any]]:
        """
        递归列出监控目录下的可处理文件（忽略隐藏文件、系统目录与下载临时后缀）。

        :param root: 监控目录
        :return: 绝对路径字符串 → {size, mtime, rel_parent} 映射（相对路径基于 root）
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
                try:
                    rel = file_path.parent.relative_to(root)
                except (ValueError, TypeError):
                    rel = Path(".")
                files[str(file_path)] = {
                    "size": stat.st_size,
                    "mtime": stat.st_mtime,
                    "rel_parent": "" if rel == Path(".") else rel.as_posix(),
                }
        return files

    def _relative_parent(self, file_path: Path, root: Optional[str] = None) -> str:
        """
        计算文件相对于所属监控目录的父目录（POSIX 格式，顶层文件为空字符串）。

        :param file_path: 文件绝对路径
        :param root: 所属监控目录；为空时按当前映射自动匹配
        :return: 相对父目录；不在监控目录内时为空字符串
        """
        root_str = root or self._root_for_path(str(file_path)) or self._monitor_dir
        if not root_str:
            return ""
        try:
            rel = file_path.parent.relative_to(Path(root_str))
        except (ValueError, TypeError):
            return ""
        return "" if rel == Path(".") else rel.as_posix()

    def _perform_upload(self, path: str, item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        执行单个到期文件的上传（可在工作线程中并发调用），不修改共享状态。

        :param path: 本地文件绝对路径
        :param item: 待上传条目
        :return: 上传结果字典；文件已不存在或发生变化时返回包含对应标记的字典
        """
        local_path = Path(path)
        try:
            stat = local_path.stat()
        except OSError:
            return {"path": path, "missing": True}
        fingerprint = _fingerprint(stat.st_size, stat.st_mtime)
        if fingerprint != _fingerprint(item.get("size"), item.get("mtime")):
            return {
                "path": path,
                "changed": True,
                "size": stat.st_size,
                "mtime": stat.st_mtime,
            }

        root_str = str(item.get("root") or self._root_for_path(path) or "")
        rel_parent = (
            str(item.get("rel_parent"))
            if item.get("rel_parent") is not None
            else self._relative_parent(local_path, root_str or None)
        )
        mapping = self._mapping_for_root(root_str) or self._mapping_for_path(path)
        target_folder = mapping["target"] if mapping else self._target_folder
        self._register_active_upload(
            {
                "path": path,
                "name": local_path.name,
                "started": time.time(),
                "size": stat.st_size,
                "root": root_str,
                "rel_parent": rel_parent,
                "target": target_folder,
            }
        )
        # 登记活动上传后立即写入「校验 0%」，避免准备目录/检查存在性期间卡片没有百分比
        _start_check_progress(path)
        rapid_frame = _begin_upload_rapid_track()
        upload_started = time.time()
        try:
            try:
                status, message = self._upload_to_115(
                    local_path, rel_parent, target_folder
                )
            except Exception as err:  # pylint: disable=broad-except
                status, message = "failed", f"上传到 115 异常: {err}"
        finally:
            rapid = _end_upload_rapid_track(rapid_frame)
            elapsed_seconds = max(0.0, time.time() - upload_started)
            self._unregister_active_upload(path)
        if status == "deferred":
            # 115 风控冷却中：不视为失败，仅顺延到期时间且不消耗重试次数
            try:
                pause_until = float(message or 0.0)
            except (TypeError, ValueError):
                pause_until = 0.0
            return {
                "path": path,
                "deferred": True,
                "pause_until": pause_until,
                "size": stat.st_size,
                "mtime": stat.st_mtime,
                "root": root_str,
                "rel_parent": rel_parent,
            }
        return {
            "path": path,
            "status": status,
            "message": message,
            "elapsed": round(elapsed_seconds, 2),
            "size": stat.st_size,
            "mtime": stat.st_mtime,
            "root": root_str,
            "rel_parent": rel_parent,
            "rapid": bool(rapid) and status == "uploaded",
        }

    def _process_upload(
        self, path: str, item: Dict[str, Any], state: Dict[str, Any], now: float
    ) -> Optional[Dict[str, Any]]:
        """
        对单个到期文件执行上传并应用结果（串行便捷入口）。

        :param path: 本地文件绝对路径
        :param item: 待上传条目
        :param state: 插件状态字典
        :param now: 当前时间戳（秒）
        :return: 本次上传产生的结果事件；未发生上传结果变化时返回 None
        """
        result = self._perform_upload(path, item)
        return self._apply_upload_result(path, item, state, result, now)

    def _apply_upload_result(
        self,
        path: str,
        item: Dict[str, Any],
        state: Dict[str, Any],
        result: Optional[Dict[str, Any]],
        now: float,
    ) -> Optional[Dict[str, Any]]:
        """
        根据上传结果更新待上传队列、失败记录与历史并持久化状态。

        :param path: 本地文件绝对路径
        :param item: 待上传条目
        :param state: 插件状态字典
        :param result: `_perform_upload` 返回的结果
        :param now: 当前时间戳（秒）
        :return: 本次上传产生的结果事件；未发生上传结果变化时返回 None
        """
        if not result:
            return None
        local_path = Path(path)
        if result.get("missing"):
            state["pending"].pop(path, None)
            return None
        if result.get("deferred"):
            # 风控冷却期间被顺延的任务：不消耗重试次数，仅顺延到期时间
            pause_until = float(result.get("pause_until") or 0.0)
            pending = state.get("pending") if isinstance(state, dict) else None
            target = pending.get(path) if isinstance(pending, dict) else None
            if isinstance(target, dict):
                if float(target.get("due_at", 0)) < pause_until:
                    target["due_at"] = pause_until
            self.save_data(_STATE_KEY, state)
            return None
        if result.get("changed"):
            # 上传前发现文件仍有变化，回到延迟计时
            item.update(
                size=result["size"],
                mtime=result["mtime"],
                due_at=now + self._delay_minutes * 60,
                last_error="",
            )
            logger.info(f"【115延迟上传】{local_path.name} 在等待期间发生变化，重新计算延迟")
            return None

        status = str(result.get("status") or "failed")
        message = str(result.get("message") or "")
        elapsed = result.get("elapsed")
        if elapsed is None:
            elapsed = 0.0
        size = int(result.get("size") or 0)
        mtime_value = result.get("mtime")
        root_str = str(result.get("root") or "")
        rel_parent = str(result.get("rel_parent") or "")
        fingerprint = _fingerprint(size, mtime_value)

        skipped_only = False
        entry: Dict[str, Any] = {
            "time": now,
            "path": path,
            "name": local_path.name,
            "action": "failed",
            "message": message,
            "elapsed": elapsed,
            "size": size,
        }
        event: Dict[str, Any] = {
            "action": "failed",
            "name": local_path.name,
            "path": path,
            "message": message,
            "root": root_str,
            "rel_parent": rel_parent,
        }
        if status == "uploaded":
            state["processed"][path] = fingerprint
            state["pending"].pop(path, None)
            state["failed"].pop(path, None)
            entry["action"] = "uploaded"
            entry["rapid"] = bool(result.get("rapid"))
            event["action"] = "uploaded"
            event["rapid"] = entry["rapid"]
            self._record_history(state, entry)
            logger.info(f"【115延迟上传】上传成功: {local_path.name} -> {message}")
            if self._delete_after_upload:
                self._delete_local_file(local_path, state, root_str or None)
        elif status == "skipped":
            state["processed"][path] = fingerprint
            state["pending"].pop(path, None)
            state["failed"].pop(path, None)
            entry["action"] = "skipped"
            self._record_history(state, entry)
            logger.info(f"【115延迟上传】跳过 {local_path.name}: {message}")
            # 已存在跳过只记历史，不进入通知事件
            skipped_only = True
        elif status == "uncertain":
            # 写入结果不确定：不自动重试，交由人工核对
            state["processed"][path] = fingerprint
            state["pending"].pop(path, None)
            state["failed"][path] = {
                "name": local_path.name,
                "message": message,
                "time": now,
                "size": size,
                "mtime": mtime_value,
                "root": root_str,
                "kind": "uncertain",
            }
            event["action"] = "uncertain"
            self._record_history(state, entry)
            logger.error(f"【115延迟上传】{local_path.name} 上传结果不确定: {message}")
        else:
            attempts = int(item.get("attempts") or 0) + 1
            item["attempts"] = attempts
            item["last_error"] = message
            item["last_failed_at"] = now
            event["action"] = "failed"
            event["attempts"] = attempts
            if _is_risk_limit_message(message):
                # 115 风控/限流：暂停后续上传，避免整批文件连续失败并耗尽重试次数
                pause_until = now + _RISK_COOLDOWN_SECONDS
                if pause_until > float(self._risk_pause_until or 0.0):
                    self._risk_pause_until = pause_until
                logger.warning(
                    f"【115延迟上传】检测到 115 风控/限流，暂停上传 "
                    f"{int(_RISK_COOLDOWN_SECONDS // 60)} 分钟: {message}"
                )
            self._record_history(state, entry)
            if attempts > _MAX_RETRIES:
                state["pending"].pop(path, None)
                state["processed"][path] = fingerprint
                state["failed"][path] = {
                    "name": local_path.name,
                    "message": message,
                    "time": now,
                    "size": size,
                    "mtime": mtime_value,
                    "root": root_str,
                    "kind": "failed",
                }
                event["retry_seconds"] = None
                logger.error(
                    f"【115延迟上传】{local_path.name} 上传失败已达上限（共尝试 {attempts} 次）: {message}"
                )
            else:
                retry_seconds = _RETRY_DELAYS_SECONDS[attempts - 1]
                item["due_at"] = now + retry_seconds
                event["retry_seconds"] = retry_seconds
                logger.warn(
                    f"【115延迟上传】{local_path.name} 上传失败（第 {attempts} 次），"
                    f"{_format_wait(retry_seconds)}后重试: {message}"
                )
        self.save_data(_STATE_KEY, state)
        return None if skipped_only else event

    def _defer_upload_job(
        self,
        path: str,
        item: Dict[str, Any],
        state: Dict[str, Any],
        generation: Optional[int],
        pause_until: float,
    ) -> None:
        """
        风控冷却期间推迟排队中的上传任务：不消耗重试次数，仅顺延到期时间。

        :param path: 本地文件绝对路径
        :param item: 提交任务时的待上传条目
        :param state: 提交任务时的插件状态
        :param generation: 提交任务时的上传运行时代次
        :param pause_until: 风控冷却截止时间戳（秒）
        """

        def _defer() -> None:
            inflight = self._inflight
            if isinstance(inflight, dict):
                inflight.pop(path, None)
            if generation is not None and generation != self._upload_generation:
                return
            current_state = self._state if isinstance(self._state, dict) else state
            if not isinstance(current_state, dict):
                return
            pending = current_state.get("pending")
            target = pending.get(path) if isinstance(pending, dict) else None
            if isinstance(target, dict):
                if float(target.get("due_at", 0)) < pause_until:
                    target["due_at"] = pause_until
                self.save_data(_STATE_KEY, current_state)

        lock = self._state_lock
        if lock is None:
            _defer()
        else:
            with lock:
                _defer()

    def _run_upload_job(
        self,
        path: str,
        item: Dict[str, Any],
        state: Dict[str, Any],
        generation: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        上传执行器任务：上传单个文件并在异步模式下应用结果。

        :param path: 本地文件绝对路径
        :param item: 待上传条目
        :param state: 插件状态字典（提交时引用，应用结果时优先使用当前状态）
        :param generation: 提交任务时的上传运行时代次，用于丢弃停止后的过期结果
        :return: 同步模式（测试）下返回上传结果，异步模式返回 None
        """
        if generation is not None and generation != self._upload_generation:
            inflight = self._inflight
            if isinstance(inflight, dict):
                inflight.pop(path, None)
            return None
        pause_until = float(self._risk_pause_until or 0.0)
        if pause_until > time.time():
            if self._sync_uploads:
                # 同步测试模式下扫描线程持有状态锁，直接返回延迟标记由调用方处理
                return {"path": path, "deferred": True, "pause_until": pause_until}
            self._defer_upload_job(path, item, state, generation, pause_until)
            return None
        result = self._perform_upload(path, item)
        if self._sync_uploads:
            return result
        now = time.time()

        def _apply() -> None:
            if generation is not None and generation != self._upload_generation:
                # 插件已停止或重新加载：丢弃过期结果（文件仍留在待上传队列，后续会重新处理）
                inflight = self._inflight
                if isinstance(inflight, dict):
                    inflight.pop(path, None)
                return
            current_state = self._state if isinstance(self._state, dict) else state
            current_item = item
            pending = current_state.get("pending") if isinstance(current_state, dict) else None
            if isinstance(pending, dict) and isinstance(pending.get(path), dict):
                current_item = pending[path]
            self._finish_upload_job(path, current_item, current_state, result, now)

        lock = self._state_lock
        if lock is None:
            _apply()
        else:
            with lock:
                _apply()
        return None

    def _finish_upload_job(
        self,
        path: str,
        item: Dict[str, Any],
        state: Dict[str, Any],
        result: Optional[Dict[str, Any]],
        now: float,
    ) -> None:
        """
        应用上传结果并将事件写入通知缓冲（调用方需持有状态锁）。

        :param path: 本地文件绝对路径
        :param item: 待上传条目
        :param state: 插件状态字典
        :param result: `_perform_upload` 返回的结果
        :param now: 当前时间戳（秒）
        """
        try:
            event = self._apply_upload_result(path, item, state, result, now)
            if event:
                events = self._notice_events
                if events is None:
                    events = []
                    self._notice_events = events
                events.append(event)
        finally:
            inflight = self._inflight
            if isinstance(inflight, dict):
                inflight.pop(path, None)

    def _has_running_uploads(self) -> bool:
        """
        判断当前是否仍有上传/校验或排队中的任务。

        :return: 存在未结束的上传任务返回 True
        """
        inflight = self._inflight
        if isinstance(inflight, dict) and inflight:
            return True
        active = self._active_uploads
        if not active:
            return False
        lock = self._upload_lock
        if lock is None:
            return bool(active)
        with lock:
            return bool(active)

    def _flush_upload_notifications(self, now: float) -> None:
        """
        将已结束上传累积的事件合并为一条通知发送；
        仍有上传/校验任务进行时先暂存事件，待整批结束后统一发送。

        :param now: 当前时间戳（秒）
        """
        events: List[Dict[str, Any]] = []
        lock = self._state_lock
        if lock is None:
            if self._has_running_uploads():
                return
            if self._notice_events:
                events = list(self._notice_events)
                self._notice_events.clear()
        else:
            with lock:
                if self._has_running_uploads():
                    # 仍有任务在上传或校验：保留事件，等整批执行完再合并发送
                    return
                if self._notice_events:
                    events = list(self._notice_events)
                    self._notice_events.clear()
        state = self._state
        if events and isinstance(state, dict):
            self._notify_scan_results(events, state, now)

    def _cached_folder(self, folder_str: str) -> Optional[Any]:
        """
        读取目标目录解析缓存（未过期才返回）。

        :param folder_str: 115 目标目录 POSIX 路径
        :return: 缓存的目录项；无缓存或已过期返回 None
        """
        cache = self._folder_cache
        if not isinstance(cache, dict):
            return None
        lock = self._upload_lock
        if lock is None:
            entry = cache.get(folder_str)
        else:
            with lock:
                entry = cache.get(folder_str)
        if not entry:
            return None
        expires_at, item = entry
        if expires_at <= time.time():
            self._drop_cached_folder(folder_str)
            return None
        return item

    def _store_cached_folder(self, folder_str: str, item: Any) -> None:
        """
        缓存目标目录解析结果，减少重复调用 115 目录查询接口。

        :param folder_str: 115 目标目录 POSIX 路径
        :param item: 115 目录项
        """
        cache = self._folder_cache
        if not isinstance(cache, dict):
            return
        entry = (time.time() + _FOLDER_CACHE_TTL, item)
        lock = self._upload_lock
        if lock is None:
            cache[folder_str] = entry
        else:
            with lock:
                cache[folder_str] = entry

    def _drop_cached_folder(self, folder_str: str) -> None:
        """
        清除目标目录缓存。

        :param folder_str: 115 目标目录 POSIX 路径
        """
        cache = self._folder_cache
        if not isinstance(cache, dict):
            return
        lock = self._upload_lock
        if lock is None:
            cache.pop(folder_str, None)
        else:
            with lock:
                cache.pop(folder_str, None)

    def _upload_to_115(
        self, local_path: Path, rel_parent: str, target_folder: Optional[str] = None
    ) -> Tuple[str, str]:
        """
        将本地文件上传到对应的 115 目标目录（按配置拼接相对子目录）。

        :param local_path: 本地文件路径
        :param rel_parent: 相对于监控目录的父目录（POSIX 字符串）
        :param target_folder: 该文件监控目录对应的 115 目标文件夹；为空时回退全局配置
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

        cooldown_until = _u115_cooldown_until(u115)
        if cooldown_until > 0:
            # MoviePilot 内置 115 适配器触发风控冷却：顺延任务，不再发请求消耗重试
            if cooldown_until > float(self._risk_pause_until or 0.0):
                self._risk_pause_until = cooldown_until
            return "deferred", str(cooldown_until)

        folder = PurePosixPath(target_folder or self._target_folder)
        if self._keep_structure and rel_parent:
            folder = folder / rel_parent
        folder_str = folder.as_posix()

        dir_item = None
        if folder_str == "/":
            # 115 根目录使用 cid=0
            dir_item = FileItem(storage="u115", fileid="0", path="/", name="/", type="dir")
        else:
            dir_item = self._cached_folder(folder_str)
        if dir_item is None:
            try:
                dir_item = u115.get_folder(Path(folder_str))
            except Exception as err:  # pylint: disable=broad-except
                cooldown_until = _u115_cooldown_until(u115)
                if cooldown_until > 0:
                    if cooldown_until > float(self._risk_pause_until or 0.0):
                        self._risk_pause_until = cooldown_until
                    return "deferred", str(cooldown_until)
                return "failed", f"获取 115 目标目录失败（{folder_str}）: {err}"
            if (
                dir_item
                and getattr(dir_item, "type", None) == "dir"
                and getattr(dir_item, "fileid", None)
            ):
                self._store_cached_folder(folder_str, dir_item)
        if not dir_item or getattr(dir_item, "type", None) != "dir":
            cooldown_until = _u115_cooldown_until(u115)
            if cooldown_until > 0:
                if cooldown_until > float(self._risk_pause_until or 0.0):
                    self._risk_pause_until = cooldown_until
                return "deferred", str(cooldown_until)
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

        _ensure_upload_init_watch(u115)
        if self._rapid_only:
            # 仅秒传模式：不实际传输文件内容，云端没有相同文件时按失败处理
            status, message = self._rapid_upload_only(
                u115, dir_item, local_path, remote_path
            )
            if status == "uploaded":
                _mark_current_upload_rapid()
            return status, message
        self._install_sha1_progress(u115, local_path)
        try:
            uploaded = u115.upload(dir_item, local_path, local_path.name)
        except StorageOperationUncertainError as err:
            self._drop_cached_folder(folder_str)
            return "uncertain", f"上传结果不确定（{remote_path.as_posix()}），请人工核对: {err}"
        except Exception as err:  # pylint: disable=broad-except
            self._drop_cached_folder(folder_str)
            return "failed", f"上传到 115 异常: {err}"
        if not uploaded:
            self._drop_cached_folder(folder_str)
            return "failed", "115 上传返回空结果"
        return "uploaded", remote_path.as_posix()

    @staticmethod
    def _file_sha1(
        local_path: Path,
        size: Optional[int] = None,
        progress: Optional[Any] = None,
        start_percent: float = 0.0,
        end_percent: float = 100.0,
    ) -> str:
        """
        计算秒传校验所需的完整文件或前缀 SHA1 摘要，可选上报计算进度。

        :param local_path: 本地源文件
        :param size: 前缀字节数；为空时读取整个文件
        :param progress: 校验进度对象；为空时不写入进度
        :param start_percent: 本段计算对应的起始百分比
        :param end_percent: 本段计算对应的结束百分比
        :return: 十六进制摘要文本
        """
        digest = hashlib.sha1()
        try:
            file_size = local_path.stat().st_size
        except OSError:
            file_size = 0
        limit = min(size, file_size) if size else file_size
        total = max(1, limit)
        read_total = 0
        last_step = -1
        with open(local_path, "rb") as handle:
            while read_total < limit:
                chunk = handle.read(min(1024 * 1024, limit - read_total))
                if not chunk:
                    break
                digest.update(chunk)
                read_total += len(chunk)
                step = int(read_total * 100 / total)
                if step != last_step:
                    last_step = step
                    _report_check_progress(
                        progress, start_percent, end_percent, read_total / total
                    )
        _report_check_progress(progress, start_percent, end_percent, 1.0)
        return digest.hexdigest()

    @staticmethod
    def _file_sha1_pair(
        local_path: Path,
        progress: Optional[Any] = None,
    ) -> Tuple[str, str]:
        """
        单遍读取文件计算完整 SHA1 与前 128MB 前缀 SHA1，并上报校验进度。

        :param local_path: 本地源文件
        :param progress: 校验进度对象；为空时不写入进度
        :return: (完整文件 SHA1, 前缀 SHA1)
        """
        full = hashlib.sha1()
        prefix = hashlib.sha1()
        try:
            file_size = local_path.stat().st_size
        except OSError:
            file_size = 0
        total = max(1, file_size)
        read_total = 0
        last_step = -1
        with open(local_path, "rb") as handle:
            while chunk := handle.read(1024 * 1024):
                full.update(chunk)
                if read_total < _CHECK_PREFIX_BYTES:
                    take = min(len(chunk), _CHECK_PREFIX_BYTES - read_total)
                    prefix.update(chunk[:take])
                read_total += len(chunk)
                step = int(min(read_total, total) * 100 / total)
                if step != last_step:
                    last_step = step
                    _report_check_progress(
                        progress, 0.0, 100.0, read_total / total
                    )
        _report_check_progress(progress, 0.0, 100.0, 1.0)
        return full.hexdigest(), prefix.hexdigest()

    @staticmethod
    def _check_split(local_path: Path) -> float:
        """
        按实际读取字节数计算完整文件摘要结束时的校验进度百分比。

        115 上传会先读取整个文件计算 SHA1，再读取前 128MB 计算 preid；
        按字节权重分配进度区间，避免大文件进度停在 50% 后瞬间跳到 100%。

        :param local_path: 本地源文件
        :return: 第一次摘要计算结束时应显示的百分比
        """
        try:
            file_size = max(1, local_path.stat().st_size)
        except OSError:
            return 50.0
        prefix = min(file_size, _CHECK_PREFIX_BYTES)
        return file_size * 100.0 / (file_size + prefix)

    def _install_sha1_progress(self, u115: Any, local_path: Path) -> Optional[Any]:
        """
        让 115 适配器在计算上传校验摘要时写入校验进度（仅替换该客户端实例）。

        :param u115: 115 存储客户端实例
        :param local_path: 本地源文件
        :return: 校验进度对象；无法启用时返回 None
        """
        has_pair = callable(getattr(u115, "_calc_upload_sha1", None))
        has_legacy = callable(getattr(u115, "_calc_sha1", None))
        if not has_pair and not has_legacy:
            return None
        helper = _start_check_progress(str(local_path))
        if helper is None:
            return None
        if has_pair:
            # 新版 MoviePilot：upload 前通过 _calc_upload_sha1 单遍计算完整摘要与前缀摘要
            def _calc_pair(filepath: Path) -> Tuple[str, str]:
                return self._file_sha1_pair(Path(filepath), helper)

            try:
                u115._calc_upload_sha1 = _calc_pair
            except Exception:  # pylint: disable=broad-except
                return None
            if _upload_hashes_cached(u115, local_path):
                # 摘要缓存命中时不会重新计算：直接标记校验完成，避免停在 0%
                _report_check_progress(helper, 0.0, 100.0, 1.0)
            return helper
        calls = {"index": 0}
        first_end = self._check_split(local_path)

        def _calc(filepath: Path, size: Optional[int] = None) -> str:
            index = calls["index"]
            calls["index"] += 1
            start, end = (0.0, first_end) if index == 0 else (first_end, 100.0)
            return self._file_sha1(Path(filepath), size, helper, start, end)

        try:
            u115._calc_sha1 = _calc
        except Exception:  # pylint: disable=broad-except
            return None
        return helper

    def _rapid_upload_only(
        self,
        u115: Any,
        dir_item: Any,
        local_path: Path,
        remote_path: Path,
    ) -> Tuple[str, str]:
        """
        只尝试 115 秒传：云端已有相同文件时直接完成，否则不实际传输。

        秒传复用 115 开放接口的 upload/init（需要服务端二次抽样校验时按返回区间补齐），
        仅当返回 status=2 时视为成功；其余情况按失败返回，交由统一重试逻辑处理。

        :param u115: 115 存储客户端
        :param dir_item: 目标目录项
        :param local_path: 本地源文件
        :param remote_path: 115 目标文件路径
        :return: (状态, 说明)；秒传成功为 uploaded，云端无相同文件等为 failed
        """
        request_api = getattr(u115, "_request_api", None)
        if not callable(request_api):
            return "failed", "当前 115 存储客户端不支持仅秒传"
        check_progress = _start_check_progress(str(local_path))
        first_end = self._check_split(local_path)
        try:
            init_data: Dict[str, Any] = {
                "file_name": local_path.name,
                "file_size": local_path.stat().st_size,
                "target": f"U_1_{getattr(dir_item, 'fileid', 0) or 0}",
                "fileid": self._file_sha1(
                    local_path, None, check_progress, 0.0, first_end
                ),
                "preid": self._file_sha1(
                    local_path, _CHECK_PREFIX_BYTES, check_progress, first_end, 100.0
                ),
            }
            init_resp = request_api("POST", "/open/upload/init", data=init_data)
            if not isinstance(init_resp, dict) or not init_resp:
                return "failed", "115 秒传初始化请求失败"
            if not init_resp.get("state"):
                reason = init_resp.get("error") or init_resp.get("message") or "未知错误"
                return "failed", f"115 秒传初始化失败: {reason}"
            init_result = init_resp.get("data")
            if not isinstance(init_result, dict):
                return "failed", "115 秒传初始化返回异常"

            if init_result.get("code") in [700, 701] and init_result.get("sign_check"):
                sign_check = str(init_result.get("sign_check") or "")
                ranges = sign_check.split("-")
                if len(ranges) != 2:
                    return "failed", f"115 秒传二次认证区间无效: {sign_check}"
                try:
                    start, end = int(ranges[0]), int(ranges[1])
                except ValueError:
                    return "failed", f"115 秒传二次认证区间无效: {sign_check}"
                with open(local_path, "rb") as handle:
                    handle.seek(start)
                    chunk = handle.read(max(0, end - start + 1))
                init_data.update(
                    {
                        "pick_code": init_result.get("pick_code"),
                        "sign_key": init_result.get("sign_key"),
                        "sign_val": hashlib.sha1(chunk).hexdigest().upper(),
                    }
                )
                init_resp = request_api("POST", "/open/upload/init", data=init_data)
                if not isinstance(init_resp, dict) or not init_resp:
                    return "failed", "115 秒传二次认证请求失败"
                if not init_resp.get("state"):
                    reason = (
                        init_resp.get("error") or init_resp.get("message") or "未知错误"
                    )
                    return "failed", f"115 秒传二次认证失败: {reason}"
                init_result = init_resp.get("data")
                if not isinstance(init_result, dict):
                    return "failed", "115 秒传二次认证返回异常"

            if init_result.get("status") == 2:
                logger.info(
                    f"【115延迟上传】仅秒传成功: {local_path.name} -> "
                    f"{remote_path.as_posix()}"
                )
                return "uploaded", remote_path.as_posix()
            return (
                "failed",
                f"仅秒传模式：115 云端没有相同文件，未实际上传（{remote_path.as_posix()}）",
            )
        except Exception as err:  # pylint: disable=broad-except
            return "failed", f"115 秒传校验异常: {err}"

    def _delete_local_file(
        self, local_path: Path, state: Dict[str, Any], root: Optional[str] = None
    ) -> None:
        """
        上传成功后删除源文件并逐级清理空的子目录（不删除监控根目录）。

        :param local_path: 已上传的本地文件路径
        :param state: 插件状态字典（清理已删除文件的处理记录）
        :param root: 文件所属监控根目录；为空时按当前映射自动匹配
        """
        try:
            local_path.unlink()
        except OSError as err:
            logger.warn(f"【115延迟上传】删除源文件失败 {local_path}: {err}")
            return
        state["processed"].pop(str(local_path), None)

        root_str = root or self._root_for_path(str(local_path)) or self._monitor_dir
        if not root_str:
            return
        root_path = Path(root_str)
        parent = local_path.parent
        while parent != root_path and root_path in parent.parents:
            try:
                parent.rmdir()
            except OSError:
                break
            logger.info(f"【115延迟上传】已清理空目录: {parent}")
            parent = parent.parent

    def _schedule_history_size_backfill(self) -> None:
        """在后台线程补齐旧历史记录缺失的文件大小，避免阻塞扫描与页面响应。"""
        if getattr(self, "_size_backfill_running", False):
            return
        self._size_backfill_running = True

        def _worker() -> None:
            try:
                self._backfill_history_sizes(time.time())
            except Exception as err:  # pylint: disable=broad-except
                logger.debug(f"【115延迟上传】补齐历史记录大小异常: {err}")
            finally:
                self._size_backfill_running = False

        try:
            threading.Thread(
                target=_worker, name="du115-history-size", daemon=True
            ).start()
        except Exception:  # pylint: disable=broad-except
            self._size_backfill_running = False

    def _backfill_history_sizes(
        self, now: float, limit: int = _HISTORY_SIZE_BACKFILL_LIMIT
    ) -> int:
        """
        补齐历史记录缺失的文件大小（旧版本上传成功记录未写入 size）。

        依次尝试已处理指纹与本地文件，仍无法获取时通过 115 按远端路径查询文件大小；
        每次最多查询 limit 条，结果写回状态并持久化。

        :param now: 当前时间戳（秒）
        :param limit: 单次最多通过 115 查询的条数
        :return: 本次补齐成功的条数
        """
        lock = self._state_lock
        state = self._state
        if not isinstance(state, dict):
            return 0
        history = state.get("history")
        if not isinstance(history, list):
            return 0

        def _run_locked(action: Any) -> Any:
            if lock is None:
                return action()
            with lock:
                return action()

        filled = 0
        targets: List[Dict[str, Any]] = []

        def _collect_local() -> bool:
            nonlocal filled
            processed = (
                state.get("processed")
                if isinstance(state.get("processed"), dict)
                else {}
            )
            changed = False
            for entry in history:
                if not isinstance(entry, dict) or entry.get("action") != "uploaded":
                    continue
                size_value = entry.get("size")
                if _size_bytes(size_value) > 0:
                    continue
                if isinstance(size_value, (int, float)) and not isinstance(
                    size_value, bool
                ):
                    # 已尝试补齐但未取得大小（记为 0），不再重复查询
                    continue
                local_size = _history_entry_size(entry, processed)
                if local_size > 0:
                    entry["size"] = local_size
                    filled += 1
                    changed = True
                    continue
                remote = str(entry.get("message") or "")
                if _same_local_day(entry.get("time"), now) and remote.startswith("/"):
                    targets.append(entry)
            return changed

        save_needed = bool(_run_locked(_collect_local))
        if not targets:
            if save_needed:
                _run_locked(lambda: self.save_data(_STATE_KEY, state))
            return filled
        if float(self._risk_pause_until or 0.0) > time.time():
            if save_needed:
                _run_locked(lambda: self.save_data(_STATE_KEY, state))
            return filled
        try:
            u115 = _create_u115_client()
            if not u115.check():
                if save_needed:
                    _run_locked(lambda: self.save_data(_STATE_KEY, state))
                return filled
        except Exception as err:  # pylint: disable=broad-except
            logger.debug(f"【115延迟上传】补齐历史记录大小失败: {err}")
            if save_needed:
                _run_locked(lambda: self.save_data(_STATE_KEY, state))
            return filled

        results: List[Tuple[Dict[str, Any], int]] = []
        for entry in targets[: max(0, limit)]:
            if _u115_cooldown_until(u115) > 0:
                break
            remote = str(entry.get("message") or "")
            try:
                item = u115.get_item(Path(remote))
            except Exception as err:  # pylint: disable=broad-except
                logger.debug(f"【115延迟上传】查询远端文件大小失败 {remote}: {err}")
                break
            size = _size_bytes(getattr(item, "size", None))
            results.append((entry, size))

        if results:
            def _commit() -> None:
                nonlocal filled
                for entry, size in results:
                    if not any(existing is entry for existing in history):
                        continue
                    entry["size"] = size
                    if size > 0:
                        filled += 1
                self.save_data(_STATE_KEY, state)

            _run_locked(_commit)
        elif save_needed:
            _run_locked(lambda: self.save_data(_STATE_KEY, state))
        return filled

    def _trim_history(self, state: Optional[Dict[str, Any]]) -> bool:
        """
        将状态内的历史记录截断到当前配置的保留上限。

        :param state: 插件状态字典（可为 None）
        :return: 发生了截断返回 True
        """
        if not isinstance(state, dict):
            return False
        history = state.get("history")
        if not isinstance(history, list):
            return False
        limit = self._history_limit
        if len(history) <= limit:
            return False
        del history[: len(history) - limit]
        return True

    def _record_history(self, state: Dict[str, Any], entry: Dict[str, Any]) -> None:
        """
        向状态内的历史记录追加一条并截断到配置的上限。

        :param state: 插件状态字典
        :param entry: 历史条目
        """
        history = state.setdefault("history", [])
        history.append(entry)
        self._trim_history(state)
