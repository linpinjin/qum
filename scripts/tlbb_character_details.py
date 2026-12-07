"""Bounded, read-only decoding of the local main character's detailed data.

No game calls. Labels come from a separate, versioned public configuration
catalog. Unknown labels and unsupported fields remain explicit.
"""
import functools
import json
import math
from pathlib import Path
import struct

ROOT = Path(__file__).resolve().parents[1]


def n(value):
    return int(value, 0) if isinstance(value, str) else int(value)


@functools.lru_cache(maxsize=4)
def load_catalog(path):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        if value.get("schema_version") == 1:
            return value
    except (OSError, ValueError):
        pass
    return {}


def array_data(memory, address, stride, limit=2048):
    if not address:
        return b"", 0
    count = struct.unpack("<Q", memory.read(address + 0x18, 8))[0]
    if not 0 <= count <= limit:
        raise ValueError("数组长度超过安全上限。")
    return (memory.read(address + 0x20, count * stride) if count else b""), count


def reference_list(memory, address, limit=2048):
    if not address:
        raise ValueError("列表尚未初始化。")
    header = memory.read(address, 0x20)
    array = struct.unpack_from("<Q", header, 0x10)[0]
    count, version = struct.unpack_from("<ii", header, 0x18)
    if not 0 <= count <= limit:
        raise ValueError("列表长度超过安全上限。")
    raw, capacity = array_data(memory, array, 8, max(limit, 4096))
    if count > capacity:
        raise ValueError("列表容量和长度不一致。")
    refs = [struct.unpack_from("<Q", raw, i * 8)[0] & 0x00FFFFFFFFFFFFFF for i in range(count)]
    if memory.fresh_read(address + 0x18, 8) != header[0x18:0x20]:
        raise ValueError("列表在读取期间发生变化，请重试。")
    return refs


def int_dictionary(memory, address):
    if not address:
        raise ValueError("属性字典尚未初始化。")
    header = memory.read(address, 0x30)
    count, free_list, free_count, version = struct.unpack_from("<iiii", header, 0x20)
    if not 0 <= free_count <= count <= 2048:
        raise ValueError("属性字典计数无效。")
    entries = struct.unpack_from("<Q", header, 0x18)[0]
    data, capacity = array_data(memory, entries, 16)
    if count > capacity:
        raise ValueError("字典条目超出容量。")
    result = {}
    for i in range(count):
        hash_code, next_entry, key, value = struct.unpack_from("<iiii", data, i * 16)
        if hash_code >= 0:
            result[key] = value
    if len(result) != count - free_count or memory.fresh_read(address + 0x20, 16) != header[0x20:0x30]:
        raise ValueError("属性字典在读取期间发生变化，请重试。")
    return result


def attribute_label(catalog, attr_id):
    row = catalog.get("attributes", {}).get(str(attr_id), {})
    return {"name": row.get("name", "属性#" + str(attr_id)), "symbol": row.get("symbol", "")}


def item_attributes(memory, pointer, catalog, namespace, class_name, limit):
    data, count = array_data(memory, pointer, 8, limit)
    rows = []
    for i in range(count):
        obj = struct.unpack_from("<Q", data, i * 8)[0]
        if not obj:
            continue
        memory.check_object(obj, class_name, namespace)
        key, value = struct.unpack("<ii", memory.read(obj + 0x10, 8))
        if key >= 0:
            row = dict(id=key, value=value, **attribute_label(catalog, key))
            if class_name != "ItemRandAttr":
                grade = struct.unpack("<I" if class_name == "ItemBaseAttr" else "<i", memory.read(obj + 0x18, 4))[0]
                row["grade" if class_name == "ItemBaseAttr" else "attribute_type"] = grade
            rows.append(row)
    return rows


