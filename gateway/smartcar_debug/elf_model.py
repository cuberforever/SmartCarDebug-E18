"""ELF/DWARF variable model used by the ELF/AXF analysis script."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from elftools.dwarf.dwarf_expr import DWARFExprParser


ENCODING_NAMES = {
    "DW_ATE_address": "address",
    "DW_ATE_boolean": "boolean",
    "DW_ATE_complex_float": "complex_float",
    "DW_ATE_float": "float",
    "DW_ATE_signed": "signed",
    "DW_ATE_signed_char": "signed_char",
    "DW_ATE_unsigned": "unsigned",
    "DW_ATE_unsigned_char": "unsigned_char",
    "DW_ATE_lo_string": "string",
}


def text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def attr(die, name, default=None):
    item = die.attributes.get(name)
    return item.value if item is not None else default


def die_name(die) -> str:
    return text(attr(die, "DW_AT_name") or attr(die, "DW_AT_linkage_name"))


def get_type_die(die):
    if die is None or "DW_AT_type" not in die.attributes:
        return None
    return die.get_DIE_from_attribute("DW_AT_type")


def resolve_member_offset(value, address_size: int) -> int:
    if isinstance(value, int):
        return value
    if isinstance(value, (bytes, bytearray, list)):
        data = bytes(value)
        if not data:
            return 0
        # Member locations are usually DW_OP_plus_uconst <uleb128>.
        if data[0] == 0x23:
            result = 0
            shift = 0
            for byte in data[1:]:
                result |= (byte & 0x7F) << shift
                if not byte & 0x80:
                    return result
                shift += 7
            return result
        # Fall back to a small ULEB128 decoder for older producers.
        result = 0
        shift = 0
        for byte in data:
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7
        return result
    return 0


@dataclass
class TypeInfo:
    kind: str
    name: str = ""
    size: int | None = None
    encoding: str | None = None
    const: bool = False
    volatile: bool = False
    target: "TypeInfo | None" = None
    count: int | None = None
    members: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "name": self.name,
            "size": self.size,
            "encoding": self.encoding,
            "const": self.const,
            "volatile": self.volatile,
            "target": self.target.to_dict() if self.target else None,
            "count": self.count,
            "members": self.members,
            "error": self.error,
        }


class TypeResolver:
    def __init__(self, dwarf):
        self.dwarf = dwarf
        self.cache: dict[tuple[int, int], TypeInfo] = {}

    def resolve(self, die, depth: int = 0) -> TypeInfo:
        if die is None:
            return TypeInfo("unknown", error="missing type")
        if depth > 8:
            return TypeInfo("unknown", error="type nesting too deep")

        key = (id(die.cu), die.offset)
        if key in self.cache:
            return self.cache[key]

        tag = die.tag
        name = die_name(die)
        size = attr(die, "DW_AT_byte_size")

        if tag == "DW_TAG_base_type":
            info = TypeInfo(
                "base",
                name=name,
                size=size,
                encoding=ENCODING_NAMES.get(text(attr(die, "DW_AT_encoding")), text(attr(die, "DW_AT_encoding"))),
            )
        elif tag in ("DW_TAG_const_type", "DW_TAG_volatile_type", "DW_TAG_restrict_type"):
            target = self.resolve(get_type_die(die), depth + 1)
            info = TypeInfo(
                "qualifier",
                name=tag.removeprefix("DW_TAG_").removesuffix("_type").lower(),
                size=target.size,
                const=(tag == "DW_TAG_const_type" or target.const),
                volatile=(tag == "DW_TAG_volatile_type" or target.volatile),
                target=target,
            )
        elif tag == "DW_TAG_typedef":
            target = self.resolve(get_type_die(die), depth + 1)
            info = TypeInfo("typedef", name=name, size=target.size, target=target,
                            const=target.const, volatile=target.volatile)
        elif tag == "DW_TAG_pointer_type":
            target = self.resolve(get_type_die(die), depth + 1)
            info = TypeInfo("pointer", name=name, size=size or 4, target=target)
        elif tag in ("DW_TAG_structure_type", "DW_TAG_union_type", "DW_TAG_class_type"):
            info = TypeInfo("struct" if tag != "DW_TAG_union_type" else "union",
                            name=name, size=size)
            for child in die.iter_children():
                if child.tag != "DW_TAG_member":
                    continue
                member_type = self.resolve(get_type_die(child), depth + 1)
                offset = resolve_member_offset(attr(child, "DW_AT_data_member_location"), die.cu.header.address_size)
                info.members.append({
                    "name": die_name(child) or f"<anonymous@{offset:#x}>",
                    "offset": offset,
                    "type": member_type.to_dict(),
                    "bit_size": attr(child, "DW_AT_bit_size"),
                    "bit_offset": attr(child, "DW_AT_data_bit_offset", attr(child, "DW_AT_bit_offset")),
                })
        elif tag == "DW_TAG_array_type":
            element = self.resolve(get_type_die(die), depth + 1)
            dimensions = []
            for child in die.iter_children():
                if child.tag != "DW_TAG_subrange_type":
                    continue
                direct_count = attr(child, "DW_AT_count")
                upper = attr(child, "DW_AT_upper_bound")
                lower = attr(child, "DW_AT_lower_bound") or 0
                if isinstance(direct_count, int):
                    dimensions.append(direct_count)
                elif isinstance(upper, int):
                    dimensions.append(upper - lower + 1)
            count = None
            if dimensions:
                count = 1
                for dimension in dimensions:
                    count *= dimension
            if size is None and count is not None and element.size is not None:
                size = count * element.size
            info = TypeInfo("array", name=name, size=size, target=element, count=count)
        elif tag == "DW_TAG_enumeration_type":
            info = TypeInfo("enum", name=name, size=size,
                            encoding="signed" if size and size <= 4 else "unknown")
        elif tag in ("DW_TAG_subroutine_type", "DW_TAG_subprogram"):
            info = TypeInfo("function", name=name, size=size)
        else:
            info = TypeInfo(tag.removeprefix("DW_TAG_").lower(), name=name, size=size,
                            error=f"unsupported type tag {tag}")

        self.cache[key] = info
        return info


@dataclass
class LocationInfo:
    address: int | None
    kind: str
    detail: str


def resolve_location(die, cu, expr_parser: DWARFExprParser) -> LocationInfo:
    item = die.attributes.get("DW_AT_location")
    if item is None:
        return LocationInfo(None, "missing", "no DW_AT_location")

    value = item.value
    if item.form == "DW_FORM_addr":
        return LocationInfo(int(value), "address", "DW_FORM_addr")

    if isinstance(value, int):
        return LocationInfo(None, "location_list", "DW_FORM_sec_offset points into .debug_loc")

    try:
        expr = expr_parser.parse_expr(bytes(value))
    except Exception as exc:
        return LocationInfo(None, "parse_error", str(exc))

    ops = [op.op_name for op in expr]
    if len(expr) == 1 and expr[0].op_name == "DW_OP_addr":
        return LocationInfo(int(expr[0].args[0]), "address", "DW_OP_addr")
    if len(expr) == 1 and expr[0].op_name == "DW_OP_addrx":
        try:
            address = cu.dwarfinfo.get_addr(cu, int(expr[0].args[0]))
        except Exception as exc:
            return LocationInfo(None, "parse_error", str(exc))
        return LocationInfo(int(address), "address", "DW_OP_addrx")
    if len(expr) == 2 and expr[0].op_name == "DW_OP_addr" and expr[1].op_name == "DW_OP_stack_value":
        return LocationInfo(None, "value_expression", "DW_OP_addr + DW_OP_stack_value")
    if any(op.startswith("DW_OP_reg") for op in ops):
        return LocationInfo(None, "register", ",".join(ops))
    if any(op.startswith("DW_OP_fbreg") or op.startswith("DW_OP_breg") for op in ops):
        return LocationInfo(None, "stack", ",".join(ops))
    return LocationInfo(None, "unsupported_expr", ",".join(ops))
