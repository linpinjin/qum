from __future__ import annotations

import itertools
import sys
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtGui import QAction, QIcon, QKeySequence
from PySide6.QtWidgets import QApplication, QMainWindow, QMessageBox, QTabWidget

from . import __version__
from .android import native_arch_label
from .model import host_arch
from .storage import Store


STYLE = """
QWidget { background: #111827; color: #e5e7eb; font-size: 13px; }
QMainWindow, QDialog { background: #111827; }
QLabel#brand { font-size: 26px; font-weight: 700; color: #93c5fd; }
QLabel#title { font-size: 25px; font-weight: 650; }
QLabel#muted { color: #94a3b8; }
QLabel#warning { color: #fbbf24; }
QLabel#status { color: #6ee7b7; font-weight: 600; }
QFrame#card { border: 1px solid #334155; border-radius: 10px; background: #172033; }
QFrame#card QLabel { background: transparent; }
QPushButton { background: #263449; border: 1px solid #3b4b63; border-radius: 6px;
              padding: 8px 13px; }
QPushButton:hover { background: #354663; }
QPushButton:disabled { color: #64748b; border-color: #263449; }
QPushButton#primary { background: #2563eb; border-color: #3b82f6; color: white; }
QPushButton#primary:hover { background: #1d4ed8; }
QPushButton#danger { color: #fca5a5; }
QPushButton#primary:disabled { background: #1e3154; border-color: #263449; color: #64748b; }
QPushButton#danger:disabled { color: #64748b; }
QListWidget { background: #172033; border: 1px solid #334155; border-radius: 8px; padding: 5px; }
QListWidget::item { padding: 12px 8px; border-radius: 5px; }
QListWidget::item:selected { background: #264879; color: white; }
QTableWidget { background: #0f172a; alternate-background-color: #172033;
               gridline-color: #334155; border: 1px solid #334155;
               selection-background-color: #264879; }
QHeaderView::section { background: #263449; color: #e5e7eb; padding: 7px; border: 1px solid #334155; }
QLineEdit, QSpinBox, QComboBox, QTextEdit { background: #0f172a; border: 1px solid #334155;
                                        border-radius: 5px; padding: 7px; }
QLineEdit:focus, QSpinBox:focus, QComboBox:focus { border-color: #60a5fa; }
QTabWidget::pane { border: 1px solid #334155; border-radius: 5px; }
QTabBar::tab { padding: 10px 18px; background: #172033; }
QTabBar::tab:selected { color: #93c5fd; background: #263449; }
QScrollArea { border: none; }
QMenuBar { background: #111827; color: #e5e7eb; border-bottom: 1px solid #1e293b; }
QMenuBar::item:selected { background: #263449; }
QMenu { background: #172033; color: #e5e7eb; border: 1px solid #334155; }
QMenu::item:selected { background: #264879; }
QProgressBar { background: #0f172a; border: 1px solid #334155; border-radius: 4px; }
QProgressBar::chunk { background: #3b82f6; border-radius: 3px; }
QStatusBar { color: #94a3b8; }
QToolTip { background: #263449; color: white; border: 1px solid #475569; }
"""


class TaskSignals(QObject):
    done = Signal(int, object, str)


class TaskRunner(QObject):
    def __init__(self, parent):
        super().__init__(parent)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="qum")
        self.signals = TaskSignals(self)
        self.signals.done.connect(self.complete)
        self.callbacks = {}
        self.sequence = itertools.count()

    def submit(self, work, callback):
        token = next(self.sequence)
        self.callbacks[token] = callback

        def run():
            try:
                result, error = work(), ""
            except Exception as exc:
                result, error = None, str(exc) or type(exc).__name__
            self.signals.done.emit(token, result, error)

        self.pool.submit(run)

    def complete(self, token, result, error):
        callback = self.callbacks.pop(token, None)
        if callback:
            callback(result, error)


