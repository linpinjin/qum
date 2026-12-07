"""Offline detailed memory/container decoding tests. No ADB or game calls."""
import base64
import json
import queue
import struct
import unittest
from unittest.mock import Mock, patch

from scripts.read_tlbb_character import AdbMemory, Mapping, MemoryTransport, ReaderError
from scripts.tlbb_character_details import (
    array_data, collect_details, int_dictionary, read_currency, read_pack,
    read_skills, reference_list,
)
from tests.test_tlbb_character import PROFILE, fixture


def full_fixture():
    p, memory, base = fixture()
    p["details"] = json.loads(PROFILE.read_text())["details"]
    return p, memory, base


def array(memory, address, stride, rows):
    memory.pack(address + 0x18, "<Q", len(rows))
    for i, row in enumerate(rows):
        memory.put(address + 0x20 + i * stride, row)


class ContainerTests(unittest.TestCase):
    def test_array_count_guard(self):
        p, m, b = full_fixture()
        m.pack(0x600018, "<Q", 999999999)
        with self.assertRaisesRegex(ValueError, "数组长度"):
            array_data(m, 0x600000, 8)
        self.assertEqual(array_data(m, 0, 8), (b"", 0))

    def test_reference_list_length_and_version(self):
        p, m, b = full_fixture()
        m.pack(0x600010, "<Q", 0x610000)
        m.pack(0x600018, "<i", 1)
        array(m, 0x610000, 8, [struct.pack("<Q", 0xB400000000620000)])
        self.assertEqual(reference_list(m, 0x600000), [0x620000])
        with patch.object(m, "fresh_read", return_value=b"changed!"):
            with self.assertRaisesRegex(ValueError, "发生变化"):
                reference_list(m, 0x600000)

    def test_dictionary_skips_freed_entries(self):
        p, m, b = full_fixture()
        m.pack(0x600018, "<Q", 0x610000)
        m.put(0x600020, struct.pack("<iiii", 2, 1, 1, 7))
        array(m, 0x610000, 16, [struct.pack("<iiii", 9, -1, 9, 1234), struct.pack("<iiii", -1, -1, 0, 0)])
        self.assertEqual(int_dictionary(m, 0x600000), {9: 1234})
        with patch.object(m, "fresh_read", return_value=b"x" * 16):
            with self.assertRaisesRegex(ValueError, "发生变化"):
                int_dictionary(m, 0x600000)

    def test_equipment_and_empty_slot(self):
        p, m, b = full_fixture()
        m.make_class(0x160000, "ItemPack", "Games.Item")
        m.make_class(0x170000, "Item", "Games.Item")
        m.pack(0x600000, "<Q", 0x160000)
        m.pack(0x600010, "<Q", 0x610000)
        m.put(0x600018, struct.pack("<ii", 15, 1))
        m.pack(0x610010, "<Q", 0x620000)
        m.pack(0x610018, "<i", 2)
        array(m, 0x620000, 8, [struct.pack("<Q", 0x630000), bytes(8)])
        m.pack(0x630000, "<Q", 0x170000)
        m.pack(0x63002C, "<i", 14010101)
        m.pack(0x630040, "<Q", 2**64 - 1)
        m.pack(0x63004C, "<i", 1)
        m.put(0x630048, b"\x01")
        m.pack(0x6300B4, "<i", 3)
        result = read_pack(m, 0x600000, p, {"items": {"14010101": {"Name": "测试剑", "Color": 5}}}, True)
        self.assertEqual(result["occupied"], 1)
        item = result["items"][0]
        self.assertEqual((item["slot"], item["name"], item["refine_level"], item["guid"]), ("武器", "测试剑", 3, str(2**64 - 1)))
        self.assertTrue(item["bound"])
        self.assertTrue(result["items"][1]["empty"])

    def test_unknown_item_name_not_fabricated(self):
        # Missing catalog still preserves attribute IDs and raw values.
        from scripts.tlbb_character_details import attribute_label
        self.assertEqual(attribute_label({}, 9999), {"name": "属性#9999", "symbol": ""})

    def test_currency_keeps_64bit_precision(self):
        p, m, b = full_fixture()
        m.make_class(0x160000, "Currency")
        m.pack(0x600000, "<Q", 0x160000)
        m.pack(0x600010, "<Q", 0x610000)
        array(m, 0x610000, 8, [struct.pack("<q", 2**60), bytes(8)])
        values = read_currency(m, 0x600000, {})["items"]
        self.assertEqual(values[0]["value"], str(2**60))
        self.assertEqual(values[1]["value"], "0")

    def test_skills_parse_normal_and_extended_encoding(self):
        p, m, b = full_fixture()
        m.make_class(0x150000, "SkillTools", "Skill")
        m.pack(b + p["type_info_slots"]["SkillTools"], "<Q", 0x150000)
        m.pack(0x1500B8, "<Q", 0x230000)
        m.put(0x230004, struct.pack("<iiii", 100, 1000000000, 100000, 1000))
        rows = []
        for skill_id in [400004, 1004000004, -1]:
            value = bytearray(0x24)
            struct.pack_into("<iiii", value, 0, skill_id, 4, 4, -1)
            value[0x10:0x12] = b"\x01\x01"
            rows.append(value)
        array(m, 0x600000, 0x24, rows)
        result = read_skills(m, 0x600000, b, p, {"skills": {"4000": {"Name": "八卦掌"}}})
        self.assertEqual([r["name"] for r in result["items"]], ["八卦掌", "八卦掌"])
        self.assertTrue(result["items"][0]["unlocked"])

    def test_individual_section_errors_are_not_fake_empty_successes(self):
        p, m, b = full_fixture()
        result = collect_details(m, b, p, 0x300000, 0x400000, {"running_scene_value": 5})
        self.assertEqual(result["map"]["status"], "ok")
        self.assertEqual(result["equipment"]["status"], "unavailable")
        self.assertEqual(result["attributes"]["status"], "error")
        self.assertEqual(result["skills"]["status"], "unavailable")

    def test_absent_player_data(self):
        p, m, b = full_fixture()
        result = collect_details(m, b, p, 0x300000, None, {"running_scene_value": 5})
        self.assertEqual(result["inventory"]["status"], "unavailable")
        self.assertEqual(result["currencies"]["items"], [])


