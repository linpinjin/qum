#!/usr/bin/env python3
"""Index networking interfaces in an IL2CPP export and check ARM64 direct branches.

No game changes or network requests. B/BL inspection is not a complete call graph:
virtual calls, delegates, hotfix redirection and runtime execution are not traced.
"""
import argparse
import bisect
import csv
import json
from pathlib import Path
import re
import struct

ROOT = Path(__file__).resolve().parents[1]
WANTED = {
    "NetworkLogic", "SocketAPI", "NetManager", "ProtoPacket", "PacketDispatcher",
    "CG_LOGIN_PAK", "CG_MOVE_PAK", "GC_LOGIN_RET_Handler", "MessageID",
    "CG_LOGIN", "GC_LOGIN_RET", "DownloadHelper", "UpdateHelper",
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", type=Path, default=ROOT / "results/tlbb2-23.1.0")
    parser.add_argument("--binary", type=Path, default=ROOT / "temp/tlbb-analysis/lib/arm64-v8a/libil2cpp.so")
    args = parser.parse_args()
    output = args.export / "network"
    output.mkdir(parents=True, exist_ok=True)
    with (args.export / "types.csv").open() as f:
        types = [r for r in csv.DictReader(f) if r["name"] in WANTED and r["assembly"] in {"Assembly-CSharp.dll", "Protobuf.dll"}]
    with (args.export / "methods.csv").open() as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames
        methods, starts = [], set()
        wanted_ids = {r["type_index"] for r in types}
        for r in reader:
            if r["rva"].startswith("0x"):
                starts.add(int(r["rva"], 16))
            if r["type_index"] in wanted_ids:
                methods.append(r)
    with (output / "interfaces.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(methods)
    (output / "types.json").write_text(json.dumps(types, ensure_ascii=False, indent=2) + "\n")
    # Include protocol examples whose types weren't split into separate files.
    for row in types:
        if row["stub_file"]:
            continue
        source = args.export / "assemblies" / (row["assembly"] + ".cs")
        marker = "// TypeDefIndex: " + row["type_index"]
        block, found = [], False
        with source.open() as f:
            for line in f:
                if line.startswith("// Namespace: "):
                    if found:
                        break
                    block = []
                block.append(line)
                if re.search(re.escape(marker) + r"\s*$", line):
                    found = True
        if not found:
            raise ValueError("Type not found: " + row["name"])
        (output / (row["name"] + ".cs")).write_text(
            "// SIGNATURE STUB ONLY: original method bodies NOT recovered.\n" + "".join(block))
    enum = next(r for r in types if r["name"] == "MessageID")
    text = (args.export / enum["stub_file"]).read_text()
    ids = re.findall(r"public const MessageID (\w+) = (-?\d+);", text)
    with (output / "message-ids.csv").open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["name", "message_id"])
        writer.writerows(ids)
    edges = []
    if args.binary.is_file():
        by_address = {}
        for r in methods:
            if r["rva"].startswith("0x"):
                by_address.setdefault(int(r["rva"], 16), []).append(r)
        starts = sorted(starts)
        with args.binary.open("rb") as f:
            header = f.read(64)
            if header[:6] != b"\x7fELF\x02\x01" or struct.unpack_from("<H", header, 18)[0] != 183:
                raise ValueError("Expected little-endian ARM64 ELF64")
            phoff = struct.unpack_from("<Q", header, 32)[0]
            entsize, count = struct.unpack_from("<HH", header, 54)
            segments = []
            for n in range(count):
                f.seek(phoff + n * entsize)
                pt, flags, offset, va, pa, size, memsize, align = struct.unpack("<IIQQQQQQ", f.read(56))
                if pt == 1:
                    segments.append((va, offset, size))
            for rva, rows in by_address.items():
                pos = bisect.bisect_right(starts, rva)
                if pos >= len(starts):
                    continue
                end = starts[pos]
                segment = next((s for s in segments if s[0] <= rva < s[0] + s[2]), None)
                if segment is None:
                    continue
                va, offset, size = segment
                f.seek(offset + rva - va)
                data = f.read(min(end - rva, va + size - rva))
                for i in range(0, len(data) - 3, 4):
                    instruction = struct.unpack_from("<I", data, i)[0]
                    opcode = instruction & 0xFC000000
                    if opcode not in (0x94000000, 0x14000000):
                        continue
                    imm = instruction & 0x03FFFFFF
                    if imm & 0x02000000:
                        imm -= 0x04000000
                    target = rva + i + imm * 4
                    if target not in by_address:
                        continue
                    for source in rows:
                        for destination in by_address[target]:
                            edges.append({"source_type": source["type"], "source_signature": source["signature"],
                                          "instruction": "BL" if opcode == 0x94000000 else "B",
                                          "instruction_rva": hex(rva + i), "target_rva": hex(target),
                                          "target_type": destination["type"], "target_signature": destination["signature"]})
    (output / "direct-branches.json").write_text(json.dumps({
        "scope": "Selected networking interfaces only. Direct ARM64 B/BL targets; not a complete or runtime call graph.",
        "binary_inspected": args.binary.is_file(), "edges": edges,
    }, ensure_ascii=False, indent=2) + "\n")
    print("Types:", len(types), "Methods:", len(methods), "Message IDs:", len(ids), "Direct branches:", len(edges))
    for edge in edges:
        print(edge["source_type"] + "." + edge["source_signature"], edge["instruction"],
              "->", edge["target_type"] + "." + edge["target_signature"])
    print("Output:", output)


if __name__ == "__main__":
    main()
