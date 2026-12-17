"""Excel (.xlsx) export and optional guarded import for variable annotations.

This module is a **PC-side tool prototype**, not wired into the gateway app,
HTTP routes, web/VS Code UI or MCP.  It never opens a serial port, contacts an
MCU/Edge, reads secrets or calls an external model.  All persistence goes
through :class:`smartcar_debug.annotations.VariableAnnotations` public methods;
this module does not execute SQL against SQLite and does not modify
``annotations.py`` or any gateway table directly.

Runtime dependencies are Python's standard library only (``zipfile`` +
``xml.etree.ElementTree``).  ``openpyxl`` is intentionally *not* required by
production code; tests may optionally use it to check Excel interoperability.

Workbook layout (``FORMAT_VERSION = 1``)
----------------------------------------
* ``Annotations``: one row per exported annotation, columns
  ``build_id, var_key, name, file, type, size, display_name, description, unit,
  range, enum_labels, tags, provenance, confidence, author, updated_at,
  revision``.
* ``Variables``: one row per indexed variable (unannotated variables are listed
  with blank annotation columns) plus orphan annotations (variable metadata
  blank).  Annotation columns mirror the readable serialization above.
* ``Meta``: ``key`` / ``value`` rows recording format version, export time,
  selected build, filter conditions and counts.

Readable cell formats
---------------------
* ``range``: ``min..max``, ``min..`` or ``..max`` (blank = no range).
* ``enum_labels``: ``0=IDLE; 1=RUN`` (``;``/``=``/``\\`` escaped with ``\\``).
* ``tags``: comma separated (``,``/``\\`` escaped with ``\\``).
* ``updated_at``: ISO-8601 UTC string, e.g. ``2026-12-16T10:00:00.000Z``.
* ``confidence``: 0..1 number or blank.

Import safety
-------------
``import_xlsx`` is dry-run by default and returns a preview/conflict report
without writing anything.  With ``apply=True`` each non-conflicting row is
passed to ``VariableAnnotations.upsert`` with ``expected_revision`` and the
caller-provided ``force`` flag.  Conflicts are reported and skipped (never
written and never force-overwritten automatically).  Workbook formulas,
external links, macros, encrypted archives and XML DOCTYPE/ENTITY content are
rejected; nothing from the workbook is executed.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
import io
import json
import math
import os
from pathlib import Path
import posixpath
import re
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile

from . import annotations as _annotations
from .annotations import (
    ANNOTATION_FIELDS,
    AnnotationConflict,
    AnnotationValidationError,
    PROVENANCES,
    VariableAnnotations,
)


FORMAT_VERSION = 1
SHEET_ANNOTATIONS = "Annotations"
SHEET_VARIABLES = "Variables"
SHEET_META = "Meta"

ANNOTATION_COLUMNS = (
    "build_id", "var_key", "name", "file", "type", "size",
    "display_name", "description", "unit", "range", "enum_labels", "tags",
    "provenance", "confidence", "author", "updated_at", "revision",
)
ANNOTATION_SHEET_COLUMNS = ANNOTATION_COLUMNS
VARIABLE_COLUMNS = (
    "build_id", "var_key", "name", "file", "type", "size", "scope", "line",
    "address", "encoding", "section", "writable", "readable", "annotated",
    "display_name", "description", "unit", "range", "enum_labels", "tags",
    "provenance", "confidence", "author", "updated_at", "revision",
)
META_COLUMNS = ("key", "value")

FLAG_TOKENS = (
    "annotated", "unannotated", "orphan", "writable", "readable", *PROVENANCES,
)

MAX_XLSX_FILE_BYTES = 32 * 1024 * 1024
MAX_ZIP_ENTRIES = 512
MAX_ZIP_UNCOMPRESSED = 64 * 1024 * 1024
MAX_XML_BYTES = 32 * 1024 * 1024
MAX_IMPORT_ROWS = 50_000
MAX_IMPORT_CELLS = 2_000_000
MAX_EXCEL_CELL_TEXT = 32_767
MAX_ERRORS = 500

_NUMBER_RE = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?"
_NUMBER_RE_FULL = re.compile(r"^" + _NUMBER_RE + r"$")
_INT_RE_FULL = re.compile(r"^[+-]?\d+$")
_RANGE_RE = re.compile(
    r"^\s*(" + _NUMBER_RE + r")?\s*\.\.\s*(" + _NUMBER_RE + r")?\s*$"
)
_UPDATED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?Z$")
_CELL_REF_RE = re.compile(r"^([A-Za-z]{1,3})([1-9]\d*)$")
_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


class AnnotationIOError(Exception):
    """Base class for annotation Excel I/O errors."""


class AnnotationFileError(AnnotationIOError):
    """Corrupt/unsupported/unsafe xlsx archive or file access error."""


class AnnotationImportError(AnnotationIOError, ValueError):
    """Workbook schema or row validation failed; ``errors`` lists details."""

    def __init__(self, message, errors=None):
        super().__init__(message)
        self.errors = list(errors or [])


# ---------------------------------------------------------------------------
# Readable value serialization / parsing
# ---------------------------------------------------------------------------


def _number_text(value):
    if isinstance(value, bool):
        raise ValueError("布尔值不是有限数字")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("数字必须是有限值")
        return repr(value)
    raise ValueError("数字必须是整数或浮点数")


def serialize_range(value):
    """Serialize ``{min, max}`` to a readable ``min..max`` cell string."""

    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("range 必须是映射或 null")
    if not value:
        return None
    low, high = value.get("min"), value.get("max")
    left = _number_text(low) if low is not None else ""
    right = _number_text(high) if high is not None else ""
    return f"{left}..{right}"


def parse_range_text(text):
    """Parse a readable range cell back into a validated ``{min,max}`` or ``None``."""

    if text is None:
        return None
    if not isinstance(text, str):
        raise ValueError("range 必须是可读范围字符串，如 -5..5 或 0..")
    if not text.strip():
        return None
    match = _RANGE_RE.match(text)
    if not match or (match.group(1) is None and match.group(2) is None):
        raise ValueError("range 格式应为 min..max、min.. 或 ..max（如 -5..5）")
    result = {}
    for name, literal in (("min", match.group(1)), ("max", match.group(2))):
        if literal is None:
            continue
        if _INT_RE_FULL.match(literal):
            number = int(literal)
        else:
            number = float(literal)
        if isinstance(number, float) and not math.isfinite(number):
            raise ValueError("range 必须是有限数字")
        result[name] = number
    return _annotations._normalize_field("range", result)


def _escape_cell_token(text, specials):
    out = text.replace("\\", "\\\\")
    for char in specials:
        out = out.replace(char, "\\" + char)
    return out


def _split_unescaped(text, separator):
    parts, start, index = [], 0, 0
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == separator:
            parts.append(text[start:index])
            start = index + 1
        index += 1
    if text.endswith("\\") and (len(text) - len(text.rstrip("\\"))) % 2 == 1:
        raise ValueError("转义符 \\ 后缺少字符")
    parts.append(text[start:])
    return parts


def _split_first_unescaped(text, separator):
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == separator:
            return text[:index], text[index + 1:]
        index += 1
    return None


def _unescape_cell_token(text):
    out, index = [], 0
    allowed = "\\;=,"
    while index < len(text):
        char = text[index]
        if char == "\\":
            if index + 1 >= len(text):
                raise ValueError("转义符 \\ 后缺少字符")
            nxt = text[index + 1]
            if nxt not in allowed:
                raise ValueError(f"不支持的转义序列：\\{nxt}")
            out.append(nxt)
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _enum_sort_key(item):
    key = item[0]
    if _INT_RE_FULL.match(key):
        return (0, int(key), key)
    return (1, 0, key)


def serialize_enum_labels(value):
    """Serialize enum labels as ``0=IDLE; 1=RUN`` with backslash escaping."""

    if not value:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("enum_labels 必须是映射")
    parts = []
    for raw_key, label in sorted(value.items(), key=_enum_sort_key):
        key_text = _escape_cell_token(str(raw_key), ";=")
        label_text = _escape_cell_token(str(label), ";=")
        parts.append(f"{key_text}={label_text}")
    return "; ".join(parts)


def parse_enum_labels(text):
    """Parse the readable enum-labels cell into a validated mapping."""

    if text is None:
        return {}
    if not isinstance(text, str):
        raise ValueError("enum_labels 必须是可读映射字符串，如 0=IDLE; 1=RUN")
    if not text.strip():
        return {}
    mapping = {}
    for raw_item in _split_unescaped(text, ";"):
        item = raw_item.strip()
        if not item:
            raise ValueError("enum_labels 含空项")
        pair = _split_first_unescaped(item, "=")
        if pair is None:
            raise ValueError("enum_labels 每项必须形如 原始值=标签")
        raw_key, raw_label = pair
        key = _unescape_cell_token(raw_key).strip()
        label = _unescape_cell_token(raw_label).strip()
        if not key:
            raise ValueError("enum_labels 的键不能为空")
        if not label:
            raise ValueError("enum_labels 的标签不能为空")
        if key in mapping:
            raise ValueError(f"enum_labels 存在重复键：{key}")
        mapping[key] = label
    return _annotations._normalize_field("enum_labels", mapping)


def serialize_tags(value):
    """Serialize tags as readable comma-separated text with backslash escaping."""

    if not value:
        return None
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise ValueError("tags 必须是字符串数组")
    tags = list(value)
    if not tags:
        return None
    return ", ".join(_escape_cell_token(str(tag), ",") for tag in tags)


def parse_tags(text):
    """Parse readable comma-separated tags into a validated tag list."""

    if text is None:
        return []
    if not isinstance(text, str):
        raise ValueError("tags 必须是逗号分隔的字符串")
    if not text.strip():
        return []
    tags = []
    for raw_item in _split_unescaped(text, ","):
        item = raw_item.strip()
        if not item:
            raise ValueError("tags 不能包含空项")
        tag = _unescape_cell_token(item).strip()
        if not tag:
            raise ValueError("tags 不能包含空标签")
        tags.append(tag)
    return _annotations._normalize_field("tags", tags)


def _format_timestamp(ms):
    if isinstance(ms, bool) or not isinstance(ms, (int, float)) or not math.isfinite(ms):
        raise ValueError("时间戳必须是毫秒数字")
    ms = int(ms)
    seconds, millis = divmod(ms, 1000)
    base = datetime.fromtimestamp(seconds, tz=timezone.utc)
    return base.strftime("%Y-%m-%dT%H:%M:%S.") + f"{millis:03d}Z"


def _parse_optional_int(raw, column, *, minimum=0):
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, bool):
        raise ValueError(f"{column} 不能是布尔值")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            raise ValueError(f"{column} 必须是整数")
        value = int(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not _INT_RE_FULL.match(text):
            raise ValueError(f"{column} 必须是整数")
        value = int(text)
    else:
        raise ValueError(f"{column} 必须是整数")
    if value < minimum:
        raise ValueError(f"{column} 必须 >= {minimum}")
    return value


def _parse_confidence_cell(raw):
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, bool):
        raise ValueError("confidence 必须是 0–1 的有限数字或空")
    if isinstance(raw, str):
        text = raw.strip()
        if not _NUMBER_RE_FULL.match(text):
            raise ValueError("confidence 必须是 0–1 的有限数字或空")
        number = float(text)
    elif isinstance(raw, (int, float)):
        number = raw
    else:
        raise ValueError("confidence 必须是 0–1 的有限数字或空")
    if isinstance(number, float) and not math.isfinite(number):
        raise ValueError("confidence 必须是 0–1 的有限数字")
    return _annotations._normalize_field("confidence", number)


# ---------------------------------------------------------------------------
# xlsx writer (standard library only)
# ---------------------------------------------------------------------------


def _xml_escape(text):
    return (
        str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        .replace('"', "&quot;").replace("'", "&apos;")
    )


def _xml_clean(text):
    return _ILLEGAL_XML_RE.sub("\ufffd", str(text))


def _column_letter(index):
    if index < 1:
        raise ValueError("列下标必须从 1 开始")
    letters = []
    while index:
        index, rem = divmod(index - 1, 26)
        letters.append(chr(65 + rem))
    return "".join(reversed(letters))


class _SharedStrings:
    def __init__(self):
        self._values = []
        self._index = {}
        self._count = 0

    def add(self, text):
        if not isinstance(text, str):
            raise TypeError("共享字符串必须是字符串")
        if len(text) > MAX_EXCEL_CELL_TEXT:
            raise AnnotationIOError(
                f"单元格文本超过 Excel 上限 {MAX_EXCEL_CELL_TEXT} 字符；请拆分内容或缩小导出范围"
            )
        self._count += 1
        if text not in self._index:
            self._index[text] = len(self._values)
            self._values.append(text)
        return self._index[text]

    def to_xml(self):
        items = []
        for value in self._values:
            items.append(
                '<si><t xml:space="preserve">' + _xml_escape(_xml_clean(value)) + "</t></si>"
            )
        return (
            _XML_DECL
            + f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            f'count="{self._count}" uniqueCount="{len(self._values)}">'
            + "".join(items)
            + "</sst>"
        )


_XML_DECL = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'

_STYLES_XML = (
    _XML_DECL
    + '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<fonts count="2">'
    '<font><sz val="11"/><name val="Calibri"/></font>'
    '<font><b/><sz val="11"/><name val="Calibri"/></font>'
    "</fonts>"
    '<fills count="2"><fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill></fills>'
    '<borders count="1"><border/></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="2">'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
    '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
    "</cellXfs>"
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
    "</styleSheet>"
)


def _cell_xml(ref, value, shared, *, header=False):
    if value is None:
        return ""
    style = ' s="1"' if header else ""
    if isinstance(value, bool):
        value = "true" if value else "false"
    if isinstance(value, str):
        if value == "":
            return ""
        idx = shared.add(value)
        return f'<c r="{ref}" t="s"{style}><v>{idx}</v></c>'
    if isinstance(value, int):
        return f'<c r="{ref}"{style}><v>{value}</v></c>'
    if isinstance(value, float):
        if not math.isfinite(value):
            raise AnnotationIOError("不支持导出非有限数字")
        return f'<c r="{ref}"{style}><v>{repr(value)}</v></c>'
    raise AnnotationIOError(f"不支持的单元格值类型：{type(value).__name__}")


def _sheet_xml(rows, shared):
    parts = [
        _XML_DECL,
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
        "<sheetData>",
    ]
    for row_index, row in enumerate(rows, start=1):
        cells = []
        for col_index, value in enumerate(row, start=1):
            ref = f"{_column_letter(col_index)}{row_index}"
            cells.append(_cell_xml(ref, value, shared, header=(row_index == 1)))
        if cells and any(cells):
            parts.append(f'<row r="{row_index}">' + "".join(cells) + "</row>")
    parts.append("</sheetData></worksheet>")
    return "".join(parts)


def _build_xlsx_bytes(sheets, exported_at):
    """Build a minimal valid xlsx workbook in memory.

    ``sheets`` is a sequence of ``(name, rows)`` where each row is a sequence
    of cell values (``str`` / ``int`` / ``float`` / ``None``).  Row 1 is
    treated as a bold header row.
    """

    if not sheets:
        raise ValueError("至少需要一个工作表")
    sheet_names = [name for name, _ in sheets]
    if len(set(sheet_names)) != len(sheet_names):
        raise ValueError("工作表名称重复")
    shared = _SharedStrings()
    sheet_xmls = [_sheet_xml(rows, shared) for _, rows in sheets]
    created = exported_at or _format_timestamp(int(time.time() * 1000))

    sheet_entries = []
    rels = []
    overrides = []
    for index, name in enumerate(sheet_names, start=1):
        sheet_entries.append(
            f'<sheet name="{_xml_escape(_xml_clean(name))}" sheetId="{index}" '
            f'r:id="rId{index}"/>'
        )
        rels.append(
            f'<Relationship Id="rId{index}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{index}.xml"/>'
        )
        overrides.append(
            f'<Override PartName="/xl/worksheets/sheet{index}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
    styles_rid = len(sheets) + 1
    shared_rid = len(sheets) + 2
    rels.append(
        f'<Relationship Id="rId{styles_rid}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
    )
    rels.append(
        f'<Relationship Id="rId{shared_rid}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" '
        'Target="sharedStrings.xml"/>'
    )

    workbook_xml = (
        _XML_DECL
        + '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<bookViews><workbookView xWindow=\"0\" yWindow=\"0\" windowWidth=\"24000\" "
        "windowHeight=\"12000\"/></bookViews>"
        "<sheets>" + "".join(sheet_entries) + "</sheets>"
        "</workbook>"
    )
    workbook_rels = (
        _XML_DECL
        + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(rels)
        + "</Relationships>"
    )
    content_types = (
        _XML_DECL
        + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        + "".join(overrides)
        + '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        + '<Override PartName="/xl/sharedStrings.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        + '<Override PartName="/docProps/core.xml" '
        'ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
        + '<Override PartName="/docProps/app.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>'
        + "</Types>"
    )
    root_rels = (
        _XML_DECL
        + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        '<Relationship Id="rId2" '
        'Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" '
        'Target="docProps/core.xml"/>'
        '<Relationship Id="rId3" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" '
        'Target="docProps/app.xml"/>'
        "</Relationships>"
    )
    core_xml = (
        _XML_DECL
        + '<cp:coreProperties '
        'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:dcmitype="http://purl.org/dc/dcmitype/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        "<dc:creator>SmartCarDebug-E18</dc:creator>"
        "<cp:lastModifiedBy>SmartCarDebug-E18</cp:lastModifiedBy>"
        f'<dcterms:created xsi:type="dcterms:W3CDTF">{_xml_escape(created)}</dcterms:created>'
        f'<dcterms:modified xsi:type="dcterms:W3CDTF">{_xml_escape(created)}</dcterms:modified>'
        "</cp:coreProperties>"
    )
    app_xml = (
        _XML_DECL
        + '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" '
        'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
        "<Application>SmartCarDebug-E18 annotation_io</Application>"
        "</Properties>"
    )

    entries = [
        ("[Content_Types].xml", content_types),
        ("_rels/.rels", root_rels),
        ("docProps/core.xml", core_xml),
        ("docProps/app.xml", app_xml),
        ("xl/workbook.xml", workbook_xml),
        ("xl/_rels/workbook.xml.rels", workbook_rels),
        ("xl/styles.xml", _STYLES_XML),
        ("xl/sharedStrings.xml", shared.to_xml()),
    ]
    for index, xml in enumerate(sheet_xmls, start=1):
        entries.append((f"xl/worksheets/sheet{index}.xml", xml))

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, text in entries:
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, text.encode("utf-8"))
    return buffer.getvalue()


def _write_bytes_atomic(path, payload):
    target = Path(path)
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=str(parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.replace(temp_path, target)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


def _resolve_annotations(annotations, store=None):
    if isinstance(annotations, VariableAnnotations):
        return annotations, (store if store is not None else getattr(annotations, "store", None))
    if hasattr(annotations, "db") and hasattr(annotations, "list_indexes"):
        wrapped = VariableAnnotations(annotations)
        return wrapped, (store if store is not None else annotations)
    if (
        hasattr(annotations, "list") and hasattr(annotations, "get")
        and hasattr(annotations, "upsert")
    ):
        return annotations, store
    raise TypeError("需要 VariableAnnotations 实例或 Store（含 .db 的 Store）")


def _normalize_flags(flags):
    if flags is None:
        return []
    tokens = []
    if isinstance(flags, Mapping):
        for key, value in flags.items():
            if not isinstance(key, str) or type(value) is not bool:
                raise AnnotationValidationError("flags 映射的键必须是字符串、值必须是布尔值")
            if value:
                tokens.append(key)
            elif key == "annotated":
                tokens.append("unannotated")
            elif key == "unannotated":
                tokens.append("annotated")
            elif key == "writable":
                tokens.append("nonwritable")
            elif key == "readable":
                tokens.append("nonreadable")
            elif key == "orphan":
                tokens.append("nonorphan")
            else:
                raise AnnotationValidationError(f"flags 不支持属性：{key}")
    elif isinstance(flags, str):
        tokens = [part for part in re.split(r"[,\s]+", flags.strip()) if part]
    else:
        if isinstance(flags, (bytes, bytearray)):
            raise AnnotationValidationError("flags 必须是字符串、字符串数组或映射")
        try:
            raw = list(flags)
        except TypeError as exc:
            raise AnnotationValidationError("flags 必须是字符串、字符串数组或映射") from exc
        for item in raw:
            if not isinstance(item, str) or not item:
                raise AnnotationValidationError("flags 的每一项都必须是非空字符串")
            tokens.append(item)

    allowed = set(FLAG_TOKENS) | {"nonwritable", "nonreadable", "nonorphan"}
    normalized = []
    for token in tokens:
        token = token.strip()
        if token not in allowed:
            raise AnnotationValidationError(
                "未知 flags：" + token + "（支持 " + "、".join(FLAG_TOKENS) + "）"
            )
        if token not in normalized:
            normalized.append(token)
    if "annotated" in normalized and "unannotated" in normalized:
        raise AnnotationValidationError("flags 不能同时包含 annotated 与 unannotated")
    return normalized


def _matches_flags(entry, flags):
    annotation = entry.get("annotation")
    variable = entry.get("variable")
    for token in flags:
        if token == "annotated" and annotation is None:
            return False
        if token == "unannotated" and annotation is not None:
            return False
        if token == "orphan" and not (annotation is not None and variable is None):
            return False
        if token == "writable" and not (variable is not None and variable.get("writable") is True):
            return False
        if token == "readable" and not (variable is not None and variable.get("readable") is True):
            return False
        if token == "nonwritable" and not (
            variable is not None and variable.get("writable") is False
        ):
            return False
        if token == "nonreadable" and not (
            variable is not None and variable.get("readable") is False
        ):
            return False
        if token == "nonorphan" and annotation is not None and variable is None:
            return False
        if token in PROVENANCES and (
            annotation is None or annotation.get("provenance") != token
        ):
            return False
    return True


def _format_address(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return f"0x{value:08X}"


def _load_index_variables(store, build_id_filter):
    variables = {}
    warnings = []
    if store is None:
        return variables, warnings
    try:
        indexes = store.list_indexes()
    except Exception as exc:  # pragma: no cover - defensive around optional store
        raise AnnotationIOError(f"读取变量索引列表失败：{exc}") from exc
    for item in indexes:
        raw_build = item.get("build_id")
        if build_id_filter is not None and raw_build != build_id_filter:
            continue
        if raw_build is None:
            if build_id_filter is not None:
                continue
            build_text = ""
            warnings.append("存在没有 build_id 的索引；Variables 表中该索引的 build_id 留空")
        else:
            build_text = raw_build
        try:
            document = store.index(item["digest"])
        except KeyError:
            continue
        for variable in document.get("variables") or []:
            if not isinstance(variable, Mapping):
                continue
            key = variable.get("key")
            if not isinstance(key, str) or not key:
                continue
            record = dict(variable)
            record["build_id"] = build_text
            variables[(build_text, key)] = record
    return variables, warnings


def _serialize_annotation_fields(record):
    return {
        "display_name": record.get("display_name"),
        "description": record.get("description"),
        "unit": record.get("unit"),
        "range": serialize_range(record.get("range")),
        "enum_labels": serialize_enum_labels(record.get("enum_labels")),
        "tags": serialize_tags(record.get("tags")),
        "provenance": record.get("provenance"),
        "confidence": record.get("confidence"),
        "author": record.get("author"),
        "updated_at": _format_timestamp(record["updated_at"]),
        "revision": record.get("revision"),
    }


def _annotation_row(entry):
    record = entry["annotation"]
    variable = entry.get("variable")
    cells = [
        record["build_id"],
        record["var_key"],
        variable.get("name") if variable else None,
        variable.get("file") if variable else None,
        variable.get("type_name") if variable else None,
        variable.get("size") if variable else None,
    ]
    serialized = _serialize_annotation_fields(record)
    cells.extend(serialized[name] for name in (
        "display_name", "description", "unit", "range", "enum_labels", "tags",
        "provenance", "confidence", "author", "updated_at", "revision",
    ))
    return cells


def _variable_row(entry):
    record = entry.get("annotation")
    variable = entry.get("variable")
    cells = [
        entry["build_id"],
        entry["var_key"],
        variable.get("name") if variable else None,
        variable.get("file") if variable else None,
        variable.get("type_name") if variable else None,
        variable.get("size") if variable else None,
        variable.get("scope") if variable else None,
        variable.get("line") if variable else None,
        _format_address(variable.get("address")) if variable else None,
        variable.get("encoding") if variable else None,
        variable.get("section") if variable else None,
        ("true" if variable.get("writable") else "false") if variable else None,
        ("true" if variable.get("readable") else "false") if variable else None,
        "true" if record is not None else "false",
    ]
    if record is None:
        cells.extend([None] * (len(VARIABLE_COLUMNS) - len(cells)))
        return cells
    serialized = _serialize_annotation_fields(record)
    cells.extend(serialized[name] for name in (
        "display_name", "description", "unit", "range", "enum_labels", "tags",
        "provenance", "confidence", "author", "updated_at", "revision",
    ))
    return cells


def export_xlsx(annotations, output_path, *, store=None, build_id=None, flags=None,
                tag=None, provenance=None, exported_at=None):
    """Export annotations + variable metadata to a readable ``.xlsx`` file.

    ``annotations`` is a :class:`VariableAnnotations` (or a ``Store``, which is
    wrapped via ``VariableAnnotations``).  Variable metadata comes from the
    ``Store`` index (``annotations.store`` by default; never direct SQL).
    ``build_id`` restricts to one build; ``flags`` filters rows (see
    ``FLAG_TOKENS``); ``tag``/``provenance`` filter annotations through
    ``VariableAnnotations.list``.  Returns a JSON-friendly summary dict.
    """

    annotation_api, store_obj = _resolve_annotations(annotations, store)
    if build_id is not None:
        build_id = _annotations._required_key(build_id, "build_id", _annotations.MAX_BUILD_ID)
    normalized_flags = _normalize_flags(flags)
    if tag is not None:
        if not isinstance(tag, str):
            raise AnnotationValidationError("tag 必须是非空字符串")
        tag = " ".join(tag.split())
        if not tag:
            raise AnnotationValidationError("tag 必须是非空字符串")
    if provenance is not None:
        provenance = _annotations._normalize_provenance(provenance)

    if exported_at is None:
        exported_text = _format_timestamp(int(time.time() * 1000))
    elif isinstance(exported_at, (int, float)) and not isinstance(exported_at, bool):
        exported_text = _format_timestamp(exported_at)
    elif isinstance(exported_at, str) and _UPDATED_AT_RE.match(exported_at):
        exported_text = exported_at
    else:
        raise ValueError("exported_at 必须是 ISO-8601 UTC 字符串、毫秒时间戳或 None")

    annotation_records = annotation_api.list(
        build_id=build_id, tag=tag, provenance=provenance
    )
    variables, warnings = _load_index_variables(store_obj, build_id)

    universe = {}
    for key, variable in variables.items():
        universe[key] = {
            "build_id": key[0], "var_key": key[1],
            "variable": variable, "annotation": None,
        }
    for record in annotation_records:
        key = (record["build_id"], record["var_key"])
        entry = universe.get(key)
        if entry is None:
            entry = {
                "build_id": record["build_id"], "var_key": record["var_key"],
                "variable": None, "annotation": None,
            }
            universe[key] = entry
        entry["annotation"] = record

    entries = [
        universe[key] for key in sorted(universe)
        if _matches_flags(universe[key], normalized_flags)
    ]

    annotations_rows = [list(ANNOTATION_COLUMNS)]
    variables_rows = [list(VARIABLE_COLUMNS)]
    annotation_count = 0
    unannotated_variable_count = 0
    for entry in entries:
        variables_rows.append(_variable_row(entry))
        if entry.get("variable") is not None and entry.get("annotation") is None:
            unannotated_variable_count += 1
        if entry.get("annotation") is not None:
            annotations_rows.append(_annotation_row(entry))
            annotation_count += 1

    build_ids = sorted({entry["build_id"] for entry in entries if entry["build_id"]})
    meta_records = [
        ("format_version", str(FORMAT_VERSION)),
        ("generator", "smartcar-debug annotation_io"),
        ("exported_at", exported_text),
        ("build_id_filter", build_id or ""),
        ("flags_filter", ",".join(normalized_flags)),
        ("tag_filter", tag or ""),
        ("provenance_filter", provenance or ""),
        ("build_ids", ",".join(build_ids)),
        ("annotations_sheet", SHEET_ANNOTATIONS),
        ("annotation_count", str(annotation_count)),
        ("variable_count", str(len(entries))),
        ("unannotated_variable_count", str(unannotated_variable_count)),
        ("row_count", str(len(entries))),
    ]
    if warnings:
        meta_records.append(("warnings", "；".join(dict.fromkeys(warnings))))
    meta_rows = [list(META_COLUMNS)] + [list(row) for row in meta_records]

    payload = _build_xlsx_bytes(
        [
            (SHEET_ANNOTATIONS, annotations_rows),
            (SHEET_VARIABLES, variables_rows),
            (SHEET_META, meta_rows),
        ],
        exported_text,
    )
    target = Path(output_path)
    try:
        _write_bytes_atomic(target, payload)
    except OSError as exc:
        raise AnnotationIOError(f"写入导出文件失败：{exc}") from exc

    return {
        "output": str(target),
        "format_version": FORMAT_VERSION,
        "exported_at": exported_text,
        "sheets": [SHEET_ANNOTATIONS, SHEET_VARIABLES, SHEET_META],
        "filters": {
            "build_id": build_id,
            "flags": normalized_flags,
            "tag": tag,
            "provenance": provenance,
        },
        "annotation_count": annotation_count,
        "variable_row_count": len(entries),
        "unannotated_variable_count": unannotated_variable_count,
        "warnings": list(dict.fromkeys(warnings)),
    }


# ---------------------------------------------------------------------------
# xlsx reader (standard library only; strict and non-executing)
# ---------------------------------------------------------------------------


def _local_name(tag):
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _children(element, name):
    return [child for child in list(element) if _local_name(child.tag) == name]


def _first_child(element, name):
    for child in list(element):
        if _local_name(child.tag) == name:
            return child
    return None


def _rich_text(element):
    parts = []
    for child in list(element):
        tag = _local_name(child.tag)
        if tag == "t":
            parts.append(child.text or "")
        elif tag == "r":
            for nested in list(child):
                if _local_name(nested.tag) == "t":
                    parts.append(nested.text or "")
    return "".join(parts)


def _read_entry_bytes(archive, name, limit):
    try:
        info = archive.getinfo(name)
    except KeyError as exc:
        raise AnnotationFileError(f"xlsx 缺少部件：{name}") from exc
    if info.file_size > limit:
        raise AnnotationFileError(f"xlsx 部件 {name} 超出大小限制")
    with archive.open(info) as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise AnnotationFileError(f"xlsx 部件 {name} 超出大小限制")
    return data


def _read_xml(archive, name, *, required=True, limit=MAX_XML_BYTES):
    try:
        raw = _read_entry_bytes(archive, name, limit)
    except AnnotationFileError:
        if required:
            raise
        return None
    upper = raw.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        raise AnnotationFileError(f"xlsx 部件 {name} 含 XML DOCTYPE/ENTITY，已拒绝")
    try:
        return ET.fromstring(raw)
    except ET.ParseError as exc:
        raise AnnotationFileError(f"xlsx 部件 {name} XML 损坏：{exc}") from exc


def _read_source_bytes(source):
    if isinstance(source, (str, os.PathLike)):
        path = Path(source)
        if not path.is_file():
            raise AnnotationFileError(f"找不到导入文件：{path}")
        try:
            size = path.stat().st_size
            if size > MAX_XLSX_FILE_BYTES:
                raise AnnotationFileError(
                    f"xlsx 文件超过 {MAX_XLSX_FILE_BYTES} 字节限制"
                )
            data = path.read_bytes()
        except OSError as exc:
            raise AnnotationFileError(f"读取导入文件失败：{exc}") from exc
        return data, str(path)
    if isinstance(source, (bytes, bytearray, memoryview)):
        data = bytes(source)
        if len(data) > MAX_XLSX_FILE_BYTES:
            raise AnnotationFileError(f"xlsx 文件超过 {MAX_XLSX_FILE_BYTES} 字节限制")
        return data, "<bytes>"
    if hasattr(source, "read"):
        try:
            data = source.read(MAX_XLSX_FILE_BYTES + 1)
        except OSError as exc:
            raise AnnotationFileError(f"读取导入流失败：{exc}") from exc
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise AnnotationFileError("导入流必须返回字节")
        data = bytes(data)
        if len(data) > MAX_XLSX_FILE_BYTES:
            raise AnnotationFileError(f"xlsx 文件超过 {MAX_XLSX_FILE_BYTES} 字节限制")
        return data, "<stream>"
    raise TypeError("source 必须是路径、bytes 或二进制流")


def _validate_zip_archive(archive):
    infos = archive.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        raise AnnotationFileError("xlsx 压缩包条目过多")
    total = 0
    names = []
    for info in infos:
        if info.flag_bits & 0x1:
            raise AnnotationFileError("不支持加密的 xlsx 文件")
        total += info.file_size
        if total > MAX_ZIP_UNCOMPRESSED:
            raise AnnotationFileError("xlsx 解压后总大小超出限制")
        name = info.filename.replace("\\", "/")
        if name.startswith("/") or ".." in name.split("/"):
            raise AnnotationFileError(f"xlsx 包含非法路径：{info.filename}")
        names.append(name)
    if len(set(names)) != len(names):
        raise AnnotationFileError("xlsx 压缩包包含重复条目")
    lowered = [name.lower() for name in names]
    for name in lowered:
        if name.endswith("vbaproject.bin") or name.startswith("xl/externallinks/"):
            raise AnnotationFileError("不支持含宏或外部链接的 xlsx 文件")
    content_types = _read_xml(archive, "[Content_Types].xml", required=True)
    if content_types is None:  # pragma: no cover - required=True raises above
        raise AnnotationFileError("xlsx 缺少 [Content_Types].xml")
    raw_types = _read_entry_bytes(archive, "[Content_Types].xml", MAX_XML_BYTES).lower()
    if b"macroenabled" in raw_types or b"vbaproject" in raw_types:
        raise AnnotationFileError("不支持启用宏的 xlsx 文件")
    for name in names:
        if not name.lower().endswith(".rels"):
            continue
        rels_root = _read_xml(archive, name, required=True)
        for element in rels_root.iter():
            if _local_name(element.tag) != "Relationship":
                continue
            target = element.attrib.get("Target", "")
            target_mode = element.attrib.get("TargetMode", "")
            if target_mode.lower() == "external" or (
                isinstance(target, str)
                and re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", target)
            ):
                raise AnnotationFileError(f"不支持外部链接 Relationship：{name}")
    return names


def _parse_cell(cell, shared_strings):
    ref = cell.attrib.get("r")
    for child in list(cell):
        if _local_name(child.tag) == "f":
            raise AnnotationFileError(f"不支持公式单元格：{ref or '?'}")
    cell_type = cell.attrib.get("t", "n")
    value_element = _first_child(cell, "v")
    if cell_type == "inlineStr":
        inline = _first_child(cell, "is")
        if inline is None:
            return None
        value = _rich_text(inline)
    elif cell_type == "s":
        if value_element is None or value_element.text is None:
            return None
        text = value_element.text.strip()
        if not _INT_RE_FULL.match(text):
            raise AnnotationFileError(f"共享字符串索引无效：{ref or '?'}")
        index = int(text)
        if index < 0 or index >= len(shared_strings):
            raise AnnotationFileError(f"共享字符串索引越界：{ref or '?'}")
        value = shared_strings[index]
    elif cell_type == "str":
        value = value_element.text if value_element is not None else None
    elif cell_type in ("n", ""):
        if value_element is None or value_element.text is None or not value_element.text.strip():
            return None
        text = value_element.text.strip()
        if not _NUMBER_RE_FULL.match(text):
            raise AnnotationFileError(f"数值单元格格式无效：{ref or '?'}")
        if _INT_RE_FULL.match(text):
            value = int(text)
        else:
            value = float(text)
            if not math.isfinite(value):
                raise AnnotationFileError(f"数值单元格不是有限数字：{ref or '?'}")
    elif cell_type == "b":
        text = (value_element.text or "").strip() if value_element is not None else ""
        if text not in ("0", "1"):
            raise AnnotationFileError(f"布尔单元格格式无效：{ref or '?'}")
        value = text == "1"
    elif cell_type == "e":
        raise AnnotationFileError(f"不支持错误值单元格：{ref or '?'}")
    elif cell_type == "d":
        raise AnnotationFileError(f"不支持日期类型单元格：{ref or '?'}")
    else:
        raise AnnotationFileError(f"不支持的单元格类型 {cell_type}：{ref or '?'}")
    if isinstance(value, str) and len(value) > MAX_EXCEL_CELL_TEXT:
        raise AnnotationFileError(f"单元格文本超过 Excel 上限：{ref or '?'}")
    return value


def _column_index(letters):
    value = 0
    for char in letters.upper():
        value = value * 26 + (ord(char) - 64)
    return value


def _read_sheet_rows(sheet_root, shared_strings):
    sheet_data = _first_child(sheet_root, "sheetData")
    if sheet_data is None:
        return {}
    rows = {}
    cell_count = 0
    last_row = 0
    for row_element in _children(sheet_data, "row"):
        row_attr = row_element.attrib.get("r")
        if row_attr is not None:
            if not re.fullmatch(r"[1-9]\d*", row_attr):
                raise AnnotationFileError("工作表中行号无效")
            row_number = int(row_attr)
        else:
            row_number = last_row + 1
        last_row = row_number
        column_cursor = 0
        row_values = {}
        for cell in _children(row_element, "c"):
            cell_count += 1
            if cell_count > MAX_IMPORT_CELLS:
                raise AnnotationFileError("Annotations 工作表单元格过多")
            ref = cell.attrib.get("r")
            if ref is not None:
                match = _CELL_REF_RE.match(ref)
                if not match:
                    raise AnnotationFileError(f"单元格引用无效：{ref}")
                column = _column_index(match.group(1))
                if int(match.group(2)) != row_number:
                    row_number = int(match.group(2))
            else:
                column = column_cursor + 1
            column_cursor = column
            value = _parse_cell(cell, shared_strings)
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            row_values[column] = value
        if row_values:
            if row_number > MAX_IMPORT_ROWS + 1:
                raise AnnotationFileError(f"Annotations 工作表行数超过 {MAX_IMPORT_ROWS}")
            if row_number in rows:
                raise AnnotationFileError(f"Annotations 工作表行号重复：{row_number}")
            rows[row_number] = row_values
    return rows


def _read_annotations_workbook(data):
    buffer = io.BytesIO(data)
    try:
        archive = zipfile.ZipFile(buffer)
    except (zipfile.BadZipFile, OSError) as exc:
        raise AnnotationFileError(f"xlsx 文件损坏或不是有效 zip：{exc}") from exc
    with archive:
        try:
            names = _validate_zip_archive(archive)
        except (zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, EOFError) as exc:
            raise AnnotationFileError(f"xlsx 压缩包损坏：{exc}") from exc

        # Resolve workbook relationships; external relationships were rejected
        # globally by _validate_zip_archive above.
        rels_root = _read_xml(archive, "xl/_rels/workbook.xml.rels", required=True)
        relationships = {}
        for element in rels_root.iter():
            if _local_name(element.tag) != "Relationship":
                continue
            rid = element.attrib.get("Id")
            target = element.attrib.get("Target")
            target_mode = element.attrib.get("TargetMode", "")
            if target_mode.lower() == "external" or (
                isinstance(target, str)
                and re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", target)
            ):
                raise AnnotationFileError("不支持外部链接 Relationship")
            if rid and target:
                relationships[rid] = target

        workbook = _read_xml(archive, "xl/workbook.xml", required=True)
        sheets_element = _first_child(workbook, "sheets")
        sheet_targets = {}
        if sheets_element is not None:
            for element in _children(sheets_element, "sheet"):
                name = element.attrib.get("name")
                rid = None
                for key, value in element.attrib.items():
                    if key != "sheetId" and _local_name(key) == "id":
                        rid = value
                        break
                if not isinstance(name, str):
                    continue
                if name in sheet_targets:
                    raise AnnotationFileError(f"工作表名称重复：{name}")
                sheet_targets[name] = rid
        if SHEET_ANNOTATIONS not in sheet_targets:
            raise AnnotationImportError(
                "xlsx 缺少 Annotations 工作表",
                [{"row": None, "column": None, "message": "缺少 Annotations 工作表"}],
            )
        rid = sheet_targets[SHEET_ANNOTATIONS]
        if not rid or rid not in relationships:
            raise AnnotationFileError("Annotations 工作表关系缺失或损坏")
        for element in workbook.iter():
            if _local_name(element.tag) == "externalReferences":
                raise AnnotationFileError("不支持外部链接工作簿")
        target = relationships[rid].replace("\\", "/")
        if target.startswith("/"):
            sheet_path = posixpath.normpath(target.lstrip("/"))
        else:
            sheet_path = posixpath.normpath(posixpath.join("xl", target))
        if not sheet_path.startswith("xl/") or sheet_path in ("xl/", "xl"):
            raise AnnotationFileError("Annotations 工作表路径非法")
        if sheet_path not in names:
            raise AnnotationFileError(f"xlsx 缺少工作表部件：{sheet_path}")

        shared_strings = []
        shared_root = _read_xml(archive, "xl/sharedStrings.xml", required=False)
        if shared_root is not None:
            for item in _children(shared_root, "si"):
                shared_strings.append(_rich_text(item))

        sheet_root = _read_xml(
            archive, sheet_path, required=True, limit=MAX_XML_BYTES
        )
        rows = _read_sheet_rows(sheet_root, shared_strings)
    return rows


# ---------------------------------------------------------------------------
# Import validation / preview / apply
# ---------------------------------------------------------------------------


def _is_blank_cell(value):
    return value is None or (isinstance(value, str) and not value.strip())


def _validate_import_rows(rows):
    if not rows:
        raise AnnotationImportError(
            "Annotations 工作表为空（缺少表头）",
            [{"row": None, "column": None, "message": "缺少表头行"}],
        )
    header_row_number = min(rows)
    header_cells = rows[header_row_number]
    errors = []
    header_map = {}
    for column, value in sorted(header_cells.items()):
        if not isinstance(value, str):
            errors.append({
                "row": header_row_number, "column": _column_letter(column),
                "message": "表头必须是字符串列名",
            })
            continue
        if not value:
            errors.append({
                "row": header_row_number, "column": _column_letter(column),
                "message": "表头列名不能为空",
            })
            continue
        if value in header_map.values():
            errors.append({
                "row": header_row_number, "column": value,
                "message": f"表头重复列：{value}",
            })
            continue
        header_map[column] = value
    present = set(header_map.values())
    expected = set(ANNOTATION_COLUMNS)
    missing = [name for name in ANNOTATION_COLUMNS if name not in present]
    unknown = sorted(present - expected)
    if missing:
        errors.append({
            "row": header_row_number, "column": None,
            "message": "缺少必需列：" + "、".join(missing),
        })
    if unknown:
        errors.append({
            "row": header_row_number, "column": None,
            "message": "未知列：" + "、".join(unknown),
        })
    if errors:
        raise AnnotationImportError(
            "Annotations 表头校验失败：" + "；".join(item["message"] for item in errors),
            errors,
        )

    column_by_name = {name: column for column, name in header_map.items()}
    parsed_rows = []
    seen_keys = {}
    for row_number in sorted(rows):
        if row_number <= header_row_number:
            continue
        row_cells = rows[row_number]
        row_errors = []
        for column, value in sorted(row_cells.items()):
            if column not in header_map:
                row_errors.append({
                    "row": row_number, "column": _column_letter(column),
                    "message": f"数据行包含表头外的未知列：{_column_letter(column)}",
                })

        def fail(column, message):
            row_errors.append({"row": row_number, "column": column, "message": message})

        values = {name: row_cells.get(column_by_name[name]) for name in ANNOTATION_COLUMNS}

        def required_key(name, limit):
            raw = values[name]
            if _is_blank_cell(raw):
                fail(name, f"{name} 不能为空")
                return None
            if not isinstance(raw, str):
                fail(name, f"{name} 必须是字符串单元格")
                return None
            try:
                return _annotations._required_key(raw, name, limit)
            except AnnotationValidationError as exc:
                fail(name, str(exc))
                return None

        build_id = required_key("build_id", _annotations.MAX_BUILD_ID)
        var_key = required_key("var_key", _annotations.MAX_VAR_KEY)

        annotation_values = {}
        for name in ("display_name", "description", "unit", "author"):
            raw = values[name]
            if _is_blank_cell(raw):
                raw = None
            try:
                annotation_values[name] = _annotations._normalize_field(name, raw)
            except AnnotationValidationError as exc:
                fail(name, str(exc))
                annotation_values[name] = None

        raw_range = values["range"]
        if _is_blank_cell(raw_range):
            annotation_values["range"] = None
        elif not isinstance(raw_range, str):
            fail("range", "range 必须是可读范围字符串，如 -5..5 或 0..")
            annotation_values["range"] = None
        else:
            try:
                annotation_values["range"] = parse_range_text(raw_range)
            except (ValueError, AnnotationValidationError) as exc:
                fail("range", str(exc))
                annotation_values["range"] = None

        raw_enum = values["enum_labels"]
        if _is_blank_cell(raw_enum):
            annotation_values["enum_labels"] = {}
        elif not isinstance(raw_enum, str):
            fail("enum_labels", "enum_labels 必须是可读映射字符串，如 0=IDLE; 1=RUN")
            annotation_values["enum_labels"] = {}
        else:
            try:
                annotation_values["enum_labels"] = parse_enum_labels(raw_enum)
            except (ValueError, AnnotationValidationError) as exc:
                fail("enum_labels", str(exc))
                annotation_values["enum_labels"] = {}

        raw_tags = values["tags"]
        if _is_blank_cell(raw_tags):
            annotation_values["tags"] = []
        elif not isinstance(raw_tags, str):
            fail("tags", "tags 必须是逗号分隔的字符串")
            annotation_values["tags"] = []
        else:
            try:
                annotation_values["tags"] = parse_tags(raw_tags)
            except (ValueError, AnnotationValidationError) as exc:
                fail("tags", str(exc))
                annotation_values["tags"] = []

        raw_provenance = values["provenance"]
        provenance_value = None
        if _is_blank_cell(raw_provenance):
            fail("provenance", "provenance 不能为空，必须是 manual、code-ai 或 imported")
        elif not isinstance(raw_provenance, str):
            fail("provenance", "provenance 必须是字符串单元格")
        else:
            try:
                provenance_value = _annotations._normalize_provenance(raw_provenance)
            except AnnotationValidationError as exc:
                fail("provenance", str(exc))
        annotation_values["provenance"] = provenance_value or "manual"

        confidence_error = False
        raw_confidence = values["confidence"]
        if _is_blank_cell(raw_confidence):
            annotation_values["confidence"] = None
        else:
            try:
                annotation_values["confidence"] = _parse_confidence_cell(raw_confidence)
            except (ValueError, AnnotationValidationError) as exc:
                fail("confidence", str(exc))
                confidence_error = True
                annotation_values["confidence"] = None
        if (
            provenance_value == "code-ai"
            and annotation_values["confidence"] is None
            and not confidence_error
        ):
            fail("confidence", "provenance 为 code-ai 时必须提供 0–1 的 confidence")

        # Informational variable metadata / source metadata columns.
        for name in ("name", "file", "type"):
            raw = values[name]
            if _is_blank_cell(raw):
                continue
            if not isinstance(raw, str):
                fail(name, f"{name} 必须是字符串单元格")
                continue
            try:
                _annotations._optional_text(raw, name, 1024)
            except AnnotationValidationError as exc:
                fail(name, str(exc))
        try:
            _parse_optional_int(values["size"], "size", minimum=1)
        except ValueError as exc:
            fail("size", str(exc))
        raw_updated = values["updated_at"]
        if not _is_blank_cell(raw_updated):
            if not isinstance(raw_updated, str):
                fail("updated_at", "updated_at 必须是 ISO-8601 UTC 时间字符串或空")
            elif not _UPDATED_AT_RE.match(raw_updated.strip()):
                fail("updated_at", "updated_at 必须是 ISO-8601 UTC 时间（如 2026-12-16T10:00:00.000Z）或空")
        try:
            source_revision = _parse_optional_int(values["revision"], "revision", minimum=0)
        except ValueError as exc:
            fail("revision", str(exc))
            source_revision = 0
        if source_revision is None:
            source_revision = 0

        if not row_errors and not _annotations._has_content(annotation_values):
            fail(None, "标注内容不能全为空；导入只做 upsert，不能删除标注")

        key_pair = (build_id, var_key) if build_id and var_key else None
        if key_pair is not None:
            if key_pair in seen_keys:
                row_errors.append({
                    "row": row_number, "column": "var_key",
                    "message": (
                        f"重复的 (build_id, var_key)：{build_id}/{var_key}，"
                        f"首次出现在第 {seen_keys[key_pair]} 行"
                    ),
                })
            else:
                seen_keys[key_pair] = row_number

        if row_errors:
            for item in row_errors:
                item["row"] = row_number
                errors.append(item)
            continue
        record = {
            "build_id": build_id,
            "var_key": var_key,
            **annotation_values,
        }
        parsed_rows.append({
            "row": row_number,
            "build_id": build_id,
            "var_key": var_key,
            "record": record,
            "revision": source_revision,
        })
        if len(errors) >= MAX_ERRORS:
            break
    if errors:
        errors = errors[:MAX_ERRORS]
        raise AnnotationImportError(
            f"导入文件校验失败（{len(errors)} 项）："
            + "；".join(
                f"第{item['row']}行" + (f" {item['column']}" if item["column"] else "")
                + f"：{item['message']}" for item in errors[:5]
            ),
            errors,
        )
    return parsed_rows


def _changes_between(existing, record):
    changes = {}
    for name in ANNOTATION_FIELDS:
        old = existing[name] if existing is not None else None
        new = record[name]
        if existing is None:
            if new in (None, {}, []):
                continue
            changes[name] = {"old": None, "new": new}
        elif old != new:
            changes[name] = {"old": old, "new": new}
    return changes


def _plan_item(annotations, parsed, *, force):
    existing = annotations.get(parsed["build_id"], parsed["var_key"])
    record = parsed["record"]
    changes = _changes_between(existing, record)
    if existing is not None and not changes:
        return {
            "row": parsed["row"],
            "build_id": parsed["build_id"],
            "var_key": parsed["var_key"],
            "source_revision": parsed["revision"],
            "action": "unchanged",
            "applied": False,
            "record": record,
            "existing": existing,
            "changes": changes,
            "conflict": None,
            "stored": None,
        }, None
    revision_conflict = None
    expected_revision = 0
    if existing is not None:
        if force:
            expected_revision = existing["revision"]
        elif parsed["revision"] != existing["revision"]:
            revision_conflict = {
                "code": "revision_mismatch",
                "message": _annotations._revision_message(
                    parsed["revision"], existing["revision"]
                ),
                "existing": existing,
            }
        else:
            expected_revision = existing["revision"]
    if revision_conflict is not None:
        return {
            "row": parsed["row"],
            "build_id": parsed["build_id"],
            "var_key": parsed["var_key"],
            "source_revision": parsed["revision"],
            "action": "conflict",
            "applied": False,
            "record": record,
            "existing": existing,
            "changes": changes,
            "conflict": revision_conflict,
            "stored": None,
        }, None
    if existing is not None:
        try:
            _annotations._check_override(existing, record["provenance"], force=force)
        except AnnotationConflict as exc:
            return {
                "row": parsed["row"],
                "build_id": parsed["build_id"],
                "var_key": parsed["var_key"],
                "source_revision": parsed["revision"],
                "action": "conflict",
                "applied": False,
                "record": record,
                "existing": existing,
                "changes": changes,
                "conflict": exc.to_dict(),
                "stored": None,
            }, None
    action = "create" if existing is None else "update"
    return {
        "row": parsed["row"],
        "build_id": parsed["build_id"],
        "var_key": parsed["var_key"],
        "source_revision": parsed["revision"],
        "action": action,
        "applied": False,
        "record": record,
        "existing": existing,
        "changes": changes,
        "conflict": None,
        "stored": None,
    }, expected_revision


def import_xlsx(source, annotations, *, apply=False, force=False):
    """Validate and optionally import an ``Annotations`` sheet from ``.xlsx``.

    Dry-run is the default (``apply=False``): the whole workbook is validated
    and every row is checked against the current DB for ``create`` / ``update``
    / ``unchanged`` / conflict status, without writing anything.  ``apply=True``
    calls ``VariableAnnotations.upsert(..., expected_revision=..., force=force)``
    for each non-conflicting, changed row.  Conflicts are reported in
    ``result["conflicts"]`` and skipped; they never write and are never
    force-overwritten automatically.  Import never deletes rows absent from the
    sheet.
    """

    if type(apply) is not bool:
        raise AnnotationValidationError("apply 必须是布尔值")
    if type(force) is not bool:
        raise AnnotationValidationError("force 必须是布尔值")
    annotation_api, _ = _resolve_annotations(annotations)
    data, source_label = _read_source_bytes(source)
    rows = _read_annotations_workbook(data)
    parsed_rows = _validate_import_rows(rows)

    items = []
    for parsed in parsed_rows:
        item, expected_revision = _plan_item(annotation_api, parsed, force=force)
        if apply and item["action"] in ("create", "update") and item["conflict"] is None:
            try:
                stored = annotation_api.upsert(
                    item["record"], expected_revision=expected_revision, force=force
                )
            except AnnotationConflict as exc:
                item["action"] = "conflict"
                item["applied"] = False
                item["conflict"] = exc.to_dict()
                item["stored"] = None
            else:
                item["applied"] = True
                item["stored"] = stored
        items.append(item)

    conflicts = [
        {
            "row": item["row"],
            "build_id": item["build_id"],
            "var_key": item["var_key"],
            "code": item["conflict"]["code"],
            "message": item["conflict"]["message"],
            "existing": item["conflict"].get("existing"),
        }
        for item in items if item["conflict"] is not None
    ]
    summary = {
        "total": len(items),
        "create": sum(1 for item in items if item["action"] == "create"),
        "update": sum(1 for item in items if item["action"] == "update"),
        "unchanged": sum(1 for item in items if item["action"] == "unchanged"),
        "conflict": sum(1 for item in items if item["action"] == "conflict"),
        "applied": sum(1 for item in items if item["applied"]),
        "skipped": sum(1 for item in items if not item["applied"]),
    }
    warnings = ["导入只按 (build_id, var_key) 执行 upsert，不会删除表中不存在的标注。"]
    if not apply:
        warnings.append("当前为 dry-run，未写入任何标注。")
    elif summary["conflict"]:
        warnings.append("存在冲突的行已跳过，未写入数据库。")
    if force:
        warnings.append(
            "force=True：调用方已显式确认，可跳过文件 revision 差异并覆盖 provenance 保护；"
            "并发修改仍由 expected_revision 保护。"
        )
    if summary["unchanged"]:
        warnings.append("内容与当前完全一致的标注已跳过，不产生新修订。")
    return {
        "dry_run": not apply,
        "apply": apply,
        "force": force,
        "format_version": FORMAT_VERSION,
        "source": source_label,
        "items": items,
        "conflicts": conflicts,
        "summary": summary,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# CLI (PC-side tool; optional)
# ---------------------------------------------------------------------------


def _open_cli_annotations(data_dir):
    from .store import Store

    path = Path(os.path.expanduser(str(data_dir)))
    db_path = path / "gateway.sqlite3"
    if not path.is_dir() or not db_path.is_file():
        raise AnnotationIOError(
            f"网关数据目录不存在或缺少 gateway.sqlite3：{path}（--data-dir 须与网关一致）"
        )
    store = Store(path)
    try:
        annotations = VariableAnnotations(store)
    except Exception:
        try:
            store.db.close()
        except Exception:
            pass
        raise
    return store, annotations


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m smartcar_debug.annotation_io",
        description="变量标注 Excel 导出/可选安全导入（PC 侧原型；不连接设备/网络/模型）",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    export_parser = subparsers.add_parser(
        "export", help="导出标注与变量元数据到 .xlsx"
    )
    export_parser.add_argument(
        "--data-dir",
        default=str(Path.home() / ".smartcar-debug" / "host"),
        help="网关数据目录（含 gateway.sqlite3）；须与网关 --data-dir 一致",
    )
    export_parser.add_argument("--output", "-o", required=True, help="输出 .xlsx 路径")
    export_parser.add_argument("--build-id", default=None, help="只导出指定 build_id")
    export_parser.add_argument(
        "--flags", action="append", default=None,
        help="过滤 flags，逗号分隔：annotated、unannotated、orphan、writable、readable、manual/code-ai/imported",
    )
    export_parser.add_argument("--tag", default=None, help="按精确标签过滤标注（大小写不敏感）")
    export_parser.add_argument(
        "--provenance", choices=PROVENANCES, default=None, help="按 provenance 过滤标注"
    )

    import_parser = subparsers.add_parser(
        "import", help="校验并可选导入 .xlsx 的 Annotations 工作表（默认 dry-run）"
    )
    import_parser.add_argument(
        "--data-dir",
        default=str(Path.home() / ".smartcar-debug" / "host"),
        help="网关数据目录（含 gateway.sqlite3）；须与网关 --data-dir 一致",
    )
    import_parser.add_argument("--input", "-i", required=True, help="输入 .xlsx 路径")
    import_parser.add_argument(
        "--apply", action="store_true",
        help="实际写入非冲突行；省略时为 dry-run，只返回预览/冲突报告",
    )
    import_parser.add_argument(
        "--force", action="store_true",
        help="显式确认覆盖：跳过文件 revision 差异并允许覆盖 manual/imported 保护（默认不启用）",
    )
    return parser


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    store = None
    annotations = None
    try:
        store, annotations = _open_cli_annotations(args.data_dir)
        if args.command == "export":
            flags = ",".join(args.flags) if args.flags else None
            result = export_xlsx(
                annotations, args.output, store=store,
                build_id=args.build_id, flags=flags, tag=args.tag,
                provenance=args.provenance,
            )
        else:
            result = import_xlsx(
                args.input, annotations, apply=args.apply, force=args.force
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (AnnotationIOError, AnnotationValidationError, OSError, ValueError, TypeError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    finally:
        if annotations is not None:
            try:
                annotations.close()
            except Exception:
                pass
        if store is not None:
            try:
                store.db.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "FORMAT_VERSION", "SHEET_ANNOTATIONS", "SHEET_VARIABLES", "SHEET_META",
    "ANNOTATION_COLUMNS", "ANNOTATION_SHEET_COLUMNS", "VARIABLE_COLUMNS",
    "META_COLUMNS", "FLAG_TOKENS",
    "AnnotationIOError", "AnnotationFileError", "AnnotationImportError",
    "export_xlsx", "import_xlsx",
    "serialize_range", "parse_range_text", "serialize_enum_labels",
    "parse_enum_labels", "serialize_tags", "parse_tags", "build_parser", "main",
]