class TransportTests(unittest.TestCase):
    def transport(self, replies):
        transport = MemoryTransport.__new__(MemoryTransport)
        transport.process = Mock()
        transport.failed = False
        transport.replies = queue.Queue()
        for value in replies:
            transport.replies.put(value)
        return transport

    def test_batched_framed_reads(self):
        t = self.transport([base64.b64encode(b"abc") + b"\n", base64.b64encode(b"defg") + b"\n"])
        self.assertEqual(t.read_many([(4096, 3), (8192, 4)]), [b"abc", b"defg"])
        self.assertEqual(t.process.stdin.write.call_args.args[0], b"4096 3\n8192 4\n")
        t.process.stdin.flush.assert_called_once()

    def test_short_reply_taints_channel(self):
        t = self.transport([b"YQ==\n"])
        with self.assertRaises(ReaderError):
            t.read(4096, 4)
        self.assertTrue(t.failed)
        with self.assertRaisesRegex(ReaderError, "失效"):
            t.read(4096, 1)
        self.assertEqual(t.process.stdin.write.call_count, 1)

    def test_page_cache_does_not_cache_consistency_checks(self):
        p, m, b = fixture()
        transport = Mock()
        transport.read_many.side_effect = lambda ranges: [bytes([1]) * size for a, size in ranges]
        transport.read.return_value = bytes([2]) * 8
        memory = AdbMemory(Mock(), 42, [Mapping(0x1000, 0x4000, "rw-p", 0, "")], p, transport)
        self.assertEqual(memory.read(0x1100, 8), bytes([1]) * 8)
        self.assertEqual(memory.read(0x1108, 8), bytes([1]) * 8)
        self.assertEqual(transport.read_many.call_count, 1)
        self.assertEqual(memory.fresh_read(0x1100, 8), bytes([2]) * 8)
        transport.read.assert_called_once_with(0x1100, 8)


if __name__ == "__main__":
    unittest.main()
