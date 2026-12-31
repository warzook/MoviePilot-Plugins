"""
115 延迟上传插件核心逻辑单元测试。

不依赖 MoviePilot 运行时数据库：通过 __new__ 构造插件实例并注入内存版
get_data/save_data，115 存储替换为 Fake 客户端。
"""

from __future__ import annotations

import copy
import hashlib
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
    created = []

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
        # 默认同步等待本轮上传完成，保证既有断言顺序稳定；并发与异步用例单独关闭
        plugin._sync_uploads = True
        created.append(plugin)
        return plugin, store

    yield _make
    for plugin in created:
        executor = getattr(plugin, "_upload_executor", None)
        if executor is not None:
            executor.shutdown(wait=False)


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
    assert isinstance(state["history"][-1]["elapsed"], float)
    assert state["history"][-1]["elapsed"] >= 0
    assert state["history"][-1]["size"] == new.stat().st_size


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
    """上传失败按 30 分钟/1.5 小时/3 小时/6 小时/12 小时退避重试，5 次重试后记录到失败列表且不再自动重试。"""
    target = tmp_path / "b.mkv"
    write_file(target, b"bbb", mtime=1000)
    fake = FakeU115(upload_results=[None, None, None, None, None, None])
    plugin, store = plugin_factory(
        fake, delay_minutes=1, stable_seconds=0, upload_existing=True
    )

    plugin._scan_once(2000)  # 观察
    plugin._scan_once(2100)  # 待上传，到期 2160
    assert store["state"]["pending"][str(target)]["due_at"] == 2160

    plugin._scan_once(2160)  # 第 1 次失败 → 30 分钟后第 1 次重试
    item = store["state"]["pending"][str(target)]
    assert item["attempts"] == 1
    assert item["due_at"] == 2160 + 1800
    assert item["last_failed_at"] == 2160

    plugin._scan_once(3960)  # 第 2 次失败 → 1.5 小时后第 2 次重试
    item = store["state"]["pending"][str(target)]
    assert item["attempts"] == 2
    assert item["due_at"] == 3960 + 5400

    plugin._scan_once(9360)  # 第 3 次失败 → 3 小时后第 3 次重试
    item = store["state"]["pending"][str(target)]
    assert item["attempts"] == 3
    assert item["due_at"] == 9360 + 10800

    plugin._scan_once(20160)  # 第 4 次失败 → 6 小时后第 4 次重试
    item = store["state"]["pending"][str(target)]
    assert item["attempts"] == 4
    assert item["due_at"] == 20160 + 21600

    plugin._scan_once(41760)  # 第 5 次失败 → 12 小时后第 5 次重试
    item = store["state"]["pending"][str(target)]
    assert item["attempts"] == 5
    assert item["due_at"] == 41760 + 43200

    plugin._scan_once(84960)  # 第 6 次失败 → 超过 5 次重试上限，放弃
    state = store["state"]
    assert str(target) not in state["pending"]
    assert str(target) in state["failed"]
    assert state["failed"][str(target)]["kind"] == "failed"
    assert str(target) in state["processed"]
    assert len(fake.uploaded) == 6

    # 之后不再重试
    plugin._scan_once(90000)
    assert len(fake.uploaded) == 6

    assert mod._RETRY_DELAYS_SECONDS == (1800, 5400, 10800, 21600, 43200)
    assert mod._MAX_RETRIES == 5
    assert mod._format_wait(600) == "10 分钟"
    assert mod._format_wait(1800) == "30 分钟"
    assert mod._format_wait(5400) == "1 小时 30 分钟"
    assert mod._format_wait(10800) == "3 小时"
    assert mod._format_wait(21600) == "6 小时"
    assert mod._format_wait(43200) == "12 小时"
    assert mod._format_wait(297 * 60) == "4 小时 57 分钟"
    assert mod._format_wait(4 * 3600) == "4 小时"
    assert mod._format_wait(120) == "2 分钟"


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
    assert state["failed"][str(target)]["kind"] == "uncertain"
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


def test_sidebar_nav_registration_and_toggle(plugin_factory, tmp_path):
    """启用且开启配置时注册主界面侧栏入口，可单独关闭入口或随插件停用隐藏。"""
    plugin, _ = plugin_factory(FakeU115(), show_sidebar_nav=True)
    assert plugin.get_sidebar_nav() == [
        {
            "nav_key": "main",
            "title": "115延迟上传",
            "icon": "mdi-cloud-upload-outline",
            "section": "organize",
            "permission": "manage",
            "order": 46,
        }
    ]

    plugin.init_plugin(
        {
            "enabled": True,
            "monitor_dir": str(tmp_path),
            "target_folder": "/待整理",
            "show_sidebar_nav": False,
        }
    )
    assert plugin.get_sidebar_nav() == []
    rows = {row["label"]: row["value"] for row in plugin.api_state()["data"]["config_rows"]}
    assert rows["显示侧栏入口"] == "否"

    plugin.init_plugin(
        {
            "enabled": False,
            "monitor_dir": str(tmp_path),
            "target_folder": "/待整理",
            "show_sidebar_nav": True,
        }
    )
    assert plugin.get_sidebar_nav() == []

    plugin.init_plugin(
        {
            "enabled": True,
            "monitor_dir": str(tmp_path),
            "target_folder": "/待整理",
            "show_sidebar_nav": True,
        }
    )
    assert len(plugin.get_sidebar_nav()) == 1
    rows = {row["label"]: row["value"] for row in plugin.api_state()["data"]["config_rows"]}
    assert rows["显示侧栏入口"] == "是"


def test_dashboard_hook_declares_overview_widget(plugin_factory):
    """首页小组件：启用且开关开启时声明元信息，返回 Vue 模式三元组（elements=None）。"""
    plugin, _ = plugin_factory(FakeU115(), show_dashboard=True)
    assert plugin.get_dashboard_meta() == [{"key": "overview", "name": "115延迟上传 · 概览"}]
    cols, attrs, elements = plugin.get_dashboard("overview")
    assert cols == {"cols": 12, "sm": 8, "md": 6}
    assert attrs["title"] == "115延迟上传 · 概览"
    assert attrs["refresh"] == 30
    assert "1 个目录映射" in attrs["subtitle"]
    assert "10 分钟" in attrs["subtitle"]
    assert elements is None
    assert plugin.get_dashboard("other") is None


def test_dashboard_hook_respects_enabled_and_toggle(plugin_factory, tmp_path):
    """插件未启用或关闭首页小组件开关时不声明、不返回小组件。"""
    plugin, _ = plugin_factory(FakeU115(), show_dashboard=False)
    assert plugin.get_dashboard_meta() is None
    assert plugin.get_dashboard("overview") is None
    plugin.init_plugin(
        {
            "enabled": False,
            "monitor_dir": str(tmp_path),
            "target_folder": "/待整理",
            "show_dashboard": True,
        }
    )
    assert plugin.get_dashboard_meta() is None
    assert plugin.get_dashboard() is None


def test_dashboard_config_toggle_defaults(plugin_factory, tmp_path):
    """首页小组件开关默认开启，可显式关闭并写入配置摘要。"""
    plugin, _ = plugin_factory(FakeU115())
    assert plugin._show_dashboard is True
    plugin.init_plugin(
        {
            "enabled": True,
            "monitor_dir": str(tmp_path),
            "target_folder": "/待整理",
            "show_dashboard": False,
        }
    )
    assert plugin._show_dashboard is False
    rows = {row["label"]: row["value"] for row in plugin.api_state()["data"]["config_rows"]}
    assert rows["显示首页小组件"] == "否"
    assert plugin.get_form()[1]["show_dashboard"] is True


def test_service_registration_and_vue_mode(plugin_factory, tmp_path):
    """启用时注册 interval 扫描服务；Vue 模式下表单/详情页返回空壳并暴露状态接口。"""
    fake = FakeU115()
    plugin, _ = plugin_factory(fake, scan_interval_minutes=3)
    services = plugin.get_service()
    assert services and services[0]["trigger"] == "interval"
    assert services[0]["kwargs"] == {"minutes": 3}

    assert plugin.get_render_mode() == ("vue", "dist/assets")
    form, defaults = plugin.get_form()
    assert form is None
    assert defaults["delay_minutes"] == 30
    # 旧版单目录配置会预填为新版目录映射默认值
    assert defaults["monitor_mappings"] == f"{tmp_path} => /待整理"
    assert plugin.get_page() is None

    paths = {route["path"] for route in plugin.get_api()}
    assert paths == {"/state", "/scan_now"}

    dist_entry = PLUGIN_FILE.parent / "dist" / "assets" / "remoteEntry.js"
    assert dist_entry.is_file()

    plugin.init_plugin({"enabled": False})
    assert plugin.get_service() == []
    snapshot = plugin.api_state()
    assert snapshot["success"] is True
    assert snapshot["data"]["status"] == "disabled"
    assert snapshot["data"]["status_label"] == "已停用"


def test_format_elapsed_thresholds():
    """上传耗时格式化：不足 1 秒单独提示，其余复用时长格式。"""
    assert mod._format_elapsed(0) == "不足 1 秒"
    assert mod._format_elapsed(0.6) == "不足 1 秒"
    assert mod._format_elapsed(-3) == "不足 1 秒"
    assert mod._format_elapsed("1.2") == "1 秒"
    assert mod._format_elapsed(125) == "2 分 5 秒"
    assert mod._format_elapsed(3700) == "1 小时 1 分"
    assert mod._format_elapsed("bad") == ""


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
    plugin.save_data("state", state)
    data = plugin.api_state()["data"]
    assert len(data["history"]) == mod._HISTORY_LIMIT
    assert data["history_total"] == mod._HISTORY_LIMIT
    assert data["history"][0]["key"] == "history:109:/x"
    assert data["history"][-1]["key"] == "history:10:/x"


def test_history_limit_configurable(plugin_factory, tmp_path):
    """历史记录保留条数可通过配置指定，并按新上限裁剪、反映到状态接口。"""
    plugin, _ = plugin_factory(FakeU115(), history_limit=20)
    state = plugin._state
    for index in range(25):
        plugin._record_history(
            state,
            {"time": index, "path": "/x", "name": "x", "action": "uploaded", "message": ""},
        )
    assert len(state["history"]) == 20
    assert state["history"][0]["time"] == 5
    plugin.save_data("state", state)
    data = plugin.api_state()["data"]
    assert data["history_limit"] == 20
    assert len(data["history"]) == 20
    assert data["history_total"] == 20
    config_rows = {row["label"]: row["value"] for row in data["config_rows"]}
    assert config_rows["历史记录上限"] == "20 条"


