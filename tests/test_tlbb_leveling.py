"""Offline tests for memory-only UI extraction helpers and LevelingPlanner."""
import unittest

from scripts.auto_tlbb import Action
from scripts.tlbb_level_rules import LevelingPlanner
from scripts.tlbb_ui_memory import _world_to_screen, apply_widget_pivot_offset, clamp_item_pos_to_clip, inset_corner_pos, parse_wm_size, strip_ngui_tags


def base_state(**overrides):
    data = {
        "pid": 1930,
        "actor": 0x7A00000000,
        "role_guid": "2885681461237645636",
        "level": 20,
        "hp": 8000,
        "max_hp": 8000,
        "in_combat": False,
        "is_auto_search": False,
        "is_change_scene": False,
        "in_cutscene": False,
        "is_dead": False,
        "silver": 450000,
        "experience": 100000,
        "combat_value": 14000,
        "in_guild": False,
        "pos": (219.0, 300.0, 44.0),
    }
    data.update(overrides)
    return data


def base_ui(**overrides):
    data = {
        "screen_size": [960, 540],
        "manual_height": 751,
        "pop_mode": False,
        "story_mode": False,
        "open_uis": {"base": ["MainBaseUI/LeftInfoRoot"]},
        "message_box": None,
        "cutscene": None,
        "story_player": None,
        "dialog": None,
        "guide": None,
        "main_quests": [],
        "side_quests": [],
        "menu_toggle_pos": [920, 222],
        "skill_panel": None,
        "xiuxin_panel": None,
        "big_photo_share": None,
        "take_photo": None,
        "guild_panel": None,
        "story_panels": [],
        "pop_panels": [],
    }
    data.update(overrides)
    return data


class UIMemoryHelperTests(unittest.TestCase):
    def test_parse_wm_size_prefers_landscape_cur_or_flips_portrait(self):
        self.assertEqual(parse_wm_size("cur=960x540 app=960x540"), (960, 540))
        self.assertEqual(parse_wm_size("Physical size: 540x960"), (960, 540))
        self.assertEqual(parse_wm_size("Physical size: 540x960\nOverride size: 720x1280"), (1280, 720))

    def test_strip_ngui_tags(self):
        self.assertEqual(strip_ngui_tags("[c][FFE38C]势如破竹[-][/c]"), "势如破竹")

    def test_world_to_screen_handles_scaled_and_unscaled_roots(self):
        # UIRoot-scaled world coords -> SkillRoot RecommendButton (175, 483)
        sx, sy = _world_to_screen((-1.128, -0.789, 0.0), (0.002667, 0.002667, 0.002667), (960, 540), 750)
        self.assertEqual((sx, sy), (175, 483))
        # Unscaled standalone root (MessageBoxRoot OK button at (99.4, -84.7))
        mx, my = _world_to_screen((99.4, -84.7, 0.0), (1.0, 1.0, 1.0), (960, 540), 750)
        self.assertEqual((mx, my), (552, 331))

    def test_apply_widget_pivot_offset_centers_top_left_mission_box(self):
        cx, cy = apply_widget_pivot_offset((35, 211), 0, 256, 62, (960, 540), 751)
        self.assertEqual((cx, cy), (127, 233))

    def test_inset_corner_pos_handles_top_right_and_bottom_right_anchors(self):
        self.assertEqual(inset_corner_pos((960, 0), (960, 540), "top_right"), (888, 28))
        self.assertEqual(inset_corner_pos((960, 540), (960, 540), "bottom_right"), (827, 474))

    def test_clamp_item_pos_to_clip_recovers_partial_visible_edge(self):
        vis, pos = clamp_item_pos_to_clip((127, 328), 22.5, 100.0, 315.5)
        self.assertTrue(vis)
        self.assertEqual(pos, (127, 310))
        vis2, pos2 = clamp_item_pos_to_clip((127, 370), 22.5, 100.0, 315.5)
        self.assertFalse(vis2)
        self.assertEqual(pos2, (127, 370))


