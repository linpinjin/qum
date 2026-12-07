"""Pure memory-state leveling rules for TLBB2 (no screenshots, no image OCR).

Decisions take `(state, ui)` snapshots produced by CharacterReader and
UIMemoryReader and emit bounded Action(kind, text, x, y) commands.
"""
from __future__ import annotations

from collections import deque
import re
from typing import Optional

from scripts.auto_tlbb import Action, normalized
from scripts.tlbb_ui_memory import is_level_gated_quest, quest_text

DANGEROUS_TEXT_PHRASES = (
    "确认购买",
    "立即充值",
    "前往充值",
    "使用元宝",
    "消耗元宝",
    "元宝不足",
    "绑元不足",
    "购买并使用",
    "是否花费",
    "是否消耗元宝",
    "付费复活",
    "实名认证",
    "绑定手机",
    "退出游戏",
)

HARD_STOP_PHRASES = (
    "实名认证",
    "账号异常",
    "网络断开",
    "连接失败",
    "重新登录",
)

DISMISS_PREFER_CANCEL_PHRASES = (
    "帧率较低",
    "前往设置",
    "画质设置",
    "画面设置",
    "省电模式",
)

BLOCKED_UI_TOKENS = (
    "Shop",
    "Mall",
    "Recharge",
    "TeHui",
    "FirstCharge",
    "FirstPay",
    "Trade",
    "Auction",
    "Consign",
    "ShangCheng",
    "ChongZhi",
)

SAFE_PANEL_BUTTON_LABELS = (
    "确定",
    "确认",
    "全部领取",
    "领取奖励",
    "点击领取",
    "一键穿戴",
    "立即装备",
    "一键升级",
    "一键强化",
    "一键申请",
    "心境突破",
    "突破",
    "领取",
    "完成",
    "使用",
    "装备",
    "继续",
)


def _clamp_pos(pos: list[int] | tuple[int, int], screen_size: tuple[int, int]) -> Optional[tuple[int, int]]:
    w, h = screen_size
    x, y = int(pos[0]), int(pos[1])
    if 0 <= x < w and 0 <= y < h:
        return x, y
    return None


def _has_dangerous_phrase(*texts: str) -> bool:
    joined = "|".join(normalized(t) for t in texts if t)
    return any(p in joined for p in DANGEROUS_TEXT_PHRASES)


def _has_hard_stop(*texts: str) -> bool:
    joined = "|".join(normalized(t) for t in texts if t)
    return any(p in joined for p in HARD_STOP_PHRASES)


def _find_close_pos(buttons: list[dict], screen_size: tuple[int, int], attempt: int = 0) -> tuple[int, int]:
    if attempt < 2:
        close_candidates = []
        for btn in buttons:
            low = btn.get("name", "").lower()
            txt = normalized(btn.get("text", ""))
            if not any(k in low for k in ("closebutton", "btn_common_close", "btn_close", "close", "guanbi", "shut")):
                continue
            # Ignore UISprite child/filter toggles (e.g. Map's "close Sprite") when picking close buttons.
            if "sprite" in low:
                continue
            clamped = _clamp_pos(btn["pos"], screen_size)
            if clamped:
                close_candidates.append(clamped)
        if close_candidates:
            # attempt=0 tries deepest close (inner modal first), attempt=1 tries outermost close (window frame).
            return close_candidates[-1] if attempt == 0 else close_candidates[0]
    w, h = screen_size
    fallbacks = (
        (round(w * 0.960), round(h * 0.039)),
        (round(w * 0.940), round(h * 0.104)),
        (round(w * 0.885), round(h * 0.095)),
        (round(w * 0.955), round(h * 0.075)),
    )
    return fallbacks[attempt % len(fallbacks)]


def _pick_safe_panel_button(buttons: list[dict], screen_size: tuple[int, int]) -> Optional[Action]:
    best: Optional[tuple[int, Action]] = None
    for btn in buttons:
        pos = _clamp_pos(btn.get("pos", (-1, -1)), screen_size)
        if not pos:
            continue
        txt = normalized(btn.get("text", ""))
        gname = btn.get("name", "")
        if not txt or any(bad in txt for bad in ("购买", "充值", "元宝", "花费", "重置", "解散", "删除", "取消", "退出", "创建")):
            continue
        for rank, label in enumerate(SAFE_PANEL_BUTTON_LABELS):
            if txt == label or (len(label) >= 3 and label in txt and len(txt) <= len(label) + 4):
                cand = Action("panel_btn", txt or gname, pos[0], pos[1])
                if best is None or rank < best[0]:
                    best = (rank, cand)
                break
    return best[1] if best else None


def _is_guild_quest(quest: dict) -> bool:
    qtext = quest_text(quest)
    return "帮会" in qtext or "帮派" in qtext or "群贤荟聚" in qtext


def _is_long_grind(quest: dict) -> bool:
    if quest.get("completed"):
        return False
    for entry in quest.get("progress") or ():
        match = re.search(r"\d+\s*/\s*(\d+)", str(entry))
        if match and int(match.group(1)) >= 50:
            return True
    return False


def _parse_int(text: str) -> int:
    digits = re.sub(r"\D+", "", str(text or ""))
    return int(digits) if digits else 0


