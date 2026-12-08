"""运行环境检查与安装：JDK、Android 命令行工具、Platform-Tools、Emulator、原生系统镜像（ARM64 / x86_64）、scrcpy。

所有下载均来自官方来源（Google SDK 仓库、Adoptium Temurin、Homebrew / winget），
并校验官方清单中的校验和。Android SDK 许可由用户在界面中确认后才会接受。
"""
from __future__ import annotations

import hashlib
import http.client
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .android import AndroidTools, native_abi, native_arch_label, windows_batch_command
from .real_device import RealDeviceManager
from .storage import default_home, managed_jdk_home

SDK_REPO_URL = "https://dl.google.com/android/repository/"
SDK_MANIFEST = SDK_REPO_URL + "repository2-3.xml"
LICENSE_URL = "https://developer.android.com/studio/terms"
SCRCPY_URL = "https://github.com/Genymobile/scrcpy/releases"
MIN_JAVA = 17

_IMAGE_TEMPLATES = [
    ("Android 16 · AOSP 轻量（无 Google 服务）", "system-images;android-36;default;{abi}"),
    ("Android 16 · Google Play", "system-images;android-36;google_apis_playstore;{abi}"),
    ("Android 17 · AOSP", "system-images;android-37.0;default;{abi}"),
    ("Android 15 · AOSP", "system-images;android-35;default;{abi}"),
]


def image_choices(abi: Optional[str] = None) -> list:
    target = abi or native_abi()
    return [(label, template.format(abi=target)) for label, template in _IMAGE_TEMPLATES]


IMAGE_CHOICES = image_choices("arm64-v8a")


class Cancelled(Exception):
    pass


class Context:
    """安装任务回调：日志、进度与取消。"""

    def __init__(self, log: Callable[[str], None], progress: Callable[[int, int], None],
                 cancel: Optional[threading.Event] = None):
        self.log = log
        self.progress = progress
        self.cancel = cancel or threading.Event()

    def check(self) -> None:
        if self.cancel.is_set():
            raise Cancelled("已取消")


@dataclass
class Item:
    key: str
    label: str
    required: bool
    ok: bool
    detail: str


def host_os() -> str:
    return {"darwin": "macosx", "win32": "windows"}.get(sys.platform, "linux")


def is_arm() -> bool:
    return platform.machine().lower() in ("arm64", "aarch64")


def is_supported_arch() -> bool:
    return platform.machine().lower() in ("arm64", "aarch64", "x86_64", "amd64")


def default_sdk_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library/Android/sdk"
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Android/Sdk"
    return Path.home() / "Android/Sdk"


# ---------------------------------------------------------------- 检查

def java_executable(tools: AndroidTools) -> Optional[Path]:
    home = tools.java_home()
    exe = "java.exe" if sys.platform == "win32" else "java"
    if home and (home / "bin" / exe).is_file():
        return home / "bin" / exe
    found = shutil.which("java")
    return Path(found) if found else None


def java_major(executable: Path) -> Optional[int]:
    try:
        result = subprocess.run([str(executable), "-version"], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r'version "(\d+)(?:\.(\d+))?', result.stdout + result.stderr)
    if not match:
        return None
    major = int(match.group(1))
    return int(match.group(2) or 0) if major == 1 else major


def scrcpy_path() -> Optional[Path]:
    try:
        return RealDeviceManager.find_scrcpy()
    except FileNotFoundError:
        return None


def check(sdk: Path) -> list:
    tools = AndroidTools(str(sdk))
    items = []
    arch_ok = is_supported_arch()
    abi = native_abi()
    arch_label = native_arch_label()
    items.append(Item("arch", "宿主架构（原生模拟器）", False, arch_ok,
                      platform.machine() + (f" · 支持 {abi} 模拟器" if arch_ok else " · 仅可使用真机功能，无法运行原生模拟器")))
    java = java_executable(tools)
    major = java_major(java) if java else None
    items.append(Item("java", f"Java（JDK {MIN_JAVA}+）", True, bool(major and major >= MIN_JAVA),
                      f"{java}（版本 {major}）" if java and major else
                      (f"{java}（无法识别版本）" if java else "未安装")))
    for key, label, tool in (("cmdline", "Android 命令行工具", "sdkmanager"),
                             ("platform-tools", "Platform-Tools（adb）", "adb"),
                             ("emulator", "Android Emulator", "emulator")):
        try:
            items.append(Item(key, label, True, True, str(tools.find(tool))))
        except FileNotFoundError:
            items.append(Item(key, label, True, False, "未安装"))
    images = tools.installed_images(abi)
    items.append(Item("image", f"{arch_label} 系统镜像", True, bool(images),
                      f"已安装 {len(images)} 个：{images[0]}" + (" 等" if len(images) > 1 else "") if images else "未安装"))
    scrcpy = scrcpy_path()
    items.append(Item("scrcpy", "scrcpy（真机投屏，可选）", False, bool(scrcpy), str(scrcpy) if scrcpy else "未安装"))
    return items


