"""QUM 打包工具：用 PyInstaller 生成 macOS .app / Windows 文件夹程序，并压缩成分发包。

必须在目标系统上构建（macOS 构建 mac 包，Windows 构建 Windows 包）。

用法（项目根目录）：
    python -m pip install -e ".[build]"
    python -m scripts.build_app            # 构建并生成 zip（macOS 另可加 --dmg）
    python -m scripts.build_app --clean --dmg

产物在 dist/；中间文件在 temp/build/。
"""
from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEMP = ROOT / "temp"
APP_NAME = "QUM"
ENTRY = ROOT / "scripts" / "qum_entry.py"


def read_version() -> str:
    for line in (ROOT / "pyproject.toml").read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("version"):
            return line.split("=", 1)[1].strip().strip('"')
    return "0.0.0"


def run(cmd: list, **kw) -> None:
    print("+", " ".join(str(c) for c in cmd), flush=True)
    subprocess.run([str(c) for c in cmd], check=True, **kw)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--clean", action="store_true", help="构建前清理 dist/ 与 temp/build/")
    p.add_argument("--no-archive", action="store_true", help="不生成 zip 压缩包")
    p.add_argument("--dmg", action="store_true", help="macOS：额外生成 .dmg")
    p.add_argument("--icon", help="可选图标（macOS .icns / Windows .ico）")
    p.add_argument("--codesign-identity", help="macOS：签名身份；省略则使用 ad-hoc 签名")
    args = p.parse_args()

    system = platform.system()
    if system not in ("Darwin", "Windows"):
        print("仅支持在 macOS 或 Windows 上构建。", file=sys.stderr)
        return 2
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print('缺少 PyInstaller，请先执行：python -m pip install -e ".[build]"', file=sys.stderr)
        return 2

    TEMP.mkdir(exist_ok=True)
    os.environ["TMPDIR"] = os.environ["TEMP"] = os.environ["TMP"] = str(TEMP)
    os.environ["PYTHONPYCACHEPREFIX"] = str(TEMP / "pycache")
    tempfile.tempdir = str(TEMP)
    os.environ["PYINSTALLER_CONFIG_DIR"] = str(TEMP / "pyinstaller-cache")

    work = TEMP / "build"
    dist = ROOT / "dist"
    if args.clean:
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(dist, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)

    version = read_version()
    cmd = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--windowed",
        "--name", APP_NAME,
        "--distpath", dist, "--workpath", work, "--specpath", work,
        "--paths", ROOT,
        "--collect-submodules", "qum",
        # 项目只用 QtCore/QtGui/QtWidgets，排除其他体积大的模块
        "--exclude-module", "PySide6.QtWebEngineCore",
        "--exclude-module", "PySide6.QtQml",
        "--exclude-module", "PySide6.QtQuick",
        "--exclude-module", "PySide6.Qt3DCore",
    ]
    if system == "Darwin":
        cmd += ["--osx-bundle-identifier", "com.qum.desktop"]
        if args.codesign_identity:
            cmd += ["--codesign-identity", args.codesign_identity]
    icon = Path(args.icon).resolve() if args.icon else (
        ROOT / "qum" / "assets" / ("qum.icns" if system == "Darwin" else "qum.ico")
    )
    if icon.exists():
        cmd += ["--icon", icon]
    cmd += ["--add-data", f"{ROOT / 'qum' / 'assets' / 'qum-icon.svg'}{os.pathsep}qum/assets"]
    cmd.append(ENTRY)
    run(cmd, cwd=ROOT)

    if system == "Darwin":
        app = dist / f"{APP_NAME}.app"
        shutil.rmtree(dist / APP_NAME, ignore_errors=True)  # PyInstaller 的中间目录
        if not app.exists():
            print("未找到生成的 .app", file=sys.stderr)
            return 1
        # 写入版本号
        plist = app / "Contents" / "Info.plist"
        for key in ("CFBundleShortVersionString", "CFBundleVersion"):
            subprocess.run(["/usr/libexec/PlistBuddy", "-c", f"Set :{key} {version}", plist],
                           stderr=subprocess.DEVNULL)
            subprocess.run(["/usr/libexec/PlistBuddy", "-c", f"Add :{key} string {version}", plist],
                           stderr=subprocess.DEVNULL)
        if not args.codesign_identity:
            run(["codesign", "--force", "--deep", "--sign", "-", app])
        arch = platform.machine()
        base = f"{APP_NAME}-{version}-macos-{arch}"
        outputs = [app]
        if not args.no_archive:
            z = dist / f"{base}.zip"
            z.unlink(missing_ok=True)
            run(["ditto", "-c", "-k", "--keepParent", app, z])
            outputs.append(z)
        if args.dmg:
            d = dist / f"{base}.dmg"
            d.unlink(missing_ok=True)
            run(["hdiutil", "create", "-volname", APP_NAME, "-srcfolder", app, "-ov", "-format", "UDZO", d])
            outputs.append(d)
    else:
        folder = dist / APP_NAME
        if not folder.exists():
            print("未找到生成的程序目录", file=sys.stderr)
            return 1
        outputs = [folder]
        if not args.no_archive:
            base = dist / f"{APP_NAME}-{version}-windows-{platform.machine().lower()}"
            z = shutil.make_archive(str(base), "zip", root_dir=dist, base_dir=APP_NAME)
            outputs.append(Path(z))

    print("\n构建完成：")
    for o in outputs:
        print("  ", o)
    print("\n注意：包内不含 Android SDK / scrcpy，用户需自行安装（见 README）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
