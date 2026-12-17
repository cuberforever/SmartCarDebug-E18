#!/usr/bin/env python3
"""Analyze variable addresses and symbol coverage in an ELF/AXF file."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

from elftools.dwarf.dwarf_expr import DWARFExprParser
from elftools.elf.elffile import ELFFile

from .elf_model import TypeResolver, attr, die_name, resolve_location, text


VARIABLE_TAGS = {"DW_TAG_variable", "DW_TAG_formal_parameter"}


def source_location(die, cu, dwarf) -> tuple[str, int | None]:
    line = attr(die, "DW_AT_decl_line")
    file_index = attr(die, "DW_AT_decl_file")
    file_name = ""
    try:
        lp = dwarf.line_program_for_CU(cu)
        version = int(cu.header.version)
        if lp and file_index is not None:
            file_entry_index = int(file_index) - (0 if version >= 5 else 1)
        else:
            file_entry_index = -1
        if lp and 0 <= file_entry_index < len(lp.header.file_entry):
            entry = lp.header.file_entry[file_entry_index]
            name = text(entry.name)
            dir_index = getattr(entry, "dir_index", 0)
            directory_index = int(dir_index) - (0 if version >= 5 else 1)
            if Path(name).is_absolute() or PureWindowsPath(name).is_absolute():
                file_name = name
            elif 0 <= directory_index < len(lp.header.include_directory):
                directory = text(lp.header.include_directory[directory_index])
                file_name = f"{directory}/{name}" if directory else name
            else:
                file_name = name
    except Exception:
        pass
    return file_name, int(line) if isinstance(line, int) else None


def section_for_address(sections, address):
    for sec in sections:
        if not sec["alloc"]:
            continue
        if sec["addr"] <= address < sec["addr"] + sec["size"]:
            return sec
    return None


def is_global_scope_variable(die) -> bool:
    """Return whether a variable DIE is outside every function body."""
    parent = die.get_parent()
    while parent is not None and parent.tag != "DW_TAG_compile_unit":
        if parent.tag in {
            "DW_TAG_subprogram",
            "DW_TAG_lexical_block",
            "DW_TAG_inlined_subroutine",
        }:
            return False
        parent = parent.get_parent()
    return True


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_map_regions(map_text: str):
    regions = []
    pattern = re.compile(
        r"Execution Region\s+(\S+)\s+\(Exec base:\s*(0x[0-9a-fA-F]+),.*?Size:\s*(0x[0-9a-fA-F]+)",
        re.DOTALL,
    )
    for match in pattern.finditer(map_text):
        name, addr_s, size_s = match.groups()
        lower = name.lower()
        writable = not any(token in lower for token in ("text", "rom", "config", "ivt"))
        regions.append({
            "index": -1,
            "name": name,
            "type": "MAP_REGION",
            "addr": int(addr_s, 16),
            "size": int(size_s, 16),
            "flags": 0,
            "alloc": True,
            "writable": writable,
        })
    return regions


def parse_map_symbols(map_text: str):
    by_addr = {}
    pattern = re.compile(
        r"^\s*(\S+)\s+(0x[0-9a-fA-F]+)\s+(?:Data|Code|Thumb Code|Section)\s+(\d+)\s+",
        re.MULTILINE,
    )
    for match in pattern.finditer(map_text):
        name, addr_s, size_s = match.groups()
        by_addr[int(addr_s, 16)] = {
            "name": name,
            "address": int(addr_s, 16),
            "size": int(size_s),
        }
    return by_addr


def parse_symbols(elf, sections):
    symtab = elf.get_section_by_name(".symtab")
    symbols = []
    if not symtab:
        return symbols
    for sym in symtab.iter_symbols():
        if sym["st_info"]["type"] != "STT_OBJECT":
            continue
        if sym["st_size"] <= 0 or sym["st_shndx"] == "SHN_UNDEF":
            continue
        address = int(sym["st_value"])
        sec = section_for_address(sections, address)
        symbols.append({
            "name": sym.name,
            "address": address,
            "size": int(sym["st_size"]),
            "bind": sym["st_info"]["bind"],
            "section": sec["name"] if sec else "",
            "section_index": int(sym["st_shndx"]) if isinstance(sym["st_shndx"], int) else None,
            "writable": bool(sec and sec["writable"]),
            "alloc": bool(sec and sec["alloc"]),
            "local_label": sym.name.startswith(".L") or sym.name.startswith("$") or not sym.name,
        })
    return symbols


def parse_dwarf(elf, sections):
    dwarf = elf.get_dwarf_info()
    resolver = TypeResolver(dwarf)
    variables = []
    cu_count = 0
    dwarf_versions = Counter()

    for cu in dwarf.iter_CUs():
        cu_count += 1
        dwarf_versions[cu.header.version] += 1
        top = cu.get_top_DIE()
        cu_name = text(attr(top, "DW_AT_name"))
        expr_parser = DWARFExprParser(cu.structs)

        for die in cu.iter_DIEs():
            if die.tag not in VARIABLE_TAGS:
                continue

            name = die_name(die)
            file_name, line = source_location(die, cu, dwarf)
            location = resolve_location(die, cu, expr_parser)
            type_die = die.get_DIE_from_attribute("DW_AT_type") if "DW_AT_type" in die.attributes else None
            type_info = resolver.resolve(type_die)
            sec = section_for_address(sections, location.address) if location.address is not None else None
            declaration = bool(attr(die, "DW_AT_declaration"))
            external = bool(attr(die, "DW_AT_external"))
            bit_size = attr(die, "DW_AT_bit_size")

            reasons = []
            if not name:
                reasons.append("no_name")
            if location.address is None:
                reasons.append(location.kind)
            if type_info.error or type_info.kind == "unknown":
                reasons.append("type_unresolved")
            if declaration:
                reasons.append("declaration_only")
            if location.address == 0:
                reasons.append("zero_address")
            elif location.address is not None and sec is None:
                reasons.append("address_outside_alloc_sections")
            if location.address is not None and sec is not None and not sec["alloc"]:
                reasons.append("address_in_non_alloc_section")
            if bit_size is not None:
                reasons.append("bitfield")

            writable = bool(sec and sec["writable"])
            read_only = bool(location.address is not None and sec is not None and not sec["writable"])
            fully_resolved = not reasons
            agent_accessible = bool(
                fully_resolved and writable and not type_info.const and not declaration
            )

            variables.append({
                "die_offset": die.offset,
                "cu": cu_name,
                "scope": "global" if is_global_scope_variable(die) else "function",
                "tag": die.tag,
                "name": name,
                "file": file_name,
                "line": line,
                "address": location.address,
                "location_kind": location.kind,
                "location_detail": location.detail,
                "size": type_info.size,
                "type": type_info.to_dict(),
                "section": sec["name"] if sec else "",
                "writable": writable,
                "read_only": read_only,
                "external": external,
                "declaration": declaration,
                "bitfield": bit_size is not None,
                "fully_resolved": fully_resolved,
                "agent_accessible": agent_accessible,
                "unresolved_reasons": reasons,
            })

    return variables, cu_count, dwarf_versions


def match_symbols(variables, symbols):
    by_addr = defaultdict(list)
    by_name = defaultdict(list)
    name_counts = Counter(v["name"] for v in variables if v["name"])
    for sym in symbols:
        by_addr[sym["address"]].append(sym)
        if sym["name"]:
            by_name[sym["name"]].append(sym)

    for var in variables:
        candidates = by_addr.get(var["address"], []) if var["address"] is not None else []
        if not candidates and var["name"]:
            candidates = by_name.get(var["name"], [])
        if candidates:
            candidates = sorted(
                candidates,
                key=lambda s: (s["name"] != var["name"], s["local_label"], s["address"]),
            )
            matched_symbol = candidates[0]
            var["symbol"] = matched_symbol

            # Some AC6 variables have an unsupported DWARF location expression but
            # still have a unique, named object symbol in .symtab. Use the symbol
            # table as a deterministic fallback for those variables.
            if (
                matched_symbol
                and var["address"] in (None, 0)
                and var["tag"] == "DW_TAG_variable"
                and var["name"]
                and len(candidates) == 1
                and name_counts[var["name"]] == 1
                and matched_symbol["alloc"]
                and not matched_symbol["local_label"]
            ):
                var["address"] = matched_symbol["address"]
                var["section"] = matched_symbol["section"]
                var["writable"] = matched_symbol["writable"]
                var["read_only"] = not matched_symbol["writable"]
                var["location_kind"] = "symbol_table"
                var["location_detail"] = "address recovered from .symtab"
                if var["size"] is None:
                    var["size"] = matched_symbol["size"]
                location_reasons = {
                    "missing", "location_list", "register", "stack",
                    "unsupported_expr", "zero_address",
                    "address_outside_alloc_sections", "address_in_non_alloc_section",
                }
                var["unresolved_reasons"] = [
                    reason for reason in var["unresolved_reasons"]
                    if reason not in location_reasons
                ]
                var["fully_resolved"] = not var["unresolved_reasons"]
                var["agent_accessible"] = bool(
                    var["fully_resolved"]
                    and var["writable"]
                    and not var["type"].get("const")
                    and not var["declaration"]
                )
        else:
            var["symbol"] = None

    die_by_addr = defaultdict(list)
    die_by_name = defaultdict(list)
    for var in variables:
        if var["address"] is not None:
            die_by_addr[var["address"]].append(var)
        if var["name"]:
            die_by_name[var["name"]].append(var)

    symbol_rows = []
    for sym in symbols:
        candidates = die_by_addr.get(sym["address"], [])
        if not candidates:
            candidates = die_by_name.get(sym["name"], [])
        candidates = [
            v for v in candidates
            if v["name"]
            and v["tag"] == "DW_TAG_variable"
            and v["address"] is not None
        ]
        candidates.sort(key=lambda v: (v["name"] != sym["name"], not v["fully_resolved"]))
        match = candidates[0] if candidates else None
        dwarf_size = match["type"].get("size") if match else None
        effective_size = dwarf_size if dwarf_size is not None else sym["size"]
        symbol_rows.append({
            **sym,
            "dwarf_match": bool(match),
            "dwarf_name": match["name"] if match else "",
            "dwarf_type": match["type"] if match else None,
            "dwarf_file": match["file"] if match else "",
            "dwarf_line": match["line"] if match else None,
            "effective_size": effective_size,
            "size_consistent": bool(dwarf_size is None or int(dwarf_size) == int(sym["size"])),
            "agent_accessible": bool(match and match["agent_accessible"] and sym["writable"] and not sym["local_label"]),
        })
    return symbol_rows


def pct(n, d):
    return round(100.0 * n / d, 3) if d else 0.0


def write_csv(path, rows, fields):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def flatten_type(type_info):
    if not type_info:
        return ""
    if type_info["kind"] == "qualifier":
        prefix = []
        if type_info.get("const"):
            prefix.append("const")
        if type_info.get("volatile"):
            prefix.append("volatile")
        return " ".join(prefix + [flatten_type(type_info.get("target"))]).strip()
    if type_info["kind"] == "typedef":
        return type_info.get("name") or flatten_type(type_info.get("target"))
    if type_info["kind"] == "pointer":
        return flatten_type(type_info.get("target")) + " *"
    if type_info["kind"] == "array":
        return f"{flatten_type(type_info.get('target'))}[{type_info.get('count') or '?'}]"
    return type_info.get("name") or type_info.get("kind")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--axf", required=True)
    map_group = parser.add_mutually_exclusive_group()
    map_group.add_argument("--map", dest="map_file")
    map_group.add_argument("--no-map", action="store_true")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    axf = Path(args.axf)
    map_file = Path(args.map_file) if args.map_file and not args.no_map else None
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    map_text = map_file.read_text(encoding="utf-8", errors="ignore") if map_file and map_file.is_file() else ""

    with axf.open("rb") as f:
        elf = ELFFile(f)
        sections = []
        for idx, sec in enumerate(elf.iter_sections()):
            sections.append({
                "index": idx,
                "name": sec.name,
                "type": sec["sh_type"],
                "addr": int(sec["sh_addr"]),
                "size": int(sec["sh_size"]),
                "flags": int(sec["sh_flags"]),
                "alloc": bool(sec["sh_flags"] & 2),
                "writable": bool(sec["sh_flags"] & 1),
            })

        map_regions = parse_map_regions(map_text)
        map_symbols = parse_map_symbols(map_text)
        sections.extend(map_regions)

        symbols = parse_symbols(elf, sections)
        variables, cu_count, dwarf_versions = parse_dwarf(elf, sections)
        for var in variables:
            if var["size"] is None and var["address"] in map_symbols:
                var["size"] = map_symbols[var["address"]]["size"]
        symbol_rows = match_symbols(variables, symbols)

    resolved = [v for v in variables if v["fully_resolved"]]
    accessible = [v for v in variables if v["agent_accessible"]]
    accessible_unique = []
    seen_addresses = set()
    for var in sorted(
        accessible,
        key=lambda v: (
            v["location_kind"] != "address",
            v["location_kind"] != "symbol_table",
            v["cu"],
            v["name"],
            v["address"] or 0,
        ),
    ):
        if var["address"] in seen_addresses:
            continue
        seen_addresses.add(var["address"])
        accessible_unique.append(var)

    unresolved = [v for v in variables if not v["fully_resolved"]]
    unresolved_named = [v for v in unresolved if v["name"]]
    reason_counts = Counter(reason for v in unresolved for reason in v["unresolved_reasons"])
    named_symbols = [s for s in symbol_rows if not s["local_label"]]
    matched_symbols = [s for s in named_symbols if s["dwarf_match"]]
    accessible_symbols = [s for s in named_symbols if s["agent_accessible"]]

    map_name_address_hits = sum(
        1
        for variable in accessible_unique
        if variable["address"] in map_symbols
        and map_symbols[variable["address"]]["name"] == variable["name"]
    )
    artifact_sha256 = sha256_file(axf)
    map_crosscheck_available = bool(map_symbols)

    address_index_variables = []
    file_scope_addressable = []
    seen_source_keys = set()
    direct_addressable_without_source = 0
    for variable in variables:
        if (
            variable["tag"] != "DW_TAG_variable"
            or not variable["name"]
            or variable["declaration"]
            or variable["location_kind"] != "address"
            or variable["address"] in (None, 0)
        ):
            continue
        if not variable["file"] or not variable["line"]:
            direct_addressable_without_source += 1
            continue
        source_key = (
            variable["file"].replace("\\", "/").lower(),
            variable["line"],
            variable["name"],
            variable["address"],
        )
        if source_key in seen_source_keys:
            continue
        seen_source_keys.add(source_key)
        address_index_variables.append(variable)
        if variable["scope"] == "global":
            file_scope_addressable.append(variable)

    summary = {
        "artifact": str(axf),
        "artifact_sha256": artifact_sha256,
        "map": str(map_file) if map_file else None,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "elf": {
            "class": elf.elfclass,
            "machine": elf["e_machine"],
            "type": elf["e_type"],
            "section_count": elf.num_sections(),
            "cu_count": cu_count,
            "dwarf_versions": dict(dwarf_versions),
        },
        "dwarf": {
            "variable_like_dies": len(variables),
            "named_variable_dies": sum(1 for v in variables if v["name"]),
            "address_resolved_dies": sum(1 for v in variables if v["address"] not in (None, 0)),
            "type_resolved_dies": sum(1 for v in variables if not v["type"].get("error") and v["type"].get("kind") != "unknown"),
            "fully_resolved_dies": len(resolved),
            "agent_accessible_dies": len(accessible),
            "agent_accessible_unique_variables": len(accessible_unique),
            "direct_dwarf_address_variables": sum(
                1 for v in variables
                if v["tag"] == "DW_TAG_variable"
                and v["name"]
                and not v["declaration"]
                and v["location_kind"] == "address"
                and v["address"] not in (None, 0)
            ),
            "address_index_variables": len(address_index_variables),
            "file_scope_address_variables": len(file_scope_addressable),
            "direct_address_variables_without_source_location": direct_addressable_without_source,
            "unresolved_named_dies": len(unresolved_named),
            "address_coverage_percent": pct(sum(1 for v in variables if v["address"] not in (None, 0)), len(variables)),
            "full_parse_coverage_percent": pct(len(resolved), len(variables)),
            "agent_accessible_coverage_percent": pct(len(accessible_unique), len(variables)),
            "unresolved_reason_counts": dict(reason_counts.most_common()),
        },
        "symbols": {
            "object_symbols_total": len(symbols),
            "named_object_symbols": len(named_symbols),
            "named_symbols_with_dwarf_match": len(matched_symbols),
            "named_symbols_with_dwarf_match_percent": pct(len(matched_symbols), len(named_symbols)),
            "agent_accessible_named_symbols": len(accessible_symbols),
            "agent_accessible_named_symbols_percent": pct(len(accessible_symbols), len(named_symbols)),
            "unresolved_named_symbols": len(named_symbols) - len(accessible_symbols),
        },
        "map_crosscheck": {
            "available": map_crosscheck_available,
            "accessible_name_and_address_matches_in_map": map_name_address_hits,
            "accessible_names_total": len(accessible_unique),
            "percent": pct(map_name_address_hits, len(accessible_unique)),
        },
    }

    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    var_fields = [
        "name", "address", "size", "type", "section", "writable", "read_only", "scope",
        "file", "line", "cu", "tag", "location_kind", "fully_resolved",
        "agent_accessible", "unresolved_reasons", "die_offset",
    ]
    var_rows = []
    for v in variables:
        row = dict(v)
        row["address"] = f"0x{v['address']:08X}" if v["address"] is not None else ""
        row["type"] = flatten_type(v["type"])
        row["unresolved_reasons"] = "|".join(v["unresolved_reasons"])
        var_rows.append(row)
    write_csv(out / "dwarf_variables.csv", var_rows, var_fields)

    sym_fields = [
        "name", "address", "size", "effective_size", "size_consistent", "bind", "section", "writable", "local_label",
        "dwarf_match", "dwarf_name", "dwarf_type", "dwarf_file", "dwarf_line", "agent_accessible",
    ]
    sym_rows = []
    for s in symbol_rows:
        row = dict(s)
        row["address"] = f"0x{s['address']:08X}"
        row["dwarf_type"] = flatten_type(s["dwarf_type"])
        sym_rows.append(row)
    write_csv(out / "symbol_variables.csv", sym_rows, sym_fields)
    (out / "symbol_variables.json").write_text(json.dumps(symbol_rows, ensure_ascii=False, indent=2), encoding="utf-8")

    unresolved_symbol_rows = []
    for row in sym_rows:
        if row["local_label"] or row["agent_accessible"]:
            continue
        reasons = []
        if not row["dwarf_match"]:
            reasons.append("no_dwarf_match")
        if not row["writable"]:
            reasons.append("read_only_section")
        if row["dwarf_match"] and not row["dwarf_type"]:
            reasons.append("type_unresolved")
        if not reasons:
            reasons.append("dwarf_not_agent_accessible")
        unresolved_symbol_rows.append({**row, "unresolved_reasons": "|".join(reasons)})
    write_csv(
        out / "unresolved_symbols.csv",
        unresolved_symbol_rows,
        sym_fields + ["unresolved_reasons"],
    )

    write_csv(out / "unresolved_variables.csv", [r for r in var_rows if not r["fully_resolved"]], var_fields)
    write_csv(
        out / "unresolved_named_variables.csv",
        [r for r in var_rows if r["name"] and not r["fully_resolved"]],
        var_fields,
    )

    accessible_sorted = sorted(accessible_unique, key=lambda v: (v["cu"], v["name"], v["address"] or 0))
    (out / "accessible_variables.json").write_text(json.dumps(accessible_sorted, ensure_ascii=False, indent=2), encoding="utf-8")

    file_scope_sorted = sorted(
        file_scope_addressable,
        key=lambda variable: (
            variable["file"].lower(),
            variable["line"] or 0,
            variable["name"],
            variable["address"],
        ),
    )
    write_csv(out / "file_scope_address_variables.csv", [
        {
            **variable,
            "address": f"0x{variable['address']:08X}",
            "type": flatten_type(variable["type"]),
            "unresolved_reasons": "|".join(variable["unresolved_reasons"]),
        }
        for variable in file_scope_sorted
    ], var_fields)
    (out / "file_scope_address_variables.json").write_text(
        json.dumps(file_scope_sorted, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    address_index_sorted = sorted(
        address_index_variables,
        key=lambda variable: (
            variable["file"].lower(),
            variable["line"] or 0,
            variable["name"],
            variable["address"],
        ),
    )
    write_csv(out / "address_index.csv", [
        {
            **variable,
            "address": f"0x{variable['address']:08X}",
            "type": flatten_type(variable["type"]),
            "unresolved_reasons": "|".join(variable["unresolved_reasons"]),
        }
        for variable in address_index_sorted
    ], var_fields)
    (out / "address_index.json").write_text(
        json.dumps({
            "schema_version": 1,
            "artifact": str(axf),
            "artifact_sha256": artifact_sha256,
            "variables": address_index_sorted,
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    lines = []
    lines.append("# ELF/AXF 变量解析报告")
    lines.append("")
    lines.append(f"- 分析文件：`{axf}`")
    lines.append(f"- MAP 文件：`{map_file}`" if map_file else "- MAP 文件：未提供")
    lines.append(f"- ELF：{elf.elfclass}-bit, {elf['e_machine']}, {elf['e_type']}")
    lines.append(f"- DWARF：v{','.join(map(str, dwarf_versions))}，编译单元 {cu_count}")
    lines.append("")
    lines.append("## 覆盖率汇总")
    lines.append("")
    lines.append("| 指标 | 数量 | 占比 |")
    lines.append("|---|---:|---:|")
    lines.append(f"| DWARF 变量/参数 DIE | {len(variables)} | 100% |")
    lines.append(f"| 成功解析固定地址 | {summary['dwarf']['address_resolved_dies']} | {summary['dwarf']['address_coverage_percent']}% |")
    lines.append(f"| 名称+地址+类型完整解析 | {len(resolved)} | {summary['dwarf']['full_parse_coverage_percent']}% |")
    lines.append(f"| Agent 可读写变量（按地址去重） | {len(accessible_unique)} | {summary['dwarf']['agent_accessible_coverage_percent']}% |")
    lines.append(f"| 直接 DWARF 地址变量 | {summary['dwarf']['direct_dwarf_address_variables']} | {pct(summary['dwarf']['direct_dwarf_address_variables'], len(variables))}% |")
    lines.append(f"| 可映射到源码的地址索引 | {len(address_index_variables)} | {pct(len(address_index_variables), len(variables))}% |")
    lines.append(f"| 文件作用域地址变量 | {len(file_scope_addressable)} | {pct(len(file_scope_addressable), len(variables))}% |")
    lines.append(f"| 有地址但缺少源码位置 | {direct_addressable_without_source} | {pct(direct_addressable_without_source, len(variables))}% |")
    lines.append(f"| 有名字但未完整解析 | {len(unresolved_named)} | {pct(len(unresolved_named), sum(1 for v in variables if v['name']))}% |")
    lines.append(f"| 命名对象符号 | {len(named_symbols)} | 100% |")
    lines.append(f"| 命名符号匹配到 DWARF | {len(matched_symbols)} | {summary['symbols']['named_symbols_with_dwarf_match_percent']}% |")
    lines.append(f"| 命名符号中 Agent 可读写 | {len(accessible_symbols)} | {summary['symbols']['agent_accessible_named_symbols_percent']}% |")
    lines.append(f"| 命名符号中未开放读写 | {len(named_symbols) - len(accessible_symbols)} | {pct(len(named_symbols) - len(accessible_symbols), len(named_symbols))}% |")
    if map_crosscheck_available:
        lines.append(f"| MAP 同名同址严格匹配 | {map_name_address_hits}/{len(accessible_unique)} | {summary['map_crosscheck']['percent']}% |")
    else:
        lines.append("| MAP 同名同址严格匹配 | 不可用 | 未提供有效 MAP 符号表 |")
    lines.append("")
    lines.append("## 未解析原因统计")
    lines.append("")
    lines.append("| 原因 | DIE 数量 |")
    lines.append("|---|---:|")
    for reason, count in reason_counts.most_common():
        lines.append(f"| `{reason}` | {count} |")
    lines.append("")
    lines.append("## 源码地址索引示例（最多 120 个）")
    lines.append("")
    lines.append("| 变量 | 地址 | 类型 | 大小 | 源文件 | 行号 |")
    lines.append("|---|---|---|---:|---|---:|")
    for v in address_index_sorted[:120]:
        lines.append(
            f"| `{v['name']}` | `0x{v['address']:08X}` | `{flatten_type(v['type'])}` | "
            f"{v['size'] or '?'} | `{v['file']}` | {v['line'] or '?'} |"
        )
    lines.append("")
    lines.append("## 命名对象符号未开放读写示例（最多 60 个）")
    lines.append("")
    lines.append("| 符号 | 地址 | 大小 | 区段 | 原因 |")
    lines.append("|---|---|---:|---|---|")
    for row in unresolved_symbol_rows[:60]:
        lines.append(
            f"| `{row['name']}` | `{row['address']}` | {row['size']} | `{row['section']}` | "
            f"`{row['unresolved_reasons']}` |"
        )
    lines.append("")
    lines.append("## 有名字但未完整解析的变量示例（最多 80 个）")
    lines.append("")
    lines.append("| 变量 | 类型 | 位置类型 | 原因 | 源文件 | 行号 |")
    lines.append("|---|---|---|---|---|---:|")
    for v in unresolved_named[:80]:
        lines.append(
            f"| `{v['name']}` | `{flatten_type(v['type'])}` | `{v['location_kind']}` | "
            f"`{','.join(v['unresolved_reasons'])}` | `{v['file']}` | {v['line'] or '?'} |"
        )
    lines.append("")
    lines.append("## 说明")
    lines.append("")
    lines.append("- 局部变量和函数参数大多位于寄存器或栈中，DWARF 有记录但没有固定地址，因此不计入 Agent 可读写变量。")
    lines.append("- `static` 文件作用域变量有固定地址，可以解析；函数内 `static` 也可以解析，但多任务共享需谨慎。")
    lines.append("- 只读变量（Flash/RO 段）可以解析和显示，但默认不开放写入。")
    lines.append("- 结构体成员、数组、枚举、typedef、指针均由 DWARF 解析；指针默认只显示地址，不自动解引用。")
    lines.append("- 少数 AC6 符号表 `st_size` 与 DWARF 类型尺寸不一致时，以 DWARF 类型尺寸为准；MAP 尺寸用于兜底。")
    lines.append("- 完整变量清单见 `accessible_variables.json`、`dwarf_variables.csv` 和 `symbol_variables.csv`。")
    lines.append("- 源码地址查看索引见 `address_index.json` 和 `address_index.csv`，包含全局变量及具有直接固定地址的函数内变量。")
    lines.append("- 文件作用域变量子集见 `file_scope_address_variables.json` 和 `file_scope_address_variables.csv`。")
    lines.append("- 全量变量表保留为 `dwarf_variables.csv`，分析器默认不再生成体积很大的 JSON 副本。")
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