def read_pack(memory, address, profile, catalog, equipment=False):
    if not address:
        return {"status": "unavailable", "message": "物品容器尚未初始化。", "items": []}
    memory.check_object(address, "ItemPack", "Games.Item")
    pack = memory.read(address, 0x20)
    capacity, kind = struct.unpack_from("<ii", pack, 0x18)
    if not 0 <= capacity <= 2048:
        raise ValueError("物品容器容量超出安全上限。")
    list_pointer = struct.unpack_from("<Q", pack, 0x10)[0]
    list_stamp = memory.fresh_read(list_pointer + 0x18, 8)
    refs = reference_list(memory, list_pointer, limit=2048)
    layout = profile["details"]
    memory.prefetch([(obj, n(layout["item_read_size"])) for obj in refs if obj])
    rows = []
    for index, obj in enumerate(refs):
        slot = layout["equipment_slots"][index] if equipment and index < len(layout["equipment_slots"]) else str(index + 1)
        if not obj or struct.unpack("<i", memory.read(obj + 0x2C, 4))[0] <= 0:
            if equipment:
                rows.append({"slot_index": index, "slot": slot, "empty": True, "name": "未装备"})
            continue
        memory.check_object(obj, "Item", "Games.Item")
        item = memory.decode_fields(obj, layout["item_read_size"], layout["item_fields"])
        static = catalog.get("items", {}).get(str(item["data_id"]), {})
        item.update(slot_index=index, slot=slot, empty=False,
                    name=static.get("Name", "物品#" + str(item["data_id"])),
                    color_id=static.get("Color"), quality=static.get("Quality"),
                    required_level=static.get("MinLevelRequire"), item_type=static.get("TipsClassDesc"),
                    color=catalog.get("colors", {}).get(str(static.get("Color")), "未知"),
                    label_source="catalog" if static else "unresolved")
        item["base_attributes"] = item_attributes(memory, memory.pointer(obj + 0x18), catalog, "Games.Item", "ItemBaseAttr", 16)
        item["additional_attributes"] = item_attributes(memory, memory.pointer(obj + 0x20), catalog, "Games.Item", "ItemAdditionalAttr", 32)
        item["random_attributes"] = item_attributes(memory, memory.pointer(obj + 0x68), catalog, "Games.GlobeDefine", "ItemRandAttr", 16)
        dynamic, dynamic_count = array_data(memory, memory.pointer(obj + 0x78), 4, 128)
        item["dynamic_data"] = list(struct.unpack("<" + "i" * dynamic_count, dynamic)) if dynamic_count else []
        rows.append(item)
    if memory.fresh_read(address + 0x10, 0x10) != pack[0x10:0x20] or memory.fresh_read(list_pointer + 0x18, 8) != list_stamp:
        raise ValueError("物品容器在读取期间发生变化，请重试。")
    return {"status": "ok", "capacity": capacity, "container_type": kind,
            "occupied": sum(not r["empty"] for r in rows), "items": rows}


def read_skills(memory, address, base, profile, catalog):
    if not address:
        return {"status": "unavailable", "message": "技能数组尚未初始化。", "items": []}
    stride = n(profile["details"]["skill_stride"])
    data, count = array_data(memory, address, stride, 512)
    constants = memory.static_fields(base, "SkillTools")
    factor, head, max_base, max_level = struct.unpack("<iiii", memory.read(constants + 4, 16))
    if min(factor, head, max_base, max_level) <= 0:
        raise ValueError("技能编码常量尚未初始化。")
    rows = []
    for i in range(count):
        off = i * stride
        skill_id, level, real_level, layer = struct.unpack_from("<iiii", data, off)
        if skill_id <= 0:
            continue
        # Matches the normal positive-ID branches of SkillTools.ParseSkillExID.
        base_id = skill_id // factor if skill_id < head else (skill_id - head) // max_level
        base_id = base_id if base_id > 0 else None
        row = catalog.get("skills", {}).get(str(base_id), {})
        rows.append({"slot_index": i, "skill_ex_id": skill_id, "base_id": base_id,
                     "name": row.get("Name", "未解析技能#" + str(skill_id)), "label_source": "catalog" if row else "unresolved",
                     "level": level, "real_level": real_level, "layer": layer,
                     "unlocked": bool(data[off + 0x10]), "active": bool(data[off + 0x11]),
                     "count": struct.unpack_from("<i", data, off + 0x14)[0],
                     "charge_count": struct.unpack_from("<i", data, off + 0x1C)[0],
                     "cooldown_layers": struct.unpack_from("<i", data, off + 0x20)[0]})
    return {"status": "ok", "array_capacity": count, "items": rows}