def test_history_limit_defaults_and_bounds(plugin_factory):
    """历史记录上限默认 100 条，越界值按 10~1000 收敛。"""
    default_plugin, _ = plugin_factory(FakeU115())
    assert default_plugin._history_limit == mod._HISTORY_LIMIT == 100
    assert default_plugin.get_form()[1]["history_limit"] == 100

    low_plugin, _ = plugin_factory(FakeU115(), history_limit=1)
    assert low_plugin._history_limit == mod._MIN_HISTORY_LIMIT == 10

    high_plugin, _ = plugin_factory(FakeU115(), history_limit=9999)
    assert high_plugin._history_limit == mod._MAX_HISTORY_LIMIT == 1000

    bad_plugin, _ = plugin_factory(FakeU115(), history_limit="abc")
    assert bad_plugin._history_limit == 100


def test_history_trimmed_on_init(plugin_factory, tmp_path):
    """降低历史记录上限后重新初始化，已保存的超额历史会立即裁剪。"""
    plugin, store = plugin_factory(FakeU115(), history_limit=10)
    entries = [
        {"time": index, "path": "/x", "name": "x", "action": "uploaded", "message": ""}
        for index in range(30)
    ]
    plugin.save_data("state", {"monitor_dir": str(tmp_path), "history": entries})
    plugin.init_plugin(
        {
            "enabled": True,
            "monitor_dir": str(tmp_path),
            "target_folder": "/待整理",
            "history_limit": 12,
        }
    )
    assert len(plugin._state["history"]) == 12
    assert plugin._state["history"][0]["time"] == 18
    assert len(store["state"]["history"]) == 12


def test_history_items_include_size_and_elapsed(plugin_factory, tmp_path):
    """历史记录接口返回格式化后的文件大小与耗时（旧记录缺少 size 时回退本地文件大小）。"""
    plugin, _ = plugin_factory(FakeU115())
    now = time.time()
    file_a = tmp_path / "a.mkv"
    file_a.write_bytes(b"a" * 2048)
    file_b = tmp_path / "b.mkv"
    file_b.write_bytes(b"b" * 1024)
    state = plugin._state
    plugin._record_history(
        state,
        {
            "time": now,
            "path": str(file_a),
            "name": "a.mkv",
            "action": "uploaded",
            "message": "/a.mkv",
            "elapsed": 12.4,
            "size": 2048,
        },
    )
    plugin._record_history(
        state,
        {
            "time": now,
            "path": str(file_b),
            "name": "b.mkv",
            "action": "failed",
            "message": "boom",
            "elapsed": 0.4,
        },
    )
    plugin.save_data("state", state)
    items = plugin.api_state()["data"]["history"]
    # 历史记录按时间倒序返回：最新一条是 b.mkv
    assert items[0]["name"] == "b.mkv"
    assert items[0]["size"] == "1.0 KB"
    assert items[0]["elapsed"] == "不足 1 秒"
    assert items[0]["action_tone"] == "error"
    assert items[1]["name"] == "a.mkv"
    assert items[1]["size"] == "2.0 KB"
    assert items[1]["elapsed"] == "12 秒"
    assert items[1]["action_tone"] == "success"


def test_queue_parent_matches_upload_destination(plugin_factory, tmp_path):
    """队列/失败列表展示的上传目录与上传卡片目标一致（目标文件夹 + 相对子目录，受保持目录结构控制）。"""
    plugin, _ = plugin_factory(FakeU115())
    nested = tmp_path / "Category" / "剧名（2024）" / "Season 1" / "ep.mkv"
    rel = "Category/剧名（2024）/Season 1"
    assert plugin._upload_dest_parent(nested, str(tmp_path), rel) == (
        f"/待整理/{rel}"
    )
    assert plugin._upload_dest_parent(nested, str(tmp_path)) == f"/待整理/{rel}"

    flat_plugin, _ = plugin_factory(FakeU115(), keep_structure=False)
    assert flat_plugin._upload_dest_parent(nested, str(tmp_path), rel) == "/待整理"


def test_config_defaults_cover_all_fields(plugin_factory, tmp_path):
    """Vue 配置页依赖 get_form 返回完整默认配置，覆盖所有配置项。"""
    plugin, _ = plugin_factory(FakeU115())
    form, defaults = plugin.get_form()
    assert form is None
    assert set(defaults) == {
        "enabled",
        "monitor_mappings",
        "delay_minutes",
        "stable_seconds",
        "scan_interval_minutes",
        "qps_limit",
        "keep_structure",
        "delete_after_upload",
        "upload_existing",
        "rapid_only",
        "notify",
        "rich_notify",
        "show_sidebar_nav",
        "show_dashboard",
        "history_limit",
        "onlyonce",
    }
    assert defaults["enabled"] is False
    assert defaults["delay_minutes"] == 30
    assert defaults["stable_seconds"] == 30
    assert defaults["scan_interval_minutes"] == 1
    assert defaults["qps_limit"] == 1
    assert defaults["keep_structure"] is True
    assert defaults["delete_after_upload"] is False
    assert defaults["upload_existing"] is False
    assert defaults["rapid_only"] is False
    assert defaults["notify"] is False
    assert defaults["rich_notify"] is True
    assert defaults["show_sidebar_nav"] is True
    assert defaults["show_dashboard"] is True
    assert defaults["history_limit"] == 100
    assert defaults["onlyonce"] is False


def test_history_size_falls_back_for_legacy_entries(plugin_factory, tmp_path):
    """旧历史记录缺少 size 时从 processed 指纹或本地文件补齐今日成功大小。"""
    plugin, _ = plugin_factory(FakeU115())
    now = time.time()
    existing = tmp_path / "exists.mkv"
    existing.write_bytes(b"x" * 2048)
    gone = tmp_path / "gone.mkv"
    plugin.save_data(
        "state",
        {
            "monitor_dir": str(tmp_path),
            "baseline_done": True,
            "watching": {},
            "pending": {},
            "failed": {},
            "processed": {str(gone): "4096:1.000"},
            "history": [
                {
                    "time": now,
                    "path": str(existing),
                    "name": "exists.mkv",
                    "action": "uploaded",
                    "message": "/exists.mkv",
                },
                {
                    "time": now,
                    "path": str(gone),
                    "name": "gone.mkv",
                    "action": "uploaded",
                    "message": "/gone.mkv",
                },
            ],
            "last_scan": now,
            "last_error": "",
            "current": None,
        },
    )
    metrics = plugin.api_state()["data"]["metrics"]
    assert metrics["today_uploaded"] == 2
    assert metrics["today_uploaded_size"] == "6.0 KB"


def test_watching_queue_delay_uses_hours_and_minutes(plugin_factory, tmp_path):
    """观察中队列项的「稳定后延迟」与其它等待文案一致，按小时分钟显示。"""
    plugin, _ = plugin_factory(FakeU115())
    plugin._delay_minutes = 360
    now = time.time()
    watch_file = tmp_path / "watch.mkv"
    watch_file.write_bytes(b"w" * 1024)
    plugin.save_data(
        "state",
        {
            "monitor_dir": str(tmp_path),
            "baseline_done": True,
            "watching": {
                str(watch_file): {
                    "size": 1024,
                    "mtime": watch_file.stat().st_mtime,
                    "first_seen": now,
                    "root": str(tmp_path),
                }
            },
            "pending": {},
            "failed": {},
            "processed": {},
            "history": [],
            "last_scan": now,
            "last_error": "",
            "current": None,
        },
    )
    queue = plugin.api_state()["data"]["queue"]
    assert queue[0]["due"] == "稳定后延迟 6 小时"


def test_backfill_history_sizes_from_remote(plugin_factory, tmp_path):
    """旧历史记录缺少大小时，通过 115 远端路径查询补齐并写回状态。"""
    class SizedItem:
        def __init__(self, size):
            self.size = size

    class SizeFakeU115(FakeU115):
        def __init__(self, sizes):
            super().__init__()
            self.sizes = sizes
            self.lookup = []

        def get_item(self, path: Path):
            self.lookup.append(str(path))
            size = self.sizes.get(str(path))
            return SizedItem(size) if size is not None else None

    fake = SizeFakeU115({"/待整理/a.mkv": 2048, "/待整理/b.mkv": 1024})
    plugin, _ = plugin_factory(fake)
    now = time.time()
    state = plugin._state
    state["history"] = [
        {
            "time": now,
            "path": str(tmp_path / "a.mkv"),
            "name": "a.mkv",
            "action": "uploaded",
            "message": "/待整理/a.mkv",
        },
        {
            "time": now,
            "path": str(tmp_path / "b.mkv"),
            "name": "b.mkv",
            "action": "uploaded",
            "message": "/待整理/b.mkv",
        },
        {
            "time": now,
            "path": str(tmp_path / "c.mkv"),
            "name": "c.mkv",
            "action": "uploaded",
            "message": "/待整理/c.mkv",
        },
    ]
    plugin.save_data("state", state)

    assert plugin._backfill_history_sizes(now) == 2
    assert [entry.get("size") for entry in plugin._state["history"]] == [2048, 1024, 0]
    metrics = plugin.api_state()["data"]["metrics"]
    assert metrics["today_uploaded"] == 3
    assert metrics["today_uploaded_size"] == "3.0 KB"

    # 已尝试过的记录不再重复查询 115
    fake.lookup.clear()
    assert plugin._backfill_history_sizes(now) == 0
    assert fake.lookup == []


