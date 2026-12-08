"""Official Android Emulator backend. Only QUM-owned native-ABI AVDs are managed."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Optional
from uuid import UUID, uuid4

from .manager import ERROR, RUNNING, STOPPED, UNKNOWN, VMStatus, pid_alive
from .model import host_arch
from .storage import Store, managed_jdk_home, write_json

BOOTING = "Android 启动中"
SUPPORTED_ABIS = {"aarch64": "arm64-v8a", "x86_64": "x86_64"}
ABI_LABELS = {"arm64-v8a": "ARM64", "x86_64": "x86_64"}
IMAGE_PATTERN = re.compile(r"system-images;android-[0-9]+(?:\.[0-9]+)*;[A-Za-z0-9][A-Za-z0-9_.-]*;(?:arm64-v8a|x86_64)\Z")


def native_abi(arch=None):
    """Return the Android system-image ABI matching the host architecture."""
    return SUPPORTED_ABIS.get(arch or host_arch(), "x86_64")


def native_arch_label(arch=None):
    """Return a concise UI label for the host's native Android ABI."""
    return ABI_LABELS[native_abi(arch)]


def image_abi(package):
    """Extract the ABI segment from a validated Android system-image package name."""
    return package.rsplit(";", 1)[-1] if isinstance(package, str) and ";" in package else ""


def image_arch_label(package):
    """Return a concise UI label for a system-image package's ABI."""
    abi = image_abi(package)
    return ABI_LABELS.get(abi, abi or "未知架构")
# Clash, Surge, Shadowrocket and other TUN proxy clients answer DNS with
# addresses from 198.18.0.0/15 ("fake-IP"). Those mappings are recycled while
# an app keeps its own DNS cache, so a guest that used them connects to the
# wrong backend later. Real resolvers keep the guest on stable addresses.
FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")
FALLBACK_DNS_SERVERS = ("223.5.5.5", "119.29.29.29")
DNS_PATTERN = re.compile(r"[0-9A-Za-z:.]+(?:\s*,\s*[0-9A-Za-z:.]+){0,3}\Z")
_HOST_DNS = {"at": 0.0, "servers": None}


def parse_dns_servers(text):
    """Return the IP addresses listed by `scutil --dns` or resolv.conf."""
    servers = []
    for line in (text or "").splitlines():
        match = re.search(r"nameserver\[\d+\]\s*:\s*([0-9A-Fa-f:.]+)", line)
        if not match:
            match = re.match(r"\s*nameserver\s+([0-9A-Fa-f:.]+)", line)
        if match:
            servers.append(match.group(1))
    return servers


def host_dns_servers(refresh=False):
    """Best-effort host resolver list; an empty list means "unknown"."""
    cached = _HOST_DNS
    if not refresh and cached["servers"] is not None and time.monotonic() - cached["at"] < 60:
        return cached["servers"]
    servers = []
    try:
        if sys.platform == "darwin":
            completed = subprocess.run(["scutil", "--dns"], capture_output=True, text=True, timeout=4)
            servers = parse_dns_servers(completed.stdout)
        else:
            servers = parse_dns_servers(Path("/etc/resolv.conf").read_text(encoding="utf-8", errors="replace"))
    except (OSError, subprocess.SubprocessError):
        servers = []
    _HOST_DNS.update(at=time.monotonic(), servers=servers)
    return servers


def uses_fake_ip_dns(servers):
    for server in servers:
        try:
            if ipaddress.ip_address(server.split("%", 1)[0]) in FAKE_IP_NETWORK:
                return True
        except ValueError:
            continue
    return False


def effective_dns_servers(config, host_servers=None):
    """Return the value for `emulator -dns-server`, or "" to keep host DNS."""
    explicit = (getattr(config, "dns_server", "") or "").strip()
    if explicit.lower() == "host":
        return ""  # never pass -dns-server; use the host resolver as-is
    if explicit and explicit.lower() != "auto":
        return ",".join(server.strip() for server in explicit.split(","))
    servers = host_dns_servers() if host_servers is None else host_servers
    if uses_fake_ip_dns(servers):
        return ",".join(FALLBACK_DNS_SERVERS)
    return ""


def dns_argument(value):
    return ["-dns-server", value] if value else []


def windows_batch_command(command):
    """Quote arguments containing cmd.exe delimiters (such as ';') for .bat/.cmd files on Windows."""
    items = [str(part) for part in command]
    if sys.platform != "win32" or not items or not items[0].lower().endswith((".bat", ".cmd")):
        return items
    parts = []
    for text in items:
        if not text or any(ch in text for ch in ' \t";&|<>^,'):
            parts.append('"' + text.replace('"', '\\"') + '"')
        else:
            parts.append(text)
    return " ".join(parts)


