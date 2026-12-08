from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import Mock, patch

from qum.android import (
    BOOTING, AndroidConfig, AndroidManager, AndroidTools, effective_dns_servers,
    format_emulator_failure, host_dns_servers, native_abi, parse_dns_servers,
    parse_package_listing, uses_fake_ip_dns, windows_batch_command,
)
from qum.manager import RUNNING, STOPPED, UNKNOWN
from qum.storage import Store, write_json
from tests.support import temporary_directory

PACKAGE = f"system-images;android-35;google_apis;{native_abi()}"


class FakeAndroidTools(AndroidTools):
    def __init__(self, root):
        super().__init__(str(root))
        self.calls = []
        self.name = ""
        self.boot = "1"
        self.create_error = False
        self.adb_error = False
        self.install_result = "Performing Streamed Install\nSuccess"
        self.current_user = "0"
        self.packages = ("package:/system/priv-app/Settings/Settings.apk=com.android.settings versionCode:36\n"
                         "package:/data/app/~~abc==/demo==/base.apk=com.example.demo versionCode:2147483650")
        self.system_packages = "package:com.android.settings"

    def run(self, tool, arguments, env, timeout=15, input_text=None):
        self.calls.append((tool, arguments, env, timeout, input_text))
        if tool == "avdmanager":
            avd = Path(arguments[arguments.index("--path") + 1])
            avd.mkdir(parents=True)
            (avd / "config.ini").write_text(
                f"hw.ramSize=512\nimage.sysdir.1=system-images/android-35/google_apis/{native_abi()}/\n"
            )
            self.name = arguments[arguments.index("--name") + 1]
            (Path(env["ANDROID_AVD_HOME"]) / (self.name + ".ini")).write_text(f"path={avd}\n")
            if self.create_error:
                raise RuntimeError("Java / avdmanager failed")
            return "AVD created"
        if tool == "adb":
            if self.adb_error:
                raise RuntimeError("device offline")
            if arguments == ["devices"]:
                return "List of devices attached\n"
            command = arguments[2:]
            if command == ["emu", "avd", "name"]:
                return self.name + "\nOK"
            if command == ["shell", "getprop", "sys.boot_completed"]:
                return self.boot
            if command == ["shell", "am", "get-current-user"]:
                return self.current_user
            if command[:4] == ["shell", "pm", "list", "packages"]:
                return self.system_packages if "-s" in command else self.packages
            if command[:2] == ["install", "-r"]:
                return self.install_result
            return "OK"
        return ""


class AndroidFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = temporary_directory()
        self.root = Path(self.temporary.name)
        self.sdk = self.root / "sdk"
        self.store = Store(self.root / "library")
        image = self.sdk.joinpath(*PACKAGE.split(";"))
        image.mkdir(parents=True)
        (image / "system.img").touch()
        for tool, base in (("emulator", "emulator"), ("adb", "platform-tools"),
                           ("avdmanager", "cmdline-tools/latest/bin"), ("sdkmanager", "cmdline-tools/latest/bin")):
            suffix = (".bat" if tool in ("avdmanager", "sdkmanager") else ".exe") if sys.platform == "win32" else ""
            path = self.sdk / base / (tool + suffix)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        self.tools = FakeAndroidTools(self.sdk)
        self.manager = AndroidManager(self.store, self.tools)
        self.config = AndroidConfig.new(image=PACKAGE)

    def tearDown(self):
        self.store.close()
        self.temporary.cleanup()

    def create(self):
        self.manager.create(self.config)

    def runtime(self, **changes):
        data = {"pid": os.getpid(), "port": 5554, "avd": self.config.avd_name, "started": 0}
        data.update(changes)
        write_json(self.manager.directory(self.config) / "runtime.json", data)
        return data