def test_state_api_payload_for_page(plugin_factory, monkeypatch, tmp_path):
    """状态接口输出指标、队列、失败、历史、当前上传与配置摘要供 Vue 页面直接渲染。"""
    plugin, _ = plugin_factory(FakeU115())
    monkeypatch.setattr(mod, "_read_upload_progress", lambda path: None)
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
                "time": now - 100000,
                "path": str(monitor / "old.mkv"),
                "name": "old.mkv",
                "action": "failed",
                "message": "old failure",
            },
            {
                "time": now,
                "path": str(monitor / "ok.mkv"),
                "name": "ok.mkv",
                "action": "uploaded",
                "message": "/待整理/ok.mkv",
                "elapsed": 75.4,
                "size": 3072,
            },
        ],
        "last_scan": now,
        "last_error": "",
        "current": {
            "path": str(monitor / "big.mkv"),
            "name": "big.mkv",
            "started": now - 125,
            "size": 343 * 1024 * 1024,
        },
    }
    plugin.save_data("state", state)
    payload = plugin.api_state()
    assert payload["success"] is True
    data = payload["data"]

    assert data["status"] == "monitoring"
    assert data["status_label"] == "监控中"
    assert data["status_tone"] == "success"
    assert data["baseline_done"] is True
    assert data["metrics"] == {
        "today_uploaded": 1,
        "today_uploaded_size": "3.0 KB",
        "pending": 2,
        "pending_size": "6.0 KB",
        "pending_note": "最早约 1 分钟后",
        "watching": 1,
        "watching_size": "1.0 KB",
        "failed": 2,
        "failed_size": "4.0 KB",
    }
    assert data["settings"] == {
        "delay_minutes": 10,
        "stable_seconds": 30,
        "scan_interval_minutes": 1,
        "rapid_only": False,
        "qps_limit": 1,
    }

    # 队列按到期时间排序：重试中的 b.mkv 在前，延迟等待的 a.mkv 随后，观察中的 watch.mkv 最后
    queue = data["queue"]
    assert [item["name"] for item in queue] == ["b.mkv", "a.mkv", "watch.mkv"]
    assert queue[0]["parent"] == "/待整理/sub"
    assert queue[0]["status_label"] == "重试中"
    assert queue[0]["status_tone"] == "warning"
    assert queue[0]["retry"] == f"1/{mod._MAX_RETRIES}"
    assert "115 上传返回空结果" in queue[0]["note"]
    assert queue[1]["parent"] == "/待整理"
    assert queue[1]["status_label"] == "延迟等待"
    assert queue[1]["status_tone"] == "info"
    assert queue[1]["retry"] == "—"
    assert queue[2]["parent"] == "/待整理/sub"
    assert queue[2]["status_label"] == "等待稳定"
    assert queue[2]["status_tone"] == "warning"
    assert "10 分钟" in queue[2]["due"]
    assert queue[1]["size"] == "2.0 KB"

    # 失败标签页同时列出重试中的失败与最终失败：重试中在前
    failed_files = data["failed_files"]
    assert [item["name"] for item in failed_files] == ["b.mkv", "c.mkv"]
    assert failed_files[0]["status_label"] == f"重试中 1/{mod._MAX_RETRIES}"
    assert failed_files[0]["status_tone"] == "warning"
    assert failed_files[0]["message"] == "115 上传返回空结果"
    assert "重试" in failed_files[0]["retry_text"]
    assert failed_files[0]["parent"] == "/待整理/sub"
    assert failed_files[1]["parent"] == "/待整理/sub"
    assert failed_files[1]["status_label"] == "上传失败"
    assert failed_files[1]["status_tone"] == "error"
    assert failed_files[1]["message"] == "上传结果不确定，请人工核对"
    assert failed_files[1]["retry_text"] == ""

    history = data["history"]
    assert [item["action_label"] for item in history] == ["上传成功", "上传失败"]
    assert [item["action_tone"] for item in history] == ["success", "error"]
    assert history[0]["name"] == "ok.mkv"
    assert history[0]["elapsed"] == "1 分 15 秒"
    assert history[1]["message"] == "old failure"
    # 旧记录没有耗时字段时返回空串，由前端隐藏
    assert history[1]["elapsed"] == ""
    assert data["history_total"] == 2
    assert data["history_limit"] == mod._HISTORY_LIMIT

    current = data["current"]
    assert current["name"] == "big.mkv"
    assert current["dest"] == "/待整理/big.mkv"
    assert current["elapsed"] == "2 分 5 秒"
    assert current["size_text"] == "343.0 MB"
    # 尚未收到分片上传进度 -> 处于校验阶段
    assert current["phase"] == "checking"
    assert current["phase_label"] == "校验中"
    assert current["phase_tone"] == "warning"
    assert current["phase_note"] == "正在计算校验值 / 秒传校验"
    assert current["percent"] is None
    assert current["percent_text"] == ""
    assert current["uploaded_text"] == ""
    assert current["speed_text"] == ""

    labels = [row["label"] for row in data["config_rows"]]
    assert labels[:2] == ["监控目录", "115 目标文件夹"]
    assert "延迟上传" in labels and len(labels) == 15
    assert "仅秒传模式" in labels
    assert "接口限速" in labels
    assert "显示侧栏入口" in labels
    assert "显示首页小组件" in labels
    assert "历史记录上限" in labels


def test_upload_starts_check_progress_before_preparation(
    plugin_factory, monkeypatch, tmp_path
):
    """上传任务登记后立即开始校验进度，准备目录与查询期间卡片也能显示百分比。"""
    plugin, _ = plugin_factory(FakeU115())
    target = tmp_path / "movie.mkv"
    target.write_bytes(b"data")
    events = []

    class RecordingHelper:
        def start(self):
            events.append("start")

        def update(self, value=None, text=None, data=None):
            events.append(("update", value, text))

    def fake_start(path):
        events.append("check_start")
        return RecordingHelper()

    monkeypatch.setattr(mod, "_start_check_progress", fake_start)
    monkeypatch.setattr(
        mod, "_reset_upload_progress", lambda path: events.append("reset")
    )

    def fake_upload(local_path, rel_parent, target_folder):
        events.append("upload_to_115")
        return "uploaded", "/待整理/movie.mkv"

    monkeypatch.setattr(plugin, "_upload_to_115", fake_upload)
    item = {
        "size": 4,
        "mtime": target.stat().st_mtime,
        "root": str(tmp_path),
        "rel_parent": "",
    }
    result = plugin._perform_upload(str(target), item)
    assert result["status"] == "uploaded"
    assert events[0] == "check_start"
    assert events[-1] == "upload_to_115"
    assert "reset" not in events


def test_upload_activity_phases_and_speed(plugin_factory, monkeypatch, tmp_path):
    """上传活动信息区分校验/上传/收尾校验，上传中按进度差值计算速度。"""
    plugin, _ = plugin_factory(FakeU115())
    path = str(tmp_path / "big.mkv")
    size = 400 * 1024 * 1024

    # 校验阶段（无进度快照）
    monkeypatch.setattr(mod, "_read_upload_progress", lambda p: None)
    info = plugin._upload_activity(path, size, 1000.0)
    assert info["phase"] == "checking"
    assert info["percent"] is None
    assert info["speed_text"] == ""

    # 校验阶段带进度快照：仍属于「校验中」，展示校验百分比与已处理大小
    monkeypatch.setattr(
        mod,
        "_read_upload_progress",
        lambda p: {"enable": True, "value": 42.0, "text": "校验 42%"},
    )
    info = plugin._upload_activity(path, size, 1000.0)
    assert info["phase"] == "checking"
    assert info["phase_label"] == "校验中"
    assert info["phase_tone"] == "warning"
    assert info["percent"] == 42.0
    assert info["percent_text"] == "42%"
    assert info["uploaded_text"] == "168.0 MB / 400.0 MB"
    assert info["speed_text"] == ""

    # 上传阶段：首次采样仅记录基准，不显示速度
    monkeypatch.setattr(
        mod, "_read_upload_progress", lambda p: {"enable": True, "value": 10.0}
    )
    info = plugin._upload_activity(path, size, 1000.0)
    assert info["phase"] == "uploading"
    assert info["phase_label"] == "正在上传"
    assert info["phase_tone"] == "info"
    assert info["percent"] == 10.0
    assert info["percent_text"] == "10%"
    assert info["uploaded_text"] == "40.0 MB / 400.0 MB"
    assert info["speed_text"] == ""

    # 进度推进 10% -> 20%，间隔 10 秒：40 MB / 10 秒 = 4.0 MB/s
    monkeypatch.setattr(
        mod, "_read_upload_progress", lambda p: {"enable": True, "value": 20.0}
    )
    info = plugin._upload_activity(path, size, 1010.0)
    assert info["percent_text"] == "20%"
    assert info["uploaded_text"] == "80.0 MB / 400.0 MB"
    assert info["speed_text"] == "4.0 MB/s"

    # 进度未变化时保留上一次速度
    info = plugin._upload_activity(path, size, 1015.0)
    assert info["speed_text"] == "4.0 MB/s"

    # 分片上传完成，进入 115 校验/收尾阶段
    monkeypatch.setattr(
        mod, "_read_upload_progress", lambda p: {"enable": False, "value": 100}
    )
    info = plugin._upload_activity(path, size, 1100.0)
    assert info["phase"] == "verifying"
    assert info["phase_label"] == "校验中"
    assert info["phase_note"] == "上传完成，等待 115 校验确认"
    assert info["percent"] == 100.0
    assert info["uploaded_text"] == "400.0 MB / 400.0 MB"
    assert info["speed_text"] == ""

    # 新文件上传时速度采样重置
    monkeypatch.setattr(
        mod, "_read_upload_progress", lambda p: {"enable": True, "value": 5.0}
    )
    other = str(tmp_path / "next.mkv")
    info = plugin._upload_activity(other, size, 1200.0)
    assert info["percent_text"] == "5%"
    assert info["speed_text"] == ""


