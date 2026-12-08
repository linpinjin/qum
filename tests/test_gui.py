"""Opt-in offscreen Qt tests: QUM_TEST_GUI=1 python -m unittest discover -s tests."""
from __future__ import annotations

import importlib.util
import os
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.support import temporary_directory

ENABLED = os.environ.get("QUM_TEST_GUI") == "1" and importlib.util.find_spec("PySide6") is not None
if ENABLED:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QDialog
    from qum.app import MainWindow
    from qum.manager import RUNNING, STOPPED, VMStatus
    from qum.storage import Store
    from qum.android import AndroidConfig, AndroidTools, InstalledAPK
    from qum.android_ui import AndroidDialog
    from tests.test_android import FakeAndroidTools, PACKAGE


@unittest.skipUnless(ENABLED, "Set QUM_TEST_GUI=1 and install Qt to test GUI")
class GuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temporary = temporary_directory()
        self.store = Store(Path(self.temporary.name))
        # GUI regressions must not inspect a developer's attached phone.
        scan = patch("qum.real_device.RealDeviceManager.list_devices", return_value=[])
        scan.start()
        self.addCleanup(scan.stop)
        self.window = MainWindow(self.store)
        self.window.show()
        self.wait(lambda: not self.window.android_panel.polling)

    def wait(self, condition, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if condition():
                return
            time.sleep(0.01)
        self.fail("Qt operation timed out")

    def tearDown(self):
        self.wait(lambda: not self.window.busy
                  and not self.window.android_panel.busy and not self.window.android_panel.polling
                  and not self.window.real_device_panel.busy and not self.window.real_device_panel.polling)
        self.window.exiting = True
        self.window.close()
        self.window.tasks.pool.shutdown(wait=True)
        self.app.processEvents()
        self.store.close()
        self.temporary.cleanup()

    def prepare_apks(self, names=("A",)):
        panel = self.window.android_panel
        self.wait(lambda: not panel.busy and not panel.polling)
        panel.timer.stop()
        sdk = self.store.root / "apk-sdk"
        image = sdk.joinpath(*PACKAGE.split(";"))
        image.mkdir(parents=True)
        (image / "system.img").touch()
        panel.manager.tools = FakeAndroidTools(sdk)
        configs = [AndroidConfig.new(name=name, image=PACKAGE) for name in names]
        for config in configs:
            panel.manager.create(config)
            panel.states[config.id] = VMStatus(RUNNING)
        panel.reload(configs[0].id)
        apps = [InstalledAPK("com.android.settings", 36, "/system/Settings.apk", True, 0),
                InstalledAPK("com.example.demo", 2, "/data/app/demo/base.apk", False, 0)]
        return panel, configs, apps

    def test_empty_window(self):
        panel = self.window.android_panel
        self.assertEqual(panel.tabs.tabText(panel.apks_tab_index - 1), "SDK 检查")
        self.assertEqual(panel.tabs.tabText(panel.apks_tab_index), "已安装 APK")
        self.assertFalse(panel.apks_refresh_button.isEnabled())

    def test_settings_dialog_lists_environment_and_guards_license(self):
        from unittest.mock import patch as p
        from qum.setup_ui import SetupDialog
        with p("qum.setup.java_executable", return_value=None), p("qum.setup.scrcpy_path", return_value=None):
            dialog = SetupDialog(self.store, str(self.store.root / "sdk"), lambda _path: None, self.window)
        self.assertTrue(dialog.install_all_button.isEnabled())
        self.assertIn("命令行工具", dialog.summary.text())
        with p("qum.setup_ui.QMessageBox.information") as info, p.object(dialog, "start", wraps=dialog.start):
            dialog.install_one("cmdline")
            info.assert_called_once()
            self.assertFalse(dialog.running)
        dialog.running = True
        dialog._started_at = 0.0
        dialog.set_progress(0, 0)
        self.assertEqual((dialog.bar.minimum(), dialog.bar.maximum()), (0, 0))
        self.assertIn("已耗时", dialog.summary.text())
        self.assertIn("进行中", dialog.summary.text())
        dialog.set_progress(45, 100)
        self.assertEqual((dialog.bar.minimum(), dialog.bar.maximum(), dialog.bar.value()), (0, 100, 45))
        self.assertIn("45%", dialog.summary.text())
        dialog.running = False
        dialog.close()

    def test_settings_menu_blocked_while_busy(self):
        menu = self.window.menuBar().actions()[0]
        self.assertEqual(menu.text(), "设置")
        self.assertIn(self.window.settings_action, menu.menu().actions())
        self.window.busy = True
        try:
            with patch("qum.app.QMessageBox.warning") as warning:
                self.window.open_settings()
                warning.assert_called_once()
        finally:
            self.window.busy = False

    def test_real_device_sdk_change_waits_for_android_operation(self):
        self.window.android_panel.busy = True
        try:
            with patch("qum.real_device_ui.QFileDialog.getExistingDirectory") as choose:
                self.window.real_device_panel.settings()
                choose.assert_not_called()
            self.assertIn("模拟器", self.window.real_device_panel.message.text())
        finally:
            self.window.android_panel.busy = False

    def test_android_sdk_change_waits_for_real_device_operation(self):
        self.window.real_device_panel.busy = True
        try:
            with patch("qum.android_ui.QFileDialog.getExistingDirectory") as choose, \
                    patch("qum.android_ui.QMessageBox.warning") as warning:
                self.window.android_panel.settings()
                choose.assert_not_called()
                warning.assert_called_once()
        finally:
            self.window.real_device_panel.busy = False

    def test_android_workspace_missing_sdk(self):
        panel = self.window.android_panel
        self.wait(lambda: not panel.busy and not panel.polling)
        panel.manager.tools = AndroidTools(str(self.store.root / "missing-sdk"))
        panel.refresh_environment()
        self.wait(lambda: not panel.busy and not panel.polling)
        self.assertEqual(self.window.workspaces.count(), 2)
        self.assertFalse(panel.new_button.isEnabled())
        self.assertIn("SDK Manager", panel.details.text())
        self.assertIn("SDK 缺少", panel.diagnostics.toPlainText())

    def test_android_configuration_dialog(self):
        dialog = AndroidDialog([PACKAGE], self.window)
        dialog.name.setText("Android test")
        dialog.memory.setValue(4096)
        dialog.save()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(dialog.config.memory_mb, 4096)
        self.assertEqual(dialog.config.image, PACKAGE)
        editing = AndroidDialog([PACKAGE], self.window, dialog.config)
        self.assertFalse(editing.image.isEnabled())

    def test_android_api37_memory_spinbox_enforces_floor(self):
        latest = PACKAGE.replace("android-35", "android-37.0")
        dialog = AndroidDialog([PACKAGE, latest], self.window)
        dialog.image.setCurrentText(latest)
        self.assertEqual(dialog.memory.minimum(), 4096)
        dialog.memory.setValue(1536)
        self.assertEqual(dialog.memory.value(), 4096)
        android16 = AndroidDialog([PACKAGE.replace("android-35", "android-36")], self.window)
        self.assertEqual(android16.memory.minimum(), 2560)
        self.assertEqual(android16.memory.value(), 2560)
        dialog.image.setCurrentText(PACKAGE)
        self.assertLess(dialog.memory.minimum(), 4096)

    def test_android_async_create_and_ready_buttons(self):
        panel = self.window.android_panel
        self.wait(lambda: not panel.busy and not panel.polling)
        sdk = self.store.root / "fake-sdk"
        image = sdk.joinpath(*PACKAGE.split(";"))
        image.mkdir(parents=True)
        (image / "system.img").touch()
        panel.manager.tools = FakeAndroidTools(sdk)
        config = AndroidConfig.new(image=PACKAGE)
        panel.operate("创建", lambda: panel.manager.create(config), lambda _result: panel.reload(config.id))
        self.wait(lambda: not panel.busy and not panel.polling)
        self.assertEqual(panel.selected().id, config.id)
        self.assertTrue(panel.start_button.isEnabled())
        self.assertFalse(panel.apk_button.isEnabled())
        panel.timer.stop()
        from qum.manager import RUNNING
        panel.states[config.id] = VMStatus(RUNNING)
        panel.render()
        self.assertTrue(panel.apk_button.isEnabled())
        self.assertFalse(panel.delete_button.isEnabled())

    def test_apk_copy_signal_saves_selected_app_and_cancel_does_nothing(self):
        panel, configs, apps = self.prepare_apks()
        destination = str(self.store.root / "chosen.apk")
        with patch.object(panel.manager, "status", return_value=VMStatus(RUNNING)), \
                patch.object(panel.manager, "list_installed_apks", return_value=apps):
            panel.tabs.setCurrentIndex(panel.apks_tab_index)
            self.wait(lambda: not panel.busy)
            with patch("qum.android_ui.choose_apk_destination", return_value=destination), \
                    patch.object(panel.manager, "copy_apk", return_value=destination) as copy:
                panel.apk_list.copy_requested.emit(apps[1])
                self.assertFalse(panel.apk_list.copy_enabled)
                self.wait(lambda: not panel.busy)
                copy.assert_called_once_with(configs[0], apps[1], destination)
                self.assertIn(destination, panel.message.text())
            with patch("qum.android_ui.choose_apk_destination", return_value=""), \
                    patch.object(panel.manager, "copy_apk") as copy:
                panel.copy_apk(apps[1])
                copy.assert_not_called()

    def test_apk_copy_rejects_device_change_during_save_dialog(self):
        panel, _configs, apps = self.prepare_apks(("A", "B"))
        def choose(_parent, _app):
            panel.list.setCurrentRow(1)
            return str(self.store.root / "wrong-device.apk")
        with patch.object(panel.manager, "status", return_value=VMStatus(RUNNING)), \
                patch.object(panel.manager, "list_installed_apks", return_value=apps):
            panel.tabs.setCurrentIndex(panel.apks_tab_index)
            self.wait(lambda: not panel.busy)
            with patch("qum.android_ui.choose_apk_destination", side_effect=choose), \
                    patch.object(panel.manager, "copy_apk") as copy:
                panel.copy_apk(apps[0])
                self.wait(lambda: not panel.busy)
                copy.assert_not_called()

    def test_installed_apks_load_filter_and_clear_when_stopped(self):
        panel, configs, apps = self.prepare_apks()
        with patch.object(panel.manager, "status", return_value=VMStatus(RUNNING)), \
                patch.object(panel.manager, "list_installed_apks", return_value=apps) as read:
            panel.tabs.setCurrentIndex(panel.apks_tab_index)
            self.wait(lambda: not panel.busy and not panel.polling)
            self.assertEqual(panel.apks_table.rowCount(), 2)
            self.assertIn("共 2", panel.apks_status.text())
            panel.apks_search.setText("demo")
            self.assertTrue(panel.apks_table.isRowHidden(0))
            self.assertFalse(panel.apks_table.isRowHidden(1))
            panel.apks_type.setCurrentIndex(panel.apks_type.findData("system"))
            self.assertTrue(panel.apks_table.isRowHidden(1))
            panel.apks_search.clear()
            self.assertFalse(panel.apks_table.isRowHidden(0))
            self.assertEqual(read.call_count, 1)  # Filters do not make adb calls.
            panel.apks_type.setCurrentIndex(panel.apks_type.findData("user"))
            self.assertTrue(panel.apks_table.isRowHidden(0))
            self.assertFalse(panel.apks_table.isRowHidden(1))
            self.assertEqual(read.call_count, 1)
            panel.states[configs[0].id] = VMStatus(STOPPED)
            panel.render()
            self.assertEqual(panel.apks_table.rowCount(), 0)
            self.assertFalse(panel.apks_refresh_button.isEnabled())

    def test_installed_apks_discard_previous_device_response(self):
        panel, configs, apps = self.prepare_apks(("A", "B"))
        entered, release = threading.Event(), threading.Event()
        second = InstalledAPK("com.example.second", 1, "/data/second.apk", False, 0)

        def read(config):
            if config.id == configs[0].id:
                entered.set()
                if not release.wait(timeout=4):
                    raise RuntimeError("test worker timed out")
                return apps
            return [second]

        with patch.object(panel.manager, "status", return_value=VMStatus(RUNNING)), \
                patch.object(panel.manager, "list_installed_apks", side_effect=read):
            panel.tabs.setCurrentIndex(panel.apks_tab_index)
            try:
                self.wait(entered.is_set)
                panel.list.setCurrentRow(1)
                self.assertEqual(panel.apks_table.rowCount(), 0)
            finally:
                release.set()
            self.wait(lambda: not panel.busy and not panel.polling)
            self.assertEqual(panel.selected().id, configs[1].id)
            self.assertEqual(panel.apks_table.rowCount(), 1)
            self.assertEqual(panel.apks_table.item(0, 0).text(), "com.example.second")

    def test_installed_apks_failure_is_retryable_not_poll_loop(self):
        panel, _configs, _apps = self.prepare_apks()
        with patch.object(panel.manager, "status", return_value=VMStatus(RUNNING)), \
                patch.object(panel.manager, "list_installed_apks", side_effect=RuntimeError("device offline")) as read:
            panel.tabs.setCurrentIndex(panel.apks_tab_index)
            self.wait(lambda: not panel.busy and not panel.polling)
            self.assertIn("读取失败", panel.apks_status.text())
            self.assertEqual(panel.apks_table.rowCount(), 0)
            panel.poll()
            self.wait(lambda: not panel.polling)
            self.assertEqual(read.call_count, 1)
            panel.apks_refresh_button.click()
            self.wait(lambda: not panel.busy and not panel.polling)
            self.assertEqual(read.call_count, 2)

    def test_installed_apks_refresh_after_apk_install(self):
        panel, _configs, apps = self.prepare_apks()
        added = InstalledAPK("com.example.new", 1, "/data/new.apk", False, 0)
        apk = self.store.root / "new.apk"
        apk.touch()
        with patch.object(panel.manager, "status", return_value=VMStatus(RUNNING)), \
                patch.object(panel.manager, "list_installed_apks", side_effect=[apps, [*apps, added]]) as read, \
                patch.object(panel.manager, "install_apk", return_value="Success"), \
                patch("qum.android_ui.QFileDialog.getOpenFileName", return_value=(str(apk), "")), \
                patch.object(panel, "confirm", return_value=True):
            panel.tabs.setCurrentIndex(panel.apks_tab_index)
            self.wait(lambda: not panel.busy and not panel.polling)
            panel.install_apk()
            self.wait(lambda: not panel.busy and not panel.polling)
            self.assertEqual(panel.apks_table.rowCount(), 3)
            self.assertEqual(read.call_count, 2)


if __name__ == "__main__":
    unittest.main()
