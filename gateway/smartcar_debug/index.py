"""Build and exchange the gateway's portable variable index."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
from hashlib import sha256
from io import BytesIO
import json
from pathlib import PurePosixPath
import re
import struct

from elftools.elf.elffile import ELFFile

from .analyze_elf import parse_dwarf

FORMAT = 1
PARSER = 1
MAX_VARIABLES = 20_000
MAX_ARTIFACT = 32 * 1024 * 1024
MAX_INDEX = 12 * 1024 * 1024
ENCODINGS = {"signed", "unsigned", "signed_char", "unsigned_char", "boolean", "float"}
NUMERIC_ENCODINGS = {"2": "boolean", "4": "float", "5": "signed", "6": "signed_char",
                     "7": "unsigned", "8": "unsigned_char"}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def digest(value):
    return sha256(canonical(value)).hexdigest()


@dataclass(frozen=True)
class Variable:
    key: str
    name: str
    file: str
    unit: str
    scope: str
    line: int
    address: int
    size: int
    encoding: str
    type_name: str
    section: str
    writable: bool
    readable: bool

    def encode(self, value, endian):
        if self.encoding == "float":
            import math
            value = float(value)
            if not math.isfinite(value):
                raise ValueError("需要有限浮点值")
            return struct.pack("<f" if endian == "little" else ">f", value)
        if self.encoding == "boolean":
            if str(value).lower() not in {"true", "false", "1", "0"}:
                raise ValueError("布尔值应为 true、false、1 或 0")
            value = int(str(value).lower() in {"true", "1"})
        else:
            value = int(value, 0) if isinstance(value, str) else value
            if type(value) is not int:
                raise ValueError("需要整数")
        return value.to_bytes(self.size, endian, signed=self.encoding.startswith("signed"))

    def decode(self, data, endian):
        if self.encoding == "float":
            import math
            value = struct.unpack("<f" if endian == "little" else ">f", data)[0]
            return value if math.isfinite(value) else None
        return int.from_bytes(data, endian, signed=self.encoding.startswith("signed"))


def _path(value):
    return str(value or "").replace("\\", "/")


def _portable_path(value, root):
    path = _path(value)
    if root and path.casefold().startswith(root.casefold() + "/"):
        path = path[len(root) + 1:]
    if path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        path = "/".join(PurePosixPath(path).parts[-4:]).lstrip("/")
        path = re.sub(r"^[A-Za-z]:/?", "", path)
    return "/".join(p for p in path.split("/") if p not in {"", ".", ".."})


def _sections(elf):
    return [
        dict(name=s.name, addr=int(s["sh_addr"]), size=int(s["sh_size"]),
             alloc=bool(s["sh_flags"] & 2), writable=bool(s["sh_flags"] & 1))
        for s in elf.iter_sections() if s["sh_flags"] & 2
    ]


def _build_id(elf):
    symtab = elf.get_section_by_name(".symtab")
    markers = symtab.get_symbol_by_name("smartcar_build_id") if symtab else None
    if not markers or len(markers) != 1:
        return None
    symbol = markers[0]
    if symbol["st_size"] != 16 or not isinstance(symbol["st_shndx"], int):
        return None
    section = elf.get_section(symbol["st_shndx"])
    offset = symbol["st_value"] - section["sh_addr"]
    if section["sh_flags"] & 1 or offset < 0 or offset + 16 > section["sh_size"]:
        return None
    marker = section.data()[offset:offset + 16]
    return marker.hex() if marker != bytes(16) else None


def _members(row, kind, name, address, limit, writable, depth=0):
    if not kind or depth > 8 or limit <= 0:
        return
    writable = writable and not kind.get("const")
    label = kind.get("name")
    while kind["kind"] in {"qualifier", "typedef"} and kind.get("target"):
        kind = kind["target"]
        writable = writable and not kind.get("const")
    size = kind.get("size")
    if not isinstance(size, int) or not 0 < size <= limit:
        return
    form = kind["kind"]
    if form == "struct":
        for member in kind["members"]:
            offset = member.get("offset")
            if not isinstance(offset, int) or offset < 0 or member.get("bit_size") is not None:
                continue
            yield from _members(row, member["type"], f"{name}.{member['name']}",
                                address + offset, size - offset, writable, depth + 1)
    elif form == "array" and kind.get("target") and kind.get("count"):
        step = kind["target"].get("size")
        if isinstance(step, int) and step > 0:
            for i in range(min(kind["count"], size // step, 256)):
                yield from _members(row, kind["target"], f"{name}[{i}]", address + i * step,
                                    step, writable, depth + 1)
    elif form in {"base", "enum"}:
        encoding = kind.get("encoding") or ""
        encoding = NUMERIC_ENCODINGS.get(encoding, encoding)
        readable = (size in {1, 2, 4} and address % size == 0 and encoding in ENCODINGS
                    and (encoding != "float" or size == 4))
        type_name = label or kind.get("name") or encoding
        identity = [row["file"], row["cu"], row["scope"], name, type_name, encoding, size]
        yield Variable(digest(identity)[:32], name, row["file"], row["cu"], row["scope"],
                       row["line"] or 0, address, size, encoding, type_name, row["section"],
                       bool(writable and readable), readable)


def parse_artifact(data):
    if len(data) > MAX_ARTIFACT:
        raise ValueError("ELF/AXF 超出大小限制")
    elf = ELFFile(BytesIO(data))
    if elf["e_type"] != "ET_EXEC" or not elf.has_dwarf_info(strict=True):
        raise ValueError("需要包含 DWARF 的已链接 ELF/AXF")
    sections = _sections(elf)
    rows, _, _ = parse_dwarf(elf, sections)
    by_key = {}
    source = [row for row in rows if row["tag"] == "DW_TAG_variable" and row["fully_resolved"]
              and row["location_kind"] == "address" and row["file"] and row["line"]]
    paths = [_path(row["file"]).split("/")[:-1] for row in source]
    prefix = []
    for column in zip(*paths):
        if len(set(column)) != 1:
            break
        prefix.append(column[0])
    root = "/".join(prefix)
    for row in source:
        address, size = row["address"], row["size"]
        section = next((s for s in sections if s["name"] == row["section"]
                        and s["addr"] <= address < s["addr"] + s["size"]), None)
        if not section or not isinstance(size, int) or size > section["addr"] + section["size"] - address:
            continue
        row = dict(row, file=_portable_path(row["file"], root), cu=_portable_path(row["cu"], root))
        for variable in _members(row, row["type"], row["name"], address, size, section["writable"]):
            if variable.key in by_key and by_key[variable.key] != variable:
                by_key[variable.key] = None
            else:
                by_key[variable.key] = variable
            if len(by_key) > MAX_VARIABLES:
                raise ValueError("可寻址变量超出索引限制")
    variables = [v for v in by_key.values() if v]
    repeated = Counter((v.address, v.size) for v in variables)
    fields = []
    for variable in sorted(variables, key=lambda v: (v.file, v.name, v.key)):
        row = asdict(variable)
        if repeated[(variable.address, variable.size)] > 1:
            row["writable"] = False
        fields.append(row)
    document = dict(format=FORMAT, parser=PARSER, artifact=sha256(data).hexdigest(), build_id=_build_id(elf),
                    arch=elf["e_machine"], bits=elf.elfclass, endian="little" if elf.little_endian else "big",
                    variables=fields)
    return dict(document, digest=digest(document))


def validate_index(value):
    keys = {"format", "parser", "artifact", "build_id", "arch", "bits", "endian", "variables", "digest"}
    if not isinstance(value, dict) or set(value) != keys or value["format"] != FORMAT or value["parser"] != PARSER:
        raise ValueError("索引格式或解析器版本不支持")
    if not isinstance(value["variables"], list) or len(value["variables"]) > MAX_VARIABLES:
        raise ValueError("索引变量数量无效")
    if value["bits"] not in {32, 64} or value["endian"] not in {"little", "big"}:
        raise ValueError("索引字节序或地址宽度无效")
    for name, length in (("artifact", 64), ("build_id", 32), ("digest", 64)):
        part = value[name]
        if name == "build_id" and part is None:
            continue
        if not isinstance(part, str) or not re.fullmatch(f"[0-9a-f]{{{length}}}", part):
            raise ValueError("索引标识无效")
    if not isinstance(value["arch"], str) or not re.fullmatch(r"EM_[A-Za-z0-9_]+", value["arch"]):
        raise ValueError("目标架构无效")
    seen = set()
    writable = []
    for row in value["variables"]:
        try:
            var = Variable(**row)
        except (ValueError, TypeError) as exc:
            raise ValueError("变量字段无效") from exc
        strings = (var.key, var.file, var.unit, var.name, var.scope, var.encoding, var.type_name, var.section)
        if any(not isinstance(item, str) or len(item) > 1024 for item in strings):
            raise ValueError("变量元数据无效")
        if any(path != _portable_path(path, "") for path in (var.file, var.unit)):
            raise ValueError("索引包含非项目相对路径")
        if (not re.fullmatch("[0-9a-f]{32}", var.key) or var.key in seen or type(var.size) is not int
                or type(var.address) is not int or not 0 < var.address < var.address + var.size <= 1 << value["bits"]
                or type(var.line) is not int or var.line < 0
                or type(var.writable) is not bool or type(var.readable) is not bool):
            raise ValueError("变量身份、地址或权限无效")
        if var.readable and (var.size not in {1, 2, 4} or var.address % var.size
                             or var.encoding not in ENCODINGS or (var.encoding == "float" and var.size != 4)):
            raise ValueError("变量类型不支持标量访问")
        if var.writable:
            if not var.readable:
                raise ValueError("不可读变量不能写入")
            writable.append((var.address, var.address + var.size))
        seen.add(var.key)
    writable.sort()
    if any(a[1] > b[0] for a, b in zip(writable, writable[1:])):
        raise ValueError("索引的可写变量重叠")
    document = {k: v for k, v in value.items() if k != "digest"}
    if len(canonical(document)) > MAX_INDEX or digest(document) != value["digest"]:
        raise ValueError("索引大小或内容摘要无效")
    return value