class LevelingPlannerTests(unittest.TestCase):
    def _decide2(self, planner, state, ui, t0=1.0, t1=1.6):
        planner.decide(state, ui, t0)
        return planner.decide(state, ui, t1)

    def test_safe_messagebox_confirmed_and_yuanbao_paused(self):
        p = LevelingPlanner(target_level=25)
        safe_ui = base_ui(message_box={
            "title": "提示",
            "text": "一键升级将自动分配剩余经验和铜钱，是否使用？",
            "ok_text": "确定",
            "ok_pos": [552, 331],
            "cancel_pos": [408, 331],
        })
        act, _, stop = self._decide2(p, base_state(), safe_ui)
        self.assertFalse(stop)
        self.assertEqual(act, Action("messagebox_ok", "确定", 552, 331))

        bad_ui = base_ui(message_box={
            "title": "提示",
            "text": "是否消耗100元宝购买并使用该道具？",
            "ok_text": "确定",
            "ok_pos": [552, 331],
        })
        act2, msg2, stop2 = p.decide(base_state(), bad_ui, 3.0)
        self.assertIsNone(act2)
        self.assertTrue(stop2)
        self.assertIn("敏感", msg2)

    def test_dialog_options_work_even_when_story_mode_true(self):
        p = LevelingPlanner(target_level=25)
        ui = base_ui(
            story_mode=True,
            open_uis={"story": ["Synopsis/TaskDialog"]},
            dialog={
                "without_btn": False,
                "with_btn": True,
                "text": "怎得？你有事要说？",
                "next_pos": None,
                "enter_copy_pos": None,
                "skip_pos": None,
                "mis_buttons": [],
                "opt_buttons": [{"text": "召唤雕儿", "pos": [823, 454]}],
            },
        )
        act, _, stop = self._decide2(p, base_state(), ui)
        self.assertFalse(stop)
        self.assertEqual(act, Action("dialog_opt", "召唤雕儿", 823, 454))

        # Chatter-only dialog prefers inset skip_pos over slow line-by-line dialog_continue
        ui_skip = base_ui(
            story_mode=True,
            open_uis={"story": ["Synopsis/TaskDialog"]},
            dialog={
                "without_btn": True,
                "with_btn": False,
                "text": "长段对话文本",
                "next_pos": [827, 474],
                "enter_copy_pos": None,
                "skip_pos": [888, 28],
                "mis_buttons": [],
                "opt_buttons": [],
            },
        )
        act2, _, _ = self._decide2(p, base_state(), ui_skip, 3.0, 3.6)
        self.assertEqual(act2, Action("dialog_skip", "跳过对话", 888, 28))

    def test_map_teleport_preserves_session_by_role_guid_and_waits_for_loading_ui(self):
        p = LevelingPlanner(target_level=25)
        s1 = base_state(actor=0x7A111111, is_change_scene=False)
        ui_hud = base_ui(main_quests=[{"mis_id": 1568, "name": "洛阳聚首", "traces": [], "progress": [], "completed": True, "pos": [35, 102]}])
        act, _, stop = self._decide2(p, s1, ui_hud, 1.0, 1.6)
        self.assertEqual(act.kind, "main_quest")
        p.committed(act, 1.6)

        # Teleport reallocates Obj_MainPlayer actor pointer but preserves role_guid & pid
        s2 = base_state(actor=0x7B222222, is_change_scene=False)
        ui_load = base_ui(pop_mode=True, open_uis={"pop": ["LoadingUI"]})
        act2, msg2, stop2 = p.decide(s2, ui_load, 3.0)
        self.assertIsNone(act2)
        self.assertFalse(stop2)
        self.assertIn("场景切换", msg2)

        # Different role_guid or pid stops immediately
        s_other = base_state(role_guid="9999999")
        _, _, stop3 = p.decide(s_other, ui_hud, 4.0)
        self.assertTrue(stop3)

    def test_skill_panel_upgrade_then_close_and_blocked_panel_rotates_close(self):
        p = LevelingPlanner(target_level=25)
        ui_skill = base_ui(
            pop_mode=True,
            open_uis={"pop": ["SkillSystem/SkillRoot"]},
            skill_panel={"can_level_up": True, "upgrade_pos": [175, 483], "configure_pos": [319, 483], "combat_value_text": "1544"},
        )
        act, _, _ = self._decide2(p, base_state(), ui_skill, 1.0, 1.6)
        self.assertEqual(act, Action("skill_upgrade", "武学一键升级", 175, 483))
        p.committed(act, 1.6)

        ui_skill_done = base_ui(
            pop_mode=True,
            open_uis={"pop": ["SkillSystem/SkillRoot"]},
            skill_panel={"can_level_up": False, "upgrade_pos": None, "configure_pos": [319, 483], "combat_value_text": "1600"},
        )
        act_close, _, _ = self._decide2(p, base_state(), ui_skill_done, 3.0, 3.6)
        self.assertEqual(act_close.kind, "close_panel")

        # FirstCharge blocked panel tries multiple fallback positions when X isn't named Close
        p2 = LevelingPlanner(target_level=25)
        ui_fc = base_ui(pop_mode=True, open_uis={"pop": ["FirstCharge/FirstCharge"]})
        c1, _, _ = self._decide2(p2, base_state(), ui_fc, 1.0, 1.6)
        self.assertEqual(c1.kind, "close_blocked")
        p2.committed(c1, 1.6)
        c2, _, _ = self._decide2(p2, base_state(), ui_fc, 3.0, 3.6)
        self.assertEqual(c2.kind, "close_blocked")
        self.assertNotEqual((c1.x, c1.y), (c2.x, c2.y))

    def test_guide_step_advances_progress_clock(self):
        p = LevelingPlanner(target_level=25)
        g1 = base_ui(guide={"type": 94, "step": 1, "left_text": "step1", "right_text": "", "click_everywhere": False, "target_pos": [786, 103]})
        g2 = base_ui(guide={"type": 94, "step": 2, "left_text": "step2", "right_text": "", "click_everywhere": False, "target_pos": [293, 122]})
        p.decide(base_state(), g1, 10.0)
        self.assertEqual(p.last_progress, 10.0)
        p.decide(base_state(), g2, 40.0)
        self.assertEqual(p.last_progress, 40.0)

    def test_low_fps_settings_messagebox_prefers_cancel(self):
        p = LevelingPlanner(target_level=25)
        ui = base_ui(message_box={
            "title": "提示",
            "text": "系统检测您当前的帧率较低，可以点击确定前往设置。",
            "ok_text": "确定(1)",
            "ok_pos": [552, 331],
            "cancel_text": "取消",
            "cancel_pos": [408, 331],
        })
        act, _, stop = self._decide2(p, base_state(), ui)
        self.assertFalse(stop)
        self.assertEqual(act, Action("messagebox_cancel", "取消", 408, 331))

    def test_take_photo_and_big_photo_share_flow(self):
        p = LevelingPlanner(target_level=25)
        cam_ui = base_ui(
            story_mode=True,
            open_uis={"story": ["Camera/TakePhotoRoot"]},
            take_photo={"ptr": "0x79cd648540", "mis_id": 1354, "shutter_pos": [920, 297], "close_pos": [920, 20]},
        )
        act1, _, _ = self._decide2(p, base_state(), cam_ui, 1.0, 1.6)
        self.assertEqual(act1, Action("photo_shutter", "拍照", 920, 297))
        p.committed(act1, 1.6)

        share_ui = base_ui(
            story_mode=True,
            open_uis={"story": ["Camera/TakePhotoRoot"], "story_msg": ["Share/BigPhotoShareRoot"]},
            big_photo_share={"close_pos": [777, 83]},
            take_photo={"ptr": "0x79cd648540", "mis_id": -1, "shutter_pos": [920, 297], "close_pos": [920, 20]},
        )
        act2, _, _ = self._decide2(p, base_state(), share_ui, 3.0, 3.6)
        self.assertEqual(act2, Action("photo_share_close", "关闭拍照预览", 777, 83))
        p.committed(act2, 3.6)

        act3, _, _ = self._decide2(p, base_state(), cam_ui, 5.0, 5.6)
        self.assertEqual(act3, Action("photo_close", "退出拍照", 920, 20))

    def test_level_gated_main_quest_runs_side_quests_then_resumes_main(self):
        p = LevelingPlanner(target_level=25, quest_cooldown=1.0)
        gated_main = [{
            "mis_id": 1563,
            "category": "main",
            "type_label": "[主]",
            "name": "等级提升至23级",
            "traces": ["前往参加燕子坞等活动升至23级"],
            "progress": ["0/1"],
            "completed": False,
            "pos": [35, 102],
        }]
        sides = [
            {
                "mis_id": 1357,
                "category": "branch",
                "type_label": "[支]",
                "name": "通关燕子坞",
                "traces": ["赶赴燕子坞"],
                "progress": ["0/1"],
                "completed": False,
                "pos": [35, 163],
            },
            {
                "mis_id": 508,
                "category": "other_unaccepted",
                "type_label": "[支]",
                "name": "群贤荟聚",
                "traces": ["了解帮会事宜"],
                "progress": ["0/1"],
                "completed": False,
                "pos": [35, 211],
            },
        ]
        hud_ui = base_ui(main_quests=gated_main, side_quests=sides)
        act1, msg1, stop1 = self._decide2(p, base_state(level=22), hud_ui, 1.0, 1.6)
        self.assertFalse(stop1)
        self.assertEqual(act1, Action("side_quest", "群贤荟聚", 35, 211))
        self.assertIn("主线卡等级", msg1)
        p.committed(act1, 1.6)

        # If a side quest bounces to activity_frame and gets closed, quarantine it & try next
        act_ui = base_ui(
            pop_mode=True,
            open_uis={"pop": ["activity/activity_frame"]},
            pop_panels=[{"name": "activity/activity_frame", "buttons": []}],
        )
        p.decide(base_state(level=22), act_ui, 3.0)
        p.decide(base_state(level=22), act_ui, 5.2)
        act_close, _, _ = p.decide(base_state(level=22), act_ui, 5.8)
        self.assertEqual(act_close.kind, "close_modal")
        p.committed(act_close, 5.8)

        act2, _, stop2 = self._decide2(p, base_state(level=22), hud_ui, 7.5, 8.1)
        self.assertFalse(stop2)
        self.assertEqual(act2, Action("side_quest", "通关燕子坞", 35, 163))
        p.committed(act2, 8.1)

        # Once level-gate clears, main quest immediately takes priority again
        unblocked_ui = base_ui(
            main_quests=[{
                "mis_id": 1564,
                "category": "main",
                "type_label": "[主]",
                "name": "再访洛阳",
                "traces": ["寻访知情人"],
                "progress": ["0/1"],
                "completed": False,
                "pos": [35, 102],
            }],
            side_quests=sides,
        )
        act3, _, stop3 = self._decide2(p, base_state(level=23), unblocked_ui, 10.0, 10.6)
        self.assertFalse(stop3)
        self.assertEqual(act3, Action("main_quest", "再访洛阳", 35, 102))

        # When main is level-gated with "升到30级" phrasing, also switches to completed side quests first
        gated_30 = [{
            "mis_id": 5818,
            "category": "main",
            "type_label": "[主]",
            "name": "重出江湖",
            "traces": ["完成今日剩余活动升到30级"],
            "progress": ["0/1"],
            "completed": False,
            "pos": [127, 131],
        }]
        completed_side = [{
            "mis_id": 1400,
            "category": "branch",
            "type_label": "[支]",
            "name": "通关珍珑棋局",
            "traces": ["破解珍珑棋局"],
            "progress": ["1/1"],
            "completed": True,
            "pos": [127, 329],
        }]
        p_30 = LevelingPlanner(target_level=35, quest_cooldown=1.0)
        act_turnin, msg_turnin, stop_turnin = self._decide2(
            p_30, base_state(level=29), base_ui(main_quests=gated_30, side_quests=completed_side), 12.0, 12.6
        )
        self.assertFalse(stop_turnin)
        self.assertEqual(act_turnin, Action("side_quest", "通关珍珑棋局", 127, 329))
        self.assertIn("主线卡等级", msg_turnin)

        # When main is level-gated and no runnable side quests exist, wait out transient ticks then stop cleanly
        p_empty = LevelingPlanner(target_level=25)
        empty_ui = base_ui(main_quests=gated_main, side_quests=[])
        _, _, stop_early = p_empty.decide(base_state(level=22), empty_ui, 1.0)
        self.assertFalse(stop_early)
        _, msg_empty, stop_empty = p_empty.decide(base_state(level=22), empty_ui, 5.5)
        self.assertTrue(stop_empty)
        self.assertIn("无可执行支线任务", msg_empty)

    def test_applied_guild_skips_guild_quest_until_officially_joined(self):
        p = LevelingPlanner(target_level=25, quest_cooldown=1.0)
        gated_main = [{
            "mis_id": 1563,
            "category": "main",
            "type_label": "[主]",
            "name": "等级提升至23级",
            "traces": ["前往参加燕子坞等活动升至23级"],
            "progress": ["0/1"],
            "completed": False,
            "pos": [127, 131],
        }]
        guild_side = [{
            "mis_id": 508,
            "category": "other_unaccepted",
            "type_label": "[支]",
            "name": "群贤荟聚",
            "traces": ["了解帮会事宜"],
            "progress": [],
            "completed": False,
            "pos": [127, 233],
        }]

        # 1. Opens Guild/Guild -> clicks 一键申请 once
        guild_ui = base_ui(
            pop_mode=True,
            open_uis={"pop": ["Guild/Guild"]},
            guild_panel={"quick_join_pos": [502, 472], "join_pos": [633, 472]},
            pop_panels=[{"name": "Guild/Guild", "buttons": [{"name": "CloseButton", "text": "", "pos": [842, 81]}]}],
        )
        act1, _, _ = self._decide2(p, base_state(level=22, in_guild=False), guild_ui, 1.0, 1.6)
        self.assertEqual(act1, Action("guild_apply", "一键申请", 502, 472))
        p.committed(act1, 1.6)

        # 2. Closes Guild/Guild once already applied
        act2, _, _ = self._decide2(p, base_state(level=22, in_guild=False), guild_ui, 3.0, 3.6)
        self.assertEqual(act2, Action("close_modal", "关闭Guild/Guild", 842, 81))
        p.committed(act2, 3.6)

        # 3. Back on HUD (even long after cooldown): must NOT re-execute 群贤荟聚 while in_guild=False
        hud_ui = base_ui(main_quests=gated_main, side_quests=guild_side)
        p.decide(base_state(level=22, in_guild=False), hud_ui, 500.0)
        act3, msg3, stop3 = p.decide(base_state(level=22, in_guild=False), hud_ui, 506.0)
        self.assertIsNone(act3)
        self.assertTrue(stop3)
        self.assertIn("无可执行支线任务", msg3)

        # 4. Once player officially joins a guild (in_guild=True), the quest is eligible again
        act4, _, stop4 = self._decide2(p, base_state(level=22, in_guild=True), hud_ui, 508.0, 509.0)
        self.assertFalse(stop4)
        self.assertEqual(act4, Action("side_quest", "群贤荟聚", 127, 233))

    def test_fairy_breeding_window_claims_then_closes(self):
        p = LevelingPlanner(target_level=28)
        fairy_ui = base_ui(
            pop_mode=True,
            open_uis={"pop": ["Fairy/Fairy_MisFanZhi_UIFairy"]},
            pop_panels=[{
                "name": "Fairy/Fairy_MisFanZhi_UIFairy",
                "buttons": [
                    {"name": "m_BtnGet", "text": "领取", "pos": [487, 360]},
                    {"name": "Close", "text": "", "pos": [761, 84]},
                ],
            }],
        )
        act1, _, _ = self._decide2(p, base_state(level=26), fairy_ui, 1.0, 1.6)
        self.assertEqual(act1, Action("panel_btn", "领取", 487, 360))
        p.committed(act1, 1.6)

        fairy_done = base_ui(
            pop_mode=True,
            open_uis={"pop": ["Fairy/Fairy_MisFanZhi_UIFairy"]},
            pop_panels=[{
                "name": "Fairy/Fairy_MisFanZhi_UIFairy",
                "buttons": [{"name": "Close", "text": "", "pos": [761, 84]}],
            }],
        )
        p.decide(base_state(level=26), fairy_done, 3.0)
        p.decide(base_state(level=26), fairy_done, 5.2)
        act2, _, _ = p.decide(base_state(level=26), fairy_done, 5.8)
        self.assertEqual(act2, Action("close_modal", "关闭Fairy/Fairy_MisFanZhi_UIFairy", 761, 84))

    def test_chapter_opening_splash_without_pop_mode_is_dismissed_via_mask(self):
        p = LevelingPlanner(target_level=28)
        splash_ui = base_ui(
            pop_mode=False,
            open_uis={"pop": ["ShenShiZhiMi/ShenShiZhiMi_Open"]},
            pop_panels=[{
                "name": "ShenShiZhiMi/ShenShiZhiMi_Open",
                "buttons": [{"name": "Mask", "text": "", "pos": [444, 234]}],
            }],
        )
        p.decide(base_state(level=27), splash_ui, 1.0)
        p.decide(base_state(level=27), splash_ui, 3.2)
        act, _, stop = p.decide(base_state(level=27), splash_ui, 3.8)
        self.assertFalse(stop)
        self.assertEqual(act, Action("dismiss_splash", "关闭章节过场ShenShiZhiMi/ShenShiZhiMi_Open", 444, 234))

    def test_nested_modal_closes_deepest_close_button_first(self):
        p = LevelingPlanner(target_level=30)
        nested_ui = base_ui(
            pop_mode=True,
            open_uis={"pop": ["Enhancement/Enhancement_frame"]},
            pop_panels=[{
                "name": "Enhancement/Enhancement_frame",
                "buttons": [
                    {"name": "CloseButton", "text": "", "pos": [920, 20]},
                    {"name": "btn_close", "text": "", "pos": [663, 40]},
                ],
            }],
        )
        p.decide(base_state(level=27), nested_ui, 1.0)
        p.decide(base_state(level=27), nested_ui, 3.2)
        act, _, stop = p.decide(base_state(level=27), nested_ui, 3.8)
        self.assertFalse(stop)
        self.assertEqual(act, Action("close_modal", "关闭Enhancement/Enhancement_frame", 663, 40))
        p.committed(act, 3.8)

        p.decide(base_state(level=27), nested_ui, 5.2)
        p.decide(base_state(level=27), nested_ui, 7.5)
        act_outer, _, _ = p.decide(base_state(level=27), nested_ui, 8.1)
        self.assertEqual(act_outer, Action("close_modal", "关闭Enhancement/Enhancement_frame", 920, 20))

    def test_story_minigame_emits_story_mash_for_clickbtn(self):
        p = LevelingPlanner(target_level=30)
        qte_ui = base_ui(
            story_mode=True,
            open_uis={"story": ["OpenAcupoints/OpenXueLiaoShangUI"]},
            story_panels=[{
                "name": "OpenAcupoints/OpenXueLiaoShangUI",
                "buttons": [{"name": "ClickBtn", "text": "疗伤", "pos": [788, 342]}],
            }],
        )
        act, msg, stop = self._decide2(p, base_state(level=27), qte_ui, 1.0, 1.6)
        self.assertFalse(stop)
        self.assertEqual(act, Action("story_mash", "疗伤", 788, 342))
        self.assertIn("连续点击", msg)

    def test_map_close_ignores_filter_checkbox_sprites(self):
        p = LevelingPlanner(target_level=30)
        map_ui = base_ui(
            pop_mode=True,
            open_uis={"pop": ["Map/Map"]},
            pop_panels=[{
                "name": "Map/Map",
                "buttons": [
                    {"name": "Map_btn_close", "text": "", "pos": [922, 21]},
                    {"name": "close Sprite", "text": "帮会", "pos": [901, 280]},
                    {"name": "close Sprite", "text": "人物", "pos": [901, 151]},
                ],
            }],
        )
        p.decide(base_state(level=27), map_ui, 1.0)
        p.decide(base_state(level=27), map_ui, 3.2)
        act, _, _ = p.decide(base_state(level=27), map_ui, 3.8)
        self.assertEqual(act, Action("close_modal", "关闭Map/Map", 922, 21))

    def test_prefers_visible_completed_side_quest_over_clipped(self):
        p = LevelingPlanner(target_level=32)
        ui = base_ui(
            main_quests=[{"mis_id": 5818, "category": "main", "type_label": "[主]", "name": "重出江湖", "traces": ["完成今日剩余活动升到30级"], "progress": [], "completed": False, "visible": True, "pos": [127, 131]}],
            side_quests=[
                {"mis_id": 5001, "category": "branch", "type_label": "[支]", "name": "通关珍珑棋局", "traces": ["回复npc"], "progress": ["1/1"], "completed": True, "visible": False, "pos": [127, 329]},
                {"mis_id": 5002, "category": "branch", "type_label": "[支]", "name": "通关燕子坞", "traces": ["回复npc"], "progress": ["1/1"], "completed": True, "visible": True, "pos": [127, 233]},
            ],
            quest_clip=[149, 106, 310],
        )
        act, _, stop = self._decide2(p, base_state(level=29), ui, 1.0, 1.6)
        self.assertFalse(stop)
        self.assertEqual(act, Action("side_quest", "通关燕子坞", 127, 233))

    def test_scrolls_mission_track_when_only_clipped_side_quest_remains(self):
        p = LevelingPlanner(target_level=32)
        ui = base_ui(
            main_quests=[{"mis_id": 5818, "category": "main", "type_label": "[主]", "name": "重出江湖", "traces": ["完成今日剩余活动升到30级"], "progress": [], "completed": False, "visible": True, "pos": [127, 131]}],
            side_quests=[
                {"mis_id": 5001, "category": "branch", "type_label": "[支]", "name": "通关珍珑棋局", "traces": ["回复npc"], "progress": ["1/1"], "completed": True, "visible": False, "pos": [127, 329]},
            ],
            quest_clip=[149, 106, 310],
        )
        act, _, stop = self._decide2(p, base_state(level=29), ui, 1.0, 1.6)
        self.assertFalse(stop)
        self.assertIsNotNone(act)
        self.assertEqual(act.kind, "scroll_quests")
        self.assertEqual(p.pending_scroll, (149, 288, 149, 128))
        p.committed(act, 1.6)

        # After scroll reveals item, visible side quest should be clickable soon (~1.2s, not full 8s cooldown)
        ui_after = base_ui(
            main_quests=ui["main_quests"],
            side_quests=[
                {"mis_id": 5001, "category": "branch", "type_label": "[支]", "name": "通关珍珑棋局", "traces": ["回复npc"], "progress": ["1/1"], "completed": True, "visible": True, "pos": [127, 280]},
            ],
            quest_clip=[149, 106, 310],
        )
        act2, _, stop2 = self._decide2(p, base_state(level=29), ui_after, 3.0, 3.6)
        self.assertFalse(stop2)
        self.assertEqual(act2, Action("side_quest", "通关珍珑棋局", 127, 280))

    def test_quarantines_unresponsive_quest_after_three_taps_without_progress(self):
        p = LevelingPlanner(target_level=32, quest_cooldown=1.0)
        ui = base_ui(
            main_quests=[{"mis_id": 5818, "category": "main", "type_label": "[主]", "name": "重出江湖", "traces": ["完成今日剩余活动升到30级"], "progress": [], "completed": False, "visible": True, "pos": [127, 131]}],
            side_quests=[
                {"mis_id": 5001, "category": "branch", "type_label": "[支]", "name": "僵死支线", "traces": [], "progress": [], "completed": True, "visible": True, "pos": [127, 233]},
                {"mis_id": 5002, "category": "branch", "type_label": "[支]", "name": "备选支线", "traces": [], "progress": [], "completed": False, "visible": True, "pos": [127, 281]},
            ],
        )
        st = base_state(level=29, exp=100, cv=25000, pos=(10.0, 0.0, 20.0))
        t = 1.0
        for _ in range(3):
            act, _, _ = self._decide2(p, st, ui, t, t + 0.6)
            self.assertEqual(act, Action("side_quest", "僵死支线", 127, 233))
            p.committed(act, t + 0.6)
            t += 2.0
        act_next, _, _ = self._decide2(p, st, ui, t, t + 0.6)
        self.assertEqual(act_next, Action("side_quest", "备选支线", 127, 281))

    def test_transient_in_guild_during_scene_change_preserves_guild_applied(self):
        p = LevelingPlanner(target_level=32)
        p.guild_applied = True
        ui_loading = base_ui(open_uis={"pop": ["LoadingUI"]})
        p.decide(base_state(level=29, in_guild=True, is_change_scene=True), ui_loading, 1.0)
        self.assertTrue(p.guild_applied)
        ui_hud = base_ui(
            main_quests=[{"mis_id": 5818, "category": "main", "type_label": "[主]", "name": "重出江湖", "traces": ["升到30级"], "progress": [], "completed": False, "pos": [127, 131]}],
            side_quests=[{"mis_id": 508, "category": "branch", "type_label": "[支]", "name": "群贤荟聚", "traces": ["了解帮会"], "progress": ["0/1"], "completed": False, "pos": [127, 281]}],
        )
        p.decide(base_state(level=29, in_guild=True), ui_hud, 2.0)
        self.assertTrue(p.guild_applied)
        act, _, _ = self._decide2(p, base_state(level=29, in_guild=False), ui_hud, 3.0, 3.6)
        self.assertIsNone(act)

    def test_completed_clipped_side_quest_beats_visible_long_grind(self):
        p = LevelingPlanner(target_level=32)
        ui = base_ui(
            main_quests=[{"mis_id": 5818, "category": "main", "type_label": "[主]", "name": "重出江湖", "traces": ["完成今日剩余活动升到30级"], "progress": [], "completed": False, "visible": True, "pos": [127, 131]}],
            side_quests=[
                {"mis_id": 1400, "category": "branch", "type_label": "[支]", "name": "通关珍珑棋局", "traces": ["破解珍珑棋局"], "progress": ["1/1"], "completed": True, "visible": False, "pos": [127, 329]},
                {"mis_id": 1358, "category": "branch", "type_label": "[支]", "name": "西夏王陵一层", "traces": ["清剿王陵邪祟"], "progress": ["2/300"], "completed": False, "visible": True, "pos": [127, 233]},
            ],
            quest_clip=[149, 106, 310],
        )
        act, _, stop = self._decide2(p, base_state(level=29), ui, 1.0, 1.6)
        self.assertFalse(stop)
        self.assertIsNotNone(act)
        self.assertEqual(act.kind, "scroll_quests")

    def test_activity_detail_closes_team_event_and_launches_solo_menpai(self):
        p = LevelingPlanner(target_level=32)
        team_detail = base_ui(
            pop_mode=True,
            open_uis={"pop": ["activity/activity_frame"], "tip": ["activity/ActivityList_huodong/activity_popup2"]},
            activity_detail={
                "activity_id": 2020,
                "name": "宵小",
                "form": "组队",
                "go_text": "前往活动",
                "go_pos": [661, 423],
                "close_pos": [779, 91],
            },
        )
        act, _, stop = self._decide2(p, base_state(level=29), team_detail, 1.0, 1.6)
        self.assertFalse(stop)
        self.assertEqual(act, Action("close_activity_detail", "关闭活动详情:宵小", 779, 91))
        p.committed(act, 1.6)
        self.assertGreater(p.skipped_activities[2020], 100.0)

        solo_detail = base_ui(
            pop_mode=True,
            open_uis={"pop": ["activity/activity_frame"], "tip": ["activity/ActivityList_huodong/activity_popup2"]},
            activity_detail={
                "activity_id": 2067,
                "name": "门派任务",
                "form": "单人",
                "go_text": "前往活动",
                "go_pos": [592, 423],
                "close_pos": [779, 91],
            },
        )
        act2, _, stop2 = self._decide2(p, base_state(level=29), solo_detail, 3.0, 3.6)
        self.assertFalse(stop2)
        self.assertEqual(act2, Action("activity_go", "门派任务-前往活动", 592, 423))
        p.committed(act2, 3.6)
        # Activity without EXP gain gets cooled down when its modal is closed without reward
        p.active_panel_key = "JiangHuYingXiongBang"
        p.committed(Action("close_panel", "关闭问剑江湖", 920, 20), 4.0)
        self.assertGreater(p.skipped_activities[2067], 100.0)

        hybrid_detail = base_ui(
            pop_mode=True,
            open_uis={"pop": ["activity/activity_frame"], "tip": ["activity/ActivityList_huodong/activity_popup2"]},
            activity_detail={
                "activity_id": 2064,
                "name": "江湖饭馆",
                "form": "组队/单人",
                "go_text": "前往活动",
                "go_pos": [592, 423],
                "close_pos": [779, 91],
            },
        )
        act3, _, stop3 = self._decide2(p, base_state(level=29), hybrid_detail, 5.5, 6.1)
        self.assertFalse(stop3)
        self.assertEqual(act3, Action("activity_go", "江湖饭馆-前往活动", 592, 423))

    def test_activity_window_picks_finite_solo_daily_and_main_gate_opens_activity(self):
        p = LevelingPlanner(target_level=32)
        gated_hud = base_ui(
            main_quests=[{"mis_id": 5818, "category": "main", "type_label": "[主]", "name": "重出江湖", "traces": ["升到30级"], "progress": [], "completed": False, "visible": True, "pos": [127, 131]}],
            side_quests=[{"mis_id": 1358, "category": "branch", "type_label": "[支]", "name": "西夏王陵一层", "traces": ["清剿王陵邪祟"], "progress": ["3/300"], "completed": False, "visible": True, "pos": [127, 233]}],
            activity_btn_pos=[786, 103],
        )
        act, _, _ = self._decide2(p, base_state(level=29), gated_hud, 1.0, 1.6)
        self.assertEqual(act, Action("open_activity", "打开活动日常", 786, 103))

        act_ui = base_ui(
            pop_mode=True,
            open_uis={"pop": ["activity/activity_frame"]},
            activity_window={
                "close_pos": [920, 21],
                "items": [
                    {"activity_id": 2002, "name": "帮会任务", "count": "0/10", "finished": False, "team": False, "closed": False, "pos": [653, 230]},
                    {"activity_id": 2011, "name": "纳贡祈祥", "count": "0/3", "finished": False, "team": False, "closed": False, "pos": [293, 230]},
                    {"activity_id": 2064, "name": "江湖饭馆", "count": "无限制", "finished": False, "team": False, "closed": False, "pos": [293, 122]},
                    {"activity_id": 2067, "name": "门派任务", "count": "0/6", "finished": False, "team": False, "closed": False, "pos": [293, 338]},
                ],
            },
        )
        act2, _, _ = self._decide2(p, base_state(level=29, in_guild=False), act_ui, 3.0, 3.6)
        self.assertEqual(act2, Action("activity_pick", "查看活动:门派任务", 293, 338))

        # Default tab without finite solo daily switches to solo tab once first
        default_tab_ui = base_ui(
            pop_mode=True,
            open_uis={"pop": ["activity/activity_frame"]},
            activity_window={
                "solo_tab_pos": [917, 203],
                "close_pos": [920, 21],
                "items": [
                    {"activity_id": 542, "name": "宝石盛宴", "count": "0/1", "finished": False, "team": False, "closed": False, "pos": [653, 122]},
                    {"activity_id": 2064, "name": "江湖饭馆", "count": "无限制", "finished": False, "team": False, "closed": False, "pos": [293, 230]},
                ],
            },
        )
        p2 = LevelingPlanner(target_level=32)
        act3, _, _ = self._decide2(p2, base_state(level=29, in_guild=False), default_tab_ui, 1.0, 1.6)
        self.assertEqual(act3, Action("activity_solo_tab", "切换活动单人页签", 917, 203))

    def test_tower_panel_switches_tab_sweeps_then_challenges_floor(self):
        p = LevelingPlanner(target_level=32)
        pvp_ui = base_ui(
            pop_mode=True,
            open_uis={"pop": ["JiangHuYingXiongBang/JiangHuYingXiongBang_Root"]},
            tower_panel={
                "left_show": False,
                "left_tab_pos": [34, 116],
                "sweep_ready": False,
                "sweep_pos": None,
                "challenges": [],
                "close_pos": [920, 20],
            },
        )
        act_tab, _, _ = self._decide2(p, base_state(level=29), pvp_ui, 1.0, 1.6)
        self.assertEqual(act_tab, Action("tower_left_tab", "切换前往侠义坊", 34, 116))
        p.committed(act_tab, 1.6)

        pve_sweep_ui = base_ui(
            pop_mode=True,
            open_uis={"pop": ["JiangHuYingXiongBang/JiangHuYingXiongBang_Root"]},
            tower_panel={
                "left_show": True,
                "left_tab_pos": [34, 116],
                "sweep_ready": True,
                "sweep_pos": [841, 446],
                "challenges": [{"floor": 4, "exp": "50000", "pos": [526, 446]}],
                "close_pos": [920, 20],
            },
        )
        act_sw, _, _ = self._decide2(p, base_state(level=29), pve_sweep_ui, 3.0, 3.6)
        self.assertEqual(act_sw, Action("tower_sweep", "侠义坊扫荡", 841, 446))
        p.committed(act_sw, 3.6)

        pve_ch_ui = base_ui(
            pop_mode=True,
            open_uis={"pop": ["JiangHuYingXiongBang/JiangHuYingXiongBang_Root"]},
            tower_panel={
                "left_show": True,
                "left_tab_pos": [34, 116],
                "sweep_ready": False,
                "sweep_pos": [841, 446],
                "challenges": [{"floor": 4, "exp": "50000", "pos": [526, 446]}],
                "close_pos": [920, 20],
            },
        )
        act_ch, _, _ = self._decide2(p, base_state(level=29), pve_ch_ui, 5.0, 5.6)
        self.assertEqual(act_ch, Action("tower_challenge", "侠义坊第4层挑战", 526, 446))

        # High-recommend floor well above player combat closes safely instead of suicide challenge
        hard_ui = base_ui(
            pop_mode=True,
            open_uis={"pop": ["JiangHuYingXiongBang/JiangHuYingXiongBang_Root"]},
            tower_panel={
                "left_show": True,
                "left_tab_pos": [34, 116],
                "sweep_ready": False,
                "sweep_pos": [841, 446],
                "recommend_combat": "44578",
                "my_combat": "26276",
                "challenges": [{"floor": 7, "exp": "200000", "pos": [243, 446]}],
                "close_pos": [920, 20],
            },
        )
        p2 = LevelingPlanner(target_level=32)
        act_close, _, _ = self._decide2(p2, base_state(level=29), hard_ui, 1.0, 1.6)
        self.assertEqual(act_close, Action("close_panel", "关闭问剑江湖", 920, 20))

    def test_float_sweep_result_closes_before_underlying_tower_panel(self):
        p = LevelingPlanner(target_level=32)
        ui = base_ui(
            pop_mode=True,
            open_uis={
                "pop": ["activity/activity_frame", "JiangHuYingXiongBang/JiangHuYingXiongBang_Root"],
                "float": ["JiangHuYingXiongBang/JiangHuYingXiongBang_Sweep"],
            },
            tower_panel={
                "left_show": True,
                "left_tab_pos": [34, 116],
                "sweep_ready": False,
                "sweep_pos": [841, 446],
                "challenges": [{"floor": 6, "exp": "200000", "pos": [243, 446]}],
                "close_pos": [920, 20],
            },
            pop_panels=[{
                "name": "JiangHuYingXiongBang/JiangHuYingXiongBang_Sweep",
                "buttons": [{"name": "CloseBtn", "text": "", "pos": [671, 56]}],
            }],
        )
        act, _, stop = self._decide2(p, base_state(level=29), ui, 1.0, 1.6)
        self.assertFalse(stop)
        self.assertEqual(act, Action("close_modal", "关闭JiangHuYingXiongBang/JiangHuYingXiongBang_Sweep", 671, 56))

    def test_tower_challenge_dialog_suppresses_hud_side_quests_during_duel_startup(self):
        p = LevelingPlanner(target_level=32)
        dlg_ui = base_ui(
            story_mode=True,
            open_uis={"story": ["Synopsis/TaskDialog"]},
            dialog={
                "without_btn": False,
                "with_btn": True,
                "text": "请开始挑战",
                "next_pos": None,
                "enter_copy_pos": None,
                "skip_pos": None,
                "mis_buttons": [],
                "opt_buttons": [{"text": "挑战", "pos": [823, 454]}],
            },
        )
        act, _, _ = self._decide2(p, base_state(level=29), dlg_ui, 1.0, 1.6)
        self.assertEqual(act, Action("dialog_opt", "挑战", 823, 454))
        p.committed(act, 1.6)

        hud_ui = base_ui(
            main_quests=[{"mis_id": 5818, "category": "main", "type_label": "[主]", "name": "重出江湖", "traces": ["升到30级"], "progress": [], "completed": False, "pos": [127, 131]}],
            side_quests=[{"mis_id": 5827, "category": "branch", "type_label": "[支]", "name": "江湖宵小", "traces": ["清剿一次宵小"], "progress": ["0/1"], "completed": False, "pos": [127, 310]}],
        )
        act2, _, stop2 = self._decide2(p, base_state(level=29), hud_ui, 5.0, 5.6)
        self.assertFalse(stop2)
        self.assertIsNone(act2)


if __name__ == "__main__":
    unittest.main()