class AndroidModelTest(AndroidFixture):
    def test_config_roundtrip_and_safe_avd_name(self):
        self.assertEqual(AndroidConfig.from_dict(asdict(self.config)), self.config)
        self.assertRegex(self.config.avd_name, r"^qum_[a-f0-9]{32}$")
        self.assertEqual(AndroidConfig.from_dict({**asdict(self.config), "future": True}), self.config)

    def test_api37_memory_floor_and_legacy_configs(self):
        image = PACKAGE.replace("android-35", "android-37.0")
        latest = AndroidConfig.new(image=image)
        self.assertEqual(latest.memory_mb, 4096)
        self.assertEqual(latest.minimum_memory_mb, 4096)
        legacy = AndroidConfig.from_dict({**asdict(latest), "memory_mb": 2048})
        self.assertEqual(legacy.memory_mb, 2048)
        self.assertEqual(legacy.effective_memory_mb, 4096)
        self.assertEqual(replace(latest, memory_mb=6144).effective_memory_mb, 6144)
        self.assertEqual(self.config.memory_mb, 2048)
        android16 = AndroidConfig.new(image=PACKAGE.replace("android-35", "android-36"))
        self.assertEqual(android16.minimum_memory_mb, 2560)
        self.assertEqual(android16.memory_mb, 2560)
        self.assertEqual(replace(android16, memory_mb=2048).effective_memory_mb, 2560)

    def test_dns_detection_and_override(self):
        scutil = ("resolver #1\n  nameserver[0] : 198.18.0.2\n  nameserver[1] : 10.0.0.1\n"
                  "resolver #2\n  nameserver[0] : fe80::1%en0\n")
        self.assertEqual(parse_dns_servers(scutil), ["198.18.0.2", "10.0.0.1", "fe80::1"])
        self.assertEqual(parse_dns_servers("nameserver 192.168.1.1\n# comment\n"), ["192.168.1.1"])
        self.assertTrue(uses_fake_ip_dns(["198.18.0.2"]))
        self.assertTrue(uses_fake_ip_dns(["198.19.255.1"]))
        self.assertFalse(uses_fake_ip_dns(["192.168.1.1", "not-an-ip"]))
        self.assertEqual(effective_dns_servers(self.config, ["198.18.0.2"]), "223.5.5.5,119.29.29.29")
        self.assertEqual(effective_dns_servers(self.config, ["192.168.1.1"]), "")
        self.assertEqual(effective_dns_servers(self.config), effective_dns_servers(self.config, host_dns_servers()))
        host_only = replace(self.config, dns_server="host")
        host_only.validate()
        self.assertEqual(effective_dns_servers(host_only, ["198.18.0.2"]), "")
        explicit = replace(self.config, dns_server="1.1.1.1, 8.8.8.8")
        self.assertEqual(effective_dns_servers(explicit, ["198.18.0.2"]), "1.1.1.1,8.8.8.8")
        self.assertEqual(effective_dns_servers(replace(self.config, dns_server="auto"), ["198.18.0.2"]),
                         "223.5.5.5,119.29.29.29")
        self.assertEqual(AndroidConfig.from_dict(asdict(explicit)), explicit)

    def test_launch_dns_follows_host_fake_ip(self):
        self.create()
        with patch("qum.android.host_arch", return_value="aarch64" if native_abi() == "arm64-v8a" else "x86_64"), \
                patch("qum.android.host_dns_servers", return_value=["198.18.0.2"]):
            command = self.manager.build_command(self.config, 5554)
        self.assertEqual(command[command.index("-dns-server") + 1], "223.5.5.5,119.29.29.29")
        with patch("qum.android.host_arch", return_value="aarch64" if native_abi() == "arm64-v8a" else "x86_64"), \
                patch("qum.android.host_dns_servers", return_value=["10.0.0.1"]):
            self.assertNotIn("-dns-server", self.manager.build_command(self.config, 5554))
        explicit = replace(self.config, dns_server="192.168.1.1")
        with patch("qum.android.host_arch", return_value="aarch64" if native_abi() == "arm64-v8a" else "x86_64"), \
                patch("qum.android.host_dns_servers", return_value=["198.18.0.2"]):
            command = self.manager.build_command(explicit, 5554)
        self.assertEqual(command[command.index("-dns-server") + 1], "192.168.1.1")

    def test_invalid_values(self):
        for changes in ({"id": "../bad"}, {"name": ""}, {"name": "a\nb"}, {"memory_mb": 128},
                        {"cpus": True}, {"width": 0}, {"height": 0}, {"density": 0}, {"gpu": "host;bad"},
                        {"image": "system-images;android-35;google_apis;armeabi-v7a"},
                        {"image": "system-images;../../bad;google_apis;arm64-v8a"},
                        {"image": "system-images;android-35;..;arm64-v8a"},
                        {"image": "system-images;android-37..0;google_apis;arm64-v8a"},
                        {"image": "system-images;android-37.;google_apis;arm64-v8a"},
                        {"image": PACKAGE + ";--evil"},
                        {"dns_server": "1.1.1.1;5"}, {"dns_server": "1.1.1.1,"}, {"dns_server": "dns.example.com"},
                        {"dns_server": 5}, {"dns_server": "1.1.1.1,8.8.8.8,9.9.9.9,4.4.4.4,5.5.5.5"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(self.config, **changes).validate()
        with self.assertRaises(ValueError):
            AndroidConfig.from_dict([])

    def test_android_sdk_setting_roundtrip(self):
        self.store.save_android_sdk(str(self.sdk))
        self.assertEqual(self.store.settings(), {"android_sdk": str(self.sdk)})

    def test_sdk_detection_and_diagnostics(self):
        tools = AndroidTools(str(self.sdk))
        self.assertTrue(tools.find("adb").is_file())
        text, images = tools.diagnostics()
        self.assertIn("✓ emulator", text)
        self.assertEqual(images, [PACKAGE])
        with patch.dict(os.environ, {"ANDROID_HOME": str(self.sdk)}, clear=True):
            self.assertEqual(AndroidTools().root, self.sdk.resolve())

    def test_sdk_image_filter_and_version_order(self):
        abi = native_abi()
        other_abi = "x86_64" if abi == "arm64-v8a" else "arm64-v8a"
        for api, arch in ((36, abi), (9, abi), (37, other_abi),
                          ("37.0", abi), ("37.2", abi), ("37.10", abi),
                          ("37..0", abi)):
            path = self.sdk / f"system-images/android-{api}/google_apis/{arch}"
            path.mkdir(parents=True)
            (path / "system.img").touch()
        self.assertEqual([package.split(";")[1] for package in self.tools.installed_images()],
                         ["android-37.10", "android-37.2", "android-37.0", "android-36", "android-35", "android-9"])
        self.assertEqual(self.tools.installed_images(other_abi), [f"system-images;android-37;google_apis;{other_abi}"])

    def test_package_listing_parses_paths_versions_and_duplicates(self):
        rows = parse_package_listing(self.tools.packages + "\n" + self.tools.packages)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows["com.example.demo"], ("/data/app/~~abc==/demo==/base.apk", 2147483650))
        self.assertEqual(parse_package_listing("package:android\npackage:=com.example.empty"),
                         {"android": ("", None), "com.example.empty": ("", None)})
        self.assertEqual(parse_package_listing("\n\r\n"), {})

    def test_package_listing_errors_are_not_empty_success(self):
        for output in ("Error: unknown option", "package:/apk=com.test versionCode:bad",
                       "package:invalid package name", "package:relative.apk=com.example.demo"):
            with self.subTest(output=output), self.assertRaises(RuntimeError):
                parse_package_listing(output)

    def test_missing_tools_and_bad_image_path(self):
        with self.assertRaises(FileNotFoundError):
            AndroidTools(str(self.root / "missing")).find("adb")
        with self.assertRaises(ValueError):
            self.tools.image_path("../../outside")

    def test_local_adb_environment(self):
        with patch.dict(os.environ, {"ADB_SERVER_SOCKET": "tcp:example.invalid:5037", "ANDROID_SERIAL": "phone",
                                   "QT_QPA_PLATFORM": "offscreen", "QT_PLUGIN_PATH": "/pyside/plugins"}):
            env = self.tools.environment(self.manager.avd_home)
        self.assertNotIn("ADB_SERVER_SOCKET", env)
        self.assertNotIn("ANDROID_SERIAL", env)
        self.assertNotIn("QT_QPA_PLATFORM", env)
        self.assertNotIn("QT_PLUGIN_PATH", env)
        self.assertEqual(env["ANDROID_AVD_HOME"], str(self.manager.avd_home))
        result = subprocess.CompletedProcess([], 0, "Success", "")
        with patch("qum.android.subprocess.run", return_value=result) as run:
            AndroidTools(str(self.sdk)).run("adb", ["devices"], env)
        self.assertEqual(run.call_args.args[0][1:], ["-H", "127.0.0.1", "-P", "5037", "devices"])
        self.assertNotIn("shell", run.call_args.kwargs)
        self.assertEqual(run.call_args_list[0].args[0][1:], ["-P", "5037", "start-server"])

    def test_windows_batch_command_quotes_semicolons(self):
        command = ["C:/Sdk/cmdline-tools/latest/bin/sdkmanager.bat", "--install", "system-images;android-35;default;x86_64"]
        with patch("qum.android.sys.platform", "win32"):
            formatted = windows_batch_command(command)
        self.assertIsInstance(formatted, str)
        self.assertIn('"system-images;android-35;default;x86_64"', formatted)
        with patch("qum.android.sys.platform", "darwin"):
            self.assertEqual(windows_batch_command(command), command)

    def test_dotted_api_roundtrip(self):
        config = replace(self.config, image=PACKAGE.replace("android-35", "android-37.0"))
        self.assertEqual(AndroidConfig.from_dict(asdict(config)), config)
        self.assertEqual(self.tools.image_path(config.image),
                         self.sdk / f"system-images/android-37.0/google_apis/{native_abi()}")

    def test_java_runtime_is_scoped_and_overrideable(self):
        java = "java.exe" if sys.platform == "win32" else "java"
        bundled = self.root / "studio-jbr"
        (bundled / "bin").mkdir(parents=True)
        (bundled / "bin" / java).touch()
        with patch.object(self.tools, "studio_java_homes", return_value=[bundled]), \
                patch.dict(os.environ, {"JAVA_HOME": "/old-java-17", "QUM_ANDROID_JAVA_HOME": ""}):
            env = self.tools.environment(self.manager.avd_home)
            self.assertEqual(env["JAVA_HOME"], str(bundled))
            self.assertEqual(os.environ["JAVA_HOME"], "/old-java-17")
            self.assertTrue(env["PATH"].startswith(str(bundled / "bin")))
            with patch.dict(os.environ, {"QUM_ANDROID_JAVA_HOME": str(self.root / "explicit-java")}):
                self.assertEqual(self.tools.java_home(), (self.root / "explicit-java").resolve())
        with patch.object(self.tools, "studio_java_homes", return_value=[]), \
                patch.dict(os.environ, {"JAVA_HOME": str(self.root / "fallback-java"), "QUM_ANDROID_JAVA_HOME": ""}):
            self.assertEqual(self.tools.java_home(), (self.root / "fallback-java").resolve())

    def test_adb_bootstrap_failure_and_external_restart(self):
        tools = AndroidTools(str(self.sdk))
        env = tools.environment(self.manager.avd_home)
        good = subprocess.CompletedProcess([], 0, "", "")
        bad = subprocess.CompletedProcess([], 1, "", "cannot connect")
        with patch("qum.android.subprocess.run", side_effect=[bad, good, good, bad, good, good]) as run:
            with self.assertRaisesRegex(RuntimeError, "本机 ADB"):
                tools.run("adb", ["devices"], env)
            tools.run("adb", ["devices"], env)
            with self.assertRaises(RuntimeError):
                tools.run("adb", ["devices"], env)
            tools.run("adb", ["devices"], env)
        starts = [call for call in run.call_args_list if call.args[0][-1] == "start-server"]
        self.assertEqual(len(starts), 3)
        self.assertFalse(any("kill-server" in call.args[0] or "-a" in call.args[0] for call in run.call_args_list))

    def test_numbered_commandline_tools(self):
        suffix = ".bat" if sys.platform == "win32" else ""
        (self.sdk / "cmdline-tools/latest/bin" / ("avdmanager" + suffix)).unlink()
        for version in ("9.0", "13.0"):
            path = self.sdk / f"cmdline-tools/{version}/bin" / ("avdmanager" + suffix)
            path.parent.mkdir(parents=True)
            path.touch()
        self.assertIn("13.0", str(self.tools.find("avdmanager")))


class AndroidLifecycleTest(AndroidFixture):
    def test_create_owned_avd_and_hardware(self):
        self.create()
        self.assertEqual(self.manager.list_devices(), [self.config])
        hardware = (self.manager.directory(self.config) / "device.avd/config.ini").read_text()
        self.assertIn("hw.lcd.width=720", hardware)
        self.assertIn("hw.ramSize=2048", hardware)
        self.assertEqual(hardware.count("hw.ramSize="), 1)
        self.assertIn("hw.camera.back=none", hardware)
        self.assertIn("disk.dataPartition.size=16G", hardware)
        call = self.tools.calls[0]
        self.assertEqual(call[0], "avdmanager")
        self.assertEqual(call[-1], "no\n")
        self.assertNotIn("--force", call[1])
        self.assertEqual(self.manager.status(self.config).state, STOPPED)

    def test_hardware_update_preserves_expanded_disk(self):
        self.create()
        path = self.manager.directory(self.config) / "device.avd/config.ini"
        text = path.read_text()
        self.assertIn("disk.dataPartition.size=16G", text)
        path.write_text(text.replace("disk.dataPartition.size=16G", "disk.dataPartition.size=32G"))
        self.manager.update(replace(self.config, memory_mb=4096))
        hardware = path.read_text()
        self.assertIn("disk.dataPartition.size=32G", hardware)
        self.assertEqual(hardware.count("disk.dataPartition.size="), 1)
        self.assertIn("hw.ramSize=4096", hardware)

    def test_custom_disk_size_on_create_and_cannot_change_on_update(self):
        custom = replace(AndroidConfig.new(image=PACKAGE), disk_gb=64)
        self.manager.create(custom)
        hardware = (self.manager.directory(custom) / "device.avd/config.ini").read_text()
        self.assertIn("disk.dataPartition.size=64G", hardware)
        with self.assertRaises(ValueError):
            self.manager.update(replace(custom, disk_gb=32))

    def test_create_failure_cleans_only_own_files(self):
        self.tools.create_error = True
        unrelated = self.manager.avd_home / "other.ini"
        unrelated.write_text("preserve")
        with self.assertRaises(RuntimeError):
            self.create()
        self.assertFalse(self.manager.directory(self.config).exists())
        self.assertFalse((self.manager.avd_home / (self.config.avd_name + ".ini")).exists())
        self.assertTrue(unrelated.exists())

    def test_create_missing_image(self):
        (self.tools.image_path(PACKAGE) / "system.img").unlink()
        with self.assertRaises(FileNotFoundError):
            self.create()
        self.assertFalse(self.manager.directory(self.config).exists())

    def test_duplicate_does_not_overwrite(self):
        self.create()
        with self.assertRaises(FileExistsError):
            self.create()
        self.assertEqual(self.manager.list_devices(), [self.config])

    def test_update_and_image_change_blocked(self):
        self.create()
        changed = replace(self.config, name="Changed", memory_mb=4096)
        self.manager.update(changed)
        self.assertEqual(self.manager.list_devices(), [changed])
        with self.assertRaises(ValueError):
            self.manager.update(replace(changed, image=PACKAGE.replace("35", "36")))

    def test_bad_configs_reported(self):
        self.create()
        path = self.manager.directory(self.config) / "config.json"
        for text in ("[]", "broken", json.dumps(asdict(AndroidConfig.new(image=PACKAGE)))):
            path.write_text(text)
            self.assertEqual(self.manager.list_devices(), [])
            self.assertTrue(self.manager.warnings)

    def test_build_native_command(self):
        self.create()
        matching_arch = "aarch64" if native_abi() == "arm64-v8a" else "x86_64"
        mismatch_arch = "x86_64" if matching_arch == "aarch64" else "aarch64"
        with patch("qum.android.host_arch", return_value=matching_arch):
            command = self.manager.build_command(self.config, 5554)
        self.assertEqual(command[command.index("-avd") + 1], self.config.avd_name)
        self.assertIn("-no-snapshot", command)
        self.assertEqual(command[command.index("-accel") + 1], "on")
        self.assertNotIn("-wipe-data", command)
        with patch("qum.android.host_arch", return_value=mismatch_arch), self.assertRaises(RuntimeError):
            self.manager.build_command(self.config, 5554)

    def test_api37_hardware_and_command_cannot_understate_ram(self):
        self.config = replace(self.config, image=PACKAGE.replace("android-35", "android-37.0"), memory_mb=1536)
        image = self.tools.image_path(self.config.image)
        image.mkdir(parents=True)
        (image / "system.img").touch()
        self.create()
        hardware = (self.manager.directory(self.config) / "device.avd/config.ini").read_text()
        self.assertIn("hw.ramSize=4096", hardware)
        matching_arch = "aarch64" if native_abi() == "arm64-v8a" else "x86_64"
        with patch("qum.android.host_arch", return_value=matching_arch):
            command = self.manager.build_command(self.config, 5554)
        self.assertEqual(command[command.index("-memory") + 1], "4096")

    def test_start_boot_ready_and_owned_force_stop(self):
        self.create()
        process = Mock(pid=os.getpid())
        process.poll.return_value = None
        matching_arch = "aarch64" if native_abi() == "arm64-v8a" else "x86_64"
        with patch("qum.android.subprocess.Popen", return_value=process) as popen, \
                patch("qum.android.host_arch", return_value=matching_arch), patch("qum.android.time.sleep"):
            self.manager.start(self.config)
        self.assertEqual(popen.call_args.kwargs["env"]["ANDROID_AVD_HOME"], str(self.manager.avd_home))
        self.tools.boot = "0"
        self.assertEqual(self.manager.status(self.config).state, BOOTING)
        self.tools.boot = "1"
        self.assertEqual(self.manager.status(self.config).state, RUNNING)
        with self.assertRaises(RuntimeError):
            self.manager.start(self.config)
        with self.assertRaises(RuntimeError):
            self.manager.delete(self.config)
        process.wait.side_effect = lambda **kwargs: setattr(process.poll, "return_value", 0)
        self.manager.force_stop(self.config)
        process.terminate.assert_called_once()
        self.assertEqual(self.manager.status(self.config).state, STOPPED)

    def test_launcher_exit_zero_keeps_running_emulator(self):
        # Windows emulator.exe is a launcher that exits 0 after spawning qemu.
        self.create()
        process = Mock(pid=2**22 + 12345)
        process.poll.return_value = None
        matching_arch = "aarch64" if native_abi() == "arm64-v8a" else "x86_64"
        with patch("qum.android.subprocess.Popen", return_value=process), \
                patch("qum.android.host_arch", return_value=matching_arch), patch("qum.android.time.sleep"):
            self.manager.start(self.config)
        process.poll.return_value = 0
        self.tools.boot = "1"
        self.assertEqual(self.manager.status(self.config).state, RUNNING)
        self.assertEqual(self.manager.status(self.config).state, RUNNING)

    def test_recover_identity_and_reboot(self):
        self.create()
        self.runtime()
        recovered = AndroidManager(self.store, self.tools)
        self.assertEqual(recovered.status(self.config).state, RUNNING)
        recovered.reboot(self.config)
        self.assertEqual(self.tools.calls[-1][1], ["-s", "emulator-5554", "reboot"])
        recovered.stop(self.config)
        self.assertEqual(self.tools.calls[-1][1], ["-s", "emulator-5554", "emu", "kill"])

    def test_identity_mismatch_never_controls_other_device(self):
        self.create()
        self.runtime(started=time.time())
        self.tools.name = "SomeoneElsesAVD"
        self.assertEqual(self.manager.status(self.config).state, UNKNOWN)
        for command in (self.manager.stop, self.manager.reboot, self.manager.delete, self.manager.force_stop):
            with self.subTest(command=command.__name__), self.assertRaises(RuntimeError):
                command(self.config)
        self.assertFalse(any(call[1][-2:] == ["emu", "kill"] for call in self.tools.calls))
        self.assertTrue(self.manager.directory(self.config).exists())

    def test_dead_runtime_cleaned(self):
        self.create()
        self.runtime()
        self.tools.adb_error = True
        with patch("qum.android.pid_alive", return_value=False):
            self.assertEqual(self.manager.status(self.config).state, STOPPED)
        self.assertIsNone(self.manager._runtime(self.config))

    def test_corrupt_runtime_blocks_delete(self):
        self.create()
        for content in ("[]", "broken", json.dumps({"pid": 1, "port": 5555, "avd": self.config.avd_name})):
            (self.manager.directory(self.config) / "runtime.json").write_text(content)
            with self.assertRaises(RuntimeError):
                self.manager.delete(self.config)

    def test_apk_install_scoped_and_boot_required(self):
        self.create()
        self.runtime()
        apk = self.root / "hello app.apk"
        apk.touch()
        self.tools.boot = "0"
        with self.assertRaises(RuntimeError):
            self.manager.install_apk(self.config, apk)
        self.tools.boot = "1"
        result = self.manager.install_apk(self.config, apk)
        self.assertIn("Success", result)
        self.assertEqual(self.tools.calls[-1][1], ["-s", "emulator-5554", "install", "-r", str(apk.resolve())])
        self.tools.install_result = "Failure [INSTALL_FAILED_NO_MATCHING_ABIS]"
        with self.assertRaises(RuntimeError):
            self.manager.install_apk(self.config, apk)
        with self.assertRaises(ValueError):
            self.manager.install_apk(self.config, apk.with_suffix(".aab"))

    def test_copy_apk_preserves_emulator_identity_and_target_scope(self):
        self.create()
        self.runtime()
        app = self.manager.list_installed_apks(self.config)[0]
        destination = self.root / "copied.apk"
        with patch("qum.android.copy_installed_apk", return_value=str(destination)) as copy:
            self.assertEqual(self.manager.copy_apk(self.config, app, destination), str(destination))
            adb, requested, target = copy.call_args.args
            self.assertEqual((requested, target), (app, destination))
            adb(["pull", app.apk_path, str(destination)], timeout=180)
        self.assertEqual(self.tools.calls[-1][1], ["-s", "emulator-5554", "pull", app.apk_path, str(destination)])
        for boot, name in (("0", self.config.avd_name), ("1", "AnotherAVD")):
            self.tools.boot, self.tools.name = boot, name
            with patch("qum.android.copy_installed_apk") as copy, self.assertRaises(RuntimeError):
                self.manager.copy_apk(self.config, app, destination)
            copy.assert_not_called()

    def test_installed_apks_include_system_and_use_active_user(self):
        self.create()
        self.runtime()
        self.tools.current_user = "10"
        apps = self.manager.list_installed_apks(self.config)
        self.assertEqual([app.package_name for app in apps], ["com.android.settings", "com.example.demo"])
        self.assertTrue(apps[0].is_system)
        self.assertFalse(apps[1].is_system)
        self.assertEqual(apps[1].apk_path, "/data/app/~~abc==/demo==/base.apk")
        self.assertEqual(apps[1].version_code, 2147483650)
        self.assertTrue(all(app.user_id == 10 for app in apps))
        commands = [call[1] for call in self.tools.calls if call[0] == "adb"]
        self.assertIn(["-s", "emulator-5554", "shell", "pm", "list", "packages", "-f", "--show-versioncode", "--user", "10"], commands)
        self.assertIn(["-s", "emulator-5554", "shell", "pm", "list", "packages", "-s", "--user", "10"], commands)
        self.assertFalse(any("-u" in command or "-3" in command for command in commands))

    def test_installed_apks_require_boot_and_identity(self):
        self.create()
        with self.assertRaises(RuntimeError):
            self.manager.list_installed_apks(self.config)
        self.runtime()
        self.tools.boot = "0"
        with self.assertRaises(RuntimeError):
            self.manager.list_installed_apks(self.config)
        self.tools.boot = "1"
        self.tools.name = "OtherAVD"
        with self.assertRaises(RuntimeError):
            self.manager.list_installed_apks(self.config)
        self.assertFalse(any("packages" in call[1] for call in self.tools.calls))

    def test_installed_apks_reject_invalid_current_user(self):
        self.create()
        self.runtime()
        self.tools.current_user = "invalid user"
        with self.assertRaisesRegex(RuntimeError, "Android 用户"):
            self.manager.list_installed_apks(self.config)

    def test_installed_apks_empty_result(self):
        self.create()
        self.runtime()
        self.tools.packages = ""
        self.tools.system_packages = ""
        self.assertEqual(self.manager.list_installed_apks(self.config), [])

    def test_delete_preserves_shared_sdk(self):
        self.create()
        self.manager.delete(self.config)
        self.assertFalse(self.manager.directory(self.config).exists())
        self.assertTrue((self.tools.image_path(PACKAGE) / "system.img").exists())

    def test_log_tail_bounded(self):
        self.create()
        (self.manager.directory(self.config) / "emulator.log").write_bytes(b"x" * 32000)
        self.assertEqual(len(self.manager.log_tail(self.config)), 16000)

    def test_missing_hypervisor_failure_appends_solution(self):
        self.create()
        log_path = self.manager.directory(self.config) / "emulator.log"
        process = Mock(pid=os.getpid())

        def fake_poll():
            log_path.write_text(
                "INFO | Android emulator version 37.3.10.0\n"
                "INFO | Ignore IPv6 address: 10de:3902::10de:3902:0:0\n"
                "ERROR | x86_64 emulation currently requires hardware acceleration!\n"
                "CPU acceleration status: Android Emulator hypervisor driver is not installed on this machine\n",
                encoding="utf-8",
            )
            return 1

        process.poll.side_effect = fake_poll
        matching_arch = "aarch64" if native_abi() == "arm64-v8a" else "x86_64"
        with patch("qum.android.subprocess.Popen", return_value=process), \
                patch("qum.android.host_arch", return_value=matching_arch), patch("qum.android.time.sleep"):
            with self.assertRaises(RuntimeError) as ctx:
                self.manager.start(self.config)
        message = str(ctx.exception)
        self.assertNotIn("Ignore IPv6 address", message)
        self.assertNotIn("Android emulator version", message)
        self.assertIn("Windows 虚拟机监控程序平台", message)
        self.assertIn("HypervisorPlatform", message)
        self.assertIn("Android Emulator hypervisor driver", message)
        self.assertEqual(format_emulator_failure("normal exit"), "normal exit")

    @unittest.skipIf(sys.platform == "win32", "Symlinks require extra permissions")
    def test_device_symlink_refused(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.manager.directory(self.config).symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.manager.delete(self.config)


if __name__ == "__main__":
    unittest.main()
