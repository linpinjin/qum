"""Android-specific UI."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton,
    QSpinBox, QSplitter, QTabWidget, QTextEdit, QVBoxLayout, QWidget,
)

from .android import (
    BOOTING, AndroidConfig, AndroidManager, AndroidTools, effective_dns_servers,
    host_dns_servers, image_arch_label, native_abi, native_arch_label,
)
from .apk_list import APKListWidget, choose_apk_destination
from .manager import ERROR, RUNNING, STOPPED, UNKNOWN, VMStatus


GUIDE_URL = "https://developer.android.com/studio/run/managing-avds"


def action(text, handler, name=""):
    widget = QPushButton(text)
    widget.setObjectName(name)
    widget.clicked.connect(handler)
    return widget


def number(low, high, value, suffix=""):
    widget = QSpinBox()
    widget.setRange(low, high)
    widget.setValue(value)
    widget.setSuffix(suffix)
    return widget


class AndroidDialog(QDialog):
    def __init__(self, images, parent=None, config=None):
        super().__init__(parent)
        self.config = config or AndroidConfig.new(image=images[0] if images else "")
        self.setWindowTitle("配置 Android 设备" if config else f"创建 {native_arch_label()} Android 设备")
        self.resize(610, 500)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name = QLineEdit(self.config.name)
        self.image = QComboBox()
        self.image.addItems(images)
        if config:
            if self.image.findText(config.image) < 0:
                self.image.addItem(config.image)
            self.image.setCurrentText(config.image)
            self.image.setEnabled(False)
        self.memory = number(self.config.minimum_memory_mb, 32768, self.config.effective_memory_mb, " MiB")
        self.image.currentTextChanged.connect(self.update_memory_bounds)
        self.cpus = number(1, 32, self.config.cpus)
        self.disk_gb = number(2, 512, self.config.disk_gb, " GiB")
        if config:
            self.disk_gb.setEnabled(False)
        self.width = number(240, 3840, self.config.width, " px")
        self.height = number(320, 3840, self.config.height, " px")
        self.density = number(120, 640, self.config.density, " dpi")
        self.gpu = QComboBox()
        self.gpu.addItem("自动（推荐）", "auto")
        self.gpu.addItem("软件渲染（图形故障时尝试）", "software")
        self.gpu.setCurrentIndex(max(0, self.gpu.findData(self.config.gpu)))
        self.dns_mode = QComboBox()
        self.dns_mode.addItem("自动（默认：宿主使用代理 fake-IP 时改走公共 DNS）", "auto")
        self.dns_mode.addItem("跟随宿主 DNS（不传 -dns-server）", "host")
        self.dns_mode.addItem("自定义…", "custom")
        self.dns = QLineEdit()
        self.dns.setPlaceholderText("最多 4 个 IP，逗号分隔，如 1.1.1.1,8.8.8.8")
        current = (self.config.dns_server or "").strip()
        if current.lower() == "host":
            self.dns_mode.setCurrentIndex(1)
        elif current and current.lower() != "auto":
            self.dns_mode.setCurrentIndex(2)
            self.dns.setText(current)
        self.dns.setEnabled(self.dns_mode.currentData() == "custom")
        self.dns_mode.currentIndexChanged.connect(
            lambda _=0: self.dns.setEnabled(self.dns_mode.currentData() == "custom"))
        dns_box = QWidget()
        dns_layout = QVBoxLayout(dns_box)
        dns_layout.setContentsMargins(0, 0, 0, 0)
        dns_layout.addWidget(self.dns_mode)
        dns_layout.addWidget(self.dns)
        for label, widget in (("设备名称", self.name), (f"{native_arch_label()} 系统镜像", self.image),
                              ("内存", self.memory), ("CPU", self.cpus), ("磁盘空间", self.disk_gb),
                              ("宽度", self.width), ("高度", self.height), ("屏幕密度", self.density),
                              ("GPU", self.gpu), ("DNS", dns_box)):
            form.addRow(label, widget)
        layout.addLayout(form)
        hint = QLabel(
            f"使用官方 SDK 中已安装的 {native_abi()} 镜像，不使用 ISO 或手机刷机包。\n"
            "设备数据独立保存；默认 16 GiB 数据分区（创建时可自定义），每次冷启动，不自动加载或保存快照。\n"
            "仅支持宿主原生架构（ARM64 宿主运行 arm64-v8a，x86_64 宿主运行 x86_64）。摄像头、录音和音频默认关闭；不会自动安装 Google Play。\n"
            "当前引擎：API 37 及以上至少 4096 MiB，API 36 至少 2560 MiB；更小的设置会被自动提高。"
            f"\nDNS 选择自动时：{self.dns_hint()}。"
        )
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        layout.addWidget(hint)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存" if config else "创建")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def dns_hint(self):
        value = effective_dns_servers(replace(self.config, dns_server=""), host_dns_servers())
        return f"使用 {value}" if value else "跟随宿主 DNS"

    def dns_value(self):
        mode = self.dns_mode.currentData()
        if mode == "host":
            return "host"
        if mode == "custom":
            return self.dns.text().strip()
        return ""

    def update_memory_bounds(self, image):
        selected = replace(self.config, image=image)
        self.memory.setMinimum(selected.minimum_memory_mb)

    def save(self):
        if self.dns_mode.currentData() == "custom" and not self.dns.text().strip():
            QMessageBox.warning(self, "Android 配置无效", "请填写自定义 DNS，或改选其他 DNS 模式")
            return
        config = replace(self.config, name=self.name.text().strip(), image=self.image.currentText(),
                         memory_mb=self.memory.value(), cpus=self.cpus.value(), disk_gb=self.disk_gb.value(),
                         width=self.width.value(), height=self.height.value(), density=self.density.value(),
                         gpu=self.gpu.currentData(), dns_server=self.dns_value())
        try:
            config.validate()
        except ValueError as exc:
            QMessageBox.warning(self, "Android 配置无效", str(exc))
            return
        self.config = config
        self.accept()


class AndroidPanel(QWidget):
    def __init__(self, store, tasks, parent=None, manager=None):
        super().__init__(parent)
        self.store = store
        self.tasks = tasks
        self.manager = manager or AndroidManager(store, AndroidTools(store.settings().get("android_sdk", "")))
        self.devices = {}
        self.states = {}
        self.images = []
        self.busy = False
        self.polling = False
        self.closed = False
        self.apks_device_id = None
        self.apks_generation = 0
        self.apks_attempted = False
        self.apks_has_result = False
        self.apks_was_running = False
        self.apks_user_id = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 14)
        header = QHBoxLayout()
        title = QLabel(f"Android · {native_arch_label()}")
        title.setObjectName("brand")
        header.addWidget(title)
        header.addStretch()
        self.sdk_button = action("选择 SDK", self.settings)
        self.refresh_button = action("刷新环境", self.refresh_environment)
        self.new_button = action("＋ 创建 Android", self.create_device, "primary")
        for widget in (self.sdk_button, self.refresh_button, self.new_button):
            header.addWidget(widget)
        layout.addLayout(header)
        self.environment_label = QLabel("正在检查 Android SDK…")
        self.environment_label.setTextFormat(Qt.TextFormat.PlainText)
        self.environment_label.setWordWrap(True)
        self.environment_label.setObjectName("muted")
        layout.addWidget(self.environment_label)
        split = QSplitter()
        self.list = QListWidget()
        self.list.setMinimumWidth(220)
        self.list.currentItemChanged.connect(self.selection_changed)
        split.addWidget(self.list)
        right = QWidget()
        content = QVBoxLayout(right)
        content.setContentsMargins(22, 0, 0, 0)
        self.title = QLabel("准备 Android 环境")
        self.title.setObjectName("title")
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        content.addWidget(self.title)
        self.status_label = QLabel()
        self.status_label.setObjectName("status")
        content.addWidget(self.status_label)
        controls = QHBoxLayout()
        self.start_button = action("▶ 启动", self.start_device, "primary")
        self.stop_button = action("关闭模拟器", self.stop_device)
        self.reboot_button = action("重启 Android", self.reboot_device)
        self.force_button = action("强制停止", self.force_device, "danger")
        self.apk_button = action("安装 APK", self.install_apk)
        for widget in (self.start_button, self.stop_button, self.reboot_button, self.force_button, self.apk_button):
            controls.addWidget(widget)
        controls.addStretch()
        content.addLayout(controls)
        tabs = self.tabs = QTabWidget()
        overview = QWidget()
        overview_layout = QVBoxLayout(overview)
        self.details = QLabel()
        self.details.setTextFormat(Qt.TextFormat.PlainText)
        self.details.setWordWrap(True)
        self.details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        overview_layout.addWidget(self.details)
        self.warning = QLabel()
        self.warning.setTextFormat(Qt.TextFormat.PlainText)
        self.warning.setWordWrap(True)
        self.warning.setObjectName("warning")
        overview_layout.addWidget(self.warning)
        hint = QLabel(
            "官方 Emulator 会打开独立的 Android 窗口，首次启动可能需要数分钟。\n"
            "「运行中」表示 sys.boot_completed=1，之后才能安装 APK。\n"
            "本页只控制 QUM 创建的设备，不操作手机或 Android Studio 的已有 AVD。"
        )
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        overview_layout.addWidget(hint)
        overview_layout.addWidget(action("打开官方 SDK / AVD 安装说明", lambda: QDesktopServices.openUrl(QUrl(GUIDE_URL))))
        overview_layout.addStretch()
        secondary = QHBoxLayout()
        self.edit_button = action("配置设备", self.edit_device)
        self.folder_button = action("打开设备目录", self.open_folder)
        self.delete_button = action("删除设备", self.delete_device, "danger")
        secondary.addWidget(self.edit_button)
        secondary.addWidget(self.folder_button)
        secondary.addStretch()
        secondary.addWidget(self.delete_button)
        overview_layout.addLayout(secondary)
        tabs.addTab(overview, "设备概览")
        logs = QWidget()
        logs_layout = QVBoxLayout(logs)
        logs_layout.addWidget(action("刷新日志", self.refresh_logs))
        self.logs = QTextEdit()
        self.logs.setReadOnly(True)
        logs_layout.addWidget(self.logs)
        tabs.addTab(logs, "Emulator 日志")
        self.diagnostics = QTextEdit()
        self.diagnostics.setReadOnly(True)
        tabs.addTab(self.diagnostics, "SDK 检查")
        self.apk_list = APKListWidget()
        self.apks_refresh_button = self.apk_list.refresh_button
        self.apks_search = self.apk_list.search
        self.apks_type = self.apk_list.category
        self.apks_table = self.apk_list.table
        self.apks_status = self.apk_list.status
        self.apks_refresh_button.clicked.connect(self.refresh_installed_apks)
        self.apk_list.copy_requested.connect(self.copy_apk)
        self.apks_tab_index = tabs.addTab(self.apk_list, "已安装 APK")
        tabs.currentChanged.connect(self.tab_changed)
        content.addWidget(tabs)
        split.addWidget(right)
        split.setStretchFactor(1, 1)
        split.setSizes([270, 800])
        layout.addWidget(split)
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setObjectName("muted")
        layout.addWidget(self.message)
        self.reload()
        self.timer = QTimer(self)
        self.timer.setInterval(5000)
        self.timer.timeout.connect(self.poll)
        self.timer.start()
        QTimer.singleShot(0, self.refresh_environment)

    def selected(self):
        item = self.list.currentItem()
        return self.devices.get(item.data(Qt.ItemDataRole.UserRole)) if item else None

    def selection_changed(self, *_args):
        config = self.selected()
        device_id = config.id if config else None
        if device_id != self.apks_device_id:
            self.apks_device_id = device_id
            self.apks_was_running = False
            self.clear_installed_apks()
        self.render()
        self.refresh_logs()
        self.maybe_refresh_installed_apks()

    def reload(self, select_id=None):
        previous = self.selected()
        select_id = select_id or (previous.id if previous else None)
        self.devices = {config.id: config for config in self.manager.list_devices()}
        self.list.blockSignals(True)
        self.list.clear()
        for config in self.devices.values():
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, config.id)
            self.list.addItem(item)
            if config.id == select_id:
                self.list.setCurrentItem(item)
        if self.list.count() and not self.list.currentItem():
            self.list.setCurrentRow(0)
        self.list.blockSignals(False)
        self.selection_changed()
        if self.manager.warnings:
            QMessageBox.warning(self, "Android 配置读取异常", "\n".join(self.manager.warnings))

    def render(self):
        config = self.selected()
        for index in range(self.list.count()):
            item = self.list.item(index)
            current = self.devices[item.data(Qt.ItemDataRole.UserRole)]
            state = self.states.get(current.id, VMStatus("检测中")).state
            item.setText(f"{current.name}\n{state}  ·  {image_arch_label(current.image)}")
        state = self.states.get(config.id, VMStatus("检测中")) if config else VMStatus(STOPPED)
        stopped = state.state in (STOPPED, ERROR)
        enabled = config is not None and not self.busy
        self.start_button.setEnabled(enabled and stopped)
        self.edit_button.setEnabled(enabled and stopped)
        self.delete_button.setEnabled(enabled and stopped)
        self.stop_button.setEnabled(enabled and state.state in (RUNNING, BOOTING, UNKNOWN))
        self.force_button.setEnabled(enabled and state.state in (RUNNING, BOOTING, UNKNOWN))
        self.reboot_button.setEnabled(enabled and state.state == RUNNING)
        self.apk_button.setEnabled(enabled and state.state == RUNNING)
        self.folder_button.setEnabled(config is not None)
        self.new_button.setEnabled(not self.busy and bool(self.images))
        self.sdk_button.setEnabled(not self.busy)
        self.refresh_button.setEnabled(not self.busy)
        self.title.setText(config.name if config else "准备 Android 环境")
        self.status_label.setText(state.state if config else f"安装 SDK 与 {native_arch_label()} 系统镜像后创建设备")
        dns = effective_dns_servers(config, host_dns_servers()) if config else ""
        self.details.setText(
            f"系统镜像    {config.image}\n\n内存        {config.effective_memory_mb} MiB\n\n"
            f"CPU         {config.cpus} 核\n\n磁盘        {config.disk_gb} GiB\n\n"
            f"屏幕        {config.width} × {config.height} · {config.density} dpi\n\n"
            f"GPU         {config.gpu}\n\nDNS         {dns or '跟随宿主'}\n\nAVD         {config.avd_name}"
            if config else
            "1. 安装 Android Studio，打开 SDK Manager（或使用「设置 → 运行环境…」一键安装）。\n\n"
            "2. 安装 Android Emulator、Platform-Tools、Command-line Tools (latest)。\n\n"
            f"3. 勾选 Show Package Details，安装所需 API 的 {native_abi()} System Image。\n\n"
            "4. 在本页选择 SDK 根目录，刷新后点击「创建 Android」。\n\n"
            "SDK 许可需由你阅读并接受；QUM 不自动下载或接受许可。"
        )
        warnings = [state.detail[-2500:]] if state.detail else []
        if config and config.minimum_memory_mb >= 4096:
            warnings.append("Android 17 / API 37 至少使用 4 GiB 来宾内存；当前 Emulator 还可能建议主机有 16 GiB。"
                            "降低 CPU、分辨率不能取消这一内存下限；Android 16 在当前引擎下最低 2.5 GiB，比 API 37 更轻。")
        if config and config.memory_mb < config.minimum_memory_mb:
            warnings.append(f"旧配置请求 {config.memory_mb} MiB，但有效配置为 {config.effective_memory_mb} MiB。")
        if config and dns and not config.dns_server:
            warnings.append(f"宿主 DNS 属于代理软件的 fake-IP 段（198.18.0.0/15），伪地址会被回收复用，"
                            f"游戏/下载容易连到错误地址。QUM 已让 Emulator 使用 {dns}；可在设备配置的 DNS 中覆盖。")
        if not config:
            warnings.append("Google Play、DRM 与部分游戏的兼容性不保证。")
        self.warning.setText("\n".join(warnings))
        running = config is not None and state.state == RUNNING
        self.apks_refresh_button.setEnabled(enabled and running)
        self.apk_list.set_copy_enabled(enabled and running)
        if not running:
            if self.apks_was_running or self.apks_has_result:
                self.clear_installed_apks()
            self.apks_status.setText("请先选择 Android 设备" if not config else "设备未启动完成，请启动后再读取应用列表")
        self.apks_was_running = running

    def operate(self, label, work, success=None, failure=None):
        if self.busy or self.closed:
            return
        self.busy = True
        self.message.setText(label + "…")
        self.render()

        def done(result, error):
            self.busy = False
            if error:
                self.message.setText("操作失败：" + error[-600:])
                if failure:
                    failure(error)
                else:
                    QMessageBox.warning(self, "Android 操作失败", error[-1500:])
            else:
                self.message.setText(label + "完成")
                if success:
                    success(result)
            self.render()
            self.poll()

        self.tasks.submit(work, done)

    def refresh_environment(self):
        if self.busy:
            return
        if self.manager.tools.root is None:
            self.manager.tools = AndroidTools(self.store.settings().get("android_sdk", ""))

        def done(result):
            text, self.images = result
            self.diagnostics.setPlainText(text)
            self.environment_label.setText(f"SDK：{self.manager.tools.root or '未找到，请选择 SDK'}   ·   SDK 中可用 {native_arch_label()} 镜像：{len(self.images)} 个")

        self.operate("检查 SDK", self.manager.tools.diagnostics, done)

    def poll(self):
        if self.busy or self.polling or self.closed:
            return
        self.polling = True
        snapshot = list(self.devices.values())

        def work():
            result = {}
            for config in snapshot:
                try:
                    result[config.id] = self.manager.status(config)
                except Exception as exc:
                    result[config.id] = VMStatus(UNKNOWN, str(exc))
            return result

        def done(result, error):
            self.polling = False
            if result is not None:
                self.states.update(result)
            if error:
                self.message.setText(error)
            self.render()
            self.maybe_refresh_installed_apks()

        self.tasks.submit(work, done)

    def settings(self):
        physical = getattr(self.window(), "real_device_panel", None)
        if physical and (physical.busy or physical.manager.mirrors):
            QMessageBox.warning(self, "请先结束真机操作", "SDK 设置与真实设备页共享，请先结束安装 / 读取操作和屏控会话。")
            return
        if self.active_devices():
            QMessageBox.warning(self, "请先关闭 Android", "存在运行中、待检测或连接异常的设备，暂不能切换 SDK。")
            return
        path = QFileDialog.getExistingDirectory(self, "选择 Android SDK 根目录", str(self.manager.tools.root or Path.home()))
        if path:
            try:
                self.store.save_android_sdk(path)
                self.manager.tools = AndroidTools(path)
                if physical:
                    physical.manager.tools = AndroidTools(path)
                    physical.refresh_devices()
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, "SDK 设置失败", str(exc))
                return
            self.refresh_environment()

    def create_device(self):
        dialog = AndroidDialog(self.images, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            config = dialog.config
            self.operate("创建 AVD", lambda: self.manager.create(config), lambda _result: self.reload(config.id))

    def edit_device(self):
        config = self.selected()
        if config:
            dialog = AndroidDialog(self.images, self, config)
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self.operate("保存配置", lambda: self.manager.update(dialog.config), lambda _result: self.reload(config.id))

    def start_device(self):
        config = self.selected()
        if config:
            self.operate("启动 Emulator（Android 正在后台引导）", lambda: self.manager.start(config))

    def stop_device(self):
        config = self.selected()
        if config:
            self.operate("关闭模拟器", lambda: self.manager.stop(config))

    def reboot_device(self):
        config = self.selected()
        if config and self.confirm("重启 Android", "将重启所选 Android，未保存的数据可能丢失。继续？"):
            self.operate("重启 Android", lambda: self.manager.reboot(config))

    def force_device(self):
        config = self.selected()
        if config and self.confirm("强制停止", "强制停止可能损坏设备数据。恢复的设备只会在通过 AVD 名称校验后请求退出。继续？"):
            self.operate("强制停止", lambda: self.manager.force_stop(config))

    def install_apk(self):
        config = self.selected()
        if not config:
            return
        path, _ = QFileDialog.getOpenFileName(self, "选择可信的 APK", "", "Android 安装包 (*.apk)")
        if path and self.confirm("安装 APK", "将安装所选 APK；同包名应用可能被更新。只安装可信来源的应用，继续？"):
            def installed(_result):
                if self.selected() and self.selected().id == config.id:
                    self.clear_installed_apks("APK 已安装，将在打开列表时重新读取")
            self.operate("安装 APK", lambda: self.manager.install_apk(config, path), installed)

    def delete_device(self):
        config = self.selected()
        if config and self.confirm("永久删除 Android", f"永久删除「{config.name}」及其应用和用户数据？不会删除 SDK 镜像或其他 AVD。"):
            def done(_result):
                self.states.pop(config.id, None)
                self.reload()
            self.operate("删除设备", lambda: self.manager.delete(config), done)

    def open_folder(self):
        config = self.selected()
        if config:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.manager.directory(config))))

    def refresh_logs(self):
        config = self.selected()
        try:
            self.logs.setPlainText(self.manager.log_tail(config) if config else "")
        except OSError as exc:
            self.logs.setPlainText(str(exc))

    def tab_changed(self, index):
        self.refresh_logs()
        if index == self.apks_tab_index:
            self.refresh_installed_apks()

    def clear_installed_apks(self, message="尚未读取应用列表"):
        self.apks_generation += 1
        self.apks_attempted = False
        self.apks_has_result = False
        self.apks_user_id = None
        self.apk_list.clear(message)

    def maybe_refresh_installed_apks(self):
        if self.tabs.currentIndex() == self.apks_tab_index and not self.apks_attempted:
            self.refresh_installed_apks()

    def refresh_installed_apks(self):
        config = self.selected()
        if (self.busy or self.closed or not config
                or self.states.get(config.id, VMStatus(STOPPED)).state != RUNNING):
            return
        self.clear_installed_apks("正在读取已安装应用…")
        self.apks_attempted = True
        generation = self.apks_generation

        def current_request():
            selected = self.selected()
            return (not self.closed and selected is not None and selected.id == config.id
                    and generation == self.apks_generation)

        def done(apps):
            if not current_request():
                return  # A different device was selected while adb was running.
            self.apk_list.set_apps(apps)
            self.apks_has_result = True
            self.apks_user_id = apps[0].user_id if apps else None
            self.filter_installed_apks()

        def failed(error):
            if current_request():
                self.apks_status.setText("读取失败，请重试：" + error[-600:])

        self.operate("读取已安装 APK", lambda: self.manager.list_installed_apks(config), done, failure=failed)

    def copy_apk(self, app):
        config = self.selected()
        if (self.busy or self.closed or not config or not self.apk_list.has_result
                or self.states.get(config.id, VMStatus(STOPPED)).state != RUNNING):
            return
        generation = self.apks_generation
        destination = choose_apk_destination(self, app)
        if not destination:
            return
        selected = self.selected()
        if (self.busy or self.closed or not selected or selected.id != config.id
                or generation != self.apks_generation
                or self.states.get(config.id, VMStatus(STOPPED)).state != RUNNING):
            self.message.setText("设备或应用列表已变化，请重新选择 APK")
            return

        def copied(path):
            if self.selected() and self.selected().id == config.id and generation == self.apks_generation:
                self.message.setText("APK 已复制：" + path)

        self.operate("复制 APK", lambda: self.manager.copy_apk(config, app, destination), copied)

    def filter_installed_apks(self, *_args):
        self.apk_list.filter_rows()

    def confirm(self, title, text):
        return QMessageBox.question(self, title, text, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                    QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    def active_devices(self):
        return [config for config in self.devices.values()
                if self.states.get(config.id, VMStatus(UNKNOWN)).state not in (STOPPED, ERROR)]

    def stop_polling(self):
        self.closed = True
        self.timer.stop()