def _side_quest_rank(quest: dict, index: int) -> tuple[int, int, int, int, int, int]:
    cat = quest.get("category", "")
    tlabel = quest.get("type_label", "")
    qtext = quest_text(quest)
    is_comp = 0 if quest.get("completed") else 1
    is_grind = 1 if _is_long_grind(quest) else 0
    is_hidden = 0 if quest.get("visible", True) else 1
    is_branch = 0 if (cat in ("branch", "other_unaccepted") or "支" in tlabel) else 1
    is_dungeon = 1 if (cat == "activity" or any(w in qtext for w in ("通关", "副本", "燕子坞", "珍珑", "老三环", "缥缈", "宗师殿"))) else 0
    return (is_comp, is_grind, is_hidden, is_branch, is_dungeon, index)


def _activity_rank(item: dict, index: int) -> tuple[int, int, int]:
    """Prefer finite solo XP dailies and high-XP solo stages (门派/问剑) first."""
    name = item.get("name", "")
    cnt = str(item.get("count", ""))
    finite = 0 if (re.search(r"\d+\s*/\s*\d+", cnt) or "问剑" in name) else 1
    preferred = 9
    for rank, kw in enumerate(("门派", "问剑", "纳贡", "珍珑", "饭馆", "宗师")):
        if kw in name:
            preferred = rank
            break
    return (finite, preferred, index)


def _scroll_coords_for_quest(
    ui: dict,
    pos: tuple[int, int],
    screen_size: tuple[int, int],
) -> tuple[int, int, int, int]:
    w, h = screen_size
    clip = ui.get("quest_clip")
    if isinstance(clip, (list, tuple)) and len(clip) == 3:
        cx, top_y, bot_y = int(clip[0]), int(clip[1]), int(clip[2])
    else:
        cx, top_y, bot_y = round(w * 0.132), round(h * 0.18), round(h * 0.57)
    cx = min(max(cx, 60), max(60, round(w * 0.25)))
    top_y = max(50, top_y)
    bot_y = min(h - 40, max(top_y + 80, bot_y))
    if pos[1] > bot_y:
        # Target sits below the visible scroll clip box: drag upward.
        y1 = max(top_y + 24, bot_y - 22)
        y2 = min(y1 - 40, top_y + 22)
    else:
        # Target sits above the visible scroll clip box: drag downward.
        y1 = min(bot_y - 24, top_y + 22)
        y2 = max(y1 + 40, bot_y - 22)
    return (cx, max(50, min(h - 20, y1)), cx, max(50, min(h - 20, y2)))


