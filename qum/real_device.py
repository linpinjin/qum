"""USB phone management: explicit selection, live authorization and transport pinning.

No emulator lifecycle, reboot, root, wireless discovery, lock bypass or uninstall API.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .android import AndroidTools, copy_installed_apk, read_installed_apks

SERIAL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}\Z")


@dataclass(frozen=True)
class USBDevice:
    serial: str
    state: str
    model: str = "USB 安卓设备"
    transport_id: Optional[int] = None
    usb: str = ""

    @property
    def authorized(self):
        return self.state == "device" and self.transport_id is not None


def parse_usb_devices(output):
    devices = {}
    for line in output.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices attached"):
            continue
        fields = line.split()
        if len(fields) < 2:
            raise RuntimeError("ADB 设备列表格式无效")
        serial, state = fields[:2]
        metadata = dict(item.split(":", 1) for item in fields[2:] if ":" in item)
        # Do not include emulators, paired network targets or arbitrary adb endpoints.
        if serial.startswith("emulator-") or not metadata.get("usb"):
            continue
        if not SERIAL_PATTERN.fullmatch(serial):
            raise RuntimeError("USB 设备序列号无法识别，请检查 Platform-Tools / USB 驱动")
        transport = metadata.get("transport_id", "")
        transport_id = int(transport) if transport.isdigit() and int(transport) > 0 else None
        if serial in devices:
            raise RuntimeError("存在重复 USB 序列号，无法安全选择，请断开重复设备")
        devices[serial] = USBDevice(serial, state, metadata.get("model", "USB 安卓设备").replace("_", " "),
                                    transport_id, metadata["usb"])
    return sorted(devices.values(), key=lambda device: (device.model.casefold(), device.serial))


class RealDeviceManager:
    def __init__(self, store, tools=None):
        self.store = store
        self.tools = tools or AndroidTools(store.settings().get("android_sdk", ""))
        self.root = store.root / "real-devices"
        self.lock = threading.RLock()
        self.mirror_lock = threading.RLock()
        self.mirrors = {}

    def environment(self):
        return self.tools.environment(self.store.root / "android/avds")

    def list_devices(self):
        with self.mirror_lock:
            for serial, process in list(self.mirrors.items()):
                if process.poll() is not None:
                    self._stop_local_process(process)
                    self.mirrors.pop(serial, None)
        return parse_usb_devices(self.tools.run("adb", ["devices", "-l"], self.environment(), timeout=10))

    def _require(self, device):
        if (not SERIAL_PATTERN.fullmatch(device.serial) or device.serial.startswith("emulator-")
                or not device.usb):
            raise ValueError("本页只操作已连接的 USB 真机，不接受模拟器或网络目标")
        current = next((item for item in self.list_devices() if item.serial == device.serial), None)
        if current is None:
            raise RuntimeError("手机已断开，请重新连接并刷新")
        if current.state == "unauthorized":
            raise RuntimeError("手机尚未授权：请解锁手机，在 USB 调试弹窗中确认此电脑")
        if not current.authorized or not device.authorized:
            raise RuntimeError("设备不可用或 Platform-Tools 过旧，请确认授权并刷新")
        if current.transport_id != device.transport_id:
            raise RuntimeError("USB 连接已变化，请重新刷新并选择设备，不会操作新的连接")
        return current

    def _adb(self, device, arguments, timeout=10):
        # A transport ID is stable for one USB connection, unlike a reused serial.
        return self.tools.run("adb", ["-t", str(device.transport_id), *arguments],
                              self.environment(), timeout=timeout)

    def device_info(self, device):
        with self.lock:
            self._require(device)
            names = {"厂商": "ro.product.manufacturer", "型号": "ro.product.model",
                     "Android": "ro.build.version.release", "API": "ro.build.version.sdk",
                     "CPU ABI": "ro.product.cpu.abi"}
            return {label: self._adb(device, ["shell", "getprop", prop]) for label, prop in names.items()}

    def list_installed_apks(self, device):
        with self.lock:
            self._require(device)
            return read_installed_apks(lambda arguments, timeout=10: self._adb(device, arguments, timeout))

    def copy_apk(self, device, app, destination):
        with self.lock:
            self._require(device)
            return copy_installed_apk(lambda arguments, timeout=10: self._adb(device, arguments, timeout),
                                      app, destination)

    def install_apk(self, device, path):
        path = Path(path).expanduser().resolve()
        if not path.is_file() or path.suffix.lower() != ".apk":
            raise ValueError("请选择存在的独立 .apk 文件，不支持 AAB / split APK")
        with self.lock:
            self._require(device)
            output = self._adb(device, ["install", "-r", str(path)], timeout=180)
            if "Success" not in output.splitlines():
                raise RuntimeError(output or "安装没有返回成功状态")
            return output

    def screenshot(self, device, destination):
        destination = Path(destination).expanduser().resolve()
        if destination.suffix.lower() != ".png":
            raise ValueError("截图必须保存为 .png 文件")
        with self.lock:
            self._require(device)
            destination.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=".qum-shot-", suffix=".png", dir=str(destination.parent))
            try:
                with os.fdopen(fd, "wb") as stream:
                    result = subprocess.run(
                        [str(self.tools.find("adb")), "-H", "127.0.0.1", "-P", "5037",
                         "-t", str(device.transport_id), "exec-out", "screencap", "-p"],
                        env=self.environment(), stdout=stream, stderr=subprocess.PIPE, timeout=30,
                    )
                if result.returncode:
                    raise RuntimeError("手机截图失败：" + result.stderr.decode("utf-8", errors="replace")[-2000:])
                with open(temporary, "rb") as stream:
                    header = stream.read(24)
                if len(header) != 24 or header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
                    raise RuntimeError("手机未返回有效 PNG，可能被系统或受保护内容限制")
                width, height = struct.unpack(">II", header[16:24])
                if not width or not height:
                    raise RuntimeError("手机截图尺寸无效")
                os.replace(temporary, destination)
                return {"path": str(destination), "width": width, "height": height}
            finally:
                Path(temporary).unlink(missing_ok=True)

    def read_logs(self, device):
        with self.lock:
            self._require(device)
            return self._adb(device, ["logcat", "-d", "-t", "200", "-v", "threadtime"], timeout=20)[-100000:]

    @staticmethod
    def find_scrcpy():
        explicit = os.environ.get("QUM_SCRCPY_PATH", "")
        if explicit:
            path = Path(explicit).expanduser()
            if path.is_file():
                return path.resolve()
            raise FileNotFoundError(f"找不到 scrcpy：{path}")
        found = shutil.which("scrcpy")
        if found:
            return Path(found).resolve()
        for path in (Path("/opt/homebrew/bin/scrcpy"), Path("/usr/local/bin/scrcpy")):
            if path.is_file():
                return path.resolve()
        raise FileNotFoundError("未安装 scrcpy；macOS 可执行 brew install scrcpy，或设置 QUM_SCRCPY_PATH")

    def mirror_log(self, device):
        key = hashlib.sha256(device.serial.encode()).hexdigest()[:12]
        return self.root / f"scrcpy-{key}.log"

    def build_mirror_command(self, device, readonly=False):
        command = [str(self.find_scrcpy()), "--serial", device.serial, "--no-audio",
                   "--no-clipboard-autosync", "--no-power-on", "--force-adb-forward", "--tunnel-host=127.0.0.1",
                   "--max-size=1024", "--max-fps=30",
                   "--video-bit-rate=4M", "--window-title", "QUM USB · " + device.model]
        if readonly:
            command.append("--no-control")
        return command

    def start_mirror(self, device, readonly=False):
        with self.lock:
            self._require(device)
            if self.mirror_running(device):
                raise RuntimeError("所选手机已有 QUM 屏控窗口，请先结束原会话")
            command = self.build_mirror_command(device, readonly)
            env = self.environment()
            env["ADB"] = str(self.tools.find("adb"))
            env["ADB_SERVER_SOCKET"] = "tcp:127.0.0.1:5037"
            # Each mirror uses its own port, so multiple selected USB phones cannot collide.
            env.pop("SCRCPY_SERVER_PATH", None)
            self.root.mkdir(parents=True, exist_ok=True)
            with self.mirror_log(device).open("wb") as log:
                process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                                           stdout=log, stderr=subprocess.STDOUT,
                                           start_new_session=sys.platform != "win32")
            with self.mirror_lock:
                self.mirrors[device.serial] = process
            time.sleep(0.4)
            if process.poll() is not None:
                self._stop_local_process(process)
                with self.mirror_lock:
                    self.mirrors.pop(device.serial, None)
                raise RuntimeError(self.mirror_log(device).read_text(encoding="utf-8", errors="replace")[-4000:]
                                   or "scrcpy 启动后立即退出")
            return process.pid

    def mirror_running(self, device):
        with self.mirror_lock:
            process = self.mirrors.get(device.serial)
            if process and process.poll() is None:
                return True
            if process:
                self._stop_local_process(process)
            self.mirrors.pop(device.serial, None)
            return False

    @staticmethod
    def _stop_local_process(process):
        if sys.platform != "win32":
            # Only groups created by our own start_new_session Popen are used.
            # Include scrcpy's adb child, so no shell/server session is orphaned.
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        elif process.poll() is None:
            process.terminate()
        if process.poll() is None:
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                if sys.platform != "win32":
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    process.kill()
                process.wait(timeout=3)

    def stop_mirror(self, device):
        # Local desktop process only. Never issue phone power / lifecycle commands.
        with self.lock:
            with self.mirror_lock:
                process = self.mirrors.pop(device.serial, None)
            if process:
                self._stop_local_process(process)

    def close_mirrors(self):
        with self.mirror_lock:
            serials = list(self.mirrors)
        for serial in serials:
            self.stop_mirror(USBDevice(serial, "offline"))
