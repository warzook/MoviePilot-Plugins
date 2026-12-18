"""
115 延迟上传插件核心逻辑单元测试。

不依赖 MoviePilot 运行时数据库：通过 __new__ 构造插件实例并注入内存版
get_data/save_data，115 存储替换为 Fake 客户端。
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import time
from pathlib import Path
from typing import Optional

import pytest

PLUGIN_FILE = (
    Path(__file__).resolve().parents[1] / "plugins.v3" / "delayedupload115" / "__init__.py"
)


def _load_plugin_module():
    """按文件路径加载插件模块，避免依赖包安装。"""
    spec = importlib.util.spec_from_file_location("delayedupload115_test", PLUGIN_FILE)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _install_notification_sdk_stub() -> None:
    """旧版 MoviePilot 仓库缺少新版通知 SDK 时，注入最小替身以便测试富文本通知。"""
    try:
        import app.sdk.notification  # noqa: F401
        return
    except ImportError:
        pass

    import sys
    import types
    from dataclasses import dataclass, field

    @dataclass
    class NotificationBlock:
        title: Optional[str] = None
        text: Optional[str] = None
        collapsed: bool = False

    @dataclass
    class NotificationField:
        label: str
        value: str
        full_width: bool = False

    @dataclass
    class NotificationLink:
        label: str
        url: str

    @dataclass
    class NotificationContent:
        title: Optional[str] = None
        blocks: list = field(default_factory=list)
        fields: list = field(default_factory=list)
        links: list = field(default_factory=list)
        footer: Optional[str] = None

        def plain_text(self) -> str:
            lines = [self.title] if self.title else []
            lines.extend(f"{item.label}: {item.value}" for item in self.fields)
            for block in self.blocks:
                if block.title:
                    lines.append(block.title)
                if block.text:
                    lines.append(block.text)
            if self.footer:
                lines.append(self.footer)
            return "\n".join(lines)

    @dataclass
    class PluginNotificationSample:
        title: str
        text: Optional[str] = None
        image: Optional[str] = None
        content: Optional[NotificationContent] = None
        variables: dict = field(default_factory=dict)
        media_scene: Optional[object] = None

    @dataclass
    class PluginNotificationType:
        type: str
        name: str
        description: Optional[str] = None
        sample: Optional[PluginNotificationSample] = None

    stub = types.ModuleType("app.sdk.notification")
    for name, value in {
        "NotificationBlock": NotificationBlock,
        "NotificationField": NotificationField,
        "NotificationLink": NotificationLink,
        "NotificationContent": NotificationContent,
        "PluginNotificationSample": PluginNotificationSample,
        "PluginNotificationType": PluginNotificationType,
    }.items():
        setattr(stub, name, value)
    sys.modules["app.sdk.notification"] = stub


_install_notification_sdk_stub()

mod = _load_plugin_module()


class FakeDir:
    """模拟 115 文件/目录项。"""

    def __init__(self, path: str, fileid: str = "dir-id", item_type: str = "dir"):
        self.path = path
        self.fileid = fileid
        self.type = item_type
        self.name = Path(path).name


class FakeU115:
    """模拟 U115Pan，仅实现插件用到的接口。"""

    def __init__(
        self,
        existing: Optional[set] = None,
        upload_results: Optional[list] = None,
        upload_exception: Optional[Exception] = None,
        check_result: bool = True,
    ):
        self.existing = set(existing or [])
        self.upload_results = list(upload_results) if upload_results is not None else None
        self.upload_exception = upload_exception
        self.check_result = check_result
        self.folders = []
        self.uploaded = []
        self.get_item_paths = []

    def check(self) -> bool:
        return self.check_result

    def get_folder(self, path: Path):
        self.folders.append(str(path))
        return FakeDir(str(path).rstrip("/") + "/")

    def get_item(self, path: Path):
        self.get_item_paths.append(str(path))
        if str(path) in self.existing:
            return FakeDir(str(path), item_type="file")
        return None

    def upload(self, dir_item, local_path: Path, name: str):
        self.uploaded.append({"dir": str(dir_item.path), "file": str(local_path), "name": name})
        if self.upload_exception is not None:
            raise self.upload_exception
        if self.upload_results is not None:
            return self.upload_results.pop(0) if self.upload_results else None
        return FakeDir(str(dir_item.path) + name, item_type="file")


def write_file(path: Path, data: bytes = b"data", mtime: Optional[float] = None) -> None:
    """写入测试文件并可选设置修改时间。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


