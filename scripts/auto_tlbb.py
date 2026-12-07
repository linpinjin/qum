#!/usr/bin/env python3
"""Bounded TLBB2 screen automation: story skip or main-quest progression.

Dry-run by default. --apply enables real ADB input taps. No packet forging,
process writes, game-function invocation, purchases or currency spending.
"""
from __future__ import annotations

import argparse
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unicodedata

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))
from scripts.read_tlbb_character import Adb, CharacterReader, DEFAULT_PROFILE, ReaderError, find_adb

OCR_DEFAULT = ROOT / "tools/apple-vision-ocr/vision-ocr"


def normalized(text):
    text = unicodedata.normalize("NFKC", text)
    for a, b in [("跳過", "跳过"), ("劇情", "剧情"), ("動畫", "动画"), ("對話", "对话"),
                 ("確定", "确定"), ("確認", "确认"), ("自動", "自动"), ("繼續", "继续")]:
        text = text.replace(a, b)
    return re.sub(r"[\s\W_]+", "", text, flags=re.UNICODE)


def focused_package(text, package):
    return any("mCurrentFocus=" in line and package + "/" in line for line in text.splitlines())


@dataclass(frozen=True)
class TextBox:
    text: str
    confidence: float
    x: float
    y: float
    width: float
    height: float
    source: str = ""

    @property
    def center(self):
        return self.x + self.width / 2, self.y + self.height / 2


@dataclass(frozen=True)
class Frame:
    width: int
    height: int
    items: tuple

    @classmethod
    def parse(cls, data):
        width, height = data["width"], data["height"]
        if type(width) is not int or type(height) is not int or not 100 <= width <= 8192 or not 100 <= height <= 8192:
            raise ValueError("无效的 OCR 图像尺寸。")
        items = []
        if not isinstance(data["items"], list) or len(data["items"]) > 2000:
            raise ValueError("OCR 条目过多。")
        for row in data["items"]:
            numbers = [float(row[k]) for k in ("confidence", "x", "y", "width", "height")]
            confidence, x, y, w, h = numbers
            if not all(math.isfinite(v) for v in numbers) or not 0 <= confidence <= 1:
                raise ValueError("OCR 坐标无效。")
            if not isinstance(row["text"], str) or not isinstance(row.get("source_text", ""), str):
                raise ValueError("OCR 文本无效。")
            if x < 0 or y < 0 or w <= 0 or h <= 0 or x + w > width + 1 or y + h > height + 1:
                raise ValueError("OCR 文本超出屏幕。")
            items.append(TextBox(row["text"], confidence, x, y, w, h, row.get("source_text", row["text"])))
        return cls(width, height, tuple(items))

    def relative_center(self, box):
        x, y = box.center
        return x / self.width, y / self.height


@dataclass(frozen=True)
class Action:
    kind: str
    text: str
    x: int
    y: int

    def same_target(self, other):
        return other is not None and self.kind == other.kind and self.text == other.text and abs(self.x - other.x) <= 14 and abs(self.y - other.y) <= 14


