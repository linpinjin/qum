#!/usr/bin/env python3
"""Read the current TLBB2 character through local ADB, without injecting code.

Requires a rooted ARM64 Android Emulator and the matching layout profile.
Uses only /proc reads, dumpsys, pidof, id and sha256sum; no writes/game calls.
"""
from __future__ import annotations

import argparse
import base64
import queue
import threading
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import struct
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))
DEFAULT_PROFILE = ROOT / "results/tlbb2-23.1.0/character-layout.json"
POINTER_MASK = 0x00FFFFFFFFFFFFFF  # Strip Android ARM64 top-byte heap tags.


class ReaderError(RuntimeError):
    pass


class NotInWorld(ReaderError):
    pass


def number(value):
    return int(value, 0) if isinstance(value, str) else int(value)


@dataclass(frozen=True)
class Mapping:
    start: int
    end: int
    permissions: str
    offset: int
    path: str


def parse_maps(text):
    mappings = []
    for line in text.splitlines():
        parts = line.split(None, 5)
        if len(parts) < 5:
            continue
        start, end = (int(n, 16) for n in parts[0].split("-", 1))
        mappings.append(Mapping(start, end, parts[1], int(parts[2], 16),
                                parts[5] if len(parts) == 6 else ""))
    return sorted(mappings, key=lambda m: m.start)


def library_location(mappings, profile):
    """Match executable PT_LOAD ranges, not arbitrary offset-zero file mmaps."""
    candidates = set()
    for m in mappings:
        if "x" not in m.permissions or m.path.rsplit("/", 1)[-1] != profile["library"]:
            continue
        for s in profile["elf_load_segments"]:
            off, va, size = (number(s[k]) for k in ("offset", "vaddr", "filesz"))
            # Android can round a segment's first file offset down by a page.
            if s["flags"] & 1 and 0 <= off - m.offset < 65536:
                bias = m.start - m.offset - (va - off)
                if bias >= 0 and m.offset < off + size:
                    candidates.add((bias, m.path))
    if len(candidates) != 1:
        raise ReaderError("无法唯一定位 libil2cpp.so 的可执行映射，游戏可能尚未加载引擎。")
    return next(iter(candidates))


class MemoryReader:
    def __init__(self, mappings, profile):
        self.mappings = mappings
        self.starts = [m.start for m in mappings]
        self.profile = profile
        self.class_cache = {}

    def _read(self, address, size):
        raise NotImplementedError

    def validate_range(self, address, size):
        address &= POINTER_MASK
        if address < 0x1000 or not 0 < size <= 1024 * 1024:
            raise ReaderError("无效的内存读取范围。")
        i = bisect_right(self.starts, address) - 1
        if i < 0 or "r" not in self.mappings[i].permissions or address + size > self.mappings[i].end:
            raise ReaderError("目标指针不在可读映射中；角色可能正在切换场景。")
        return address, self.mappings[i]

    def read(self, address, size):
        address, _ = self.validate_range(address, size)
        data = self._read(address, size)
        if len(data) != size:
            raise ReaderError("内存读取不完整；请检查 root 权限或重试。")
        return data

    def pointer(self, address):
        return struct.unpack("<Q", self.read(address, 8))[0] & POINTER_MASK

    def fresh_pointer(self, address):
        return self.pointer(address)

    def fresh_read(self, address, size):
        return self.read(address, size)

    def prefetch(self, ranges):
        pass

    def c_string(self, address):
        address &= POINTER_MASK
        i = bisect_right(self.starts, address) - 1
        if i < 0:
            raise ReaderError("无效的类型名称指针。")
        data = self.read(address, min(128, self.mappings[i].end - address))
        if b"\0" not in data:
            raise ReaderError("类型名称超出预期长度。")
        return data.split(b"\0", 1)[0].decode("utf-8")

    def class_identity(self, klass):
        klass &= POINTER_MASK
        if klass not in self.class_cache:
            layout = self.profile["il2cpp"]
            name = self.pointer(klass + number(layout["class_name_offset"]))
            namespace = self.pointer(klass + number(layout["class_namespace_offset"]))
            self.class_cache[klass] = self.c_string(name), self.c_string(namespace) if namespace else ""
        return self.class_cache[klass]

    def check_object(self, address, name, namespace=""):
        if self.class_identity(self.pointer(address)) != (name, namespace):
            raise ReaderError("对象类型与布局不符，已停止读取以避免显示错误数据。")

    def managed_string(self, address):
        address &= POINTER_MASK
        if not address:
            return None
        self.check_object(address, "String", "System")
        layout = self.profile["il2cpp"]
        length = struct.unpack("<i", self.read(address + number(layout["string_length_offset"]), 4))[0]
        if not 0 <= length <= 256:
            raise ReaderError("角色名称长度异常，可能是布局不匹配或场景切换。")
        if not length:
            return ""
        return self.read(address + number(layout["string_data_offset"]), length * 2).decode("utf-16-le")

    def static_fields(self, base, type_name):
        klass = self.pointer(base + number(self.profile["type_info_slots"][type_name]))
        if not klass or klass & 7:
            raise NotInWorld(type_name + " 尚未初始化，请登录并进入角色场景。")
        namespace = self.profile.get("type_info_namespaces", {}).get(type_name, "")
        if self.class_identity(klass) != (type_name, namespace):
            raise ReaderError("TypeInfo 与布局不符，已停止读取。")
        fields = self.pointer(klass + number(self.profile["il2cpp"]["class_static_fields_offset"]))
        if not fields:
            raise NotInWorld(type_name + " 静态数据尚未初始化。")
        return fields

    def decode_fields(self, address, size, fields):
        data = self.read(address, number(size))
        result = {}
        for name, (kind, offset) in fields.items():
            offset = number(offset)
            if kind == "string":
                result[name] = self.managed_string(struct.unpack_from("<Q", data, offset)[0])
            elif kind == "u64_string":
                result[name] = str(struct.unpack_from("<Q", data, offset)[0])
            else:
                value = struct.unpack_from({"i32": "<i", "i64": "<q", "u32": "<I", "f32": "<f", "bool": "<?"}[kind], data, offset)[0]
                if kind == "f32" and not math.isfinite(value):
                    raise ReaderError("浮点字段无效：" + name)
                result[name] = value
        return result