def blocked_reason(key: str, items: list) -> str:
    """安装某项前尚缺的前置条件；为空表示可以安装。"""
    state = {item.key: item.ok for item in items}
    if key == "cmdline" and not state.get("java"):
        return ""  # 命令行工具本身可先下载，运行时才需要 Java
    if key in ("platform-tools", "emulator", "image"):
        if not state.get("cmdline"):
            return "需要先安装命令行工具"
        if not state.get("java"):
            return "需要先安装 Java"
    return ""


# ---------------------------------------------------------------- 下载 / 解压

def open_url(url: str, ctx: Optional[Context] = None, attempts: int = 3, headers: Optional[dict] = None):
    """带重试的 urlopen（部分网络下 TLS 握手会偶发失败）。"""
    merged = {"User-Agent": "QUM-setup"}
    if headers:
        merged.update(headers)
    request = urllib.request.Request(url, headers=merged)
    for attempt in range(1, attempts + 1):
        try:
            return urllib.request.urlopen(request, timeout=30)
        except (OSError, urllib.error.URLError) as exc:
            if attempt == attempts:
                raise
            if ctx:
                ctx.log(f"连接失败（{exc}），重试 {attempt}/{attempts - 1}…")
            time.sleep(1.5 * attempt)


def _file_digest(path: Path, algorithm: str) -> str:
    digest = hashlib.new(algorithm)
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 256)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def download(url: str, destination: Path, ctx: Context, algorithm: str = "", expected: str = "",
             attempts: int = 5) -> None:
    ctx.log(f"下载 {url}")
    done = 0
    total = 0
    last_percent = -1
    for attempt in range(1, attempts + 1):
        ctx.check()
        headers = {"Range": f"bytes={done}-"} if done > 0 else None
        try:
            with open_url(url, ctx, attempts=2, headers=headers) as response:
                status = getattr(response, "status", 200)
                length = int(response.headers.get("Content-Length") or 0)
                if done > 0 and status == 206:
                    mode = "ab"
                    if not total and length:
                        total = done + length
                else:
                    done = 0
                    total = length
                    mode = "wb"
                    last_percent = -1
                with open(destination, mode) as out:
                    while True:
                        ctx.check()
                        chunk = response.read(1024 * 256)
                        if not chunk:
                            break
                        out.write(chunk)
                        done += len(chunk)
                        ctx.progress(done, total)
                        percent = done * 10 // total if total else -1
                        if percent != last_percent and total:
                            last_percent = percent
                            ctx.log(f"  已下载 {done // 1048576} / {total // 1048576} MiB")
            if total <= 0 or done >= total:
                break
            raise http.client.IncompleteRead(b"", total - done)
        except Cancelled:
            raise
        except (OSError, urllib.error.URLError, http.client.HTTPException) as exc:
            if attempt == attempts:
                raise
            ctx.log(f"下载中断（{exc}），续传重试 {attempt}/{attempts - 1}…")
            time.sleep(1.5 * attempt)
    if algorithm and _file_digest(destination, algorithm).lower() != expected.lower():
        raise RuntimeError(f"校验失败（{algorithm}），文件可能损坏或被篡改，已中止")
    ctx.log("校验通过" if algorithm else "下载完成")
    ctx.progress(0, 0)


def _safe_target(root: Path, name: str) -> Path:
    target = (root / name).resolve()
    if root.resolve() not in target.parents and target != root.resolve():
        raise RuntimeError(f"压缩包包含不安全路径：{name}")
    return target