@pytest.fixture()
def plugin_factory(monkeypatch, tmp_path):
    """构造带内存状态存储的插件实例。"""

    def _make(fake: FakeU115, **overrides):
        plugin = mod.DelayedUpload115.__new__(mod.DelayedUpload115)
        store = {}

        def get_data(key=None, plugin_id=None):
            return copy.deepcopy(store.get(key))

        def save_data(key, value, plugin_id=None):
            store[key] = copy.deepcopy(value)

        plugin.get_data = get_data
        plugin.save_data = save_data
        monkeypatch.setattr(mod, "_create_u115_client", lambda: fake)
        config = {
            "enabled": True,
            "monitor_dir": str(tmp_path),
            "target_folder": "/待整理",
            "delay_minutes": 10,
            "stable_seconds": 30,
            "scan_interval_minutes": 1,
            "keep_structure": True,
            "delete_after_upload": False,
            "upload_existing": False,
        }
        config.update(overrides)
        plugin.init_plugin(config)
        return plugin, store

    return _make


def test_baseline_and_delayed_upload(plugin_factory, tmp_path):
    """启用时已有文件被忽略；新文件稳定后延迟到期才上传。"""
    fake = FakeU115()
    old = tmp_path / "old.mkv"
    write_file(old, b"old", mtime=5000)

    plugin, store = plugin_factory(fake)

    plugin._scan_once(10000)
    state = store["state"]
    assert state["baseline_done"] is True
    assert str(old) in state["processed"]
    assert not state["pending"]
    assert not fake.uploaded

    new = tmp_path / "new.mkv"
    write_file(new, b"new-content", mtime=9990)

    plugin._scan_once(10010)
    state = store["state"]
    assert str(new) in state["watching"]
    assert str(new) not in state["pending"]

    # 稳定观察尚未满 30 秒
    plugin._scan_once(10020)
    assert str(new) not in store["state"]["pending"]

    # 满 30 秒：进入待上传，到期时间为 now + 10 分钟
    plugin._scan_once(10040)
    pending = store["state"]["pending"]
    assert str(new) in pending
    assert pending[str(new)]["due_at"] == 10040 + 600

    # 未到期不上传
    plugin._scan_once(10639)
    assert not fake.uploaded

    plugin._scan_once(10640)
    assert len(fake.uploaded) == 1
    assert fake.uploaded[0]["name"] == "new.mkv"
    assert fake.uploaded[0]["dir"] == "/待整理/"
    state = store["state"]
    assert str(new) in state["processed"]
    assert str(new) not in state["pending"]
    assert state["history"][-1]["action"] == "uploaded"


def test_keep_structure_and_delete_after_upload(plugin_factory, tmp_path):
    """保留子目录结构、上传成功后删除源文件并清理空子目录。"""
    monitor = tmp_path / "watch"
    target = monitor / "剧集" / "S01" / "e01.mkv"
    write_file(target, b"episode", mtime=1000)

    fake = FakeU115()
    plugin, store = plugin_factory(
        fake,
        monitor_dir=str(monitor),
        target_folder="/库",
        delay_minutes=1,
        stable_seconds=0,
        delete_after_upload=True,
        upload_existing=True,
    )

    plugin._scan_once(2000)  # 进入观察
    plugin._scan_once(2100)  # 稳定 → 待上传，到期 2160
    assert store["state"]["pending"][str(target)]["due_at"] == 2100 + 60
    plugin._scan_once(2160)  # 上传

    assert fake.folders == ["/库/剧集/S01"]
    assert len(fake.uploaded) == 1
    assert fake.uploaded[0]["dir"] == "/库/剧集/S01/"
    assert not target.exists()
    assert not (monitor / "剧集" / "S01").exists()
    assert not (monitor / "剧集").exists()
    assert monitor.exists()
    assert str(target) not in store["state"]["processed"]


def test_existing_target_is_skipped(plugin_factory, tmp_path):
    """115 目标已存在同名文件时跳过且不再重复排队。"""
    target = tmp_path / "a.mkv"
    write_file(target, b"aaa", mtime=1000)
    fake = FakeU115(existing={"/待整理/a.mkv"})
    plugin, store = plugin_factory(
        fake, delay_minutes=1, stable_seconds=0, upload_existing=True
    )

    plugin._scan_once(2000)
    plugin._scan_once(2100)
    plugin._scan_once(2160)

    assert not fake.uploaded
    state = store["state"]
    assert str(target) in state["processed"]
    assert str(target) not in state["pending"]
    assert state["history"][-1]["action"] == "skipped"
    assert "/待整理/a.mkv" in fake.get_item_paths