def test_state_api_status_variants_and_scan_now(plugin_factory, monkeypatch, tmp_path):
    """状态覆盖等待首次扫描/最近异常，扫描接口按启用状态校验并后台触发。"""
    plugin, _ = plugin_factory(FakeU115())
    # 尚未建立基线 -> 等待首次扫描
    plugin.save_data(
        "state",
        {
            "monitor_dir": str(tmp_path),
            "baseline_done": False,
            "watching": {},
            "pending": {},
            "failed": {},
            "processed": {},
            "history": [],
            "last_scan": 0,
            "last_error": "",
            "current": None,
        },
    )
    data = plugin.api_state()["data"]
    assert data["status"] == "waiting"
    assert data["status_label"] == "等待首次扫描"
    assert data["status_tone"] == "info"
    assert data["metrics"]["today_uploaded"] == 0
    assert data["metrics"]["pending"] == 0
    assert data["metrics"]["pending_size"] == ""
    assert data["metrics"]["pending_note"] == "暂无等待任务"
    assert data["metrics"]["today_uploaded_size"] == ""
    assert data["metrics"]["watching_size"] == ""
    assert data["metrics"]["failed_size"] == ""

    # 有错误信息 -> 最近异常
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
            "last_scan": 0,
            "last_error": "监控目录不存在",
            "current": None,
        },
    )
    data = plugin.api_state()["data"]
    assert data["status"] == "warning"
    assert data["status_label"] == "最近异常"
    assert data["status_tone"] == "warning"
    assert data["last_error"] == "监控目录不存在"

    # 立即扫描：使用定时器在后台执行，不阻塞接口
    captured = {}

    class FakeTimer:
        def __init__(self, interval, func, *args, **kwargs):
            captured["interval"] = interval
            captured["func"] = func
            self.daemon = False

        def start(self):
            captured["started"] = True

    monkeypatch.setattr(mod.threading, "Timer", FakeTimer)
    result = plugin.api_scan_now()
    assert result["success"] is True
    assert captured["started"] is True
    assert captured["interval"] <= 1
    assert captured["func"].__self__ is plugin

    # 未启用时拒绝手动扫描
    plugin.init_plugin({"enabled": False, "monitor_dir": str(tmp_path), "target_folder": "/x"})
    failed = plugin.api_scan_now()
    assert failed["success"] is False
    assert "未启用" in failed["message"]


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

    # 多目录模式下配置摘要逐条列映射
    rows = plugin.api_state()["data"]["config_rows"]
    labels = [row["label"] for row in rows]
    assert "目录映射 1" in labels and "目录映射 2" in labels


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
    assert fields["🟢 今日成功"] == "1"
    assert fields["🔵 待上传"] == "0"
    assert fields["🟠 观察中"] == "0"
    assert fields["🔴 失败"] == "0"
    assert fields["秒传成功"] == "0"
    assert fields["上传成功"] == "1"
    assert fields["上传失败"] == "0"
    assert fields["当前待上传"] == "0"
    assert fields["本轮完成"] == "1"
    assert len(content.fields) == 10
    assert all(not item.full_width for item in content.fields)
    assert len(content.blocks) == 1
    item_block = content.blocks[0]
    assert item_block.title == "✅ 上传成功 · 1"
    assert item_block.collapsed is True
    # 折叠明细中仍按「文件名：说明」展示，正文只展示所在目录
    assert item_block.text == "a.mkv：已上传至 /待整理"
    assert payload["template_vars"]["uploaded"] == 1
    assert payload["template_vars"]["failed"] == 0
    assert payload["template_vars"]["today_uploaded"] == 1
    assert payload["template_vars"]["watching"] == 0
    assert payload["template_vars"]["failed_total"] == 0
    assert payload["template_vars"]["events"][0]["name"] == "a.mkv"
    assert "a.mkv" in payload["text"]
    json.dumps(payload["template_vars"])

    # 后续扫描没有任何变化，不再推送
    plugin._scan_once(3000)
    plugin._scan_once(5000)
    assert len(sent) == 1


def test_failure_notification_reports_retry_and_final(plugin_factory, tmp_path):
    """上传失败每次重试都推送，重试中的失败不计入最终上传失败。"""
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
    plugin._scan_once(2160)  # 第 1 次失败，30 分钟后重试
    assert len(sent) == 1
    first = sent[0]
    assert "rich_content" not in first
    assert first["notice_type"] == mod._NOTICE_TYPE
    assert "第 1 次失败，30 分钟后重试" in first["text"]
    assert first["template_vars"]["failed"] == 0
    assert first["template_vars"]["retrying"] == 1
    assert first["template_vars"]["failed_total"] == 1
    assert first["template_vars"]["today_uploaded"] == 0

    plugin._scan_once(3960)  # 第 2 次失败，1.5 小时后重试
    plugin._scan_once(9360)  # 第 3 次失败，3 小时后重试
    plugin._scan_once(20160)  # 第 4 次失败，6 小时后重试
    plugin._scan_once(41760)  # 第 5 次失败，12 小时后重试
    plugin._scan_once(84960)  # 第 6 次失败，达到上限
    assert len(sent) == 6
    assert "1 小时 30 分钟后重试" in sent[1]["text"]
    assert "3 小时后重试" in sent[2]["text"]
    assert "6 小时后重试" in sent[3]["text"]
    assert "12 小时后重试" in sent[4]["text"]
    assert "已达重试上限（共尝试 6 次）" in sent[5]["text"]
    assert sent[5]["template_vars"]["failed"] == 1
    assert sent[5]["template_vars"]["retrying"] == 0
    assert str(target) in store["state"]["failed"]

    # 已进入失败列表，后续扫描不再重复通知
    plugin._scan_once(90000)
    assert len(sent) == 6


def test_skipped_upload_does_not_notify(plugin_factory, tmp_path):
    """目标已存在同名文件被跳过时只记历史与 processed，不推送通知。"""
    target = tmp_path / "c.mkv"
    write_file(target, b"c", mtime=1000)
    fake = FakeU115(existing={"/待整理/c.mkv"})
    plugin, store = plugin_factory(
        fake, delay_minutes=1, stable_seconds=0, upload_existing=True, notify=True
    )
    sent = []
    plugin.post_message = lambda **kwargs: sent.append(kwargs)

    plugin._scan_once(2000)
    plugin._scan_once(2100)
    plugin._scan_once(2160)
    assert sent == []
    assert not fake.uploaded
    assert str(target) in store["state"]["processed"]
    assert store["state"]["history"][-1]["action"] == "skipped"


def test_batch_due_files_uploaded_in_one_scan(plugin_factory, tmp_path):
    """同一批到期文件在一轮扫描中依次全部上传，并合并推送一条汇总通知。"""
    fake = FakeU115()
    plugin, _ = plugin_factory(
        fake, delay_minutes=1, stable_seconds=0, upload_existing=True, notify=True
    )
    sent = []
    plugin.post_message = lambda **kwargs: sent.append(kwargs)

    for index in range(5):
        write_file(tmp_path / f"ep{index}.mkv", f"data-{index}".encode(), mtime=1000)

    plugin._scan_once(2000)  # 首次发现，进入观察
    plugin._scan_once(2100)  # 进入待上传队列，统一到期时间 2160
    assert sent == []

    plugin._scan_once(2160)  # 到期后同一轮扫描依次上传全部 5 个文件
    assert len(fake.uploaded) == 5
    assert len(sent) == 1

    payload = sent[0]
    assert payload["template_vars"]["uploaded"] == 5
    content = payload["rich_content"]
    fields = {item.label: item.value for item in content.fields}
    assert fields["上传成功"] == "5"
    assert fields["本轮完成"] == "5"
    assert fields["当前待上传"] == "0"
    assert [block.title for block in content.blocks] == ["✅ 上传成功 · 5"]
    assert content.blocks[0].collapsed is True
    assert set(content.blocks[0].text.split("\n")) == {
        f"ep{index}.mkv：已上传至 /待整理" for index in range(5)
    }

    # 后续没有上传变化，不再重复推送
    plugin._scan_once(3000)
    assert len(sent) == 1


def test_notification_content_groups_and_compact_details(plugin_factory):
    """富文本通知按故障优先分组，摘要 6 格对称排布，明细精简且保留必要信息。"""
    plugin, _ = plugin_factory(FakeU115())
    events = [
        {
            "name": "失败剧集.mkv",
            "action": "failed",
            "message": "上传到 115 异常: 网络超时",
            "root": "/downloads/剧集",
            "rel_parent": "S01",
            "attempts": 1,
            "retry_seconds": 600,
        },
        {
            "name": "最终失败剧集.mkv",
            "action": "failed",
            "message": "上传到 115 异常: 权限不足",
            "root": "/downloads/剧集",
            "rel_parent": "S01",
            "attempts": 4,
            "retry_seconds": None,
        },
        {
            "name": "待核对电影.mkv",
            "action": "uncertain",
            "message": "上传结果不确定（/待刮削/电影/待核对电影.mkv），请人工核对: 连接中断",
            "root": "/downloads/电影",
            "rel_parent": "",
        },
        {
            "name": "成功剧集.mkv",
            "action": "uploaded",
            "message": "/待刮削/剧集/某剧 (2026) [tmdid=1]/Season 1/成功剧集.mkv",
            "root": "/downloads/剧集",
            "rel_parent": "S01",
        },
    ]
    content = plugin._build_notification_content(
        events, pending_count=3, now=1000, footer="测试页脚"
    )
    assert [(item.label, item.value) for item in content.fields] == [
        ("🟢 今日成功", "0"),
        ("🔵 待上传", "3"),
        ("🟠 观察中", "0"),
        ("🔴 失败", "0"),
        ("秒传成功", "0"),
        ("上传成功", "1"),
        ("上传失败", "1"),
        ("结果不确定", "1"),
        ("当前待上传", "3"),
        ("本轮完成", "1"),
    ]
    # 所有状态分组都默认折叠，展开后按「文件名：说明」逐条列出
    assert [block.title for block in content.blocks] == [
        "❌ 上传失败 · 1",
        "⏳ 重试中 · 1",
        "⚠️ 结果不确定 · 1",
        "✅ 上传成功 · 1",
    ]
    assert all(block.collapsed for block in content.blocks)
    assert all(block.text is not None for block in content.blocks)
    details = {block.title: block.text for block in content.blocks}
    assert details["❌ 上传失败 · 1"] == (
        "最终失败剧集.mkv：[剧集/S01] 已达重试上限（共尝试 4 次）：上传到 115 异常: 权限不足"
    )
    assert details["⏳ 重试中 · 1"] == (
        "失败剧集.mkv：[剧集/S01] 第 1 次失败，10 分钟后重试：上传到 115 异常: 网络超时"
    )
    assert details["⚠️ 结果不确定 · 1"] == (
        "待核对电影.mkv：[电影] 上传结果不确定，请人工核对：/待刮削/电影（连接中断）"
    )
    assert details["✅ 上传成功 · 1"] == (
        "成功剧集.mkv：[剧集/S01] 已上传至 /待刮削/剧集/某剧 (2026) [tmdid=1]/Season 1"
    )
    assert content.footer == "测试页脚"
    plain = content.plain_text()
    assert "当前待上传: 3" in plain
    assert "本轮完成: 1" in plain
    assert "已存在跳过" not in plain
    assert not any("跳过电影" in (block.text or "") for block in content.blocks)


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
    assert item.sample.variables["uploaded"] == 2
    assert item.sample.variables["rapid"] == 1
    assert item.sample.variables["normal_uploaded"] == 1
    assert item.sample.variables["failed"] == 0
    assert item.sample.variables["retrying"] == 1
    assert "示例电影.mkv" in item.sample.text
    assert item.sample.variables["today_uploaded"] == 2
    assert item.sample.variables["watching"] == 1
    assert item.sample.variables["failed_total"] == 1
    sample_fields = {field.label: field.value for field in item.sample.content.fields}
    assert sample_fields["🟢 今日成功"] == "2"
    assert sample_fields["🔵 待上传"] == "2"
    assert sample_fields["🟠 观察中"] == "1"
    assert sample_fields["🔴 失败"] == "1"
    assert sample_fields["秒传成功"] == "1"
    assert sample_fields["上传成功"] == "1"
    assert "已存在跳过" not in sample_fields
    assert "skipped" not in item.sample.variables
    assert sample_fields["本轮完成"] == "2"
    assert sample_fields["当前待上传"] == "2"
    sample_blocks = {block.title: block for block in item.sample.content.blocks}
    assert sample_blocks["⚡ 秒传成功 · 1"].collapsed is True
    assert sample_blocks["⚡ 秒传成功 · 1"].text == "示例电影.mkv：已上传至 /待整理"
    assert sample_blocks["✅ 上传成功 · 1"].collapsed is True
    assert sample_blocks["✅ 上传成功 · 1"].text == "示例纪录片.mkv：已上传至 /待整理"


