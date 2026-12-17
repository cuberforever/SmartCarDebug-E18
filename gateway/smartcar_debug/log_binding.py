"""Associate source LOG call sites with an explicitly selected linked artifact."""

from __future__ import annotations

from collections import Counter, defaultdict
from hashlib import md5, sha256
from io import BytesIO
import os
from pathlib import Path

from elftools.dwarf.dwarf_expr import DWARFExprParser
from elftools.elf.elffile import ELFFile

from .analyze_elf import source_location
from .elf_model import attr, resolve_location, text
from .index import MAX_ARTIFACT, _build_id
from .log_index import discover, file_key


def _source_path(name, directory):
    native = os.path.normpath(name.replace("\\", "/"))
    if not Path(native).is_absolute():
        native = os.path.normpath(os.path.join(directory, native))
    return Path(native)


def _compiled_sites(elf):
    if not elf.has_dwarf_info(strict=True):
        return
    dwarf = elf.get_dwarf_info()
    for cu in dwarf.iter_CUs():
        program = dwarf.line_program_for_CU(cu)
        if program is None:
            continue
        directory = text(attr(cu.get_top_DIE(), "DW_AT_comp_dir"))
        files = program.header.get("file_names") or ()
        parser = DWARFExprParser(cu.structs)
        for die in cu.iter_DIEs():
            if die.tag != "DW_TAG_variable" or attr(die, "DW_AT_name") != b"agent_log_site":
                continue
            type_die = die.get_DIE_from_attribute("DW_AT_type") if "DW_AT_type" in die.attributes else None
            if type_die is None or attr(type_die, "DW_AT_name") != b"agent_log_site_t":
                continue
            name, line = source_location(die, cu, dwarf)
            location = resolve_location(die, cu, parser)
            if not name or not line or not location.address:
                continue
            position = attr(die, "DW_AT_decl_file")
            file_hash = None
            if isinstance(position, int) and 0 <= position < len(files):
                digest = bytes(files[position].get("DW_LNCT_MD5") or ())
                if len(digest) == 16 and any(digest):
                    file_hash = digest
            yield _source_path(name, directory), line, file_hash


def bind(root: Path, sources: dict[str, bytes], artifact: bytes) -> dict:
    if len(artifact) > MAX_ARTIFACT:
        raise ValueError("ELF/AXF 超出大小限制")
    elf = ELFFile(BytesIO(artifact))
    if elf["e_type"] != "ET_EXEC":
        raise ValueError("日志绑定需要已链接的固件 ELF/AXF")
    index = discover(sources)
    index.update(format="smartcar-log-index", binding="dwarf5", build_id=_build_id(elf),
                 artifact_sha256=sha256(artifact).hexdigest())

    locations = defaultdict(list)
    owners = defaultdict(set)
    runtime = Counter()
    for path, line, checksum in _compiled_sites(elf):
        key = file_key(path.name)
        runtime[key, line] += 1
        owners[key].add(path)
        if path.is_relative_to(root):
            locations[path.relative_to(root), line].append(checksum)

    source_hashes = {Path(name): md5(data, usedforsecurity=False).digest() for name, data in sources.items()}
    for site in index["sites"]:
        key, line, source = site["file_key"], site["line"], Path(site["source"])
        proofs = locations[source, line]
        issues = site["issues"]
        if not index["build_id"]:
            issues.append("missing_build_id")
        if not proofs:
            issues.append("not_emitted_in_artifact")
        elif len(proofs) != 1 or len(owners[key]) != 1 or runtime[key, line] != 1:
            issues.append("ambiguous_compiled_location")
        elif proofs[0] is None:
            issues.append("missing_compiled_source_checksum")
        elif source_hashes.get(source) != proofs[0]:
            issues.append("compiled_source_differs")
        else:
            issues[:] = [issue for issue in issues if issue not in {"header_expansion", "conditional_compilation"}]
        site["eligible"] = not any(issue != "ambiguous_stable_binding" for issue in issues)
    return index