def read_character(memory, base, profile):
    fields = memory.static_fields(base, "ObjManager")
    slot = fields + number(profile["static_fields"]["main_player"])
    main = memory.pointer(slot)
    if not main:
        raise NotInWorld("当前没有主角对象，请登录并进入游戏场景；选角页不支持读取。")
    memory.check_object(main, profile["main_player_class"], profile["main_player_namespace"])
    role = memory.decode_fields(main, profile["main_player_read_size"], profile["main_player_fields"])
    role["profession"] = profile["profession_names"].get(str(role["profession_id"]), "未知")
    role["sex"] = profile["sex_names"].get(str(role["sex_id"]), "未知")
    warnings = []
    context = {}
    player_data = None
    try:
        game_fields = memory.static_fields(base, "GameManager")
        layout = profile["static_fields"]
        context["client_online_flag"] = bool(memory.read(game_fields + number(layout["online_state"]), 1)[0])
        if not context["client_online_flag"]:
            warnings.append("客户端在线标志为 false，角色信息可能是离线缓存。")
        context["running_scene_value"] = struct.unpack("<i", memory.read(game_fields + number(layout["running_scene"]), 4))[0]
        data_slot = game_fields + number(layout["player_data"])
        player_data = memory.pointer(data_slot)
        if player_data:
            memory.check_object(player_data, "PlayerData")
            extra = memory.decode_fields(player_data, profile["player_data_read_size"], profile["player_data_fields"])
            if memory.fresh_pointer(data_slot) != player_data:
                raise ReaderError("玩家数据对象在读取期间发生变化，请重试。")
            role.update(extra)
        else:
            warnings.append("PlayerData 尚未初始化，未读取战力和经验。")
    except ReaderError as exc:
        player_data = None
        warnings.append("补充信息不可用：" + str(exc))
    details = None
    if profile.get("details"):
        from scripts.tlbb_character_details import collect_details
        details = collect_details(memory, base, profile, main, player_data, context)
        failed = [k for k, v in details.items() if isinstance(v, dict) and v.get("status") == "error"]
        if failed:
            warnings.append("部分详细信息暂不可读：" + ", ".join(failed))
    if player_data and memory.fresh_pointer(data_slot) != player_data:
        raise ReaderError("玩家数据在详细读取期间发生变化，请重试。")
    if memory.fresh_pointer(slot) != main:
        raise ReaderError("主角对象在读取期间发生变化，请重试。")
    result = {"character": role, "context": context, "warnings": warnings}
    if details is not None:
        result["details"] = details
    return result


