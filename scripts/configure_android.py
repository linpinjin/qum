"""Configure QUM's SDK and create/reuse an independent native-ABI AVD.

Run from the project root: python -m scripts.configure_android --start
Does not download components, accept licenses, or touch Android Studio's AVDs.
"""
from __future__ import annotations

import argparse
import sys
import time
from dataclasses import replace

from qum.android import AndroidConfig, AndroidManager, AndroidTools, native_abi, native_arch_label
from qum.manager import ERROR, RUNNING, STOPPED, UNKNOWN
from qum.storage import Store


def check_memory_request(config, requested):
    if requested is not None and requested < config.minimum_memory_mb:
        raise ValueError(f"该镜像至少需要 {config.minimum_memory_mb} MiB；更小的内存请求不会生效")


def configure(store, tools, name=None, image=None, memory=None, cpus=None, gpu=None):
    name = name or f"Android {native_arch_label()}"
    for tool in ("emulator", "adb", "avdmanager", "sdkmanager"):
        tools.find(tool)
    images = tools.installed_images()
    if not images:
        raise RuntimeError(f"SDK 中没有完整的 {native_arch_label()} 系统镜像，请先在 SDK Manager 安装 {native_abi()} 镜像")
    if image is not None and image not in images:
        raise ValueError(f"未安装所选 {native_arch_label()} 系统镜像：{image}")
    manager = AndroidManager(store, tools)
    devices = manager.list_devices()
    if manager.warnings:
        raise RuntimeError("存在无法读取的 Android 配置，请先检查：\n" + "\n".join(manager.warnings))
    matches = [config for config in devices if config.name == name]
    if len(matches) > 1:
        raise RuntimeError("有多台同名设备，请在界面中选择，或使用 --name 指定其他名称")
    if matches:
        config = matches[0]
        image = image or config.image
        if image not in images:
            raise ValueError(f"已有设备使用的镜像已被移除：{image}")
        if config.image != image:
            raise ValueError("同名设备使用其他镜像；不会覆盖，请用 --name 指定新名称")
        changes = {key: value for key, value in (("memory_mb", memory), ("cpus", cpus), ("gpu", gpu)) if value is not None}
        updated = replace(config, **changes)
        check_memory_request(updated, memory)
        if updated != config:
            manager.update(updated)
        config = updated
        print(f"复用设备：{config.name} ({config.id})", flush=True)
    else:
        config = AndroidConfig.new(name=name, image=image or images[0])
        config = replace(config, memory_mb=memory if memory is not None else config.memory_mb,
                         cpus=cpus if cpus is not None else config.cpus,
                         gpu=gpu if gpu is not None else config.gpu)
        check_memory_request(config, memory)
        manager.create(config)
        print(f"已创建设备：{config.name} ({config.id})", flush=True)
    store.save_android_sdk(str(tools.root))
    print(f"镜像：{config.image}\n有效内存：{config.effective_memory_mb} MiB · CPU：{config.cpus} · GPU：{config.gpu}", flush=True)
    if config.memory_mb < config.minimum_memory_mb:
        print(f"注意：原配置请求 {config.memory_mb} MiB，已按该镜像的最低内存计算。", flush=True)
    print(f"设备目录：{manager.directory(config)}", flush=True)
    return manager, config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk", default="", help="Android SDK 根目录，默认自动发现")
    parser.add_argument("--name", default=f"Android {native_arch_label()}")
    parser.add_argument("--image", help="已安装镜像包名；留空选择最新数字 API（含 37.0 等点分版本）")
    parser.add_argument("--memory", type=int, help="内存 MiB；已有设备未指定则保留")
    parser.add_argument("--cpus", type=int, help="CPU 数量；已有设备未指定则保留")
    parser.add_argument("--gpu", choices=("auto", "software"))
    parser.add_argument("--start", action="store_true", help="启动并等待 Android 引导完成；成功后保留窗口运行")
    parser.add_argument("--timeout", type=int, default=360)
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout 必须为正数")
    store = None
    manager = config = None
    started = False
    try:
        store = Store()
        store.acquire_lock()
        tools = AndroidTools(args.sdk or store.settings().get("android_sdk", ""))
        print(tools.diagnostics()[0], flush=True)
        manager, config = configure(store, tools, args.name.strip(), args.image, args.memory, args.cpus, args.gpu)
        if args.start:
            state = manager.status(config)
            if state.state in (STOPPED, ERROR):
                print(tools.run("emulator", ["-accel-check"], tools.environment(manager.avd_home)), flush=True)
                manager.start(config)
                started = True
            elif state.state == UNKNOWN:
                raise RuntimeError(state.detail or "已有 Emulator 连接异常，请手动检查，不会重复启动")
            deadline = time.monotonic() + args.timeout
            previous = None
            while time.monotonic() < deadline:
                state = manager.status(config)
                if state.state != previous:
                    print("设备状态：" + state.state, flush=True)
                    previous = state.state
                if state.state == RUNNING:
                    print("验证成功：Android sys.boot_completed=1；可打开 QUM 的 Android 页继续操作。", flush=True)
                    return 0
                if state.state in (STOPPED, ERROR):
                    raise RuntimeError(state.detail or manager.log_tail(config))
                time.sleep(2)
            raise TimeoutError("Android 引导超时：\n" + manager.log_tail(config))
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        if started and manager and config:
            manager.force_stop(config)
        print(f"配置失败：{exc}", file=sys.stderr, flush=True)
        return 1
    finally:
        if store:
            store.close()


if __name__ == "__main__":
    raise SystemExit(main())