class Planner:
    """Pure decision state. Only the driver below can issue an actual tap."""
    def __init__(self, mode="story", target_level=None, action_limit=40):
        self.mode, self.target_level, self.action_limit = mode, target_level, action_limit
        self.previous = None
        self.previous_at = 0
        self.last_click = -1000
        self.pending_skip_until = 0
        self.clicks = deque()
        self.total_clicks = 0
        self.last_quest_click = -1000
        self.quest_key = None
        self.last_progress = None
        self.last_level = None
        self.session_key = None
        self.last_skip = None
        self.skip_attempts = 0

    def _action(self, kind, box, frame):
        x, y = box.center
        return Action(kind, normalized(box.text), min(frame.width - 1, max(0, round(x))), min(frame.height - 1, max(0, round(y))))

    def decide(self, frame, state, now):
        if not state:
            self.previous = None
            return None, "等待已登录的主角", False
        key = (state["pid"], state["actor"])
        if self.session_key is not None and key != self.session_key:
            return None, "游戏进程或角色已变化，自动操作已暂停，请重新开启。", True
        self.session_key = key
        if state.get("is_dead"):
            return None, "角色已死亡，停止自动操作；不会自动付费复活。", True
        level = state["level"]
        if self.last_progress is None or self.last_level is None or level > self.last_level:
            self.last_progress = now
        self.last_level = level
        if self.target_level is not None and level >= self.target_level:
            return None, "已达到目标等级 %s，停止。" % self.target_level, True
        while self.clicks and now - self.clicks[0] > 60:
            self.clicks.popleft()
        if self.total_clicks >= self.action_limit or len(self.clicks) >= 12:
            return None, "达到点击次数/频率上限，停止以避免循环误操作。", True
        items = [b for b in frame.items if b.confidence >= 0.3]
        central = [b for b in items if 0.2 < frame.relative_center(b)[0] < 0.85 and 0.2 < frame.relative_center(b)[1] < 0.9]
        dangerous = ("确认购买", "立即充值", "使用元宝", "元宝不足", "是否花费", "是否消耗", "购买并使用", "实名认证", "材料不足")
        if any(any(word in normalized(b.text) for word in dangerous) for b in central):
            return None, "检测到消费、材料或身份确认界面，已暂停，需手动处理。", True
        candidate = None
        # Only our own recent skip action can authorize a skip confirmation.
        question = any(re.search(r"(?:是否|确定|确认).{0,8}跳过.{0,8}(?:剧情|动画|对话)", normalized(b.text)) for b in central)
        if state.get("in_cutscene") and now <= self.pending_skip_until and question:
            confirmations = [b for b in central if normalized(b.text) in {"确定", "确认", "确认跳过", "确定跳过"} and b.confidence >= 0.5]
            if confirmations:
                candidate = self._action("confirm_skip", max(confirmations, key=lambda b: b.confidence), frame)
        if candidate is None and state.get("in_cutscene"):
            skips = []
            for box in items:
                x, y = frame.relative_center(box)
                source = normalized(box.source)
                if normalized(box.text) in {"跳过", "跳过剧情", "跳过动画", "跳过对话"} and source in {"跳过", "跳过剧情", "跳过动画", "跳过对话"}:
                    if x >= 0.60 and y <= 0.25 and box.width <= frame.width * 0.25 and box.height <= frame.height * 0.12 and box.confidence >= 0.5:
                        skips.append(box)
            if skips:
                candidate = self._action("skip_story", max(skips, key=lambda b: (len(normalized(b.text)), b.confidence)), frame)
        if self.mode == "level" and candidate is None and not state.get("in_cutscene"):
            quest_area = [b for b in items if frame.relative_center(b)[0] < 0.36 and 0.13 < frame.relative_center(b)[1] < 0.42]
            # Conservative stop, including the common OCR error 实破/突破.
            gate = next((b for b in quest_area if
                         ("心境" in normalized(b.text) and "破" in normalized(b.text)) or
                         ("武学" in normalized(b.text) and any(w in normalized(b.text) for w in ("提升", "修为", "升级"))) or
                         any(s in normalized(b.text) for s in ("等级不足", "材料不足", "手动操作", "强化装备", "升级技能"))), None)
            if gate:
                return None, "主线门槛「%s」需手动确认，已暂停；此类步骤可能消耗资源，不自动处理。" % gate.text[:60], True
            anchors = [b for b in quest_area if re.match(r"^[\[【［(（]主[\]】］)）]", unicodedata.normalize("NFKC", b.text).replace(" ", ""))]
            if anchors:
                anchor = min(anchors, key=lambda b: b.y)
                quest_key = normalized(anchor.text) + "|" + "|".join(normalized(b.text) for b in quest_area if anchor.y <= b.y <= anchor.y + 55)
                if quest_key != self.quest_key:
                    self.quest_key, self.last_progress = quest_key, now
                if now - self.last_quest_click >= 10:
                    candidate = self._action("main_quest", anchor, frame)
        if candidate is None:
            self.previous = None
            self.skip_attempts = 0
            self.last_skip = None
            return None, "等待可识别的主线/剧情按钮，不盲点屏幕。", False
        if candidate.kind == "skip_story" and candidate.same_target(self.last_skip) and self.skip_attempts >= 3:
            return None, "跳过按钮多次点击后仍未消失，已停止以免重复操作。", True
        if now - self.last_click < 2:
            return None, "点击冷却中", False
        stable = candidate.same_target(self.previous) and 0.5 <= now - self.previous_at <= 10
        self.previous, self.previous_at = candidate, now
        if not stable:
            return None, "按钮待二次识别确认：" + candidate.text, False
        return candidate, "识别到稳定按钮：" + candidate.text, False

    def committed(self, action, now):
        self.last_click = now
        self.clicks.append(now)
        self.total_clicks += 1
        self.previous = None
        if action.kind == "skip_story":
            self.skip_attempts = self.skip_attempts + 1 if action.same_target(self.last_skip) else 1
            self.last_skip = action
            self.pending_skip_until = now + 12
        elif action.kind == "confirm_skip":
            self.pending_skip_until = 0
            self.skip_attempts = 0
        elif action.kind == "main_quest":
            self.last_quest_click = now