def find_adb(explicit=None):
    executable = "adb.exe" if os.name == "nt" else "adb"
    if explicit:
        path = shutil.which(explicit) or explicit
        if not Path(path).is_file():
            raise ReaderError("指定的 adb 不存在：" + explicit)
        return str(path)
    candidates = [shutil.which(executable)]
    for key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if os.environ.get(key):
            candidates.append(str(Path(os.environ[key]) / "platform-tools" / executable))
    candidates.extend(str(p / "platform-tools" / executable) for p in (
        Path.home() / "Library/Android/sdk", Path.home() / "Android/Sdk"))
    for candidate in candidates:
        if candidate:
            path = shutil.which(candidate) or candidate
            if Path(path).is_file():
                return str(path)
    raise ReaderError("未找到 adb，请使用 --adb 指定 Android SDK/platform-tools/adb。")


class Adb:
    def __init__(self, executable, serial=None):
        self.base = [executable, "-H", "127.0.0.1", "-P", "5037"]
        devices = self.run(["devices"]).decode().splitlines()
        available = [line.split()[0] for line in devices
                     if re.match(r"^emulator-\d+\s+device(?:\s|$)", line)]
        if serial:
            if serial not in available:
                raise ReaderError("指定模拟器未连接或不处于 device 状态：" + serial)
        elif len(available) == 1:
            serial = available[0]
        else:
            raise ReaderError("请用 --serial 指定唯一的已启动模拟器。")
        self.serial = serial
        self.base += ["-s", serial]
        self.root_prefix = None

    def run(self, args, timeout=15):
        try:
            result = subprocess.run(self.base + args, capture_output=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ReaderError("ADB 执行失败：" + str(exc)) from exc
        if result.returncode:
            message = (result.stderr or result.stdout).decode("utf-8", "replace").strip()
            raise ReaderError("ADB 返回错误：" + message[:300])
        return result.stdout

    def text(self, command, root=False, timeout=15):
        return self.execute(command, root=root, timeout=timeout).decode("utf-8", "replace").strip()

    def execute(self, command, root=False, timeout=15):
        prefix = self.root_prefix if root else "sh -c "
        if root and prefix is None:
            raise ReaderError("root 会话尚未检查。")
        return self.run(["exec-out", prefix + shlex.quote(command)], timeout=timeout)

    def require_root(self):
        if self.text("id -u") == "0":
            self.root_prefix = "sh -c "
        else:
            try:
                value = self.run(["exec-out", "su 0 id -u"]).decode().strip()
            except ReaderError:
                value = ""
            if value != "0":
                raise ReaderError("读取进程内存需要 root。当前模拟器须支持 su 0 或已启用 adb root；脚本不会自行重启 ADB、root 设备或绕过系统权限。")
            self.root_prefix = "su 0 sh -c "


class MemoryTransport:
    """Persistent root shell: bounded read requests, base64-framed replies.

    No helper files are placed on the device. Only the chosen PID's mem file
    is opened for reading; batching avoids an ADB handshake for every field.
    """
    def __init__(self, adb, pid):
        loop = (
            "while read -r address size; do "
            "case \"$address:$size\" in *[!0-9:]*|:*) exit 2;; esac; "
            "[ \"$size\" -gt 0 ] && [ \"$size\" -le 1048576 ] || exit 2; "
            "dd if=/proc/%d/mem bs=4096 iflag=skip_bytes,count_bytes "
            "skip=\"$address\" count=\"$size\" status=none 2>/dev/null "
            "| base64 | tr -d '\\n'; printf '\\n'; done"
        ) % int(pid)
        self.process = subprocess.Popen(
            adb.base + ["shell", "-T", adb.root_prefix + shlex.quote(loop)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        self.replies = queue.Queue(maxsize=512)
        self.failed = False
        self.thread = threading.Thread(target=self._collect, daemon=True)
        self.thread.start()

    def _collect(self):
        try:
            while True:
                line = self.process.stdout.readline(2 * 1024 * 1024)
                self.replies.put_nowait(line)
                if not line or not line.endswith(b"\n"):
                    return
        except (OSError, ValueError, queue.Full):
            return

    def read(self, address, size):
        return self.read_many([(address, size)])[0]

    def read_many(self, ranges):
        if self.failed:
            raise ReaderError("只读通道已失效，正在等待重新连接。")
        if not 1 <= len(ranges) <= 256 or any(not 0 < size <= 1048576 for _, size in ranges):
            raise ReaderError("批量读取范围超出安全上限。")
        try:
            self.process.stdin.write("".join("%d %d\n" % (a, size) for a, size in ranges).encode("ascii"))
            self.process.stdin.flush()
            result = []
            for _, size in ranges:
                line = self.replies.get(timeout=15)
                if not line.endswith(b"\n"):
                    raise ReaderError("只读内存通道已关闭，请重试。")
                data = base64.b64decode(line.strip(), validate=True)
                if len(data) != size:
                    raise ReaderError("内存读取不完整，可能正在切换场景。")
                result.append(data)
            return result
        except (OSError, ValueError, queue.Empty, ReaderError) as exc:
            self.failed = True
            raise ReaderError("只读内存通道异常：" + str(exc)) from exc

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        for stream in (self.process.stdin, self.process.stdout):
            if stream and not stream.closed:
                stream.close()


class AdbMemory(MemoryReader):
    def __init__(self, adb, pid, mappings, profile, transport=None):
        super().__init__(mappings, profile)
        self.adb, self.pid, self.transport = adb, int(pid), transport
        self.page_cache = {}

    def _page_ranges(self, address, size):
        address, mapping = self.validate_range(address, size)
        ranges = []
        cursor = address
        while cursor < address + size:
            start = max(mapping.start, cursor & ~4095)
            end = min(mapping.end, (cursor & ~4095) + 4096)
            ranges.append((start, end - start))
            cursor = end
        return address, ranges

    def prefetch(self, ranges):
        if not self.transport:
            return
        pages = {}
        for address, size in ranges:
            _, parts = self._page_ranges(address, size)
            pages.update((a, size) for a, size in parts if a not in self.page_cache)
        pending = list(pages.items())
        for i in range(0, len(pending), 256):
            batch = pending[i:i + 256]
            for (a, size), data in zip(batch, self.transport.read_many(batch)):
                self.page_cache[a] = data

    def read(self, address, size):
        if not self.transport:
            return super().read(address, size)
        address, pages = self._page_ranges(address, size)
        self.prefetch([(address, size)])
        data = b"".join(self.page_cache[a] for a, _ in pages)
        return data[address - pages[0][0]:address - pages[0][0] + size]

    def fresh_read(self, address, size):
        return super().read(address, size)

    def fresh_pointer(self, address):
        return struct.unpack("<Q", self.fresh_read(address, 8))[0] & POINTER_MASK

    def _read(self, address, size):
        if self.transport:
            return self.transport.read(address, size)
        # Binary stdout must not be contaminated by dd/su diagnostics.
        command = ("dd if=/proc/%d/mem bs=4096 iflag=skip_bytes,count_bytes "
                   "skip=%d count=%d status=none 2>/dev/null") % (self.pid, address, size)
        return self.adb.execute(command, root=True)


class CharacterReader:
    def __init__(self, adb, profile):
        self.adb, self.profile = adb, profile
        self.verified_process = None
        self.transport = None
        package = profile["package"]
        if not re.fullmatch(r"[A-Za-z0-9_.]+", package):
            raise ReaderError("无效的包名。")
        adb.require_root()

    def open_memory(self):
        """Return a freshly mapped, version-verified read session, or None."""
        p = self.profile
        # pidof can exit nonzero normally when the game is not running.
        raw_pid = self.adb.text("pidof " + shlex.quote(p["package"]) + " || true")
        if not re.fullmatch(r"\d+", raw_pid):
            self.close()
            return None
        pid = int(raw_pid)
        stat = self.adb.text("cat /proc/%d/stat" % pid, root=True)
        try:
            start_ticks = stat.rsplit(") ", 1)[1].split()[19]
        except (IndexError, ValueError) as exc:
            raise ReaderError("无法确认进程启动标识。") from exc
        maps = parse_maps(self.adb.text("cat /proc/%d/maps" % pid, root=True))
        base, library_path = library_location(maps, p)
        identity = (pid, start_ticks, base)
        if identity != self.verified_process:
            info = self.adb.text("dumpsys package " + shlex.quote(p["package"]))
            code = re.search(r"\bversionCode=(\d+)", info)
            version = re.search(r"\bversionName=([^\s]+)", info)
            if not code or not version or int(code[1]) != p["version_code"] or version[1] != p["version_name"]:
                raise ReaderError("安装的游戏版本与角色布局不匹配，拒绝读取。")
            actual = self.adb.text("sha256sum " + shlex.quote(library_path), root=True, timeout=60).split()
            if not actual or actual[0].lower() != p["library_sha256"]:
                raise ReaderError("运行库 SHA-256 与已解析样本不一致，拒绝使用旧偏移。")
            self.close()
            self.verified_process = identity
        if self.transport is None:
            self.transport = MemoryTransport(self.adb, pid)
        return pid, base, AdbMemory(self.adb, pid, maps, p, self.transport)

    def snapshot(self):
        p = self.profile
        meta = {"timestamp": datetime.now(timezone.utc).isoformat(), "serial": self.adb.serial,
                "package": p["package"], "version": p["version_name"]}
        opened = self.open_memory()
        if opened is None:
            return dict(meta, status="game_not_running", message="游戏主进程未运行，请先启动游戏。")
        pid, base, memory = opened
        try:
            data = read_character(memory, base, p)
        except NotInWorld as exc:
            return dict(meta, pid=pid, status="not_in_world", message=str(exc))
        except ReaderError:
            self.close()
            raise
        return dict(meta, pid=pid, status="ok", **data)

    def automation_state(self):
        """Only small read-only guards; never invokes a game function."""
        opened = self.open_memory()
        if opened is None:
            return None
        pid, base, memory = opened
        try:
            fields = memory.static_fields(base, "ObjManager")
            slot = fields + number(self.profile["static_fields"]["main_player"])
            main = memory.pointer(slot)
            if not main:
                return None
            memory.check_object(main, self.profile["main_player_class"], self.profile["main_player_namespace"])
            game_fields = memory.static_fields(base, "GameManager")
            if memory.fresh_read(game_fields + number(self.profile["static_fields"]["online_state"]), 1) != b"\x01":
                return None
            layout = self.profile["automation"]
            flag = memory.fresh_read(main + number(layout["in_cutscene"]), 1)[0]
            dead = memory.fresh_read(main + number(layout["is_dead"]), 1)[0]
            level = struct.unpack("<i", memory.fresh_read(main + number(layout["level"]), 4))[0]
            if flag not in (0, 1) or dead not in (0, 1) or not 1 <= level <= 10000:
                raise ReaderError("自动化状态字段无效，拒绝操作。")
            hp = struct.unpack("<i", memory.fresh_read(main + 0x254, 4))[0]
            max_hp = struct.unpack("<i", memory.fresh_read(main + 0x258, 4))[0]
            in_combat_byte = memory.fresh_read(main + 0x308, 1)[0]
            auto_search_byte = memory.fresh_read(main + 0x639, 1)[0]
            change_scene_byte = memory.fresh_read(game_fields + 0x21, 1)[0]
            role_guid = str(struct.unpack("<Q", memory.fresh_read(main + 0x850, 8))[0])
            if memory.fresh_pointer(slot) != main:
                raise ReaderError("角色正在切换，拒绝操作。")
            silver = None
            experience = None
            combat_value = None
            in_guild = False
            player_data = memory.pointer(game_fields + number(self.profile["static_fields"]["player_data"]))
            if player_data:
                memory.check_object(player_data, "PlayerData")
                combat_value = struct.unpack("<i", memory.fresh_read(player_data + 0x68, 4))[0]
                experience = struct.unpack("<q", memory.fresh_read(player_data + 0x438, 8))[0]
                guild_info = memory.pointer(player_data + 0x220)
                if guild_info:
                    guild_guid = struct.unpack("<Q", memory.fresh_read(guild_info + 0x10, 8))[0]
                    in_guild = guild_guid not in (0, 0xFFFFFFFFFFFFFFFF)
                if self.profile.get("details"):
                    currency = memory.pointer(player_data + number(self.profile["details"]["currency"]))
                    if currency:
                        memory.check_object(currency, "Currency")
                        values = memory.pointer(currency + 0x10)
                        if values:
                            length = struct.unpack("<Q", memory.fresh_read(values + 0x18, 8))[0]
                            if not 1 <= length <= 64:
                                raise ReaderError("货币数组长度异常，拒绝操作。")
                            silver = struct.unpack("<q", memory.fresh_read(values + 0x20, 8))[0]
                            if silver < 0:
                                raise ReaderError("银币余额异常，拒绝操作。")
            pos = None
            if self.profile.get("details", {}).get("last_sync_position"):
                raw_pos = struct.unpack("<3f", memory.fresh_read(main + number(self.profile["details"]["last_sync_position"]), 12))
                if all(math.isfinite(v) for v in raw_pos):
                    pos = tuple(round(v, 2) for v in raw_pos)
            return {
                "pid": pid,
                "actor": main,
                "role_guid": role_guid,
                "level": level,
                "hp": hp,
                "max_hp": max_hp,
                "in_combat": in_combat_byte == 1,
                "is_auto_search": auto_search_byte == 1,
                "is_change_scene": change_scene_byte == 1,
                "in_cutscene": bool(flag),
                "is_dead": bool(dead),
                "silver": silver,
                "experience": experience,
                "combat_value": combat_value,
                "in_guild": in_guild,
                "pos": pos,
            }
        except ReaderError:
            self.close()
            raise

    def close(self):
        if self.transport:
            self.transport.close()
            self.transport = None


def render(snapshot):
    title = "[%s] %s" % (snapshot["timestamp"], snapshot["serial"])
    if snapshot["status"] != "ok":
        return title + "\n" + snapshot.get("message", "读取失败")
    c = snapshot["character"]
    lines = [title, "角色：%s（%s级，%s，%s）" % (c["role_name"], c["level"], c["profession"], c["sex"]),
             "角色 GUID：" + c["role_guid"], "生命：%s / %s    内力：%s / %s" % (c["hp"], c["max_hp"], c["mp"], c["max_mp"])]
    if "combat_value" in c:
        lines.append("战力：%s    经验字段：%s" % (c["combat_value"], c["experience"]))
        lines.append("世界编号：%s    当前世界编号：%s" % (c["real_world_id"], c["current_world_id"]))
    details = snapshot.get("details", {})
    scene = details.get("map", {})
    if scene.get("status") == "ok":
        lines.append("地图：%s（场景 ID %s；分线原始值 %s）" % (scene.get("name") or "名称未解析", scene.get("scene_id"), scene.get("channel", "—")))
    equip, bag = details.get("equipment", {}), details.get("inventory", {})
    if equip.get("status") == "ok":
        lines.append("装备：%s / %s 个槽位" % (equip.get("occupied"), equip.get("capacity")))
    if bag.get("status") == "ok":
        lines.append("背包：%s / %s 个格子（完整详情请使用 GUI 或 --json）" % (bag.get("occupied"), bag.get("capacity")))
    lines.extend("提示：" + w for w in snapshot["warnings"])
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="只读显示天龙八部2当前角色；需要已具备 root 权限的 ARM64 模拟器。")
    parser.add_argument("--adb", help="adb 可执行文件路径")
    parser.add_argument("--serial", help="目标模拟器，例如 emulator-5554；默认选择唯一在线模拟器")
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE, help="与客户端版本匹配的角色布局 JSON")
    parser.add_argument("--watch", type=float, metavar="SECONDS", help="持续读取的最小间隔，至少 0.5 秒；Ctrl+C 退出")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出；持续模式每行一个 JSON")
    parser.add_argument("--output", type=Path, help="额外保存最新 JSON 快照，例如 results/tlbb2-23.1.0/character.json")
    args = parser.parse_args(argv)
    if args.watch is not None and (not 0.5 <= args.watch <= 86400):
        parser.error("--watch 必须在 0.5 到 86400 秒之间")
    (ROOT / "temp").mkdir(exist_ok=True)
    os.environ["TMPDIR"] = str(ROOT / "temp")
    reader = None
    try:
        profile = json.loads(args.profile.read_text(encoding="utf-8"))
        if profile["schema_version"] != 1 or profile["architecture"] != "arm64":
            raise ReaderError("不支持的角色布局版本或架构。")
        adb = Adb(find_adb(args.adb), args.serial)
        reader = CharacterReader(adb, profile)
        while True:
            started = time.monotonic()
            try:
                snapshot = reader.snapshot()
            except ReaderError as exc:
                snapshot = {"status": "error", "timestamp": datetime.now(timezone.utc).isoformat(),
                            "serial": adb.serial, "message": str(exc)}
            if args.output:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(snapshot, ensure_ascii=False) if args.json else render(snapshot), flush=True)
            if args.watch is None:
                return 1 if snapshot["status"] == "error" else 0
            time.sleep(max(0, args.watch - (time.monotonic() - started)))
    except KeyboardInterrupt:
        return 0
    except (ReaderError, OSError, ValueError, KeyError, struct.error) as exc:
        print("错误：" + str(exc), file=sys.stderr)
        return 1
    finally:
        if reader:
            reader.close()


if __name__ == "__main__":
    sys.exit(main())
