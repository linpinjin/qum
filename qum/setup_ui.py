"""设置对话框：检查并引导安装 Android 运行环境。"""
from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QVBoxLayout,
)

from . import setup as env


class Bridge(QObject):
    log = Signal(str)
    progress = Signal(int, int)
    finished = Signal(bool, str)


class SetupDialog(QDialog):
    """on_changed(path: str) 在 SDK 内容或路径变化后调用，由主窗口同步各页面。"""

    def __init__(self, store, sdk_root, on_changed, parent=None):
        super().__init__(parent)
        self.store = store
        self.on_changed = on_changed
        self.sdk = Path(sdk_root) if sdk_root else env.default_sdk_dir()
        self.items = []
        self.running = False
        self.cancel = threading.Event()
        self.bridge = Bridge(self)
        self.bridge.log.connect(self.append_log)
        self.bridge.progress.connect(self.set_progress)
        self.bridge.finished.connect(self.job_finished)
        self.rows = {}
        self.setWindowTitle("设置 · 运行环境")
        self.resize(780, 720)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        title = QLabel("运行环境")
        title.setObjectName("title")
        layout.addWidget(title)
        intro = QLabel(f"QUM 需要 Java、Android SDK 组件和一个 {env.native_arch_label()}（{env.native_abi()}）系统镜像才能运行模拟器。"
                       "下面显示当前安装情况，缺少的项目可以逐项安装，或一键装齐。")
        intro.setWordWrap(True)
        intro.setObjectName("muted")
        layout.addWidget(intro)

        path_row = QHBoxLayout()
        path_row.addWidget(QLabel("SDK 目录"))
        self.path_edit = QLineEdit(str(self.sdk))
        self.path_edit.setReadOnly(True)
        path_row.addWidget(self.path_edit, 1)
        self.browse_button = QPushButton("选择…")
        self.browse_button.clicked.connect(self.choose_sdk)
        path_row.addWidget(self.browse_button)
        layout.addLayout(path_row)

        self.card = QFrame()
        self.card.setObjectName("card")
        self.grid = QGridLayout(self.card)
        self.grid.setContentsMargins(16, 14, 16, 14)
        self.grid.setHorizontalSpacing(12)
        self.grid.setVerticalSpacing(10)
        self.grid.setColumnStretch(1, 1)
        layout.addWidget(self.card)

        self.image_combo = QComboBox()
        for label, package in env.image_choices():
            self.image_combo.addItem(label, package)

        license_row = QHBoxLayout()
        self.license_box = QCheckBox("我已阅读并接受 Android SDK 许可协议")
        license_row.addWidget(self.license_box)
        link = QPushButton("查看协议")
        link.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(env.LICENSE_URL)))
        license_row.addWidget(link)
        license_row.addStretch()
        layout.addLayout(license_row)

        actions = QHBoxLayout()
        self.install_all_button = QPushButton("一键安装全部缺失项")
        self.install_all_button.setObjectName("primary")
        self.install_all_button.clicked.connect(self.install_all)
        self.refresh_button = QPushButton("重新检查")
        self.refresh_button.clicked.connect(self.refresh)
        self.cancel_button = QPushButton("取消安装")
        self.cancel_button.clicked.connect(self.cancel_install)
        self.cancel_button.setEnabled(False)
        actions.addWidget(self.install_all_button)
        actions.addWidget(self.refresh_button)
        actions.addWidget(self.cancel_button)
        actions.addStretch()
        layout.addLayout(actions)

        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setTextVisible(True)
        self.bar.setFormat("%p%")
        self.bar.setFixedHeight(18)
        layout.addWidget(self.bar)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)
        self.log_view.setPlaceholderText("安装日志")
        layout.addWidget(self.log_view, 1)
        close_row = QHBoxLayout()
        close_row.addStretch()
        self.close_button = QPushButton("关闭")
        self.close_button.clicked.connect(self.close)
        close_row.addWidget(self.close_button)
        layout.addLayout(close_row)
        self.refresh()

    # -------------------------------------------------------------- 检查 / 渲染
    def refresh(self):
        self.items = env.check(self.sdk)
        while self.grid.count():
            widget = self.grid.takeAt(0).widget()
            if widget is self.image_combo:
                widget.setParent(None)
            elif widget:
                widget.setParent(None)
                widget.deleteLater()
        self.rows = {}
        for row, item in enumerate(self.items):
            mark = QLabel("✓" if item.ok else ("✗" if item.required else "○"))
            mark.setStyleSheet("font-size: 18px; font-weight: 700; background: transparent; color: "
                               + ("#6ee7b7" if item.ok else "#fca5a5" if item.required else "#94a3b8"))
            mark.setFixedWidth(22)
            text = QLabel(f"<b>{item.label}</b><br><span style='color:#94a3b8'>{self._escape(item.detail)}</span>")
            text.setTextFormat(Qt.TextFormat.RichText)
            text.setWordWrap(True)
            text.setStyleSheet("background: transparent;")
            self.grid.addWidget(mark, row, 0)
            self.grid.addWidget(text, row, 1)
            if item.key == "image":
                self.grid.addWidget(self.image_combo, row, 2)
            if item.key != "arch":
                button = QPushButton("重新安装" if item.ok else "安装")
                button.clicked.connect(lambda _checked=False, key=item.key: self.install_one(key))
                reason = env.blocked_reason(item.key, self.items)
                button.setToolTip(reason)
                button.setEnabled(not self.running and not reason)
                if item.ok and item.key == "image":
                    button.setText("再安装一个")
                self.grid.addWidget(button, row, 3)
                self.rows[item.key] = button
        missing = [item for item in self.items if item.required and not item.ok]
        if not env.is_supported_arch():
            self.summary.setText("当前宿主架构不支持原生模拟器：模拟器不可用，但仍可使用「真实设备」功能。")
        elif missing:
            self.summary.setText("还缺少：" + "、".join(item.label for item in missing))
        else:
            self.summary.setText("✓ 环境已就绪，可以创建并启动 Android 模拟器。")
        self.install_all_button.setEnabled(not self.running and bool(missing))
        self.browse_button.setEnabled(not self.running)
        self.refresh_button.setEnabled(not self.running)
        self.close_button.setEnabled(not self.running)

    @staticmethod
    def _escape(text):
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def choose_sdk(self):
        path = QFileDialog.getExistingDirectory(self, "选择 Android SDK 目录（可选择一个空目录用于新安装）", str(self.sdk))
        if path:
            self.sdk = Path(path)
            self.path_edit.setText(path)
            self.refresh()

    # -------------------------------------------------------------- 任务
    def append_log(self, text):
        self.log_view.appendPlainText(text)

    def set_progress(self, done, total):
        if total > 0:
            self.bar.setRange(0, 100)
            value = min(100, max(0, int(done * 100 / total)))
            self.bar.setValue(value)
            if self.running:
                self.summary.setText(f"正在安装，请保持网络畅通…（{value}%）")
        else:
            self.bar.setRange(0, 0)
            if self.running:
                self.summary.setText("正在安装，请保持网络畅通…")

    def need_license(self):
        if self.license_box.isChecked():
            return True
        QMessageBox.information(self, "需要确认许可", "请先阅读并勾选 Android SDK 许可协议，QUM 不会代你自动接受。")
        return False

    def cancel_install(self):
        self.cancel.set()
        self.cancel_button.setEnabled(False)
        self.summary.setText("正在取消…")

    def install_all(self):
        missing = [item.key for item in self.items if item.required and not item.ok and item.key != "arch"]
        if missing:
            self.start(missing)

    def install_one(self, key):
        self.start([key])

    def start(self, keys):
        if self.running:
            return
        sdk_keys = {"cmdline", "platform-tools", "emulator", "image"}
        if sdk_keys & set(keys) and not self.need_license():
            return
        package = self.image_combo.currentData()
        accept = self.license_box.isChecked()
        sdk = self.sdk
        avd_home = self.store.root / "android/avds"
        self.cancel.clear()
        self.running = True
        self.log_view.clear()
        self.bar.setRange(0, 0)
        for button in self.rows.values():
            button.setEnabled(False)
        self.install_all_button.setEnabled(False)
        self.browse_button.setEnabled(False)
        self.refresh_button.setEnabled(False)
        self.close_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.summary.setText("正在安装，请保持网络畅通…")
        bridge = self.bridge
        ctx = env.Context(bridge.log.emit, bridge.progress.emit, self.cancel)

        def work():
            message = ""
            try:
                if "java" in keys:
                    env.install_java(ctx)
                if "cmdline" in keys:
                    env.install_cmdline(ctx, sdk)
                packages = [p for key, p in (("platform-tools", "platform-tools"), ("emulator", "emulator"),
                                             ("image", package)) if key in keys]
                if packages:
                    env.sdkmanager_install(ctx, sdk, packages, accept, avd_home)
                if "scrcpy" in keys and not env.install_scrcpy(ctx):
                    message = "open-scrcpy"
                bridge.finished.emit(True, message)
            except env.Cancelled:
                bridge.finished.emit(False, "已取消")
            except Exception as exc:
                bridge.finished.emit(False, str(exc) or type(exc).__name__)

        threading.Thread(target=work, name="qum-setup", daemon=True).start()

    def job_finished(self, ok, message):
        self.running = False
        self.cancel_button.setEnabled(False)
        self.bar.setRange(0, 100)
        self.bar.setValue(100 if ok else 0)
        if ok and message == "open-scrcpy":
            self.append_log("无法自动安装 scrcpy，已打开官方下载页面。")
            QDesktopServices.openUrl(QUrl(env.SCRCPY_URL))
        elif not ok:
            self.append_log("✗ " + message)
        self.apply()
        self.refresh()
        if not ok:
            self.summary.setText("✗ 安装未完成：" + message[:300])

    def apply(self):
        """安装可能改变了 SDK 内容：保存路径并通知各页面重新读取。"""
        if self.sdk.is_dir():
            try:
                self.store.save_android_sdk(str(self.sdk))
            except (OSError, ValueError) as exc:
                self.append_log(f"保存 SDK 路径失败：{exc}")
                return
            self.on_changed(str(self.sdk))
        else:
            self.on_changed(self.store.settings().get("android_sdk", ""))

    def closeEvent(self, event):
        if self.running:
            event.ignore()
            return
        super().closeEvent(event)

    def reject(self):
        if not self.running:
            super().reject()
