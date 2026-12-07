"""No game input: pure planner and fake-memory automation guard tests."""
import unittest
from unittest.mock import Mock

from scripts.auto_tlbb import Action, Frame, Planner, TextBox, focused_package
from scripts.read_tlbb_character import CharacterReader, ReaderError
from tests.test_tlbb_character import fixture


def box(text, x=810, y=20, w=100, h=25, confidence=1, source=""):
    return TextBox(text, confidence, x, y, w, h, source or text)


def frame(*items):
    return Frame(960, 540, items)


def state(story=True, level=18):
    return {"pid": 42, "actor": 0x300000, "level": level, "in_cutscene": story, "is_dead": False}


class StoryPlannerTests(unittest.TestCase):
    def test_two_frames_and_story_guard_required(self):
        planner = Planner()
        screen = frame(box("跳过剧情"))
        self.assertIsNone(planner.decide(screen, state(), 0)[0])
        action = planner.decide(screen, state(), 1)[0]
        self.assertEqual(action.kind, "skip_story")
        self.assertEqual((action.x, action.y), (860, 32))
        self.assertIsNone(Planner().decide(screen, state(False), 0)[0])

    def test_body_text_team_skip_and_low_confidence_not_clicked(self):
        for item in [box("跳过", x=300, y=250), box("跳过", source="是否跳过剧情"),
                     box("跳过", source="队伍跳过"), box("跳过", confidence=.49)]:
            planner = Planner()
            planner.decide(frame(item), state(), 0)
            self.assertIsNone(planner.decide(frame(item), state(), 1)[0])

    def test_confirm_needs_recent_own_skip_and_question(self):
        screen = frame(box("是否跳过当前剧情？", 300, 220, 300), box("确定", 560, 330, 60))
        planner = Planner()
        self.assertIsNone(planner.decide(screen, state(), 3)[0])
        planner.committed(Action("skip_story", "跳过", 900, 30), 1)
        self.assertIsNone(planner.decide(screen, state(), 4)[0])
        self.assertEqual(planner.decide(screen, state(), 5)[0].kind, "confirm_skip")
        planner = Planner()
        planner.committed(Action("skip_story", "跳过", 900, 30), 1)
        self.assertIsNone(planner.decide(screen, state(), 20)[0])

    def test_generic_confirm_never_authorized(self):
        planner = Planner()
        planner.committed(Action("skip_story", "跳过", 900, 30), 0)
        screen = frame(box("确定", 560, 330, 60), box("确认购买", 300, 220, 200))
        action, message, stop = planner.decide(screen, state(), 3)
        self.assertIsNone(action)
        self.assertTrue(stop)

    def test_pending_confirmation_not_clickable_outside_story(self):
        planner = Planner()
        planner.committed(Action("skip_story", "跳过", 900, 30), 0)
        screen = frame(box("是否跳过剧情", 300, 220, 240), box("确认", 560, 330, 60))
        planner.decide(screen, state(False), 3)
        self.assertIsNone(planner.decide(screen, state(False), 4)[0])

    def test_repeated_skip_is_bounded(self):
        planner = Planner()
        action = Action("skip_story", "跳过", 860, 32)
        for now in (0, 3, 6):
            planner.committed(action, now)
        value, message, stop = planner.decide(frame(box("跳过")), state(), 9)
        self.assertIsNone(value)
        self.assertTrue(stop)
        self.assertIn("多次", message)

    def test_role_change_death_and_limits_stop(self):
        screen = frame(box("跳过"))
        planner = Planner()
        planner.decide(screen, state(), 0)
        changed = state(); changed["pid"] = 43
        self.assertTrue(planner.decide(screen, changed, 1)[2])
        dead = state(); dead["is_dead"] = True
        self.assertTrue(Planner().decide(screen, dead, 1)[2])
        planner = Planner(action_limit=1)
        planner.committed(Action("skip_story", "跳过", 900, 20), 0)
        self.assertTrue(planner.decide(screen, state(), 4)[2])

    def test_long_gap_or_changed_position_does_not_count_as_stable(self):
        planner = Planner()
        planner.decide(frame(box("跳过")), state(), 0)
        self.assertIsNone(planner.decide(frame(box("跳过")), state(), 20)[0])
        self.assertIsNone(planner.decide(frame(box("跳过", x=700)), state(), 21)[0])