def capture_frame(adb, ocr, path):
    png = adb.execute("screencap -p")
    if len(png) < 24 or png[:8] != b"\x89PNG\r\n\x1a\n":
        raise ReaderError("截图失败，拒绝操作。")
    width, height = struct.unpack(">II", png[16:24])
    path.write_bytes(png)
    try:
        result = subprocess.run([str(ocr), str(path)], capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReaderError("OCR 执行失败：" + str(exc)) from exc
    if result.returncode:
        raise ReaderError("OCR 返回错误：" + result.stderr.decode("utf-8", "replace")[:300])
    frame = Frame.parse(json.loads(result.stdout))
    if (frame.width, frame.height) != (width, height):
        raise ReaderError("OCR 与截图尺寸不一致，拒绝点击。")
    return frame


@contextmanager
def device_lock(serial, enabled=True):
    if not enabled:
        yield
        return
    import fcntl
    directory = ROOT / "temp/tlbb-automation"
    directory.mkdir(parents=True, exist_ok=True)
    if not re.fullmatch(r"emulator-\d+", serial):
        raise ReaderError("无效的模拟器编号。")
    with (directory / (serial + ".lock")).open("a") as stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ReaderError("该模拟器已有本工具的自动化会话，拒绝重复启动。") from exc
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def run(args, emit):
    profile = json.loads(args.profile.read_text(encoding="utf-8"))
    if not args.ocr.is_file():
        raise ReaderError("OCR 工具不存在，请先构建 tools/apple-vision-ocr/vision-ocr。")
    adb = Adb(find_adb(args.adb), args.serial)
    with device_lock(adb.serial, args.apply):
        return run_session(args, emit, adb, profile)


def run_session(args, emit, adb, profile):
    reader = CharacterReader(adb, profile)
    planner = Planner(args.mode, args.target_level, args.action_limit)
    start = time.monotonic()
    work = ROOT / "temp/tlbb-automation"
    work.mkdir(parents=True, exist_ok=True)
    last_status = None
    with tempfile.TemporaryDirectory(prefix="screen-", dir=work) as directory:
        screenshot = Path(directory) / "screen.png"
        try:
            emit("started", "已启动%s；%s。" % ("主线升级" if args.mode == "level" else "剧情跳过", "会实际点击" if args.apply else "仅观察，不点击"))
            while time.monotonic() - start < args.max_seconds:
                tick = time.monotonic()
                state = reader.automation_state()
                focus = focused_package(adb.text("dumpsys window"), profile["package"])
                if not focus:
                    planner.previous = None
                    message = "游戏不在前台，暂停点击。"
                    if last_status != message:
                        emit("waiting", message)
                    last_status = message
                    time.sleep(args.interval)
                    continue
                frame = capture_frame(adb, args.ocr, screenshot)
                now = time.monotonic()
                action, message, stop = planner.decide(frame, state, now)
                if state and state["level"] >= (args.target_level or 10001):
                    emit("completed", message, level=state["level"])
                    return 0
                if stop:
                    emit("paused", message, level=state.get("level") if state else None)
                    return 2
                if message != last_status:
                    emit("observing", message, level=state.get("level") if state else None)
                    last_status = message
                if action:
                    if time.monotonic() - start >= args.max_seconds:
                        emit("stopped", "运行期限已到，取消待执行点击。")
                        return 0
                    if args.apply:
                        fresh = reader.automation_state()
                        still_focused = focused_package(adb.text("dumpsys window"), profile["package"])
                        if not fresh or not state or not still_focused or (fresh["pid"], fresh["actor"]) != (state["pid"], state["actor"]) or fresh["is_dead"]:
                            raise ReaderError("点击前状态改变，拒绝操作。")
                        if args.target_level is not None and fresh["level"] >= args.target_level:
                            emit("completed", "已达到目标等级，取消待执行点击。", level=fresh["level"])
                            return 0
                        if time.monotonic() - start >= args.max_seconds:
                            emit("stopped", "运行期限已到，取消待执行点击。")
                            return 0
                        if action.kind in {"skip_story", "confirm_skip"} and not fresh["in_cutscene"]:
                            raise ReaderError("剧情已结束，取消点击。")
                        if action.kind == "main_quest" and fresh["in_cutscene"]:
                            raise ReaderError("进入剧情，取消主线点击。")
                        adb.text("input tap %d %d" % (action.x, action.y))
                        planner.committed(action, time.monotonic())
                    emit("action" if args.apply else "dry_run", "已点击" if args.apply else "将点击（观察模式未执行）", action=action.__dict__, level=state["level"])
                if args.mode == "level" and planner.last_progress is not None and now - planner.last_progress > args.idle_seconds:
                    emit("paused", "较长时间未检测到主线或等级进展，停止以便手动检查。")
                    return 2
                time.sleep(max(0, args.interval - (time.monotonic() - tick)))
            emit("stopped", "达到最长运行时间，已停止。")
            return 0
        finally:
            reader.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["story", "level"], default="story")
    parser.add_argument("--target-level", type=int)
    parser.add_argument("--max-seconds", type=int, default=600)
    parser.add_argument("--idle-seconds", type=int, default=90)
    parser.add_argument("--action-limit", type=int, default=40)
    parser.add_argument("--interval", type=float, default=1.5)
    parser.add_argument("--apply", action="store_true", help="允许实际 input tap；不提供时仅观察")
    parser.add_argument("--serial")
    parser.add_argument("--adb")
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    parser.add_argument("--ocr", type=Path, default=OCR_DEFAULT)
    args = parser.parse_args(argv)
    if args.mode == "level" and (args.target_level is None or not 1 <= args.target_level <= 10000):
        parser.error("主线模式必须显式指定 --target-level")
    if not 1 <= args.max_seconds <= 3600 or not 10 <= args.idle_seconds <= 600 or not 1 <= args.action_limit <= 200 or not 0.75 <= args.interval <= 10:
        parser.error("时间、频率或操作次数超出安全范围")
    (ROOT / "temp").mkdir(exist_ok=True)

    def emit(kind, message, **data):
        print(json.dumps(dict(timestamp=datetime.now(timezone.utc).isoformat(), kind=kind, message=message, **data), ensure_ascii=False), flush=True)

    def stop_signal(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop_signal)
    try:
        return run(args, emit)
    except KeyboardInterrupt:
        emit("stopped", "已由用户停止。")
        return 0
    except (ReaderError, OSError, ValueError, KeyError, struct.error) as exc:
        emit("error", str(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
