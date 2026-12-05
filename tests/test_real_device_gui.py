from __future__ import annotations

import importlib.util
import os
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from qum.android import InstalledAPK
from qum.real_device import USBDevice
from tests.support import temporary_directory

ENABLED = os.environ.get("QUM_TEST_GUI") == "1" and importlib.util.find_spec("PySide6") is not None
if ENABLED:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
    from qum.app import TaskRunner
    from qum.real_device_ui import RealDevicePanel
    from qum.storage import Store

PHONE = USBDevice("PHONE123", "device", "Test Phone", 15, "1-2")


class FakePhoneManager:
    def __init__(self):
        self.tools = SimpleNamespace(root=None)
        self.devices = [USBDevice("PHONE123", "unauthorized", transport_id=15, usb="1-2")]
        self.mirrors = {}
        self.calls = []

    def list_devices(self):
        self.calls.append("list")
        return list(self.devices)

    def device_info(self, device):
        self.calls.append("info")
        return {"型号": device.model, "Android": "12"}

    def list_installed_apks(self, device):
        self.calls.append("apps")
        return [InstalledAPK("android", 1, "/system/framework.apk", True, 0),
                InstalledAPK("com.example.demo", 2, "/data/base.apk", False, 0)]

    def close_mirrors(self):
        self.mirrors.clear()


@unittest.skipUnless(ENABLED, "Set QUM_TEST_GUI=1 for USB GUI tests")
class PhoneGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temporary = temporary_directory()
        self.store = Store(Path(self.temporary.name))
        self.window = QWidget()
        self.tasks = TaskRunner(self.window)
        self.manager = FakePhoneManager()
        self.panel = RealDevicePanel(self.store, self.tasks, self.window, self.manager)
        QVBoxLayout(self.window).addWidget(self.panel)
        self.window.show()
        self.wait(lambda: not self.panel.busy and not self.panel.polling)
        self.panel.timer.stop()

    def wait(self, condition):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.app.processEvents()
            if condition():
                return
            time.sleep(0.01)
        self.fail("phone UI timed out")

    def authorize(self, devices=None):
        self.manager.devices = devices or [PHONE]
        self.panel.refresh_devices()
        self.wait(lambda: not self.panel.busy and not self.panel.polling)

    def tearDown(self):
        self.wait(lambda: not self.panel.busy and not self.panel.polling)
        self.panel.shutdown()
        self.tasks.pool.shutdown(wait=True)
        self.window.close()
        self.app.processEvents()
        self.store.close()
        self.temporary.cleanup()

    def test_unauthorized_has_guidance_and_no_actions(self):
        self.assertIn("授权", self.panel.state.text())
        for widget in (self.panel.install_button, self.panel.mirror_button, self.panel.screenshot_button,
                       self.panel.logs_button, self.panel.apps.refresh_button):
            self.assertFalse(widget.isEnabled())
        self.assertEqual(set(self.manager.calls), {"list"})
        self.assertIn("RSA", self.panel.warning.text())

    def test_authorized_info_apps_and_disconnect_clear(self):
        self.authorize()
        self.assertIn("Test Phone", self.panel.details.text())
        self.assertTrue(self.panel.mirror_button.isEnabled())
        self.panel.tabs.setCurrentIndex(1)
        self.wait(lambda: not self.panel.busy and not self.panel.polling)
        self.assertEqual(self.panel.apps.table.rowCount(), 2)
        self.panel.apps.category.setCurrentIndex(self.panel.apps.category.findData("user"))
        self.assertTrue(self.panel.apps.table.isRowHidden(0))
        self.manager.devices = []
        self.panel.refresh_devices()
        self.wait(lambda: not self.panel.busy and not self.panel.polling)
        self.assertEqual(self.panel.apps.table.rowCount(), 0)
        self.assertFalse(self.panel.screenshot_button.isEnabled())

    def test_switching_phones_discards_stale_results(self):
        other = USBDevice("SECOND", "device", "Second Phone", 16, "1-3")
        self.authorize([PHONE, other])
        entered, release = threading.Event(), threading.Event()

        def read(device):
            if device.serial == PHONE.serial:
                entered.set()
                if not release.wait(timeout=4):
                    raise RuntimeError("test timeout")
            return [InstalledAPK("com." + device.serial.lower(), 1, "/data/base.apk", False, 0)]

        with patch.object(self.manager, "list_installed_apks", side_effect=read):
            self.panel.tabs.setCurrentIndex(1)
            try:
                self.wait(entered.is_set)
                self.panel.list.setCurrentRow(1)
                self.assertEqual(self.panel.apps.table.rowCount(), 0)
            finally:
                release.set()
            self.wait(lambda: not self.panel.busy and not self.panel.polling)
        self.assertEqual(self.panel.apps.table.item(0, 0).text(), "com.second")

    def test_apk_copy_signal_saves_selected_phone_app_and_can_cancel(self):
        self.authorize()
        self.panel.tabs.setCurrentIndex(1)
        self.wait(lambda: not self.panel.busy)
        app = self.panel.apps.table.item(1, 0).data(Qt.ItemDataRole.UserRole)
        destination = str(self.store.root / "phone.apk")
        with patch("qum.real_device_ui.choose_apk_destination", return_value=destination), \
                patch.object(self.manager, "copy_apk", create=True, return_value=destination) as copy:
            self.panel.apps.copy_requested.emit(app)
            self.assertFalse(self.panel.apps.copy_enabled)
            self.wait(lambda: not self.panel.busy)
            copy.assert_called_once_with(PHONE, app, destination)
            self.assertIn(destination, self.panel.message.text())
        with patch("qum.real_device_ui.choose_apk_destination", return_value=""), \
                patch.object(self.manager, "copy_apk", create=True) as copy:
            self.panel.copy_apk(app)
            copy.assert_not_called()

    def test_apk_copy_rejects_phone_change_during_save_dialog(self):
        other = USBDevice("SECOND", "device", "Second Phone", 16, "1-3")
        self.authorize([PHONE, other])
        self.panel.tabs.setCurrentIndex(1)
        self.wait(lambda: not self.panel.busy)
        app = self.panel.apps.table.item(0, 0).data(Qt.ItemDataRole.UserRole)
        def choose(_parent, _app):
            self.panel.list.setCurrentRow(1)
            return str(self.store.root / "wrong-phone.apk")
        with patch("qum.real_device_ui.choose_apk_destination", side_effect=choose), \
                patch.object(self.manager, "copy_apk", create=True) as copy:
            self.panel.copy_apk(app)
            self.wait(lambda: not self.panel.busy)
            copy.assert_not_called()

    def test_sensitive_actions_can_be_cancelled(self):
        self.authorize()
        with patch.object(self.panel, "confirm", return_value=False), \
                patch("qum.real_device_ui.QFileDialog.getOpenFileName", return_value=("test.apk", "")), \
                patch("qum.real_device_ui.QFileDialog.getSaveFileName", return_value=("", "")):
            self.panel.install_apk()
            self.panel.open_mirror()
            self.panel.load_logs()
            self.panel.save_screenshot()
        self.assertTrue(all(call in ("list", "info") for call in self.manager.calls))