def test_due_files_upload_two_concurrently(plugin_factory, tmp_path, monkeypatch):
    """同轮到期文件最多同时上传 2 个，并按到期顺序写入历史。"""
    import threading

    barrier = threading.Barrier(2, timeout=3)
    lock = threading.Lock()
    active = {"now": 0, "peak": 0}

    class ConcurrentFakeU115(FakeU115):
        def upload(self, dir_item, local_path: Path, name: str):
            with lock:
                active["now"] += 1
                active["peak"] = max(active["peak"], active["now"])
            try:
                if name in {"a.mkv", "b.mkv"}:
                    # 前两个文件等待彼此到达，若为串行执行会超时
                    barrier.wait()
                time.sleep(0.05)
                return super().upload(dir_item, local_path, name)
            finally:
                with lock:
                    active["now"] -= 1

    fake = ConcurrentFakeU115()
    for name in ("a.mkv", "b.mkv", "c.mkv"):
        write_file(tmp_path / name, b"x", mtime=1000)
    plugin, store = plugin_factory(
        fake, delay_minutes=1, stable_seconds=0, upload_existing=True
    )
    monkeypatch.setattr(mod, "_read_upload_progress", lambda path: None)

    plugin._scan_once(2000)  # 观察
    plugin._scan_once(2100)  # 进入待上传，due_at=2160
    plugin._scan_once(2160)  # 全部到期并上传

    assert sorted(item["name"] for item in fake.uploaded) == ["a.mkv", "b.mkv", "c.mkv"]
    assert active["peak"] == 2
    assert plugin._active_uploads == {}
    history = store["state"]["history"]
    assert [item["name"] for item in history] == ["a.mkv", "b.mkv", "c.mkv"]
    assert [item["action"] for item in history] == ["uploaded", "uploaded", "uploaded"]


def test_state_api_lists_concurrent_uploads(plugin_factory, monkeypatch):
    """状态接口通过 currents 返回多个正在上传的文件，current 兼容为首个。"""
    plugin, _ = plugin_factory(FakeU115())
    monkeypatch.setattr(mod, "_read_upload_progress", lambda path: None)
    now = time.time()
    plugin._register_active_upload(
        {
            "path": "/downloads/a.mkv",
            "name": "a.mkv",
            "started": now - 30,
            "size": 2 * 1024 * 1024,
            "root": "/downloads",
            "rel_parent": "",
            "target": "/待整理",
        }
    )
    plugin._register_active_upload(
        {
            "path": "/downloads/b.mkv",
            "name": "b.mkv",
            "started": now - 10,
            "size": 3 * 1024 * 1024,
            "root": "/downloads",
            "rel_parent": "",
            "target": "/待整理",
        }
    )
    try:
        data = plugin.api_state()["data"]
        assert [item["name"] for item in data["currents"]] == ["a.mkv", "b.mkv"]
        assert data["currents"][0]["key"] == "/downloads/a.mkv"
        assert data["current"]["name"] == "a.mkv"
        assert data["currents"][1]["phase"] == "checking"
        assert data["currents"][1]["size_text"] == "3.0 MB"
    finally:
        plugin._unregister_active_upload("/downloads/a.mkv")
        plugin._unregister_active_upload("/downloads/b.mkv")
    assert plugin.api_state()["data"]["currents"] == []
    assert plugin.api_state()["data"]["current"] is None