def _concise_emulator_log(text: str) -> str:
    """Extract key error lines from emulator output, dropping verbose INFO noise."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for index, line in enumerate(lines):
        if re.match(r"^(?:ERROR|FATAL)\b", line):
            relevant = [item for item in lines[index:] if not re.match(r"^INFO\b", item)]
            cleaned = [re.sub(r"^(?:ERROR|FATAL)\s*\|\s*", "", item) for item in relevant[:8]]
            return "\n".join(cleaned)
    filtered = [line for line in lines if "Ignore IPv6 address:" not in line]
    return "\n".join((filtered or lines)[-8:])


def format_emulator_failure(detail: str) -> str:
    """Return concise, actionable guidance for Emulator startup failures."""
    text = (detail or "").strip()
    if not text:
        return ""
    lower = text.lower()
    if (
        "android emulator hypervisor driver is not installed" in lower
        or "requires hardware acceleration" in lower
        or ("whpx" in lower and "not installed" in lower)
    ):
        summary = _concise_emulator_log(text)
        hint = (
            "\n\n【解决建议：Windows 缺少硬件虚拟化加速】\n"
            "x86_64 Android 模拟器需要启用硬件虚拟化加速（二选一，需管理员权限）：\n"
            "1. 推荐（系统自带）：按 Win+R 运行 optionalfeatures，勾选「Windows 虚拟机监控程序平台」并重启电脑；\n"
            "   或以管理员身份运行：dism /Online /Enable-Feature /FeatureName:HypervisorPlatform /All\n"
            "2. 或安装 AEHD 驱动：在 Android Studio → SDK Manager → SDK Tools 中安装\n"
            "   Android Emulator hypervisor driver (installer)。\n"
            "完成后可执行 emulator -accel-check 确认，再重新启动设备。"
        )
        return summary if "【解决建议：Windows 缺少硬件虚拟化加速】" in summary else summary + hint
    if re.search(r"^(?:INFO|WARNING|ERROR|FATAL)\s*\|", text, re.M):
        return _concise_emulator_log(text)
    return text


class AndroidIdentityError(RuntimeError):
    pass


@dataclass(frozen=True)
class InstalledAPK:
    package_name: str
    version_code: Optional[int]
    apk_path: str
    is_system: bool
    user_id: int


def parse_package_listing(output):
    """Parse pm list packages, preserving '=' characters in Android install paths."""
    packages = {}
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            continue
        if not line.startswith("package:"):
            raise RuntimeError(f"无法解析应用列表：{line[:200]}")
        payload = line[len("package:"):]
        prefix, separator, code = payload.rpartition(" versionCode:")
        version = None
        if separator:
            if not re.fullmatch(r"[0-9]+", code.strip()):
                raise RuntimeError("应用列表中的版本代码无效")
            payload, version = prefix, int(code.strip())
        path, separator, name = payload.rpartition("=")
        if not separator:
            path, name = "", payload
        if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.]*", name)
                or (path and not path.startswith("/"))):
            raise RuntimeError(f"应用列表格式无效：{line[:200]}")
        if name not in packages or path:
            packages[name] = (path, version)
    return packages


def read_installed_apks(adb):
    """Bulk package inventory; caller must first verify its selected target."""
    user = adb(["shell", "am", "get-current-user"]).strip()
    if not re.fullmatch(r"[0-9]+", user):
        raise RuntimeError("无法识别当前 Android 用户")
    user = str(int(user))
    packages = parse_package_listing(adb([
        "shell", "pm", "list", "packages", "-f", "--show-versioncode", "--user", user,
    ], timeout=20))
    system = parse_package_listing(adb([
        "shell", "pm", "list", "packages", "-s", "--user", user,
    ], timeout=20))
    return [InstalledAPK(name, version, path, name in system, int(user))
            for name, (path, version) in sorted(packages.items(), key=lambda item: item[0].casefold())]


def copy_installed_apk(adb, app, destination):
    """Copy only a freshly verified installed main APK, without root or app data."""
    if (not isinstance(app, InstalledAPK) or not app.apk_path.startswith("/")
            or not app.apk_path.endswith(".apk") or "\x00" in app.apk_path):
        raise ValueError("所选应用没有有效的主 APK 路径，请刷新列表")
    destination = Path(destination).expanduser().resolve()
    if destination.suffix.lower() != ".apk":
        raise ValueError("请选择 .apk 保存文件")
    # Reject stale package paths, changed Android users and arbitrary device files.
    if app not in read_installed_apks(adb):
        raise RuntimeError("应用、版本或 Android 用户已变化，请刷新列表后重试")
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".qum-apk-", suffix=".apk", dir=str(destination.parent))
    os.close(fd)
    try:
        adb(["pull", app.apk_path, temporary], timeout=180)
        if not zipfile.is_zipfile(temporary):
            raise RuntimeError("未收到有效 APK，原保存文件未被覆盖")
        with zipfile.ZipFile(temporary) as archive:
            if "AndroidManifest.xml" not in archive.namelist():
                raise RuntimeError("复制的文件缺少 AndroidManifest.xml，原保存文件未被覆盖")
        os.replace(temporary, destination)
        return str(destination)
    finally:
        Path(temporary).unlink(missing_ok=True)


@dataclass
class AndroidConfig:
    id: str
    name: str
    image: str
    memory_mb: int = 2048
    cpus: int = 2
    disk_gb: int = 16
    width: int = 720
    height: int = 1280
    density: int = 320
    gpu: str = "auto"
    dns_server: str = ""

    @classmethod
    def new(cls, name=None, image=""):
        if name is None:
            name = f"Android {image_arch_label(image) if image else native_arch_label()}"
        config = cls(id=str(uuid4()), name=name, image=image)
        config.memory_mb = config.effective_memory_mb
        return config

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise ValueError("Android 配置必须为 JSON 对象")
        known = {field.name for field in fields(cls)}
        config = cls(**{key: value for key, value in data.items() if key in known})
        config.validate()
        return config

    @property
    def avd_name(self):
        return "qum_" + self.id.replace("-", "")

    @property
    def minimum_memory_mb(self):
        # Official Emulator 36.6.11+ enforces 4 GiB for API 37+ phone
        # images, regardless of a smaller config.ini / -memory request.
        if isinstance(self.image, str) and IMAGE_PATTERN.fullmatch(self.image):
            api = int(self.image.split(";")[1].removeprefix("android-").split(".")[0])
            if api >= 37:
                return 4096
            if api == 36:
                # Verified against Emulator 37.3.10 and the API 36 AOSP
                # ARM64 image: a 2048-MiB request is raised to 2560 MiB.
                return 2560
        return 512

    @property
    def effective_memory_mb(self):
        # Keep old 2048-MiB JSON configs readable, without misrepresenting
        # their effective allocation or rewriting them while running.
        return max(self.memory_mb, self.minimum_memory_mb)

    def validate(self):
        try:
            if str(UUID(self.id)) != self.id:
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Android 设备 ID 无效") from None
        if not isinstance(self.name, str) or not self.name.strip() or len(self.name) > 80:
            raise ValueError("设备名称必须为 1–80 个字符")
        if any(ord(char) < 32 for char in self.name):
            raise ValueError("设备名称不能包含控制字符")
        if not isinstance(self.image, str) or not IMAGE_PATTERN.fullmatch(self.image):
            raise ValueError("请选择已安装的原生架构（arm64-v8a / x86_64）Android 系统镜像")
        for value, low, high, label in (
            (self.memory_mb, 512, 32768, "内存 MiB"), (self.cpus, 1, 32, "CPU 数量"),
            (self.disk_gb, 2, 512, "磁盘空间 GiB"),
            (self.width, 240, 3840, "屏幕宽度"), (self.height, 320, 3840, "屏幕高度"),
            (self.density, 120, 640, "屏幕密度"),
        ):
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{label}必须在 {low}–{high} 之间")
        if self.gpu not in ("auto", "software"):
            raise ValueError("无效的 GPU 模式")
        dns = self.dns_server
        if not isinstance(dns, str):
            raise ValueError("DNS 必须是最多 4 个逗号分隔的 IP 地址（留空自动检测）")
        dns = dns.strip()
        if dns and not DNS_PATTERN.fullmatch(dns):
            raise ValueError("DNS 必须是最多 4 个逗号分隔的 IP 地址（留空自动检测）")
        if dns and dns.lower() not in ("auto", "host"):
            for server in dns.split(","):
                try:
                    ipaddress.ip_address(server.strip())
                except ValueError:
                    raise ValueError(f"DNS 地址无效：{server.strip()}") from None


class AndroidTools:
    def __init__(self, sdk_root=""):
        self.root = self.discover(sdk_root)
        self._adb_started = False

    @staticmethod
    def discover(explicit=""):
        if explicit:
            return Path(explicit).expanduser().resolve()
        candidates = [os.environ.get("ANDROID_HOME"), os.environ.get("ANDROID_SDK_ROOT")]
        for candidate in candidates:
            if candidate and Path(candidate).expanduser().is_dir():
                return Path(candidate).expanduser().resolve()
        home_candidates = []
        try:
            home = Path.home()
            home_candidates += [str(home / "Library/Android/sdk"), str(home / "Android/Sdk")]
        except RuntimeError:
            pass
        if os.environ.get("LOCALAPPDATA"):
            home_candidates.append(str(Path(os.environ["LOCALAPPDATA"]) / "Android/Sdk"))
        for candidate in home_candidates:
            if candidate and Path(candidate).expanduser().is_dir():
                return Path(candidate).expanduser().resolve()
        return None

    def find(self, tool):
        if self.root is None:
            raise FileNotFoundError("未找到 Android SDK，请选择 SDK 根目录（不是 emulator 子目录）")
        suffix = ".exe" if sys.platform == "win32" else ""
        if tool in ("avdmanager", "sdkmanager"):
            suffix = ".bat" if sys.platform == "win32" else ""
            latest = self.root / "cmdline-tools/latest/bin" / (tool + suffix)
            candidates = [latest]
            cmdline = self.root / "cmdline-tools"
            if cmdline.is_dir():
                def version_key(path):
                    return tuple(int(part) for part in re.findall(r"\d+", path.parent.parent.name))
                candidates += sorted(cmdline.glob(f"*/bin/{tool}{suffix}"), key=version_key, reverse=True)
            candidates.append(self.root / "tools/bin" / (tool + suffix))
        else:
            directory = {"emulator": "emulator", "adb": "platform-tools"}.get(tool)
            if directory is None:
                raise ValueError("未知的 Android SDK 工具")
            candidates = [self.root / directory / (tool + suffix)]
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        raise FileNotFoundError(f"SDK 缺少 {tool}，请在 Android Studio 的 SDK Manager 中安装对应组件")

    @staticmethod
    def studio_java_homes():
        if sys.platform == "darwin":
            return [base / "Android Studio.app/Contents/jbr/Contents/Home"
                    for base in (Path("/Applications"), Path.home() / "Applications")]
        if sys.platform == "win32":
            return [Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Android/Android Studio/jbr"]
        return [Path("/opt/android-studio/jbr"), Path("/usr/local/android-studio/jbr")]

    def java_home(self):
        # SDK toolchains should use Studio's matching runtime, not an unrelated
        # older JAVA_HOME inherited by the terminal. An explicit QUM override wins.
        override = os.environ.get("QUM_ANDROID_JAVA_HOME", "")
        if override:
            return Path(override).expanduser().resolve()
        executable = "java.exe" if sys.platform == "win32" else "java"
        for home in self.studio_java_homes():
            if (home / "bin" / executable).is_file():
                return home
        managed = managed_jdk_home()
        if managed:
            return managed
        inherited = os.environ.get("JAVA_HOME", "")
        if inherited:
            return Path(inherited).expanduser().resolve()
        # 从 Finder / 开始菜单启动的程序不继承终端的 JAVA_HOME，查找常见的系统 JDK 位置。
        for home in self.system_java_homes():
            if (home / "bin" / executable).is_file():
                return home
        return None

    @staticmethod
    def system_java_homes():
        homes = []
        if sys.platform == "darwin":
            try:
                found = subprocess.run(["/usr/libexec/java_home", "-v", "17+"], capture_output=True,
                                       text=True, timeout=10)
                if found.returncode == 0 and found.stdout.strip():
                    homes.append(Path(found.stdout.strip()))
            except (OSError, subprocess.SubprocessError):
                pass
            for prefix in ("/opt/homebrew/opt", "/usr/local/opt"):
                for name in ("openjdk@21", "openjdk@17", "openjdk"):
                    homes.append(Path(prefix) / name / "libexec/openjdk.jdk/Contents/Home")
        elif sys.platform == "win32":
            program = Path(os.environ.get("ProgramFiles", "C:/Program Files"))
            for vendor in ("Eclipse Adoptium", "Microsoft", "Java", "Zulu"):
                if (program / vendor).is_dir():
                    homes += sorted((program / vendor).glob("*"), reverse=True)
        else:
            if Path("/usr/lib/jvm").is_dir():
                homes += sorted(Path("/usr/lib/jvm").glob("*"), reverse=True)
        return homes

    def environment(self, avd_home):
        env = dict(os.environ)
        java = self.java_home()
        if java:
            env["JAVA_HOME"] = str(java)
            env["PATH"] = str(java / "bin") + os.pathsep + env.get("PATH", "")
        if self.root:
            env["ANDROID_HOME"] = str(self.root)
            env["ANDROID_SDK_ROOT"] = str(self.root)
        env["ANDROID_AVD_HOME"] = str(avd_home)
        # Pin adb locally and let Emulator load its own bundled Qt plugins,
        # rather than inheriting PySide / an offscreen test platform.
        for key in ("ANDROID_SERIAL", "ADB_SERVER_SOCKET", "ANDROID_ADB_SERVER_ADDRESS", "ANDROID_ADB_SERVER_PORT", "ADB_SERVER_PORT",
                    "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH", "QT_QPA_PLATFORM",
                    "QML2_IMPORT_PATH", "QML_IMPORT_PATH"):
            env.pop(key, None)
        return env

    def run(self, tool, arguments, env, timeout=15, input_text=None):
        if tool == "adb":
            if not self._adb_started:
                # -H 127.0.0.1 is classified as a remote server by adb and cannot
                # auto-start a daemon. Bootstrap with default localhost binding
                # first; never use -a or kill an existing shared server.
                started = subprocess.run(
                    [str(self.find("adb")), "-P", "5037", "start-server"], env=env,
                    capture_output=True, encoding="utf-8", errors="replace", timeout=15,
                )
                if started.returncode:
                    raise RuntimeError("无法启动本机 ADB 服务：" + (started.stdout + "\n" + started.stderr).strip()[-4000:])
                self._adb_started = True
            arguments = ["-H", "127.0.0.1", "-P", "5037", *arguments]
        result = subprocess.run(
            windows_batch_command([str(self.find(tool)), *arguments]), env=env, input=input_text,
            capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
        if result.returncode:
            if tool == "adb":
                self._adb_started = False  # Retry bootstrap if the server was stopped externally.
            detail = (result.stdout + "\n" + result.stderr).strip()[-4000:]
            raise RuntimeError(f"{tool} 执行失败：{detail or result.returncode}")
        return result.stdout.strip()

    def image_path(self, package):
        if not IMAGE_PATTERN.fullmatch(package):
            raise ValueError("无效的 Android 系统镜像包名")
        if not self.root:
            raise FileNotFoundError("请先选择 Android SDK")
        return self.root.joinpath(*package.split(";"))

    def installed_images(self, abi=None):
        if not self.root:
            return []
        target_abi = abi or native_abi()
        result = []
        for image in (self.root / "system-images").glob(f"android-*/*/{target_abi}/system.img"):
            package = ";".join(image.parent.relative_to(self.root).parts)
            if IMAGE_PATTERN.fullmatch(package):
                result.append(package)
        return sorted(result, key=lambda package: (
            tuple(int(part) for part in package.split(";")[1].removeprefix("android-").split(".")), package,
        ), reverse=True)

    def diagnostics(self):
        abi = native_abi()
        label = native_arch_label()
        result = [f"SDK：{self.root or '未找到'}", f"主机架构：{host_arch()}（原生镜像 ABI：{abi}）",
                  f"SDK Java：{self.java_home() or '使用 PATH 中的 Java'}"]
        for tool in ("emulator", "adb", "avdmanager", "sdkmanager"):
            try:
                result.append(f"✓ {tool}：{self.find(tool)}")
            except FileNotFoundError as exc:
                result.append(f"✗ {tool}：{exc}")
        images = self.installed_images(abi)
        result.append(f"{label} 系统镜像：{len(images)} 个")
        return "\n".join(result), images


class AndroidManager:
    def __init__(self, store: Store, tools: AndroidTools):
        self.store = store
        self.tools = tools
        self.root = store.root / "android"
        self.devices = self.root / "devices"
        self.avd_home = self.root / "avds"
        self.devices.mkdir(parents=True, exist_ok=True)
        self.avd_home.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.processes = {}
        self.handoff = set()  # launcher exited 0 after handing off to the real emulator process
        self.online = set()  # devices whose adb identity was verified at least once
        self.warnings = []
        self.failures = {}
        self._direct_net_last_attempt = 0.0

    def directory(self, config):
        config.validate()
        path = self.devices / config.id
        if path.is_symlink():
            raise ValueError("Android 设备目录不能是符号链接")
        return path

    def list_devices(self):
        result = []
        self.warnings = []
        for path in self.devices.glob("*/config.json"):
            try:
                config = AndroidConfig.from_dict(json.loads(path.read_text(encoding="utf-8")))
                if path.parent != self.directory(config):
                    raise ValueError("设备 ID 与目录不匹配")
                result.append(config)
            except (OSError, ValueError, TypeError) as exc:
                self.warnings.append(f"{path}: {exc}")
        return sorted(result, key=lambda config: config.name.casefold())

    def _hardware(self, config):
        path = self.directory(config) / "device.avd/config.ini"
        if not path.is_file():
            raise FileNotFoundError(f"AVD 配置不存在：{path}")
        lines = path.read_text(encoding="utf-8").splitlines()
        values = {
            "hw.ramSize": str(config.effective_memory_mb), "hw.cpu.ncore": str(config.cpus),
            "hw.lcd.width": str(config.width), "hw.lcd.height": str(config.height),
            "hw.lcd.density": str(config.density), "hw.keyboard": "yes",
            "hw.gpu.enabled": "yes", "hw.gpu.mode": config.gpu,
            "hw.sdCard": "no", "hw.audioInput": "no", "hw.camera.back": "none",
            "hw.camera.front": "none", "showDeviceFrame": "no", "skin.dynamic": "yes",
            "skin.name": f"{config.width}x{config.height}",
            "AvdId": config.avd_name, "avd.ini.displayname": config.name,
        }
        # The AVD owns its disk capacity. Never reset an expanded disk
        # when changing unrelated settings such as RAM, resolution or GPU.
        if not any(line.split("=", 1)[0].strip() == "disk.dataPartition.size" for line in lines):
            values["disk.dataPartition.size"] = f"{config.disk_gb}G"
        lines = [line for line in lines if line.split("=", 1)[0].strip() not in values]
        lines.extend(f"{key}={value}" for key, value in values.items())
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def create(self, config):
        with self.lock:
            config.validate()
            if not (self.tools.image_path(config.image) / "system.img").is_file():
                raise FileNotFoundError(f"系统镜像尚未安装，请在 SDK Manager 中安装对应 {image_arch_label(config.image)} 镜像")
            directory = self.directory(config)
            directory.mkdir(exist_ok=False)
            registry = self.avd_home / f"{config.avd_name}.ini"
            if registry.exists():
                directory.rmdir()
                raise FileExistsError("AVD 注册名已存在，不能覆盖")
            try:
                self.tools.run("avdmanager", [
                    "create", "avd", "--name", config.avd_name, "--package", config.image,
                    "--path", str(directory / "device.avd"),
                ], self.tools.environment(self.avd_home), timeout=120, input_text="no\n")
                self._hardware(config)
                write_json(directory / "config.json", asdict(config))
            except BaseException:
                registry.unlink(missing_ok=True)
                shutil.rmtree(directory)
                raise

    def _runtime(self, config):
        path = self.directory(config) / "runtime.json"
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or type(data.get("pid")) is not int or data["pid"] <= 0
                    or type(data.get("port")) is not int or data["port"] % 2
                    or not 5554 <= data["port"] <= 5584
                    or data.get("avd") != config.avd_name):
                raise ValueError("无效的运行记录")
            return data
        except (ValueError, TypeError, KeyError) as exc:
            raise RuntimeError(f"Android 运行记录损坏；请确认 Emulator 已退出后再移除 {path}") from exc

    def _cleanup(self, config):
        (self.directory(config) / "runtime.json").unlink(missing_ok=True)

    def _adb(self, runtime, arguments, timeout=4):
        return self.tools.run("adb", ["-s", f"emulator-{runtime['port']}", *arguments],
                              self.tools.environment(self.avd_home), timeout=timeout)

    def _verify(self, config, runtime):
        name = self._adb(runtime, ["emu", "avd", "name"])
        lines = [line.strip() for line in name.splitlines() if line.strip() and line.strip() != "OK"]
        if lines != [config.avd_name]:
            raise AndroidIdentityError("ADB 设备身份不匹配，拒绝操作其他模拟器")

    def status(self, config):
        with self.lock:
            runtime = self._runtime(config)
            if runtime is None:
                return VMStatus(ERROR, self.failures[config.id]) if config.id in self.failures else VMStatus(STOPPED)
            process = self.processes.get(config.id)
            code = process.poll() if process else None
            if process and code is not None:
                self.processes.pop(config.id, None)
                if code:
                    self._cleanup(config)
                    self.failures[config.id] = format_emulator_failure(self.log_tail(config))
                    return VMStatus(ERROR, self.failures[config.id])
                # Windows emulator.exe is only a launcher: it spawns qemu and exits 0.
                # Keep the runtime record and track the real instance through adb.
                self.handoff.add(config.id)
            try:
                self._verify(config, runtime)
                self.online.add(config.id)
                completed = self._adb(runtime, ["shell", "getprop", "sys.boot_completed"])
                if completed.strip() == "1":
                    self._maybe_ensure_direct_net()
                    return VMStatus(RUNNING)
                return VMStatus(BOOTING)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                age = time.time() - runtime.get("started", 0) if isinstance(runtime.get("started"), (float, int)) else 999
                launching = config.id in self.handoff and config.id not in self.online and age < 180
                if not pid_alive(runtime["pid"]) and not launching:
                    self.handoff.discard(config.id)
                    self.online.discard(config.id)
                    self._cleanup(config)
                    return VMStatus(STOPPED)
                state = BOOTING if age < 180 and not isinstance(exc, AndroidIdentityError) else UNKNOWN
                return VMStatus(state, str(exc))

    def _maybe_ensure_direct_net(self):
        if (sys.platform != "darwin" or type(self.tools) is not AndroidTools
                or os.environ.get("QUM_DISABLE_DIRECT_NET") == "1"):
            return
        root = Path(__file__).resolve().parent.parent
        script = root / "scripts" / "android_direct_net.py"
        tunnel_bin = root / "tools" / "hev-socks5-tunnel" / "hev-socks5-tunnel-android-arm64-v8a"
        if not (script.is_file() and tunnel_bin.is_file()):
            return
        for pid_file in (
            Path.home() / "Library" / "Application Support" / "QUM" / "direct_net" / "android_direct_net.pid",
            root / "temp" / "android_direct_net.pid",
        ):
            if pid_file.is_file():
                try:
                    if pid_alive(int(pid_file.read_text(encoding="utf-8").strip())):
                        return
                except (OSError, ValueError):
                    pass
        now = time.monotonic()
        if now - self._direct_net_last_attempt < 15:
            return
        self._direct_net_last_attempt = now
        try:
            adb_path = str(self.tools.find("adb"))
        except FileNotFoundError:
            return

        def _launch():
            env = dict(os.environ)
            temp_dir = root / "temp"
            env.setdefault("PYTHONPYCACHEPREFIX", str(temp_dir / "pycache"))
            env.setdefault("TMPDIR", str(temp_dir))
            subprocess.run(
                [sys.executable, "-m", "scripts.android_direct_net", "--adb", adb_path, "--start-bg"],
                cwd=str(root), env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
            )

        threading.Thread(target=_launch, name="qum-direct-net", daemon=True).start()

    def _require_stopped(self, config):
        if self.status(config).state not in (STOPPED, ERROR):
            raise RuntimeError("请先关闭 Android 设备；连接异常时不要重复启动或删除设备")

    def _free_port(self):
        output = self.tools.run("adb", ["devices"], self.tools.environment(self.avd_home))
        occupied = {int(port) for port in re.findall(r"^emulator-(\d+)\s", output, re.M)}
        for port in range(5554, 5585, 2):
            if port in occupied:
                continue
            sockets = []
            try:
                for candidate in (port, port + 1):
                    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    sockets.append(listener)
                    listener.bind(("127.0.0.1", candidate))
                return port
            except OSError:
                continue
            finally:
                for listener in sockets:
                    listener.close()
        raise RuntimeError("没有可用的 Android Emulator 本机端口（5554–5585）")

    def build_command(self, config, port):
        config.validate()
        abi = image_abi(config.image)
        expected_abi = native_abi()
        if abi != expected_abi:
            raise RuntimeError(f"{image_arch_label(config.image)}（{abi}）Android Emulator 需要对应架构宿主；"
                               f"当前宿主为 {host_arch()}（仅支持 {expected_abi} 原生模拟）")
        if not (self.tools.image_path(config.image) / "system.img").is_file():
            raise FileNotFoundError(f"Android {image_arch_label(config.image)} 系统镜像已被移动或删除")
        return [str(self.tools.find("emulator")), "-avd", config.avd_name,
                "-port", str(port), "-memory", str(config.effective_memory_mb), "-cores", str(config.cpus),
                "-gpu", config.gpu, "-accel", "on", "-no-snapshot", "-no-boot-anim",
                "-camera-back", "none", "-camera-front", "none", "-no-audio",
                *(dns_argument(effective_dns_servers(config)))]

    def start(self, config):
        with self.lock:
            self._require_stopped(config)
            port = self._free_port()
            command = self.build_command(config, port)
            path = self.directory(config)
            if (path / "emulator.log").exists():
                os.replace(path / "emulator.log", path / "emulator.previous.log")
            with (path / "emulator.log").open("wb") as log:
                process = subprocess.Popen(command, env=self.tools.environment(self.avd_home),
                                           stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                           cwd=str(path))
            self.processes[config.id] = process
            try:
                write_json(path / "runtime.json", {"pid": process.pid, "port": port,
                                                   "avd": config.avd_name, "started": time.time()})
            except BaseException:
                self._terminate_owned(config)
                raise
            self.failures.pop(config.id, None)
            # Return promptly; Android boot completion is tracked separately via adb.
            time.sleep(0.35)
            if process.poll() is not None:
                state = self.status(config)
                raise RuntimeError(state.detail or format_emulator_failure(self.log_tail(config)))

    def _terminate_owned(self, config):
        process = self.processes.pop(config.id, None)
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=4)

    def stop(self, config):
        """Request official emulator shutdown, not a phone power-button toggle."""
        with self.lock:
            runtime = self._runtime(config)
            if not runtime:
                return
            self._verify(config, runtime)
            self._adb(runtime, ["emu", "kill"], timeout=10)
            # Keep runtime until process exit is observed by the next status poll.

    def force_stop(self, config):
        with self.lock:
            if config.id in self.processes:
                self._terminate_owned(config)
                self._cleanup(config)
            else:
                # Never kill an unverified recovered PID (it could have been reused).
                self.stop(config)
                deadline = time.monotonic() + 12
                while time.monotonic() < deadline:
                    if self.status(config).state in (STOPPED, ERROR):
                        return
                    time.sleep(0.2)
                raise RuntimeError("Emulator 尚未退出，请检查对应窗口；不会强杀恢复进程的 PID")

    def reboot(self, config):
        with self.lock:
            runtime = self._ready(config)
            self._adb(runtime, ["reboot"], timeout=10)

    def _ready(self, config):
        runtime = self._runtime(config)
        if not runtime:
            raise RuntimeError("Android 设备未启动")
        self._verify(config, runtime)
        if self._adb(runtime, ["shell", "getprop", "sys.boot_completed"]).strip() != "1":
            raise RuntimeError("Android 尚未启动完成，请稍后重试")
        return runtime

    def list_installed_apks(self, config):
        """List installed packages for the active Android user, including system apps.

        Uses bulk read-only queries; no APK pulling, per-package shell calls,
        uninstalled (-u) records, or physical / remote device selection.
        """
        with self.lock:
            runtime = self._ready(config)
            return read_installed_apks(lambda arguments, timeout=4: self._adb(runtime, arguments, timeout))

    def copy_apk(self, config, app, destination):
        with self.lock:
            runtime = self._ready(config)
            return copy_installed_apk(lambda arguments, timeout=4: self._adb(runtime, arguments, timeout),
                                      app, destination)

    def install_apk(self, config, apk):
        apk = Path(apk).expanduser().resolve()
        if not apk.is_file() or apk.suffix.lower() != ".apk":
            raise ValueError("请选择存在的 .apk 文件；本版不支持 AAB / split APK")
        with self.lock:
            runtime = self._ready(config)
            result = self._adb(runtime, ["install", "-r", str(apk)], timeout=180)
            if "Success" not in result.splitlines():
                raise RuntimeError(result or "APK 安装没有返回成功状态")
            return result

    def update(self, config):
        with self.lock:
            self._require_stopped(config)
            config.validate()
            previous = AndroidConfig.from_dict(json.loads((self.directory(config) / "config.json").read_text(encoding="utf-8")))
            if config.image != previous.image:
                raise ValueError("已有 AVD 不能切换系统镜像，请创建新设备")
            if config.disk_gb != previous.disk_gb:
                raise ValueError("已有 AVD 不能直接修改磁盘空间，请创建新设备")
            self._hardware(config)
            write_json(self.directory(config) / "config.json", asdict(config))

    def delete(self, config):
        with self.lock:
            self._require_stopped(config)
            (self.avd_home / f"{config.avd_name}.ini").unlink(missing_ok=True)
            shutil.rmtree(self.directory(config))
            self.failures.pop(config.id, None)

    def log_tail(self, config):
        path = self.directory(config) / "emulator.log"
        if not path.exists():
            return "暂无 Android Emulator 日志"
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 16000))
            return handle.read().decode("utf-8", errors="replace")
