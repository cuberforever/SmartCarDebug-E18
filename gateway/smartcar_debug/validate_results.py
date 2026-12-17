#!/usr/bin/env python3
"""Independent consistency checks for the generated ELF analysis results."""
from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
import re
import argparse
from elftools.elf.elffile import ELFFile


ROOT = Path(__file__).resolve().parent
DEFAULT_RESULT = ROOT / "result_ac6_6_24"


def load(result_dir, name):
    return json.loads((result_dir / name).read_text(encoding="utf-8"))


def csv_rows(result_dir, name):
    with (result_dir / name).open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--result", default=str(DEFAULT_RESULT))
    args = parser.parse_args(argv)
    result_dir = Path(args.result)

    summary = load(result_dir, "summary.json")
    accessible = load(result_dir, "accessible_variables.json")
    global_file_name = (
        "file_scope_address_variables.json"
        if (result_dir / "file_scope_address_variables.json").is_file()
        else "application_global_variables.json"
    )
    address_file_name = (
        "address_index.json"
        if (result_dir / "address_index.json").is_file()
        else "application_address_index.json"
    )
    global_csv_name = global_file_name.removesuffix(".json") + ".csv"
    address_csv_name = address_file_name.removesuffix(".json") + ".csv"
    global_variables = load(result_dir, global_file_name)
    address_index_data = load(result_dir, address_file_name)
    address_index = address_index_data["variables"]
    symbols = load(result_dir, "symbol_variables.json")
    dwarf_rows = csv_rows(result_dir, "dwarf_variables.csv")
    map_path = Path(summary["map"]) if summary.get("map") else None
    map_text = (
        map_path.read_text(encoding="utf-8", errors="ignore")
        if map_path and map_path.is_file()
        else ""
    )
    axf_path = Path(summary["artifact"])
    actual_artifact_sha256 = hashlib.sha256(axf_path.read_bytes()).hexdigest()
    with axf_path.open("rb") as axf_stream:
        elf = ELFFile(axf_stream)
        elf_sections = list(elf.iter_sections())
        symtab = elf.get_section_by_name(".symtab")
        symbols_by_name_address = {}
        if symtab:
            for symbol in symtab.iter_symbols():
                if symbol["st_info"]["type"] != "STT_OBJECT":
                    continue
                key = (symbol.name, int(symbol["st_value"]))
                section_index = symbol["st_shndx"]
                section_info = None
                if isinstance(section_index, int):
                    section = elf_sections[section_index]
                    section_info = {
                        "name": section.name,
                        "writable": bool(int(section["sh_flags"]) & 1),
                    }
                symbols_by_name_address.setdefault(key, []).append(section_info)
    map_by_address = {}
    map_pattern = re.compile(
        r"^\s*(\S+)\s+(0x[0-9a-fA-F]+)\s+(?:Data|Code|Thumb Code|Section)\s+(\d+)\s+",
        re.MULTILINE,
    )
    for match in map_pattern.finditer(map_text):
        map_by_address[int(match.group(2), 16)] = match.group(1)

    checks = {}
    checks["accessible_set_nonempty"] = bool(accessible)
    checks["source_address_index_nonempty"] = bool(address_index)
    checks["all_accessible_have_nonzero_address"] = all(
        v.get("address") not in (None, 0) for v in accessible
    )
    checks["all_accessible_have_name_and_type"] = all(
        v.get("name") and v.get("type") and v["type"].get("kind") for v in accessible
    )
    checks["accessible_addresses_unique"] = len({v["address"] for v in accessible}) == len(accessible)
    strict_map_matches = sum(
        map_by_address.get(int(v["address"])) == v["name"]
        for v in accessible
        if v.get("address") is not None
    )
    checks["strict_map_matches_present"] = not map_by_address or strict_map_matches > 0
    checks["address_index_artifact_hash_matches_file"] = (
        address_index_data.get("artifact_sha256") == actual_artifact_sha256
    )
    checks["global_rows_are_file_scope_direct_addresses"] = all(
        v.get("scope") == "global"
        and v.get("location_kind") == "address"
        and v.get("address") not in (None, 0)
        and v.get("name")
        for v in global_variables
    )
    checks["global_rows_have_source_locations"] = all(
        v.get("file") and v.get("line") for v in global_variables
    )
    checks["address_index_contains_only_fixed_addresses"] = all(
        v.get("scope") in ("global", "function")
        and v.get("location_kind") == "address"
        and v.get("address") not in (None, 0)
        for v in address_index
    )
    checks["address_index_has_symbol_crosschecks"] = bool(symbols_by_name_address)
    symbol_section_checks = []
    exact_symbol_matches = 0
    for variable in address_index:
        candidates = symbols_by_name_address.get(
            (variable["name"], int(variable["address"])), []
        )
        if not candidates:
            continue
        exact_symbol_matches += 1
        symbol_section_checks.append(
            any(
                section is not None
                and section["name"] == variable["section"]
                and section["writable"] == bool(variable["writable"])
                for section in candidates
            )
        )
    checks["matching_symbols_agree_on_section_and_writability"] = all(symbol_section_checks)
    function_scope_rows = [v for v in address_index if v.get("scope") == "function"]
    static_declaration_checks = []
    for variable in function_scope_rows:
        source_lines = Path(variable["file"]).read_text(
            encoding="utf-8", errors="ignore"
        ).splitlines()
        declaration_line = source_lines[int(variable["line"]) - 1]
        static_declaration_checks.append(
            bool(re.search(r"\bstatic\b", declaration_line))
        )
    checks["current_function_scope_rows_are_static_declarations"] = all(
        static_declaration_checks
    )
    source_lines_by_file = {}
    for variable in address_index:
        file_path = Path(variable["file"])
        cache_key = str(file_path).lower()
        if cache_key not in source_lines_by_file:
            source_lines_by_file[cache_key] = file_path.read_text(
                encoding="utf-8", errors="ignore"
            ).splitlines()
    source_location_checks = []
    for variable in address_index:
        source_lines = source_lines_by_file[str(Path(variable["file"])).lower()]
        line_number = int(variable["line"])
        first_line = max(0, line_number - 1)
        last_line = min(len(source_lines), first_line + 8)
        escaped_name = re.escape(variable["name"])
        name_pattern = re.compile(
            rf"(?<![A-Za-z0-9_$]){escaped_name}(?![A-Za-z0-9_$])"
        )
        source_location_checks.append(
            any(name_pattern.search(line) for line in source_lines[first_line:last_line])
        )
    checks["every_address_index_line_resolves_near_its_variable"] = all(source_location_checks)
    global_source_keys = {
        (v["file"].replace("\\", "/").lower(), v["line"], v["name"], v["address"])
        for v in global_variables
    }
    checks["file_scope_rows_are_deduplicated"] = len(global_source_keys) == len(global_variables)
    dwarf_summary = summary["dwarf"]
    global_count = dwarf_summary.get(
        "file_scope_address_variables",
        dwarf_summary.get("application_global_scope_addressable_variables"),
    )
    address_count = dwarf_summary.get(
        "address_index_variables",
        dwarf_summary.get("application_address_index_variables"),
    )
    checks["summary_counts_match_json"] = (
        summary["dwarf"]["agent_accessible_unique_variables"] == len(accessible)
        and global_count == len(global_variables)
        and address_count == len(address_index)
        and address_index_data["schema_version"] == 1
        and address_index_data["artifact"] == summary["artifact"]
        and address_index_data["artifact_sha256"] == summary["artifact_sha256"]
        and summary["dwarf"]["variable_like_dies"] == len(dwarf_rows)
        and summary["symbols"]["object_symbols_total"] == len(symbols)
    )
    checks["csv_counts_match_json"] = (
        len(csv_rows(result_dir, global_csv_name)) == len(global_variables)
        and len(csv_rows(result_dir, address_csv_name)) == len(address_index)
        and len(csv_rows(result_dir, "symbol_variables.csv")) == len(symbols)
        and len(dwarf_rows) == summary["dwarf"]["variable_like_dies"]
    )

    source_samples = []
    for var in address_index[:: max(1, len(address_index) // 25)][:25]:
        source = Path(var["file"])
        line = var.get("line")
        source_lines = source_lines_by_file.get(str(source).lower(), [])
        ok = bool(source.exists() and line and 1 <= int(line) <= len(source_lines))
        source_samples.append({
            "name": var["name"],
            "file": var["file"],
            "line": line,
            "valid": ok,
        })
    checks["source_line_samples_valid"] = all(item["valid"] for item in source_samples)

    size_mismatches = []
    for sym in symbols:
        if not sym.get("dwarf_match") or not sym.get("dwarf_type"):
            continue
        dwarf_size = sym["dwarf_type"].get("size")
        if dwarf_size is not None and int(sym["size"]) != int(dwarf_size):
            size_mismatches.append({
                "name": sym["name"],
                "symbol_size": sym["size"],
                "dwarf_size": dwarf_size,
                "effective_size": sym.get("effective_size"),
            })
    all_accessible_have_effective_size = all(
        v.get("size") is not None and int(v["size"]) > 0 for v in accessible
    )

    accessible_ranges = sorted(
        (
            int(variable["address"]),
            int(variable["size"]),
            variable["name"],
            variable.get("file", ""),
            variable.get("line"),
        )
        for variable in accessible
        if variable.get("address") is not None and variable.get("size")
    )
    range_overlaps = []
    for index, first in enumerate(accessible_ranges):
        for second in accessible_ranges[index + 1:]:
            if second[0] >= first[0] + first[1]:
                break
            range_overlaps.append({
                "first": {"name": first[2], "address": hex(first[0]), "size": first[1]},
                "second": {"name": second[2], "address": hex(second[0]), "size": second[1]},
                "overlap_bytes": first[0] + first[1] - second[0],
            })

    report = {
        "passed": all(checks.values()),
        "checks": checks,
        "counts": {
            "accessible": len(accessible),
            "file_scope_addressable": len(global_variables),
            "source_address_index": len(address_index),
            "named_symbols": summary["symbols"]["named_object_symbols"],
            "matched_symbols": summary["symbols"]["named_symbols_with_dwarf_match"],
            "accessible_symbols": summary["symbols"]["agent_accessible_named_symbols"],
            "strict_map_name_address_matches": strict_map_matches if map_by_address else None,
            "map_crosscheck_available": bool(map_by_address),
            "address_index_exact_symbol_matches": exact_symbol_matches,
            "address_index_without_exact_named_symbol": len(address_index) - exact_symbol_matches,
        },
        "source_samples": source_samples,
        "type_size_coverage": all_accessible_have_effective_size,
        "interval_overlap_check": {
            "overlap_count": len(range_overlaps),
            "overlaps": range_overlaps,
            "overlap_free": not range_overlaps,
        },
        "size_mismatches": size_mismatches,
        "size_mismatch_note": "AC6 .symtab st_size anomalies; DWARF type size is used as effective_size.",
    }
    (result_dir / "validation.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