class MainWindow(QMainWindow):
    ANDROID_TAB = 0
    DEVICES_TAB = 1

    def __init__(self, store: Store):
        super().__init__()
        self.store = store
        self.tasks = TaskRunner(self)
        self.busy = False
        self.exiting = False
        self.setWindowTitle(f"QUM · Android 管理器 {__version__}")
        self.setWindowIcon(QIcon(str(icon_path())))
        self.resize(1120, 760)
        self.setMinimumSize(880, 600)
        from .android_ui import AndroidPanel
        from .real_device_ui import RealDevicePanel
        self.android_panel = AndroidPanel(store, self.tasks, self)
        self.real_device_panel = RealDevicePanel(store, self.tasks, self)
        self.workspaces = QTabWidget()
        self.workspaces.addTab(self.android_panel, f"Android · {native_arch_label()}")
        self.workspaces.addTab(self.real_device_panel, "真实设备")
        self.workspaces.currentChanged.connect(
            lambda index: self.real_device_panel.on_activate() if index == self.DEVICES_TAB else None)
        self.settings_action = QAction("运行环境…", self)
        self.settings_action.setShortcut(QKeySequence("Ctrl+,"))
        self.settings_action.setMenuRole(QAction.MenuRole.NoRole)  # macOS 下保留在「设置」菜单，不被挪进应用菜单
        self.settings_action.triggered.connect(self.open_settings)
        self.menuBar().addMenu("设置").addAction(self.settings_action)
        self.setCentralWidget(self.workspaces)
        self.statusBar().showMessage(f"主机架构：{host_arch()}  ·  数据目录：{store.root}")

    def operate(self, label, work, success=None, failure=None):
        if self.busy:
            return
        self.busy = True
        self.android_panel.setEnabled(False)
        self.real_device_panel.setEnabled(False)
        self.statusBar().showMessage(label + "…")

        def done(result, error):
            self.busy = False
            self.android_panel.setEnabled(True)
            self.real_device_panel.setEnabled(True)
            if error:
                QMessageBox.warning(self, "操作失败", error)
                self.statusBar().showMessage("操作失败，请检查配置和日志")
                if failure:
                    failure()
            else:
                self.statusBar().showMessage(label + "完成")
                if success:
                    success(result)

        self.tasks.submit(work, done)

    def open_settings(self):
        if self.busy or self.android_panel.busy or self.real_device_panel.busy \
                or self.real_device_panel.manager.mirrors or self.android_panel.active_devices():
            QMessageBox.warning(self, "请先结束当前操作",
                                "安装环境会改动 SDK，请先关闭运行中的模拟器、结束屏控会话并等待操作完成。")
            return
        from .setup_ui import SetupDialog
        self.android_panel.timer.stop()
        self.real_device_panel.timer.stop()
        try:
            dialog = SetupDialog(self.store, self.android_panel.manager.tools.root, self.sdk_changed, self)
            dialog.exec()
        finally:
            self.android_panel.timer.start()
            self.real_device_panel.timer.start()

    def sdk_changed(self, path):
        """设置对话框改动了 SDK：同步两个页面使用的工具并刷新。"""
        from .android import AndroidTools
        self.android_panel.manager.tools = AndroidTools(path)
        self.real_device_panel.manager.tools = AndroidTools(path)
        self.android_panel.refresh_environment()
        self.real_device_panel.generation += 1
        self.real_device_panel.info_attempted = self.real_device_panel.apps_attempted = False
        self.real_device_panel.refresh_devices()

    def shutdown_panels(self):
        self.android_panel.stop_polling()
        self.real_device_panel.shutdown()
        self.tasks.pool.shutdown(wait=False)

    def closeEvent(self, event):
        if self.exiting:
            self.shutdown_panels()
            event.accept()
            return
        if self.busy or self.android_panel.busy or self.real_device_panel.busy:
            event.ignore()
            self.statusBar().showMessage("请等待当前操作完成后再退出")
            return
        if self.android_panel.polling or self.real_device_panel.polling:
            event.ignore()
            QTimer.singleShot(200, self.close)
            return
        android_active = self.android_panel.active_devices()
        if android_active:
            message = QMessageBox(self)
            message.setWindowTitle("模拟器仍在运行")
            message.setText("可以让 Android Emulator 在后台继续运行，下次打开 QUM 时会尝试重新连接。\n强制停止会丢失未保存的数据。")
            background = message.addButton("后台继续运行并退出", QMessageBox.ButtonRole.AcceptRole)
            stop = message.addButton("强制停止全部并退出", QMessageBox.ButtonRole.DestructiveRole)
            cancel = message.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            message.setDefaultButton(cancel)
            message.exec()
            if message.clickedButton() == stop:
                event.ignore()
                self.android_panel.timer.stop()
                self.real_device_panel.timer.stop()

                def stop_all():
                    errors = []
                    for config in android_active:
                        try:
                            self.android_panel.manager.force_stop(config)
                        except Exception as exc:
                            errors.append(f"{config.name}: {exc}")
                    if errors:
                        raise RuntimeError("\n".join(errors))

                def finish(_result):
                    self.exiting = True
                    self.close()

                def resume_polling():
                    self.android_panel.timer.start()
                    self.real_device_panel.timer.start()

                self.operate("停止全部模拟器", stop_all, finish, failure=resume_polling)
                return
            if message.clickedButton() != background:
                event.ignore()
                return
        self.exiting = True
        self.shutdown_panels()
        event.accept()


APP_USER_MODEL_ID = "QUM.Desktop"


def icon_path() -> Path:
    assets = Path(__file__).resolve().parent / "assets"
    # Windows 任务栏需要多尺寸 .ico；SVG 依赖 Qt 的 svg 图像插件，缩小后也容易模糊。
    if sys.platform == "win32" and (assets / "qum.ico").is_file():
        return assets / "qum.ico"
    return assets / "qum-icon.svg"


def set_windows_app_id() -> None:
    """用独立的 AppUserModelID，避免任务栏把窗口归到 python.exe 下并显示 Python 图标。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except (AttributeError, OSError):
        pass


def main() -> int:
    real_devices_workspace = "--devices" in sys.argv[1:]
    set_windows_app_id()
    app = QApplication([arg for arg in sys.argv if arg not in ("--android", "--devices")])
    app.setWindowIcon(QIcon(str(icon_path())))
    app.setApplicationName("QUM")
    app.setOrganizationName("QUM")
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    store = None
    try:
        store = Store()
        store.acquire_lock()
        window = MainWindow(store)
        if real_devices_workspace:
            window.workspaces.setCurrentIndex(MainWindow.DEVICES_TAB)
        window.show()
        return app.exec()
    except Exception as exc:
        QMessageBox.critical(None, "QUM 无法启动", str(exc))
        return 1
    finally:
        if store:
            store.close()


if __name__ == "__main__":
    raise SystemExit(main())