class MainQuestPlannerTests(unittest.TestCase):
    def screen(self, objective="前往拜访师父"):
        return frame(box("［主］初入江湖", 38, 103, 120, 20, confidence=.3), box(objective, 50, 130, 170, 20))

    def test_only_main_quest_anchor_and_cooldown(self):
        planner = Planner("level", target_level=20)
        planner.decide(self.screen(), state(False), 0)
        action = planner.decide(self.screen(), state(False), 1)[0]
        self.assertEqual(action.kind, "main_quest")
        self.assertLess(action.x, 320)
        planner.committed(action, 1)
        self.assertIsNone(planner.decide(self.screen(), state(False), 5)[0])

    def test_spending_progression_gates_pause(self):
        for text in ["突破第三重心境", "实破第三重心境", "提升武学修为", "材料不足", "升级技能"]:
            action, message, stop = Planner("level", 20).decide(self.screen(text), state(False), 0)
            self.assertIsNone(action)
            self.assertTrue(stop, text)

    def test_target_level_stops_without_click(self):
        action, message, stop = Planner("level", 18).decide(self.screen(), state(False), 0)
        self.assertIsNone(action)
        self.assertTrue(stop)
        self.assertIn("目标等级", message)

    def test_side_quest_and_generic_rewards_not_clicked(self):
        screen = frame(box("[支]签到奖励", 38, 103, 150), box("领取奖励", 600, 300, 140))
        planner = Planner("level", 20)
        planner.decide(screen, state(False), 0)
        self.assertIsNone(planner.decide(screen, state(False), 1)[0])

    def test_skip_has_priority_during_mainquest_story(self):
        planner = Planner("level", 20)
        screen = frame(box("跳过"), *self.screen().items)
        planner.decide(screen, state(), 0)
        self.assertEqual(planner.decide(screen, state(), 1)[0].kind, "skip_story")


class InputValidationTests(unittest.TestCase):
    def test_foreground_requires_focused_game_window(self):
        package = "com.tanwan.tlbb2kfzy"
        self.assertTrue(focused_package("mCurrentFocus=Window{aaa u0 " + package + "/Main}", package))
        self.assertFalse(focused_package("mResumedActivity=" + package + "/Main", package))
        self.assertFalse(focused_package("mCurrentFocus=Window{a com.android.permissioncontroller/Dialog}", package))

    def test_ocr_bounds_and_nonfinite_values(self):
        data = {"width": 960, "height": 540, "items": [dict(text="跳过", confidence=1, x=800, y=10, width=60, height=20)]}
        self.assertEqual(Frame.parse(data).items[0].text, "跳过")
        data["items"][0]["x"] = float("nan")
        with self.assertRaises(ValueError):
            Frame.parse(data)
        data["items"][0]["x"] = 9999
        with self.assertRaises(ValueError):
            Frame.parse(data)

    def test_small_guard_reads_known_fields_only(self):
        profile, memory, base = fixture()
        adb = Mock()
        reader = CharacterReader(adb, profile)
        reader.open_memory = Mock(return_value=(42, base, memory))
        memory.put(0x300000 + 0xCE4, b"\x01")
        value = reader.automation_state()
        self.assertTrue(value["in_cutscene"])
        self.assertEqual(value["level"], 5)
        memory.put(0x210008, b"\x00")
        self.assertIsNone(reader.automation_state())
        memory.put(0x210008, b"\x01")
        memory.put(0x300000 + 0xCE4, b"\x02")
        with self.assertRaises(ReaderError):
            reader.automation_state()


if __name__ == "__main__":
    unittest.main()
