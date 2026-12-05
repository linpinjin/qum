from __future__ import annotations

import base64
import subprocess
import signal
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from qum.android import AndroidTools, InstalledAPK
from qum.real_device import RealDeviceManager, USBDevice, parse_usb_devices
from qum.storage import Store
from tests.support import temporary_directory

ONLINE = "List of devices attached\nPHONE123 device usb:1-2 product:test model:Test_Phone transport_id:15\n"
PHONE = USBDevice("PHONE123", "device", "Test Phone", 15, "1-2")
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII=")


class FakeUSBTools(AndroidTools):
    def __init__(self, root):
        super().__init__(str(root))
        self.output = ONLINE
        self.calls = []

    def run(self, tool, arguments, env, timeout=15, input_text=None):
        self.calls.append(arguments)
        if arguments == ["devices", "-l"]:
            return self.output
        assert arguments[:2] == ["-t", "15"], arguments
        command = arguments[2:]
        if command[:2] == ["shell", "getprop"]:
            return "test property"
        if command == ["shell", "am", "get-current-user"]:
            return "0"
        if command[:4] == ["shell", "pm", "list", "packages"]:
            return ("package:com.android.settings" if "-s" in command else
                    "package:/system/Settings.apk=com.android.settings versionCode:1\n"
                    "package:/data/app/~~a==/base.apk=com.example.demo versionCode:2")
        if command[:2] == ["install", "-r"]:
            return "Success"
        return "test log"


