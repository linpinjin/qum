from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path


def default_home() -> Path:
    if os.environ.get("QUM_HOME"):
        return Path(os.environ["QUM_HOME"]).expanduser().resolve()
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/QUM"
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "QUM"
    return Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))) / "qum"


def managed_jdk_home():
    """QUM 自己下载的 JDK（设置对话框安装），不存在则返回 None。"""
    root = default_home() / "jdk"
    executable = "java.exe" if sys.platform == "win32" else "java"
    if root.is_dir():
        for path in sorted(root.glob(f"**/bin/{executable}"), key=lambda p: len(p.parts)):
            if len(path.relative_to(root).parts) <= 6:
                return path.parent.parent
    return None


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".qum-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class Store:
    def __init__(self, root: Path = None):
        self.root = (root or default_home()).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = None

    def acquire_lock(self) -> None:
        """Hold an OS-level lock; a crash releases it automatically."""
        lock = open(self.root / ".lock", "a+b")
        try:
            if sys.platform == "win32":
                import msvcrt
                lock.seek(0)
                if not lock.read(1):
                    lock.write(b"0")
                    lock.flush()
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock.close()
            raise RuntimeError("QUM 已在运行，不能同时打开同一个数据目录") from None
        self._lock = lock

    def close(self) -> None:
        if self._lock:
            self._lock.close()
            self._lock = None

    def settings(self) -> dict:
        path = self.root / "settings.json"
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or any(
            not isinstance(data.get(key, ""), str) for key in ("android_sdk",)
        ):
            raise ValueError("settings.json 格式错误")
        return data

    def save_android_sdk(self, directory: str) -> None:
        data = self.settings()
        data["android_sdk"] = directory
        write_json(self.root / "settings.json", data)
