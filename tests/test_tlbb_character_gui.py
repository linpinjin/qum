"""Opt-in, offscreen tests for the standalone viewer. No real ADB calls."""
import copy
import importlib.util
import json
import os
import time
import unittest
from unittest.mock import Mock, patch

ENABLED = (os.environ.get("TLBB_TEST_GUI") == "1" or os.environ.get("QUM_TEST_GUI") == "1") and importlib.util.find_spec("PySide6") is not None
if ENABLED:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from scripts.tlbb_character_gui import CharacterWindow, VitalBar, decode_snapshot, parse_devices

SNAPSHOT = {
    "status": "ok", "timestamp": "2026-12-06T05:52:11+00:00",
    "serial": "emulator-5554", "pid": 1930, "version": "23.1.0",
    "package": "com.tanwan.tlbb2kfzy", "warnings": [],
    "context": {"client_online_flag": True},
    "character": {"role_name": "测试侠客😀", "role_guid": "18446744073709551615",
                  "profession_id": 4, "profession": "武当", "sex_id": 1, "sex": "女", "level": 5,
                  "hp": 123, "max_hp": 456, "mp": 78, "max_mp": 90,
                  "combat_value": 2209, "experience": 4352,
                  "real_world_id": 10252, "current_world_id": 10252, "guild_guid": "0"},
}