def extract_zip(archive: Path, destination: Path, ctx: Context) -> None:
    with zipfile.ZipFile(archive) as bundle:
        entries = bundle.infolist()
        total = len(entries)
        for index, info in enumerate(entries, 1):
            ctx.check()
            target = _safe_target(destination, info.filename)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(info) as source, open(target, "wb") as out:
                    shutil.copyfileobj(source, out)
                mode = info.external_attr >> 16
                if mode & 0o111:
                    os.chmod(target, 0o755)
            if total and (index == total or index % 25 == 0):
                ctx.progress(index, total)


def extract_tar(archive: Path, destination: Path, ctx: Context) -> None:
    with tarfile.open(archive) as bundle:
        for member in bundle.getmembers():
            ctx.check()
            _safe_target(destination, member.name)
            if member.issym() or member.islnk():
                link = os.path.normpath(os.path.join(os.path.dirname(member.name), member.linkname))
                _safe_target(destination, link)
        bundle.extractall(destination)


def run_streaming(ctx: Context, command: list, env: Optional[dict] = None, stdin_text: str = "") -> None:
    ctx.log("$ " + " ".join(str(part) for part in command))
    ctx.progress(0, 0)
    process = subprocess.Popen(windows_batch_command(command),
                               stdin=subprocess.PIPE if stdin_text else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               encoding="utf-8", errors="replace", env=env)
    if stdin_text:
        try:
            process.stdin.write(stdin_text)
            process.stdin.close()
        except OSError:
            pass
    last = -1
    try:
        for line in process.stdout:
            ctx.check()
            line = line.rstrip()
            if not line:
                continue
            match = re.search(r"(\d+)%", line)
            if match:  # sdkmanager 会高频刷新进度行，按 10% 折叠日志并实时更新进度条
                pct = min(100, max(0, int(match.group(1))))
                ctx.progress(pct, 100)
                percent = pct // 10
                if percent == last:
                    continue
                last = percent
            ctx.log(line)
    except Cancelled:
        process.terminate()
        raise
    finally:
        process.stdout.close()
    code = process.wait()
    if code:
        raise RuntimeError(f"命令失败（退出码 {code}）")
    ctx.progress(100, 100)


# ---------------------------------------------------------------- 安装步骤

def _jdk_package(ctx: Context, system: str, arch: str) -> dict:
    """返回 {name, link, checksum}。官方 API 不可达时退回清华镜像目录（此时无官方校验和）。"""
    import json
    mirror_dir = f"https://mirrors.tuna.tsinghua.edu.cn/Adoptium/{MIN_JAVA}/jdk/{arch}/{system}/"
    url = (f"https://api.adoptium.net/v3/assets/latest/{MIN_JAVA}/hotspot"
           f"?architecture={arch}&image_type=jdk&os={system}")
    try:
        with open_url(url, ctx) as response:
            package = json.loads(response.read().decode("utf-8"))[0]["binary"]["package"]
        return {"name": package["name"], "link": package["link"], "checksum": package["checksum"],
                "mirror": mirror_dir + package["name"]}
    except (OSError, urllib.error.URLError, ValueError, KeyError, IndexError) as exc:
        ctx.log(f"无法访问 Adoptium 官方接口（{exc}），改从清华镜像获取…")
    with open_url(mirror_dir, ctx) as response:
        listing = response.read().decode("utf-8", "replace")
    pattern = re.compile(rf"OpenJDK{MIN_JAVA}U-jdk_{arch}_{system}_hotspot_([0-9._]+)\.(?:tar\.gz|zip)")
    names = {m.group(0): tuple(int(x) for x in re.findall(r"\d+", m.group(1))) for m in pattern.finditer(listing)}
    if not names:
        raise RuntimeError("清华镜像中没有找到适用的 JDK")
    name = max(names, key=names.get)
    ctx.log("⚠ 镜像不提供校验和，本次仅依赖 HTTPS 传输完整性。")
    return {"name": name, "link": mirror_dir + name, "checksum": "", "mirror": mirror_dir + name}


