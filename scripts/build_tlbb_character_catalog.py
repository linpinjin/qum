#!/usr/bin/env python3
"""Build public item/map/skill labels from a local, read-only client SQLite DB."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sqlite3

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "results/tlbb2-23.1.0"
TRANSLATIONS = {
    "STR": "力量", "AGI": "身法", "VIT": "体力", "SPI": "灵气", "WLP": "定力",
    "HPMAX": "气血上限", "MPMAX": "内力上限", "XPMAX": "XP 上限原始值",
    "PHYSICALATTACK": "外功攻击", "MAGICALATTACK": "内功攻击",
    "PHYSICALDEFENCE": "外功防御", "MAGICALDEFENCE": "内功防御",
    "HIT": "命中", "DODGE": "闪避", "PLAYERCRITICAL": "会心", "PLAYERCRITICALDEFENCE": "会心防御",
    "ICEATTACK": "冰攻击", "FIREATTACK": "火攻击", "XUANATTACK": "玄攻击", "POISONATTACK": "毒攻击",
    "ICEDEFENCE": "冰抗", "FIREDEFENCE": "火抗", "XUANDEFENCE": "玄抗", "POISONDEFENCE": "毒抗",
    "ICEDEFENCEDEC": "减冰抗", "FIREDEFENCEDEC": "减火抗", "XUANDEFENCEDEC": "减玄抗", "POISONDEFENCEDEC": "减毒抗",
    "MOVESPEED": "移动速度原始值", "REALATTACK": "真实攻击", "REALDEFENCE": "真实防御",
}


def enum_values(path, enum):
    text = path.read_text(encoding="utf-8")
    return {int(value): name for name, value in re.findall(r"public const " + enum + r" (\w+) = (-?\d+);", text)}


def file_hash(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def build(database, output, export=BASE):
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("数据库完整性检查失败")
        result = {
            "schema_version": 1, "client_version": "23.1.0",
            "source": {"database": database.name, "sha256": file_hash(database),
                       "note": "Names and static requirements from base config tables; runtime hotfix/override selection is not inferred."},
        }
        for key, table, columns in [
            ("items", "CommonItem", ["Id", "Name", "Color", "Quality", "MinLevelRequire", "TipsClassDesc", "ClassID", "SubClassID", "MaxStackSize"]),
            ("scenes", "SceneClass", ["Id", "Name", "Type", "Length", "Width", "CopySceneID", "RecommendLevel"]),
            ("skills", "SkillXmlBase", ["Id", "Name", "SkillClassId", "Des"]),
        ]:
            query = "SELECT " + ",".join('"' + c + '"' for c in columns) + ' FROM "' + table + '"'
            result[key] = {str(r["Id"]): dict(r) for r in connection.execute(query)}
        folder = export / "types/Assembly-CSharp.dll/Games.GlobeDefine"
        result["attributes"] = {str(k): {"symbol": v, "name": TRANSLATIONS.get(v, v)} for k, v in
                                enum_values(folder / "16077_COMBATATTRTYPE2.cs", "COMBATATTRTYPE2").items()}
        result["colors"] = {str(k): v for k, v in enum_values(folder / "16387_ItemColor.cs", "ItemColor").items()}
        result["currencies"] = {str(k): v for k, v in enum_values(folder / "16157_CURRENCY_TYPE.cs", "CURRENCY_TYPE").items() if k >= 0 and v != "CURRENCY_TYPE_COUNT"}
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        print({k: len(result[k]) for k in ("items", "scenes", "skills", "attributes")})
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--output", type=Path, default=BASE / "character-catalog.json")
    args = parser.parse_args()
    build(args.database, args.output)


if __name__ == "__main__":
    main()