@unittest.skipUnless(ENABLED, "Set TLBB_TEST_GUI=1 for the standalone dashboard tests")
class StandaloneViewerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = CharacterWindow(auto_discover=False)
        self.window.show()
        self.app.processEvents()

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def snapshot(self):
        return copy.deepcopy(SNAPSHOT)

    def test_initial_state_does_not_fabricate_values(self):
        self.assertTrue(self.window.is_stale)
        self.assertEqual(self.window.metrics["level"].text(), "—")
        self.assertFalse(self.window.export_button.isEnabled())
        self.assertIsNone(self.window.export_payload())

    def test_success_and_unicode(self):
        self.window.accept_snapshot(self.snapshot())
        self.assertEqual(self.window.role_name.text(), "测试侠客😀")
        self.assertEqual(self.window.hp_bar.value_label.text(), "123 / 456")
        self.assertEqual(self.window.details["role_guid"].text(), "18446744073709551615")
        self.assertEqual(self.window.metrics["combat_value"].text(), "2,209")
        self.assertFalse(self.window.is_stale)
        self.assertTrue(self.window.export_button.isEnabled())

    def test_error_retains_but_marks_old_values(self):
        self.window.accept_snapshot(self.snapshot())
        self.window.accept_snapshot({"status": "error", "message": "模拟器连接失败"})
        self.assertEqual(self.window.role_name.text(), "测试侠客😀")
        self.assertTrue(self.window.is_stale)
        self.assertIn("不是实时信息", self.window.banner.text())
        self.assertTrue(self.window.export_payload()["viewer"]["is_stale"])

    def test_not_in_world_and_stopped(self):
        self.window.accept_snapshot({"status": "not_in_world", "message": "尚未进入场景"})
        self.assertIn("等待角色", self.window.status_badge.text())
        self.window.accept_snapshot(self.snapshot())
        self.window.stop_reading()
        self.assertEqual(self.window.latest_status, "disconnected")
        self.assertTrue(self.window.is_stale)
        self.assertEqual(self.window.role_name.text(), "测试侠客😀")

    def test_missing_supplementary_fields_clear_old_values(self):
        self.window.accept_snapshot(self.snapshot())
        value = self.snapshot()
        for key in ("combat_value", "experience", "real_world_id", "current_world_id"):
            value["character"].pop(key)
        value["warnings"] = ["PlayerData 尚未初始化"]
        self.window.accept_snapshot(value)
        self.assertEqual(self.window.metrics["combat_value"].text(), "—")
        self.assertEqual(self.window.details["current_world_id"].text(), "—")
        self.assertIn("部分数据", self.window.status_badge.text())

    def test_offline_snapshot_is_not_live(self):
        value = self.snapshot()
        value["context"]["client_online_flag"] = False
        value["warnings"] = ["数据可能为离线缓存"]
        self.window.accept_snapshot(value)
        self.assertTrue(self.window.is_stale)
        self.assertIn("离线缓存", self.window.status_badge.text())

    def test_plain_text_role_name(self):
        value = self.snapshot()
        value["character"]["role_name"] = "<b>侠客</b>"
        self.window.accept_snapshot(value)
        self.assertEqual(self.window.role_name.textFormat(), Qt.TextFormat.PlainText)
        self.assertEqual(self.window.role_name.text(), "<b>侠客</b>")

    def test_fragmented_utf8_json_lines(self):
        value = json.dumps(self.snapshot(), ensure_ascii=False).encode() + b"\n"
        split = value.index("侠".encode()) + 1
        process = Mock()
        process.readAllStandardOutput.side_effect = [value[:split], value[split:]]
        self.window.reader_process = process
        self.window._read_stdout(process)
        self.assertIsNone(self.window.last_success)
        self.window._read_stdout(process)
        self.assertEqual(self.window.role_name.text(), "测试侠客😀")

    def test_late_old_session_signals_ignored(self):
        old, current = Mock(), Mock()
        self.window.reader_process = current
        self.window._read_stdout(old)
        self.window._reader_finished(old, 1)
        old.readAllStandardOutput.assert_not_called()
        self.assertIs(self.window.reader_process, current)

    def test_invalid_json_stops_reader(self):
        process = Mock()
        process.readAllStandardOutput.return_value = b"not-json\n"
        self.window.reader_process = process
        self.window._read_stdout(process)
        self.assertIsNone(self.window.reader_process)
        self.assertEqual(self.window.latest_status, "error")
        process.kill.assert_called_once()

    def test_watchdog_marks_values_stale(self):
        self.window.accept_snapshot(self.snapshot())
        self.window.reader_process = Mock()
        self.window.last_message_at = time.monotonic() - 100
        self.window._check_freshness()
        self.assertTrue(self.window.is_stale)
        self.assertEqual(self.window.latest_status, "stale")

    def test_single_snapshot_is_not_presented_as_live_session(self):
        self.window.accept_snapshot(self.snapshot())
        process = Mock()
        process.readAllStandardOutput.return_value = b""
        process.readAllStandardError.return_value = b""
        self.window.reader_process = process
        self.window.watch_mode = False
        self.window._got_snapshot = True
        self.window._reader_finished(process, 0)
        self.assertIsNone(self.window.reader_process)
        self.assertIn("单次快照", self.window.status_badge.text())
        self.assertTrue(self.window.is_stale)

    def test_child_process_is_async_and_targets_selected_device(self):
        self.window.device_combo.clear()
        self.window.device_combo.addItem("emulator-5554", "emulator-5554")
        process = Mock()
        with patch("scripts.tlbb_character_gui.find_adb", return_value="/SDK/adb"), \
                patch("scripts.tlbb_character_gui.QProcess", return_value=process):
            self.window.start_reading()
        program, args = process.start.call_args.args
        self.assertIn("--json", args)
        self.assertIn("--watch", args)
        self.assertEqual(args[args.index("--serial") + 1], "emulator-5554")
        self.assertFalse(self.window.device_combo.isEnabled())
        self.assertTrue(self.window.connect_button.isEnabled())
        process.waitForFinished.assert_not_called()

    def test_no_read_without_selected_device(self):
        with patch("scripts.tlbb_character_gui.QProcess") as process:
            self.window.start_reading()
        process.assert_not_called()
        self.assertIn("选择在线模拟器", self.window.banner.text())

    def test_progress_clamps_and_zero_max(self):
        bar = VitalBar("生命", "hp")
        bar.set_values(500, 100)
        self.assertEqual(bar.bar.value(), 1000)
        bar.set_values(-2, 100)
        self.assertEqual(bar.bar.value(), 0)
        bar.set_values(0, 0)
        self.assertEqual(bar.bar.value(), 0)
        self.assertEqual(bar.value_label.text(), "0 / 0")

    def test_schema_validation(self):
        self.assertEqual(decode_snapshot(json.dumps(self.snapshot()))["status"], "ok")
        for invalid in ([], {"status": "unknown"}, {"status": "ok", "character": {}}):
            with self.assertRaises(ValueError):
                decode_snapshot(json.dumps(invalid))
        value = self.snapshot()
        value["character"]["hp"] = "123"
        with self.assertRaises(ValueError):
            decode_snapshot(json.dumps(value))

    def detailed(self):
        value = self.snapshot()
        value["details"] = {
            "equipment": {"status": "ok", "occupied": 1, "capacity": 15, "items": [
                {"slot_index": 0, "slot": "武器", "name": "测试剑", "data_id": 14010101,
                 "guid": "18446744073709551615", "empty": False, "count": 1,
                 "refine_level": 3, "star_level": 1, "bound": True,
                 "base_attributes": [{"id": 9, "name": "外功攻击", "value": 100}],
                 "additional_attributes": [], "random_attributes": []},
                {"slot_index": 1, "slot": "护手", "name": "未装备", "empty": True}]},
            "map": {"status": "ok", "scene_id": 5, "name": "大理", "channel": 0,
                    "scene_config": {"Length": 400, "Width": 400},
                    "last_sync_position": [1.0, 2.0, 3.0], "notes": []},
            "attributes": {"status": "ok", "items": [{"id": 9, "name": "外功攻击", "symbol": "PHYSICALATTACK", "value": 100}]},
            "skills": {"status": "ok", "items": [{"skill_ex_id": 400004, "base_id": 4000, "name": "八卦掌", "level": 4}]},
            "currencies": {"status": "ok", "items": [{"id": 0, "name": "银币", "value": "1152921504606846976"}]},
        }
        return value

    def test_tabbed_equipment_and_map(self):
        self.window.accept_snapshot(self.detailed())
        tabs = self.window.tabs
        self.assertEqual(tabs.count(), 9)
        self.assertEqual(tabs.pages["equipment"].table.rowCount(), 2)
        self.assertIn("1/15", tabs.tabText(tabs.indices["equipment"]))
        self.assertIn("大理", self.window.role_meta.text())
        self.assertIn("不是实时", tabs.pages["map"].summary.text())
        self.assertIn("100", tabs.pages["equipment"].description.toPlainText())

    def test_table_filter_and_selection_preserved(self):
        self.window.accept_snapshot(self.detailed())
        page = self.window.tabs.pages["equipment"]
        page.search.setText("测试剑")
        visible = [i for i in range(page.table.rowCount()) if not page.table.isRowHidden(i)]
        self.assertEqual(len(visible), 1)
        self.assertEqual(page.table.item(visible[0], 1).text(), "测试剑")
        page.table.selectRow(visible[0])
        self.window.accept_snapshot(self.detailed())
        self.assertEqual(page.selected_row()["name"], "测试剑")
        self.assertIn("外功攻击 = 100", page.description.toPlainText())

    def test_detail_error_clears_old_successful_section(self):
        value = self.detailed()
        self.window.accept_snapshot(value)
        value["details"]["equipment"] = {"status": "error", "message": "容器改变", "items": []}
        self.window.accept_snapshot(value)
        page = self.window.tabs.pages["equipment"]
        self.assertEqual(page.table.rowCount(), 0)
        self.assertIn("容器改变", page.summary.text())
        self.assertEqual(page.description.toPlainText(), "")

    def test_export_includes_details_and_raw_json(self):
        self.window.accept_snapshot(self.detailed())
        self.assertEqual(self.window.export_payload()["details"]["map"]["name"], "大理")
        self.window.tabs.setCurrentIndex(self.window.tabs.raw_index)
        raw = json.loads(self.window.tabs.raw.toPlainText())
        self.assertEqual(raw["details"]["currencies"]["items"][0]["value"], "1152921504606846976")
        self.window.accept_snapshot({"status": "error", "message": "已断开"})
        self.assertLess(self.window.tabs.pages["equipment"].opacity.opacity(), 1)

    def test_malformed_detail_sections_rejected(self):
        value = self.detailed()
        value["details"]["equipment"]["items"] = "bad"
        with self.assertRaises(ValueError):
            decode_snapshot(json.dumps(value))

    def test_device_parser_does_not_select_physical_devices(self):
        self.assertEqual(parse_devices("List of devices attached\nemulator-5554 device\nUSB123 device\nemulator-5556 offline\n"),
                         [("emulator-5554", "device"), ("emulator-5556", "offline")])


if __name__ == "__main__":
    unittest.main()
