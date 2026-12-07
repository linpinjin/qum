"""Opt-in boot test for a manually installed, licensed Android SDK / native image.

No downloads or license acceptance are performed. Set QUM_TEST_ANDROID=1 to run.
"""
from __future__ import annotations

import os
import time
import unittest
from dataclasses import replace
from pathlib import Path

from qum.android import AndroidConfig, AndroidManager, AndroidTools, native_abi
from qum.manager import ERROR, RUNNING, STOPPED
from qum.model import host_arch
from qum.storage import Store
from tests.support import temporary_directory


class HeadlessAndroidManager(AndroidManager):
    def build_command(self, config, port):
        return super().build_command(config, port) + ["-no-window"]


@unittest.skipUnless(os.environ.get("QUM_TEST_ANDROID") == "1", "Set QUM_TEST_ANDROID=1 to boot real Android")
class RealAndroidTest(unittest.TestCase):
    def test_native_boot_and_shutdown(self):
        abi = native_abi()
        tools = AndroidTools()
        for name in ("emulator", "adb", "avdmanager"):
            tools.find(name)  # Explicit opt-in fails clearly if the SDK is incomplete.
        images = tools.installed_images(abi)
        self.assertTrue(images, f"Install a {abi} system image before enabling this test")
        with temporary_directory() as root:
            manager = HeadlessAndroidManager(Store(Path(root)), tools)
            config = replace(AndroidConfig.new(image=images[0]), gpu="software")
            manager.create(config)
            try:
                manager.start(config)
                deadline = time.monotonic() + 360
                while time.monotonic() < deadline:
                    state = manager.status(config)
                    if state.state == ERROR:
                        self.fail(state.detail)
                    if state.state == RUNNING:
                        break
                    time.sleep(2)
                else:
                    self.fail("Android boot timed out:\n" + manager.log_tail(config))
                apps = manager.list_installed_apks(config)
                self.assertTrue(apps, "Expected system apps in a freshly booted Android image")
                self.assertTrue(any(app.is_system for app in apps))
                self.assertTrue(any(app.package_name == "android" for app in apps))
                runtime = manager._ready(config)
                self.assertEqual(manager._adb(runtime, ["shell", "getprop", "ro.product.cpu.abi"]), abi)
                manager.stop(config)
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and manager.status(config).state != STOPPED:
                    time.sleep(0.2)
                self.assertEqual(manager.status(config).state, STOPPED, manager.log_tail(config))
            finally:
                manager.force_stop(config)


if __name__ == "__main__":
    unittest.main()
