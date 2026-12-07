"""Read-only Unity/NGUI UI tree and game controller reader via /proc/<pid>/mem.

Reads active UI windows, message boxes, quest tracker items, NPC dialogs,
cutscene skip buttons, tutorial guides, and exact screen coordinates directly
from game memory without taking screenshots or running OCR.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import re
import struct
from typing import Optional

from scripts.read_tlbb_character import ReaderError

POINTER_MASK = 0xFFFFFFFFFFFF

UI_TYPE_INFO_SLOTS = {
    "UIManager": 250431872,
    "UIRoot": 250432760,
    "MessageBoxController": 250409600,
    "MissionTrack": 250410352,
    "DialogController": 250369736,
    "CutsceneDialogController": 250366768,
    "StoryPlayerController": 250425000,
    "NewGuideLogic": 250411848,
    "SkillRootController": 250423168,
    "SkillInfoViewLogic": 250423040,
    "XiuXinRootController": 250437960,
    "RoleInfoLogic": 250420136,
    "MenuBarController": 250409424,
    "FunctionButtonController": 250374712,
    "SkillBarControllerNew": 250422960,
    "TakePhotoSetController": 250426656,
    "BigPhotoShareController": 250329848,
    "GuildListController": 250396928,
    "UIMisFairyFanZhiWindow": 250431904,
    "ActivityHuoDongWindow": 250325384,
    "ActivityGeneralWindow": 250325368,
    "TowerController": 250428712,
    "TowerWindow": 250428768,
}

_NGUI_TAG_RE = re.compile(r"\[(?:/?[a-zA-Z]|-|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\]")


def strip_ngui_tags(text: str) -> str:
    return _NGUI_TAG_RE.sub("", text or "").strip()


def quest_text(quest: dict) -> str:
    return " ".join(filter(None, [quest.get("name", ""), *(quest.get("traces") or []), *(quest.get("progress") or [])]))


def is_level_gated_quest(quest: dict) -> bool:
    if quest.get("completed"):
        return False
    qtext = quest_text(quest)
    return bool(
        any(w in qtext for w in ("等级不足", "需达到", "未达到所需等级"))
        or re.search(r"达到\s*\d+\s*级", qtext)
        or re.search(r"(?:等级)?提升至\s*\d+\s*级", qtext)
        or re.search(r"升(?:级)?[到至]\s*\d+\s*级", qtext)
    )


def parse_wm_size(output: str) -> tuple[int, int]:
    """Parse `dumpsys window displays` (`cur=WxH`) or `wm size` without screenshots."""
    cur = re.search(r"\bcur=(\d+)x(\d+)", output)
    if cur:
        return int(cur.group(1)), int(cur.group(2))
    override = re.search(r"Override size:\s*(\d+)x(\d+)", output)
    if override:
        w, h = int(override.group(1)), int(override.group(2))
        return max(w, h), min(w, h)
    physical = re.search(r"Physical size:\s*(\d+)x(\d+)", output)
    if physical:
        w, h = int(physical.group(1)), int(physical.group(2))
        return max(w, h), min(w, h)
    raise ReaderError(f"无法解析屏幕分辨率：{output!r}")


def query_display_size(adb) -> tuple[int, int]:
    out = adb.text("dumpsys window displays")
    if "cur=" in out:
        return parse_wm_size(out)
    return parse_wm_size(adb.text("wm size"))


def _quat_mul_vec(q: tuple[float, float, float, float], v: tuple[float, float, float]) -> tuple[float, float, float]:
    qx, qy, qz, qw = q
    vx, vy, vz = v
    cx = qy * vz - qz * vy + qw * vx
    cy = qz * vx - qx * vz + qw * vy
    cz = qx * vy - qy * vx + qw * vz
    return (
        vx + 2.0 * (qy * cz - qz * cy),
        vy + 2.0 * (qz * cx - qx * cz),
        vz + 2.0 * (qx * cy - qy * cx),
    )


def _world_to_screen(
    world_pos: tuple[float, float, float],
    root_scale: tuple[float, float, float],
    screen_size: tuple[int, int],
    manual_height: int,
) -> tuple[int, int]:
    sw, sh = screen_size
    wx, wy, _ = world_pos
    # Transform chains rooted under UIRoot already include the 2/manualHeight scale (~0.00267).
    # Chains rooted on standalone camera/root branches remain in manualHeight NGUI pixel units.
    if abs(root_scale[0]) < 0.05:
        aspect = sw / float(sh)
        sx = (0.5 + wx / (2.0 * aspect)) * sw
        sy = (0.5 - wy / 2.0) * sh
    else:
        scale = sh / float(manual_height or 750)
        sx = sw * 0.5 + wx * scale
        sy = sh * 0.5 - wy * scale
    return round(sx), round(sy)


def inset_corner_pos(pos: Optional[tuple[int, int]], screen_size: tuple[int, int], corner: str = "top_right") -> Optional[tuple[int, int]]:
    """Inset UIAnchor screen-corner coordinates onto the visible button center."""
    if pos is None:
        return None
    sw, sh = screen_size
    sx, sy = int(pos[0]), int(pos[1])
    if corner == "top_right" and sx >= sw - 10 and sy <= 10:
        return round(sw * 0.925), round(sh * 0.052)
    if corner == "bottom_right" and sx >= sw - 10 and sy >= sh - 10:
        return round(sw * 0.861), round(sh * 0.878)
    return min(sw - 4, max(4, sx)), min(sh - 4, max(4, sy))


def _batch_read(memory, ranges: list[tuple[int, int]]) -> list[bytes]:
    if not ranges:
        return []
    transport = getattr(memory, "transport", None)
    if transport is None:
        return [memory.fresh_read(addr, size) for addr, size in ranges]
    validated = [memory.validate_range(addr, size)[0] for addr, size in ranges]
    pairs = [(a, s) for a, (_, s) in zip(validated, ranges)]
    out: list[bytes] = []
    for i in range(0, len(pairs), 256):
        out.extend(transport.read_many(pairs[i:i + 256]))
    return out


def _batch_read_valid(memory, items: list[tuple[object, int, int]]) -> dict[object, bytes]:
    """Batch-read `(key, address, size)` items, skipping any unmapped/invalid addresses safely."""
    valid: list[tuple[object, int, int]] = []
    for key, addr, size in items:
        if not addr or addr <= 0x10000:
            continue
        try:
            clean_addr = memory.validate_range(addr, size)[0]
            valid.append((key, clean_addr, size))
        except ReaderError:
            continue
    if not valid:
        return {}
    if hasattr(memory, "prefetch"):
        memory.prefetch(list(dict.fromkeys((a, s) for _, a, s in valid)))
        out: dict[object, bytes] = {}
        for key, addr, size in valid:
            try:
                out[key] = memory.read(addr, size)
            except ReaderError:
                pass
        return out
    transport = getattr(memory, "transport", None)
    if transport is None:
        out = {}
        for key, addr, size in valid:
            try:
                out[key] = memory.fresh_read(addr, size)
            except ReaderError:
                pass
        return out
    unique_pairs = list(dict.fromkeys((a, s) for _, a, s in valid))
    raw_by_pair: dict[tuple[int, int], bytes] = {}
    for i in range(0, len(unique_pairs), 256):
        chunk = unique_pairs[i:i + 256]
        for pair, blob in zip(chunk, transport.read_many(chunk)):
            raw_by_pair[pair] = blob
    return {key: raw_by_pair[(addr, size)] for key, addr, size in valid}


def _safe_ptr(memory, address: int) -> int:
    if not address or address < 0x1000:
        return 0
    try:
        return memory.pointer(address)
    except ReaderError:
        return 0


def _read_u32(memory, address: int) -> int:
    return struct.unpack("<I", memory.read(address, 4))[0]


def _read_i32(memory, address: int) -> int:
    return struct.unpack("<i", memory.read(address, 4))[0]


def _read_bool(memory, address: int) -> bool:
    return memory.read(address, 1)[0] != 0


def _read_uilabel_text(memory, label_ptr: int) -> str:
    if not label_ptr:
        return ""
    try:
        tptr = memory.pointer(label_ptr + 0x1C0)
        return strip_ngui_tags(memory.managed_string(tptr)) if tptr else ""
    except (ReaderError, UnicodeDecodeError):
        return ""


def _transform_native_from_go(memory, go_ptr: int) -> tuple[int, bool]:
    """Return (transform_native_ptr, is_active_in_hierarchy) for a managed GameObject."""
    if not go_ptr:
        return 0, False
    try:
        go_nat = memory.pointer(go_ptr + 0x10)
        if not go_nat:
            return 0, False
        raw = memory.read(go_nat, 0x60)
        is_active = bool(raw[0x56]) and bool(raw[0x57])
        comp_arr = struct.unpack_from("<Q", raw, 0x30)[0] & POINTER_MASK
        comp_cnt = struct.unpack_from("<I", raw, 0x40)[0]
        if not comp_arr or comp_cnt == 0:
            return 0, is_active
        t_nat = struct.unpack_from("<Q", memory.read(comp_arr + 8, 8))[0] & POINTER_MASK
        return t_nat, is_active
    except ReaderError:
        return 0, False


def _transform_native_from_component(memory, comp_ptr: int) -> tuple[int, bool]:
    """Return (transform_native_ptr, is_active_in_hierarchy) for a Component or UIRect."""
    if not comp_ptr:
        return 0, False
    try:
        comp_nat = memory.pointer(comp_ptr + 0x10)
        if not comp_nat:
            return 0, False
        # Native Component + 0x30 holds native GameObject*.
        go_nat = memory.pointer(comp_nat + 0x30)
        if not go_nat:
            return 0, False
        raw = memory.read(go_nat, 0x60)
        is_active = bool(raw[0x56]) and bool(raw[0x57])
        comp_arr = struct.unpack_from("<Q", raw, 0x30)[0] & POINTER_MASK
        comp_cnt = struct.unpack_from("<I", raw, 0x40)[0]
        if not comp_arr or comp_cnt == 0:
            return 0, is_active
        t_nat = struct.unpack_from("<Q", memory.read(comp_arr + 8, 8))[0] & POINTER_MASK
        return t_nat, is_active
    except ReaderError:
        return 0, False


def _screen_pos_from_tnat(
    memory,
    t_nat: int,
    screen_size: tuple[int, int],
    manual_height: int,
) -> Optional[tuple[int, int]]:
    if not t_nat:
        return None
    try:
        hier, idx = struct.unpack_from("<QI", memory.read(t_nat + 0x38, 12))
        hier &= POINTER_MASK
        if not hier:
            return None
        h_raw = memory.read(hier, 0x38)
        trs_arr = struct.unpack_from("<Q", h_raw, 0x18)[0] & POINTER_MASK
        par_arr = struct.unpack_from("<Q", h_raw, 0x20)[0] & POINTER_MASK
        if not trs_arr or not par_arr:
            return None

        pos = (0.0, 0.0, 0.0)
        root_scale = (1.0, 1.0, 1.0)
        cur = int(idx)
        for _ in range(32):
            if cur < 0:
                break
            trs_raw = memory.read(trs_arr + cur * 48, 48)
            par_raw = memory.read(par_arr + cur * 4, 4)
            lp = struct.unpack_from("<3f", trs_raw, 0)
            lq = struct.unpack_from("<4f", trs_raw, 16)
            ls = struct.unpack_from("<3f", trs_raw, 32)
            root_scale = ls
            scaled = (pos[0] * ls[0], pos[1] * ls[1], pos[2] * ls[2])
            rot = _quat_mul_vec(lq, scaled)
            pos = (lp[0] + rot[0], lp[1] + rot[1], lp[2] + rot[2])
            cur = struct.unpack("<i", par_raw)[0]
        return _world_to_screen(pos, root_scale, screen_size, manual_height)
    except ReaderError:
        return None


def go_screen_pos(memory, go_ptr: int, screen_size: tuple[int, int], manual_height: int,
                  prefer_parent_if_redpoint: bool = False) -> tuple[bool, Optional[tuple[int, int]]]:
    t_nat, active = _transform_native_from_go(memory, go_ptr)
    if not active or not t_nat:
        return False, None
    if prefer_parent_if_redpoint:
        try:
            go_nat = memory.pointer(go_ptr + 0x10)
            nptr = memory.pointer(go_nat + 0x60) if go_nat else 0
            gname = memory.read(nptr, 48).split(b"\0", 1)[0].decode("utf-8", "replace") if nptr else ""
            if "redpoint" in gname.lower() or "red" == gname.lower():
                hier, idx = struct.unpack_from("<QI", memory.read(t_nat + 0x38, 12))
                hier &= POINTER_MASK
                h_raw = memory.read(hier, 0x38)
                par_arr = struct.unpack_from("<Q", h_raw, 0x20)[0] & POINTER_MASK
                tnat_arr = struct.unpack_from("<Q", h_raw, 0x30)[0] & POINTER_MASK
                p_idx = struct.unpack("<i", memory.read(par_arr + idx * 4, 4))[0]
                if p_idx >= 0:
                    p_tnat = struct.unpack("<Q", memory.read(tnat_arr + p_idx * 8, 8))[0] & POINTER_MASK
                    if p_tnat:
                        t_nat = p_tnat
        except (ReaderError, UnicodeDecodeError):
            pass
    return True, _screen_pos_from_tnat(memory, t_nat, screen_size, manual_height)


def comp_screen_pos(memory, comp_ptr: int, screen_size: tuple[int, int], manual_height: int) -> tuple[bool, Optional[tuple[int, int]]]:
    t_nat, active = _transform_native_from_component(memory, comp_ptr)
    if not active or not t_nat:
        return False, None
    return True, _screen_pos_from_tnat(memory, t_nat, screen_size, manual_height)


def apply_widget_pivot_offset(
    pos: tuple[int, int],
    pivot: int,
    width: int,
    height: int,
    screen_size: tuple[int, int],
    manual_height: int,
) -> tuple[int, int]:
    """Shift a UIWidget anchor pixel position to the center of its (mWidth, mHeight) box."""
    if not (0 <= pivot <= 8 and 0 < width <= 4096 and 0 < height <= 4096):
        return pos
    scale = screen_size[1] / float(manual_height or 750)
    col = pivot % 3
    row = pivot // 3
    dx = (1 - col) * 0.5 * width * scale
    dy = (1 - row) * 0.5 * height * scale
    return round(pos[0] + dx), round(pos[1] + dy)


def widget_center_screen_pos(memory, widget_ptr: int, screen_size: tuple[int, int], manual_height: int) -> tuple[bool, Optional[tuple[int, int]]]:
    act, pos = comp_screen_pos(memory, widget_ptr, screen_size, manual_height)
    if not act or pos is None:
        return act, pos
    try:
        pivot, width, height = struct.unpack("<iii", memory.read(widget_ptr + 0xA8, 12))
        return True, apply_widget_pivot_offset(pos, pivot, width, height, screen_size, manual_height)
    except ReaderError:
        return True, pos


@dataclass(frozen=True)
class UiButton:
    name: str
    text: str
    pos: tuple[int, int]


def clamp_item_pos_to_clip(
    pos: tuple[int, int],
    half_h: float,
    clip_top: float,
    clip_bot: float,
) -> tuple[bool, tuple[int, int]]:
    """Return (is_clickable_in_clip, click_pos) for a possibly edge-clipped list item."""
    if clip_top + 4.0 <= pos[1] <= clip_bot - 4.0:
        return True, pos
    vis_top = max(pos[1] - half_h, clip_top + 2.0)
    vis_bot = min(pos[1] + half_h, clip_bot - 2.0)
    if vis_bot - vis_top >= 4.0:
        return True, (pos[0], round((vis_top + vis_bot) * 0.5))
    return False, pos


class UIMemoryReader:
    """Fast read-only NGUI/controller state extractor with per-window button caching."""

    def __init__(self, profile: dict, screen_size: tuple[int, int]):
        self.profile = profile
        self.screen_size = screen_size
        self.slots = dict(profile.get("type_info_slots", {}))
        for k, v in UI_TYPE_INFO_SLOTS.items():
            self.slots.setdefault(k, v)
        self._window_cache: dict[int, list[UiButton]] = {}
        self._static_cache: dict[tuple[int, str], int] = {}
        self._cached_manual_height: Optional[int] = None

    def _type_static(self, memory, base: int, type_name: str) -> int:
        cache_key = (base, type_name)
        cached = self._static_cache.get(cache_key)
        if cached:
            return cached
        slot = self.slots.get(type_name)
        if not slot:
            return 0
        try:
            klass = memory.pointer(base + slot)
            if not klass or klass < 0x10000:
                return 0
            memory.validate_range(klass, 0xC0)
            sf = memory.pointer(klass + 0xB8)
            if sf and sf >= 0x10000:
                self._static_cache[cache_key] = sf
            return sf
        except ReaderError:
            return 0

    def _manual_height(self, memory, base: int) -> int:
        if self._cached_manual_height is not None:
            return self._cached_manual_height
        try:
            sf = self._type_static(memory, base, "UIRoot")
            lst = _safe_ptr(memory, sf + 0x0)
            if not lst:
                return 750
            cnt = _read_i32(memory, lst + 0x18)
            arr = _safe_ptr(memory, lst + 0x10)
            if cnt <= 0 or not arr:
                return 750
            root0 = _safe_ptr(memory, arr + 0x20)
            if not root0:
                return 750
            mh = _read_i32(memory, root0 + 0x28)
            if 320 <= mh <= 4096:
                self._cached_manual_height = mh
                return mh
            return 750
        except ReaderError:
            return 750

    def _read_string_go_dict(self, memory, dict_ptr: int) -> list[tuple[str, int]]:
        if not dict_ptr:
            return []
        try:
            entries = _safe_ptr(memory, dict_ptr + 0x18)
            count = _read_i32(memory, dict_ptr + 0x20)
            if not entries or count <= 0:
                return []
            arr_len = struct.unpack("<Q", memory.read(entries + 0x18, 8))[0]
            if not 0 < arr_len <= 512:
                return []
            raw = memory.read(entries + 0x20, min(arr_len, 128) * 24)
            out: list[tuple[str, int]] = []
            for idx in range(min(arr_len, 128)):
                h, _, kptr, vptr = struct.unpack_from("<iiQQ", raw, idx * 24)
                kptr &= POINTER_MASK
                vptr &= POINTER_MASK
                if h >= 0 and kptr and vptr:
                    out.append((memory.managed_string(kptr), vptr))
            return out
        except ReaderError:
            return []

    def scan_window_buttons(self, memory, go_ptr: int, manual_height: int, force: bool = False) -> list[UiButton]:
        """Inspect active UI nodes under a window GameObject once and cache by go_ptr."""
        if not go_ptr:
            return []
        if not force and go_ptr in self._window_cache:
            return self._window_cache[go_ptr]
        t_nat, active = _transform_native_from_go(memory, go_ptr)
        if not t_nat or not active:
            return []
        try:
            hier, widx = struct.unpack_from("<QI", memory.fresh_read(t_nat + 0x38, 12))
            hier &= POINTER_MASK
            h_raw = memory.fresh_read(hier, 0x40)
            cap, cnt = struct.unpack_from("<II", h_raw, 0x10)
            n_nodes = cap if 0 < cap < 131072 else cnt
            if widx >= n_nodes:
                return []
            trs_arr = struct.unpack_from("<Q", h_raw, 0x18)[0] & POINTER_MASK
            par_arr = struct.unpack_from("<Q", h_raw, 0x20)[0] & POINTER_MASK
            tnat_arr = struct.unpack_from("<Q", h_raw, 0x30)[0] & POINTER_MASK

            par_bytes = b"".join(memory.fresh_read(par_arr + o, min(65536, n_nodes * 4 - o)) for o in range(0, n_nodes * 4, 65536))
            tnat_bytes = b"".join(memory.fresh_read(tnat_arr + o, min(65536, n_nodes * 8 - o)) for o in range(0, n_nodes * 8, 65536))
            parents = struct.unpack(f"<{n_nodes}i", par_bytes)
            tnat_ptrs = struct.unpack(f"<{n_nodes}Q", tnat_bytes)
            children_map: dict[int, list[int]] = {}
            for i, p in enumerate(parents):
                if p >= 0:
                    children_map.setdefault(p, []).append(i)

            # Prune inactive subtrees level-by-level via batched reads so unseen windows scan fast.
            active_nodes: list[tuple[int, str, bytes]] = []
            frontier: list[tuple[int, int]] = [(int(widx), 0)]
            while frontier and len(active_nodes) < 100:
                budget = 100 - len(active_nodes)
                batch = frontier[:budget]
                frontier = frontier[budget:]
                tp_by_cur = {
                    cur: tnat_ptrs[cur] & POINTER_MASK
                    for cur, _ in batch
                    if 0 <= cur < n_nodes and (tnat_ptrs[cur] & POINTER_MASK) > 0x10000
                }
                gp_map = _batch_read_valid(memory, [(cur, tp + 0x30, 8) for cur, tp in tp_by_cur.items() if tp > 0x10000])
                gp_by_cur = {
                    cur: struct.unpack("<Q", raw)[0] & POINTER_MASK
                    for cur, raw in gp_map.items()
                }
                gr_map = _batch_read_valid(memory, [(cur, gp, 0x68) for cur, gp in gp_by_cur.items() if gp > 0x10000])
                active_gr = {
                    cur: gr
                    for cur, gr in gr_map.items()
                    if gr[0x56] and gr[0x57]
                }
                nptr_map = _batch_read_valid(
                    memory,
                    [
                        (cur, struct.unpack_from("<Q", gr, 0x60)[0] & POINTER_MASK, 64)
                        for cur, gr in active_gr.items()
                    ],
                )
                next_frontier: list[tuple[int, int]] = []
                for cur, depth in batch:
                    gr = active_gr.get(cur)
                    nraw = nptr_map.get(cur)
                    if gr is None or nraw is None:
                        continue
                    gname = nraw.split(b"\0", 1)[0].decode("utf-8", "replace")
                    active_nodes.append((cur, gname, gr))
                    if depth < 7:
                        for ch in children_map.get(cur, ()):
                            next_frontier.append((ch, depth + 1))
                frontier = next_frontier

            interesting: list[UiButton] = []
            node_labels: dict[int, list[str]] = {}
            for idx, gname, gr in active_nodes:
                low = gname.lower()
                if not any(k in low for k in ("label", "lbl", "text", "title")):
                    continue
                c_arr, _, c_cnt = struct.unpack_from("<QQQ", gr, 0x30)
                c_arr &= POINTER_MASK
                c_cnt &= 0xFFFFFFFF
                if not c_arr or not (1 < c_cnt <= 16):
                    continue
                try:
                    cp = struct.unpack_from("<Q", memory.read(c_arr + 16, 16), 8)[0] & POINTER_MASK
                    mp = memory.pointer(cp + 0x28) if cp > 0x10000 else 0
                    if mp and memory.class_identity(memory.pointer(mp))[0] == "UILabel":
                        txt = _read_uilabel_text(memory, mp)
                        if txt:
                            node_labels.setdefault(parents[idx], []).append(txt)
                            node_labels.setdefault(idx, []).append(txt)
                except (ReaderError, UnicodeDecodeError):
                    pass

            cand_nodes: list[tuple[int, str, str]] = []
            trs_needed: set[int] = set()
            for idx, gname, _ in active_nodes:
                low = gname.lower()
                lbls = node_labels.get(idx, [])
                if lbls or any(k in low for k in ("btn", "button", "close", "guanbi", "shut", "back", "ok", "cancel", "skip", "next", "elevate", "upgrade", "recommend", "redpoint", "mask")):
                    cand_nodes.append((idx, gname, " ".join(lbls)))
                    cur = idx
                    for _ in range(32):
                        if not 0 <= cur < n_nodes or cur in trs_needed:
                            break
                        trs_needed.add(cur)
                        cur = parents[cur]

            trs_map = _batch_read_valid(memory, [(cur, trs_arr + cur * 48, 48) for cur in trs_needed])

            def resolve_pos(idx: int) -> tuple[int, int]:
                pos = (0.0, 0.0, 0.0)
                root_scale = (1.0, 1.0, 1.0)
                cur = idx
                for _ in range(32):
                    raw_t = trs_map.get(cur)
                    if raw_t is None:
                        break
                    lp = struct.unpack_from("<3f", raw_t, 0)
                    lq = struct.unpack_from("<4f", raw_t, 16)
                    ls = struct.unpack_from("<3f", raw_t, 32)
                    root_scale = ls
                    scaled = (pos[0] * ls[0], pos[1] * ls[1], pos[2] * ls[2])
                    rot = _quat_mul_vec(lq, scaled)
                    pos = (lp[0] + rot[0], lp[1] + rot[1], lp[2] + rot[2])
                    cur = parents[cur]
                return _world_to_screen(pos, root_scale, self.screen_size, manual_height)

            sw, sh = self.screen_size
            for idx, gname, label_text in cand_nodes:
                pos = resolve_pos(idx)
                if "close" in gname.lower() and pos[0] >= sw - 12 and -20 <= pos[1] <= 12:
                    pos = (round(sw * 0.960), round(sh * 0.039))
                interesting.append(UiButton(gname, label_text, pos))

            if interesting:
                self._window_cache[go_ptr] = interesting
            return interesting
        except (ReaderError, UnicodeDecodeError):
            return []

    _MAIN_MISSION_SPECS = (
        (True, "main", 0x48),
        (False, "main", 0x40),
        (False, "main", 0x50),
    )

    _SIDE_MISSION_SPECS = (
        (True, "branch", 0x78),
        (True, "legend", 0x68),
        (True, "kaizong", 0x28),
        (True, "xiuzhen", 0x38),
        (True, "surprise", 0x88),
        (True, "qiyu", 0x118),
        (True, "new_guide", 0x108),
        (True, "circle", 0x98),
        (True, "daily", 0xF8),
        (True, "activity", 0xB8),
        (False, "branch", 0x70),
        (False, "other_unaccepted", 0x58),
        (False, "legend", 0x60),
        (False, "kaizong", 0x20),
        (False, "xiuzhen", 0x30),
        (False, "surprise", 0x80),
        (False, "qiyu", 0x110),
        (False, "new_guide", 0x100),
        (False, "circle", 0x90),
        (False, "daily", 0xF0),
        (False, "activity", 0xB0),
    )

    def _mission_clip_bounds(self, memory, mt: int, manual_h: int) -> Optional[tuple[float, float, float]]:
        """Return (center_x, clip_top_y, clip_bot_y) of MissionTrack's UIScrollView panel."""
        sw, sh = self.screen_size
        sv = _safe_ptr(memory, mt + 0x1B0)
        panel = _safe_ptr(memory, sv + 0xA8) if sv else 0
        if panel and manual_h > 0:
            p_act, ppos = comp_screen_pos(memory, panel, self.screen_size, manual_h)
            if p_act and ppos:
                try:
                    cx, cy, cw, ch = struct.unpack("<4f", memory.read(panel + 0x140, 16))
                    ox, oy = struct.unpack("<2f", memory.read(panel + 0x16C, 8))
                    if cw > 10.0 and ch > 10.0:
                        scale = sh / manual_h
                        center_x = ppos[0] + (cx + ox) * scale
                        center_y = ppos[1] - (cy + oy) * scale
                        top_y = max(40.0, center_y - (ch * 0.5) * scale)
                        bot_y = min(sh * 0.85, center_y + (ch * 0.5) * scale)
                        if bot_y > top_y + 20.0:
                            return (center_x, top_y, bot_y)
                except (ReaderError, struct.error):
                    pass
        return (sw * 0.132, sh * 0.18, sh * 0.584)

    def _read_mission_items(
        self,
        memory,
        mt: int,
        specs: tuple[tuple[bool, str, int], ...],
        manual_h: int,
        clip_bounds: Optional[tuple[float, float, float]] = None,
    ) -> list[dict]:
        items: list[dict] = []
        sw, sh = self.screen_size
        if clip_bounds is None:
            clip_bounds = (sw * 0.132, sh * 0.17, sh * 0.58)
        candidates: list[tuple[bool, str, int]] = []
        for is_comp, category, off in specs:
            lst = _safe_ptr(memory, mt + off)
            if lst:
                candidates.append((is_comp, category, lst))
        headers = _batch_read(memory, [(lst + 0x10, 12) for _, _, lst in candidates]) if candidates else []
        for (is_comp, category, _), hdr in zip(candidates, headers):
            arr = struct.unpack_from("<Q", hdr, 0)[0] & POINTER_MASK
            cnt = struct.unpack_from("<i", hdr, 8)[0]
            if cnt <= 0 or not arr:
                continue
            for i in range(min(cnt, 4)):
                mi = _safe_ptr(memory, arr + 0x20 + i * 8)
                if not mi:
                    continue
                mi_act, mi_pos = comp_screen_pos(memory, mi, self.screen_size, manual_h)
                if not mi_act:
                    continue
                wptr = _safe_ptr(memory, mi + 0xD0)
                _, w_pos = widget_center_screen_pos(memory, wptr, self.screen_size, manual_h) if wptr else (False, None)
                pos = w_pos or mi_pos
                if not pos or not (0 <= pos[0] < sw * 0.45 and 40 <= pos[1] <= sh * 0.78):
                    continue
                half_h = 22.0
                if wptr and manual_h > 0:
                    try:
                        wh = _read_i32(memory, wptr + 0xB0)
                        if 10 <= wh <= 300:
                            half_h = wh * 0.5 * (sh / manual_h)
                    except ReaderError:
                        pass
                visible, pos = clamp_item_pos_to_clip(pos, half_h, clip_bounds[1], clip_bounds[2])
                mis_id = _read_i32(memory, mi + 0x24)
                name = _read_uilabel_text(memory, _safe_ptr(memory, mi + 0x30))
                type_label = _read_uilabel_text(memory, _safe_ptr(memory, mi + 0xB8))
                traces = []
                tarr = _safe_ptr(memory, mi + 0x38)
                if tarr:
                    tlen = struct.unpack("<Q", memory.read(tarr + 0x18, 8))[0]
                    for ti in range(min(tlen, 4)):
                        txt = _read_uilabel_text(memory, _safe_ptr(memory, tarr + 0x20 + ti * 8))
                        if txt:
                            traces.append(txt)
                progs = []
                parr = _safe_ptr(memory, mi + 0x40)
                if parr:
                    plen = struct.unpack("<Q", memory.read(parr + 0x18, 8))[0]
                    for pi in range(min(plen, 4)):
                        txt = _read_uilabel_text(memory, _safe_ptr(memory, parr + 0x20 + pi * 8))
                        if txt:
                            progs.append(txt)
                items.append({
                    "mis_id": mis_id,
                    "category": category,
                    "type_label": type_label,
                    "name": name,
                    "traces": traces,
                    "progress": progs,
                    "completed": is_comp,
                    "visible": visible,
                    "pos": pos,
                })
        return items

    def read_ui_snapshot(self, memory, base: int, include_base: bool = True) -> dict:
        if hasattr(memory, "page_cache"):
            memory.page_cache.clear()
        manual_h = self._manual_height(memory, base)
        uim_sf = self._type_static(memory, base, "UIManager")
        uim = _safe_ptr(memory, uim_sf + 0x50)

        open_uis: dict[str, list[tuple[str, int]]] = {}
        b_pop_mode = False
        b_story_mode = False
        if uim:
            b_pop_mode = _read_bool(memory, uim + 0xE8)
            b_story_mode = _read_bool(memory, uim + 0xE9)
            groups = [
                ("pop", 0x88),
                ("story", 0x90),
                ("msg", 0x98),
                ("tip", 0x78),
                ("death", 0xA0),
                ("msgbox", 0xB0),
                ("float", 0xB8),
                ("story_msg", 0xC8),
            ]
            if include_base:
                groups = [("base", 0x80), *groups]
            for key, off in groups:
                entries = self._read_string_go_dict(memory, _safe_ptr(memory, uim + off))
                if entries:
                    open_uis[key] = entries

        # Prune stale window cache entries.
        live_ptrs = {ptr for group in open_uis.values() for _, ptr in group}
        for cached_ptr in list(self._window_cache):
            if cached_ptr not in live_ptrs:
                self._window_cache.pop(cached_ptr, None)

        # 1. MessageBoxController
        message_box = None
        if open_uis.get("msgbox"):
            mb_sf = self._type_static(memory, base, "MessageBoxController")
            mb = _safe_ptr(memory, mb_sf + 0x0)
            if mb:
                root_act, _ = go_screen_pos(memory, _safe_ptr(memory, mb + 0x68), self.screen_size, manual_h)
                ok_act, ok_pos = go_screen_pos(memory, _safe_ptr(memory, mb + 0x30), self.screen_size, manual_h)
                can_act, can_pos = go_screen_pos(memory, _safe_ptr(memory, mb + 0x38), self.screen_size, manual_h)
                dyn_act, dyn_pos = go_screen_pos(memory, _safe_ptr(memory, mb + 0x40), self.screen_size, manual_h)
                if root_act or ok_act or can_act:
                    message_box = {
                        "title": _read_uilabel_text(memory, _safe_ptr(memory, mb + 0x20)),
                        "text": _read_uilabel_text(memory, _safe_ptr(memory, mb + 0x28)),
                        "ok_text": _read_uilabel_text(memory, _safe_ptr(memory, mb + 0x48)) or "确定",
                        "ok_pos": ok_pos if ok_act else None,
                        "cancel_text": _read_uilabel_text(memory, _safe_ptr(memory, mb + 0x50)) or "取消",
                        "cancel_pos": can_pos if can_act else None,
                        "dynamic_text": _read_uilabel_text(memory, _safe_ptr(memory, mb + 0x58)),
                        "dynamic_pos": dyn_pos if dyn_act else None,
                    }

        # 2. CutsceneDialogController & StoryPlayerController
        cutscene = None
        story_player = None
        if b_story_mode or open_uis.get("story"):
            cs_sf = self._type_static(memory, base, "CutsceneDialogController")
            cs = _safe_ptr(memory, cs_sf + 0x0)
            if cs:
                skip_act, skip_pos = go_screen_pos(memory, _safe_ptr(memory, cs + 0x38), self.screen_size, manual_h)
                team_skip_act, team_skip_pos = go_screen_pos(memory, _safe_ptr(memory, cs + 0x58), self.screen_size, manual_h)
                speaker = _read_uilabel_text(memory, _safe_ptr(memory, cs + 0x20))
                content = _read_uilabel_text(memory, _safe_ptr(memory, cs + 0x28))
                raw_skip = inset_corner_pos(skip_pos if skip_act else (team_skip_pos if team_skip_act else None), self.screen_size, "top_right")
                if skip_act or team_skip_act or speaker or content:
                    cutscene = {
                        "speaker": speaker,
                        "content": content,
                        "skip_pos": raw_skip,
                    }

            sp_sf = self._type_static(memory, base, "StoryPlayerController")
            sp = _safe_ptr(memory, sp_sf + 0x18)
            if sp:
                s_act, _ = comp_screen_pos(memory, sp, self.screen_size, manual_h)
                if s_act:
                    story_player = {
                        "speaker": _read_uilabel_text(memory, _safe_ptr(memory, sp + 0x20)),
                        "text": _read_uilabel_text(memory, _safe_ptr(memory, sp + 0x28)),
                    }

        # 3. DialogController (NPC / quest accept / commit / options)
        dialog = None
        if b_story_mode or open_uis.get("story") or open_uis.get("pop"):
            dc_sf = self._type_static(memory, base, "DialogController")
            dc = _safe_ptr(memory, dc_sf + 0x50)
            if dc:
                dc_active, _ = comp_screen_pos(memory, dc, self.screen_size, manual_h)
                if dc_active:
                    without_act, _ = go_screen_pos(memory, _safe_ptr(memory, dc + 0x28), self.screen_size, manual_h)
                    with_act, _ = go_screen_pos(memory, _safe_ptr(memory, dc + 0x30), self.screen_size, manual_h)
                    next_act, next_pos = go_screen_pos(memory, _safe_ptr(memory, dc + 0xE8), self.screen_size, manual_h)
                    copy_act, copy_pos = go_screen_pos(memory, _safe_ptr(memory, dc + 0xB8), self.screen_size, manual_h)
                    dskip_act, dskip_pos = go_screen_pos(memory, _safe_ptr(memory, dc + 0x118), self.screen_size, manual_h)
                    mis_buttons = []
                    mis_arr = _safe_ptr(memory, dc + 0x68)
                    mis_lbls = _safe_ptr(memory, dc + 0x70)
                    if mis_arr:
                        mlen = struct.unpack("<Q", memory.read(mis_arr + 0x18, 8))[0]
                        for i in range(min(mlen, 8)):
                            bptr = _safe_ptr(memory, mis_arr + 0x20 + i * 8)
                            b_act, b_pos = go_screen_pos(memory, bptr, self.screen_size, manual_h)
                            if b_act and b_pos:
                                lptr = _safe_ptr(memory, mis_lbls + 0x20 + i * 8) if mis_lbls else 0
                                mis_buttons.append({"text": _read_uilabel_text(memory, lptr), "pos": b_pos})
                    opt_buttons = []
                    opt_arr = _safe_ptr(memory, dc + 0x88)
                    opt_lbls = _safe_ptr(memory, dc + 0x90)
                    if opt_arr:
                        olen = struct.unpack("<Q", memory.read(opt_arr + 0x18, 8))[0]
                        for i in range(min(olen, 8)):
                            bptr = _safe_ptr(memory, opt_arr + 0x20 + i * 8)
                            b_act, b_pos = go_screen_pos(memory, bptr, self.screen_size, manual_h)
                            if b_act and b_pos:
                                lptr = _safe_ptr(memory, opt_lbls + 0x20 + i * 8) if opt_lbls else 0
                                opt_buttons.append({"text": _read_uilabel_text(memory, lptr), "pos": b_pos})
                    if without_act or with_act or next_act or copy_act or dskip_act or mis_buttons or opt_buttons:
                        dialog = {
                            "without_btn": without_act,
                            "with_btn": with_act,
                            "text": _read_uilabel_text(memory, _safe_ptr(memory, dc + (0x50 if with_act else 0x40))),
                            "next_pos": inset_corner_pos(next_pos, self.screen_size, "bottom_right") if next_act else None,
                            "enter_copy_pos": copy_pos if copy_act else None,
                            "skip_pos": inset_corner_pos(dskip_pos, self.screen_size, "top_right") if dskip_act else None,
                            "mis_buttons": mis_buttons,
                            "opt_buttons": opt_buttons,
                        }

        # 4. NewGuideLogic
        guide = None
        ng_sf = self._type_static(memory, base, "NewGuideLogic")
        ng = _safe_ptr(memory, ng_sf + 0x8)
        if ng:
            ng_act, _ = comp_screen_pos(memory, ng, self.screen_size, manual_h)
            if ng_act:
                ui_obj = _safe_ptr(memory, ng + 0x1F0)
                _, t_pos = go_screen_pos(memory, ui_obj, self.screen_size, manual_h)
                if not t_pos:
                    for hand_off in (0xE8, 0xF0, 0xF8, 0x100, 0xC0, 0xE0):
                        h_act, h_pos = go_screen_pos(memory, _safe_ptr(memory, ng + hand_off), self.screen_size, manual_h)
                        if h_act and h_pos:
                            t_pos = h_pos
                            break
                guide = {
                    "type": _read_i32(memory, ng + 0x1E0),
                    "step": _read_i32(memory, ng + 0x1E4),
                    "left_text": _read_uilabel_text(memory, _safe_ptr(memory, ng + 0x58)),
                    "right_text": _read_uilabel_text(memory, _safe_ptr(memory, ng + 0x68)),
                    "click_everywhere": _read_bool(memory, ng + 0x1F8),
                    "target_pos": t_pos,
                }

        # 5. MissionTrack & FunctionButtonController (only needed on HUD when no blocking overlay/dialog is up)
        main_quests = []
        side_quests = []
        quest_clip = None
        menu_toggle_pos = None
        activity_btn_pos = None
        if not (message_box or cutscene or story_player or dialog or b_pop_mode):
            mt_sf = self._type_static(memory, base, "MissionTrack")
            mt = _safe_ptr(memory, mt_sf + 0x8)
            if mt:
                clip_bounds = self._mission_clip_bounds(memory, mt, manual_h)
                quest_clip = [round(clip_bounds[0]), round(clip_bounds[1]), round(clip_bounds[2])]
                main_quests = self._read_mission_items(memory, mt, self._MAIN_MISSION_SPECS, manual_h, clip_bounds)
                if include_base or not main_quests or any(is_level_gated_quest(q) for q in main_quests):
                    side_quests = self._read_mission_items(memory, mt, self._SIDE_MISSION_SPECS, manual_h, clip_bounds)

            main_gated = bool(main_quests and any(is_level_gated_quest(q) for q in main_quests))
            if include_base or main_gated:
                fb_sf = self._type_static(memory, base, "FunctionButtonController")
                fb = _safe_ptr(memory, fb_sf + 0x0)
                if fb:
                    if include_base:
                        f_act, f_pos = go_screen_pos(memory, _safe_ptr(memory, fb + 0x198), self.screen_size, manual_h)
                        if f_act:
                            menu_toggle_pos = f_pos
                    a_act, a_pos = go_screen_pos(memory, _safe_ptr(memory, fb + 0x1A8), self.screen_size, manual_h)
                    if a_act:
                        activity_btn_pos = a_pos

        # 7. Fast controller reads for SkillSystem/SkillRoot & XiuXinRoot, plus selective PopUI scan
        skill_panel = None
        if any("Skill" in n for n, _ in open_uis.get("pop", [])):
            siv_sf = self._type_static(memory, base, "SkillInfoViewLogic")
            siv = _safe_ptr(memory, siv_sf + 0x0)
            if siv:
                s_act, _ = comp_screen_pos(memory, siv, self.screen_size, manual_h)
                if s_act:
                    up_act, up_pos = go_screen_pos(
                        memory, _safe_ptr(memory, siv + 0x80), self.screen_size, manual_h,
                        prefer_parent_if_redpoint=True,
                    )
                    cfg_act, cfg_pos = go_screen_pos(memory, _safe_ptr(memory, siv + 0x90), self.screen_size, manual_h)
                    skill_panel = {
                        "can_level_up": up_act,
                        "upgrade_pos": up_pos if up_act else None,
                        "configure_pos": cfg_pos if cfg_act else None,
                        "combat_value_text": _read_uilabel_text(memory, _safe_ptr(memory, siv + 0x98)),
                    }

        xiuxin_panel = None
        if any("XiuXin" in n for grp in ("pop", "tip") for n, _ in open_uis.get(grp, [])):
            xx_sf = self._type_static(memory, base, "XiuXinRootController")
            xx = _safe_ptr(memory, xx_sf + 0x0)
            if xx:
                xx_act, _ = comp_screen_pos(memory, xx, self.screen_size, manual_h)
                if xx_act:
                    red_act, _ = go_screen_pos(memory, _safe_ptr(memory, xx + 0x70), self.screen_size, manual_h)
                    fx_act, fx_pos = go_screen_pos(memory, _safe_ptr(memory, xx + 0x80), self.screen_size, manual_h)
                    xiuxin_panel = {
                        "level_text": _read_uilabel_text(memory, _safe_ptr(memory, xx + 0x20)),
                        "name_text": _read_uilabel_text(memory, _safe_ptr(memory, xx + 0x30)),
                        "exp_text": _read_uilabel_text(memory, _safe_ptr(memory, xx + 0x58)),
                        "can_break": red_act or fx_act,
                        "break_pos": fx_pos if fx_act else None,
                    }

        big_photo_share = None
        if any("BigPhotoShare" in n for grp in ("story_msg", "story", "pop") for n, _ in open_uis.get(grp, [])):
            bp_sf = self._type_static(memory, base, "BigPhotoShareController")
            bp = _safe_ptr(memory, bp_sf + 0x10)
            if bp:
                bp_act, _ = comp_screen_pos(memory, bp, self.screen_size, manual_h)
                close_act, close_pos = go_screen_pos(memory, _safe_ptr(memory, bp + 0x30), self.screen_size, manual_h)
                if bp_act or close_act:
                    big_photo_share = {
                        "close_pos": close_pos if close_act else None,
                    }

        take_photo = None
        if any("TakePhotoRoot" in n for grp in ("story", "pop") for n, _ in open_uis.get(grp, [])):
            tp_sf = self._type_static(memory, base, "TakePhotoSetController")
            tp = _safe_ptr(memory, tp_sf + 0x0)
            if tp:
                tp_act, _ = comp_screen_pos(memory, tp, self.screen_size, manual_h)
                shutter_act, shutter_pos = go_screen_pos(memory, _safe_ptr(memory, tp + 0x30), self.screen_size, manual_h)
                close_act, close_pos = go_screen_pos(memory, _safe_ptr(memory, tp + 0x70), self.screen_size, manual_h)
                if tp_act or shutter_act or close_act:
                    take_photo = {
                        "ptr": hex(tp),
                        "mis_id": _read_i32(memory, tp_sf + 0x8),
                        "shutter_pos": shutter_pos if shutter_act else None,
                        "close_pos": close_pos if close_act else None,
                    }

        guild_panel = None
        if any("Guild/Guild" == n for n, _ in open_uis.get("pop", [])):
            gl_sf = self._type_static(memory, base, "GuildListController")
            gl = _safe_ptr(memory, gl_sf + 0x0)
            if gl:
                gl_act, _ = comp_screen_pos(memory, gl, self.screen_size, manual_h)
                if gl_act:
                    q_act, q_pos = go_screen_pos(memory, _safe_ptr(memory, gl + 0x30), self.screen_size, manual_h)
                    j_act, j_pos = go_screen_pos(memory, _safe_ptr(memory, gl + 0x38), self.screen_size, manual_h)
                    guild_panel = {
                        "quick_join_pos": q_pos if q_act else None,
                        "join_pos": j_pos if j_act else None,
                    }

        activity_detail = None
        if any("activity_popup" in n for grp in ("tip", "pop") for n, _ in open_uis.get(grp, [])):
            gw_sf = self._type_static(memory, base, "ActivityGeneralWindow")
            gw = _safe_ptr(memory, gw_sf + 0x8)
            if gw:
                gw_act, _ = comp_screen_pos(memory, gw, self.screen_size, manual_h)
                if gw_act:
                    sw, sh = self.screen_size
                    go_act, go_pos = go_screen_pos(memory, _safe_ptr(memory, gw + 0x98), self.screen_size, manual_h)
                    activity_detail = {
                        "activity_id": _read_i32(memory, gw + 0x30),
                        "name": _read_uilabel_text(memory, _safe_ptr(memory, gw + 0x38)),
                        "form": _read_uilabel_text(memory, _safe_ptr(memory, gw + 0x58)),
                        "go_text": _read_uilabel_text(memory, _safe_ptr(memory, gw + 0xA0)),
                        "go_pos": go_pos if go_act else None,
                        "close_pos": (round(sw * 0.811), round(sh * 0.169)),
                    }

        activity_window = None
        if any("activity_frame" in n for grp in ("pop", "tip") for n, _ in open_uis.get(grp, [])):
            aw_sf = self._type_static(memory, base, "ActivityHuoDongWindow")
            aw = _safe_ptr(memory, aw_sf + 0x20)
            if aw:
                aw_act, _ = comp_screen_pos(memory, aw, self.screen_size, manual_h)
                if aw_act:
                    sw, sh = self.screen_size
                    lst = _safe_ptr(memory, aw + 0x58)
                    items = []
                    if lst:
                        arr = _safe_ptr(memory, lst + 0x10)
                        cnt = min(max(_read_i32(memory, lst + 0x18), 0), 24)
                        if arr and cnt > 0 and hasattr(memory, "prefetch"):
                            memory.prefetch([(arr + 0x20, cnt * 8)])
                        item_ptrs = [_safe_ptr(memory, arr + 0x20 + i * 8) for i in range(cnt)] if arr else []
                        valid_ptrs = [p for p in item_ptrs if p > 0x10000]
                        if valid_ptrs and hasattr(memory, "prefetch"):
                            memory.prefetch([(p, 0x208) for p in valid_ptrs])
                        for it in valid_ptrs:
                            it_act, ipos = comp_screen_pos(memory, it, self.screen_size, manual_h)
                            if not it_act or not ipos:
                                continue
                            if not (sw * 0.14 <= ipos[0] <= sw * 0.88 and sh * 0.13 <= ipos[1] <= sh * 0.78):
                                continue
                            aid = _read_i32(memory, it + 0x110)
                            name = _read_uilabel_text(memory, _safe_ptr(memory, it + 0x20))
                            cnt_txt = _read_uilabel_text(memory, _safe_ptr(memory, it + 0x38))
                            finish, _ = go_screen_pos(memory, _safe_ptr(memory, it + 0xE0), self.screen_size, manual_h)
                            team, _ = go_screen_pos(memory, _safe_ptr(memory, it + 0x118), self.screen_size, manual_h)
                            closed, _ = go_screen_pos(memory, _safe_ptr(memory, it + 0x1F8), self.screen_size, manual_h)
                            items.append({
                                "activity_id": aid,
                                "name": name,
                                "count": cnt_txt,
                                "finished": finish,
                                "team": team,
                                "closed": closed,
                                "pos": ipos,
                            })
                    activity_window = {
                        "items": items,
                        "solo_tab_pos": (round(sw * 0.955), round(sh * 0.376)),
                        "close_pos": (round(sw * 0.958), round(sh * 0.039)),
                    }

        tower_panel = None
        if any("JiangHuYingXiongBang" in n for n, _ in open_uis.get("pop", [])):
            tc_sf = self._type_static(memory, base, "TowerController")
            tc = _safe_ptr(memory, tc_sf + 0x0)
            tw_sf = self._type_static(memory, base, "TowerWindow")
            tw = _safe_ptr(memory, tw_sf + 0x0)
            if tc and tw:
                sw, sh = self.screen_size
                left_show = _read_bool(memory, tc + 0x48)
                left_tab_act, left_tab_pos = go_screen_pos(memory, _safe_ptr(memory, tc + 0x58), self.screen_size, manual_h)
                sweep_act, sweep_pos = go_screen_pos(memory, _safe_ptr(memory, tc + 0x88), self.screen_size, manual_h)
                sweep_red, _ = go_screen_pos(memory, _safe_ptr(memory, tw + 0xD8), self.screen_size, manual_h)
                rec_combat = _read_uilabel_text(memory, _safe_ptr(memory, tw + 0xC0))
                my_combat = _read_uilabel_text(memory, _safe_ptr(memory, tw + 0xC8))
                challenges: list[dict] = []
                uwc = _safe_ptr(memory, _safe_ptr(memory, tw + 0x28) + 0x28)
                lst = _safe_ptr(memory, uwc + 0x68) if uwc else 0
                arr = _safe_ptr(memory, lst + 0x10) if lst else 0
                cnt = min(max(_read_i32(memory, lst + 0x18), 0), 16) if arr else 0
                for i in range(cnt):
                    tr = _safe_ptr(memory, arr + 0x20 + i * 8)
                    gnat = _safe_ptr(memory, _safe_ptr(memory, tr + 0x10) + 0x30) if tr else 0
                    if not gnat:
                        continue
                    try:
                        c_arr, _, c_cnt = struct.unpack_from("<QQQ", memory.read(gnat + 0x30, 24))
                    except ReaderError:
                        continue
                    c_arr &= POINTER_MASK
                    c_cnt &= 0xFFFFFFFF
                    if not c_arr or c_cnt == 0:
                        continue
                    for j in range(min(c_cnt, 12)):
                        try:
                            cp = struct.unpack_from("<Q", memory.read(c_arr + 16 * j + 8, 8))[0] & POINTER_MASK
                            mp = _safe_ptr(memory, cp + 0x28)
                            if mp <= 0x10000:
                                continue
                            if memory.class_identity(memory.pointer(mp))[0] == "TowerItem":
                                fl = _read_i32(memory, mp + 0xA0)
                                go_act, go_pos = go_screen_pos(memory, _safe_ptr(memory, mp + 0x50), self.screen_size, manual_h)
                                if not (go_act and go_pos):
                                    ug_act, ug_pos = go_screen_pos(memory, _safe_ptr(memory, mp + 0x48), self.screen_size, manual_h)
                                    if ug_act and ug_pos:
                                        go_act, go_pos = True, (ug_pos[0], round(sh * 0.826))
                                if go_act and go_pos and 0.15 * sw <= go_pos[0] <= 0.85 * sw:
                                    challenges.append({
                                        "floor": fl,
                                        "exp": _read_uilabel_text(memory, _safe_ptr(memory, mp + 0x98)),
                                        "pos": go_pos,
                                    })
                        except ReaderError:
                            continue
                tower_panel = {
                    "left_show": left_show,
                    "left_tab_pos": left_tab_pos if left_tab_act else (round(sw * 0.035), round(sh * 0.215)),
                    "sweep_ready": bool(sweep_red and sweep_act),
                    "sweep_pos": sweep_pos if sweep_act else None,
                    "recommend_combat": rec_combat,
                    "my_combat": my_combat,
                    "challenges": sorted(challenges, key=lambda c: c["floor"]),
                    "close_pos": (round(sw * 0.958), round(sh * 0.037)),
                }

        has_priority_overlay = bool(message_box or cutscene or story_player or guide or dialog or big_photo_share or take_photo)
        story_panels = []
        if not has_priority_overlay:
            for win_name, win_ptr in open_uis.get("story", []):
                if any(tok in win_name for tok in ("TaskDialog", "TakePhoto", "Cutscene", "StoryPlayer")):
                    continue
                buttons = self.scan_window_buttons(memory, win_ptr, manual_h)
                story_panels.append({
                    "name": win_name,
                    "ptr": hex(win_ptr),
                    "buttons": [{"name": b.name, "text": b.text, "pos": b.pos} for b in buttons],
                })

        pop_panels = []
        has_priority_overlay = bool(has_priority_overlay or story_panels)
        scan_candidates = []
        if not has_priority_overlay:
            float_modals = [(n, p) for n, p in open_uis.get("float", []) if "Barrage" not in n]
            scan_candidates = float_modals + list(open_uis.get("tip", [])) + list(open_uis.get("pop", []))
            for win_name, win_ptr in open_uis.get("msg", []):
                if win_name == "Item/Prompt":
                    scan_candidates.append((win_name, win_ptr))
        scanned_uncached = False
        for win_name, win_ptr in scan_candidates:
            if win_name == "LoadingUI":
                continue
            if win_name == "SkillSystem/SkillRoot" and skill_panel is not None:
                continue
            if "XiuXin" in win_name and xiuxin_panel is not None:
                continue
            if "activity_frame" in win_name and activity_window is not None:
                continue
            if "activity_popup" in win_name and activity_detail is not None:
                continue
            if "JiangHuYingXiongBang_Root" in win_name and tower_panel is not None:
                continue
            _, win_active = _transform_native_from_go(memory, win_ptr)
            if not win_active:
                continue
            if win_ptr not in self._window_cache and scanned_uncached:
                continue
            buttons = list(self.scan_window_buttons(memory, win_ptr, manual_h))
            if win_ptr in self._window_cache:
                pass
            elif buttons:
                scanned_uncached = True
            if "MisFanZhi" in win_name:
                fz_sf = self._type_static(memory, base, "UIMisFairyFanZhiWindow")
                fz = _safe_ptr(memory, fz_sf + 0x10)
                if fz:
                    get_act, get_pos = go_screen_pos(memory, _safe_ptr(memory, fz + 0x198), self.screen_size, manual_h)
                    if get_act and get_pos:
                        get_lbl = _read_uilabel_text(memory, _safe_ptr(memory, fz + 0x1A0)) or "领取"
                        buttons.insert(0, UiButton("m_BtnGet", get_lbl, get_pos))
                    fz_act, fz_pos = go_screen_pos(memory, _safe_ptr(memory, fz + 0x230), self.screen_size, manual_h)
                    if fz_act and fz_pos:
                        buttons.append(UiButton("m_FanZhiBtn", "开始繁殖", fz_pos))
            pop_panels.append({
                "name": win_name,
                "ptr": hex(win_ptr),
                "buttons": [{"name": b.name, "text": b.text, "pos": b.pos} for b in buttons],
            })

        return {
            "screen_size": list(self.screen_size),
            "manual_height": manual_h,
            "pop_mode": b_pop_mode,
            "story_mode": b_story_mode,
            "open_uis": {k: [n for n, _ in v] for k, v in open_uis.items()},
            "message_box": message_box,
            "cutscene": cutscene,
            "story_player": story_player,
            "dialog": dialog,
            "guide": guide,
            "main_quests": main_quests,
            "side_quests": side_quests,
            "quest_clip": quest_clip,
            "menu_toggle_pos": menu_toggle_pos,
            "activity_btn_pos": activity_btn_pos,
            "skill_panel": skill_panel,
            "xiuxin_panel": xiuxin_panel,
            "big_photo_share": big_photo_share,
            "take_photo": take_photo,
            "guild_panel": guild_panel,
            "activity_detail": activity_detail,
            "activity_window": activity_window,
            "tower_panel": tower_panel,
            "story_panels": story_panels,
            "pop_panels": pop_panels,
        }


def main() -> int:
    import argparse, json
    from pathlib import Path
    from scripts.read_tlbb_character import Adb, CharacterReader, DEFAULT_PROFILE, find_adb

    parser = argparse.ArgumentParser(description="Inspect live TLBB2 UI state purely from memory.")
    parser.add_argument("--serial")
    parser.add_argument("--adb")
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    args = parser.parse_args()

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
        print(json.dumps({"state": state, "ui": ui}, ensure_ascii=False, indent=2))
        return 0
    finally:
        reader.close()


if __name__ == "__main__":
    raise SystemExit(main())