class USBBackendTest(unittest.TestCase):
    def setUp(self):
        self.temporary = temporary_directory()
        self.root = Path(self.temporary.name)
        self.store = Store(self.root / "library")
        self.sdk = self.root / "sdk"
        adb = self.sdk / "platform-tools" / ("adb.exe" if sys.platform == "win32" else "adb")
        adb.parent.mkdir(parents=True)
        adb.touch()
        self.tools = FakeUSBTools(self.sdk)
        self.manager = RealDeviceManager(self.store, self.tools)

    def tearDown(self):
        self.store.close()
        self.temporary.cleanup()

    def test_only_usb_phones_are_listed_including_unauthorized(self):
        output = ONLINE + ("UNAUTH unauthorized usb:1-3 transport_id:16\n"
                           "emulator-5554 device usb:fake transport_id:2\n"
                           "192.0.2.1:5555 device model:Remote transport_id:3\n")
        devices = parse_usb_devices(output)
        self.assertEqual({device.serial for device in devices}, {"PHONE123", "UNAUTH"})
        self.assertTrue(next(device for device in devices if device.serial == "PHONE123").authorized)
        self.assertFalse(next(device for device in devices if device.serial == "UNAUTH").authorized)
        self.assertEqual(parse_usb_devices("List of devices attached\n"), [])

    def test_ambiguous_or_malformed_usb_identifiers_are_rejected(self):
        for output in (ONLINE + ONLINE.splitlines()[1],
                       "bad;serial device usb:1-2 transport_id:1", "malformed"):
            with self.subTest(output=output), self.assertRaises(RuntimeError):
                parse_usb_devices(output)
        self.assertFalse(parse_usb_devices("PHONE123 device usb:1-2")[0].authorized)

    def test_info_uses_transport_id_and_only_selected_properties(self):
        values = self.manager.device_info(PHONE)
        self.assertEqual(set(values), {"厂商", "型号", "Android", "API", "CPU ABI"})
        self.assertEqual(len(self.tools.calls), 6)
        self.assertTrue(all(call[:4] == ["-t", "15", "shell", "getprop"] for call in self.tools.calls[1:]))

    def test_inventory_includes_system_and_user_apps(self):
        apps = self.manager.list_installed_apks(PHONE)
        self.assertEqual(len(apps), 2)
        self.assertTrue(apps[0].is_system)
        self.assertFalse(apps[1].is_system)
        self.assertTrue(all(call[:2] == ["-t", "15"] for call in self.tools.calls[1:]))

    def test_unauthorized_disconnect_offline_and_replug_block_actions(self):
        apk = self.root / "test.apk"
        apk.touch()
        for output in (ONLINE.replace(" device ", " unauthorized "), "List of devices attached\n",
                       ONLINE.replace(" device ", " offline "), ONLINE.replace("transport_id:15", "transport_id:20")):
            self.tools.output = output
            for action in (lambda: self.manager.device_info(PHONE),
                           lambda: self.manager.list_installed_apks(PHONE),
                           lambda: self.manager.install_apk(PHONE, apk),
                           lambda: self.manager.copy_apk(PHONE, InstalledAPK("android", 1, "/system/base.apk", True, 0), apk),
                           lambda: self.manager.screenshot(PHONE, self.root / "shot.png"),
                           lambda: self.manager.start_mirror(PHONE)):
                self.tools.calls.clear()
                with self.subTest(output=output), self.assertRaises(RuntimeError):
                    action()
                self.assertEqual(self.tools.calls, [["devices", "-l"]])

    def test_emulator_and_network_descriptors_are_rejected(self):
        for device in (USBDevice("emulator-5554", "device", transport_id=2, usb="fake"),
                       USBDevice("192.0.2.1:5555", "device", transport_id=3)):
            with self.assertRaises(ValueError):
                self.manager.device_info(device)
        self.assertFalse(self.tools.calls)

    def test_copy_apk_preserves_usb_authorization_and_transport_scope(self):
        app = self.manager.list_installed_apks(PHONE)[0]
        destination = self.root / "copied.apk"
        with patch("qum.real_device.copy_installed_apk", return_value=str(destination)) as copy:
            self.assertEqual(self.manager.copy_apk(PHONE, app, destination), str(destination))
            adb, requested, target = copy.call_args.args
            self.assertEqual((requested, target), (app, destination))
            adb(["pull", app.apk_path, str(destination)], timeout=180)
        self.assertEqual(self.tools.calls[-1], ["-t", "15", "pull", app.apk_path, str(destination)])

    def test_install_and_logs_are_explicitly_scoped(self):
        apk = self.root / "test.apk"
        apk.touch()
        self.assertEqual(self.manager.install_apk(PHONE, apk), "Success")
        self.assertEqual(self.tools.calls[-1], ["-t", "15", "install", "-r", str(apk.resolve())])
        self.manager.read_logs(PHONE)
        self.assertEqual(self.tools.calls[-1], ["-t", "15", "logcat", "-d", "-t", "200", "-v", "threadtime"])
        for dangerous in ("reboot", "force_stop", "delete", "uninstall"):
            self.assertFalse(hasattr(self.manager, dangerous))

    def test_screenshot_transport_and_atomic_write(self):
        target = self.root / "shot.png"
        def capture(command, **kwargs):
            self.assertIn("-t", command)
            self.assertEqual(command[-3:], ["exec-out", "screencap", "-p"])
            kwargs["stdout"].write(PNG)
            return subprocess.CompletedProcess(command, 0, None, b"")
        with patch("qum.real_device.subprocess.run", side_effect=capture):
            result = self.manager.screenshot(PHONE, target)
        self.assertEqual((result["width"], result["height"]), (1, 1))
        self.assertEqual(target.read_bytes(), PNG)
        self.assertFalse(list(self.root.glob(".qum-shot-*")))

    def test_invalid_screenshot_preserves_existing_file(self):
        target = self.root / "shot.png"
        target.write_bytes(b"preserve original")
        with patch("qum.real_device.subprocess.run", return_value=subprocess.CompletedProcess([], 0, None, b"")):
            with self.assertRaises(RuntimeError):
                self.manager.screenshot(PHONE, target)
        self.assertEqual(target.read_bytes(), b"preserve original")
        self.assertFalse(list(self.root.glob(".qum-shot-*")))

    def test_mirror_is_scoped_private_and_can_be_readonly(self):
        with patch.object(self.manager, "find_scrcpy", return_value=Path("/scrcpy")):
            command = self.manager.build_mirror_command(PHONE, readonly=True)
        self.assertEqual(command[1:3], ["--serial", "PHONE123"])
        for flag in ("--no-control", "--no-audio", "--no-clipboard-autosync", "--no-power-on", "--force-adb-forward"):
            self.assertIn(flag, command)
        self.assertNotIn("--tcpip", command)

    def test_stop_mirror_only_stops_owned_local_process(self):
        process = Mock(pid=123)
        process.poll.return_value = None
        with patch.object(self.manager, "find_scrcpy", return_value=Path("/scrcpy")), \
                patch("qum.real_device.subprocess.Popen", return_value=process) as popen, \
                patch("qum.real_device.time.sleep"), \
                patch("qum.real_device.os.killpg") as kill_group:
            self.manager.start_mirror(PHONE, readonly=True)
        env = popen.call_args.kwargs["env"]
        self.assertEqual(env["ADB"], str(self.tools.find("adb")))
        self.assertEqual(env["ADB_SERVER_SOCKET"], "tcp:127.0.0.1:5037")
        self.tools.calls.clear()
        with patch("qum.real_device.os.killpg") as kill_group:
            self.manager.close_mirrors()
            if sys.platform == "win32":
                process.terminate.assert_called_once()
            else:
                kill_group.assert_called_once_with(123, signal.SIGTERM)
        self.assertFalse(self.tools.calls)
        self.assertFalse(self.manager.mirrors)
