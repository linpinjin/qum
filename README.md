# QUM

中文桌面管理器，管理 **官方 Android Emulator / ARM64 AVD**，以及 **ADB / scrcpy USB 安卓真机**。使用 Python + Qt（PySide6 Essentials）。

> 这是可运行的 MVP。已不再包含 QEMU 虚拟机功能。

## 已实现

- 独立 Android ARM64 管理页：SDK 检查、已安装镜像发现、AVD 创建与配置、启动、关闭、重启及 APK 安装。
- 「已安装 APK」页：列出当前用户的系统 / 用户应用，支持搜索、筛选与刷新。
- Android 模拟器启动完成通过 `sys.boot_completed` 检查；模拟器 ADB 命令限定本机服务和匹配名称的 QUM AVD。
- 模拟器 DNS 兜底：宿主 DNS 若属于代理软件的 fake-IP 段（`198.18.0.0/15`，Clash / Surge / Shadowrocket 等），启动时自动追加 `-dns-server 223.5.5.5,119.29.29.29`。fake-IP 会被代理回收复用，而游戏常缓存 DNS 结果，导致连到已失效地址、下载卡住或只显示「正在连接中」；也可在设备配置里手动填写 DNS 覆盖。
- 管理器退出后可让模拟器后台运行；再次启动时重新连接。
- 独立「真实设备」页：USB 识别、授权 / 离线提示、设备信息、已安装应用、确认后安装 APK、保存截图、读取日志，以及 scrcpy 控制 / 只读投屏。
- 菜单栏「设置 → 运行环境…」（`Ctrl+,` / `Cmd+,`）：检查并引导安装 JDK 17+、Android 命令行工具、Platform-Tools、Emulator、ARM64 系统镜像及 scrcpy，显示安装状态与实时日志。

## 快速启动

需要 Python 3.9+ 和 Qt 支持的桌面系统，并另装 Android SDK；真机仅需 Platform-Tools，投屏另需 scrcpy，无需安装 Studio、Emulator 或系统镜像。发行包可用 `python -m scripts.build_app` 构建（见下文）。

### 1. 安装并运行管理器

macOS / Linux，在项目根目录执行：

```bash
mkdir -p temp
export TMPDIR="$PWD/temp"
export PYTHONPYCACHEPREFIX="$PWD/temp/pycache"

# 纯 Python 单元测试，无需安装 Qt；Qt / 真实 Android 测试自动跳过
python3 -m unittest discover -s tests -v

# 包含 Qt 界面测试与真实 Android 引导测试
QUM_TEST_GUI=1 QUM_TEST_ANDROID=1 .venv/bin/python -m unittest discover -s tests -v
```

- 真实 Android 测试在 `temp/` 中创建独立 AVD，使用软件 GPU / 无窗口模式，验证 `sys.boot_completed=1`、`arm64-v8a`、系统应用列表读取和正常关闭。
- 本次还在持久化 QUM 设备上验证了 HVF / 自动 GPU、有窗口启动、恢复连接和重启（确认 boot ID 改变）。额外生成无权限的本地测试 APK，通过 QUM 安装、启动后卸载；截图与验证结果保留在 `temp/android-apk-smoke/screen.png`、`temp/android-verification.json`，不纳入版本控制。
- 未验证第三方 Android 应用 / Google Play 账号 / DRM 兼容性，以及 Windows / Linux 宿主机上的界面与加速器。

安装并接受 SDK 许可、准备 ARM64 镜像后，可单独运行真实 Android 引导测试（不自动下载任何组件；临时 AVD 位于 `temp/`，结束后清理）：

```bash
ANDROID_HOME="$HOME/Library/Android/sdk" QUM_TEST_ANDROID=1 \
  .venv/bin/python -m unittest tests.test_android_integration -v
```

该测试最多等待 6 分钟，以无窗口软件渲染方式验证 `sys.boot_completed=1`、ARM64 ABI 与关闭流程，不安装 APK，不接触已有 AVD。

## 打包

```bash
python -m pip install -e ".[build]"
python -m scripts.build_app --clean [--dmg]
```

必须在目标系统上构建（macOS 生成 `.app` / zip / dmg，Windows 生成文件夹程序 / zip），产物位于 `dist/`。

## 代码结构

- `qum/app.py`：Qt 主窗口（Android / 真实设备两页）、后台任务。
- `qum/model.py`：宿主架构检测。
- `qum/storage.py`：设置持久化、原子写入、实例锁。
- `qum/manager.py`：共用的运行状态常量与进程存活检测。
- `qum/android.py`：Android SDK、ARM64 AVD 生命周期、定向 ADB 与 APK 安装。
- `qum/android_ui.py`：Android 模拟器管理页和专用配置对话框。
- `qum/real_device.py`：USB 真机发现、授权 / transport 校验、定向操作、scrcpy 本机会话。
- `qum/real_device_ui.py`：独立真实设备页、确认流程和异步结果隔离。
- `qum/apk_list.py`：模拟器与真机共用的应用表格、搜索 / 类型筛选、右键主 APK 复制与保存对话框。
- `qum/setup.py`：运行环境检测与依赖下载 / 校验 / 安装（JDK、Android SDK 组件、scrcpy）。
- `qum/setup_ui.py`：菜单栏「设置 → 运行环境…」引导安装对话框。
- `scripts/configure_android.py`：SDK 检查、可重复执行的独立 Android 设备配置与启动验证。
- `scripts/build_app.py`：PyInstaller 打包工具。
- `tests/`：Android / 真机后端与 Qt 测试。
