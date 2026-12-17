"""Tests for the PC-side annotation Excel export / guarded import prototype.

Only temporary ``Store`` / ``VariableAnnotations`` databases and local xlsx
files are used.  No serial port, MCU, Edge, network or external model is
touched.  ``openpyxl`` is optional and only used to verify interoperability;
the module itself and core tests use the standard library (``zipfile`` + XML).
"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
import zipfile
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug import annotation_io as aio  # noqa: E402
from smartcar_debug.annotations import (  # noqa: E402
    AnnotationConflict,
    AnnotationValidationError,
    TABLE,
    REVISION_TABLE,
    VariableAnnotations,
)
from smartcar_debug.index import digest  # noqa: E402
from smartcar_debug.store import Store  # noqa: E402

try:  # optional test-only dependency for Excel interoperability checks
    import openpyxl  # noqa: E402
    HAVE_OPENPYXL = True
except Exception:  # pragma: no cover - depends on local environment
    openpyxl = None
    HAVE_OPENPYXL = False

BUILD_A = "a" * 32
BUILD_B = "b" * 32
BUILD_C = "c" * 32
OTHER_KEY = "f" * 32

# name, project-relative file, type_name, encoding, writable, readable
SPECS = (
    ("speed_left", "control/speed_control.c", "float", "float", True, True),
    ("speed_right", "control/speed_control.c", "float", "float", True, True),
    ("battery_voltage", "sensor/battery.c", "float", "float", False, True),
    ("drive_mode", "control/mode.c", "mode_t", "unsigned", True, True),
    ("debug_blob", "debug/blob.c", "uint32_t", "unsigned", False, False),
)


class FakeClock:
    def __init__(self, start=1_700_000_000_000):
        self.value = start

    def __call__(self):
        return self.value

    def advance(self, ms=1):
        self.value += ms
        return self.value


def variable_key(build_id, name):
    return hashlib.sha256(f"{build_id}:{name}".encode("utf-8")).hexdigest()[:32]


def make_index(build_id, specs=SPECS):
    variables = []
    for index, (name, file_name, type_name, encoding, writable, readable) in enumerate(specs):
        variables.append({
            "key": variable_key(build_id, name), "name": name, "file": file_name,
            "unit": "", "scope": "global", "line": index + 1,
            "address": 0x20000000 + index * 4, "size": 4, "encoding": encoding,
            "type_name": type_name, "section": ".data",
            "writable": writable, "readable": readable,
        })
    document = {
        "format": 1, "parser": 1,
        "artifact": hashlib.sha256(("artifact:" + build_id).encode()).hexdigest(),
        "build_id": build_id, "arch": "EM_ARM", "bits": 32, "endian": "little",
        "variables": variables,
    }
    document["digest"] = digest(document)
    return document


# ---------------------------------------------------------------------------
# Test-only xlsx helpers (independent of annotation_io internals)
# ---------------------------------------------------------------------------


class FormulaCell:
    def __init__(self, formula, cached=1):
        self.formula = formula
        self.cached = cached


class RawCell:
    def __init__(self, inner_xml):
        self.inner_xml = inner_xml


def _test_local(tag):
    return tag.rsplit("}", 1)[-1]


def _test_col_letter(index):
    letters = []
    while index:
        index, rem = divmod(index - 1, 26)
        letters.append(chr(65 + rem))
    return "".join(reversed(letters))


def _test_sheet_xml(table):
    parts = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>',
    ]
    for row_index, row in enumerate(table, start=1):
        cells = []
        for col_index, value in enumerate(row, start=1):
            if value is None:
                continue
            ref = f"{_test_col_letter(col_index)}{row_index}"
            if isinstance(value, RawCell):
                cells.append(f'<c r="{ref}">{value.inner_xml}</c>')
            elif isinstance(value, FormulaCell):
                cells.append(
                    f'<c r="{ref}"><f>{xml_escape(str(value.formula))}</f>'
                    f"<v>{xml_escape(str(value.cached))}</v></c>"
                )
            elif isinstance(value, bool):
                cells.append(f'<c r="{ref}" t="b"><v>{1 if value else 0}</v></c>')
            elif isinstance(value, (int, float)):
                cells.append(f'<c r="{ref}"><v>{value!r}</v></c>')
            elif isinstance(value, str):
                if value == "":
                    continue
                cells.append(
                    f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">'
                    f"{xml_escape(value)}</t></is></c>"
                )
            else:
                raise TypeError(f"unsupported test cell type: {type(value)!r}")
        if cells:
            parts.append(f'<row r="{row_index}">' + "".join(cells) + "</row>")
    parts.append("</sheetData></worksheet>")
    return "".join(parts)


def write_test_xlsx(
    path, table, *, sheet_name="Annotations",
    rels_target="worksheets/sheet1.xml", rels_extra="", workbook_extra="",
    extra_entries=None, override_entries=None, omit_parts=None, raw_sheet_xml=None,
):
    """Write a minimal xlsx (inline strings) for import tests."""

    path = Path(path)
    entries = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/></Relationships>'
        ),
        "xl/workbook.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f"{workbook_extra}<sheets><sheet name=\"{xml_escape(sheet_name)}\" sheetId=\"1\" r:id=\"rId1\"/>"
            "</sheets></workbook>"
        ),
        "xl/_rels/workbook.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="{xml_escape(rels_target)}"/>{rels_extra}</Relationships>'
        ),
        "xl/worksheets/sheet1.xml": raw_sheet_xml if raw_sheet_xml is not None
        else _test_sheet_xml(table),
    }
    if extra_entries:
        entries.update(extra_entries)
    if override_entries:
        entries.update(override_entries)
    for name in omit_parts or ():
        entries.pop(name, None)
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, text in entries.items():
            archive.writestr(name, text.encode("utf-8") if isinstance(text, str) else text)
    return path


def read_xlsx_stdlib(path):
    """Independent minimal reader for exported workbooks (shared strings)."""

    with zipfile.ZipFile(path) as archive:
        shared = []
        if "xl/sharedStrings.xml" in archive.namelist():
            root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            for item in root:
                if _test_local(item.tag) != "si":
                    continue
                texts = []
                for elem in item.iter():
                    if _test_local(elem.tag) == "t":
                        texts.append(elem.text or "")
                shared.append("".join(texts))
        rels_root = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        rels = {}
        for rel in rels_root:
            if _test_local(rel.tag) == "Relationship":
                rels[rel.attrib["Id"]] = rel.attrib["Target"]
        wb = ET.fromstring(archive.read("xl/workbook.xml"))
        result = {}
        for sheet in wb.iter():
            if _test_local(sheet.tag) != "sheet":
                continue
            name = sheet.attrib["name"]
            rid = None
            for key, value in sheet.attrib.items():
                if key != "sheetId" and _test_local(key) == "id":
                    rid = value
                    break
            target = rels[rid]
            sheet_path = "xl/" + target.lstrip("/") if not target.startswith("xl/") else target
            root = ET.fromstring(archive.read(sheet_path))
            rows = []
            for row in root.iter():
                if _test_local(row.tag) != "row":
                    continue
                values = {}
                for cell in row:
                    if _test_local(cell.tag) != "c":
                        continue
                    ref = cell.attrib["r"]
                    letters = "".join(ch for ch in ref if ch.isalpha())
                    column = 0
                    for ch in letters.upper():
                        column = column * 26 + ord(ch) - 64
                    cell_type = cell.attrib.get("t", "n")
                    value_elem = None
                    is_elem = None
                    for child in cell:
                        tag = _test_local(child.tag)
                        if tag == "v":
                            value_elem = child
                        elif tag == "is":
                            is_elem = child
                    if cell_type == "s":
                        value = shared[int(value_elem.text)]
                    elif cell_type == "inlineStr":
                        value = "".join(
                            elem.text or "" for elem in (is_elem.iter() if is_elem is not None else [])
                            if _test_local(elem.tag) == "t"
                        )
                    elif cell_type == "str":
                        value = value_elem.text if value_elem is not None else None
                    elif cell_type == "n" or cell_type == "":
                        text = value_elem.text if value_elem is not None else None
                        if text is None:
                            value = None
                        elif any(ch in text for ch in ".eE"):
                            value = float(text)
                        else:
                            value = int(text)
                    else:
                        value = value_elem.text if value_elem is not None else None
                    values[column] = value
                if values:
                    max_col = max(values)
                    rows.append([values.get(i) for i in range(1, max_col + 1)])
            width = len(rows[0]) if rows else 0
            rows = [row + [None] * (width - len(row)) for row in rows]
            result[name] = rows
        return result


# ---------------------------------------------------------------------------
# Base fixture
# ---------------------------------------------------------------------------


class AnnotationIOTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp_path = Path(temporary.name)
        self.store = Store(self.temp_path)
        self.addCleanup(self._close_store)
        self.index = make_index(BUILD_A)
        self.store.insert(self.index, source="tests")
        self.store.put("keep", {"hello": "world"})
        self.clock = FakeClock()
        self.annotations = VariableAnnotations(self.store, clock=self.clock)
        self.addCleanup(self.annotations.close)
        self.keys = {name: variable_key(BUILD_A, name) for name, *_ in SPECS}
        self.variable_meta = {v["key"]: v for v in self.index["variables"]}

    def _close_store(self):
        try:
            self.store.db.close()
        except sqlite3.Error:
            pass

    def add_build(self, build_id=BUILD_B):
        index = make_index(build_id)
        self.store.insert(index, source="tests")
        return index

    def new_db(self, name="second", build_id=BUILD_A):
        directory = self.temp_path / name
        store = Store(directory)
        self.addCleanup(self._close_store_of, store)
        store.insert(make_index(build_id), source="tests")
        annotations = VariableAnnotations(store, clock=self.clock)
        self.addCleanup(annotations.close)
        return store, annotations

    @staticmethod
    def _close_store_of(store):
        try:
            store.db.close()
        except sqlite3.Error:
            pass

    def key(self, name, build_id=BUILD_A):
        return variable_key(build_id, name)

    def count(self, table):
        return self.store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def make_record(self, var_key=None, **overrides):
        record = {
            "build_id": BUILD_A,
            "var_key": self.key("speed_left") if var_key is None else var_key,
            "display_name": "左轮实际速度",
            "description": "左侧编码器测量的实际轮速，前进为正",
            "unit": "m/s",
            "range": {"min": -5, "max": 5},
            "enum_labels": {"0": "IDLE", "1": "RUN"},
            "tags": ["速度", "左轮"],
            "provenance": "manual",
            "author": "tester",
        }
        record.update(overrides)
        return record

    def create(self, var_key=None, **overrides):
        return self.annotations.upsert(self.make_record(var_key=var_key, **overrides))

    def annotation_row(self, record, **overrides):
        meta = self.variable_meta.get(record["var_key"], {})
        row = {
            "build_id": record["build_id"], "var_key": record["var_key"],
            "name": meta.get("name"), "file": meta.get("file"),
            "type": meta.get("type_name"), "size": meta.get("size"),
            "display_name": record.get("display_name"),
            "description": record.get("description"),
            "unit": record.get("unit"),
            "range": aio.serialize_range(record.get("range")),
            "enum_labels": aio.serialize_enum_labels(record.get("enum_labels")),
            "tags": aio.serialize_tags(record.get("tags")),
            "provenance": record.get("provenance"),
            "confidence": record.get("confidence"),
            "author": record.get("author"),
            "updated_at": "2026-12-16T00:00:00.000Z",
            "revision": record.get("revision"),
        }
        row.update(overrides)
        return row

    def valid_new_row(self, var_key=OTHER_KEY, **overrides):
        row = {
            "build_id": BUILD_A, "var_key": var_key,
            "name": "new_var", "file": "app/new.c", "type": "int", "size": 4,
            "display_name": "新变量", "description": "用于导入测试",
            "unit": "cm", "range": "0..100", "enum_labels": "0=关; 1=开",
            "tags": "导入, 测试", "provenance": "manual", "confidence": None,
            "author": "tester", "updated_at": "2026-12-16T00:00:00.000Z",
            "revision": 0,
        }
        row.update(overrides)
        return row

    def write_rows(self, path, rows, columns=None, **kwargs):
        columns = list(aio.ANNOTATION_COLUMNS) if columns is None else list(columns)
        table = [columns] + [
            [row.get(column) if isinstance(row, dict) else row[index]
             for index, column in enumerate(columns)]
            for row in rows
        ]
        return write_test_xlsx(path, table, **kwargs)

    def db_snapshot(self):
        tables = {}
        for table in ("state", "idx", TABLE, "variable_annotation_tags",
                      REVISION_TABLE, "variable_annotation_meta"):
            tables[table] = self.store.db.execute(
                f"SELECT * FROM {table} ORDER BY 1, 2"
            ).fetchall() if table in ("state", "idx", TABLE, "variable_annotation_tags",
                                      REVISION_TABLE, "variable_annotation_meta") else None
        return {
            "tables": tables,
            "annotations": self.annotations.list(),
        }


# ---------------------------------------------------------------------------
# Export tests
# ---------------------------------------------------------------------------


class ExportTests(AnnotationIOTestCase):
    def test_export_structure_chinese_fields_and_stdlib_readback(self):
        manual = self.create()
        code_key = self.key("battery_voltage")
        ai = self.annotations.upsert(self.make_record(
            var_key=code_key, display_name="电池电压", description="电池端电压",
            unit="V", range={"min": 9.0, "max": 14.5},
            enum_labels={"0": "正常", "1": "欠压"}, tags=["电源", "电压"],
            provenance="code-ai", confidence=0.75, author="heuristic-v1",
        ))
        output = self.temp_path / "annotations.xlsx"
        result = aio.export_xlsx(
            self.annotations, output, store=self.store, exported_at="2026-12-16T01:02:03.004Z"
        )
        self.assertEqual(result["format_version"], aio.FORMAT_VERSION)
        self.assertEqual(result["annotation_count"], 2)
        self.assertEqual(result["variable_row_count"], len(SPECS))
        self.assertEqual(result["unannotated_variable_count"], len(SPECS) - 2)
        self.assertEqual(result["sheets"], ["Annotations", "Variables", "Meta"])
        self.assertTrue(output.is_file())

        with zipfile.ZipFile(output) as archive:
            names = set(archive.namelist())
            self.assertIn("[Content_Types].xml", names)
            self.assertIn("xl/workbook.xml", names)
            self.assertIn("xl/worksheets/sheet1.xml", names)
            self.assertIn("xl/sharedStrings.xml", names)
            self.assertFalse(any("externalLinks" in name for name in names))
            self.assertFalse(any("vbaProject" in name for name in names))

        sheets = read_xlsx_stdlib(output)
        self.assertEqual(set(sheets), {"Annotations", "Variables", "Meta"})
        annotations_rows = sheets["Annotations"]
        self.assertEqual(annotations_rows[0], list(aio.ANNOTATION_COLUMNS))
        self.assertEqual(len(annotations_rows), 3)
        by_key = {row[1]: row for row in annotations_rows[1:]}
        row = by_key[manual["var_key"]]
        columns = {name: row[index] for index, name in enumerate(aio.ANNOTATION_COLUMNS)}
        self.assertEqual(columns["build_id"], BUILD_A)
        self.assertEqual(columns["name"], "speed_left")
        self.assertEqual(columns["file"], "control/speed_control.c")
        self.assertEqual(columns["type"], "float")
        self.assertEqual(columns["size"], 4)
        self.assertEqual(columns["display_name"], "左轮实际速度")
        self.assertIn("编码器", columns["description"])
        self.assertEqual(columns["unit"], "m/s")
        self.assertEqual(columns["range"], "-5..5")
        self.assertEqual(columns["enum_labels"], "0=IDLE; 1=RUN")
        self.assertEqual(columns["tags"], "速度, 左轮")
        self.assertEqual(columns["provenance"], "manual")
        self.assertIsNone(columns["confidence"])
        self.assertEqual(columns["author"], "tester")
        self.assertEqual(columns["updated_at"], aio._format_timestamp(manual["updated_at"]))
        self.assertRegex(columns["updated_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
        self.assertEqual(columns["revision"], 1)
        ai_columns = {
            name: by_key[code_key][index] for index, name in enumerate(aio.ANNOTATION_COLUMNS)
        }
        self.assertEqual(ai_columns["display_name"], "电池电压")
        self.assertEqual(ai_columns["range"], "9.0..14.5")
        self.assertEqual(ai_columns["enum_labels"], "0=正常; 1=欠压")
        self.assertEqual(ai_columns["tags"], "电源, 电压")
        self.assertEqual(ai_columns["provenance"], "code-ai")
        self.assertEqual(ai_columns["confidence"], 0.75)

        variables_rows = sheets["Variables"]
        self.assertEqual(variables_rows[0], list(aio.VARIABLE_COLUMNS))
        self.assertEqual(len(variables_rows), len(SPECS) + 1)
        var_by_key = {
            row[1]: {name: row[index] for index, name in enumerate(aio.VARIABLE_COLUMNS)}
            for row in variables_rows[1:]
        }
        self.assertEqual(var_by_key[manual["var_key"]]["annotated"], "true")
        self.assertEqual(var_by_key[manual["var_key"]]["display_name"], "左轮实际速度")
        unannotated = var_by_key[self.key("debug_blob")]
        self.assertEqual(unannotated["name"], "debug_blob")
        self.assertEqual(unannotated["writable"], "false")
        self.assertEqual(unannotated["readable"], "false")
        self.assertEqual(unannotated["annotated"], "false")
        for column in ("display_name", "description", "unit", "range", "enum_labels",
                       "tags", "provenance", "confidence", "author", "updated_at", "revision"):
            self.assertIsNone(unannotated[column], column)

        meta = {
            row[0]: (row[1] if len(row) > 1 else None)
            for row in sheets["Meta"][1:]
        }
        self.assertEqual(sheets["Meta"][0], ["key", "value"])
        self.assertEqual(meta["format_version"], "1")
        self.assertEqual(meta["exported_at"], "2026-12-16T01:02:03.004Z")
        self.assertEqual(meta["build_ids"], BUILD_A)
        self.assertEqual(meta["annotation_count"], "2")
        self.assertEqual(meta["variable_count"], str(len(SPECS)))
        self.assertEqual(meta["unannotated_variable_count"], str(len(SPECS) - 2))
        self.assertIsNone(meta["build_id_filter"])
        # Existing Store state is not disturbed by export.
        self.assertEqual(self.store.get("keep"), {"hello": "world"})

    @unittest.skipUnless(HAVE_OPENPYXL, "openpyxl not installed")
    def test_export_opens_with_openpyxl_and_handles_chinese(self):
        self.create()
        output = self.temp_path / "openpyxl.xlsx"
        aio.export_xlsx(self.annotations, output, store=self.store)
        workbook = openpyxl.load_workbook(output, data_only=True)
        self.assertEqual(workbook.sheetnames, ["Annotations", "Variables", "Meta"])
        sheet = workbook["Annotations"]
        self.assertEqual([cell.value for cell in sheet[1]], list(aio.ANNOTATION_COLUMNS))
        values = [cell.value for cell in sheet[2]]
        self.assertEqual(values[6], "左轮实际速度")
        self.assertIn("编码器", values[7])
        self.assertEqual(values[9], "-5..5")
        self.assertEqual(values[10], "0=IDLE; 1=RUN")
        self.assertEqual(values[11], "速度, 左轮")
        self.assertTrue(any(
            cell.value == "左轮实际速度" for row in sheet.iter_rows() for cell in row
        ))
        metadata = workbook["Meta"]
        meta = {
            metadata.cell(row=index, column=1).value:
            metadata.cell(row=index, column=2).value
            for index in range(2, metadata.max_row + 1)
        }
        self.assertEqual(meta["format_version"], "1")
        workbook.close()

    def test_export_empty_database_and_empty_annotations(self):
        # Base fixture has an index but no annotations: Annotations header-only,
        # Variables lists every variable as unannotated.
        output = self.temp_path / "empty-annotations.xlsx"
        result = aio.export_xlsx(self.annotations, output, store=self.store)
        self.assertEqual(result["annotation_count"], 0)
        self.assertEqual(result["variable_row_count"], len(SPECS))
        self.assertEqual(result["unannotated_variable_count"], len(SPECS))
        sheets = read_xlsx_stdlib(output)
        self.assertEqual(sheets["Annotations"], [list(aio.ANNOTATION_COLUMNS)])
        self.assertEqual(len(sheets["Variables"]), len(SPECS) + 1)
        for row in sheets["Variables"][1:]:
            self.assertEqual(row[13], "false")
            self.assertIsNone(row[14] if len(row) > 14 else None)

        # Completely empty Store: all three sheets still exist and open cleanly.
        empty_store = Store(self.temp_path / "empty_store")
        self.addCleanup(self._close_store_of, empty_store)
        empty_annotations = VariableAnnotations(empty_store)
        self.addCleanup(empty_annotations.close)
        output2 = self.temp_path / "empty-store.xlsx"
        result2 = aio.export_xlsx(empty_annotations, output2, store=empty_store)
        self.assertEqual(result2["annotation_count"], 0)
        self.assertEqual(result2["variable_row_count"], 0)
        sheets2 = read_xlsx_stdlib(output2)
        self.assertEqual(sheets2["Annotations"], [list(aio.ANNOTATION_COLUMNS)])
        self.assertEqual(sheets2["Variables"], [list(aio.VARIABLE_COLUMNS)])
        self.assertIn(["format_version", "1"], sheets2["Meta"])
        self.assertIn(["annotation_count", "0"], sheets2["Meta"])
        if HAVE_OPENPYXL:
            workbook = openpyxl.load_workbook(output)
            self.assertEqual(workbook["Annotations"].max_row, 1)
            self.assertEqual(workbook["Variables"].max_row, len(SPECS) + 1)
            workbook.close()
            workbook2 = openpyxl.load_workbook(output2)
            self.assertEqual(workbook2["Annotations"].max_row, 1)
            self.assertEqual(workbook2["Variables"].max_row, 1)
            workbook2.close()

    def test_export_filters_build_flags_tag_provenance_and_orphan(self):
        self.add_build(BUILD_B)
        speed_key = self.key("speed_left")
        voltage_key = self.key("battery_voltage")
        self.create(var_key=speed_key)
        self.annotations.upsert(self.make_record(
            var_key=voltage_key, display_name="电池电压", tags=["电源"],
            provenance="code-ai", confidence=0.8,
        ))
        b_key = variable_key(BUILD_B, "speed_left")
        self.annotations.upsert(self.make_record(
            build_id=BUILD_B, var_key=b_key, display_name="B 轮速", tags=["速度"],
            provenance="imported", author="team",
        ))
        orphan_key = "9" * 32
        self.annotations.upsert(self.make_record(
            build_id=BUILD_C, var_key=orphan_key, display_name="孤儿标注",
            provenance="manual", tags=["孤儿"],
        ))

        # build filter
        out_a = self.temp_path / "build-a.xlsx"
        result_a = aio.export_xlsx(self.annotations, out_a, store=self.store, build_id=BUILD_A)
        self.assertEqual(result_a["annotation_count"], 2)
        self.assertEqual(result_a["variable_row_count"], len(SPECS))
        rows_a = read_xlsx_stdlib(out_a)["Annotations"]
        self.assertEqual({row[0] for row in rows_a[1:]}, {BUILD_A})
        meta_a = {row[0]: (row[1] if len(row) > 1 else None)
                  for row in read_xlsx_stdlib(out_a)["Meta"][1:]}
        self.assertEqual(meta_a["build_id_filter"], BUILD_A)

        # flags=annotated / unannotated
        out_ann = self.temp_path / "annotated.xlsx"
        result_ann = aio.export_xlsx(
            self.annotations, out_ann, store=self.store, build_id=BUILD_A,
            flags="annotated,writable",
        )
        # battery_voltage is not writable, so only speed_left remains.
        self.assertEqual(result_ann["annotation_count"], 1)
        self.assertEqual(result_ann["variable_row_count"], 1)
        self.assertEqual(read_xlsx_stdlib(out_ann)["Annotations"][1][1], speed_key)

        out_unann = self.temp_path / "unannotated.xlsx"
        result_unann = aio.export_xlsx(
            self.annotations, out_unann, store=self.store, build_id=BUILD_A,
            flags=["unannotated"],
        )
        self.assertEqual(result_unann["annotation_count"], 0)
        self.assertEqual(result_unann["variable_row_count"], len(SPECS) - 2)
        self.assertEqual(read_xlsx_stdlib(out_unann)["Annotations"],
                         [list(aio.ANNOTATION_COLUMNS)])

        # flags=orphan / provenance / tag
        out_orphan = self.temp_path / "orphan.xlsx"
        result_orphan = aio.export_xlsx(
            self.annotations, out_orphan, store=self.store, flags={"orphan": True}
        )
        self.assertEqual(result_orphan["annotation_count"], 1)
        self.assertEqual(result_orphan["variable_row_count"], 1)
        orphan_row = read_xlsx_stdlib(out_orphan)["Annotations"][1]
        self.assertEqual(orphan_row[1], orphan_key)
        self.assertIsNone(orphan_row[2])  # name blank for orphan
        var_orphan = read_xlsx_stdlib(out_orphan)["Variables"][1]
        self.assertEqual(var_orphan[1], orphan_key)
        self.assertIsNone(var_orphan[2])
        self.assertEqual(var_orphan[13], "true")

        out_tag = self.temp_path / "tag.xlsx"
        result_tag = aio.export_xlsx(
            self.annotations, out_tag, store=self.store, tag="电源"
        )
        self.assertEqual(result_tag["annotation_count"], 1)
        self.assertEqual(read_xlsx_stdlib(out_tag)["Annotations"][1][1], voltage_key)

        out_prov = self.temp_path / "prov.xlsx"
        result_prov = aio.export_xlsx(
            self.annotations, out_prov, store=self.store, provenance="imported"
        )
        self.assertEqual(result_prov["annotation_count"], 1)
        self.assertEqual(read_xlsx_stdlib(out_prov)["Annotations"][1][0], BUILD_B)

        # mapping flag {"annotated": True, "writable": True}
        out_map = self.temp_path / "map.xlsx"
        result_map = aio.export_xlsx(
            self.annotations, out_map, store=self.store, build_id=BUILD_A,
            flags={"annotated": True, "writable": True},
        )
        self.assertEqual(result_map["annotation_count"], 1)
        self.assertEqual(result_map["variable_row_count"], 1)

        with self.assertRaises(AnnotationValidationError):
            aio.export_xlsx(self.annotations, self.temp_path / "bad.xlsx", flags="bogus")
        with self.assertRaises(AnnotationValidationError):
            aio.export_xlsx(
                self.annotations, self.temp_path / "bad2.xlsx",
                flags=["annotated", "unannotated"],
            )

    def test_export_escaping_and_full_roundtrip_through_fresh_db(self):
        special_key = self.key("drive_mode")
        special = self.annotations.upsert(self.make_record(
            var_key=special_key, display_name="模式;=特殊", description="第一行\n第二行",
            unit="%", range={"min": 0},
            enum_labels={"0": "空闲;待机", "1": "运行=加速", "2": "路径\\返回"},
            tags=["速度,左轮", "a\\b", "中文标签"],
            provenance="manual", author="测试员",
        ))
        narrow = self.annotations.upsert(self.make_record(
            var_key=self.key("speed_right"), display_name="右轮", range={"max": 10.5},
            enum_labels={}, tags=[], provenance="imported", author=None,
        ))
        output = self.temp_path / "special.xlsx"
        aio.export_xlsx(self.annotations, output, store=self.store)
        rows = read_xlsx_stdlib(output)["Annotations"][1:]
        by_key = {row[1]: row for row in rows}
        columns = {name: by_key[special_key][i] for i, name in enumerate(aio.ANNOTATION_COLUMNS)}
        self.assertEqual(columns["range"], "0..")
        self.assertIn("\\;", columns["enum_labels"])
        self.assertIn("\\=", columns["enum_labels"])
        self.assertIn("\\\\", columns["enum_labels"])
        self.assertIn("\\,", columns["tags"])
        self.assertIn("中文标签", columns["tags"])
        self.assertEqual(columns["description"], "第一行\n第二行")
        narrow_cols = {
            name: by_key[narrow["var_key"]][i] for i, name in enumerate(aio.ANNOTATION_COLUMNS)
        }
        self.assertEqual(narrow_cols["range"], "..10.5")
        self.assertIsNone(narrow_cols["enum_labels"])
        self.assertIsNone(narrow_cols["tags"])

        _store2, annotations2 = self.new_db("roundtrip")
        result = aio.import_xlsx(output, annotations2, apply=True)
        self.assertEqual(result["summary"]["create"], 2)
        self.assertEqual(result["summary"]["conflict"], 0)
        loaded = annotations2.get(BUILD_A, special_key)
        for field in ("build_id", "var_key", "display_name", "description", "unit",
                      "range", "enum_labels", "tags", "provenance", "confidence", "author"):
            self.assertEqual(loaded[field], special[field], field)
        self.assertEqual(loaded["revision"], 1)
        loaded_narrow = annotations2.get(BUILD_A, narrow["var_key"])
        self.assertEqual(loaded_narrow["range"], {"max": 10.5})
        self.assertEqual(loaded_narrow["enum_labels"], {})
        self.assertEqual(loaded_narrow["tags"], [])
        self.assertIsNone(loaded_narrow["author"])


# ---------------------------------------------------------------------------
# Import: dry-run / apply / conflicts
# ---------------------------------------------------------------------------


class ImportBehaviourTests(AnnotationIOTestCase):
    def test_import_dry_run_previews_without_writing(self):
        existing = self.create()
        output = self.temp_path / "dry.xlsx"
        updated = self.annotation_row(existing, display_name="左轮速度（修改）")
        new_row = self.valid_new_row()
        self.write_rows(output, [updated, new_row])
        before = self.db_snapshot()
        result = aio.import_xlsx(output, self.annotations)
        self.assertTrue(result["dry_run"])
        self.assertFalse(result["apply"])
        self.assertEqual(result["summary"], {
            "total": 2, "create": 1, "update": 1, "unchanged": 0,
            "conflict": 0, "applied": 0, "skipped": 2,
        })
        self.assertEqual(result["conflicts"], [])
        by_key = {item["var_key"]: item for item in result["items"]}
        self.assertEqual(by_key[existing["var_key"]]["action"], "update")
        self.assertFalse(by_key[existing["var_key"]]["applied"])
        self.assertEqual(
            by_key[existing["var_key"]]["changes"]["display_name"]["new"],
            "左轮速度（修改）",
        )
        self.assertEqual(by_key[OTHER_KEY]["action"], "create")
        self.assertIsNone(by_key[OTHER_KEY]["existing"])
        self.assertIsNone(by_key[OTHER_KEY]["stored"])
        self.assertEqual(self.db_snapshot(), before)
        self.assertEqual(self.count(REVISION_TABLE), 1)

    def test_import_apply_create_update_unchanged_semantics(self):
        existing = self.create()
        keep = self.create(var_key=self.key("battery_voltage"), display_name="电池")
        output = self.temp_path / "apply.xlsx"
        rows = [
            self.annotation_row(existing, display_name="左轮速度（Excel 修改）", tags="速度, 左轮, 已确认"),
            self.annotation_row(keep),
            self.valid_new_row(),
        ]
        self.write_rows(output, rows)
        before_revisions = self.count(REVISION_TABLE)
        result = aio.import_xlsx(output, self.annotations, apply=True)
        self.assertFalse(result["dry_run"])
        self.assertEqual(result["summary"], {
            "total": 3, "create": 1, "update": 1, "unchanged": 1,
            "conflict": 0, "applied": 2, "skipped": 1,
        })
        by_key = {item["var_key"]: item for item in result["items"]}
        self.assertTrue(by_key[existing["var_key"]]["applied"])
        self.assertEqual(by_key[existing["var_key"]]["stored"]["revision"], 2)
        self.assertEqual(by_key[existing["var_key"]]["stored"]["display_name"],
                         "左轮速度（Excel 修改）")
        self.assertEqual(by_key[existing["var_key"]]["stored"]["tags"],
                         ["速度", "左轮", "已确认"])
        unchanged = by_key[keep["var_key"]]
        self.assertEqual(unchanged["action"], "unchanged")
        self.assertFalse(unchanged["applied"])
        self.assertEqual(self.annotations.get(BUILD_A, keep["var_key"])["revision"], 1)
        created = self.annotations.get(BUILD_A, OTHER_KEY)
        self.assertEqual(created["revision"], 1)
        self.assertEqual(created["display_name"], "新变量")
        self.assertEqual(created["range"], {"min": 0, "max": 100})
        self.assertEqual(created["enum_labels"], {"0": "关", "1": "开"})
        self.assertEqual(created["tags"], ["导入", "测试"])
        self.assertEqual(self.count(REVISION_TABLE), before_revisions + 2)
        # Upsert API also accepts a Store directly (wrapped internally).
        result2 = aio.import_xlsx(output, self.store, apply=False)
        self.assertEqual(result2["summary"]["unchanged"], 3)
        self.assertEqual(self.store.get("keep"), {"hello": "world"})

    def test_import_revision_mismatch_conflict_is_reported_and_skipped(self):
        first = self.create()
        second = self.create(var_key=self.key("battery_voltage"), display_name="电池")
        # Local annotation has moved from revision 1 to revision 2.
        self.clock.advance()
        current = self.annotations.upsert(
            {"build_id": BUILD_A, "var_key": first["var_key"],
             "display_name": "本地已改", "provenance": "manual", "author": "local"},
            expected_revision=first["revision"],
        )
        self.assertEqual(current["revision"], 2)
        output = self.temp_path / "conflict.xlsx"
        stale = self.annotation_row(first, display_name="旧导出内容", revision=1)
        new_row = self.valid_new_row()
        self.write_rows(output, [stale, new_row])
        before_local = self.annotations.get(BUILD_A, first["var_key"])
        result = aio.import_xlsx(output, self.annotations, apply=True)
        self.assertEqual(result["summary"]["conflict"], 1)
        self.assertEqual(result["summary"]["create"], 1)
        self.assertEqual(result["summary"]["applied"], 1)
        self.assertEqual(len(result["conflicts"]), 1)
        conflict = result["conflicts"][0]
        self.assertEqual(conflict["code"], "revision_mismatch")
        self.assertEqual(conflict["row"], 2)
        self.assertEqual(conflict["var_key"], first["var_key"])
        self.assertEqual(conflict["existing"]["revision"], 2)
        self.assertEqual(self.annotations.get(BUILD_A, first["var_key"]), before_local)
        self.assertEqual(self.annotations.get(BUILD_A, OTHER_KEY)["revision"], 1)
        # Conflict does not create any row in the revision log for the skipped key.
        revisions = self.annotations.revisions(BUILD_A, first["var_key"])
        self.assertEqual([item["revision"] for item in revisions], [2, 1])
        # Dry-run also reports the conflict and never writes.
        before = self.db_snapshot()
        dry = aio.import_xlsx(output, self.annotations)
        self.assertEqual(dry["summary"]["conflict"], 1)
        self.assertEqual(dry["summary"]["unchanged"], 1)
        self.assertEqual(dry["summary"]["applied"], 0)
        self.assertEqual([item["code"] for item in dry["conflicts"]],
                         ["revision_mismatch"])
        self.assertEqual(self.db_snapshot(), before)

    def test_import_provenance_protection_and_explicit_force(self):
        manual = self.create()
        output = self.temp_path / "imported.xlsx"
        incoming = self.annotation_row(
            manual, display_name="导入覆盖", provenance="imported", author="team", revision=1
        )
        self.write_rows(output, [incoming])
        before = self.db_snapshot()
        dry = aio.import_xlsx(output, self.annotations)
        self.assertEqual(dry["summary"]["conflict"], 1)
        self.assertEqual(dry["conflicts"][0]["code"], "provenance_protected")
        self.assertEqual(self.db_snapshot(), before)
        applied = aio.import_xlsx(output, self.annotations, apply=True)
        self.assertEqual(applied["summary"]["applied"], 0)
        self.assertEqual(applied["summary"]["conflict"], 1)
        self.assertEqual(self.annotations.get(BUILD_A, manual["var_key"]), manual)
        self.assertEqual(self.annotations.get(BUILD_A, manual["var_key"])["revision"], 1)
        # force must be opted into explicitly; it is never automatic.
        forced_preview = aio.import_xlsx(output, self.annotations, force=True)
        self.assertEqual(forced_preview["summary"]["conflict"], 0)
        self.assertEqual(forced_preview["summary"]["update"], 1)
        self.assertEqual(self.db_snapshot(), before)
        forced = aio.import_xlsx(output, self.annotations, apply=True, force=True)
        self.assertEqual(forced["summary"]["applied"], 1)
        stored = self.annotations.get(BUILD_A, manual["var_key"])
        self.assertEqual(stored["provenance"], "imported")
        self.assertEqual(stored["display_name"], "导入覆盖")
        self.assertEqual(stored["revision"], 2)
        self.assertTrue(any("force=True" in text for text in forced["warnings"]))

        # imported cannot be overwritten by code-ai without force either.
        code_row = self.annotation_row(
            stored, display_name="AI 内容", provenance="code-ai", confidence=0.9,
            author="model", revision=stored["revision"],
        )
        output2 = self.temp_path / "codeai.xlsx"
        self.write_rows(output2, [code_row])
        result = aio.import_xlsx(output2, self.annotations, apply=True)
        self.assertEqual(result["conflicts"][0]["code"], "provenance_protected")
        self.assertEqual(self.annotations.get(BUILD_A, manual["var_key"]), stored)

    def test_import_revision_cross_db_and_force_reanchor_semantics(self):
        # Positive file revision creates normally when the destination has no row.
        output = self.temp_path / "cross-db.xlsx"
        row = self.valid_new_row(revision=5)
        self.write_rows(output, [row])
        _store2, annotations2 = self.new_db("fresh")
        created = aio.import_xlsx(output, annotations2, apply=True)
        self.assertEqual(created["summary"]["create"], 1)
        stored = annotations2.get(BUILD_A, OTHER_KEY)
        self.assertEqual(stored["revision"], 1)
        self.assertEqual(stored["display_name"], "新变量")

        # Blank/zero revision means "expected new": existing row conflicts.
        existing = self.create()
        output2 = self.temp_path / "zero-rev.xlsx"
        self.write_rows(output2, [self.annotation_row(existing, display_name="新名", revision=0)])
        result = aio.import_xlsx(output2, self.annotations, apply=True)
        self.assertEqual(result["summary"]["applied"], 0)
        self.assertEqual(result["conflicts"][0]["code"], "revision_mismatch")
        self.assertEqual(self.annotations.get(BUILD_A, existing["var_key"]), existing)

        # A different positive file revision conflicts, unless force=True; even
        # with force, expected_revision is anchored to the currently observed
        # revision, so a concurrent update still cannot be silently lost.
        output3 = self.temp_path / "diff-rev.xlsx"
        self.write_rows(output3, [self.annotation_row(existing, display_name="文件版本", revision=10)])
        dry = aio.import_xlsx(output3, self.annotations)
        self.assertEqual(dry["conflicts"][0]["code"], "revision_mismatch")
        forced = aio.import_xlsx(output3, self.annotations, apply=True, force=True)
        self.assertEqual(forced["summary"]["applied"], 1)
        updated = self.annotations.get(BUILD_A, existing["var_key"])
        self.assertEqual(updated["display_name"], "文件版本")
        self.assertEqual(updated["revision"], 2)

    def test_import_calls_variable_annotations_api_with_expected_revision_and_force(self):
        existing = self.make_record(
            var_key=self.key("speed_left"), revision=1, created_at=1, updated_at=1,
        )
        existing = {
            "build_id": BUILD_A, "var_key": self.key("speed_left"),
            "display_name": "旧名", "description": None, "unit": None,
            "range": None, "enum_labels": {}, "tags": [], "provenance": "manual",
            "confidence": None, "author": None, "created_at": 1, "updated_at": 1,
            "revision": 1,
        }

        class FakeAnnotations:
            def __init__(self, current):
                self.current = current
                self.upserts = []

            def get(self, build_id, var_key):
                if self.current and (build_id, var_key) == (
                    self.current["build_id"], self.current["var_key"]
                ):
                    return dict(self.current)
                return None

            def list(self, *args, **kwargs):
                return []

            def upsert(self, record, *, expected_revision=None, force=False):
                self.upserts.append({
                    "record": dict(record),
                    "expected_revision": expected_revision,
                    "force": force,
                })
                result = dict(record)
                result.update({
                    "created_at": 1, "updated_at": 2,
                    "revision": (self.current or {}).get("revision", 0) + 1,
                })
                if result["revision"] <= 0:
                    result["revision"] = 1
                self.current = result
                return result

        output = self.temp_path / "api.xlsx"
        row = self.annotation_row(existing, display_name="API 新名", revision=1)
        self.write_rows(output, [row])
        fake = FakeAnnotations(existing)
        dry = aio.import_xlsx(output, fake)
        self.assertEqual(dry["summary"]["update"], 1)
        self.assertEqual(fake.upserts, [])
        applied = aio.import_xlsx(output, fake, apply=True)
        self.assertEqual(applied["summary"]["applied"], 1)
        self.assertEqual(len(fake.upserts), 1)
        call = fake.upserts[0]
        self.assertEqual(call["expected_revision"], 1)
        self.assertIs(call["force"], False)
        self.assertEqual(call["record"]["display_name"], "API 新名")
        self.assertEqual(set(call["record"]), {"build_id", "var_key", *aio.ANNOTATION_FIELDS})

        # Conflict path must not call upsert at all.
        fake2 = FakeAnnotations(existing)
        protected_row = self.annotation_row(
            existing, display_name="受保护", provenance="imported", revision=1
        )
        output2 = self.temp_path / "api-conflict.xlsx"
        self.write_rows(output2, [protected_row])
        conflict = aio.import_xlsx(output2, fake2, apply=True)
        self.assertEqual(conflict["summary"]["conflict"], 1)
        self.assertEqual(fake2.upserts, [])

        # Explicit force is forwarded to upsert.
        fake3 = FakeAnnotations(existing)
        forced = aio.import_xlsx(output2, fake3, apply=True, force=True)
        self.assertEqual(forced["summary"]["applied"], 1)
        self.assertIs(fake3.upserts[0]["force"], True)
        self.assertEqual(fake3.upserts[0]["expected_revision"], 1)

    @unittest.skipUnless(HAVE_OPENPYXL, "openpyxl not installed")
    def test_openpyxl_modified_export_can_be_imported(self):
        existing = self.create()
        output = self.temp_path / "edited.xlsx"
        aio.export_xlsx(self.annotations, output, store=self.store)
        workbook = openpyxl.load_workbook(output)
        sheet = workbook["Annotations"]
        headers = {cell.value: index for index, cell in enumerate(sheet[1], start=1)}
        sheet.cell(row=2, column=headers["display_name"], value="openpyxl 修改")
        sheet.cell(row=2, column=headers["tags"], value="速度, openpyxl")
        edited = self.temp_path / "edited-openpyxl.xlsx"
        workbook.save(edited)
        workbook.close()
        result = aio.import_xlsx(edited, self.annotations, apply=True)
        self.assertEqual(result["summary"]["update"], 1)
        stored = self.annotations.get(BUILD_A, existing["var_key"])
        self.assertEqual(stored["display_name"], "openpyxl 修改")
        self.assertEqual(stored["tags"], ["速度", "openpyxl"])
        self.assertEqual(stored["revision"], 2)


# ---------------------------------------------------------------------------
# Import: strict validation and unsafe/corrupt files
# ---------------------------------------------------------------------------


class ImportValidationTests(AnnotationIOTestCase):
    def assert_import_error(self, path, fragment=None):
        with self.assertRaises(aio.AnnotationImportError) as caught:
            aio.import_xlsx(path, self.annotations)
        self.assertIsInstance(caught.exception, aio.AnnotationIOError)
        self.assertTrue(caught.exception.errors)
        if fragment is not None:
            message = str(caught.exception) + " " + json.dumps(
                caught.exception.errors, ensure_ascii=False
            )
            self.assertIn(fragment, message)
        return caught.exception

    def test_import_rejects_header_missing_unknown_duplicate_and_empty(self):
        path = self.temp_path / "header-bad.xlsx"
        write_test_xlsx(path, [])
        self.assert_import_error(path, "为空")
        write_test_xlsx(path, [[
            "build_id", "var_key", "display_name"
        ]])  # missing columns
        self.assert_import_error(path, "缺少必需列")
        columns = list(aio.ANNOTATION_COLUMNS) + ["extra"]
        row = self.valid_new_row()
        write_test_xlsx(path, [
            columns,
            [row.get(name) for name in aio.ANNOTATION_COLUMNS] + ["x"],
        ])
        self.assert_import_error(path, "未知列")
        dup_columns = list(aio.ANNOTATION_COLUMNS) + ["display_name"]
        write_test_xlsx(path, [
            dup_columns,
            [row.get(name) for name in aio.ANNOTATION_COLUMNS] + ["重复"],
        ])
        self.assert_import_error(path, "表头重复列")
        numeric_header = list(aio.ANNOTATION_COLUMNS)
        numeric_header[0] = 123
        write_test_xlsx(path, [
            numeric_header,
            [row.get(name) for name in aio.ANNOTATION_COLUMNS],
        ])
        self.assert_import_error(path, "表头必须是字符串")
        # Data cell outside header columns.
        table = [list(aio.ANNOTATION_COLUMNS),
                 [row.get(name) for name in aio.ANNOTATION_COLUMNS] + ["超出表头"]]
        write_test_xlsx(path, table)
        self.assert_import_error(path, "未知列")
        # Sheet with wrong name / missing Annotations.
        write_test_xlsx(path, [list(aio.ANNOTATION_COLUMNS)], sheet_name="Other")
        self.assert_import_error(path, "缺少 Annotations 工作表")

    def test_import_rejects_duplicate_var_key_rows(self):
        path = self.temp_path / "duplicate.xlsx"
        row1 = self.valid_new_row()
        row2 = self.valid_new_row(display_name="第二行")
        self.write_rows(path, [row1, row2])
        before = self.db_snapshot()
        error = self.assert_import_error(path, "重复的 (build_id, var_key)")
        self.assertTrue(any("var_key" == item["column"] for item in error.errors))
        self.assertEqual(self.db_snapshot(), before)
        # Same var_key under a different build is not a duplicate key.
        path2 = self.temp_path / "different-build.xlsx"
        self.write_rows(path2, [row1, self.valid_new_row(build_id=BUILD_B)])
        result = aio.import_xlsx(path2, self.annotations)
        self.assertEqual(result["summary"]["total"], 2)

    def test_import_rejects_invalid_field_values_strictly(self):
        base = self.valid_new_row()
        cases = [
            ("build_id numeric", {"build_id": 12345}, "build_id"),
            ("build_id blank", {"build_id": ""}, "build_id"),
            ("build_id whitespace", {"build_id": "a a"}, "build_id"),
            ("var_key blank", {"var_key": "  "}, "var_key"),
            ("var_key numeric", {"var_key": 42}, "var_key"),
            ("display_name numeric", {"display_name": 12}, "display_name"),
            ("display_name too long", {"display_name": "x" * 257}, "display_name"),
            ("display_name control", {"display_name": "bad\tname"}, "display_name"),
            ("unit newline", {"unit": "m\ns"}, "unit"),
            ("description too long", {"description": "d" * 4001}, "description"),
            ("author too long", {"author": "a" * 129}, "author"),
            ("range min>max", {"range": "5..1"}, "range"),
            ("range gibberish", {"range": "1~5"}, "range"),
            ("range triple dot", {"range": "1...5"}, "range"),
            ("range empty separator", {"range": ".."}, "range"),
            ("range nan", {"range": "nan..1"}, "range"),
            ("range numeric cell", {"range": 12}, "range"),
            ("enum missing equals", {"enum_labels": "0IDLE"}, "enum_labels"),
            ("enum duplicate key", {"enum_labels": "0=A; 0=B"}, "enum_labels"),
            ("enum empty label", {"enum_labels": "0="}, "enum_labels"),
            ("enum blank key", {"enum_labels": " =A"}, "enum_labels"),
            ("tags empty item", {"tags": "a,,b"}, "tags"),
            ("tags numeric", {"tags": 12}, "tags"),
            ("tags too many", {"tags": ", ".join(f"t{i}" for i in range(33))}, "tags"),
            ("provenance invalid", {"provenance": "robot"}, "provenance"),
            ("provenance blank", {"provenance": ""}, "provenance"),
            ("provenance numeric", {"provenance": 1}, "provenance"),
            ("confidence >1", {"confidence": 1.5}, "confidence"),
            ("confidence negative", {"confidence": -0.1}, "confidence"),
            ("confidence text", {"confidence": "high"}, "confidence"),
            ("confidence nan text", {"confidence": "nan"}, "confidence"),
            ("confidence bool", {"confidence": True}, "confidence"),
            ("code-ai missing confidence", {
                "provenance": "code-ai", "confidence": None,
            }, "confidence"),
            ("all content empty", {
                "display_name": None, "description": None, "unit": None,
                "range": None, "enum_labels": None, "tags": None,
            }, "不能全为空"),
            ("updated_at invalid", {"updated_at": "2026-12-16 10:00:00"}, "updated_at"),
            ("revision negative", {"revision": -1}, "revision"),
            ("revision float", {"revision": 1.5}, "revision"),
            ("revision text", {"revision": "abc"}, "revision"),
            ("size zero", {"size": 0}, "size"),
            ("size text", {"size": "four"}, "size"),
            ("name numeric", {"name": 123}, "name"),
            ("file control", {"file": "a\nb"}, "file"),
        ]
        for label, overrides, expected_column in cases:
            with self.subTest(label=label):
                path = self.temp_path / f"bad-{abs(hash(label))}.xlsx"
                self.write_rows(path, [self.valid_new_row(**overrides)])
                before = self.db_snapshot()
                error = self.assert_import_error(path)
                if expected_column is not None:
                    if label == "all content empty":
                        self.assertTrue(any(expected_column in item["message"]
                                            or item["column"] is None
                                            for item in error.errors), error.errors)
                    else:
                        self.assertTrue(
                            any(item["column"] == expected_column for item in error.errors),
                            (label, error.errors),
                        )
                self.assertEqual(self.db_snapshot(), before)

    def test_import_rejects_invalid_annotation_escapes_and_boolean_cells(self):
        path = self.temp_path / "escapes.xlsx"
        self.write_rows(path, [self.valid_new_row(tags="a\\q, b")])
        self.assert_import_error(path, "转义")
        self.write_rows(path, [self.valid_new_row(enum_labels="0=A\\q")])
        self.assert_import_error(path, "转义")
        # Boolean cell in a text field is rejected as a wrong cell type.
        row = self.valid_new_row()
        values = [row.get(name) for name in aio.ANNOTATION_COLUMNS]
        index = list(aio.ANNOTATION_COLUMNS).index("display_name")
        values[index] = True
        write_test_xlsx(path, [list(aio.ANNOTATION_COLUMNS), values])
        self.assert_import_error(path, "display_name")

    def test_import_rejects_corrupt_formula_external_macro_and_unsafe_files(self):
        valid = self.temp_path / "base-valid.xlsx"
        self.write_rows(valid, [self.valid_new_row()])
        before = self.db_snapshot()

        garbage = self.temp_path / "garbage.xlsx"
        garbage.write_bytes(b"not a zip file at all")
        with self.assertRaises(aio.AnnotationFileError):
            aio.import_xlsx(garbage, self.annotations)
        truncated = self.temp_path / "truncated.xlsx"
        truncated.write_bytes(valid.read_bytes()[:120])
        with self.assertRaises(aio.AnnotationFileError):
            aio.import_xlsx(truncated, self.annotations)
        with self.assertRaises(aio.AnnotationFileError):
            aio.import_xlsx(self.temp_path / "missing.xlsx", self.annotations)
        with self.assertRaises(aio.AnnotationFileError):
            aio.import_xlsx(io.BytesIO(b"still not zip"), self.annotations)

        # Formula cell (must not be evaluated).
        formula = self.temp_path / "formula.xlsx"
        row = self.valid_new_row()
        values = [row.get(name) for name in aio.ANNOTATION_COLUMNS]
        values[list(aio.ANNOTATION_COLUMNS).index("display_name")] = FormulaCell("1+1", 2)
        write_test_xlsx(formula, [list(aio.ANNOTATION_COLUMNS), values])
        with self.assertRaises(aio.AnnotationFileError) as caught:
            aio.import_xlsx(formula, self.annotations)
        self.assertIn("公式", str(caught.exception))

        # External link part / external relationship / macro part.
        external = self.temp_path / "external-part.xlsx"
        self.write_rows(
            external, [self.valid_new_row()],
            extra_entries={"xl/externalLinks/externalLink1.xml": "<externalLink/>"},
        )
        with self.assertRaises(aio.AnnotationFileError):
            aio.import_xlsx(external, self.annotations)
        external_rel = self.temp_path / "external-rel.xlsx"
        self.write_rows(
            external_rel, [self.valid_new_row()],
            rels_extra=(
                '<Relationship Id="rId9" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/externalLink" '
                'Target="https://example.invalid/link.xml" TargetMode="External"/>'
            ),
        )
        with self.assertRaises(aio.AnnotationFileError):
            aio.import_xlsx(external_rel, self.annotations)
        macro = self.temp_path / "macro.xlsx"
        self.write_rows(
            macro, [self.valid_new_row()],
            extra_entries={"xl/vbaProject.bin": b"macro-bytes"},
        )
        with self.assertRaises(aio.AnnotationFileError):
            aio.import_xlsx(macro, self.annotations)
        macro_type = self.temp_path / "macro-type.xlsx"
        self.write_rows(
            macro_type, [self.valid_new_row()],
            override_entries={
                "[Content_Types].xml": (
                    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                    '<Override PartName="/xl/workbook.xml" '
                    'ContentType="application/vnd.ms-excel.sheet.macroEnabled.main+xml"/>'
                    "</Types>"
                )
            },
        )
        with self.assertRaises(aio.AnnotationFileError):
            aio.import_xlsx(macro_type, self.annotations)

        # Relationship path traversal and missing required parts / corrupt XML.
        traversal = self.temp_path / "traversal.xlsx"
        self.write_rows(traversal, [self.valid_new_row()], rels_target="../evil.xml")
        with self.assertRaises(aio.AnnotationFileError):
            aio.import_xlsx(traversal, self.annotations)
        missing_types = self.temp_path / "missing-types.xlsx"
        self.write_rows(missing_types, [self.valid_new_row()],
                        omit_parts=["[Content_Types].xml"])
        with self.assertRaises(aio.AnnotationFileError):
            aio.import_xlsx(missing_types, self.annotations)
        bad_xml = self.temp_path / "bad-xml.xlsx"
        self.write_rows(bad_xml, [self.valid_new_row()], raw_sheet_xml="<worksheet")
        with self.assertRaises(aio.AnnotationFileError):
            aio.import_xlsx(bad_xml, self.annotations)
        doctype = self.temp_path / "doctype.xlsx"
        self.write_rows(
            doctype, [self.valid_new_row()],
            raw_sheet_xml=(
                '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e "boom">]>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                "<sheetData/></worksheet>"
            ),
        )
        with self.assertRaises(aio.AnnotationFileError):
            aio.import_xlsx(doctype, self.annotations)
        self.assertEqual(self.db_snapshot(), before)

    def test_import_empty_header_only_sheet_is_noop(self):
        path = self.temp_path / "header-only.xlsx"
        self.write_rows(path, [], columns=aio.ANNOTATION_COLUMNS)
        before = self.db_snapshot()
        dry = aio.import_xlsx(path, self.annotations)
        self.assertEqual(dry["summary"], {
            "total": 0, "create": 0, "update": 0, "unchanged": 0,
            "conflict": 0, "applied": 0, "skipped": 0,
        })
        applied = aio.import_xlsx(path, self.annotations, apply=True)
        self.assertEqual(applied["summary"]["total"], 0)
        self.assertEqual(self.db_snapshot(), before)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class CliTests(AnnotationIOTestCase):
    def test_cli_export_import_dry_run_and_apply(self):
        existing = self.create()
        output = self.temp_path / "cli-export.xlsx"
        out_buffer, err_buffer = io.StringIO(), io.StringIO()
        with redirect_stdout(out_buffer), redirect_stderr(err_buffer):
            code = aio.main([
                "export", "--data-dir", str(self.temp_path),
                "--output", str(output), "--build-id", BUILD_A,
                "--flags", "annotated",
            ])
        self.assertEqual(code, 0, err_buffer.getvalue())
        exported = json.loads(out_buffer.getvalue())
        self.assertEqual(exported["annotation_count"], 1)
        self.assertEqual(exported["filters"]["flags"], ["annotated"])
        self.assertTrue(output.is_file())

        out_buffer = io.StringIO()
        with redirect_stdout(out_buffer), redirect_stderr(io.StringIO()):
            code = aio.main([
                "import", "--data-dir", str(self.temp_path), "--input", str(output),
            ])
        self.assertEqual(code, 0)
        preview = json.loads(out_buffer.getvalue())
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["summary"]["unchanged"], 1)
        self.assertEqual(preview["summary"]["applied"], 0)

        edited = self.temp_path / "cli-edit.xlsx"
        self.write_rows(edited, [
            self.annotation_row(existing, display_name="CLI 修改", revision=1)
        ])
        out_buffer = io.StringIO()
        with redirect_stdout(out_buffer), redirect_stderr(io.StringIO()):
            code = aio.main([
                "import", "--data-dir", str(self.temp_path), "--input", str(edited),
            ])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out_buffer.getvalue())["summary"]["update"], 1)
        self.assertEqual(self.annotations.get(BUILD_A, existing["var_key"])["revision"], 1)

        out_buffer = io.StringIO()
        with redirect_stdout(out_buffer), redirect_stderr(io.StringIO()):
            code = aio.main([
                "import", "--data-dir", str(self.temp_path), "--input", str(edited),
                "--apply",
            ])
        self.assertEqual(code, 0)
        applied = json.loads(out_buffer.getvalue())
        self.assertFalse(applied["dry_run"])
        self.assertEqual(applied["summary"]["applied"], 1)
        stored = self.annotations.get(BUILD_A, existing["var_key"])
        self.assertEqual(stored["display_name"], "CLI 修改")
        self.assertEqual(stored["revision"], 2)

        err_buffer = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err_buffer):
            code = aio.main([
                "import", "--data-dir", str(self.temp_path / "no-such-dir"),
                "--input", str(edited),
            ])
        self.assertEqual(code, 1)
        self.assertIn("gateway.sqlite3", err_buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