class LevelingPlanner:
    """Memory-driven leveling planner combining telemetry and NGUI/controller state."""

    def __init__(
        self,
        target_level: Optional[int] = None,
        action_limit: int = 120,
        allow_free_upgrades: bool = True,
        quest_cooldown: float = 8.0,
    ):
        self.target_level = target_level
        self.action_limit = action_limit
        self.allow_free_upgrades = allow_free_upgrades
        self.quest_cooldown = quest_cooldown

        self.session_key: Optional[tuple[int, object]] = None
        self.previous: Optional[Action] = None
        self.previous_at: float = 0.0
        self.last_click: float = -1000.0
        self.clicks: deque[float] = deque()
        self.total_clicks: int = 0

        self.last_progress: Optional[float] = None
        self.last_level: Optional[int] = None
        self.last_exp: Optional[int] = None
        self.last_combat_value: Optional[int] = None
        self.last_pos: Optional[tuple[float, float, float]] = None
        self.last_quest_sig: Optional[str] = None
        self.last_quest_click: float = -1000.0
        self.last_interaction_sig: Optional[str] = None

        self.active_panel_key: Optional[str] = None
        self.panel_actions: dict[str, int] = {}
        self.unknown_panel_since: Optional[float] = None
        self.unknown_panel_sig: Optional[str] = None
        self.unknown_close_attempts: int = 0
        self.photo_shuttered: bool = False
        self.pending_quest_id: Optional[int] = None
        self.pending_scroll: Optional[tuple[int, int, int, int]] = None
        self.last_clicked_quest_id: Optional[int] = None
        self.last_clicked_quest_at: float = -1000.0
        self.last_quest_tap_id: Optional[int] = None
        self.quest_repeat_count: int = 0
        self.skipped_quests: dict[int, float] = {}
        self.level_gate_idle_since: Optional[float] = None
        self.guild_applied: bool = False
        self.in_guild_streak: int = 0
        self.guild_quest_ids: set[int] = set()
        self.skipped_activities: dict[int, float] = {}
        self.pending_activity_id: Optional[int] = None
        self.last_started_activity_id: Optional[int] = None
        self.last_started_activity_exp: Optional[int] = None
        self.last_activity_open_at: float = -1000.0

    def _update_progress(self, state: dict, ui: dict, now: float) -> None:
        level = state["level"]
        exp = state.get("experience")
        cv = state.get("combat_value")
        pos = state.get("pos")

        quests = ui.get("main_quests") or []
        sides = ui.get("side_quests") or []
        q0 = quests[0] if quests else None
        qsig = None
        tracked = [item for item in (q0, *sides[:4]) if item]
        if tracked:
            parts = [
                f"{item.get('mis_id')}:{item.get('completed')}:{item.get('visible', True)}:{'|'.join(item.get('progress') or ())}:{'|'.join(item.get('traces') or ())}"
                for item in tracked
            ]
            qsig = ";".join(parts)

        guide = ui.get("guide")
        dlg = ui.get("dialog")
        inter_sig = None
        if guide:
            inter_sig = f"guide:{guide.get('type')}:{guide.get('step')}"
        elif dlg:
            inter_sig = f"dlg:{dlg.get('text', '')[:30]}:{len(dlg.get('opt_buttons') or ())}"

        progressed = (
            self.last_progress is None
            or self.last_level is None
            or level > self.last_level
            or (exp is not None and self.last_exp is not None and exp > self.last_exp)
            or (cv is not None and self.last_combat_value is not None and cv > self.last_combat_value)
            or (qsig is not None and qsig != self.last_quest_sig)
            or (inter_sig is not None and inter_sig != self.last_interaction_sig)
        )
        if pos is not None and self.last_pos is not None:
            dist = sum((a - b) ** 2 for a, b in zip(pos, self.last_pos)) ** 0.5
            if dist >= 1.0:
                progressed = True

        if progressed:
            self.last_progress = now
            self.last_quest_tap_id = None
            self.quest_repeat_count = 0

        if qsig is not None:
            self.last_quest_sig = qsig
        if inter_sig is not None:
            self.last_interaction_sig = inter_sig
        self.last_level = level
        if exp is not None:
            self.last_exp = exp
        if cv is not None:
            self.last_combat_value = cv
        if pos is not None:
            self.last_pos = tuple(pos)

    def _debounce(self, candidate: Optional[Action], reason: str, now: float) -> tuple[Optional[Action], str, bool]:
        if candidate is None:
            self.previous = None
            return None, reason, False
        if now - self.last_click < 1.2:
            return None, "点击冷却中", False
        stable = candidate.same_target(self.previous) and 0.25 <= now - self.previous_at <= 10.0
        self.previous = candidate
        self.previous_at = now
        if not stable:
            return None, f"待二次内存确认：{candidate.text}", False
        return candidate, reason, False

    def _decide_messagebox(self, msg: dict, screen_size: tuple[int, int], now: float) -> tuple[Optional[Action], str, bool]:
        title, text = msg.get("title", ""), msg.get("text", "")
        if _has_dangerous_phrase(title, text) or _has_hard_stop(title, text):
            return None, f"弹窗包含敏感消费/异常信息（{title}: {text[:40]}），已暂停人工确认。", True
        joined = f"{normalized(title)}|{normalized(text)}"
        cancel_pos = msg.get("cancel_pos")
        if cancel_pos and any(p in joined for p in DISMISS_PREFER_CANCEL_PHRASES):
            clamped = _clamp_pos(cancel_pos, screen_size)
            if clamped:
                return self._debounce(Action("messagebox_cancel", msg.get("cancel_text") or "取消", *clamped), f"取消非必要设置弹窗：{text[:24]}", now)
        ok_pos = msg.get("ok_pos")
        if ok_pos:
            clamped = _clamp_pos(ok_pos, screen_size)
            if clamped:
                return self._debounce(Action("messagebox_ok", msg.get("ok_text") or "确定", *clamped), f"确认安全弹窗：{text[:24]}", now)
        dyn_pos = msg.get("dynamic_pos")
        if dyn_pos:
            clamped = _clamp_pos(dyn_pos, screen_size)
            if clamped:
                return self._debounce(Action("messagebox_dyn", msg.get("dynamic_text") or "确认", *clamped), "点击弹窗按钮", now)
        return None, "弹窗存在但无可执行确认按钮", False

    def _decide_dialog(self, dlg: dict, screen_size: tuple[int, int], now: float) -> tuple[Optional[Action], str, bool]:
        if _has_dangerous_phrase(dlg.get("text", "")):
            return None, f"对话含敏感确认（{dlg.get('text', '')[:40]}），已暂停。", True
        for btn in dlg.get("mis_buttons") or []:
            pos = _clamp_pos(btn["pos"], screen_size)
            if pos:
                return self._debounce(Action("dialog_mis", btn.get("text") or "任务对话", *pos), f"点击对话任务：{btn.get('text', '')}", now)
        if dlg.get("enter_copy_pos"):
            pos = _clamp_pos(dlg["enter_copy_pos"], screen_size)
            if pos:
                return self._debounce(Action("dialog_enter_copy", "进入副本", *pos), "进入剧情副本", now)
        for btn in dlg.get("opt_buttons") or []:
            txt = normalized(btn.get("text", ""))
            if any(bad in txt for bad in ("购买", "充值", "元宝", "商店", "退出", "离开", "放弃", "取消")):
                continue
            pos = _clamp_pos(btn["pos"], screen_size)
            if pos:
                return self._debounce(Action("dialog_opt", txt or "选项", *pos), f"选择对话选项：{txt}", now)
        if dlg.get("skip_pos"):
            pos = _clamp_pos(dlg["skip_pos"], screen_size)
            if pos:
                return self._debounce(Action("dialog_skip", "跳过对话", *pos), "跳过对话剧情", now)
        if dlg.get("next_pos"):
            pos = _clamp_pos(dlg["next_pos"], screen_size)
            if pos:
                return self._debounce(Action("dialog_next", "继续", *pos), "推进对话", now)
        if dlg.get("without_btn"):
            w, h = screen_size
            return self._debounce(Action("dialog_continue", "继续对话", round(w * 0.5), round(h * 0.82)), "点击继续无按钮对话", now)
        return None, "NPC 对话展示中", False

    def _decide_generic_panel(
        self,
        panel: dict,
        splash_names: list[str],
        screen_size: tuple[int, int],
        ui: dict,
        now: float,
        immediate_close: bool = False,
    ) -> tuple[Optional[Action], str, bool]:
        pkey = panel.get("name", "unknown_pop")
        self.active_panel_key = pkey
        buttons = panel.get("buttons") or []
        if _has_dangerous_phrase(*(b.get("text", "") for b in buttons)):
            return None, f"弹窗 {pkey} 含敏感选项，已暂停。", True
        if self.allow_free_upgrades and self.panel_actions.get(pkey, 0) < 2:
            safe_btn = _pick_safe_panel_button(buttons, screen_size)
            if safe_btn is not None:
                return self._debounce(safe_btn, f"弹窗 {pkey} 点击：{safe_btn.text}", now)
        if pkey == "Item/Prompt" and not ui.get("pop_mode"):
            return None
        if self.unknown_panel_since is None or pkey != self.unknown_panel_sig:
            self.unknown_panel_since = now
            self.unknown_panel_sig = pkey
        mask_btn = next((b for b in buttons if b.get("name", "").lower() == "mask" and _clamp_pos(b["pos"], screen_size)), None)
        is_splash = pkey in splash_names or (mask_btn is not None and not any("close" in b.get("name", "").lower() for b in buttons))
        if immediate_close or now - self.unknown_panel_since >= 2.0:
            if is_splash and self.unknown_close_attempts < 3:
                spos = tuple(mask_btn["pos"]) if mask_btn else (screen_size[0] // 2, screen_size[1] // 2)
                return self._debounce(Action("dismiss_splash", f"关闭章节过场{pkey}", *spos), f"点击跳过开篇界面 {pkey}", now)
            if self.unknown_close_attempts < 4:
                cpos = _find_close_pos(buttons, screen_size, self.unknown_close_attempts)
                return self._debounce(Action("close_modal", f"关闭{pkey}", *cpos), f"关闭界面 {pkey} 返回主线", now)
            return None, f"连续尝试关闭界面 {pkey} 未果，已暂停检查。", True
        return None, f"观察界面 {pkey}，等待响应", False

    def decide(self, state: Optional[dict], ui: Optional[dict], now: float) -> tuple[Optional[Action], str, bool]:
        if not state or not ui:
            self.previous = None
            return None, "等待主角与 UI 进入游戏世界", False

        key = (state["pid"], state.get("role_guid") or state["actor"])
        if self.session_key is not None and key != self.session_key:
            return None, "游戏进程或角色变化，已暂停。", True
        self.session_key = key

        if state.get("is_dead"):
            return None, "角色已死亡，停止自动升级（不自动付费复活）。", True

        if self.target_level is not None and state["level"] >= self.target_level:
            return None, f"已达到目标等级 {self.target_level}，完成！", True

        while self.clicks and now - self.clicks[0] > 60.0:
            self.clicks.popleft()
        if self.total_clicks >= self.action_limit:
            return None, f"达到单轮操作上限（{self.action_limit}），已安全停止。", True
        if len(self.clicks) >= 25:
            return None, "近 60 秒点击过于频繁，暂停防死循环。", True

        pop_names = (ui.get("open_uis") or {}).get("pop") or []
        if state.get("is_change_scene") or "LoadingUI" in pop_names:
            self.previous = None
            return None, "场景切换加载中，等待完成。", False

        # Only clear guild_applied after 3 consecutive stable non-loading frames report in_guild=True.
        if state.get("in_guild"):
            self.in_guild_streak += 1
            if self.in_guild_streak >= 3:
                self.guild_applied = False
        else:
            self.in_guild_streak = 0

        screen_size = tuple(ui.get("screen_size") or (960, 540))
        self._update_progress(state, ui, now)

        # 1. MessageBox highest priority (e.g. one-click upgrade confirmation)
        if ui.get("message_box"):
            return self._decide_messagebox(ui["message_box"], screen_size, now)

        # 2. Cutscene / StoryPlayer (do not swallow active NPC DialogController choices just because story_mode=True)
        cutscene = ui.get("cutscene")
        story_player = ui.get("story_player")
        dlg = ui.get("dialog")
        if cutscene and cutscene.get("skip_pos"):
            pos = _clamp_pos(cutscene["skip_pos"], screen_size)
            if pos:
                return self._debounce(Action("skip_story", "跳过剧情", *pos), "跳过过场剧情", now)
        if state.get("in_cutscene") or cutscene or story_player:
            if dlg and dlg.get("skip_pos"):
                pos = _clamp_pos(dlg["skip_pos"], screen_size)
                if pos:
                    return self._debounce(Action("skip_story", "跳过对话", *pos), "跳过剧情对话", now)
            if story_player or (dlg and dlg.get("without_btn")):
                w, h = screen_size
                return self._debounce(Action("story_continue", "继续剧情", round(w * 0.5), round(h * 0.82)), "推进剧情对话", now)
            if state.get("in_cutscene") or cutscene:
                return None, "剧情播放中，等待跳过或结束", False

        # 3. Active tutorial guide (NewGuideLogic)
        guide = ui.get("guide")
        if guide:
            if _has_dangerous_phrase(guide.get("left_text", ""), guide.get("right_text", "")):
                return None, "新手引导含敏感消费提示，已暂停。", True
            if guide.get("target_pos"):
                pos = _clamp_pos(guide["target_pos"], screen_size)
                if pos:
                    return self._debounce(Action("guide_target", f"引导Step{guide.get('step')}", *pos), "点击新手引导高亮目标", now)
            if guide.get("click_everywhere"):
                w, h = screen_size
                return self._debounce(Action("guide_continue", "继续引导", round(w * 0.5), round(h * 0.72)), "点击空白处继续引导", now)

        # 4. NPC / Quest Dialog
        if dlg:
            return self._decide_dialog(dlg, screen_size, now)

        # 4b. TakePhoto minigame & BigPhotoShare preview (appears under story/story_msg groups)
        big_photo = ui.get("big_photo_share")
        if big_photo:
            self.photo_shuttered = True
            if big_photo.get("close_pos"):
                pos = _clamp_pos(big_photo["close_pos"], screen_size)
                if pos:
                    return self._debounce(Action("photo_share_close", "关闭拍照预览", *pos), "关闭拍照分享预览", now)
            return None, "拍照预览加载中", False

        take_photo = ui.get("take_photo")
        if take_photo:
            if not self.photo_shuttered and take_photo.get("shutter_pos"):
                pos = _clamp_pos(take_photo["shutter_pos"], screen_size)
                if pos:
                    return self._debounce(Action("photo_shutter", "拍照", *pos), "点击相机快门完成拍照", now)
            if take_photo.get("close_pos"):
                pos = _clamp_pos(take_photo["close_pos"], screen_size)
                if pos:
                    return self._debounce(Action("photo_close", "退出拍照", *pos), "拍照完成，关闭相机返回主线", now)
            return None, "拍照界面加载中", False
        self.photo_shuttered = False

        # 4c. Interactive story minigames (e.g. OpenXueLiaoShangUI 持续点击疗伤)
        for sp in ui.get("story_panels") or []:
            sp_buttons = sp.get("buttons") or []
            if _has_dangerous_phrase(*(b.get("text", "") for b in sp_buttons)):
                return None, f"剧情交互界面 {sp.get('name', '')} 含敏感选项，已暂停。", True
            for btn in sp_buttons:
                gname = btn.get("name", "").lower()
                txt = normalized(btn.get("text", ""))
                if any(bad in txt for bad in ("购买", "充值", "元宝", "花费")):
                    continue
                if "clickbtn" in gname or (txt and txt in ("疗伤", "点击", "运转", "注力")):
                    pos = _clamp_pos(btn.get("pos", (-1, -1)), screen_size)
                    if pos:
                        label = txt or btn.get("name") or "剧情交互"
                        return self._debounce(Action("story_mash", label, *pos), f"连续点击剧情交互：{label}", now)

        if ui.get("story_mode"):
            return None, "剧情界面切换中，等待控件就绪", False

        # 5. Blocked monetized PopUI -> close immediately (rotate fallback coords if needed)
        pop_names = (ui.get("open_uis") or {}).get("pop") or []
        for pname in pop_names:
            if any(tok in pname for tok in BLOCKED_UI_TOKENS):
                if self.unknown_panel_sig != pname:
                    self.unknown_panel_sig = pname
                    self.unknown_close_attempts = 0
                if self.unknown_close_attempts >= 5:
                    return None, f"连续尝试关闭消费界面 {pname} 失败，已暂停检查。", True
                buttons = next((p.get("buttons", []) for p in ui.get("pop_panels", []) if p.get("name") == pname), [])
                cpos = _find_close_pos(buttons, screen_size, self.unknown_close_attempts)
                return self._debounce(Action("close_blocked", f"关闭{pname}", *cpos), f"关闭非目标消费界面 {pname}", now)

        # 5b. Foreground float overlays (e.g. JiangHuYingXiongBang_Sweep covering TowerWindow)
        float_names = set((ui.get("open_uis") or {}).get("float") or ())
        float_panels = [p for p in (ui.get("pop_panels") or []) if p.get("name") in float_names and p.get("buttons")]
        if float_panels:
            handled = self._decide_generic_panel(float_panels[0], [], screen_size, ui, now, immediate_close=True)
            if handled is not None:
                return handled

        # 6. SkillSystem/SkillRoot progression
        skill = ui.get("skill_panel")
        if skill is not None:
            self.active_panel_key = "SkillRoot"
            if (
                self.allow_free_upgrades
                and skill.get("can_level_up")
                and skill.get("upgrade_pos")
                and self.panel_actions.get("SkillRoot", 0) < 3
            ):
                pos = _clamp_pos(skill["upgrade_pos"], screen_size)
                if pos:
                    return self._debounce(Action("skill_upgrade", "武学一键升级", *pos), "武学界面点击一键升级", now)
            w, h = screen_size
            return self._debounce(Action("close_panel", "关闭武学", round(w * 0.960), round(h * 0.039)), "武学处理完毕，关闭返回主线", now)

        # 7. XiuXinRoot (心境) progression
        xx = ui.get("xiuxin_panel")
        if xx is not None:
            self.active_panel_key = "XiuXinRoot"
            if self.allow_free_upgrades and xx.get("can_break") and xx.get("break_pos") and self.panel_actions.get("XiuXinRoot", 0) < 2:
                pos = _clamp_pos(xx["break_pos"], screen_size)
                if pos:
                    return self._debounce(Action("xinjing_break", "心境突破", *pos), "尝试心境突破", now)
            w, h = screen_size
            return self._debounce(Action("close_panel", "关闭心境", round(w * 0.960), round(h * 0.039)), "关闭心境界面返回主界面", now)

        # 7b. Guild/Guild application (apply once; if not yet in guild afterwards, skip guild quest)
        gp = ui.get("guild_panel")
        if gp is not None:
            self.active_panel_key = "Guild/Guild"
            if not state.get("in_guild") and not self.guild_applied:
                pos = _clamp_pos(gp.get("quick_join_pos") or gp.get("join_pos") or (-1, -1), screen_size)
                if pos:
                    return self._debounce(Action("guild_apply", "一键申请", *pos), "尝试一键申请加入帮会", now)
            buttons = next((p.get("buttons", []) for p in ui.get("pop_panels", []) if p.get("name") == "Guild/Guild"), [])
            cpos = _find_close_pos(buttons, screen_size, self.unknown_close_attempts)
            return self._debounce(Action("close_modal", "关闭Guild/Guild", *cpos), "关闭帮会界面返回主线", now)

        # 7c. ActivityGeneralWindow detail popup (closes team/unstarted items, clicks Go on solo dailies)
        act_detail = ui.get("activity_detail")
        if act_detail is not None:
            aid = act_detail.get("activity_id")
            name = act_detail.get("name") or "活动"
            form = act_detail.get("form") or ""
            go_text = act_detail.get("go_text") or ""
            self.active_panel_key = f"activity_detail:{aid}"
            if _has_dangerous_phrase(name, go_text):
                return None, f"活动详情 {name} 含敏感提示，已暂停。", True
            unusable = (
                ("组队" in form and "单人" not in form)
                or not act_detail.get("go_pos")
                or any(w in go_text for w in ("尚未开启", "已结束", "已满", "不足", "暂未开启"))
                or (not state.get("in_guild") and ("帮" in name or "帮会" in form or "纳贡" in name))
                or (aid is not None and self.skipped_activities.get(aid, 0.0) > now)
                or self.panel_actions.get(self.active_panel_key, 0) >= 1
            )
            if not unusable and self.allow_free_upgrades:
                gpos = _clamp_pos(act_detail["go_pos"], screen_size)
                if gpos:
                    self.pending_activity_id = aid
                    return self._debounce(Action("activity_go", f"{name}-{go_text or '前往活动'}", *gpos), f"参加单人日常活动：{name}", now)
            cpos = _clamp_pos(act_detail.get("close_pos") or (-1, -1), screen_size) or (
                round(screen_size[0] * 0.811), round(screen_size[1] * 0.169),
            )
            self.pending_activity_id = aid
            return self._debounce(Action("close_activity_detail", f"关闭活动详情:{name}", *cpos), f"跳过当前不可参与活动：{name}", now)

        # 7d. ActivityHuoDongWindow solo activity picker
        act_win = ui.get("activity_window")
        if act_win is not None:
            self.active_panel_key = "activity_frame"
            not_in_guild = not state.get("in_guild", False)
            cands = []
            for idx, item in enumerate(act_win.get("items") or []):
                aid = item.get("activity_id")
                name = item.get("name") or ""
                cnt = str(item.get("count", ""))
                if item.get("finished") or item.get("closed") or item.get("team"):
                    continue
                if aid is not None and self.skipped_activities.get(aid, 0.0) > now:
                    continue
                if not_in_guild and ("[帮]" in name or "帮会" in name or "纳贡" in name):
                    continue
                if any(bad in name for bad in ("购买", "充值", "元宝", "华山论剑", "宝石盛宴", "宵小")):
                    continue
                m = re.search(r"(\d+)\s*/\s*(\d+)", cnt)
                if m and (int(m.group(2)) == 0 or int(m.group(1)) >= int(m.group(2))):
                    continue
                pos = _clamp_pos(item.get("pos") or (-1, -1), screen_size)
                if pos:
                    cands.append((_activity_rank(item, idx), item, pos))
            has_preferred_solo = any(rank[1] <= 3 for rank, _, _ in cands)
            if (
                self.allow_free_upgrades
                and not has_preferred_solo
                and act_win.get("solo_tab_pos")
                and self.panel_actions.get("activity_solo_tab", 0) < 1
            ):
                spos = _clamp_pos(act_win["solo_tab_pos"], screen_size)
                if spos:
                    return self._debounce(Action("activity_solo_tab", "切换活动单人页签", *spos), "切换到单人活动页签查找可做日常", now)
            if self.allow_free_upgrades and cands and self.panel_actions.get("activity_frame", 0) < 6:
                cands.sort(key=lambda entry: entry[0])
                _, best_item, pos = cands[0]
                self.pending_activity_id = best_item.get("activity_id")
                return self._debounce(
                    Action("activity_pick", f"查看活动:{best_item.get('name', '')}", *pos),
                    f"选择单人日常活动：{best_item.get('name', '')}",
                    now,
                )
            cpos = _clamp_pos(act_win.get("close_pos") or (-1, -1), screen_size) or (
                round(screen_size[0] * 0.958), round(screen_size[1] * 0.039),
            )
            return self._debounce(Action("close_activity_window", "关闭活动列表", *cpos), "关闭活动列表返回主线", now)

        # 7e. JiangHuYingXiongBang_Root (问剑侠义坊 PVE 爬塔领经验 / 扫荡)
        tower = ui.get("tower_panel")
        if tower is not None:
            self.active_panel_key = "JiangHuYingXiongBang"
            if not tower.get("left_show") and tower.get("left_tab_pos") and self.panel_actions.get("tower_left_tab", 0) < 1:
                tpos = _clamp_pos(tower["left_tab_pos"], screen_size)
                if tpos:
                    return self._debounce(Action("tower_left_tab", "切换前往侠义坊", *tpos), "切换到侠义坊挑战领取经验", now)
            if self.allow_free_upgrades and tower.get("left_show"):
                if tower.get("sweep_ready") and tower.get("sweep_pos") and self.panel_actions.get("tower_sweep", 0) < 1:
                    spos = _clamp_pos(tower["sweep_pos"], screen_size)
                    if spos:
                        return self._debounce(Action("tower_sweep", "侠义坊扫荡", *spos), "点击侠义坊免费扫荡领取经验", now)
                challenges = tower.get("challenges") or []
                rec_cp = _parse_int(tower.get("recommend_combat"))
                my_cp = _parse_int(tower.get("my_combat")) or int(state.get("combat_value") or 0)
                can_beat = not (rec_cp > 0 and my_cp > 0 and rec_cp > my_cp * 1.15)
                if can_beat and challenges and self.panel_actions.get("JiangHuYingXiongBang", 0) < 3:
                    ch = challenges[0]
                    cpos = _clamp_pos(ch.get("pos") or (-1, -1), screen_size)
                    if cpos:
                        floor = ch.get("floor", "")
                        return self._debounce(Action("tower_challenge", f"侠义坊第{floor}层挑战", *cpos), f"挑战侠义坊第{floor}层获取经验", now)
            cpos = _clamp_pos(tower.get("close_pos") or (-1, -1), screen_size) or (
                round(screen_size[0] * 0.958), round(screen_size[1] * 0.037),
            )
            return self._debounce(Action("close_panel", "关闭问剑江湖", *cpos), "关闭问剑江湖返回主线", now)

        # 8. Other PopUI / TipUI / Splash / Item/Prompt panels discovered from memory
        splash_names = [n for n in pop_names if "ShenShiZhiMi" in n or n.endswith("_Open")]
        pop_panels = [p for p in (ui.get("pop_panels") or []) if p.get("buttons") or ui.get("pop_mode") or p.get("name") in splash_names]
        if pop_panels or ui.get("pop_mode") or splash_names:
            p0 = pop_panels[0] if pop_panels else {"name": (splash_names[0] if splash_names else (pop_names[0] if pop_names else "unknown_pop")), "buttons": []}
            handled = self._decide_generic_panel(p0, splash_names, screen_size, ui, now)
            if handled is not None:
                return handled

        # Back on HUD: reset panel state
        self.active_panel_key = None
        self.panel_actions.clear()
        self.unknown_panel_since = None
        self.unknown_close_attempts = 0

        # 9. HUD Quest tracker (Main quest -> Side quests when level-gated)
        quests = ui.get("main_quests") or []
        sides = ui.get("side_quests") or []
        main_q = quests[0] if quests else None
        main_gated = bool(main_q and is_level_gated_quest(main_q))

        if state.get("in_combat") and now - self.last_quest_click < 60.0:
            return None, "自动战斗中，等待任务推进", False
        if state.get("is_auto_search") and now - self.last_quest_click < self.quest_cooldown * 1.8:
            return None, "自动寻路中，等待任务推进", False

        if main_q and not main_gated:
            self.level_gate_idle_since = None
            if now - self.last_quest_click < self.quest_cooldown:
                return None, "等待主线任务响应", False
            if main_q.get("pos"):
                pos = _clamp_pos(main_q["pos"], screen_size)
                if pos:
                    self.pending_quest_id = main_q.get("mis_id")
                    if not main_q.get("visible", True):
                        x1, y1, x2, y2 = _scroll_coords_for_quest(ui, pos, screen_size)
                        self.pending_scroll = (x1, y1, x2, y2)
                        return self._debounce(
                            Action("scroll_quests", f"滑动查看主线：{main_q.get('name') or '主线'}", x1, y1),
                            f"滑动任务栏查看主线：{main_q.get('name', '')}",
                            now,
                        )
                    self.pending_scroll = None
                    return self._debounce(Action("main_quest", main_q.get("name") or "主线", *pos), f"点击主线任务：{main_q.get('name', '')}", now)

        runnable_sides: list[tuple[tuple[int, int, int, int, int, int], dict, tuple[int, int]]] = []
        not_in_guild = not state.get("in_guild", False)
        for idx, sq in enumerate(sides):
            mid = sq.get("mis_id")
            if mid is not None and self.skipped_quests.get(mid, 0.0) > now:
                continue
            if self.guild_applied and not_in_guild and (_is_guild_quest(sq) or (mid is not None and mid in self.guild_quest_ids)):
                continue
            pos = _clamp_pos(sq["pos"], screen_size) if sq.get("pos") else None
            if pos and not is_level_gated_quest(sq):
                runnable_sides.append((_side_quest_rank(sq, idx), sq, pos))
        if runnable_sides:
            self.level_gate_idle_since = None
            runnable_sides.sort(key=lambda item: item[0])
            top_rank, top_sq, top_pos = runnable_sides[0]
            # When main is level-gated and only long grinds (>=50 kills) remain, check daily solo activities first.
            if (
                main_gated
                and top_rank[0] > 0
                and top_rank[1] > 0
                and self.allow_free_upgrades
                and ui.get("activity_btn_pos")
                and now - self.last_activity_open_at >= 90.0
            ):
                apos = _clamp_pos(ui["activity_btn_pos"], screen_size)
                if apos:
                    return self._debounce(Action("open_activity", "打开活动日常", *apos), "主线卡等级，前往活动参与单人日常升级", now)
            if now - self.last_quest_click < self.quest_cooldown:
                return None, "等待支线任务响应" if main_gated else "等待任务响应", False
            mid = top_sq.get("mis_id")
            self.pending_quest_id = mid
            if mid is not None and _is_guild_quest(top_sq):
                self.guild_quest_ids.add(mid)
            sq_name = top_sq.get("name") or "支线"
            if not top_sq.get("visible", True):
                x1, y1, x2, y2 = _scroll_coords_for_quest(ui, top_pos, screen_size)
                self.pending_scroll = (x1, y1, x2, y2)
                return self._debounce(Action("scroll_quests", f"滑动查看支线：{sq_name}", x1, y1), f"滑动任务栏查看支线：{sq_name}", now)
            self.pending_scroll = None
            prefix = "主线卡等级，优先执行支线任务：" if main_gated else "点击支线任务："
            return self._debounce(Action("side_quest", sq_name, *top_pos), f"{prefix}{sq_name}", now)

        if main_gated:
            if (
                self.allow_free_upgrades
                and ui.get("activity_btn_pos")
                and now - self.last_activity_open_at >= 90.0
            ):
                apos = _clamp_pos(ui["activity_btn_pos"], screen_size)
                if apos:
                    self.level_gate_idle_since = None
                    return self._debounce(Action("open_activity", "打开活动日常", *apos), "主线卡等级，前往活动参与单人日常升级", now)
            if self.level_gate_idle_since is None:
                self.level_gate_idle_since = now
            if now - self.level_gate_idle_since >= 4.0 and now - self.last_click >= 5.0:
                qtext = quest_text(main_q)
                return None, f"主线卡等级（{qtext[:40]}），且当前无可执行支线任务，已暂停。", True
            return None, "主线卡等级，确认支线任务与界面状态中", False

        self.level_gate_idle_since = None
        return None, "未检测到主线或交互目标，等待场景变化", False

    def committed(self, action: Action, now: float) -> None:
        self.last_click = now
        self.clicks.append(now)
        self.total_clicks += 1
        self.previous = None
        if action.kind in {"main_quest", "side_quest", "scroll_quests"}:
            qid = self.pending_quest_id
            if action.kind == "scroll_quests":
                self.last_quest_click = now - max(0.0, self.quest_cooldown - 1.2)
            else:
                self.last_quest_click = now
            self.last_clicked_quest_id = qid
            self.last_clicked_quest_at = now
            if qid is not None and qid == self.last_quest_tap_id:
                self.quest_repeat_count += 1
            else:
                self.last_quest_tap_id = qid
                self.quest_repeat_count = 1 if qid is not None else 0
            if qid is not None and self.quest_repeat_count >= 3:
                self.skipped_quests[qid] = now + 120.0
                self.quest_repeat_count = 0
                self.last_quest_tap_id = None
            self.pending_quest_id = None
            self.pending_scroll = None
        elif action.kind == "guild_apply":
            self.guild_applied = True
        elif action.kind == "photo_shutter":
            self.photo_shuttered = True
        elif action.kind == "activity_solo_tab":
            self.panel_actions["activity_solo_tab"] = self.panel_actions.get("activity_solo_tab", 0) + 1
        elif action.kind in {"tower_left_tab", "tower_sweep"}:
            self.panel_actions[action.kind] = self.panel_actions.get(action.kind, 0) + 1
        elif action.kind in {"skill_upgrade", "xinjing_break", "panel_btn", "activity_go", "activity_pick", "tower_challenge"} and self.active_panel_key:
            self.panel_actions[self.active_panel_key] = self.panel_actions.get(self.active_panel_key, 0) + 1
            if action.kind == "activity_go" and self.pending_activity_id is not None:
                self.last_quest_click = now - max(0.0, self.quest_cooldown - 2.0)
                self.last_started_activity_id = self.pending_activity_id
                self.last_started_activity_exp = self.last_exp
                # Cooldown non-tower dailies right after launch; Tower stays eligible while winning floors.
                if "问剑" not in action.text:
                    self.skipped_activities[self.pending_activity_id] = now + 180.0
                self.last_activity_open_at = now - 65.0
                self.pending_activity_id = None
            elif action.kind == "activity_pick":
                self.pending_activity_id = None
            elif action.kind == "tower_challenge":
                # Suppress HUD quest/activity clicks long enough for tower duel start & auto-battle.
                self.last_quest_click = now + 18.0
                self.last_activity_open_at = now - 70.0
        elif action.kind in {"dialog_enter_copy", "dialog_opt"} and ("挑战" in action.text or action.kind == "dialog_enter_copy"):
            self.last_quest_click = now + 18.0
        elif action.kind == "open_activity":
            self.last_activity_open_at = now
        elif action.kind in {"close_activity_detail", "close_activity_window"}:
            if action.kind == "close_activity_detail" and self.pending_activity_id is not None:
                self.skipped_activities[self.pending_activity_id] = now + 300.0
                self.pending_activity_id = None
            if action.kind == "close_activity_window":
                self.last_activity_open_at = now
            if (
                self.last_clicked_quest_id is not None
                and now - self.last_clicked_quest_at <= 120.0
            ):
                self.skipped_quests[self.last_clicked_quest_id] = now + 300.0
                self.last_clicked_quest_id = None
        elif action.kind in {"close_modal", "close_blocked", "dismiss_splash", "close_panel"}:
            if action.kind != "close_panel":
                self.unknown_close_attempts += 1
                self.unknown_panel_since = now
            if self.active_panel_key == "Guild/Guild":
                self.guild_applied = True
            if (
                self.last_started_activity_id is not None
                and (self.last_started_activity_exp is None or (self.last_exp or 0) <= self.last_started_activity_exp)
                and self.active_panel_key in {"JiangHuYingXiongBang", "activity_frame"}
            ):
                self.skipped_activities[self.last_started_activity_id] = now + 240.0
                self.last_started_activity_id = None
            if (
                self.last_clicked_quest_id is not None
                and now - self.last_clicked_quest_at <= 120.0
                and self.active_panel_key
            ):
                self.skipped_quests[self.last_clicked_quest_id] = now + 120.0
                self.last_clicked_quest_id = None