def test_failure_retry_then_give_up(plugin_factory, tmp_path):
    """上传失败按 10 分钟/30 分钟/1 小时退避重试，3 次重试后记录到失败列表且不再自动重试。"""
    target = tmp_path / "b.mkv"
    write_file(target, b"bbb", mtime=1000)
    fake = FakeU115(upload_results=[None, None, None, None])
    plugin, store = plugin_factory(
        fake, delay_minutes=1, stable_seconds=0, upload_existing=True
    )

    plugin._scan_once(2000)  # 观察
    plugin._scan_once(2100)  # 待上传，到期 2160
    assert store["state"]["pending"][str(target)]["due_at"] == 2160

    plugin._scan_once(2160)  # 第 1 次失败 → 10 分钟后第 1 次重试
    item = store["state"]["pending"][str(target)]
    assert item["attempts"] == 1
    assert item["due_at"] == 2160 + 600

    plugin._scan_once(2760)  # 第 2 次失败 → 30 分钟后第 2 次重试
    item = store["state"]["pending"][str(target)]
    assert item["attempts"] == 2
    assert item["due_at"] == 2760 + 1800

    plugin._scan_once(4560)  # 第 3 次失败 → 1 小时后第 3 次重试
    item = store["state"]["pending"][str(target)]
    assert item["attempts"] == 3
    assert item["due_at"] == 4560 + 3600

    plugin._scan_once(8160)  # 第 4 次失败 → 超过 3 次重试上限，放弃
    state = store["state"]
    assert str(target) not in state["pending"]
    assert str(target) in state["failed"]
    assert str(target) in state["processed"]
    assert len(fake.uploaded) == 4

    # 之后不再重试
    plugin._scan_once(9000)
    assert len(fake.uploaded) == 4

    assert mod._format_wait(600) == "10 分钟"
    assert mod._format_wait(1800) == "30 分钟"
    assert mod._format_wait(3600) == "1 小时"
    assert mod._format_wait(5400) == "1.5 小时"


def test_file_change_during_delay_resets_timer(plugin_factory, tmp_path):
    """延迟等待期间文件大小/修改时间变化会重新计时。"""
    target = tmp_path / "c.mkv"
    write_file(target, b"v1", mtime=1000)
    fake = FakeU115()
    plugin, store = plugin_factory(
        fake, delay_minutes=10, stable_seconds=0, upload_existing=True
    )

    plugin._scan_once(1000)
    plugin._scan_once(1100)
    assert store["state"]["pending"][str(target)]["due_at"] == 1700

    write_file(target, b"v2-longer", mtime=1150)
    plugin._scan_once(1200)
    item = store["state"]["pending"][str(target)]
    assert item["due_at"] == 1200 + 600
    assert item["size"] == len(b"v2-longer")


def test_target_root_uploads_without_get_folder(plugin_factory, tmp_path):
    """目标目录为 / 时使用 115 根目录 cid=0，不调用 get_folder。"""
    target = tmp_path / "root.mkv"
    write_file(target, b"r", mtime=1000)
    fake = FakeU115()
    plugin, store = plugin_factory(
        fake,
        target_folder=" / ",
        delay_minutes=1,
        stable_seconds=0,
        upload_existing=True,
    )
    assert plugin._target_folder == "/"

    plugin._scan_once(2000)
    plugin._scan_once(2100)
    plugin._scan_once(2160)

    assert fake.folders == []
    assert len(fake.uploaded) == 1
    assert fake.uploaded[0]["dir"] == "/"
    assert store["state"]["history"][-1]["message"] == "/root.mkv"


def test_uncertain_upload_is_not_retried(plugin_factory, tmp_path):
    """写入结果不确定时不自动重试，并提示人工核对。"""
    from app.schemas.exception import StorageOperationUncertainError

    target = tmp_path / "d.mkv"
    write_file(target, b"d", mtime=1000)
    fake = FakeU115(upload_exception=StorageOperationUncertainError("uncertain"))
    plugin, store = plugin_factory(
        fake, delay_minutes=1, stable_seconds=0, upload_existing=True
    )

    plugin._scan_once(2000)
    plugin._scan_once(2100)
    plugin._scan_once(2160)

    state = store["state"]
    assert str(target) in state["failed"]
    assert str(target) not in state["pending"]
    assert "人工核对" in state["failed"][str(target)]["message"]
    assert len(fake.uploaded) == 1
    plugin._scan_once(9000)
    assert len(fake.uploaded) == 1


def test_missing_or_relative_monitor_dir_reports_error(plugin_factory, tmp_path):
    """监控目录不存在或非绝对路径时记录错误而不抛异常。"""
    fake = FakeU115()
    plugin, store = plugin_factory(fake, monitor_dir=str(tmp_path / "missing"))
    plugin._scan_once(1000)
    assert "不存在" in store["state"]["last_error"]

    plugin2, store2 = plugin_factory(fake, monitor_dir="relative/dir")
    plugin2._scan_once(1000)
    assert "绝对路径" in store2["state"]["last_error"]


def test_config_clamping_and_normalization(plugin_factory, tmp_path):
    """非法配置被钳制/回退，目标路径被规范化。"""
    fake = FakeU115()
    plugin, _ = plugin_factory(
        fake,
        delay_minutes="abc",
        stable_seconds=99999,
        scan_interval_minutes=0,
        target_folder="待整理/子目录/",
    )
    assert plugin._delay_minutes == 30
    assert plugin._stable_seconds == 3600
    assert plugin._scan_interval_minutes == 1
    assert plugin._target_folder == "/待整理/子目录"

    plugin2, _ = plugin_factory(
        fake,
        delay_minutes=10,
        target_folder="/a/../b/./c",
    )
    assert plugin2._target_folder == "/a/b/c"


