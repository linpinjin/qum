"""Offline tests for the read-only character reader; never connect to ADB."""
import copy
import json
from pathlib import Path
import struct
import unittest
from unittest.mock import patch

from scripts.read_tlbb_character import (
    AdbMemory, CharacterReader, Mapping, MemoryReader, NotInWorld, ReaderError,
    library_location, number, parse_maps, read_character, render,
)

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "results/tlbb2-23.1.0/character-layout.json"


class SparseMemory(MemoryReader):
    def __init__(self, profile):
        super().__init__([Mapping(0x1000, 0x100000000, "rw-p", 0, "[test]")], profile)
        self.data = {}

    def _read(self, address, size):
        return bytes(self.data.get(address + i, 0) for i in range(size))

    def put(self, address, data):
        self.data.update((address + i, value) for i, value in enumerate(data))

    def pack(self, address, fmt, value):
        self.put(address, struct.pack(fmt, value))

    def make_class(self, address, name, namespace=""):
        self.pack(address + 0x10, "<Q", address + 0x100)
        self.pack(address + 0x18, "<Q", address + 0x200)
        self.put(address + 0x100, name.encode() + b"\0")
        self.put(address + 0x200, namespace.encode() + b"\0")


def fixture():
    profile = json.loads(PROFILE.read_text())
    profile.pop("details", None)  # Basic reader tests isolate optional sections.
    m = SparseMemory(profile)
    base, main, data, name = 0x10000000, 0x300000, 0x400000, 0x500000
    classes = [(0x100000, "ObjManager", ""), (0x110000, "GameManager", ""),
               (0x120000, "Obj_MainPlayer", "Games.LogicObj"), (0x130000, "PlayerData", ""),
               (0x140000, "String", "System")]
    for address, cls, ns in classes:
        m.make_class(address, cls, ns)
    m.pack(base + profile["type_info_slots"]["ObjManager"], "<Q", 0x100000)
    m.pack(base + profile["type_info_slots"]["GameManager"], "<Q", 0x110000)
    m.pack(0x100000 + 0xB8, "<Q", 0x200000)
    m.pack(0x110000 + 0xB8, "<Q", 0x210000)
    m.pack(0x200000 + 0x30, "<Q", main)
    m.pack(0x210000 + 0xB8, "<Q", data)
    m.put(0x210000 + 8, b"\x01")
    m.pack(main, "<Q", 0x120000)
    m.pack(data, "<Q", 0x130000)
    m.pack(name, "<Q", 0x140000)
    role_name = "测试侠客😀"
    encoded = role_name.encode("utf-16-le")
    m.pack(name + 0x10, "<i", len(encoded) // 2)
    m.put(name + 0x14, encoded)
    m.pack(main + 0x2A8, "<Q", name | 0xB400000000000000)
    for offset, value in [(0x27C, 5), (0x254, 123), (0x258, 456), (0x264, 78),
                          (0x268, 90), (0x858, 4), (0x8D8, 1)]:
        m.pack(main + offset, "<i", value)
    m.pack(main + 0x850, "<Q", 2**64 - 1)
    m.pack(data + 0x68, "<i", 2209)
    m.pack(data + 0x438, "<q", 2**40)
    m.pack(data + 0x14, "<i", 10252)
    m.pack(data + 0x18, "<i", 10252)
    return profile, m, base


class CharacterMemoryTests(unittest.TestCase):
    def test_character_unicode_and_64bit_values(self):
        p, m, base = fixture()
        result = read_character(m, base, p)
        c = result["character"]
        self.assertEqual(c["role_name"], "测试侠客😀")
        self.assertEqual(c["role_guid"], str(2**64 - 1))
        self.assertEqual(c["experience"], 2**40)
        self.assertEqual((c["level"], c["profession"], c["sex"]), (5, "武当", "女"))
        self.assertEqual((c["hp"], c["max_hp"], c["mp"], c["max_mp"]), (123, 456, 78, 90))
        self.assertFalse(result["warnings"])

    def test_missing_main_player(self):
        p, m, base = fixture()
        m.pack(0x200030, "<Q", 0)
        with self.assertRaises(NotInWorld):
            read_character(m, base, p)

    def test_lazy_type_info(self):
        p, m, base = fixture()
        m.pack(base + p["type_info_slots"]["ObjManager"], "<Q", 0x20022DC9)
        with self.assertRaises(NotInWorld):
            read_character(m, base, p)

    def test_wrong_object_class_is_rejected(self):
        p, m, base = fixture()
        m.pack(0x300000, "<Q", 0x130000)
        with self.assertRaisesRegex(ReaderError, "对象类型"):
            read_character(m, base, p)

    def test_wrong_type_info_class_is_rejected(self):
        p, m, base = fixture()
        m.pack(base + p["type_info_slots"]["ObjManager"], "<Q", 0x110000)
        with self.assertRaisesRegex(ReaderError, "TypeInfo"):
            read_character(m, base, p)

    def test_string_length_is_bounded(self):
        p, m, base = fixture()
        m.pack(0x500010, "<i", 1000000)
        with self.assertRaisesRegex(ReaderError, "名称长度"):
            read_character(m, base, p)

    def test_missing_player_data_is_partial_not_fake_zero(self):
        p, m, base = fixture()
        m.pack(0x2100B8, "<Q", 0)
        result = read_character(m, base, p)
        self.assertNotIn("combat_value", result["character"])
        self.assertTrue(result["warnings"])

    def test_offline_flag_is_visible(self):
        p, m, base = fixture()
        m.put(0x210008, b"\x00")
        result = read_character(m, base, p)
        self.assertFalse(result["context"]["client_online_flag"])
        self.assertTrue(result["warnings"])

    def test_scene_change_is_rejected(self):
        p, m, base = fixture()
        original = m.pointer
        count = 0

        def pointer(address):
            nonlocal count
            if address == 0x200030:
                count += 1
                if count == 2:
                    return 0
            return original(address)

        with patch.object(m, "pointer", side_effect=pointer):
            with self.assertRaisesRegex(ReaderError, "主角对象"):
                read_character(m, base, p)

    def test_unmapped_and_short_reads(self):
        p, m, base = fixture()
        with self.assertRaises(ReaderError):
            m.read(0, 10)
        with self.assertRaises(ReaderError):
            m.read(0xFFFFFFFFFF, 10)
        with patch.object(m, "_read", return_value=b""):
            with self.assertRaisesRegex(ReaderError, "不完整"):
                m.read(0x300000, 8)

    def test_display(self):
        p, m, base = fixture()
        value = dict(read_character(m, base, p), status="ok", timestamp="test", serial="emulator-5554")
        self.assertIn("测试侠客😀", render(value))
        self.assertIn("123 / 456", render(value))
        self.assertIn("尚未进入", render(dict(status="not_in_world", timestamp="test", serial="emulator-5554", message="尚未进入")))


class MappingTests(unittest.TestCase):
    def test_actual_segment_layout_ignores_whole_file_mapping(self):
        profile = json.loads(PROFILE.read_text())
        text = """7a40c00000-7a4ff1b000 r--p 00000000 fe:34 123 /data/app/game/lib/arm64/libil2cpp.so
7b4fa41000-7b537c5000 r--p 00000000 fe:34 123 /data/app/game/lib/arm64/libil2cpp.so
7b537c8000-7b5e0c2000 r-xp 03d83000 fe:34 123 /data/app/game/lib/arm64/libil2cpp.so
"""
        base, path = library_location(parse_maps(text), profile)
        self.assertEqual(base, 0x7B4FA41000)
        self.assertTrue(path.endswith("libil2cpp.so"))

    def test_no_executable_mapping(self):
        profile = json.loads(PROFILE.read_text())
        with self.assertRaises(ReaderError):
            library_location([], profile)

    def test_proc_memory_command_is_read_only(self):
        from unittest.mock import Mock
        p, _, _ = fixture()
        adb = Mock()
        adb.execute.return_value = b"12345678"
        memory = AdbMemory(adb, 42, [Mapping(0x1000, 0x3000, "r--p", 0, "")], p)
        self.assertEqual(memory.read(0x1000, 8), b"12345678")
        command = adb.execute.call_args[0][0]
        self.assertIn("if=/proc/42/mem", command)
        self.assertNotIn("of=", command)
        self.assertNotIn("ptrace", command)


class VersionTests(unittest.TestCase):
    def fake_adb(self, info, sha):
        from unittest.mock import Mock
        adb = Mock()
        adb.serial = "emulator-5554"

        def text(command, **kwargs):
            if command.startswith("pidof "):
                return "42"
            if command.endswith("/stat"):
                return "42 (game) " + " ".join(["S"] + ["0"] * 18 + ["12345"])
            if command.endswith("/maps"):
                return "7b537c8000-7b5e0c2000 r-xp 03d83000 fe:34 123 /data/app/game/lib/arm64/libil2cpp.so"
            if command.startswith("dumpsys"):
                return info
            if command.startswith("sha256sum"):
                return sha + "  /data/app/game/lib/arm64/libil2cpp.so"
            raise AssertionError(command)

        adb.text.side_effect = text
        return adb

    def test_wrong_version(self):
        p, _, _ = fixture()
        reader = CharacterReader(self.fake_adb("versionCode=2311 versionName=23.1.1", ""), p)
        with self.assertRaisesRegex(ReaderError, "版本"):
            reader.snapshot()

    def test_wrong_library_hash(self):
        p, _, _ = fixture()
        reader = CharacterReader(self.fake_adb("versionCode=2310 versionName=23.1.0", "0" * 64), p)
        with self.assertRaisesRegex(ReaderError, "SHA-256"):
            reader.snapshot()

    def test_not_running(self):
        p, _, _ = fixture()
        from unittest.mock import Mock
        adb = Mock(serial="emulator-5554")
        adb.text.return_value = ""
        result = CharacterReader(adb, p).snapshot()
        self.assertEqual(result["status"], "game_not_running")


if __name__ == "__main__":
    unittest.main()