def read_currency(memory, address, catalog):
    if not address:
        return {"status": "unavailable", "message": "货币对象尚未初始化。", "items": []}
    memory.check_object(address, "Currency")
    data, count = array_data(memory, memory.pointer(address + 0x10), 8, 64)
    chinese = {0: "银币", 1: "金币", 2: "元宝", 3: "元宝（银）", 4: "元宝（副）", 5: "代金券"}
    return {"status": "ok", "items": [{"id": i, "name": chinese.get(i, "货币#" + str(i)),
            "symbol": catalog.get("currencies", {}).get(str(i), ""),
            "value": str(struct.unpack_from("<q", data, i * 8)[0])} for i in range(count)]}


def read_map(memory, base, profile, main, context, catalog):
    layout = profile["details"]
    scene_id = context.get("running_scene_value")
    table = catalog.get("scenes", {}).get(str(scene_id), {})
    result = {"status": "ok", "scene_id": scene_id, "name": table.get("Name"),
              "label_source": "catalog" if table else "unresolved", "scene_config": table,
              "position_source": "Obj_MainPlayer.m_fLastSyncPos (last network-sync cache, NOT current Transform position)",
              "notes": ["地图名称来自配置表，未推断热更新 override 选择。", "区域名与实时 Transform 坐标尚未解析；最近同步坐标可能滞后。"]}
    position = struct.unpack("<fff", memory.read(main + n(layout["last_sync_position"]), 12))
    result["last_sync_position"] = list(position) if all(math.isfinite(v) for v in position) else None
    try:
        static = memory.static_fields(base, "GameManager")
        active = memory.pointer(static + n(layout["active_scene_static"]))
        if active:
            memory.check_object(active, "ActiveSceneLogic", "Games.Scene")
            result["scene_server_id"] = struct.unpack("<i", memory.read(active + n(layout["active_scene_server_id"]), 4))[0]
        scene_fields = memory.static_fields(base, "SceneData")
        result["channel"] = struct.unpack("<i", memory.read(scene_fields + n(layout["scene_channel_static"]), 4))[0]
    except (RuntimeError, ValueError) as exc:
        result["notes"].append("分线/实例信息暂不可读：" + str(exc))
    return result


def collect_details(memory, base, profile, main, player_data, context):
    layout = profile["details"]
    path = Path(layout["catalog"])
    catalog = load_catalog(str(path if path.is_absolute() else ROOT / path))
    if catalog.get("client_version") != profile.get("version_name"):
        catalog = {}
    result = {"catalog": {"available": bool(catalog), "source": catalog.get("source", {}),
                          "note": "配置名称为基础表标签，客户端热更新/override 可能不同。"}}

    def section(name, work):
        try:
            result[name] = work()
        except (RuntimeError, ValueError, struct.error) as exc:
            result[name] = {"status": "error", "message": str(exc), "items": []}

    section("map", lambda: read_map(memory, base, profile, main, context, catalog))
    if not player_data:
        for name in ("equipment", "inventory", "attributes", "skills", "currencies"):
            result[name] = {"status": "unavailable", "message": "PlayerData 尚未初始化。", "items": []}
        return result
    for name, offset in (("equipment", "equip_pack"), ("inventory", "back_pack")):
        section(name, lambda name=name, offset=offset: read_pack(
            memory, memory.pointer(player_data + n(layout[offset])), profile, catalog, name == "equipment"))
    section("currencies", lambda: read_currency(memory, memory.pointer(player_data + n(layout["currency"])), catalog))
    section("skills", lambda: read_skills(memory, memory.pointer(player_data + n(layout["skills"])), base, profile, catalog))

    def attributes():
        values = int_dictionary(memory, memory.pointer(player_data + n(layout["attributes"])))
        return {"status": "ok", "items": [dict(id=k, value=v, **attribute_label(catalog, k)) for k, v in sorted(values.items())],
                "note": "原始整数缓存；未推断百分比、万分比或最终加成公式。"}
    section("attributes", attributes)
    return result
