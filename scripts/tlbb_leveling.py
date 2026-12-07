#!/usr/bin/env python3
"""Memory-driven TLBB2 character leveling driver (no screenshots, no OCR).

Reads live game UI/controller state and character telemetry purely from
/proc/<pid>/mem via CharacterReader + UIMemoryReader, then executes bounded
ADB `input tap` actions.

Usage:
    PYTHONPYCACHEPREFIX=temp/pycache TMPDIR=temp .venv/bin/python -m scripts.tlbb_leveling --diagnose
    PYTHONPYCACHEPREFIX=temp/pycache TMPDIR=temp .venv/bin/python -m scripts.tlbb_leveling --target-level 22 --apply
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import signal
import struct
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from scripts.auto_tlbb import device_lock, focused_package
from scripts.read_tlbb_character import Adb, CharacterReader, DEFAULT_PROFILE, ReaderError, find_adb
from scripts.tlbb_level_rules import LevelingPlanner
from scripts.tlbb_ui_memory import UIMemoryReader, query_display_size


def _load_applied_guids(state_file: Optional[Path]) -> set[str]:
    if state_file is None or not state_file.exists():
        return set()
    try:
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        return {str(g) for g in saved.get("guild_applied_guids", [])}
    except (OSError, ValueError, TypeError):
        return set()


def diagnose_live(args: argparse.Namespace) -> int:
    profile = json.loads(args.profile.read_text(encoding="utf-8"))
    adb = Adb(find_adb(args.adb), args.serial)
    screen_size = query_display_size(adb)
    reader = CharacterReader(adb, profile)
    ui_reader = UIMemoryReader(profile, screen_size)
    try:
        opened = reader.open_memory()
        if opened is None:
            print(json.dumps({"status": "not_running"}, ensure_ascii=False))
            return 1
        _, base, mem = opened
        state = reader.automation_state()
        ui = ui_reader.read_ui_snapshot(mem, base)
        planner = LevelingPlanner(target_level=args.target_level or 999, allow_free_upgrades=not args.no_free_upgrades)
        applied_guids = _load_applied_guids(args.trace_dir / "state.json" if args.trace_dir is not None else None)
        if state and state.get("role_guid") and str(state["role_guid"]) in applied_guids and not state.get("in_guild"):
            planner.guild_applied = True
        planner.decide(state, ui, 0.0)
        action, message, stop = planner.decide(state, ui, 1.0)
        report = {
            "state": state,
            "ui": ui,
            "decision": {
                "action": action.__dict__ if action else None,
                "message": message,
                "stop": stop,
            },
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    finally:
        reader.close()


def run_leveling(args: argparse.Namespace, emit) -> int:
    profile = json.loads(args.profile.read_text(encoding="utf-8"))
    trace_dir = args.trace_dir
    trace_log = None
    if trace_dir is not None:
        trace_dir.mkdir(parents=True, exist_ok=True)
        trace_log = trace_dir / "run.jsonl"

    def emit_both(kind: str, message: str, **data) -> None:
        payload = emit(kind, message, **data)
        if trace_log is not None:
            with trace_log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")

    adb = Adb(find_adb(args.adb), args.serial)
    screen_size = query_display_size(adb)

    with device_lock(adb.serial, args.apply):
        reader = CharacterReader(adb, profile)
        ui_reader = UIMemoryReader(profile, screen_size)
        planner = LevelingPlanner(
            target_level=args.target_level,
            action_limit=args.action_limit,
            allow_free_upgrades=not args.no_free_upgrades,
        )
        state_file = trace_dir / "state.json" if trace_dir is not None else None
        applied_guids = _load_applied_guids(state_file)
        seeded_role_guid: str | None = None
        last_saved_applied: bool | None = None

        def sync_guild_applied() -> None:
            nonlocal last_saved_applied
            if state_file is None or not seeded_role_guid or planner.guild_applied == last_saved_applied:
                return
            if planner.guild_applied:
                applied_guids.add(seeded_role_guid)
            else:
                applied_guids.discard(seeded_role_guid)
            last_saved_applied = planner.guild_applied
            state_file.write_text(json.dumps({"guild_applied_guids": sorted(applied_guids)}, ensure_ascii=False), encoding="utf-8")

        start = time.monotonic()
        last_status = None
        last_telemetry = None
        consecutive_errors = 0

        try:
            emit_both(
                "started",
                f"已启动纯内存智能升级驱动（目标 {args.target_level} 级，屏幕 {screen_size[0]}x{screen_size[1]}）；"
                + ("会实际点击。" if args.apply else "观察模式，不点击。"),
            )
            while time.monotonic() - start < args.max_seconds:
                tick = time.monotonic()
                try:
                    focus = focused_package(adb.text("dumpsys window | grep mCurrentFocus"), profile["package"])
                    if not focus:
                        planner.previous = None
                        msg = "游戏不在前台，暂停点击。"
                        if msg != last_status:
                            emit_both("waiting", msg)
                            last_status = msg
                        time.sleep(args.interval)
                        continue
                    opened = reader.open_memory()
                    if opened is None:
                        time.sleep(args.interval)
                        continue
                    _, base, mem = opened
                    state = reader.automation_state()
                    ui = ui_reader.read_ui_snapshot(mem, base, include_base=False) if state else None
                    consecutive_errors = 0
                except (ReaderError, OSError) as exc:
                    consecutive_errors += 1
                    reader.close()
                    ui_reader._window_cache.clear()
                    ui_reader._static_cache.clear()
                    if consecutive_errors >= 5:
                        raise
                    emit_both("retrying", f"只读内存瞬态重连（{consecutive_errors}/4）：{exc}")
                    time.sleep(args.interval)
                    continue

                now = time.monotonic()
                if state and state.get("role_guid"):
                    rguid = str(state["role_guid"])
                    if seeded_role_guid != rguid:
                        seeded_role_guid = rguid
                        if rguid in applied_guids and not state.get("in_guild"):
                            planner.guild_applied = True
                        last_saved_applied = planner.guild_applied
                action, message, stop = planner.decide(state, ui, now)
                sync_guild_applied()

                if state:
                    telemetry = (state["level"], state.get("experience"), state.get("combat_value"))
                    if telemetry != last_telemetry:
                        emit_both(
                            "progress",
                            f"Lv.{state['level']} | exp={state.get('experience')} | 战力={state.get('combat_value')} | combat={state.get('in_combat')} | auto={state.get('is_auto_search')}",
                            level=state["level"],
                            experience=state.get("experience"),
                            combat_value=state.get("combat_value"),
                        )
                        last_telemetry = telemetry

                if state and state["level"] >= args.target_level:
                    emit_both("completed", f"已达到目标等级 {args.target_level}，停止。", level=state["level"])
                    return 0

                if stop:
                    emit_both(
                        "paused",
                        message,
                        level=state.get("level") if state else None,
                        open_uis=ui.get("open_uis") if ui else None,
                        main_quests=ui.get("main_quests") if ui else None,
                        message_box=ui.get("message_box") if ui else None,
                        pop_panels=ui.get("pop_panels") if ui else None,
                    )
                    return 2

                if message != last_status:
                    emit_both("observing", message, level=state.get("level") if state else None)
                    last_status = message

                if action:
                    if time.monotonic() - start >= args.max_seconds:
                        emit_both("stopped", "运行期限已到，取消待执行点击。")
                        return 0
                    if args.apply:
                        try:
                            fresh = reader.automation_state()
                            still_focused = focused_package(adb.text("dumpsys window | grep mCurrentFocus"), profile["package"])
                        except (ReaderError, OSError) as exc:
                            consecutive_errors += 1
                            reader.close()
                            ui_reader._window_cache.clear()
                            ui_reader._static_cache.clear()
                            if consecutive_errors >= 5:
                                raise
                            emit_both("retrying", f"点击前重连只读状态（{consecutive_errors}/4）：{exc}")
                            time.sleep(args.interval)
                            continue
                        if (
                            not fresh or not state or not still_focused
                            or (fresh["pid"], fresh["actor"]) != (state["pid"], state["actor"])
                            or fresh["is_dead"]
                        ):
                            planner.previous = None
                            emit_both("retrying", "点击前状态改变，取消本次点击。")
                            time.sleep(args.interval)
                            continue
                        if fresh["level"] >= args.target_level:
                            emit_both("completed", "已达到目标等级，取消待执行点击。", level=fresh["level"])
                            return 0
                        if action.kind == "skip_story" and not (fresh["in_cutscene"] or (ui and ui.get("story_mode"))):
                            planner.previous = None
                            time.sleep(args.interval)
                            continue
                        if action.kind in {"main_quest", "side_quest"} and fresh["in_cutscene"]:
                            planner.previous = None
                            time.sleep(args.interval)
                            continue
                        if action.kind == "scroll_quests":
                            x1, y1, x2, y2 = planner.pending_scroll or (
                                action.x, action.y, action.x, max(120, action.y - 120),
                            )
                            adb.text(f"input swipe {x1} {y1} {x2} {y2} 280")
                        elif action.kind == "story_mash":
                            adb.text(
                                f"i=0; while [ $i -lt 8 ]; do input tap {action.x} {action.y}; i=$((i+1)); done"
                            )
                        else:
                            adb.text(f"input tap {action.x} {action.y}")
                        if action.kind in {"panel_btn", "guild_apply", "dismiss_splash"}:
                            ui_reader._window_cache.clear()
                        elif action.kind in {"close_panel", "close_modal", "close_blocked"}:
                            top_pop = (ui.get("pop_panels") or [{}])[0]
                            ptr_hex = top_pop.get("ptr")
                            if ptr_hex:
                                ui_reader._window_cache.pop(int(ptr_hex, 16), None)
                        planner.committed(action, time.monotonic())
                        sync_guild_applied()
                    emit_both(
                        "action" if args.apply else "dry_run",
                        "已点击：" + action.text if args.apply else "将点击（观察模式）：" + action.text,
                        action=action.__dict__,
                        level=state["level"],
                        experience=state.get("experience"),
                    )

                if planner.last_progress is not None and now - planner.last_progress > args.idle_seconds:
                    emit_both(
                        "paused",
                        f"超过 {args.idle_seconds}s 未检测到等级/经验/位置/任务进展，已暂停。",
                        level=state.get("level") if state else None,
                        open_uis=ui.get("open_uis") if ui else None,
                        main_quests=ui.get("main_quests") if ui else None,
                    )
                    return 2

                time.sleep(max(0.0, args.interval - (time.monotonic() - tick)))

            emit_both("stopped", "达到最长运行时间，已停止。", level=state.get("level") if state else None)
            return 0
        finally:
            reader.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-level", type=int)
    parser.add_argument("--max-seconds", type=int, default=600)
    parser.add_argument("--idle-seconds", type=int, default=90)
    parser.add_argument("--action-limit", type=int, default=120)
    parser.add_argument("--interval", type=float, default=0.8)
    parser.add_argument("--apply", action="store_true", help="允许实际 input tap；不提供时仅观察")
    parser.add_argument("--no-free-upgrades", action="store_true", help="禁止自动处理武学/心境等界面")
    parser.add_argument("--serial")
    parser.add_argument("--adb")
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    parser.add_argument("--trace-dir", type=Path, default=ROOT / "temp" / "tlbb-leveling")
    parser.add_argument("--diagnose", action="store_true", help="读取当前实时内存 UI 状态并输出决策结果（不截图）")
    args = parser.parse_args(argv)

    if args.diagnose:
        return diagnose_live(args)

    if args.target_level is None or not 1 <= args.target_level <= 10000:
        parser.error("驱动升级模式必须显式指定 --target-level (1..10000)")
    if (
        not 1 <= args.max_seconds <= 7200
        or not 10 <= args.idle_seconds <= 600
        or not 1 <= args.action_limit <= 500
        or not 0.4 <= args.interval <= 10.0
    ):
        parser.error("时间、频率或操作次数超出安全范围")

    def emit(kind: str, message: str, **data):
        payload = dict(timestamp=datetime.now(timezone.utc).isoformat(), kind=kind, message=message, **data)
        print(json.dumps(payload, ensure_ascii=False), flush=True)
        return payload

    def stop_signal(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop_signal)
    try:
        return run_leveling(args, emit)
    except KeyboardInterrupt:
        emit("stopped", "已由用户停止。")
        return 0
    except (ReaderError, OSError, ValueError, KeyError, struct.error) as exc:
        emit("error", str(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