def test_service_registration_and_form(plugin_factory, tmp_path):
    """启用时注册 interval 扫描服务；表单与页面结构可用。"""
    fake = FakeU115()
    plugin, _ = plugin_factory(fake, scan_interval_minutes=3)
    services = plugin.get_service()
    assert services and services[0]["trigger"] == "interval"
    assert services[0]["kwargs"] == {"minutes": 3}

    form, defaults = plugin.get_form()
    assert form and defaults["delay_minutes"] == 30
    # 旧版单目录配置会预填为新版目录映射默认值
    assert defaults["monitor_mappings"] == f"{tmp_path} => /待整理"

    page = plugin.get_page()
    assert isinstance(page, list)
    assert len(page) == 1
    assert page[0]["component"] == "VCard"
    assert page[0]["props"]["variant"] == "outlined"
    empty_serialized = json.dumps(page, ensure_ascii=False)
    assert "暂无待上传文件" in empty_serialized
    assert "1px dashed" in empty_serialized

    plugin.init_plugin({"enabled": False})
    assert plugin.get_service() == []
    assert plugin.get_page()[0]["props"]["type"] == "warning"


def test_history_trimmed(plugin_factory, tmp_path):
    """历史记录不超过保留上限。"""
    fake = FakeU115()
    plugin, store = plugin_factory(fake)
    state = plugin._state
    for index in range(mod._HISTORY_LIMIT + 10):
        plugin._record_history(
            state, {"time": index, "path": "/x", "name": "x", "action": "uploaded", "message": ""}
        )
    assert len(state["history"]) == mod._HISTORY_LIMIT
    assert state["history"][0]["time"] == 10