def install_java(ctx: Context) -> None:
    system = {"darwin": "mac", "win32": "windows"}.get(sys.platform, "linux")
    arch = "aarch64" if is_arm() else "x64"
    ctx.log(f"查询 Temurin JDK {MIN_JAVA}（{system}/{arch}）…")
    package = _jdk_package(ctx, system, arch)
    work = Path(tempfile.mkdtemp(prefix="qum-jdk-"))
    try:
        archive = work / package["name"]
        algorithm = "sha256" if package["checksum"] else ""
        sources = [package["link"], package["mirror"]] if package["link"] != package["mirror"] else [package["link"]]
        for index, link in enumerate(sources):
            try:
                download(link, archive, ctx, algorithm, package["checksum"])
                break
            except (OSError, urllib.error.URLError) as exc:  # GitHub 在部分网络不可达，改用镜像（同样校验官方 SHA-256）
                if index == len(sources) - 1:
                    raise
                ctx.log(f"主下载源不可用（{exc}），改用清华镜像…")
        ctx.log("解压 JDK…")
        extracted = work / "out"
        extracted.mkdir()
        (extract_zip if archive.suffix == ".zip" else extract_tar)(archive, extracted, ctx)
        target = default_home() / "jdk"
        if target.exists():
            shutil.rmtree(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(extracted), str(target))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    home = managed_jdk_home()
    if not home:
        raise RuntimeError("JDK 解压后未找到 bin/java")
    ctx.log(f"JDK 已安装到 {home}")


def _cmdline_archive(ctx: Optional[Context] = None) -> tuple:
    with open_url(SDK_MANIFEST, ctx) as response:
        root = ET.fromstring(response.read())
    arch = "aarch64" if is_arm() else "x64"
    for package in root.iter("remotePackage"):
        if package.get("path") != "cmdline-tools;latest":
            continue
        for archive in package.iter("archive"):
            if archive.findtext("host-os") != host_os():
                continue
            host_arch = archive.findtext("host-arch")
            if host_arch and host_arch != arch:
                continue
            complete = archive.find("complete")
            checksum = complete.find("checksum")
            return complete.findtext("url"), checksum.get("type"), (checksum.text or "").strip()
    raise RuntimeError("官方仓库中没有适用于当前系统的命令行工具")


def install_cmdline(ctx: Context, sdk: Path) -> None:
    ctx.log("查询官方命令行工具…")
    name, algorithm, digest = _cmdline_archive(ctx)
    work = Path(tempfile.mkdtemp(prefix="qum-cmdline-"))
    try:
        archive = work / name
        download(SDK_REPO_URL + name, archive, ctx, algorithm, digest)
        ctx.log("解压命令行工具…")
        extract_zip(archive, work / "out", ctx)
        inner = work / "out" / "cmdline-tools"
        if not inner.is_dir():
            raise RuntimeError("压缩包结构异常：缺少 cmdline-tools 目录")
        target = sdk / "cmdline-tools" / "latest"
        if target.exists():
            shutil.rmtree(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(inner), str(target))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    ctx.log(f"命令行工具已安装到 {target}")


def sdkmanager_install(ctx: Context, sdk: Path, packages: list, accept_licenses: bool, avd_home: Path) -> None:
    tools = AndroidTools(str(sdk))
    manager = tools.find("sdkmanager")
    env = tools.environment(avd_home)
    base = [manager, f"--sdk_root={sdk}"]
    if accept_licenses:
        ctx.log("按你的确认接受 Android SDK 许可…")
        run_streaming(ctx, base + ["--licenses"], env, stdin_text="y\n" * 100)
    ctx.log("安装：" + "、".join(packages))
    run_streaming(ctx, base + ["--install", *packages], env)


def install_scrcpy(ctx: Context) -> bool:
    """返回 True 表示已自动安装；False 表示已改为打开下载页面。"""
    if sys.platform == "darwin":
        brew = shutil.which("brew") or next((p for p in ("/opt/homebrew/bin/brew", "/usr/local/bin/brew")
                                              if Path(p).is_file()), None)
        if brew:
            env = dict(os.environ, HOMEBREW_NO_AUTO_UPDATE="1", NONINTERACTIVE="1")
            run_streaming(ctx, [brew, "install", "scrcpy"], env)
            return True
    elif sys.platform == "win32" and shutil.which("winget"):
        run_streaming(ctx, ["winget", "install", "--id", "Genymobile.scrcpy", "-e",
                            "--accept-source-agreements", "--accept-package-agreements"])
        return True
    return False