def _wait_uploads(plugin, timeout: float = 3.0) -> bool:
    """轮询等待异步上传任务全部结束。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        inflight = getattr(plugin, "_inflight", None)
        if not inflight:
            return True
        time.sleep(0.01)
    return False


def test_async_uploads_keep_consuming_new_due_files(
    plugin_factory, tmp_path, monkeypatch
):
    """生产异步模式下，上传进行中时新一轮扫描仍可提交新到期文件，持续 2 并发。"""
    import threading

    lock = threading.Lock()
    both_running = threading.Event()
    release = threading.Event()
    running = {"names": [], "peak": 0}

    class BlockingFakeU115(FakeU115):
        def upload(self, dir_item, local_path: Path, name: str):
            with lock:
                running["names"].append(name)
                running["peak"] = max(running["peak"], len(running["names"]))
                if len(running["names"]) >= 2:
                    both_running.set()
            try:
                release.wait(3)
                return super().upload(dir_item, local_path, name)
            finally:
                with lock:
                    running["names"].remove(name)

    fake = BlockingFakeU115()
    for name in ("a.mkv", "b.mkv", "c.mkv"):
        write_file(tmp_path / name, b"x", mtime=1000)
    plugin, _ = plugin_factory(
        fake, delay_minutes=1, stable_seconds=0, upload_existing=True, notify=True
    )
    plugin._sync_uploads = False
    sent = []
    plugin.post_message = lambda **kwargs: sent.append(kwargs)
    monkeypatch.setattr(mod, "_read_upload_progress", lambda path: None)

    plugin._scan_once(2000)  # 首次发现，进入观察
    plugin._scan_once(2100)  # 进入待上传，due_at=2160
    pending = plugin._state["pending"]
    pending[str(tmp_path / "a.mkv")]["due_at"] = 2160
    pending[str(tmp_path / "b.mkv")]["due_at"] = 2170
    pending[str(tmp_path / "c.mkv")]["due_at"] = 2171

    plugin._scan_once(2160)  # 只提交 a，扫描立即返回不等待上传
    assert len(plugin._inflight) == 1
    assert sent == []

    plugin._scan_once(2170)  # a 仍在上传时，新一轮扫描提交 b 并行上传
    assert both_running.wait(3), "两个文件应同时处于上传中"
    assert len(plugin._active_uploads) == 2
    assert set(plugin._active_uploads) == {
        str(tmp_path / "a.mkv"),
        str(tmp_path / "b.mkv"),
    }

    plugin._scan_once(2171)  # c 到期但两个槽位占满：进入排队，不重复提交 a/b
    assert len(plugin._inflight) == 3
    assert len(plugin._active_uploads) == 2
    assert running["peak"] == 2

    release.set()
    assert _wait_uploads(plugin)
    assert sorted(item["name"] for item in fake.uploaded) == ["a.mkv", "b.mkv", "c.mkv"]
    assert running["peak"] == 2

    plugin._scan_once(3000)  # 下一轮扫描合并推送本轮完成的上传事件
    assert len(sent) == 1
    assert sent[0]["template_vars"]["uploaded"] == 3
    assert plugin._state["pending"] == {}


def test_state_api_lists_two_active_async_uploads(plugin_factory, tmp_path, monkeypatch):
    """异步上传时状态接口能同时反映两个正在上传的文件与进度信息。"""
    import threading

    lock = threading.Lock()
    both_running = threading.Event()
    release = threading.Event()
    running = []

    class BarrierFakeU115(FakeU115):
        def upload(self, dir_item, local_path: Path, name: str):
            with lock:
                running.append(name)
                if len(running) >= 2:
                    both_running.set()
            try:
                release.wait(5)
                return super().upload(dir_item, local_path, name)
            finally:
                with lock:
                    if name in running:
                        running.remove(name)

    fake = BarrierFakeU115()
    for name in ("a.mkv", "b.mkv"):
        write_file(tmp_path / name, b"x", mtime=1000)
    plugin, _ = plugin_factory(
        fake, delay_minutes=1, stable_seconds=0, upload_existing=True
    )
    plugin._sync_uploads = False
    monkeypatch.setattr(mod, "_read_upload_progress", lambda path: None)

    plugin._scan_once(2000)
    plugin._scan_once(2100)
    plugin._scan_once(2160)

    try:
        assert both_running.wait(3)
        for _ in range(100):
            if len(plugin._active_uploads or {}) == 2:
                break
            time.sleep(0.01)
        data = plugin.api_state()["data"]
        assert {item["name"] for item in data["currents"]} == {"a.mkv", "b.mkv"}
        assert data["current"] == data["currents"][0]
        assert all(item["phase"] == "checking" for item in data["currents"])
    finally:
        release.set()
        assert _wait_uploads(plugin)
    assert plugin.api_state()["data"]["currents"] == []


class RapidFakeU115(FakeU115):
    """模拟支持 115 秒传初始化接口的客户端。"""

    def __init__(self, init_responses: Optional[list] = None, **kwargs):
        super().__init__(**kwargs)
        self.init_responses = list(init_responses) if init_responses is not None else []
        self.init_calls = []

    def _request_api(self, method, endpoint, result_key=None, **kwargs):
        self.init_calls.append(
            {
                "method": method,
                "endpoint": endpoint,
                "data": dict(kwargs.get("data") or {}),
            }
        )
        if self.init_responses:
            return self.init_responses.pop(0)
        return {"state": True, "data": {"status": 2}}


def test_rapid_only_mode_uploads_without_transfer(plugin_factory, tmp_path):
    """仅秒传模式命中时直接完成，不调用普通上传，并提交正确的秒传校验参数。"""
    target = tmp_path / "rapid.mkv"
    write_file(target, b"abc", mtime=1000)
    fake = RapidFakeU115()
    plugin, store = plugin_factory(
        fake, rapid_only=True, delay_minutes=1, stable_seconds=0, upload_existing=True
    )

    plugin._scan_once(2000)
    plugin._scan_once(2100)
    plugin._scan_once(2160)

    assert fake.uploaded == []
    assert len(fake.init_calls) == 1
    call = fake.init_calls[0]
    assert call["method"] == "POST"
    assert call["endpoint"] == "/open/upload/init"
    data = call["data"]
    assert data["file_name"] == "rapid.mkv"
    assert data["file_size"] == 3
    assert data["target"] == "U_1_dir-id"
    expect_sha1 = hashlib.sha1(b"abc").hexdigest()
    assert data["fileid"] == expect_sha1
    assert data["preid"] == expect_sha1

    state = store["state"]
    assert str(target) in state["processed"]
    assert str(target) not in state["pending"]
    assert state["history"][-1]["action"] == "uploaded"
    assert state["history"][-1]["message"] == "/待整理/rapid.mkv"
    assert state["history"][-1]["rapid"] is True

    payload = plugin.api_state()["data"]
    assert payload["history"][0]["action_label"] == "秒传成功"
    assert payload["history"][0]["action_tone"] == "rapid"
    assert payload["history"][0]["rapid"] is True
    assert payload["settings"]["rapid_only"] is True
    rows = {row["label"]: row["value"] for row in payload["config_rows"]}
    assert rows["仅秒传模式"] == "是"
    tones = {row["label"]: row["tone"] for row in payload["config_rows"]}
    assert tones["仅秒传模式"] == "success"
    assert tones["监控目录"] == "success"
    assert tones["115 目标文件夹"] == "success"

    # 关闭后的开关项在摘要中标记为红色（error）
    payload = plugin.api_state()["data"]
    rows = {row["label"]: row["value"] for row in payload["config_rows"]}
    tones = {row["label"]: row["tone"] for row in payload["config_rows"]}
    assert rows["发送通知"] == "否"
    assert tones["发送通知"] == "error"


def test_history_distinguishes_rapid_and_normal_upload(plugin_factory, tmp_path):
    """历史记录区分秒传与普通上传：upload/init 返回 status=2 记「秒传成功」。"""

    class InitUploadFakeU115(FakeU115):
        def __init__(self, rapid_names):
            super().__init__()
            self.rapid_names = set(rapid_names)

        def _request_api(self, method, endpoint, result_key=None, **kwargs):
            name = (kwargs.get("data") or {}).get("file_name")
            return {
                "state": True,
                "data": {"status": 2 if name in self.rapid_names else 1},
            }

        def upload(self, dir_item, local_path: Path, name: str):
            self._request_api(
                "POST", "/open/upload/init", data={"file_name": name}
            )
            return FakeDir(str(dir_item.path) + name, item_type="file")

    fake = InitUploadFakeU115({"a.mkv"})
    write_file(tmp_path / "a.mkv", b"rapid", mtime=1000)
    write_file(tmp_path / "b.mkv", b"normal", mtime=1000)
    plugin, store = plugin_factory(
        fake, delay_minutes=1, stable_seconds=0, upload_existing=True
    )

    plugin._scan_once(2000)
    plugin._scan_once(2100)
    plugin._scan_once(2160)

    raw = {entry["name"]: entry for entry in store["state"]["history"]}
    assert raw["a.mkv"]["action"] == "uploaded"
    assert raw["a.mkv"]["rapid"] is True
    assert raw["b.mkv"]["action"] == "uploaded"
    assert raw["b.mkv"]["rapid"] is False

    items = {item["name"]: item for item in plugin.api_state()["data"]["history"]}
    assert items["a.mkv"]["action_label"] == "秒传成功"
    assert items["a.mkv"]["action_tone"] == "rapid"
    assert items["a.mkv"]["rapid"] is True
    assert items["b.mkv"]["action_label"] == "上传成功"
    assert items["b.mkv"]["action_tone"] == "success"
    assert items["b.mkv"]["rapid"] is False


def test_notification_splits_rapid_and_normal_upload(plugin_factory, tmp_path):
    """上传成功通知区分秒传成功与普通上传成功的数量与分组明细。"""

    class InitUploadFakeU115(FakeU115):
        def __init__(self, rapid_names):
            super().__init__()
            self.rapid_names = set(rapid_names)

        def _request_api(self, method, endpoint, result_key=None, **kwargs):
            name = (kwargs.get("data") or {}).get("file_name")
            return {
                "state": True,
                "data": {"status": 2 if name in self.rapid_names else 1},
            }

        def upload(self, dir_item, local_path: Path, name: str):
            self._request_api("POST", "/open/upload/init", data={"file_name": name})
            return FakeDir(str(dir_item.path) + name, item_type="file")

    fake = InitUploadFakeU115({"a.mkv"})
    write_file(tmp_path / "a.mkv", b"rapid", mtime=1000)
    write_file(tmp_path / "b.mkv", b"normal", mtime=1000)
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
    content = payload["rich_content"]
    fields = {item.label: item.value for item in content.fields}
    assert fields["秒传成功"] == "1"
    assert fields["上传成功"] == "1"
    assert fields["本轮完成"] == "2"
    assert payload["template_vars"]["uploaded"] == 2
    assert payload["template_vars"]["rapid"] == 1
    assert payload["template_vars"]["normal_uploaded"] == 1
    events = {item["name"]: item for item in payload["template_vars"]["events"]}
    assert events["a.mkv"]["rapid"] is True
    assert events["b.mkv"]["rapid"] is False

    assert [block.title for block in content.blocks] == [
        "⚡ 秒传成功 · 1",
        "✅ 上传成功 · 1",
    ]
    assert all(block.collapsed for block in content.blocks)
    details = {block.title: block.text for block in content.blocks}
    assert details["⚡ 秒传成功 · 1"] == "a.mkv：已上传至 /待整理"
    assert details["✅ 上传成功 · 1"] == "b.mkv：已上传至 /待整理"


def test_upload_rapid_watch_survives_plugin_reload():
    """插件热重载后共享的 115 实例仍能识别秒传：旧模块的观察器不应吞掉标记。"""

    class SharedClient:
        def _request(self, method, endpoint, result_key=None, **kwargs):
            return {"state": True, "data": {"status": 2}}

        _request_api = _request

    client = SharedClient()
    first = _load_plugin_module()
    first._ensure_upload_init_watch(client)
    reloaded = _load_plugin_module()
    reloaded._ensure_upload_init_watch(client)

    frame = reloaded._begin_upload_rapid_track()
    try:
        client._request_api("POST", "/open/upload/init", data={"file_name": "a.mkv"})
    finally:
        rapid = reloaded._end_upload_rapid_track(frame)
    assert rapid is True
    # 重复刷新包装不会改变原始调用结果，也不会层层嵌套导致多次打标
    reloaded._ensure_upload_init_watch(client)
    frame = reloaded._begin_upload_rapid_track()
    try:
        result = client._request_api("POST", "/open/upload/init", data={"file_name": "a.mkv"})
    finally:
        rapid = reloaded._end_upload_rapid_track(frame)
    assert rapid is True
    assert result["data"]["status"] == 2


def test_rapid_only_mode_supports_sign_check(plugin_factory, tmp_path):
    """秒传返回二次抽样校验时按服务端区间计算 sign_val 再次提交。"""
    target = tmp_path / "verify.mkv"
    write_file(target, b"abcdef", mtime=1000)
    fake = RapidFakeU115(
        init_responses=[
            {
                "state": True,
                "data": {
                    "status": 0,
                    "code": 700,
                    "sign_check": "0-2",
                    "pick_code": "pick-1",
                    "sign_key": "key-1",
                },
            },
            {"state": True, "data": {"status": 2}},
        ]
    )
    plugin, store = plugin_factory(
        fake, rapid_only=True, delay_minutes=1, stable_seconds=0, upload_existing=True
    )

    plugin._scan_once(2000)
    plugin._scan_once(2100)
    plugin._scan_once(2160)

    assert fake.uploaded == []
    assert len(fake.init_calls) == 2
    second = fake.init_calls[1]["data"]
    assert second["pick_code"] == "pick-1"
    assert second["sign_key"] == "key-1"
    assert second["sign_val"] == hashlib.sha1(b"abc").hexdigest().upper()
    assert second["fileid"] == hashlib.sha1(b"abcdef").hexdigest()
    assert store["state"]["history"][-1]["action"] == "uploaded"


def test_rapid_only_miss_retries_then_fails(plugin_factory, tmp_path):
    """仅秒传未命中云端文件时不实际上传，按失败重试 30 分钟/1.5 小时/3 小时/6 小时/12 小时后退入失败列表。"""
    target = tmp_path / "miss.mkv"
    write_file(target, b"miss", mtime=1000)
    miss = {"state": True, "data": {"status": 0}}
    fake = RapidFakeU115(
        init_responses=[miss, miss, miss, miss, miss, miss]
    )
    plugin, store = plugin_factory(
        fake, rapid_only=True, delay_minutes=1, stable_seconds=0, upload_existing=True
    )

    plugin._scan_once(2000)
    plugin._scan_once(2100)
    plugin._scan_once(2160)  # 第 1 次未命中 -> 30 分钟后重试
    item = store["state"]["pending"][str(target)]
    assert item["attempts"] == 1
    assert item["due_at"] == 2160 + 1800
    assert "仅秒传模式" in item["last_error"]
    assert fake.uploaded == []
    assert store["state"]["history"][-1]["action"] == "failed"

    plugin._scan_once(3960)  # 第 2 次 -> 1.5 小时后重试
    assert store["state"]["pending"][str(target)]["due_at"] == 3960 + 5400
    plugin._scan_once(9360)  # 第 3 次 -> 3 小时后重试
    assert store["state"]["pending"][str(target)]["due_at"] == 9360 + 10800
    plugin._scan_once(20160)  # 第 4 次 -> 6 小时后重试
    assert store["state"]["pending"][str(target)]["due_at"] == 20160 + 21600
    plugin._scan_once(41760)  # 第 5 次 -> 12 小时后重试
    assert store["state"]["pending"][str(target)]["due_at"] == 41760 + 43200
    plugin._scan_once(84960)  # 第 6 次 -> 达到上限
    state = store["state"]
    assert str(target) not in state["pending"]
    assert str(target) in state["failed"]
    assert state["failed"][str(target)]["kind"] == "failed"
    assert "仅秒传模式" in state["failed"][str(target)]["message"]
    assert len(fake.init_calls) == 6
    assert fake.uploaded == []


def test_rapid_only_client_without_api_reports_failure(plugin_factory, tmp_path):
    """客户端不支持秒传接口时明确报错，不会回退到普通上传。"""
    target = tmp_path / "plain.mkv"
    write_file(target, b"plain", mtime=1000)
    fake = FakeU115()
    plugin, store = plugin_factory(
        fake, rapid_only=True, delay_minutes=1, stable_seconds=0, upload_existing=True
    )

    plugin._scan_once(2000)
    plugin._scan_once(2100)
    plugin._scan_once(2160)

    assert fake.uploaded == []
    item = store["state"]["pending"][str(target)]
    assert item["attempts"] == 1
    assert item["last_error"] == "当前 115 存储客户端不支持仅秒传"


def test_reinit_while_uploading_keeps_two_workers(
    plugin_factory, tmp_path, monkeypatch
):
    """配置热更新（再次 init_plugin）不应新建上传线程池，并发上限仍为 2 且结果不丢失。"""
    import threading

    lock = threading.Lock()
    release = threading.Event()
    running = {"names": set(), "peak": 0}

    class BlockingFakeU115(FakeU115):
        def upload(self, dir_item, local_path: Path, name: str):
            with lock:
                running["names"].add(name)
                running["peak"] = max(running["peak"], len(running["names"]))
            try:
                release.wait(5)
                return super().upload(dir_item, local_path, name)
            finally:
                with lock:
                    running["names"].discard(name)

    fake = BlockingFakeU115()
    for name in ("a.mkv", "b.mkv", "c.mkv", "d.mkv"):
        write_file(tmp_path / name, b"x", mtime=1000)
    plugin, store = plugin_factory(
        fake, delay_minutes=1, stable_seconds=0, upload_existing=True
    )
    plugin._sync_uploads = False
    monkeypatch.setattr(mod, "_read_upload_progress", lambda path: None)

    plugin._scan_once(2000)
    plugin._scan_once(2100)
    plugin._scan_once(2160)  # a、b 开始上传，c、d 排队

    for _ in range(200):
        if len(plugin._active_uploads or {}) == 2:
            break
        time.sleep(0.01)
    assert len(plugin._active_uploads) == 2

    # 模拟保存配置触发的热更新：保留原线程池与排队任务
    executor_before = plugin._upload_executor
    plugin.init_plugin(
        {
            "enabled": True,
            "monitor_dir": str(tmp_path),
            "target_folder": "/待整理",
            "delay_minutes": 1,
            "stable_seconds": 0,
            "scan_interval_minutes": 1,
            "keep_structure": True,
            "delete_after_upload": False,
            "upload_existing": True,
        }
    )
    assert plugin._upload_executor is executor_before
    time.sleep(0.1)
    assert running["peak"] == 2
    assert len(plugin._active_uploads) == 2

    release.set()
    assert _wait_uploads(plugin)
    assert sorted(item["name"] for item in fake.uploaded) == [
        "a.mkv",
        "b.mkv",
        "c.mkv",
        "d.mkv",
    ]
    assert running["peak"] == 2
    state = store["state"]
    assert state["pending"] == {}
    assert sorted(item["name"] for item in state["history"]) == [
        "a.mkv",
        "b.mkv",
        "c.mkv",
        "d.mkv",
    ]
    assert all(item["action"] == "uploaded" for item in state["history"])


def test_qps_limiter_spaces_requests(monkeypatch):
    """QPS 限速器按 1/qps 间隔推进，连续调用会阻塞到下一名额可用。"""
    clock = {"now": 100.0}
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(mod.time, "sleep", fake_sleep)
    limiter = mod._QpsLimiter(2.0)
    limiter.acquire()
    limiter.acquire()
    limiter.acquire()
    assert sleeps == pytest.approx([0.5, 0.5])
    limiter.set_qps(4.0)
    limiter.acquire()  # 已预约的 0.5 秒名额不变
    limiter.acquire()  # 之后按新的 0.25 秒间隔
    assert sleeps == pytest.approx([0.5, 0.5, 0.5, 0.25])


def test_apply_api_throttle_wraps_request_api_once(monkeypatch):
    """客户端 `_request_api` 被包装一次，每次调用都会先经过 QPS 限速。"""
    acquired = []

    class RecordingLimiter:
        def acquire(self):
            acquired.append(1)

    class DummyClient:
        def __init__(self):
            self.calls = []

        def _request_api(self, method, endpoint, **kwargs):
            self.calls.append((method, endpoint))
            return {"state": True}

    monkeypatch.setattr(mod, "_API_QPS_LIMITER", RecordingLimiter())
    client = DummyClient()
    assert mod._apply_api_throttle(client) is client
    mod._apply_api_throttle(client)  # 重复包装不叠加
    assert client._request_api("GET", "/open/ufile/files") == {"state": True}
    assert client._request_api("POST", "/open/folder/get_info") == {"state": True}
    assert client.calls == [
        ("GET", "/open/ufile/files"),
        ("POST", "/open/folder/get_info"),
    ]
    assert len(acquired) == 2
    # 没有 _request_api 的客户端原样返回
    plain = object()
    assert mod._apply_api_throttle(plain) is plain


def test_folder_lookup_cached_across_files(plugin_factory, tmp_path):
    """同一目标目录的多个文件复用目录解析缓存，只调用一次 get_folder。"""
    fake = FakeU115()
    for name in ("a.mkv", "b.mkv", "c.mkv"):
        write_file(tmp_path / name, b"x", mtime=1000)
    plugin, store = plugin_factory(
        fake, delay_minutes=1, stable_seconds=0, upload_existing=True
    )
    plugin._scan_once(2000)
    plugin._scan_once(2100)
    plugin._scan_once(2160)

    assert sorted(item["name"] for item in fake.uploaded) == ["a.mkv", "b.mkv", "c.mkv"]
    assert fake.folders == ["/待整理"]
    assert store["state"]["pending"] == {}


def test_risk_limit_error_pauses_uploads(plugin_factory, tmp_path, monkeypatch):
    """115 风控报错后进入冷却暂停：状态标记风控冷却，冷却期间不提交、排队任务不耗重试。"""
    fake = FakeU115()
    target = tmp_path / "a.mkv"
    write_file(target, b"x", mtime=1000)
    plugin, store = plugin_factory(
        fake, delay_minutes=1, stable_seconds=0, upload_existing=True
    )
    monkeypatch.setattr(mod, "_read_upload_progress", lambda path: None)
    base = time.time()
    plugin._scan_once(base)
    plugin._scan_once(base + 10)  # 进入待上传，延迟 1 分钟
    item = plugin._state["pending"][str(target)]

    plugin._apply_upload_result(
        str(target),
        item,
        plugin._state,
        {
            "path": str(target),
            "status": "failed",
            "message": "获取 115 目标目录失败（/待整理）: 【115】/待整理 检索出错！",
            "size": 1,
            "mtime": 1000,
            "root": str(tmp_path),
            "rel_parent": "",
        },
        base + 70,
    )
    pause_until = plugin._risk_pause_until
    assert pause_until == base + 70 + mod._RISK_COOLDOWN_SECONDS

    # 冷却期间状态标记为风控冷却，队列不提交上传
    data = plugin.api_state()["data"]
    assert data["status"] == "cooldown"
    assert data["status_label"] == "风控冷却"
    assert data["status_tone"] == "warning"
    assert "风控冷却" in data["metrics"]["pending_note"]
    plugin._state["pending"][str(target)]["due_at"] = base + 71
    plugin._scan_once(base + 71)
    assert fake.uploaded == []
    assert plugin._state["pending"][str(target)]["attempts"] == 1  # 仅首次失败计次数

    # 冷却期间已提交的排队任务会被顺延，不消耗重试次数（异步执行器路径）
    plugin._inflight[str(target)] = plugin._state["pending"][str(target)]
    plugin._sync_uploads = False
    try:
        plugin._run_upload_job(
            str(target),
            plugin._state["pending"][str(target)],
            plugin._state,
            plugin._upload_generation,
        )
    finally:
        plugin._sync_uploads = True
    assert fake.uploaded == []
    assert plugin._state["pending"][str(target)]["attempts"] == 1
    assert plugin._state["pending"][str(target)]["due_at"] >= pause_until
    assert str(target) not in plugin._inflight

    # 冷却结束后恢复上传（模拟冷却时间已过）
    now_real = time.time()
    plugin._risk_pause_until = now_real - 1
    plugin._state["pending"][str(target)]["due_at"] = now_real - 1
    plugin._scan_once(now_real + 1)
    assert len(fake.uploaded) == 1


def test_main_client_cooldown_defers_upload(plugin_factory, tmp_path):
    """MoviePilot 内置 115 适配器风控冷却期间：到期任务顺延，不请求目录也不消耗重试。"""
    fake = FakeU115()
    target = tmp_path / "a.mkv"
    write_file(target, b"x", mtime=1000)
    plugin, store = plugin_factory(
        fake, delay_minutes=1, stable_seconds=0, upload_existing=True
    )
    base = time.time()
    plugin._scan_once(base)
    plugin._scan_once(base + 10)
    item = plugin._state["pending"][str(target)]
    assert mod._u115_cooldown_until(fake) == 0.0

    until = time.time() + 900
    fake._limit_until = until
    assert mod._u115_cooldown_until(fake) == until
    plugin._process_upload(str(target), item, plugin._state, time.time())

    assert fake.uploaded == []
    assert fake.folders == []
    assert plugin._state["pending"][str(target)]["attempts"] == 0
    assert plugin._state["pending"][str(target)]["due_at"] >= until
    assert plugin._risk_pause_until == until
    data = plugin.api_state()["data"]
    assert data["status"] == "cooldown"
    assert data["status_label"] == "风控冷却"

    # 目录解析抛错但主程序同时处于冷却：按顺延处理而非失败
    plugin._risk_pause_until = 0.0
    plugin._state["pending"][str(target)]["due_at"] = 0
    until2 = time.time() + 1800
    fake._limit_until = until2

    def _raise(_path):
        raise FileNotFoundError("【115】/待整理 检索出错！")

    fake.get_folder = _raise
    plugin._process_upload(
        str(target), plugin._state["pending"][str(target)], plugin._state, time.time()
    )
    assert plugin._state["pending"][str(target)]["attempts"] == 0
    assert plugin._state["pending"][str(target)]["due_at"] >= until2
    assert plugin._risk_pause_until == until2


def test_notification_waits_for_whole_batch_to_finish(
    plugin_factory, tmp_path, monkeypatch
):
    """仍有文件在上传或校验时暂缓发送通知，整批执行完后合并为一条通知。"""
    import threading

    started_b = threading.Event()
    release_b = threading.Event()

    class StaggeredFakeU115(FakeU115):
        def upload(self, dir_item, local_path: Path, name: str):
            if name == "b.mkv":
                started_b.set()
                release_b.wait(3)
            return super().upload(dir_item, local_path, name)

    fake = StaggeredFakeU115()
    file_a = tmp_path / "a.mkv"
    file_b = tmp_path / "b.mkv"
    write_file(file_a, b"x", mtime=1000)
    write_file(file_b, b"x", mtime=1000)
    plugin, _ = plugin_factory(
        fake,
        delay_minutes=1,
        stable_seconds=0,
        upload_existing=True,
        notify=True,
        rich_notify=False,
    )
    plugin._sync_uploads = False
    sent = []
    plugin.post_message = lambda **kwargs: sent.append(kwargs)
    monkeypatch.setattr(mod, "_read_upload_progress", lambda path: None)

    plugin._scan_once(2000)
    plugin._scan_once(2100)
    assert plugin._state["pending"][str(file_a)]["due_at"] == 2160

    plugin._scan_once(2160)
    assert started_b.wait(3), "两个文件应并发开始上传"
    deadline = time.time() + 3
    while time.time() < deadline and str(file_a) in plugin._inflight:
        time.sleep(0.01)
    assert str(file_a) not in plugin._inflight
    assert str(file_b) in plugin._inflight
    assert plugin._notice_events, "已完成的 a 事件应先暂存在通知缓冲"

    # b 仍在上传中：本轮扫描不应发出只含 a 的部分通知
    plugin._scan_once(2170)
    assert sent == []
    assert len(plugin._notice_events) == 1

    release_b.set()
    assert _wait_uploads(plugin)
    plugin._scan_once(3000)
    assert len(sent) == 1
    assert sent[0]["template_vars"]["uploaded"] == 2
    assert plugin._notice_events == []


def test_notification_folds_all_status_groups(plugin_factory):
    """所有状态分组（重试中、秒传成功、上传成功等）默认折叠，展开后保留全部文件。"""
    plugin, _ = plugin_factory(FakeU115())
    events = []
    for index in range(6):
        events.append(
            {
                "name": f"失败{index}.mkv",
                "action": "failed",
                "message": "上传到 115 异常: 网络超时",
                "root": "/downloads/剧集",
                "rel_parent": "S01",
                "attempts": 1,
                "retry_seconds": 1800,
            }
        )
    for index in range(6):
        events.append(
            {
                "name": f"成功{index}.mkv",
                "action": "uploaded",
                "message": f"/待整理/成功{index}.mkv",
                "root": "/downloads/剧集",
                "rel_parent": "",
            }
        )

    content = plugin._build_notification_content(
        events, pending_count=0, now=1000, footer="测试页脚"
    )
    collapsed = [block for block in content.blocks if getattr(block, "collapsed", False)]
    assert [block.title for block in collapsed] == [
        "⏳ 重试中 · 6",
        "✅ 上传成功 · 6",
    ]
    fields = {item.label: item.value for item in content.fields}
    assert fields["上传失败"] == "0"
    assert fields["当前待上传"] == "0"
    failed_lines = collapsed[0].text.split("\n")
    assert len(failed_lines) == 6
    assert failed_lines[0] == (
        "失败0.mkv：第 1 次失败，30 分钟后重试：上传到 115 异常: 网络超时"
    )
    assert collapsed[1].text.split("\n") == [
        f"成功{index}.mkv：已上传至 /待整理" for index in range(6)
    ]
    # 每个分组只有一条折叠块，不再生成单独的标题行或逐文件明细块
    assert [block.title for block in content.blocks] == [
        "⏳ 重试中 · 6",
        "✅ 上传成功 · 6",
    ]
    assert all(block.text is not None and block.collapsed for block in content.blocks)

    # 分组内数量很少（<= 5）时同样默认折叠
    small = plugin._build_notification_content(
        events[6:11], pending_count=0, now=1000, footer="测试页脚"
    )
    assert [block.title for block in small.blocks] == ["✅ 上传成功 · 5"]
    assert small.blocks[0].collapsed is True
    assert small.blocks[0].text.split("\n") == [
        f"成功{index}.mkv：已上传至 /待整理" for index in range(5)
    ]


def test_wait_notes_use_hours_and_minutes(plugin_factory, monkeypatch, tmp_path):
    """概览提示（最早约 / 风控冷却）超过 1 小时时同样显示「X 小时 Y 分钟」。"""
    plugin, _ = plugin_factory(FakeU115())
    monkeypatch.setattr(mod, "_read_upload_progress", lambda path: None)
    now = time.time()
    monitor = tmp_path
    plugin.save_data(
        "state",
        {
            "monitor_dir": str(monitor),
            "baseline_done": True,
            "watching": {},
            "pending": {
                str(monitor / "a.mkv"): {
                    "size": 1,
                    "mtime": 1,
                    "rel_parent": "",
                    "due_at": now + 2 * 3600 + 15 * 60,
                    "attempts": 0,
                    "last_error": "",
                }
            },
            "failed": {},
            "processed": {},
            "history": [],
            "last_scan": now,
            "last_error": "",
        },
    )
    data = plugin.api_state()["data"]
    assert data["metrics"]["pending_note"] == "最早约 2 小时 15 分钟后"

    # 风控冷却剩余超过 1 小时
    plugin._risk_pause_until = now + 90 * 60
    data = plugin.api_state()["data"]
    assert data["status"] == "cooldown"
    assert "约 1 小时 30 分钟后恢复" in data["metrics"]["pending_note"]


def test_check_progress_for_new_upload_sha1_api(
    plugin_factory, tmp_path, monkeypatch
):
    """新版 115 适配器通过 _calc_upload_sha1 单遍计算摘要时也上报校验进度。"""
    plugin, _ = plugin_factory(FakeU115())
    target = tmp_path / "pair.mkv"
    payload = b"p" * (2 * 1024 * 1024 + 321)
    target.write_bytes(payload)
    modern_prefix = 1024 * 1024
    monkeypatch.setattr(mod, "_CHECK_PREFIX_BYTES", modern_prefix)
    expected_full = hashlib.sha1(payload).hexdigest()
    expected_prefix = hashlib.sha1(payload[:modern_prefix]).hexdigest()

    class RecordingProgress:
        def __init__(self):
            self.values = []

        def start(self):
            self.values.clear()

        def update(self, value=None, text=None, data=None):
            self.values.append((value, text))

    class ModernClient:
        @staticmethod
        def _calc_upload_sha1(filepath):
            return "full", "prefix"

    client = ModernClient()
    progress = RecordingProgress()
    monkeypatch.setattr(mod, "_start_check_progress", lambda path: progress)
    assert plugin._install_sha1_progress(client, target) is progress
    assert client._calc_upload_sha1(target) == (expected_full, expected_prefix)
    values = [value for value, _ in progress.values]
    assert values[0] < 100.0
    assert values[-1] == 100.0
    assert values == sorted(values)
    assert progress.values[-1][1] == "校验 100%"

    # 摘要缓存命中时不会重新计算，直接标记校验完成
    progress.values.clear()
    cached_events = []
    monkeypatch.setattr(mod, "_upload_hashes_cached", lambda client, path: True)
    monkeypatch.setattr(
        mod,
        "_report_check_progress",
        lambda helper, start, end, ratio: cached_events.append((start, end, ratio)),
    )
    cached_client = ModernClient()
    assert plugin._install_sha1_progress(cached_client, target) is progress
    assert cached_events == [(0.0, 100.0, 1.0)]


def test_check_progress_reported_during_sha1_calculation(
    plugin_factory, tmp_path, monkeypatch
):
    """校验阶段计算 SHA1 时上报递增进度，并替换客户端实例的摘要计算以驱动进度。"""
    plugin, _ = plugin_factory(FakeU115())
    target = tmp_path / "check.mkv"
    payload = b"m" * (3 * 1024 * 1024 + 123)
    target.write_bytes(payload)
    expected = hashlib.sha1(payload).hexdigest()

    class RecordingProgress:
        def __init__(self):
            self.values = []

        def start(self):
            self.values.clear()

        def update(self, value=None, text=None, data=None):
            self.values.append((value, text))

    progress = RecordingProgress()
    assert plugin._file_sha1(target, None, progress, 0.0, 50.0) == expected
    values = [value for value, _ in progress.values]
    assert values[0] < 50.0
    assert values[-1] == 50.0
    assert values == sorted(values)
    assert progress.values[-1][1] == "校验 50%"

    # 前缀摘要单独占 50%-100%
    progress.values.clear()
    prefix = 1024 * 1024
    assert plugin._file_sha1(target, prefix, progress, 50.0, 100.0) == hashlib.sha1(
        payload[:prefix]
    ).hexdigest()
    assert progress.values[-1] == (100.0, "校验 100%")

    # 客户端实例没有 _calc_sha1 时跳过
    assert plugin._install_sha1_progress(object(), target) is None

    class DummyClient:
        @staticmethod
        def _calc_sha1(filepath, size=None):
            return "original"

    client = DummyClient()
    fake_progress = RecordingProgress()
    monkeypatch.setattr(mod, "_start_check_progress", lambda path: fake_progress)
    assert plugin._install_sha1_progress(client, target) is fake_progress
    assert client._calc_sha1(target) == expected
    assert client._calc_sha1(target, 128 * 1024 * 1024) == expected
    assert [value for value, _ in fake_progress.values][-1] == 100.0

    # 大文件按实际读取字节分配进度：第二次仅读前缀，第一次占绝大部分进度
    monkeypatch.setattr(mod, "_CHECK_PREFIX_BYTES", 1024 * 1024)
    first_end = plugin._check_split(target)
    assert first_end == pytest.approx(
        len(payload) * 100.0 / (len(payload) + 1024 * 1024)
    )
    assert 50.0 < first_end < 100.0
