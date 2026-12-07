#!/usr/bin/env python3
"""Export IL2CPP type/signature dumps, not original C# method bodies.

Requires a local .NET runtime and Il2CppDumper in tools/il2cpp/.
Run with --help for paths. Transient logs/caches are kept in temp/.
"""
import argparse
import bisect
import collections
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BINARY = ROOT / "temp/tlbb-analysis/lib/arm64-v8a/libil2cpp.so"
DEFAULT_METADATA = ROOT / "temp/tlbb-analysis/assets/bin/Data/Managed/Metadata/global-metadata.dat"
IMAGE = re.compile(r"^// Image (\d+): (.+) - (\d+)\s*$")
TYPE = re.compile(r"^(.*?) // TypeDefIndex: (\d+)\s*$", re.MULTILINE)
KIND = re.compile(r"\b(class|struct|interface|enum)\s+(.+)")
METHOD_ADDRESS = re.compile(r"^\s*// RVA: (0x[0-9A-Fa-f]+|-1) Offset: (0x[0-9A-Fa-f]+|-1)(?: VA: (0x[0-9A-Fa-f]+))?(.*)$")
SPLIT_ASSEMBLIES = {
    "Assembly-CSharp.dll", "Assembly-CSharp-firstpass.dll", "Game_Tables_Dll.dll",
    "HybridFix.Runtime.dll", "HybridCLR.Runtime.dll", "IFix.Core.dll",
}
WARNING = "// SIGNATURE STUB ONLY: method bodies have NOT been recovered. Not a buildable source project.\n"


def safe_name(value):
    return re.sub(r"[^\w.-]", "_", value)[:120] or "_global"


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def split_dump(dump, output):
    images, starts, handles = [], [], {}
    counts = collections.Counter()
    type_count = 0
    method_count = 0
    by_assembly = output / "assemblies"
    by_assembly.mkdir(parents=True, exist_ok=True)
    with (output / "types.csv").open("w", encoding="utf-8", newline="") as tf, \
            (output / "methods.csv").open("w", encoding="utf-8", newline="") as mf:
        types = csv.writer(tf)
        methods = csv.writer(mf)
        types.writerow(["type_index", "assembly", "namespace", "name", "kind", "dump_line", "stub_file"])
        methods.writerow(["type_index", "assembly", "namespace", "type", "rva", "offset", "va", "signature"])
        block, line_start = [], 0

        def emit():
            nonlocal type_count, method_count
            if not block:
                return
            text = "".join(block)
            match = TYPE.search(text)
            if match is None:
                raise ValueError("No type declaration near dump line %d" % line_start)
            declaration, index_text = match.groups()
            index = int(index_text)
            kind_match = KIND.search(declaration)
            if kind_match is None:
                raise ValueError("Unknown type declaration: " + declaration)
            kind, name = kind_match.groups()
            name = name.split(" : ", 1)[0]
            namespace = block[0][len("// Namespace: "):].strip()
            image_idx = bisect.bisect_right(starts, index) - 1
            if image_idx < 0:
                raise ValueError("Missing assembly for type %d" % index)
            assembly = images[image_idx]["name"]
            counts[assembly] += 1
            type_count += 1
            if assembly not in handles:
                handles[assembly] = (by_assembly / (safe_name(assembly) + ".cs")).open("w", encoding="utf-8")
                handles[assembly].write(WARNING + "// Assembly: " + assembly + "\n\n")
            handles[assembly].write(text)
            relative = ""
            if assembly in SPLIT_ASSEMBLIES:
                path = output / "types" / safe_name(assembly) / safe_name(namespace) / ("%05d_%s.cs" % (index, safe_name(name)))
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(WARNING + "// Assembly: " + assembly + "\n" + text, encoding="utf-8")
                relative = path.relative_to(output).as_posix()
            types.writerow([index, assembly, namespace, name, kind, line_start, relative])
            pending = None
            for line in block:
                address = METHOD_ADDRESS.match(line)
                if address:
                    pending = address.groups()
                elif pending and line.strip() and not line.lstrip().startswith(("//", "[")):
                    signature = line.strip()
                    if "(" in signature:
                        methods.writerow([index, assembly, namespace, name, pending[0], pending[1], pending[2] or "", signature])
                        method_count += 1
                    pending = None

        try:
            with dump.open(encoding="utf-8") as f:
                for number, line in enumerate(f, 1):
                    image = IMAGE.match(line)
                    if image and not block:
                        ordinal, name, start = image.groups()
                        images.append({"image_index": int(ordinal), "name": name, "type_start": int(start)})
                        starts.append(int(start))
                    if line.startswith("// Namespace: "):
                        emit()
                        block, line_start = [line], number
                    elif block:
                        block.append(line)
                emit()
        finally:
            for handle in handles.values():
                handle.close()
    if not type_count:
        raise ValueError("Dump contained no types")
    summary = {
        "method_bodies_recovered": False,
        "type_count": type_count,
        "method_entry_count": method_count,
        "assembly_count": len(images),
        "assemblies": [dict(image, type_count=counts[image["name"]]) for image in images],
        "split_assemblies": sorted(SPLIT_ASSEMBLIES),
        "note": "Types include compiler-generated/nested types; method entries include accessors/constructors. These are not original source-file counts.",
    }
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=DEFAULT_BINARY)
    parser.add_argument("--metadata", type=Path, default=DEFAULT_METADATA)
    parser.add_argument("--tools", type=Path, default=ROOT / "tools/il2cpp")
    parser.add_argument("--output", type=Path, default=ROOT / "results/tlbb2-23.1.0")
    parser.add_argument("--split-only", action="store_true", help="Reuse output/il2cpp/dump.cs")
    args = parser.parse_args()
    output = args.output.resolve()
    logs = ROOT / "temp/tlbb-csharp"
    logs.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update(TMPDIR=str(ROOT / "temp"), DOTNET_CLI_HOME=str(ROOT / "temp/dotnet-home"),
               DOTNET_ROOT=str(args.tools.resolve() / "dotnet"), DOTNET_ROLL_FORWARD="Major",
               DOTNET_CLI_TELEMETRY_OPTOUT="1", DOTNET_NOLOGO="1")
    raw = output / "il2cpp"
    raw.mkdir(parents=True, exist_ok=True)
    if not args.split_only:
        command = [str(args.tools.resolve() / "dotnet/dotnet"),
                   str(args.tools.resolve() / "dumper/Il2CppDumper.dll"),
                   str(args.binary.resolve()), str(args.metadata.resolve()), str(raw)]
        with (logs / "dumper.log").open("wb") as log:
            subprocess.run(command, input=b"", stdout=log, stderr=subprocess.STDOUT,
                           env=env, check=True, timeout=600)
    summary = split_dump(raw / "dump.cs", output)
    if args.binary.is_file() and args.metadata.is_file():
        provenance = {"tool": "Il2CppDumper 6.7.46", "inputs": [
            {"path": str(p.resolve().relative_to(ROOT)) if p.resolve().is_relative_to(ROOT) else str(p.resolve()),
             "size": p.stat().st_size, "sha256": digest(p)}
            for p in [args.binary, args.metadata]
        ]}
        (output / "provenance.json").write_text(json.dumps(provenance, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ["assembly_count", "type_count", "method_entry_count", "method_bodies_recovered"]}, indent=2))
    print("Output:", output)


if __name__ == "__main__":
    main()
