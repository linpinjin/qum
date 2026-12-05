"""A separate USB phone workspace, without virtual-machine power controls."""
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QMessageBox, QPushButton, QSplitter, QTabWidget, QTextEdit, QVBoxLayout, QWidget,
)

from .android import AndroidTools
from .apk_list import APKListWidget, choose_apk_destination
from .real_device import RealDeviceManager

STATE_NAMES = {"device": "已授权", "unauthorized": "等待手机授权", "offline": "离线",
               "recovery": "Recovery（不可操作）", "sideload": "Sideload（不可操作）"}


def action(text, handler, name=""):
    item = QPushButton(text)
    item.setObjectName(name)
    item.clicked.connect(handler)
    return item


class RealDevicePanel(QWidget):
    def __init__(self, store, tasks, parent=None, manager=None):
        super().__init__(parent)
        self.store = store
        self.tasks = tasks
        self.manager = manager or RealDeviceManager(store)
        self.devices = {}
        self.busy = self.polling = self.closed = False
        self.current_key = None
        self.generation = 0
        self.info_attempted = self.apps_attempted = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 14)
        header = QHBoxLayout()
        brand = QLabel("真实设备 · USB")
        brand.setObjectName("brand")
        header.addWidget(brand)
        header.addStretch()
        self.sdk_button = action("选择 SDK", self.settings)
        self.refresh_button = action("刷新设备", self.refresh_devices, "primary")
        header.addWidget(self.sdk_button)
        header.addWidget(self.refresh_button)
        layout.addLayout(header)
        self.hint = QLabel("仅识别 USB 真机，不扫描网络、不控制模拟器；请在手机上自行确认 USB 调试授权。")
        self.hint.setWordWrap(True)
        self.hint.setObjectName("muted")
        layout.addWidget(self.hint)
        split = QSplitter()
        self.list = QListWidget()
        self.list.setMinimumWidth(230)
        self.list.currentItemChanged.connect(self.selection_changed)
        split.addWidget(self.list)
        body = QWidget()
        content = QVBoxLayout(body)
        content.setContentsMargins(22, 0, 0, 0)
        self.title = QLabel("连接真实安卓手机")
        self.title.setObjectName("title")
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        content.addWidget(self.title)
        self.state = QLabel()
        self.state.setObjectName("status")
        content.addWidget(self.state)
        controls = QHBoxLayout()
        self.mirror_button = action("屏幕控制", self.open_mirror, "primary")
        self.end_mirror_button = action("结束屏控", self.end_mirror)
        self.install_button = action("安装 APK", self.install_apk)
        self.screenshot_button = action("保存截图", self.save_screenshot)
        self.info_button = action("刷新信息", self.load_info)
        for widget in (self.mirror_button, self.end_mirror_button, self.install_button,
                       self.screenshot_button, self.info_button):
            controls.addWidget(widget)
        controls.addStretch()
        content.addLayout(controls)
        self.tabs = QTabWidget()
        overview = QWidget()
        overview_layout = QVBoxLayout(overview)
        self.details = QLabel()
        self.details.setTextFormat(Qt.TextFormat.PlainText)
        self.details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.details.setWordWrap(True)
        overview_layout.addWidget(self.details)
        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("屏控模式"))
        self.mirror_mode = QComboBox()
        self.mirror_mode.addItem("控制手机（鼠标 / 键盘输入）", False)
        self.mirror_mode.addItem("只读查看（不发送输入）", True)
        mode_row.addWidget(self.mirror_mode)
        mode_row.addStretch()
        overview_layout.addLayout(mode_row)
        self.warning = QLabel(
            "准备：开发者选项 → USB 调试 → 数据线连接 → 解锁手机并确认此电脑的 RSA 授权。\n"
            "unauthorized：等待手机授权；offline：检查线缆并重新连接。Windows 可能需要厂商 USB 驱动。\n"
            "屏控需要 scrcpy（macOS：brew install scrcpy），独立窗口打开；不自动同步剪贴板，不录音，"
            "不绕过锁屏或 FLAG_SECURE。部分厂商需用户手动启用额外的调试安全权限。\n"
            "退出 QUM 仅关闭其创建的屏控窗口，不关闭手机、不卸载应用，也不撤销 USB 授权。"
        )
        self.warning.setObjectName("muted")
        self.warning.setWordWrap(True)
        overview_layout.addWidget(self.warning)
        overview_layout.addStretch()
        self.tabs.addTab(overview, "设备信息")
        self.apps = APKListWidget()
        self.apps.refresh_button.clicked.connect(self.load_apps)
        self.apps.copy_requested.connect(self.copy_apk)
        self.tabs.addTab(self.apps, "已安装 APK")
        logs = QWidget()
        logs_layout = QVBoxLayout(logs)
        logs_controls = QHBoxLayout()
        self.logs_button = action("读取最近 200 行日志", self.load_logs)
        logs_controls.addWidget(self.logs_button)
        self.logs = QTextEdit()
        self.logs.setReadOnly(True)
        self.logs.document().setMaximumBlockCount(500)
        logs_controls.addWidget(action("清空显示", self.logs.clear))
        logs_controls.addStretch()
        logs_layout.addLayout(logs_controls)
        logs_layout.addWidget(self.logs)
        self.tabs.addTab(logs, "日志")
        self.tabs.currentChanged.connect(lambda _index: self.maybe_load_current())
        content.addWidget(self.tabs)
        split.addWidget(body)
        split.setStretchFactor(1, 1)
        split.setSizes([270, 800])
        layout.addWidget(split)
        self.message = QLabel()
        self.message.setObjectName("warning")
        self.message.setWordWrap(True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.message)
        self.render()
        self.timer = QTimer(self)
        self.timer.setInterval(4000)
        self.timer.timeout.connect(self.refresh_devices)
        self.timer.start()
        QTimer.singleShot(0, self.refresh_devices)

    def selected(self):
        item = self.list.currentItem()
        return self.devices.get(item.data(Qt.ItemDataRole.UserRole)) if item else None

    @staticmethod
    def key(device):
        return (device.serial, device.transport_id, device.state) if device else None

    def selection_changed(self, *_args):
        key = self.key(self.selected())
        if key != self.current_key:
            self.current_key = key
            self.generation += 1
            self.info_attempted = self.apps_attempted = False
            self.details.clear()
            self.apps.clear("设备已变化，请读取当前设备的应用列表")
            self.logs.clear()
            self.message.clear()
        self.render()
        self.maybe_load_current()

    def render(self):
        device = self.selected()
        enabled = bool(device and device.authorized and not self.busy)
        for item in (self.info_button, self.install_button, self.screenshot_button,
                     self.mirror_button, self.logs_button, self.apps.refresh_button):
            item.setEnabled(enabled)
        self.apps.set_copy_enabled(enabled)
        self.refresh_button.setEnabled(not self.busy and not self.polling)
        self.sdk_button.setEnabled(not self.busy)
        self.end_mirror_button.setEnabled(not self.busy and bool(self.manager.mirrors))
        self.title.setText(device.model if device else "连接真实安卓手机")
        self.state.setText(STATE_NAMES.get(device.state, device.state) if device else "未发现 USB 安卓手机")
        if device and not device.authorized:
            self.details.setText(f"序列号：{device.serial}\n\n状态：{self.state.text()}\n\n"
                                 "请在手机上完成 USB 调试授权。若已授权仍不可用，请刷新并检查 Platform-Tools。")
            self.apps.clear("手机未授权或不可用，不能读取应用列表")
        elif not device:
            self.details.setText("连接数据线并开启 USB 调试。手机授权后才会启用读取和屏控功能。\n\n"
                                 f"SDK：{self.manager.tools.root or '尚未配置，请选择 SDK'}")
            self.apps.clear("请先选择已授权的 USB 手机")

    def refresh_devices(self):
        if self.closed or self.busy or self.polling:
            return
        self.polling = True
        self.render()

        def done(result, error):
            self.polling = False
            selected = self.selected()
            serial = selected.serial if selected else None
            self.devices = {device.serial: device for device in (result or [])}
            self.list.blockSignals(True)
            self.list.clear()
            for device in self.devices.values():
                item = QListWidgetItem(f"{device.model}\n{device.serial} · {STATE_NAMES.get(device.state, device.state)}")
                item.setData(Qt.ItemDataRole.UserRole, device.serial)
                self.list.addItem(item)
                if device.serial == serial:
                    self.list.setCurrentItem(item)
            if not self.list.currentItem() and self.list.count():
                self.list.setCurrentRow(0)
            self.list.blockSignals(False)
            self.selection_changed()
            if error:
                self.message.setText("读取 USB 设备失败：" + error[-600:])

        self.tasks.submit(self.manager.list_devices, done)

    def operate(self, label, work, apply=None, failed=None):
        if self.busy or self.closed:
            return
        key, generation = self.current_key, self.generation
        self.busy = True
        self.message.setText(label + "…")
        self.render()

        def done(result, error):
            self.busy = False
            current = key == self.current_key and generation == self.generation and not self.closed
            if current:
                self.message.setText(("操作失败：" + error[-600:]) if error else label + "完成")
                if error and failed:
                    failed(error)
                elif not error and apply:
                    apply(result)
            self.render()
            self.maybe_load_current()

        self.tasks.submit(work, done)

    def maybe_load_current(self):
        device = self.selected()
        if self.closed or self.busy or not self.isVisible() or not device or not device.authorized:
            return
        if self.tabs.currentIndex() == 0 and not self.info_attempted:
            self.load_info()
        elif self.tabs.currentIndex() == 1 and not self.apps_attempted:
            self.load_apps()

    def on_activate(self):
        self.refresh_devices()
        self.maybe_load_current()

    def load_info(self):
        device = self.selected()
        if not device or not device.authorized or self.busy:
            return
        self.info_attempted = True

        def apply(values):
            lines = [f"{key}：{value or '—'}" for key, value in values.items()]
            lines.extend((f"序列号：{device.serial}", f"USB transport：{device.transport_id}"))
            self.details.setText("\n\n".join(lines))

        self.operate("读取设备信息", lambda: self.manager.device_info(device), apply)

    def load_apps(self):
        device = self.selected()
        if not device or not device.authorized or self.busy:
            return
        self.apps_attempted = True
        self.apps.clear("正在读取所选手机的应用列表…")
        self.operate("读取手机应用", lambda: self.manager.list_installed_apks(device), self.apps.set_apps,
                     lambda error: self.apps.status.setText("读取失败，请刷新重试：" + error[-500:]))

    def copy_apk(self, app):
        device = self.selected()
        if self.closed or self.busy or not device or not device.authorized or not self.apps.has_result:
            return
        key, generation = self.current_key, self.generation
        revision = self.apps.revision
        destination = choose_apk_destination(self, app)
        if not destination:
            return
        if (self.closed or self.busy or key != self.current_key or generation != self.generation
                or revision != self.apps.revision):
            self.message.setText("设备或应用列表已变化，请重新选择 APK")
            return
        self.operate("复制 APK", lambda: self.manager.copy_apk(device, app, destination),
                     lambda path: self.message.setText("APK 已复制：" + path))

    def install_apk(self):
        device = self.selected()
        if not device or not device.authorized:
            return
        path, _ = QFileDialog.getOpenFileName(self, "选择可信的 APK", "", "Android 安装包 (*.apk)")
        if path and self.confirm("安装到真实手机", f"将把 APK 安装到 {device.model}（{device.serial}）。同包名应用可能被更新。只安装可信来源，确定继续？"):
            def installed(_result):
                self.apps_attempted = False
                self.apps.clear("APK 已安装，请刷新应用列表")
            self.operate("安装 APK 到手机", lambda: self.manager.install_apk(device, path), installed)

    def save_screenshot(self):
        device = self.selected()
        if not device or not device.authorized:
            return
        filename = str(Path.home() / f"Pictures/QUM-phone-{datetime.now():%Y%m%d-%H%M%S}.png")
        path, _ = QFileDialog.getSaveFileName(self, "保存手机截图（可能包含个人信息）", filename, "PNG 图片 (*.png)")
        if path:
            self.operate("保存手机截图", lambda: self.manager.screenshot(device, path),
                         lambda result: self.message.setText(f"截图已保存：{result['path']}（{result['width']}×{result['height']}）"))

    def open_mirror(self):
        device = self.selected()
        if not device or not device.authorized:
            return
        readonly = self.mirror_mode.currentData()
        mode = "只读查看" if readonly else "鼠标 / 键盘控制"
        if self.confirm("打开手机屏幕", f"目标：{device.model}（{device.serial}）\n模式：{mode}\n"
                        "scrcpy 会在手机上运行临时服务（不安装应用），不录音、不自动同步剪贴板，也不绕过锁屏和系统权限。继续？"):
            self.operate("打开手机屏幕", lambda: self.manager.start_mirror(device, readonly))

    def end_mirror(self):
        device = self.selected()
        work = (lambda: self.manager.stop_mirror(device)) if device else self.manager.close_mirrors
        self.operate("结束本机屏控窗口（手机继续运行）", work)

    def load_logs(self):
        device = self.selected()
        if device and device.authorized and self.confirm("读取手机日志", "日志可能包含个人信息。仅在本机读取最近 200 行，不会清空手机日志或上传。继续？"):
            self.operate("读取手机日志", lambda: self.manager.read_logs(device), self.logs.setPlainText)

    def settings(self):
        android = getattr(self.window(), "android_panel", None)
        if android and (android.busy or android.active_devices()):
            self.message.setText("SDK 与模拟器页共享，请先关闭 Android 模拟器并等待操作完成，再切换 SDK")
            return
        if self.manager.mirrors:
            self.message.setText("请先结束 QUM 的屏控会话，再切换 SDK")
            return
        path = QFileDialog.getExistingDirectory(self, "选择包含 platform-tools 的 Android SDK 根目录",
                                                str(self.manager.tools.root or Path.home()))
        if path:
            try:
                tools = AndroidTools(path)
                tools.find("adb")
                self.store.save_android_sdk(path)
                self.manager.tools = tools
                if android:
                    android.manager.tools = AndroidTools(path)
                    android.refresh_environment()
            except (OSError, ValueError) as exc:
                self.message.setText(str(exc))
                return
            self.generation += 1
            self.info_attempted = self.apps_attempted = False
            self.refresh_devices()

    def confirm(self, title, text):
        return QMessageBox.question(self, title, text, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                    QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    def shutdown(self):
        self.closed = True
        self.timer.stop()
        self.manager.close_mirrors()