def _walk_nodes(node):
    """深度遍历页面/表单组件字典。"""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk_nodes(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk_nodes(value)


def _texts(node):
    """收集组件树中所有 text 字段文本。"""
    for item in _walk_nodes(node):
        text = item.get("text")
        if isinstance(text, str):
            yield text


def test_form_grouped_sections_and_compact_fields(plugin_factory, tmp_path):
    """配置表单按三组分区，数值字段带单位后缀与范围属性。"""
    plugin, _ = plugin_factory(FakeU115())
    form, defaults = plugin.get_form()
    serialized = json.dumps(form, ensure_ascii=False)
    for title in ("运行控制", "上传设置", "行为选项", "通知"):
        assert title in serialized

    fields = {}
    switches = {}
    textareas = {}
    for node in _walk_nodes(form):
        component = node.get("component")
        props = node.get("props") or {}
        if component == "VTextField":
            fields[props["model"]] = props
        elif component == "VSwitch":
            switches[props["model"]] = props
        elif component == "VTextarea":
            textareas[props["model"]] = props

    assert set(fields) == {"delay_minutes", "stable_seconds", "scan_interval_minutes"}
    assert set(switches) == {
        "enabled",
        "onlyonce",
        "keep_structure",
        "delete_after_upload",
        "upload_existing",
        "notify",
        "rich_notify",
    }
    assert switches["onlyonce"]["label"] == "立即扫描一次"
    assert "立即" in switches["onlyonce"]["hint"]
    assert switches["notify"]["label"] == "发送通知"
    assert "变化" in switches["notify"]["hint"]
    assert switches["rich_notify"]["label"] == "富文本通知"
    assert defaults["onlyonce"] is False
    assert defaults["notify"] is False
    assert defaults["rich_notify"] is True
    assert set(textareas) == {"monitor_mappings"}
    assert textareas["monitor_mappings"]["label"] == "目录映射（每行一条）"
    assert "=>" in textareas["monitor_mappings"]["placeholder"]
    assert "=>" in textareas["monitor_mappings"]["hint"]
    assert fields["delay_minutes"]["label"] == "延迟上传"
    assert fields["delay_minutes"]["suffix"] == "分钟"
    assert fields["delay_minutes"]["min"] == 1 and fields["delay_minutes"]["max"] == 10080
    assert fields["stable_seconds"]["label"] == "稳定等待"
    assert fields["stable_seconds"]["suffix"] == "秒"
    assert fields["stable_seconds"]["min"] == 0 and fields["stable_seconds"]["max"] == 3600
    assert fields["scan_interval_minutes"]["label"] == "扫描间隔"
    assert fields["scan_interval_minutes"]["max"] == 60
    assert "（分钟）" not in serialized and "（秒）" not in serialized
    assert defaults["delay_minutes"] == 30
    # 所有字段都提供了提示且数值字段有步长
    assert all(props.get("hint") for props in [*fields.values(), *switches.values(), *textareas.values()])
    assert all(fields[model].get("step") == 1 for model in ("delay_minutes", "stable_seconds", "scan_interval_minutes"))


def test_page_metrics_queue_chips_and_config_panel(plugin_factory, tmp_path):
    """状态页包含指标卡、语义状态标签、折叠配置摘要与操作建议。"""
    plugin, _ = plugin_factory(FakeU115())
    now = time.time()
    monitor = tmp_path
    state = {
        "monitor_dir": str(monitor),
        "baseline_done": True,
        "watching": {
            str(monitor / "sub" / "watch.mkv"): {"size": 1024, "mtime": 1, "first_seen": now - 10}
        },
        "pending": {
            str(monitor / "a.mkv"): {
                "size": 2048,
                "mtime": 1,
                "rel_parent": "",
                "due_at": now + 120,
                "attempts": 0,
                "last_error": "",
            },
            str(monitor / "sub" / "b.mkv"): {
                "size": 4096,
                "mtime": 1,
                "rel_parent": "sub",
                "due_at": now + 60,
                "attempts": 1,
                "last_error": "115 上传返回空结果",
            },
        },
        "failed": {
            str(monitor / "sub" / "c.mkv"): {
                "name": "c.mkv",
                "message": "上传结果不确定，请人工核对",
                "time": now,
                "size": 1,
                "mtime": 1,
            }
        },
        "processed": {},
        "history": [
            {
                "time": now,
                "path": str(monitor / "ok.mkv"),
                "name": "ok.mkv",
                "action": "uploaded",
                "message": "/待整理/ok.mkv",
            },
            {
                "time": now - 100000,
                "path": str(monitor / "old.mkv"),
                "name": "old.mkv",
                "action": "failed",
                "message": "old failure",
            },
        ],
        "last_scan": now,
        "last_error": "",
        "current": {
            "path": str(monitor / "big.mkv"),
            "name": "big.mkv",
            "started": now - 125,
        },
    }
    plugin.save_data("state", state)
    page = plugin.get_page()

    # 概览统计卡片：待上传 / 观察中 / 失败 / 今日成功（复用宿主卡片壳与语义强调色）
    metrics = {}
    accents = {}
    for node in _walk_nodes(page):
        props = node.get("props") or {}
        style = props.get("style") or ""
        if (
            node.get("component") == "div"
            and "app-card-shell app-card-colorful" in (props.get("class") or "")
            and "--app-card-accent-rgb:" in style
        ):
            texts = [text for text in _texts(node) if not text.startswith("mdi-")]
            metrics[texts[0]] = texts[1]
            accents[texts[0]] = style.split("--app-card-accent-rgb: var(--v-theme-")[1].split(")")[0]
    assert metrics == {"今日成功": "1", "待上传": "2", "观察中": "1", "失败": "1"}
    # 概览卡片顺序：今日成功固定在最左侧
    assert list(metrics) == ["今日成功", "待上传", "观察中", "失败"]
    assert accents == {
        "今日成功": "success",
        "待上传": "info",
        "观察中": "warning",
        "失败": "error",
    }
    # 辅助函数在未传 tone 时使用中性灰兜底
    neutral = mod.DelayedUpload115._metric_cell(
        "失败", 0, "处理后自动重新排队", None, "mdi-alert-circle-outline"
    )
    assert neutral["props"]["style"].startswith("--app-card-accent-rgb: var(--v-theme-on-surface)")

    # 状态胶囊：单层标签文本，颜色使用宿主语义变量
    pill_styles = {}
    for node in _walk_nodes(page):
        style = (node.get("props") or {}).get("style") or ""
        if node.get("component") == "span" and "border-radius:999px" in style:
            texts = list(_texts(node))
            if texts:
                pill_styles[texts[0]] = style
    assert {"延迟等待", "等待稳定", "重试中", "上传成功", "失败", "监控中"} <= set(pill_styles)
    assert "--v-theme-info" in pill_styles["延迟等待"]
    assert "--v-theme-warning" in pill_styles["重试中"]
    assert "--v-theme-success" in pill_styles["上传成功"]
    assert "--v-theme-error" in pill_styles["失败"]

    # 队列表头缩为 5 列
    headers = [
        node.get("text")
        for node in _walk_nodes(page)
        if node.get("component") == "th" and (node.get("props") or {}).get("scope") == "col"
    ]
    assert headers[:5] == ["状态", "文件", "大小", "预计上传", "重试"]

    serialized = json.dumps(page, ensure_ascii=False)
    assert "正在上传至" in serialized and "big.mkv" in serialized and "已用时" in serialized
    assert "处理建议" in serialized
    assert "当前配置（10 项）" in serialized
    # 历史记录标题注明条数与保留上限
    assert "共 2 条" in serialized and f"最多保留 {mod._HISTORY_LIMIT} 条" in serialized

    # 单面板布局：唯一外层卡片、无 VAlert 与卡片嵌套，配置摘要折叠在页脚
    assert len(page) == 1 and page[0]["component"] == "VCard"
    assert page[0]["props"]["variant"] == "outlined"
    assert not any(node.get("component") == "VAlert" for node in _walk_nodes(page))
    assert sum(1 for node in _walk_nodes(page) if node.get("component") == "VCard") == 1
    assert any(node.get("component") == "VExpansionPanels" for node in _walk_nodes(page))


def test_page_zero_metrics_keep_semantic_colors(plugin_factory, tmp_path):
    """计数为 0 时四张概览卡仍保持各自语义色（成功绿、待上传蓝、观察中黄、失败红）。"""
    plugin, _ = plugin_factory(FakeU115())
    now = time.time()
    plugin.save_data(
        "state",
        {
            "monitor_dir": str(tmp_path),
            "baseline_done": True,
            "watching": {},
            "pending": {},
            "failed": {},
            "processed": {},
            "history": [],
            "last_scan": now,
            "last_error": "",
            "current": None,
        },
    )
    page = plugin.get_page()
    accents = {}
    for node in _walk_nodes(page):
        props = node.get("props") or {}
        style = props.get("style") or ""
        if (
            node.get("component") == "div"
            and "app-card-shell app-card-colorful" in (props.get("class") or "")
            and "--app-card-accent-rgb:" in style
        ):
            texts = [text for text in _texts(node) if not text.startswith("mdi-")]
            accents[texts[0]] = style.split("--app-card-accent-rgb: var(--v-theme-")[1].split(")")[0]
    assert accents == {
        "今日成功": "success",
        "待上传": "info",
        "观察中": "warning",
        "失败": "error",
    }


def test_parse_mappings_format_and_dedupe():
    """映射配置支持多种分隔符、注释、默认目标目录，并以最后一条去重。"""
    mappings = mod._parse_mappings(
        "# 注释\n\n"
        "/a => /目标A\n"
        "/b -> /目标B/\n"
        "/c | /目标C\n"
        "/d\n"
        "/a => /目标A2\n"
    )
    assert mappings == [
        {"local": "/a", "target": "/目标A2"},
        {"local": "/b", "target": "/目标B"},
        {"local": "/c", "target": "/目标C"},
        {"local": "/d", "target": "/"},
    ]


def test_multi_directory_mapping_routes_uploads(plugin_factory, tmp_path):
    """多目录监控时每个目录上传到各自对应的 115 文件夹，并保留相对子目录结构。"""
    movies = tmp_path / "movies"
    tv = tmp_path / "tv"
    movie = movies / "a.mkv"
    episode = tv / "S01" / "e01.mkv"
    write_file(movie, b"a", mtime=1000)
    write_file(episode, b"e", mtime=1000)
    fake = FakeU115()
    plugin, store = plugin_factory(
        fake,
        monitor_mappings=f"{movies} => /电影\n{tv} => /剧集",
        delay_minutes=1,
        stable_seconds=0,
        upload_existing=True,
    )

    plugin._scan_once(2000)
    plugin._scan_once(2100)
    plugin._scan_once(2160)

    routed = {item["name"]: item["dir"] for item in fake.uploaded}
    assert routed == {"a.mkv": "/电影/", "e01.mkv": "/剧集/S01/"}
    messages = {entry["name"]: entry["message"] for entry in store["state"]["history"]}
    assert messages["a.mkv"] == "/电影/a.mkv"
    assert messages["e01.mkv"] == "/剧集/S01/e01.mkv"

    # 多目录模式下队列父路径附带监控目录名，配置摘要逐条列映射
    serialized = json.dumps(plugin.get_page(), ensure_ascii=False)
    assert "目录映射 1" in serialized and "目录映射 2" in serialized


def test_multi_directory_most_specific_mapping_wins(plugin_factory, tmp_path):
    """嵌套监控目录时，文件按最具体的监控目录（路径最长）决定上传目标。"""
    parent = tmp_path / "parent"
    child = parent / "child"
    write_file(child / "nested.mkv", b"n", mtime=1000)
    write_file(parent / "top.mkv", b"t", mtime=1000)
    fake = FakeU115()
    plugin, _ = plugin_factory(
        fake,
        monitor_mappings=f"{parent} => /父\n{child} => /子",
        delay_minutes=1,
        stable_seconds=0,
        upload_existing=True,
    )

    plugin._scan_once(2000)
    plugin._scan_once(2100)
    plugin._scan_once(2160)

    routed = {item["name"]: item["dir"] for item in fake.uploaded}
    assert routed == {"nested.mkv": "/子/", "top.mkv": "/父/"}


def test_multi_directory_independent_baseline(plugin_factory, tmp_path):
    """已有目录保持基线，新增监控目录只对自身既有文件建基线，新文件上传到对应目标。"""
    first = tmp_path / "first"
    old_first = first / "old.mkv"
    write_file(old_first, b"old", mtime=5000)
    fake = FakeU115()
    plugin, store = plugin_factory(
        fake,
        monitor_dir=str(first),
        target_folder="/第一",
        delay_minutes=1,
        stable_seconds=0,
        upload_existing=False,
    )

    plugin._scan_once(10000)
    state = store["state"]
    assert state["baseline_done"] is True
    assert state["baselines"] == {str(first): True}
    assert str(old_first) in state["processed"]

    # 修改配置新增第二个监控目录并结合已有状态重新初始化
    second = tmp_path / "second"
    old_second = second / "existing.mkv"
    write_file(old_second, b"old2", mtime=5000)
    plugin.init_plugin(
        {
            "enabled": True,
            "monitor_mappings": f"{first} => /第一\n{second} => /第二",
            "delay_minutes": 1,
            "stable_seconds": 0,
            "scan_interval_minutes": 1,
            "keep_structure": True,
            "delete_after_upload": False,
            "upload_existing": False,
        }
    )
    plugin._scan_once(10100)
    state = store["state"]
    assert state["baselines"] == {str(first): True, str(second): True}
    assert str(old_second) in state["processed"]
    assert not fake.uploaded

    new_second = second / "new.mkv"
    write_file(new_second, b"new", mtime=10110)
    plugin._scan_once(10200)
    plugin._scan_once(10210)
    assert store["state"]["pending"][str(new_second)]["due_at"] == 10270
    plugin._scan_once(10270)
    assert len(fake.uploaded) == 1
    assert fake.uploaded[0]["name"] == "new.mkv"
    assert fake.uploaded[0]["dir"] == "/第二/"


def test_invalid_mapping_does_not_block_other_directories(plugin_factory, tmp_path):
    """某个监控目录不存在时不影响其它有效目录的上传，并记录对应错误。"""
    good = tmp_path / "good"
    good_file = good / "ok.mkv"
    write_file(good_file, b"ok", mtime=1000)
    missing = tmp_path / "missing"
    fake = FakeU115()
    plugin, store = plugin_factory(
        fake,
        monitor_mappings=f"{missing} => /缺失\n{good} => /正常",
        delay_minutes=1,
        stable_seconds=0,
        upload_existing=True,
    )

    plugin._scan_once(2000)
    plugin._scan_once(2100)
    plugin._scan_once(2160)

    assert len(fake.uploaded) == 1
    assert fake.uploaded[0]["name"] == "ok.mkv"
    assert fake.uploaded[0]["dir"] == "/正常/"
    assert "不存在" in store["state"]["last_error"]


def test_onlyonce_switch_triggers_immediate_scan_and_resets(plugin_factory, monkeypatch, tmp_path):
    """「立即扫描一次」开关保存后触发即时扫描，并自动写回配置关闭开关。"""
    scheduled = []
    persisted = {}

    monkeypatch.setattr(
        mod.DelayedUpload115,
        "_schedule_once_scan",
        lambda self: scheduled.append(True),
    )
    monkeypatch.setattr(
        mod.DelayedUpload115,
        "update_config",
        lambda self, config, plugin_id=None: persisted.update(config) or True,
        raising=False,
    )

    plugin, _ = plugin_factory(FakeU115(), onlyonce=True)

    assert scheduled == [True]
    assert plugin._onlyonce is False
    assert persisted["onlyonce"] is False
    assert persisted["monitor_mappings"] == f"{tmp_path} => /待整理"
    assert persisted["delay_minutes"] == 10


def test_onlyonce_scan_runs_even_when_plugin_disabled(plugin_factory, monkeypatch, tmp_path):
    """插件未启用时，立即扫描入口仍能执行一轮扫描；普通定时入口则保持跳过。"""
    monkeypatch.setattr(mod.DelayedUpload115, "_schedule_once_scan", lambda self: None)
    monkeypatch.setattr(
        mod.DelayedUpload115,
        "update_config",
        lambda self, config, plugin_id=None: True,
        raising=False,
    )
    target = tmp_path / "new.mkv"
    write_file(target, b"new", mtime=1000)
    plugin, store = plugin_factory(
        FakeU115(),
        enabled=False,
        onlyonce=True,
        delay_minutes=1,
        stable_seconds=0,
        upload_existing=True,
    )

    assert plugin.get_state() is False
    plugin._scan_tick()
    assert "state" not in store

    plugin._run_once_scan()
    assert store["state"]["baseline_done"] is True
    assert str(target) in store["state"]["watching"]


def test_onlyonce_flag_defaults_off_in_form_defaults(plugin_factory):
    """未开启立即扫描时，表单默认值中的 onlyonce 为关闭状态。"""
    plugin, _ = plugin_factory(FakeU115())
    _, defaults = plugin.get_form()
    assert defaults["onlyonce"] is False


def test_notification_only_sent_when_scan_has_changes(plugin_factory, tmp_path):
    """扫描产生上传成功时推送一次富文本通知；没有上传结果变化的扫描不推送。"""
    target = tmp_path / "a.mkv"
    write_file(target, b"a", mtime=1000)
    fake = FakeU115()
    plugin, _ = plugin_factory(
        fake, delay_minutes=1, stable_seconds=0, upload_existing=True, notify=True
    )
    sent = []
    plugin.post_message = lambda **kwargs: sent.append(kwargs)

    plugin._scan_once(2000)  # 首次发现，进入观察，无上传结果
    assert sent == []
    plugin._scan_once(2100)  # 进入待上传队列，尚无上传结果
    assert sent == []
    plugin._scan_once(2160)  # 到期并上传成功
    assert len(sent) == 1

    payload = sent[0]
    assert payload["mtype"] == mod.MessageType.Plugin
    assert payload["title"] == mod._NOTICE_TITLE
    assert payload["notice_type"] == mod._NOTICE_TYPE
    content = payload["rich_content"]
    assert content.title == mod._NOTICE_TITLE
    fields = {item.label: item.value for item in content.fields}
    assert fields["上传成功"] == "1"
    assert fields["上传失败"] == "0"
    assert fields["当前待上传"] == "0"
    texts = [block.text or "" for block in content.blocks]
    assert any("已上传至 /待整理/a.mkv" in text for text in texts)
    assert payload["template_vars"]["uploaded"] == 1
    assert payload["template_vars"]["failed"] == 0
    assert payload["template_vars"]["events"][0]["name"] == "a.mkv"
    assert "a.mkv" in payload["text"]
    json.dumps(payload["template_vars"])

    # 后续扫描没有任何变化，不再推送
    plugin._scan_once(3000)
    plugin._scan_once(5000)
    assert len(sent) == 1


def test_failure_notification_reports_retry_and_final(plugin_factory, tmp_path):
    """上传失败每次重试都推送，关闭富文本时不带 rich_content 仅支持纯文本模板变量。"""
    target = tmp_path / "b.mkv"
    write_file(target, b"b", mtime=1000)
    fake = FakeU115(upload_exception=RuntimeError("network down"))
    plugin, store = plugin_factory(
        fake,
        delay_minutes=1,
        stable_seconds=0,
        upload_existing=True,
        notify=True,
        rich_notify=False,
    )
    sent = []
    plugin.post_message = lambda **kwargs: sent.append(kwargs)

    plugin._scan_once(2000)
    plugin._scan_once(2100)
    plugin._scan_once(2160)  # 第 1 次失败，10 分钟后重试
    assert len(sent) == 1
    first = sent[0]
    assert "rich_content" not in first
    assert first["notice_type"] == mod._NOTICE_TYPE
    assert "第 1 次失败，10 分钟后重试" in first["text"]
    assert first["template_vars"]["failed"] == 1

    plugin._scan_once(2760)  # 第 2 次失败，30 分钟后重试
    plugin._scan_once(4560)  # 第 3 次失败，1 小时后重试
    plugin._scan_once(8160)  # 第 4 次失败，达到上限
    assert len(sent) == 4
    assert "30 分钟后重试" in sent[1]["text"]
    assert "1 小时后重试" in sent[2]["text"]
    assert "已达重试上限（共尝试 4 次）" in sent[3]["text"]
    assert str(target) in store["state"]["failed"]

    # 已进入失败列表，后续扫描不再重复通知
    plugin._scan_once(20000)
    assert len(sent) == 4


def test_skipped_upload_sends_notification(plugin_factory, tmp_path):
    """目标已存在同名文件被跳过时也视为扫描变化并推送通知。"""
    target = tmp_path / "c.mkv"
    write_file(target, b"c", mtime=1000)
    fake = FakeU115(existing={"/待整理/c.mkv"})
    plugin, _ = plugin_factory(
        fake, delay_minutes=1, stable_seconds=0, upload_existing=True, notify=True
    )
    sent = []
    plugin.post_message = lambda **kwargs: sent.append(kwargs)

    plugin._scan_once(2000)
    plugin._scan_once(2100)
    plugin._scan_once(2160)
    assert len(sent) == 1
    payload = sent[0]
    assert payload["template_vars"]["skipped"] == 1
    assert "已存在" in payload["text"]
    assert not fake.uploaded


def test_get_notification_types_declares_scan_result(plugin_factory):
    """插件声明通知类型及预览样本，供通知模板设置页列出和试发。"""
    plugin, _ = plugin_factory(FakeU115())
    notice_types = plugin.get_notification_types()
    assert len(notice_types) == 1
    item = notice_types[0]
    assert item.type == mod._NOTICE_TYPE
    assert item.name == "上传结果通知"
    assert item.description
    assert item.sample is not None
    assert item.sample.title == mod._NOTICE_TITLE
    assert item.sample.content is not None
    assert item.sample.content.title == mod._NOTICE_TITLE
    assert item.sample.variables["uploaded"] == 1
    assert item.sample.variables["failed"] == 1
    assert "示例电影.mkv" in item.sample.text
