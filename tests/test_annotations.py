"""Regression tests for the variable annotation / manual tag data layer.

These tests only use a temporary ``Store``/SQLite database.  No serial port,
MCU, HTTP route, LLM or real provider is involved: AI inference is exercised
through its pure candidate interface and fake adapters, and persistence is
always checked separately.  Nothing here claims that HTTP/MCP/history wiring
exists.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.annotations import (  # noqa: E402
    ANNOTATION_FIELDS,
    AnnotationConflict,
    AnnotationError,
    AnnotationValidationError,
    COLUMNS,
    MAX_LIMIT,
    MAX_SOURCE_TEXT,
    META_TABLE,
    PROVENANCES,
    RECORD_KEYS,
    REVISION_TABLE,
    SCHEMA,
    SCHEMA_VERSION,
    TABLE,
    TAG_TABLE,
    VariableAnnotations,
    heuristic_provider,
    suggest_from_source,
)
from smartcar_debug.index import digest  # noqa: E402
from smartcar_debug.store import Store  # noqa: E402

BUILD_A = "a" * 32
BUILD_B = "b" * 32
OTHER_KEY = "0" * 32

# name, project-relative file, type_name, encoding
SPECS = (
    ("speed_left", "control/speed_control.c", "float", "float"),
    ("speed_right", "control/speed_control.c", "float", "float"),
    ("battery_voltage", "sensor/battery.c", "float", "float"),
    ("drive_mode", "control/mode.c", "mode_t", "unsigned"),
    ("speed_pid.kp", "control/pid.c", "float", "float"),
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
    for index, (name, file_name, type_name, encoding) in enumerate(specs):
        variables.append({
            "key": variable_key(build_id, name), "name": name, "file": file_name,
            "unit": "", "scope": "global", "line": index + 1,
            "address": 0x20000000 + index * 4, "size": 4, "encoding": encoding,
            "type_name": type_name, "section": ".data",
            "writable": True, "readable": True,
        })
    document = {
        "format": 1, "parser": 1,
        "artifact": hashlib.sha256(("artifact:" + build_id).encode()).hexdigest(),
        "build_id": build_id, "arch": "EM_ARM", "bits": 32, "endian": "little",
        "variables": variables,
    }
    document["digest"] = digest(document)
    return document


class AnnotationTestCase(unittest.TestCase):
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

    def _close_store(self):
        try:
            self.store.db.close()
        except sqlite3.Error:
            pass

    def key(self, name):
        return self.keys[name]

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


# ---------------------------------------------------------------------------
# Schema and basic round trips
# ---------------------------------------------------------------------------

class SchemaAndRoundTripTests(AnnotationTestCase):
    def test_schema_tables_columns_and_existing_store_tables_preserved(self):
        names = {
            row[0] for row in self.store.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        self.assertTrue({TABLE, TAG_TABLE, REVISION_TABLE, META_TABLE} <= names)
        self.assertTrue({"state", "idx"} <= names)
        for table, expected in (
            (TABLE, COLUMNS),
            (TAG_TABLE, ("build_id", "var_key", "tag", "tag_key")),
            (REVISION_TABLE, ("build_id", "var_key", "revision", "action",
                              "snapshot_json", "actor", "recorded_at")),
            (META_TABLE, ("key", "value")),
        ):
            with self.subTest(table=table):
                columns = {
                    row[1] for row in self.store.db.execute(f"PRAGMA table_info({table})")
                }
                self.assertTrue(set(expected) <= columns)
        version = self.store.db.execute(
            f"SELECT value FROM {META_TABLE} WHERE key='schema_version'"
        ).fetchone()[0]
        self.assertEqual(int(version), SCHEMA_VERSION)
        self.assertEqual(SCHEMA_VERSION, 1)
        self.assertIn("CREATE TABLE IF NOT EXISTS variable_annotations", SCHEMA)
        self.assertEqual(PROVENANCES, ("manual", "code-ai", "imported"))
        # Existing Store content is untouched.
        self.assertEqual(self.store.get("keep"), {"hello": "world"})
        self.assertEqual(len(self.store.list_indexes()), 1)
        self.assertEqual(self.count(TABLE), 0)

    def test_full_round_trip(self):
        key = self.key("speed_left")
        saved = self.annotations.upsert(self.make_record())
        self.assertEqual(set(saved), set(RECORD_KEYS))
        self.assertEqual(
            set(RECORD_KEYS),
            {"build_id", "var_key", "display_name", "description", "unit", "range",
             "enum_labels", "tags", "provenance", "confidence", "author",
             "created_at", "updated_at", "revision"},
        )
        self.assertEqual(saved["build_id"], BUILD_A)
        self.assertEqual(saved["var_key"], key)
        self.assertEqual(saved["display_name"], "左轮实际速度")
        self.assertEqual(saved["description"], "左侧编码器测量的实际轮速，前进为正")
        self.assertEqual(saved["unit"], "m/s")
        self.assertEqual(saved["range"], {"min": -5, "max": 5})
        self.assertEqual(saved["enum_labels"], {"0": "IDLE", "1": "RUN"})
        self.assertEqual(saved["tags"], ["速度", "左轮"])
        self.assertEqual(saved["provenance"], "manual")
        self.assertIsNone(saved["confidence"])
        self.assertEqual(saved["author"], "tester")
        self.assertEqual(saved["revision"], 1)
        self.assertEqual(saved["created_at"], self.clock.value)
        self.assertEqual(saved["updated_at"], self.clock.value)
        self.assertEqual(self.annotations.get(BUILD_A, key), saved)

    def test_minimal_defaults_and_missing_get(self):
        saved = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": "bare_key", "display_name": "最小标注",
        })
        self.assertEqual(saved["display_name"], "最小标注")
        self.assertIsNone(saved["description"])
        self.assertIsNone(saved["unit"])
        self.assertIsNone(saved["range"])
        self.assertEqual(saved["enum_labels"], {})
        self.assertEqual(saved["tags"], [])
        self.assertEqual(saved["provenance"], "manual")
        self.assertIsNone(saved["confidence"])
        self.assertIsNone(saved["author"])
        self.assertEqual(saved["revision"], 1)
        self.assertEqual(saved["created_at"], self.clock.value)
        self.assertEqual(saved["updated_at"], self.clock.value)
        self.assertIsNone(self.annotations.get(BUILD_A, "missing"))
        self.assertIsNone(self.annotations.get(BUILD_B, "bare_key"))
        self.assertIsNone(self.annotations.get(BUILD_A, self.key("speed_left")))

    def test_legacy_validation_exception_is_value_error(self):
        # The HTTP layer can map ValueError/AnnotationValidationError to 422.
        self.assertTrue(issubclass(AnnotationValidationError, ValueError))
        self.assertTrue(issubclass(AnnotationValidationError, AnnotationError))
        self.assertFalse(issubclass(AnnotationConflict, ValueError))
        self.assertTrue(issubclass(AnnotationConflict, AnnotationError))


# ---------------------------------------------------------------------------
# Upsert merge semantics
# ---------------------------------------------------------------------------

class UpsertMergeTests(AnnotationTestCase):
    def test_partial_update_merges_and_increments_revision(self):
        key = self.key("speed_left")
        first = self.annotations.upsert(self.make_record())
        self.clock.advance(1234)
        second = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key, "tags": ["速度", "闭环"],
        })
        for name in ("display_name", "description", "unit", "range", "enum_labels",
                     "provenance", "confidence", "author", "created_at"):
            self.assertEqual(second[name], first[name], name)
        self.assertEqual(second["tags"], ["速度", "闭环"])
        self.assertEqual(second["revision"], 2)
        self.assertEqual(second["updated_at"], self.clock.value)
        self.assertEqual(second["created_at"], first["created_at"])
        self.assertNotEqual(second["updated_at"], first["updated_at"])
        self.assertEqual(self.annotations.get(BUILD_A, key), second)

    def test_explicit_none_and_empty_collections_clear_fields(self):
        key = self.key("speed_left")
        self.annotations.upsert(self.make_record())
        self.clock.advance(10)
        cleared = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key,
            "description": None, "unit": "  ", "range": None,
            "enum_labels": {}, "tags": [], "author": None,
        })
        self.assertEqual(cleared["display_name"], "左轮实际速度")
        self.assertIsNone(cleared["description"])
        self.assertIsNone(cleared["unit"])
        self.assertIsNone(cleared["range"])
        self.assertEqual(cleared["enum_labels"], {})
        self.assertEqual(cleared["tags"], [])
        self.assertIsNone(cleared["author"])
        self.assertEqual(cleared["provenance"], "manual")
        self.assertEqual(cleared["revision"], 2)
        self.assertEqual(self.count(TAG_TABLE), 0)
        self.assertEqual(self.annotations.get(BUILD_A, key), cleared)

    def test_clearing_everything_is_rejected_and_row_is_unchanged(self):
        key = self.key("speed_left")
        before = self.annotations.upsert(self.make_record())
        before_tags = self.count(TAG_TABLE)
        with self.assertRaises(AnnotationValidationError):
            self.annotations.upsert({
                "build_id": BUILD_A, "var_key": key,
                "display_name": "  ", "description": "", "unit": None,
                "range": None, "enum_labels": {}, "tags": [],
            })
        self.assertEqual(self.annotations.get(BUILD_A, key), before)
        self.assertEqual(self.count(TAG_TABLE), before_tags)
        self.assertEqual(len(self.annotations.revisions(BUILD_A, key)), 1)

    def test_create_without_any_content_is_rejected(self):
        with self.assertRaises(AnnotationValidationError):
            self.annotations.upsert({"build_id": BUILD_A, "var_key": "only_ids"})
        with self.assertRaises(AnnotationValidationError):
            self.annotations.upsert({
                "build_id": BUILD_A, "var_key": "empty_content",
                "display_name": "   ", "tags": [], "enum_labels": {}, "range": None,
            })
        self.assertIsNone(self.annotations.get(BUILD_A, "only_ids"))
        self.assertIsNone(self.annotations.get(BUILD_A, "empty_content"))
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 0)

    def test_tags_are_normalized_deduped_and_index_rows_stay_in_sync(self):
        key = self.key("speed_left")
        saved = self.annotations.upsert(self.make_record(tags=[
            "  Left   Wheel ", "left wheel", "速度", "速度", "\t左轮\n",
        ]))
        self.assertEqual(saved["tags"], ["Left Wheel", "速度", "左轮"])

        def tag_rows():
            rows = self.store.db.execute(
                f"SELECT tag, tag_key FROM {TAG_TABLE} WHERE build_id=? AND var_key=?",
                (BUILD_A, key),
            ).fetchall()
            return {tag: tag_key for tag, tag_key in rows}

        self.assertEqual(tag_rows(), {
            "Left Wheel": "left wheel", "速度": "速度", "左轮": "左轮",
        })
        # Exact, case-insensitive tag lookups use the normalized index table.
        for query in ("left wheel", "LEFT WHEEL", "Left   Wheel"):
            result = self.annotations.search(tag=query)
            self.assertEqual([item["annotation"]["var_key"] for item in result["items"]], [key], query)
        self.assertEqual(self.annotations.search(tag="left")["total"], 0)
        self.assertEqual(len(self.annotations.list(tag="左轮")), 1)

        self.clock.advance(5)
        replaced = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key, "tags": ["左轮", "闭环"],
        })
        self.assertEqual(replaced["tags"], ["左轮", "闭环"])
        self.assertEqual(tag_rows(), {"左轮": "左轮", "闭环": "闭环"})
        self.assertEqual(self.annotations.search(tag="left wheel")["total"], 0)
        self.assertEqual(self.annotations.search(tag="闭环")["total"], 1)

        self.annotations.delete(BUILD_A, key)
        self.assertEqual(tag_rows(), {})

    def test_read_only_fields_from_get_are_accepted_and_ignored(self):
        key = self.key("speed_left")
        first = self.annotations.upsert(self.make_record())
        editable = self.annotations.get(BUILD_A, key)
        self.clock.advance(50)
        editable["display_name"] = "重命名后的左轮速度"
        editable["tags"] = ["速度", "重命名"]
        second = self.annotations.upsert(editable)
        self.assertEqual(second["revision"], 2)
        self.assertEqual(second["created_at"], first["created_at"])
        self.assertEqual(second["updated_at"], self.clock.value)
        self.assertEqual(second["display_name"], "重命名后的左轮速度")
        self.assertEqual(second["author"], "tester")
        self.assertEqual(second["provenance"], "manual")

        # Client-supplied server-managed values are not trusted even on create.
        raw = self.annotations.upsert(self.make_record(
            var_key="client_timestamps", updated_at=1, created_at=2, revision=99,
        ))
        self.assertEqual(raw["created_at"], self.clock.value)
        self.assertEqual(raw["updated_at"], self.clock.value)
        self.assertEqual(raw["revision"], 1)


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------

class ValidationTests(AnnotationTestCase):
    def test_invalid_record_shape_keys_and_unknown_fields(self):
        key = self.key("speed_left")
        base = {"build_id": BUILD_A, "var_key": key, "display_name": "合法名称"}
        bad_records = [
            None, [], "record", 42,
            {"var_key": key, "display_name": "x"},
            {"build_id": BUILD_A, "display_name": "x"},
            {**base, "build_id": ""},
            {**base, "build_id": "   "},
            {**base, "build_id": "a" * 129},
            {**base, "build_id": 123},
            {**base, "build_id": "has space"},
            {**base, "var_key": ""},
            {**base, "var_key": "a" * 257},
            {**base, "var_key": "has space"},
            {**base, "var_key": "line\nbreak"},
            {**base, "display": "typo field"},
            {**base, 1: "non-string key"},
        ]
        for record in bad_records:
            with self.subTest(record=repr(record)[:80]):
                with self.assertRaises(ValueError):
                    self.annotations.upsert(record)
        self.assertEqual(self.count(TABLE), 0)
        loc = {"build_id": BUILD_A, "var_key": key, "display_name": "合法名称"}
        with self.assertRaises(ValueError):
            self.annotations.upsert({**loc, "display_name": "x" * 257})
        with self.assertRaises(ValueError):
            self.annotations.upsert({**loc, "description": "x" * 4001})
        with self.assertRaises(ValueError):
            self.annotations.upsert({**loc, "unit": "x" * 65})
        with self.assertRaises(ValueError):
            self.annotations.upsert({**loc, "author": "x" * 129})
        with self.assertRaises(ValueError):
            self.annotations.upsert({**loc, "display_name": 123})
        with self.assertRaises(ValueError):
            self.annotations.upsert({**loc, "display_name": "bad\nname"})
        with self.assertRaises(ValueError):
            self.annotations.upsert({**loc, "unit": "m/s\nbad"})
        with self.assertRaises(ValueError):
            self.annotations.upsert({**loc, "author": 5})
        with self.assertRaises(ValueError):
            self.annotations.upsert({**loc, "description": "bad\x00byte"})
        self.assertEqual(self.count(TABLE), 0)

    def test_multiline_description_and_single_line_texts_are_trimmed(self):
        saved = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": "multiline",
            "display_name": "  显示名  ", "description": "  第一行\n第二行\t缩进  ",
            "unit": "  m/s  ", "author": "  tester  ",
        })
        self.assertEqual(saved["display_name"], "显示名")
        self.assertEqual(saved["description"], "第一行\n第二行\t缩进")
        self.assertEqual(saved["unit"], "m/s")
        self.assertEqual(saved["author"], "tester")

    def test_provenance_and_confidence_validation(self):
        key = self.key("speed_left")
        for bad in ("ai", "MANUAL", "", None, 1, "manual "):
            with self.subTest(provenance=bad):
                with self.assertRaises(ValueError):
                    self.annotations.upsert({
                        "build_id": BUILD_A, "var_key": key,
                        "display_name": "x", "provenance": bad,
                    })
        for bad in (-0.01, 1.01, float("nan"), float("inf"), True, "0.5", [0.5]):
            with self.subTest(confidence=repr(bad)):
                with self.assertRaises(ValueError):
                    self.annotations.upsert({
                        "build_id": BUILD_A, "var_key": key,
                        "display_name": "x", "confidence": bad,
                    })
        # code-ai must keep a confidence; manual/imported may omit it.
        with self.assertRaises(AnnotationValidationError):
            self.annotations.upsert({
                "build_id": BUILD_A, "var_key": key,
                "display_name": "AI", "provenance": "code-ai",
            })
        with self.assertRaises(ValueError):
            self.annotations.upsert({
                "build_id": BUILD_A, "var_key": key, "display_name": "AI",
                "provenance": "code-ai", "confidence": None,
            })
        self.assertEqual(self.count(TABLE), 0)
        low = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": "ai_zero",
            "display_name": "AI 零置信度", "provenance": "code-ai", "confidence": 0,
        })
        self.assertEqual(low["provenance"], "code-ai")
        self.assertEqual(low["confidence"], 0.0)
        self.assertIsInstance(low["confidence"], float)
        high = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": "ai_one",
            "display_name": "AI 满置信度", "provenance": "code-ai", "confidence": 1,
        })
        self.assertEqual(high["confidence"], 1.0)
        manual = self.annotations.upsert(self.make_record(confidence=0.5))
        self.assertEqual(manual["confidence"], 0.5)

    def test_range_validation(self):
        key = "range_key"
        base = {"build_id": BUILD_A, "var_key": key, "display_name": "范围测试"}
        bad_ranges = [
            "0..10", [0, 10], (0, 10), {}, {"min": None, "max": None},
            {"min": "0", "max": 10}, {"min": True, "max": 1},
            {"min": 0, "max": float("nan")}, {"min": float("inf"), "max": 1},
            {"min": 10, "max": 0}, {"low": 0, "high": 10},
            {"min": 0, "max": 10, "step": 1},
        ]
        for bad in bad_ranges:
            with self.subTest(range=repr(bad)):
                with self.assertRaises(ValueError):
                    self.annotations.upsert({**base, "range": bad})
        self.assertEqual(self.count(TABLE), 0)
        one_sided = self.annotations.upsert({**base, "range": {"min": -1}})
        self.assertEqual(one_sided["range"], {"min": -1})
        upper = self.annotations.upsert({**base, "range": {"max": 2.5}})
        self.assertEqual(upper["range"], {"max": 2.5})
        integer = self.annotations.upsert({**base, "range": {"min": 0, "max": 10}})
        self.assertEqual(integer["range"], {"min": 0, "max": 10})
        cleared = self.annotations.upsert({**base, "range": None})
        self.assertIsNone(cleared["range"])
        # The float type survives a JSON round trip.
        floats = self.annotations.upsert({**base, "range": {"min": -0.5, "max": 0.25}})
        self.assertEqual(floats["range"], {"min": -0.5, "max": 0.25})
        self.assertEqual(self.annotations.get(BUILD_A, key)["range"], {"min": -0.5, "max": 0.25})

    def test_enum_labels_validation(self):
        key = "enum_key"
        base = {"build_id": BUILD_A, "var_key": key, "display_name": "枚举测试"}
        bad_values = [
            [], "0=停止", [{"value": 0, "label": "停止"}],
            {"0": ""}, {"0": "  "}, {"0": None}, {"0": 5},
            {"": "X"}, {"a b": "X"}, {True: "X"}, {1.5: "X"},
            {"1": "A", 1: "B"},
            {str(index): f"L{index}" for index in range(257)},
        ]
        for bad in bad_values:
            with self.subTest(value=repr(bad)[:60]):
                with self.assertRaises(ValueError):
                    self.annotations.upsert({**base, "enum_labels": bad})
        self.assertEqual(self.count(TABLE), 0)
        saved = self.annotations.upsert({**base, "enum_labels": {
            0: "停止", 1: "运行", -1: "故障", "2": "其他",
        }})
        self.assertEqual(saved["enum_labels"], {
            "0": "停止", "1": "运行", "-1": "故障", "2": "其他",
        })
        self.assertEqual(list(saved["enum_labels"]), ["0", "1", "-1", "2"])
        cleared = self.annotations.upsert({**base, "enum_labels": None})
        self.assertEqual(cleared["enum_labels"], {})
        self.assertEqual(self.annotations.get(BUILD_A, key)["enum_labels"], {})

    def test_tags_validation(self):
        key = "tag_key"
        base = {"build_id": BUILD_A, "var_key": key, "display_name": "标签测试"}
        bad_values = [
            "速度", b"speed", 5, {"a": "b"},
            ["速度", 1], ["速度", None], [""], ["   ", "\t"],
            ["x"] * 33, ["x" * 65],
        ]
        for bad in bad_values:
            with self.subTest(value=repr(bad)[:60]):
                with self.assertRaises(ValueError):
                    self.annotations.upsert({**base, "tags": bad})
        self.assertEqual(self.count(TABLE), 0)
        saved = self.annotations.upsert({**base, "tags": (" 速度 ", "速度", "a\tb")})
        self.assertEqual(saved["tags"], ["速度", "a b"])
        cleared = self.annotations.upsert({**base, "tags": None})
        self.assertEqual(cleared["tags"], [])
        self.assertEqual(self.count(TAG_TABLE), 0)

    def test_expected_revision_and_force_arguments(self):
        record = self.make_record()
        for bad in (True, False, -1, 1.5, "1"):
            with self.subTest(expected=repr(bad)):
                with self.assertRaises(ValueError):
                    self.annotations.upsert(record, expected_revision=bad)
        for bad in (1, "yes", None, 0):
            with self.subTest(force=repr(bad)):
                with self.assertRaises(ValueError):
                    self.annotations.upsert(record, force=bad)
        self.assertEqual(self.count(TABLE), 0)
        # A valid expected_revision=0 create still works after the failed calls.
        saved = self.annotations.upsert(record, expected_revision=0, force=False)
        self.assertEqual(saved["revision"], 1)


# ---------------------------------------------------------------------------
# Provenance, override rules and optimistic locking
# ---------------------------------------------------------------------------

class ProvenanceAndConflictTests(AnnotationTestCase):
    def test_manual_overrides_code_ai_and_clears_stale_ai_metadata(self):
        key = self.key("speed_left")
        ai = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key, "display_name": "AI 推断速度",
            "description": "AI 描述", "unit": "m/s", "tags": ["AI"],
            "provenance": "code-ai", "confidence": 0.82, "author": "model-x",
        })
        self.assertEqual(ai["revision"], 1)
        self.clock.advance(100)
        manual = self.annotations.upsert(self.make_record())
        self.assertEqual(manual["provenance"], "manual")
        self.assertIsNone(manual["confidence"])
        self.assertEqual(manual["author"], "tester")
        self.assertEqual(manual["display_name"], "左轮实际速度")
        self.assertEqual(manual["description"], "左侧编码器测量的实际轮速，前进为正")
        self.assertEqual(manual["revision"], 2)
        revisions = self.annotations.revisions(BUILD_A, key)
        self.assertEqual([entry["action"] for entry in revisions], ["update", "create"])
        self.assertEqual(revisions[1]["snapshot"]["provenance"], "code-ai")
        self.assertEqual(revisions[1]["snapshot"]["confidence"], 0.82)
        self.assertEqual(revisions[0]["actor"], "tester")

        # With no author supplied on the override, the old AI author is not
        # misattributed to the human edit.
        other_key = self.key("speed_right")
        self.annotations.upsert({
            "build_id": BUILD_A, "var_key": other_key, "display_name": "AI 右轮",
            "provenance": "code-ai", "confidence": 0.5, "author": "model-y",
        })
        human = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": other_key,
            "display_name": "人工右轮", "provenance": "manual",
        })
        self.assertEqual(human["provenance"], "manual")
        self.assertIsNone(human["confidence"])
        self.assertIsNone(human["author"])

    def test_provenance_is_sticky_for_partial_updates(self):
        key = self.key("battery_voltage")
        ai = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key, "display_name": "AI 电压",
            "tags": ["AI"], "provenance": "code-ai", "confidence": 0.6,
            "author": "model-z",
        })
        self.clock.advance(10)
        updated = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key, "tags": ["AI", "电压"],
        })
        self.assertEqual(updated["provenance"], "code-ai")
        self.assertEqual(updated["confidence"], 0.6)
        self.assertEqual(updated["author"], "model-z")
        self.assertEqual(updated["display_name"], "AI 电压")
        self.assertEqual(updated["tags"], ["AI", "电压"])
        self.assertEqual(updated["revision"], 2)

        manual_key = self.key("speed_pid.kp")
        self.annotations.upsert(self.make_record(var_key=manual_key))
        manual_update = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": manual_key, "tags": ["PID", "参数"],
        })
        self.assertEqual(manual_update["provenance"], "manual")
        self.assertEqual(manual_update["author"], "tester")
        self.assertEqual(manual_update["display_name"], "左轮实际速度")
        self.assertEqual(manual_update["revision"], 2)

    def test_ai_and_imported_cannot_silently_overwrite_manual(self):
        key = self.key("speed_left")
        baseline = self.annotations.upsert(self.make_record(tags=["人工"]))
        self.clock.advance(10)
        with self.assertRaises(AnnotationConflict) as caught:
            self.annotations.upsert({
                "build_id": BUILD_A, "var_key": key, "display_name": "AI 改名",
                "provenance": "code-ai", "confidence": 0.9, "author": "model-x",
            })
        error = caught.exception
        self.assertEqual(error.code, "provenance_protected")
        self.assertEqual(error.existing, baseline)
        self.assertEqual(error.to_dict()["code"], "provenance_protected")
        self.assertEqual(error.to_dict()["existing"], baseline)
        self.assertIn("人工", str(error))
        self.assertNotIsInstance(error, ValueError)
        self.assertEqual(self.annotations.get(BUILD_A, key), baseline)
        self.assertEqual(len(self.annotations.revisions(BUILD_A, key)), 1)
        self.assertEqual(self.count(TAG_TABLE), 1)
        self.assertEqual(self.annotations.search("AI 改名")["total"], 0)

        with self.assertRaises(AnnotationConflict) as caught:
            self.annotations.upsert({
                "build_id": BUILD_A, "var_key": key, "display_name": "导入改名",
                "provenance": "imported", "author": "file.json",
            })
        self.assertEqual(caught.exception.code, "provenance_protected")
        self.assertEqual(caught.exception.existing, baseline)
        self.assertEqual(self.annotations.get(BUILD_A, key), baseline)

    def test_ai_cannot_overwrite_imported_but_import_may_overwrite_ai(self):
        imported_key = self.key("battery_voltage")
        imported = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": imported_key,
            "display_name": "导入电压", "provenance": "imported",
            "author": "team.json",
        })
        with self.assertRaises(AnnotationConflict) as caught:
            self.annotations.upsert({
                "build_id": BUILD_A, "var_key": imported_key,
                "display_name": "AI 电压", "provenance": "code-ai",
                "confidence": 0.8, "author": "model-x",
            })
        self.assertEqual(caught.exception.code, "provenance_protected")
        self.assertEqual(caught.exception.existing, imported)
        self.assertEqual(self.annotations.get(BUILD_A, imported_key), imported)
        # A human may always take over an imported annotation.
        self.clock.advance(5)
        human_takeover = self.annotations.upsert(self.make_record(
            var_key=imported_key, display_name="人工接管电压",
        ))
        self.assertEqual(human_takeover["provenance"], "manual")
        self.assertEqual(human_takeover["author"], "tester")
        self.assertEqual(human_takeover["display_name"], "人工接管电压")
        self.assertEqual(human_takeover["revision"], 2)

        ai_key = self.key("drive_mode")
        self.annotations.upsert({
            "build_id": BUILD_A, "var_key": ai_key, "display_name": "AI 模式",
            "provenance": "code-ai", "confidence": 0.66, "author": "model-x",
        })
        self.clock.advance(10)
        overridden = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": ai_key, "display_name": "导入模式",
            "provenance": "imported", "author": "team.json",
        })
        self.assertEqual(overridden["provenance"], "imported")
        self.assertIsNone(overridden["confidence"])
        self.assertEqual(overridden["author"], "team.json")
        self.assertEqual(overridden["display_name"], "导入模式")
        self.assertEqual(overridden["revision"], 2)

        manual_key = self.key("speed_pid.kp")
        manual = self.annotations.upsert(self.make_record(var_key=manual_key))
        with self.assertRaises(AnnotationConflict) as caught:
            self.annotations.upsert({
                "build_id": BUILD_A, "var_key": manual_key,
                "display_name": "导入 PID", "provenance": "imported",
                "author": "team.json",
            })
        self.assertEqual(caught.exception.existing, manual)
        forced = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": manual_key,
            "display_name": "导入 PID", "provenance": "imported",
            "author": "team.json",
        }, force=True)
        self.assertEqual(forced["provenance"], "imported")
        self.assertEqual(forced["author"], "team.json")
        self.assertEqual(forced["revision"], 2)

    def test_force_allows_confirmed_ai_override_and_is_audited(self):
        key = self.key("speed_left")
        baseline = self.annotations.upsert(self.make_record(tags=["人工"]))
        self.clock.advance(10)
        forced = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key, "display_name": "AI 改名",
            "provenance": "code-ai", "confidence": 0.9, "author": "model-x",
        }, force=True)
        self.assertEqual(forced["provenance"], "code-ai")
        self.assertEqual(forced["display_name"], "AI 改名")
        self.assertEqual(forced["confidence"], 0.9)
        self.assertEqual(forced["author"], "model-x")
        self.assertEqual(forced["description"], baseline["description"])
        self.assertEqual(forced["tags"], ["人工"])
        self.assertEqual(forced["revision"], 2)
        revisions = self.annotations.revisions(BUILD_A, key)
        self.assertEqual([entry["action"] for entry in revisions], ["update", "create"])
        self.assertEqual(revisions[0]["actor"], "model-x")
        self.assertEqual(revisions[0]["snapshot"]["provenance"], "code-ai")
        self.assertEqual(revisions[1]["snapshot"]["provenance"], "manual")
        # force does not bypass the code-ai confidence requirement.
        with self.assertRaises(ValueError):
            self.annotations.upsert({
                "build_id": BUILD_A, "var_key": "force_no_confidence",
                "display_name": "无置信度 AI",
                "provenance": "code-ai",
            }, force=True)
        self.assertIsNone(self.annotations.get(BUILD_A, "force_no_confidence"))
        self.assertEqual(self.annotations.get(BUILD_A, key), forced)

    def test_expected_revision_optimistic_lock_and_absence_semantics(self):
        key = self.key("speed_left")
        first = self.annotations.upsert(self.make_record(), expected_revision=0)
        with self.assertRaises(AnnotationConflict) as caught:
            self.annotations.upsert({
                "build_id": BUILD_A, "var_key": key, "display_name": "并发覆盖",
            }, expected_revision=0)
        self.assertEqual(caught.exception.code, "revision_mismatch")
        self.assertEqual(caught.exception.existing, first)
        self.assertEqual(self.annotations.get(BUILD_A, key), first)

        self.clock.advance(5)
        second = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key, "unit": "km/h",
        }, expected_revision=1)
        self.assertEqual(second["revision"], 2)
        self.assertEqual(second["unit"], "km/h")
        self.assertEqual(second["display_name"], first["display_name"])

        with self.assertRaises(AnnotationConflict) as caught:
            self.annotations.upsert({
                "build_id": BUILD_A, "var_key": key, "display_name": "旧版本写入",
            }, expected_revision=1)
        self.assertEqual(caught.exception.code, "revision_mismatch")
        self.assertEqual(caught.exception.existing, second)
        self.assertIn("期望版本 1", str(caught.exception))
        self.assertIn("当前版本 2", str(caught.exception))
        self.assertEqual(self.annotations.get(BUILD_A, key), second)

        # The caller may still write without an optimistic lock (last write wins).
        self.clock.advance(5)
        third = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key, "tags": ["新标签"],
        }, expected_revision=2)
        self.assertEqual(third["revision"], 3)

        # expected_revision=1 for a row that does not exist -> conflict, no row.
        other_key = self.key("speed_right")
        with self.assertRaises(AnnotationConflict) as caught:
            self.annotations.upsert({
                "build_id": BUILD_A, "var_key": other_key, "display_name": "新行",
            }, expected_revision=1)
        self.assertIsNone(caught.exception.existing)
        self.assertEqual(caught.exception.code, "revision_mismatch")
        self.assertIsNone(self.annotations.get(BUILD_A, other_key))
        created = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": other_key, "display_name": "新行",
        }, expected_revision=0)
        self.assertEqual(created["revision"], 1)


# ---------------------------------------------------------------------------
# Search, file metadata, tag filter and pagination
# ---------------------------------------------------------------------------

class SearchTests(AnnotationTestCase):
    def setUp(self):
        super().setUp()
        k = self.keys
        self.annotations.upsert(self.make_record(
            var_key=k["speed_left"], tags=["速度", "左轮", "编码器"],
        ))
        self.annotations.upsert(self.make_record(
            var_key=k["speed_right"], display_name="右轮实际速度",
            description="右侧编码器测量的实际轮速", tags=["速度", "右轮"],
            provenance="imported", author="team.json",
        ))
        self.clock.advance(1)
        self.annotations.upsert(self.make_record(
            var_key=k["battery_voltage"], display_name="电池电压",
            description="母线电压，供电正常", unit="V",
            range={"min": 0, "max": 30}, enum_labels={}, tags=["Power", "电源"],
        ))
        self.clock.advance(1)
        self.annotations.upsert(self.make_record(
            var_key=k["drive_mode"], display_name="行驶模式",
            description="电机驱动状态", unit=None, range=None,
            enum_labels={"0": "停止", "1": "运行"}, tags=["模式"],
            provenance="code-ai", confidence=0.65, author="model-x",
        ))
        self.clock.advance(1)
        self.annotations.upsert(self.make_record(
            var_key=k["speed_pid.kp"], display_name="速度环比例系数",
            description="PID 比例增益", unit=None, range=None,
            enum_labels={}, tags=["PID", "参数"],
        ))
        self.clock.advance(1)
        self.annotations.upsert({
            "build_id": BUILD_A, "var_key": "orphan_var",
            "display_name": "孤儿标注", "tags": ["临时"], "author": "tester",
        })

    def names(self, result):
        return [item["annotation"]["var_key"] for item in result["items"]]

    def test_search_by_text_across_fields(self):
        k = self.keys
        # variable name/key (from annotation var_key and index metadata)
        self.assertEqual(self.names(self.annotations.search("speed_left")), [k["speed_left"]])
        # display_name (exact substring)
        self.assertEqual(self.names(self.annotations.search("左轮实际速度")), [k["speed_left"]])
        # Fuzzy CJK subsequence: "左轮速度" finds "左轮实际速度" (plan §8.2 example).
        self.assertEqual(self.names(self.annotations.search("左轮速度")), [k["speed_left"]])
        # description
        self.assertEqual(self.names(self.annotations.search("母线电压")), [k["battery_voltage"]])
        self.assertEqual(self.names(self.annotations.search("PID 比例")), [k["speed_pid.kp"]])
        # unit
        self.assertEqual(set(self.names(self.annotations.search("m/s"))),
                         {k["speed_left"], k["speed_right"]})
        # tags
        self.assertEqual(set(self.names(self.annotations.search("编码器"))),
                         {k["speed_left"], k["speed_right"]})
        # enum label
        self.assertEqual(self.names(self.annotations.search("运行")), [k["drive_mode"]])
        self.assertEqual(self.names(self.annotations.search("停止")), [k["drive_mode"]])
        # index metadata: file, type, variable name
        self.assertEqual(set(self.names(self.annotations.search("speed_control"))),
                         {k["speed_left"], k["speed_right"]})
        self.assertEqual(self.names(self.annotations.search("mode_t")), [k["drive_mode"]])
        self.assertEqual(self.names(self.annotations.search("pid.c")), [k["speed_pid.kp"]])
        self.assertEqual(self.names(self.annotations.search("SPEED_PID.KP")), [k["speed_pid.kp"]])
        self.assertEqual(self.names(self.annotations.search("PID")), [k["speed_pid.kp"]])
        # multiple whitespace-separated terms are ANDed across fields
        self.assertEqual(self.names(self.annotations.search("左轮 m/s")), [k["speed_left"]])
        self.assertEqual(self.names(self.annotations.search("电池 电压")), [k["battery_voltage"]])
        self.assertEqual(self.annotations.search("左轮 PID")["total"], 0)
        # no match
        empty = self.annotations.search("不存在的词")
        self.assertEqual(empty, {"items": [], "total": 0, "limit": 50, "offset": 0, "has_more": False})
        self.assertEqual(self.annotations.search()["total"], 6)
        self.assertEqual(self.annotations.search("   ")["total"], 6)

    def test_search_tag_filter_is_exact_and_case_insensitive(self):
        k = self.keys
        for query in ("速度", " 速度 "):
            self.assertEqual(set(self.names(self.annotations.search(tag=query))),
                             {k["speed_left"], k["speed_right"]}, query)
        self.assertEqual(self.names(self.annotations.search(tag="power")), [k["battery_voltage"]])
        self.assertEqual(self.names(self.annotations.search(tag="POWER")), [k["battery_voltage"]])
        self.assertEqual(self.names(self.annotations.search(tag="电")), [])
        self.assertEqual(self.names(self.annotations.search(tag="编码器")), [k["speed_left"]])
        self.assertEqual(self.names(self.annotations.search(tag="PID", query="比例")),
                         [k["speed_pid.kp"]])
        self.assertEqual(self.names(self.annotations.search(tag="速度", query="左轮速度")),
                         [k["speed_left"]])
        self.assertEqual(self.annotations.search(tag="速度", query="PID")["total"], 0)
        # list() supports the same tag filter.
        self.assertEqual(set(rec["var_key"] for rec in self.annotations.list(BUILD_A, tag="速度")),
                         {k["speed_left"], k["speed_right"]})
        self.assertEqual(self.annotations.list(tag=" 电源 ")[0]["var_key"], k["battery_voltage"])
        self.assertEqual(self.annotations.list(tag="不存在"), [])

    def test_file_filter_and_variable_metadata_from_index(self):
        k = self.keys
        result = self.annotations.search(file="speed_control.c")
        self.assertEqual(set(self.names(result)), {k["speed_left"], k["speed_right"]})
        for item in result["items"]:
            variable = item["variable"]
            self.assertIsNotNone(variable)
            self.assertEqual(variable["file"], "control/speed_control.c")
            self.assertEqual(variable["type_name"], "float")
            self.assertEqual(variable["scope"], "global")
            self.assertEqual(set(variable), {"key", "name", "file", "type_name", "scope", "line"})
        left_item = next(item for item in result["items"] if item["annotation"]["var_key"] == k["speed_left"])
        self.assertEqual(left_item["variable"]["name"], "speed_left")
        self.assertEqual(left_item["variable"]["line"], 1)
        self.assertEqual(left_item["variable"]["key"], k["speed_left"])

        self.assertEqual(set(self.names(self.annotations.search(file="CONTROL/"))),
                         {k["speed_left"], k["speed_right"], k["drive_mode"], k["speed_pid.kp"]})
        self.assertEqual(self.names(self.annotations.search(file="sensor\\battery.c")),
                         [k["battery_voltage"]])
        self.assertEqual(self.names(self.annotations.search(file="./control/mode.c")),
                         [k["drive_mode"]])
        self.assertEqual(self.names(self.annotations.search(file="speed_control.c", tag="编码器")),
                         [k["speed_left"]])
        self.assertEqual(self.names(self.annotations.search(file="pid.c", tag="PID")),
                         [k["speed_pid.kp"]])
        self.assertEqual(self.annotations.search(file="nope.c")["total"], 0)
        # Orphan annotation: no file filter -> present with variable null; file filter -> excluded.
        orphan = self.annotations.search(build_id=BUILD_A, query="孤儿")
        self.assertEqual(orphan["total"], 1)
        self.assertIsNone(orphan["items"][0]["variable"])
        self.assertEqual(orphan["items"][0]["annotation"]["var_key"], "orphan_var")
        self.assertEqual(self.annotations.search(file="control/", tag="临时")["total"], 0)

    def test_build_isolation_provenance_filter_and_cross_build_search(self):
        k = self.keys
        build_b_key = "b_speed"
        self.annotations.upsert({
            "build_id": BUILD_B, "var_key": build_b_key,
            "display_name": "左轮速度（B 构建）", "tags": ["速度"],
            "provenance": "imported", "author": "team.json",
        })
        self.assertIsNone(self.annotations.get(BUILD_B, k["speed_left"]))
        self.assertIsNone(self.annotations.get(BUILD_A, build_b_key))

        both = self.annotations.search("左轮")
        self.assertEqual({item["annotation"]["build_id"] for item in both["items"]},
                         {BUILD_A, BUILD_B})
        self.assertEqual(both["total"], 2)
        b_item = next(item for item in both["items"] if item["annotation"]["build_id"] == BUILD_B)
        self.assertIsNone(b_item["variable"])
        a_item = next(item for item in both["items"] if item["annotation"]["build_id"] == BUILD_A)
        self.assertEqual(a_item["annotation"]["var_key"], k["speed_left"])
        self.assertEqual(self.annotations.search("左轮", build_id=BUILD_A)["total"], 1)
        self.assertEqual(self.names(self.annotations.search("左轮", build_id=BUILD_B)), [build_b_key])
        self.assertEqual(self.annotations.search("左轮", build_id=BUILD_B, file="control/")["total"], 0)

        self.assertEqual(set(self.names(self.annotations.search(tag="速度"))),
                         {k["speed_left"], k["speed_right"], build_b_key})
        self.assertEqual(self.names(self.annotations.search(provenance="imported")),
                         sorted([k["speed_right"], build_b_key]))
        self.assertEqual(self.names(self.annotations.search(provenance="code-ai")), [k["drive_mode"]])
        self.assertEqual(self.names(self.annotations.search(provenance="manual", tag="速度")),
                         [k["speed_left"]])
        self.assertEqual(set(rec["var_key"] for rec in self.annotations.list(provenance="imported")),
                         {k["speed_right"], build_b_key})
        self.assertEqual(len(self.annotations.list()), 7)
        self.assertEqual(len(self.annotations.list(BUILD_B)), 1)

    def test_pagination_ordering_and_has_more(self):
        k = self.keys
        full = self.annotations.search(limit=50)
        self.assertEqual(full["total"], 6)
        self.assertEqual(len(full["items"]), 6)
        self.assertFalse(full["has_more"])
        self.assertEqual(self.names(full)[:4],
                         ["orphan_var", k["speed_pid.kp"], k["drive_mode"], k["battery_voltage"]])
        self.assertEqual(set(self.names(full)[4:]), {k["speed_left"], k["speed_right"]})
        times = [item["annotation"]["updated_at"] for item in full["items"]]
        self.assertEqual(times, sorted(times, reverse=True))

        page1 = self.annotations.search(limit=2, offset=0)
        page2 = self.annotations.search(limit=2, offset=2)
        page3 = self.annotations.search(limit=2, offset=4)
        page4 = self.annotations.search(limit=2, offset=6)
        self.assertEqual((page1["total"], page2["total"], page3["total"], page4["total"]),
                         (6, 6, 6, 6))
        self.assertEqual([len(page["items"]) for page in (page1, page2, page3, page4)],
                         [2, 2, 2, 0])
        self.assertEqual([page["has_more"] for page in (page1, page2, page3, page4)],
                         [True, True, False, False])
        self.assertEqual([page["offset"] for page in (page1, page2, page3, page4)],
                         [0, 2, 4, 6])
        names = self.names(page1) + self.names(page2) + self.names(page3)
        self.assertEqual(names, self.names(full))
        self.assertEqual(len(set(names)), 6)
        self.assertEqual(page1, self.annotations.search(limit=2, offset=0))

        # list() shares the deterministic ordering and supports limit/offset.
        listed = self.annotations.list(BUILD_A)
        self.assertEqual([rec["var_key"] for rec in listed], self.names(full))
        self.assertEqual([rec["var_key"] for rec in self.annotations.list(BUILD_A, limit=2)],
                         self.names(page1))
        self.assertEqual(
            [rec["var_key"] for rec in self.annotations.list(BUILD_A, limit=2, offset=4)],
            self.names(page3),
        )
        self.assertEqual(self.annotations.list(BUILD_A, limit=2, offset=6), [])

    def test_search_does_not_mutate_and_survives_corrupt_index(self):
        k = self.keys
        before_counts = {table: self.count(table) for table in (TABLE, TAG_TABLE, REVISION_TABLE)}
        before_idx = self.store.db.execute(
            "SELECT digest, artifact, parser, build_id, body, source FROM idx ORDER BY digest"
        ).fetchall()
        before_state = self.store.db.execute("SELECT key, value FROM state ORDER BY key").fetchall()
        self.annotations.search("左轮")
        self.annotations.search(tag="速度")
        self.annotations.search(file="speed_control.c")
        self.annotations.list(BUILD_A, tag="PID")
        self.assertEqual(
            {table: self.count(table) for table in (TABLE, TAG_TABLE, REVISION_TABLE)},
            before_counts,
        )
        self.assertEqual(
            self.store.db.execute(
                "SELECT digest, artifact, parser, build_id, body, source FROM idx ORDER BY digest"
            ).fetchall(),
            before_idx,
        )
        self.assertEqual(
            self.store.db.execute("SELECT key, value FROM state ORDER BY key").fetchall(),
            before_state,
        )
        # A corrupt/unreadable index body must not break annotation search or
        # tag filtering; only the index-derived metadata becomes unavailable.
        self.store.db.execute("UPDATE idx SET body=? WHERE build_id=?", (b"not-json", BUILD_A))
        self.store.db.commit()
        result = self.annotations.search("左轮实际速度", build_id=BUILD_A)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["annotation"]["var_key"], k["speed_left"])
        self.assertIsNone(result["items"][0]["variable"])
        self.assertEqual(self.annotations.search(file="speed_control.c")["total"], 0)
        self.assertEqual(self.annotations.search(tag="速度")["total"], 2)
        self.assertEqual(self.annotations.get(BUILD_A, k["speed_left"])["display_name"], "左轮实际速度")

    def test_search_and_list_argument_validation(self):
        for bad in (0, -1, MAX_LIMIT + 1, True, False, "10", 1.5):
            with self.subTest(limit=repr(bad)):
                with self.assertRaises(ValueError):
                    self.annotations.search(limit=bad)
        for bad in (-1, True, "0", 1.5):
            with self.subTest(offset=repr(bad)):
                with self.assertRaises(ValueError):
                    self.annotations.search(offset=bad)
        for bad in (123, ["左轮"], b"x"):
            with self.assertRaises(ValueError):
                self.annotations.search(bad)
        with self.assertRaises(ValueError):
            self.annotations.search("x" * 1001)
        with self.assertRaises(ValueError):
            self.annotations.search(provenance="bogus")
        with self.assertRaises(ValueError):
            self.annotations.search(file="")
        with self.assertRaises(ValueError):
            self.annotations.search(file="   ")
        with self.assertRaises(ValueError):
            self.annotations.search(file=123)
        with self.assertRaises(ValueError):
            self.annotations.search(tag="")
        with self.assertRaises(ValueError):
            self.annotations.search(tag=123)
        with self.assertRaises(ValueError):
            self.annotations.search(build_id="")
        with self.assertRaises(ValueError):
            self.annotations.search(build_id="bad id")
        for bad in (0, MAX_LIMIT + 1, True, "3"):
            with self.assertRaises(ValueError):
                self.annotations.list(limit=bad)
        for bad in (-1, True, "0"):
            with self.assertRaises(ValueError):
                self.annotations.list(offset=bad)
        with self.assertRaises(ValueError):
            self.annotations.list(provenance="bogus")
        with self.assertRaises(ValueError):
            self.annotations.list(tag="")
        with self.assertRaises(ValueError):
            self.annotations.list(build_id="")
        # None / omitted limit is the only unlimited form.
        self.assertEqual(self.annotations.search(limit=None)["limit"], 50)
        self.assertEqual(len(self.annotations.list(BUILD_A, limit=None)), 6)

    def test_search_var_key_filter_is_exact_and_combines_with_other_filters(self):
        k = self.keys
        # The same key may exist in another build; var_key alone matches both,
        # build_id narrows it, and every other filter is still ANDed.
        self.annotations.upsert(self.make_record(
            build_id=BUILD_B, var_key=k["speed_left"], display_name="B 版左轮",
            tags=["速度", "左轮"], provenance="manual",
        ))
        self.assertEqual(set(self.names(self.annotations.search(var_key=k["speed_left"]))),
                         {k["speed_left"]})
        self.assertEqual(self.annotations.search(var_key=k["speed_left"])["total"], 2)
        in_a = self.annotations.search(var_key=k["speed_left"], build_id=BUILD_A)
        self.assertEqual(self.names(in_a), [k["speed_left"]])
        self.assertEqual(in_a["items"][0]["annotation"]["build_id"], BUILD_A)
        in_b = self.annotations.search(var_key=k["speed_left"], build_id=BUILD_B)
        self.assertEqual(self.names(in_b), [k["speed_left"]])
        self.assertEqual(in_b["items"][0]["annotation"]["build_id"], BUILD_B)
        # BUILD_B has no index: metadata is null but the exact key filter works.
        self.assertIsNone(in_b["items"][0]["variable"])

        self.assertEqual(self.names(self.annotations.search(
            var_key=k["speed_left"], build_id=BUILD_A, tag="编码器")),
            [k["speed_left"]])
        self.assertEqual(self.annotations.search(
            var_key=k["speed_left"], build_id=BUILD_A, tag="PID")["total"], 0)
        self.assertEqual(self.annotations.search(
            var_key=k["speed_left"], build_id=BUILD_A, query="右轮")["total"], 0)
        self.assertEqual(self.annotations.search(
            var_key=k["speed_left"], build_id=BUILD_A, provenance="imported")["total"], 0)
        self.assertEqual(self.names(self.annotations.search(
            var_key=k["speed_left"], build_id=BUILD_A, query="左轮 m/s")),
            [k["speed_left"]])
        self.assertEqual(self.names(self.annotations.search(
            var_key=k["speed_left"], build_id=BUILD_A, file="speed_control.c")),
            [k["speed_left"]])
        self.assertEqual(self.annotations.search(
            var_key=k["speed_right"], build_id=BUILD_A, file="speed_control.c",
            tag="速度", provenance="imported")["total"], 1)
        # Leading/trailing whitespace is normalized like get()/upsert() keys.
        self.assertEqual(self.annotations.search(
            var_key="  " + k["speed_left"] + "  ", build_id=BUILD_A)["total"], 1)
        # An orphan annotation (no idx row) is still addressable by exact key.
        self.assertEqual(self.names(self.annotations.search(var_key="orphan_var")),
                         ["orphan_var"])
        # Misses and SQL-looking no-space keys are bound values, not SQL.
        for missing in ("missing-key", "x'OR'1'='1", "'OR'1'='1"):
            with self.subTest(var_key=missing):
                self.assertEqual(self.annotations.search(var_key=missing)["total"], 0)
        self.assertEqual(self.count(TABLE), 7)
        self.assertEqual(self.count(REVISION_TABLE), 7)

    def test_search_var_key_filter_applies_before_limit_and_validates(self):
        # 501 bulk records in BUILD_B plus one target: the target sorts last
        # (updated_at equal, var_key "f..." > "bulk-..."), so a limit=1 query
        # only returns it when the exact key predicate is evaluated in SQL
        # before LIMIT/OFFSET.  The old route-level multi-page scan could not
        # make this guarantee.
        for index in range(501):
            self.annotations.upsert({
                "build_id": BUILD_B, "var_key": f"bulk-{index:04d}",
                "display_name": f"批量 {index}",
            })
        target = "f" * 32
        self.annotations.upsert({
            "build_id": BUILD_B, "var_key": target, "display_name": "目标标注",
        })
        one = self.annotations.search(build_id=BUILD_B, var_key=target, limit=1)
        self.assertEqual(one["total"], 1)
        self.assertEqual(self.names(one), [target])
        self.assertFalse(one["has_more"])
        self.assertEqual(one["items"][0]["annotation"]["display_name"], "目标标注")
        # offset applies to the filtered set, not to the 501 unfiltered rows.
        first_page = self.annotations.search(
            build_id=BUILD_B, var_key="bulk-0000", limit=1, offset=0)
        self.assertEqual(first_page["total"], 1)
        self.assertEqual(self.names(first_page), ["bulk-0000"])
        self.assertFalse(first_page["has_more"])
        past_end = self.annotations.search(
            build_id=BUILD_B, var_key="bulk-0000", limit=1, offset=1)
        self.assertEqual(past_end["items"], [])
        self.assertEqual(past_end["total"], 1)
        unfiltered = self.annotations.search(build_id=BUILD_B, limit=MAX_LIMIT)
        self.assertEqual(unfiltered["total"], 502)
        self.assertEqual(len(unfiltered["items"]), MAX_LIMIT)
        self.assertTrue(unfiltered["has_more"])
        # var_key validation mirrors get()/_required_key.
        for bad in ("", "   ", "a b", "a\tb", "a" * 257, 123, True, ["x"]):
            with self.subTest(var_key=repr(bad)):
                with self.assertRaises(ValueError):
                    self.annotations.search(var_key=bad)

    def test_search_var_key_is_consistent_under_concurrent_writes(self):
        k = self.keys
        target = k["speed_left"]
        # 30 extra records leave the target well inside the result set.
        for index in range(30):
            self.annotations.upsert({
                "build_id": BUILD_A, "var_key": f"bulk-{index:03d}",
                "display_name": f"批量 {index}", "tags": ["并发"],
            })
        stop = threading.Event()
        errors = []

        def writer():
            index = 0
            try:
                while not stop.is_set() and index < 80:
                    self.annotations.upsert({
                        "build_id": BUILD_A,
                        "var_key": f"bulk-{index % 30:03d}",
                        "display_name": f"并发更新 {index}",
                        "tags": ["并发", f"轮次-{index}"],
                    })
                    index += 1
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                errors.append(exc)
            finally:
                self.annotations.close()

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            for _ in range(40):
                filtered = self.annotations.search(
                    var_key=target, build_id=BUILD_A, limit=MAX_LIMIT,
                )
                filtered_keys = [item["annotation"]["var_key"] for item in filtered["items"]]
                self.assertEqual(filtered_keys, [target])
                self.assertEqual(filtered["total"], 1)
                self.assertFalse(filtered["has_more"])
                everything = self.annotations.search(build_id=BUILD_A, limit=MAX_LIMIT)
                all_keys = [item["annotation"]["var_key"] for item in everything["items"]]
                self.assertEqual(len(all_keys), len(set(all_keys)))
                self.assertEqual(everything["total"], len(all_keys))
                self.assertIn(target, all_keys)
        finally:
            stop.set()
            thread.join(timeout=20)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.annotations.search(var_key=target)["total"], 1)


# ---------------------------------------------------------------------------
# Delete semantics
# ---------------------------------------------------------------------------

class DeleteTests(AnnotationTestCase):
    def test_delete_removes_only_annotation_and_tags_not_variables_or_state(self):
        left, right = self.keys["speed_left"], self.keys["speed_right"]
        self.annotations.upsert(self.make_record(var_key=left))
        self.annotations.upsert(self.make_record(
            var_key=right, display_name="右轮实际速度", description="右侧轮速",
            tags=["右", "速度"],
        ))

        def snapshot():
            idx_rows = self.store.db.execute(
                "SELECT digest, artifact, parser, build_id, body, source FROM idx ORDER BY digest"
            ).fetchall()
            state_rows = self.store.db.execute("SELECT key, value FROM state ORDER BY key").fetchall()
            return idx_rows, state_rows

        before = snapshot()
        self.assertTrue(self.annotations.delete(BUILD_A, left, expected_revision=1, author="operator"))
        self.assertIsNone(self.annotations.get(BUILD_A, left))
        self.assertFalse(self.annotations.delete(BUILD_A, left))
        self.assertEqual(snapshot(), before)
        self.assertEqual(self.store.get("keep"), {"hello": "world"})

        # The variable itself remains in the Store index and is still readable.
        indexes = self.store.list_indexes()
        self.assertEqual(len(indexes), 1)
        body = self.store.index(indexes[0]["digest"])
        self.assertIn("speed_left", {row["name"] for row in body["variables"]})
        self.assertEqual(len(body["variables"]), 5)

        # Only the deleted annotation's tag rows are gone.
        def tag_rows(key):
            return self.store.db.execute(
                f"SELECT COUNT(*) FROM {TAG_TABLE} WHERE build_id=? AND var_key=?", (BUILD_A, key)
            ).fetchone()[0]

        self.assertEqual(tag_rows(left), 0)
        self.assertEqual(tag_rows(right), 2)
        self.assertIsNotNone(self.annotations.get(BUILD_A, right))
        self.assertEqual(self.annotations.search("左轮实际速度")["total"], 0)
        self.assertEqual([rec["var_key"] for rec in self.annotations.list(BUILD_A, tag="速度")], [right])

        revisions = self.annotations.revisions(BUILD_A, left)
        self.assertEqual([entry["revision"] for entry in revisions], [2, 1])
        self.assertEqual([entry["action"] for entry in revisions], ["delete", "create"])
        self.assertEqual(revisions[0]["actor"], "operator")
        self.assertEqual(revisions[0]["snapshot"]["display_name"], "左轮实际速度")
        self.assertEqual(revisions[0]["snapshot"]["revision"], 1)

    def test_delete_expected_revision_conflicts_and_validation(self):
        key = self.key("speed_left")
        self.assertFalse(self.annotations.delete(BUILD_A, key))
        self.assertFalse(self.annotations.delete(BUILD_A, key, expected_revision=0))
        with self.assertRaises(AnnotationConflict) as caught:
            self.annotations.delete(BUILD_A, key, expected_revision=5)
        self.assertEqual(caught.exception.code, "revision_mismatch")
        self.assertIsNone(caught.exception.existing)

        created = self.annotations.upsert(self.make_record(), expected_revision=0)
        with self.assertRaises(AnnotationConflict) as caught:
            self.annotations.delete(BUILD_A, key, expected_revision=0)
        self.assertEqual(caught.exception.existing, created)
        with self.assertRaises(AnnotationConflict) as caught:
            self.annotations.delete(BUILD_A, key, expected_revision=2)
        self.assertEqual(caught.exception.code, "revision_mismatch")
        self.assertEqual(caught.exception.existing, created)
        self.assertIsNotNone(self.annotations.get(BUILD_A, key))

        self.assertTrue(self.annotations.delete(BUILD_A, key, expected_revision=1, author="operator"))
        self.assertIsNone(self.annotations.get(BUILD_A, key))
        # Now absent: expected_revision=1 is a stale conflict; 0 or None is a no-op False.
        with self.assertRaises(AnnotationConflict) as caught:
            self.annotations.delete(BUILD_A, key, expected_revision=1)
        self.assertEqual(caught.exception.code, "revision_mismatch")
        self.assertIsNone(caught.exception.existing)
        self.assertFalse(self.annotations.delete(BUILD_A, key, expected_revision=0))
        self.assertFalse(self.annotations.delete(BUILD_A, key))

        with self.assertRaises(ValueError):
            self.annotations.delete("", key)
        with self.assertRaises(ValueError):
            self.annotations.delete(BUILD_A, "")
        with self.assertRaises(ValueError):
            self.annotations.delete(BUILD_A, key, expected_revision=True)
        with self.assertRaises(ValueError):
            self.annotations.delete(BUILD_A, key, expected_revision=-1)
        with self.assertRaises(ValueError):
            self.annotations.delete(BUILD_A, key, author="bad\nauthor")
        with self.assertRaises(ValueError):
            self.annotations.delete(BUILD_A, key, author=123)

    def test_recreate_after_delete_keeps_revisions_monotonic(self):
        key = self.key("speed_left")
        first = self.annotations.upsert(self.make_record(), expected_revision=0)
        self.assertEqual(first["revision"], 1)
        self.clock.advance(5)
        second = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key, "display_name": "第二版",
        }, expected_revision=1)
        self.assertEqual(second["revision"], 2)
        self.assertTrue(self.annotations.delete(BUILD_A, key, expected_revision=2))
        revisions = self.annotations.revisions(BUILD_A, key)
        self.assertEqual([entry["revision"] for entry in revisions], [3, 2, 1])
        self.assertEqual(revisions[0]["action"], "delete")
        self.assertEqual(revisions[0]["snapshot"]["revision"], 2)

        # After a delete the current revision is 0 for locking purposes, even
        # though the revision log has a tombstone at 3.
        with self.assertRaises(AnnotationConflict) as caught:
            self.annotations.upsert({
                "build_id": BUILD_A, "var_key": key, "display_name": "重来",
            }, expected_revision=3)
        self.assertIsNone(caught.exception.existing)
        self.clock.advance(5)
        recreated = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key, "display_name": "重来",
            "tags": ["重建"],
        }, expected_revision=0)
        self.assertEqual(recreated["revision"], 4)
        self.assertEqual(recreated["created_at"], self.clock.value)
        self.assertEqual(recreated["updated_at"], self.clock.value)
        self.assertEqual(self.annotations.get(BUILD_A, key), recreated)
        revisions = self.annotations.revisions(BUILD_A, key)
        self.assertEqual([entry["revision"] for entry in revisions], [4, 3, 2, 1])
        self.assertEqual([entry["action"] for entry in revisions],
                         ["create", "delete", "update", "create"])
        self.assertEqual(revisions[0]["snapshot"]["tags"], ["重建"])
        self.assertEqual(self.count(TAG_TABLE), 1)


# ---------------------------------------------------------------------------
# Revision log and rollback
# ---------------------------------------------------------------------------

class RevisionTests(AnnotationTestCase):
    def test_revisions_and_restore_round_trip(self):
        key = self.key("speed_left")
        first = self.annotations.upsert(self.make_record())
        self.clock.advance(100)
        second = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key,
            "display_name": "修改后的名称", "unit": "km/h",
            "description": "修改后的描述", "tags": ["修改"],
            "enum_labels": {"0": "关闭", "1": "开启"}, "range": {"min": 0, "max": 100},
        })
        self.assertEqual(second["revision"], 2)
        revisions = self.annotations.revisions(BUILD_A, key)
        self.assertEqual([entry["revision"] for entry in revisions], [2, 1])
        self.assertEqual([entry["action"] for entry in revisions], ["update", "create"])
        self.assertEqual(revisions[0]["snapshot"], second)
        self.assertEqual(revisions[1]["snapshot"], first)
        self.assertEqual(revisions[0]["actor"], "tester")
        self.assertEqual(revisions[0]["recorded_at"], second["updated_at"])
        self.assertEqual(self.annotations.revisions("missing", "nope"), [])

        self.clock.advance(100)
        restored = self.annotations.restore(BUILD_A, key, 1, expected_revision=2, author="operator")
        self.assertEqual(restored["revision"], 3)
        self.assertEqual(restored["display_name"], first["display_name"])
        self.assertEqual(restored["description"], first["description"])
        self.assertEqual(restored["unit"], first["unit"])
        self.assertEqual(restored["range"], first["range"])
        self.assertEqual(restored["enum_labels"], first["enum_labels"])
        self.assertEqual(restored["tags"], first["tags"])
        self.assertEqual(restored["provenance"], "manual")
        self.assertEqual(restored["author"], "operator")
        self.assertEqual(restored["created_at"], first["created_at"])
        self.assertEqual(restored["updated_at"], self.clock.value)
        self.assertEqual(self.annotations.get(BUILD_A, key), restored)

        revisions = self.annotations.revisions(BUILD_A, key)
        self.assertEqual([entry["revision"] for entry in revisions], [3, 2, 1])
        self.assertEqual([entry["action"] for entry in revisions], ["restore", "update", "create"])
        self.assertEqual(revisions[0]["actor"], "operator")
        self.assertEqual(revisions[0]["snapshot"], restored)

        # Restoring an old positive revision is a new revision, never a rewrite.
        self.clock.advance(100)
        restored_again = self.annotations.restore(BUILD_A, key, 2, expected_revision=3)
        self.assertEqual(restored_again["revision"], 4)
        self.assertEqual(restored_again["display_name"], "修改后的名称")
        self.assertEqual(restored_again["unit"], "km/h")
        self.assertEqual(restored_again["author"], "tester")
        self.assertEqual(restored_again["updated_at"], self.clock.value)
        self.assertEqual([entry["action"] for entry in self.annotations.revisions(BUILD_A, key)],
                         ["restore", "restore", "update", "create"])

        # Validation and optimistic locking.
        for bad in (0, -1, True, "1", 1.5):
            with self.subTest(revision=repr(bad)):
                with self.assertRaises(ValueError):
                    self.annotations.restore(BUILD_A, key, bad)
        with self.assertRaises(ValueError):
            self.annotations.restore(BUILD_A, key, 99)
        with self.assertRaises(ValueError):
            self.annotations.restore(BUILD_A, key, 1, force=1)
        with self.assertRaises(AnnotationConflict) as caught:
            self.annotations.restore(BUILD_A, key, 2, expected_revision=2)
        self.assertEqual(caught.exception.code, "revision_mismatch")
        self.assertEqual(caught.exception.existing["revision"], 4)
        self.assertEqual(self.annotations.get(BUILD_A, key), restored_again)

    def test_restore_protection_tombstone_and_recreate_after_delete(self):
        key = self.key("drive_mode")
        ai = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key, "display_name": "AI 模式",
            "provenance": "code-ai", "confidence": 0.8, "author": "model-x",
        })
        self.clock.advance(10)
        manual = self.annotations.upsert(self.make_record(
            var_key=key, display_name="人工模式", tags=["人工"],
        ))
        self.assertEqual(manual["revision"], 2)
        self.assertEqual(manual["provenance"], "manual")
        self.assertIsNone(manual["confidence"])

        # Rolling back to the AI revision over a manual annotation requires
        # explicit confirmation (force=True), just like an AI overwrite.
        with self.assertRaises(AnnotationConflict) as caught:
            self.annotations.restore(BUILD_A, key, 1)
        self.assertEqual(caught.exception.code, "provenance_protected")
        self.assertEqual(caught.exception.existing, manual)
        self.assertEqual(self.annotations.get(BUILD_A, key), manual)

        self.clock.advance(10)
        restored = self.annotations.restore(BUILD_A, key, 1, force=True, expected_revision=2)
        self.assertEqual(restored["revision"], 3)
        self.assertEqual(restored["provenance"], "code-ai")
        self.assertEqual(restored["confidence"], 0.8)
        self.assertEqual(restored["display_name"], "AI 模式")
        self.assertEqual(restored["tags"], ai["tags"])
        self.assertEqual(restored["author"], "model-x")
        self.assertEqual([entry["action"] for entry in self.annotations.revisions(BUILD_A, key)],
                         ["restore", "update", "create"])

        self.clock.advance(10)
        self.assertTrue(self.annotations.delete(BUILD_A, key, expected_revision=3, author="operator"))
        self.assertIsNone(self.annotations.get(BUILD_A, key))
        revisions = self.annotations.revisions(BUILD_A, key)
        self.assertEqual([entry["revision"] for entry in revisions], [4, 3, 2, 1])
        self.assertEqual(revisions[0]["action"], "delete")
        self.assertEqual(revisions[0]["snapshot"]["revision"], 3)
        self.assertEqual(revisions[0]["snapshot"]["provenance"], "code-ai")

        # A delete tombstone is not restorable content; use delete() semantics.
        with self.assertRaises(ValueError):
            self.annotations.restore(BUILD_A, key, 4)
        # expected_revision refers to the current row (0 when deleted).
        with self.assertRaises(AnnotationConflict) as caught:
            self.annotations.restore(BUILD_A, key, 1, expected_revision=3)
        self.assertEqual(caught.exception.code, "revision_mismatch")
        self.assertIsNone(caught.exception.existing)

        self.clock.advance(10)
        recreated = self.annotations.restore(BUILD_A, key, 1, expected_revision=0)
        self.assertEqual(recreated["revision"], 5)
        self.assertEqual(recreated["author"], "model-x")
        self.assertEqual(recreated["provenance"], "code-ai")
        self.assertEqual(self.annotations.get(BUILD_A, key), recreated)
        self.assertEqual([entry["action"] for entry in self.annotations.revisions(BUILD_A, key)],
                         ["restore", "delete", "restore", "update", "create"])


# ---------------------------------------------------------------------------
# AI candidate boundary (never persisted by suggestion APIs)
# ---------------------------------------------------------------------------

class SuggestionTests(AnnotationTestCase):
    def test_heuristic_comment_candidates_do_not_persist(self):
        var = {
            "key": self.key("speed_left"), "name": "speed_left",
            "file": "control/speed_control.c", "type_name": "float",
        }
        source = "/* 左轮实际速度, 单位: m/s, 范围: -5 ~ 5 */\nfloat speed_left;\n"
        before = {table: self.count(table) for table in (TABLE, TAG_TABLE, REVISION_TABLE)}
        state_before = self.store.db.execute("SELECT key, value FROM state ORDER BY key").fetchall()

        envelope = self.annotations.suggest_from_source(var, source)
        self.assertEqual(envelope["build_id"], None)
        self.assertEqual(envelope["var_key"], self.key("speed_left"))
        self.assertEqual(envelope["var"]["name"], "speed_left")
        self.assertEqual(envelope["var"]["file"], "control/speed_control.c")
        self.assertEqual(envelope["generator"], "heuristic-v1")
        self.assertEqual(envelope["provenance"], "code-ai")
        self.assertIs(envelope["persisted"], False)
        self.assertIs(envelope["requires_confirmation"], True)
        self.assertTrue(envelope["warnings"])
        self.assertEqual(len(envelope["candidates"]), 1)
        candidate = envelope["candidates"][0]
        self.assertEqual(candidate["fields"], {
            "description": "左轮实际速度", "unit": "m/s",
            "range": {"min": -5, "max": 5}, "tags": ["speed", "left"],
        })
        self.assertNotIn("display_name", candidate["fields"])
        self.assertEqual(candidate["confidence"], 0.75)
        self.assertEqual(candidate["field_confidence"], {
            "description": 0.4, "unit": 0.75, "range": 0.7, "tags": 0.35,
        })
        self.assertEqual(candidate["confidence"], max(candidate["field_confidence"].values()))
        self.assertTrue(candidate["evidence"])
        self.assertTrue(all(isinstance(entry, str) for entry in candidate["evidence"]))
        self.assertIn("启发式", candidate["notes"])

        # Nothing was written, not even an empty row or a revision.
        self.assertEqual({table: self.count(table) for table in (TABLE, TAG_TABLE, REVISION_TABLE)},
                         before)
        self.assertEqual(
            self.store.db.execute("SELECT key, value FROM state ORDER BY key").fetchall(),
            state_before,
        )
        self.assertIsNone(self.annotations.get(BUILD_A, self.key("speed_left")))
        # The module-level function is the same pure interface and is deterministic.
        again = suggest_from_source(var, source)
        self.assertEqual(again, envelope)
        self.assertEqual(heuristic_provider(var, source), envelope["candidates"])

    def test_heuristic_preceding_comments_enum_and_auto_increment(self):
        voltage_var = {
            "key": self.key("battery_voltage"), "name": "battery_voltage",
            "type_name": "float",
        }
        source = "/*\n * 母线电压, 单位: V, 范围: 0 ~ 30\n */\nfloat battery_voltage;\n"
        envelope = suggest_from_source(voltage_var, source)
        candidate = envelope["candidates"][0]
        self.assertEqual(candidate["fields"]["description"], "母线电压")
        self.assertEqual(candidate["fields"]["unit"], "V")
        self.assertEqual(candidate["fields"]["range"], {"min": 0, "max": 30})
        self.assertEqual(candidate["fields"]["tags"], ["battery", "voltage"])
        self.assertEqual(candidate["confidence"], 0.75)

        # A comment that mentions the identifier before its declaration must
        # not be mistaken for the declaration; the nearest preceding comments win.
        named_var = {"key": self.key("speed_left"), "name": "speed_left", "type_name": "float"}
        named_source = (
            "// speed_left 表示左轮速度\n"
            "// 用于闭环控制, unit: rpm\n"
            "float speed_left;\n"
        )
        named = suggest_from_source(named_var, named_source)["candidates"][0]
        self.assertEqual(named["fields"]["unit"], "rpm")
        self.assertIn("左轮", named["fields"]["description"])

        enum_var = {
            "key": self.key("drive_mode"), "name": "drive_mode", "type_name": "mode_t",
        }
        enum_source = (
            "typedef enum {\n"
            "    MODE_IDLE = 0,\n"
            "    MODE_RUN = 1,\n"
            "    MODE_FAULT = 2,\n"
            "} mode_t;\n"
            "mode_t drive_mode;\n"
        )
        enum_candidate = suggest_from_source(enum_var, enum_source)["candidates"][0]
        self.assertEqual(enum_candidate["fields"]["enum_labels"], {
            "0": "MODE_IDLE", "1": "MODE_RUN", "2": "MODE_FAULT",
        })
        self.assertEqual(enum_candidate["field_confidence"]["enum_labels"], 0.7)
        self.assertEqual(enum_candidate["fields"]["tags"], ["drive", "mode"])

        auto_var = {"key": "auto_enum_key", "name": "power_state", "type_name": "state_t"}
        auto_source = (
            "typedef enum { STATE_OFF, STATE_ON = 5, STATE_FAULT } state_t;\n"
            "state_t power_state = STATE_OFF;\n"
        )
        auto_candidate = suggest_from_source(auto_var, auto_source)["candidates"][0]
        self.assertEqual(auto_candidate["fields"]["enum_labels"], {
            "0": "STATE_OFF", "5": "STATE_ON", "6": "STATE_FAULT",
        })

        # Enum expressions that are not plain integer literals are not guessed.
        expr_var = {"key": "expr_enum_key", "name": "flags", "type_name": "flag_t"}
        expr_source = (
            "typedef enum { FLAG_A = 1, FLAG_B = (1 << 1) } flag_t;\n"
            "flag_t flags;\n"
        )
        expr_candidate = suggest_from_source(expr_var, expr_source)["candidates"][0]
        self.assertNotIn("enum_labels", expr_candidate["fields"])
        self.assertEqual(expr_candidate["fields"], {"tags": ["flags"]})

        # Every suggestion above still left the database untouched.
        for table in (TABLE, TAG_TABLE, REVISION_TABLE):
            self.assertEqual(self.count(table), 0)

    def test_heuristic_without_evidence_returns_no_candidates(self):
        var = {"key": "k" * 32, "name": "a", "type_name": "float"}
        for source in ("", "int unrelated = 1;\n"):
            with self.subTest(source=source):
                envelope = suggest_from_source(var, source)
                self.assertEqual(envelope["candidates"], [])
                self.assertIs(envelope["persisted"], False)
                self.assertIs(envelope["requires_confirmation"], True)
                self.assertTrue(any("没有足够" in warning for warning in envelope["warnings"]))
                self.assertEqual(envelope["generator"], "heuristic-v1")
        self.assertEqual(self.count(TABLE), 0)

    def test_custom_provider_contract_is_validated_and_not_persisted(self):
        key = self.key("speed_left")
        var = {
            "key": key, "name": "speed_left", "file": "control/speed_control.c",
            "type_name": "float", "line": 3, "build_id": BUILD_A,
        }
        seen = []

        def adapter(normalized_var, source_text):
            seen.append((dict(normalized_var), source_text))
            return {"candidates": [{
                "fields": {"display_name": "适配器名称", "tags": ["适配器"]},
                "confidence": 0.42,
                "field_confidence": {"display_name": 0.42},
                "evidence": ["fake adapter evidence"],
                "notes": "mock adapter",
            }]}

        envelope = suggest_from_source(var, "float speed_left;", provider=adapter)
        self.assertEqual(envelope["generator"], "adapter")
        self.assertEqual(envelope["build_id"], BUILD_A)
        self.assertEqual(envelope["var_key"], key)
        self.assertIs(envelope["persisted"], False)
        self.assertIs(envelope["requires_confirmation"], True)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][1], "float speed_left;")
        self.assertEqual(seen[0][0]["name"], "speed_left")
        self.assertEqual(seen[0][0]["type_name"], "float")
        self.assertEqual(seen[0][0]["line"], 3)
        self.assertNotIn("build_id", seen[0][0])
        candidate = envelope["candidates"][0]
        self.assertEqual(candidate["fields"], {"display_name": "适配器名称", "tags": ["适配器"]})
        self.assertEqual(candidate["confidence"], 0.42)
        self.assertEqual(candidate["field_confidence"], {
            "display_name": 0.42, "tags": 0.42,
        })
        self.assertEqual(candidate["evidence"], ["fake adapter evidence"])
        self.assertEqual(candidate["notes"], "mock adapter")

        def single_adapter(_var, _source):
            return {"fields": {"unit": "rpm"}, "confidence": 0.3}

        single = suggest_from_source(var, "x", provider=single_adapter)
        self.assertEqual(single["generator"], "single_adapter")
        self.assertEqual(single["candidates"][0]["fields"], {"unit": "rpm"})
        self.assertEqual(single["candidates"][0]["field_confidence"], {"unit": 0.3})

        def none_adapter(_var, _source):
            return None

        none = suggest_from_source(var, "x", provider=none_adapter)
        self.assertEqual(none["candidates"], [])
        self.assertTrue(any("没有足够" in warning for warning in none["warnings"]))

        invalid_outputs = [
            [{"fields": {"provenance": "manual"}, "confidence": 0.5}],
            [{"fields": {"author": "x"}, "confidence": 0.5}],
            [{"fields": {"display_name": "缺少置信度"}}],
            [{"fields": {"display_name": "置信度越界"}, "confidence": 1.2}],
            [{"fields": {"display_name": "置信度缺失"}, "confidence": None}],
            [{"fields": {}, "confidence": 0.5}],
            [{"fields": {"display_name": "x"}, "confidence": 0.5, "extra": 1}],
            [{"fields": {"display_name": "x"}, "confidence": 0.5,
              "field_confidence": {"tags": 0.5}}],
            [{"fields": {"display_name": "x"}, "confidence": 0.5, "evidence": [1]}],
            "not-a-candidate",
            {"foo": 1},
            [{"fields": {"display_name": "x" * 300}, "confidence": 0.5}],
            [{"fields": {"display_name": f"x{index}"}, "confidence": 0.5} for index in range(9)],
        ]
        for raw in invalid_outputs:
            with self.subTest(raw=repr(raw)[:80]):
                with self.assertRaises(ValueError):
                    suggest_from_source(var, "x", provider=lambda _v, _s, raw=raw: raw)

        def broken_adapter(_var, _source):
            raise RuntimeError("adapter exploded")

        with self.assertRaises(RuntimeError):
            suggest_from_source(var, "x", provider=broken_adapter)
        with self.assertRaises(ValueError):
            suggest_from_source(var, "x", provider=123)

        # No adapter path ever wrote to the database.
        for table in (TABLE, TAG_TABLE, REVISION_TABLE):
            self.assertEqual(self.count(table), 0)
        self.assertIsNone(self.annotations.get(BUILD_A, key))

    def test_candidate_adoption_is_explicit_and_rollbackable(self):
        key = self.key("speed_left")
        var = {"key": key, "name": "speed_left", "type_name": "float"}
        source = "/* 左轮实际速度, 单位: m/s, 范围: -5 ~ 5 */\nfloat speed_left;\n"
        envelope = self.annotations.suggest_from_source(var, source)
        candidate = envelope["candidates"][0]
        self.assertIsNone(self.annotations.get(BUILD_A, key))

        # Adoption is an explicit upsert written by the caller/human, with the
        # provenance and confidence kept so the UI can label it as AI-origin.
        fields = dict(candidate["fields"])
        adopted = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key,
            "display_name": "左轮实际速度", **fields,
            "provenance": "code-ai", "confidence": candidate["confidence"],
            "author": "operator",
        }, expected_revision=0)
        self.assertEqual(adopted["provenance"], "code-ai")
        self.assertEqual(adopted["confidence"], 0.75)
        self.assertEqual(adopted["author"], "operator")
        self.assertEqual(adopted["revision"], 1)
        self.assertEqual(adopted["tags"], ["speed", "left"])
        self.assertEqual(adopted["unit"], "m/s")
        self.assertEqual(self.count(TABLE), 1)
        self.assertEqual(self.annotations.revisions(BUILD_A, key)[0]["action"], "create")

        # Human edit replaces the AI content -> provenance becomes manual and
        # stale AI confidence is cleared.
        self.clock.advance(50)
        edited = self.annotations.upsert(self.make_record(
            description="人工修正后的描述", tags=["人工"],
        ))
        self.assertEqual(edited["provenance"], "manual")
        self.assertIsNone(edited["confidence"])
        self.assertEqual(edited["description"], "人工修正后的描述")
        self.assertEqual(edited["revision"], 2)

        # Rollback to the AI revision over the manual row needs confirmation.
        with self.assertRaises(AnnotationConflict) as caught:
            self.annotations.restore(BUILD_A, key, 1)
        self.assertEqual(caught.exception.code, "provenance_protected")
        self.clock.advance(50)
        rolled_back = self.annotations.restore(
            BUILD_A, key, 1, force=True, author="operator", expected_revision=2,
        )
        self.assertEqual(rolled_back["revision"], 3)
        self.assertEqual(rolled_back["provenance"], "code-ai")
        self.assertEqual(rolled_back["confidence"], 0.75)
        self.assertEqual(rolled_back["description"], candidate["fields"]["description"])
        self.assertEqual(rolled_back["tags"], ["speed", "left"])
        self.assertEqual(self.annotations.get(BUILD_A, key), rolled_back)

    def test_source_and_var_validation_and_injection_safety(self):
        var = {"name": "speed_left", "key": "k" * 32, "type_name": "float"}
        for bad in (None, 123, b"float speed_left;", ["float speed_left;"]):
            with self.subTest(source=repr(bad)[:30]):
                with self.assertRaises(ValueError):
                    suggest_from_source(var, bad)
        with self.assertRaises(ValueError):
            suggest_from_source(var, "x" * (MAX_SOURCE_TEXT + 1))
        for bad_var in (None, "speed_left", 123, ["speed_left"], {}, {"name": 123},
                        {"name": None, "key": None}, {"key": 5}, {"name": "x", "file": 5}):
            with self.subTest(var=repr(bad_var)):
                with self.assertRaises(ValueError):
                    suggest_from_source(bad_var, "float speed_left;")
        # The source text is untrusted data, never SQL or instructions.
        before = {table: self.count(table) for table in (TABLE, TAG_TABLE, REVISION_TABLE)}
        malicious = (
            "float speed_left; /* '); DROP TABLE variable_annotations; -- "
            "unit: m/s */\n"
        )
        envelope = suggest_from_source(var, malicious)
        self.assertIs(envelope["persisted"], False)
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(TAG_TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 0)
        self.assertIsNone(self.annotations.get(BUILD_A, self.key("speed_left")))
        # The schema and Store state are intact after the SQL-looking comment.
        self.assertEqual(self.count(META_TABLE), 1)
        self.assertEqual(self.store.get("keep"), {"hello": "world"})
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM idx").fetchone()[0], 1)
        self.assertEqual(before[TAG_TABLE], 0)
        # The candidate fields contain the comment as inert text, not executed.
        candidate = envelope["candidates"][0]
        self.assertEqual(candidate["fields"]["unit"], "m/s")
        self.assertIn("DROP TABLE", candidate["fields"]["description"])

        # Valid dataclass (index.Variable-like) input is accepted without a DB.
        from dataclasses import dataclass

        @dataclass(frozen=True)
        class FakeVariable:
            key: str
            name: str
            file: str
            unit: str
            scope: str
            line: int
            type_name: str

        dataclass_var = FakeVariable(
            key="c" * 32, name="speed_left", file="control/speed_control.c", unit="",
            scope="global", line=7, type_name="float",
        )
        dataclass_envelope = suggest_from_source(
            dataclass_var, "// 左轮实际速度, unit: m/s\nfloat speed_left;\n",
        )
        self.assertEqual(dataclass_envelope["var_key"], "c" * 32)
        self.assertEqual(dataclass_envelope["generator"], "heuristic-v1")
        self.assertEqual(dataclass_envelope["candidates"][0]["fields"]["unit"], "m/s")
        self.assertEqual(self.count(TABLE), 0)


# ---------------------------------------------------------------------------
# History / LOG enrichment helpers (data layer only; routes are NOT wired)
# ---------------------------------------------------------------------------

class EnrichmentTests(AnnotationTestCase):
    def setUp(self):
        super().setUp()
        k = self.keys
        self.annotations.upsert(self.make_record(
            var_key=k["speed_left"], tags=["速度", "左轮"],
        ))
        self.annotations.upsert(self.make_record(
            var_key=k["battery_voltage"], display_name="电池电压", description="母线电压",
            unit="V", enum_labels={}, range=None, tags=["电源"],
        ))
        self.annotations.upsert(self.make_record(
            var_key=k["drive_mode"], display_name="行驶模式",
            enum_labels={"0": "停止", "1": "运行"}, unit=None, range=None, tags=["模式"],
        ))

    def test_annotations_for_and_enrich_items(self):
        k = self.keys
        left, battery = k["speed_left"], k["battery_voltage"]
        samples = [
            {"var_key": left, "t_ms": 10, "value": 1.25},
            {"var_key": battery, "t_ms": 20, "value": 12.6},
            {"var_key": "unknown-key", "t_ms": 30, "value": 0},
            {"t_ms": 40, "value": None},
        ]
        revisions_before = self.count(REVISION_TABLE)
        enriched = self.annotations.enrich_items(BUILD_A, samples)
        self.assertEqual(len(enriched), 4)
        self.assertEqual(enriched[0]["var_key"], left)
        self.assertEqual(enriched[0]["t_ms"], 10)
        self.assertEqual(enriched[0]["value"], 1.25)
        self.assertEqual(enriched[0]["annotation"]["tags"], ["速度", "左轮"])
        self.assertEqual(enriched[0]["annotation"]["display_name"], "左轮实际速度")
        self.assertEqual(enriched[1]["annotation"]["display_name"], "电池电压")
        self.assertEqual(enriched[1]["annotation"]["unit"], "V")
        self.assertIsNone(enriched[2]["annotation"])
        self.assertIsNone(enriched[3]["annotation"])
        self.assertEqual([item["t_ms"] for item in enriched], [10, 20, 30, 40])
        # Inputs are not mutated, originals keep no annotation field.
        self.assertTrue(all("annotation" not in sample for sample in samples))
        self.assertEqual(self.count(REVISION_TABLE), revisions_before)

        # LOG events carrying a var_key receive the same variable-level tags;
        # events without a var_key (or with var_key=None) get annotation None.
        events = [
            {"kind": "log", "text": "speed = 1.25", "var_key": left, "level": "INFO"},
            {"kind": "log", "text": "boot", "var_key": None, "level": "INFO"},
            {"kind": "log", "text": "plain", "level": "WARN"},
        ]
        enriched_events = self.annotations.enrich_items(
            BUILD_A, events, target_field="variable_annotation",
        )
        self.assertEqual(enriched_events[0]["variable_annotation"]["tags"], ["速度", "左轮"])
        self.assertEqual(enriched_events[0]["text"], "speed = 1.25")
        self.assertIsNone(enriched_events[1]["variable_annotation"])
        self.assertIsNone(enriched_events[2]["variable_annotation"])
        self.assertNotIn("annotation", enriched_events[0])

        # Thin projection for event payloads.
        thin = self.annotations.enrich_items(
            BUILD_A, [{"var_key": left}, {"var_key": battery}, {"var_key": "unknown"}],
            fields=["tags", "display_name", "unit"],
        )
        self.assertEqual(set(thin[0]["annotation"]), {"tags", "display_name", "unit"})
        self.assertEqual(thin[0]["annotation"]["tags"], ["速度", "左轮"])
        self.assertIsNone(thin[2]["annotation"])
        # A different build never receives another build's annotations.
        mismatched = self.annotations.enrich_items(BUILD_B, [{"var_key": left}])
        self.assertIsNone(mismatched[0]["annotation"])
        # Custom var-key field name.
        custom = self.annotations.enrich_items(
            BUILD_A, [{"variable": left}], var_key_field="variable",
        )
        self.assertEqual(custom[0]["annotation"]["var_key"], left)

        mapping = self.annotations.annotations_for(BUILD_A, [left, "missing", left])
        self.assertEqual(set(mapping), {left})
        self.assertEqual(mapping[left]["display_name"], "左轮实际速度")
        self.assertEqual(self.annotations.annotations_for(BUILD_A, []), {})
        self.assertEqual(self.annotations.annotations_for(BUILD_A, ("missing",)), {})
        self.assertEqual(self.annotations.annotations_for(BUILD_B, [left]), {})

        # Tag lookup is the intended way to get var_keys for a tag-filtered
        # history query: list/search by tag -> caller passes var_keys onward.
        self.assertEqual([rec["var_key"] for rec in self.annotations.list(BUILD_A, tag="速度")], [left])

    def test_enrichment_argument_validation(self):
        k = self.keys
        for bad_items in ("not-items", {"var_key": k["speed_left"]}, 5, [5], ["x"]):
            with self.subTest(items=repr(bad_items)[:40]):
                with self.assertRaises(ValueError):
                    self.annotations.enrich_items(BUILD_A, bad_items)
        with self.assertRaises(ValueError):
            self.annotations.enrich_items(BUILD_A, [{"var_key": k["speed_left"]}], fields=["range_json"])
        with self.assertRaises(ValueError):
            self.annotations.enrich_items(BUILD_A, [{"var_key": k["speed_left"]}], fields=["bogus"])
        with self.assertRaises(ValueError):
            self.annotations.enrich_items(BUILD_A, [{"var_key": k["speed_left"]}], fields="tags")
        with self.assertRaises(ValueError):
            self.annotations.enrich_items(BUILD_A, [{"var_key": k["speed_left"]}], fields=[1])
        with self.assertRaises(ValueError):
            self.annotations.enrich_items("", [{"var_key": k["speed_left"]}])
        with self.assertRaises(ValueError):
            self.annotations.enrich_items(BUILD_A, [{"var_key": k["speed_left"]}], var_key_field="")
        with self.assertRaises(ValueError):
            self.annotations.enrich_items(BUILD_A, [{"var_key": k["speed_left"]}], target_field="")
        with self.assertRaises(ValueError):
            self.annotations.annotations_for(BUILD_A, k["speed_left"])
        with self.assertRaises(ValueError):
            self.annotations.annotations_for(BUILD_A, [123])
        with self.assertRaises(ValueError):
            self.annotations.annotations_for("", [k["speed_left"]])


# ---------------------------------------------------------------------------
# Thread safety, Store/raw-connection compatibility and schema guards
# ---------------------------------------------------------------------------

class ConcurrencyAndCompatibilityTests(AnnotationTestCase):
    def test_raw_connection_and_store_connection_lifecycle(self):
        key = self.key("speed_left")
        saved = self.annotations.upsert(self.make_record())
        # close() on the owner thread is a no-op: it must not close store.db.
        self.annotations.close()
        self.assertEqual(self.store.db.execute("SELECT 1").fetchone()[0], 1)
        self.assertEqual(self.store.get("keep"), {"hello": "world"})
        self.assertEqual(self.annotations.get(BUILD_A, key), saved)
        self.clock.advance(5)
        updated = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key, "tags": ["新"],
        })
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(self.annotations.get(BUILD_A, key), updated)

        # A second instance on the same Store sees the same rows (idempotent open).
        other = VariableAnnotations(self.store)
        self.assertEqual(other.get(BUILD_A, key), updated)
        self.assertEqual(other.list(BUILD_A)[0]["var_key"], key)

        # A caller-owned raw sqlite3.Connection is also supported.  The caller
        # keeps ownership: close() must not close it.
        raw = sqlite3.connect(self.temp_path / "gateway.sqlite3")
        try:
            raw_annotations = VariableAnnotations(raw)
            raw_saved = raw_annotations.upsert({
                "build_id": BUILD_A, "var_key": "raw_var", "display_name": "原始连接标注",
            })
            self.assertEqual(raw_saved["revision"], 1)
            self.assertEqual(
                raw.execute(
                    "SELECT display_name FROM variable_annotations WHERE var_key='raw_var'"
                ).fetchone()[0],
                "原始连接标注",
            )
            raw_annotations.close()
            self.assertEqual(raw.execute("SELECT 1").fetchone()[0], 1)
            self.assertEqual(raw_annotations.get(BUILD_A, "raw_var")["display_name"], "原始连接标注")
        finally:
            raw.close()
        self.assertEqual(self.annotations.get(BUILD_A, "raw_var")["display_name"], "原始连接标注")
        self.assertEqual(self.store.db.execute("SELECT 1").fetchone()[0], 1)

    def test_bare_sqlite_database_without_store_tables(self):
        path = self.temp_path / "bare.sqlite3"
        connection = sqlite3.connect(path)
        try:
            annotations = VariableAnnotations(connection)
            saved = annotations.upsert({
                "build_id": BUILD_B, "var_key": "bare_key", "display_name": "裸库标注",
            })
            self.assertEqual(saved["display_name"], "裸库标注")
            result = annotations.search("裸库")
            self.assertEqual(result["total"], 1)
            self.assertIsNone(result["items"][0]["variable"])
            self.assertEqual(annotations.search(file="x.c")["total"], 0)
            annotations.close()
            self.assertEqual(connection.execute("SELECT 1").fetchone()[0], 1)
            self.assertEqual(annotations.get(BUILD_B, "bare_key")["display_name"], "裸库标注")
        finally:
            connection.close()
        # The database file now contains only the annotation tables we created.
        check = sqlite3.connect(path)
        try:
            names = {row[0] for row in check.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            self.assertTrue({TABLE, TAG_TABLE, REVISION_TABLE, META_TABLE} <= names)
            self.assertNotIn("idx", names)
        finally:
            check.close()

    def test_schema_version_guard_missing_meta_and_incompatible_schema(self):
        key = self.key("speed_left")
        saved = self.annotations.upsert(self.make_record())
        self.store.db.execute(
            f"UPDATE {META_TABLE} SET value='999' WHERE key='schema_version'"
        )
        self.store.db.commit()
        with self.assertRaises(RuntimeError) as caught:
            VariableAnnotations(self.store)
        self.assertIn("999", str(caught.exception))
        self.assertEqual(self.annotations.get(BUILD_A, key), saved)
        self.assertEqual(
            self.store.db.execute(
                f"SELECT value FROM {META_TABLE} WHERE key='schema_version'"
            ).fetchone()[0],
            "999",
        )

        # Restore the supported version, then remove the meta row: opening a
        # valid v1 schema heals the missing version marker without losing rows.
        self.store.db.execute(
            f"UPDATE {META_TABLE} SET value=? WHERE key='schema_version'",
            (str(SCHEMA_VERSION),),
        )
        self.store.db.commit()
        reopened = VariableAnnotations(self.store)
        self.assertEqual(reopened.get(BUILD_A, key), saved)
        self.store.db.execute(f"DELETE FROM {META_TABLE} WHERE key='schema_version'")
        self.store.db.commit()
        healed = VariableAnnotations(self.store)
        self.assertEqual(
            self.store.db.execute(
                f"SELECT value FROM {META_TABLE} WHERE key='schema_version'"
            ).fetchone()[0],
            str(SCHEMA_VERSION),
        )
        self.assertEqual(healed.get(BUILD_A, key), saved)
        self.assertEqual(self.count(TABLE), 1)

        # An incompatible pre-existing table is rejected, never dropped or
        # rewritten; existing rows must survive the failed open.
        legacy_path = self.temp_path / "legacy.sqlite3"
        legacy = sqlite3.connect(legacy_path)
        try:
            legacy.execute("CREATE TABLE variable_annotations (build_id TEXT, var_key TEXT)")
            legacy.execute("INSERT INTO variable_annotations VALUES ('legacy-build', 'legacy-key')")
            legacy.commit()
            with self.assertRaises(RuntimeError) as caught:
                VariableAnnotations(legacy)
            self.assertIn("不兼容", str(caught.exception))
            self.assertEqual(
                legacy.execute("SELECT build_id, var_key FROM variable_annotations").fetchall(),
                [("legacy-build", "legacy-key")],
            )
            names = {row[0] for row in legacy.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            self.assertEqual(names, {"variable_annotations"})
        finally:
            legacy.close()

    def test_in_memory_database_cross_thread_behaviour(self):
        connection = sqlite3.connect(":memory:")
        annotations = VariableAnnotations(connection)
        try:
            saved = annotations.upsert({
                "build_id": BUILD_A, "var_key": "mem_key", "display_name": "内存标注",
            })
            self.assertEqual(annotations.get(BUILD_A, "mem_key"), saved)
            errors = []

            def fail_worker():
                try:
                    annotations.get(BUILD_A, "mem_key")
                except Exception as exc:  # noqa: BLE001 - recorded for assertion
                    errors.append(exc)
                finally:
                    annotations.close()

            thread = threading.Thread(target=fail_worker)
            thread.start()
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], RuntimeError)
            self.assertTrue("内存" in str(errors[0]) or "check_same_thread" in str(errors[0]))
        finally:
            annotations.close()
            connection.close()

        # check_same_thread=False allows the shared in-memory connection to be
        # used from worker threads; our RLock serializes access.
        shared = sqlite3.connect(":memory:", check_same_thread=False)
        annotations = VariableAnnotations(shared)
        results, errors = [], []

        def ok_worker():
            try:
                results.append(annotations.upsert({
                    "build_id": BUILD_A, "var_key": "mem_key2",
                    "display_name": "跨线程内存", "tags": ["并发"],
                }))
                results.append(annotations.get(BUILD_A, "mem_key2"))
                results.append(annotations.search(tag="并发")["total"])
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                errors.append(exc)
            finally:
                annotations.close()

        try:
            thread = threading.Thread(target=ok_worker)
            thread.start()
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(results[0]["display_name"], "跨线程内存")
            self.assertEqual(results[1]["display_name"], "跨线程内存")
            self.assertEqual(results[2], 1)
            self.assertEqual(annotations.get(BUILD_A, "mem_key2")["tags"], ["并发"])
        finally:
            annotations.close()
            shared.close()

    def test_threaded_upserts_and_optimistic_race_are_consistent(self):
        distinct = [f"thread-key-{i}-{j}" for i in range(6) for j in range(6)]

        def write_distinct(item):
            worker, index = item.split("-")[2], item.split("-")[3]
            try:
                return self.annotations.upsert({
                    "build_id": BUILD_A, "var_key": item,
                    "display_name": f"并发 {item}",
                    "tags": [f"tag-{worker}", "并发"],
                    "author": f"worker-{worker}",
                })
            finally:
                self.annotations.close()

        with ThreadPoolExecutor(max_workers=6) as pool:
            saved = list(pool.map(write_distinct, distinct))
        self.assertEqual(len(saved), 36)
        self.assertTrue(all(record["revision"] == 1 for record in saved))
        self.assertEqual(self.count(TABLE), 36)
        self.assertEqual(self.count(TAG_TABLE), 72)
        for item in distinct:
            worker = item.split("-")[2]
            record = self.annotations.get(BUILD_A, item)
            self.assertIsNotNone(record)
            self.assertEqual(record["display_name"], f"并发 {item}")
            self.assertEqual(record["tags"], [f"tag-{worker}", "并发"])
            self.assertEqual(record["author"], f"worker-{worker}")

        # Only one writer may win the same expected_revision; the rest get a
        # clean 409-style conflict, never a lost update or a SQLite error.
        race_key = "race-key"
        self.annotations.upsert({
            "build_id": BUILD_A, "var_key": race_key, "display_name": "初始",
        }, expected_revision=0)

        def compete(index):
            try:
                result = self.annotations.upsert({
                    "build_id": BUILD_A, "var_key": race_key,
                    "tags": [f"winner-{index}"],
                }, expected_revision=1)
                return ("ok", result, index)
            except AnnotationConflict as exc:
                return ("conflict", exc, index)
            finally:
                self.annotations.close()

        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(compete, range(8)))
        wins = [item for item in outcomes if item[0] == "ok"]
        conflicts = [item for item in outcomes if item[0] == "conflict"]
        self.assertEqual(len(wins), 1, outcomes)
        self.assertEqual(len(conflicts), 7, outcomes)
        self.assertTrue(all(item[1].code == "revision_mismatch" for item in conflicts))
        self.assertTrue(all(item[1].existing["revision"] == 2 for item in conflicts))
        final = self.annotations.get(BUILD_A, race_key)
        self.assertEqual(final["revision"], 2)
        self.assertEqual(final["tags"], [f"winner-{wins[0][2]}"])
        self.assertEqual(
            [entry["revision"] for entry in self.annotations.revisions(BUILD_A, race_key)],
            [2, 1],
        )
        self.assertEqual(self.count(TAG_TABLE), 72 + 1)
        self.assertEqual(self.count(TABLE), 37)

    def test_two_instances_share_one_database_and_serialize_without_lost_updates(self):
        other_store = Store(self.temp_path)
        self.addCleanup(other_store.db.close)
        first = VariableAnnotations(self.store)
        second = VariableAnnotations(other_store)
        key = "cross-instance-key"
        first.upsert({
            "build_id": BUILD_A, "var_key": key, "display_name": "初始",
        }, expected_revision=0)
        barrier = threading.Barrier(2)
        outcomes = []
        outcomes_lock = threading.Lock()

        def compete(annotations, index):
            try:
                barrier.wait(timeout=10)
                result = annotations.upsert({
                    "build_id": BUILD_A, "var_key": key,
                    "tags": [f"winner-{index}"],
                }, expected_revision=1)
                with outcomes_lock:
                    outcomes.append(("ok", result, index))
            except AnnotationConflict as exc:
                with outcomes_lock:
                    outcomes.append(("conflict", exc, index))
            finally:
                annotations.close()

        threads = [
            threading.Thread(target=compete, args=(first, 0)),
            threading.Thread(target=compete, args=(second, 1)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(len(outcomes), 2, outcomes)
        wins = [item for item in outcomes if item[0] == "ok"]
        conflicts = [item for item in outcomes if item[0] == "conflict"]
        self.assertEqual(len(wins), 1, outcomes)
        self.assertEqual(len(conflicts), 1, outcomes)
        self.assertEqual(conflicts[0][1].code, "revision_mismatch")
        self.assertEqual(conflicts[0][1].existing["revision"], 2)
        final = first.get(BUILD_A, key)
        self.assertEqual(final["revision"], 2)
        self.assertEqual(final["tags"], [f"winner-{wins[0][2]}"])
        self.assertEqual(
            [entry["revision"] for entry in first.revisions(BUILD_A, key)], [2, 1],
        )
        self.assertEqual(final, second.get(BUILD_A, key))
        # Both Store connections remain owned by their creators and usable.
        self.assertEqual(self.store.db.execute("SELECT 1").fetchone()[0], 1)
        self.assertEqual(other_store.db.execute("SELECT 1").fetchone()[0], 1)


class TransactionRecoveryTests(AnnotationTestCase):
    """Regression tests for failed COMMIT / ROLLBACK in ``_write_tx``.

    A COMMIT can fail after the writes have already been executed (I/O error,
    disk full, denied transaction, ...).  SQLite may keep the transaction open
    in that case.  The next write must roll the failed one back first, and a
    connection whose rollback also failed must never be reused as if clean.
    """

    @staticmethod
    def _install_authorizer(conn, *, deny_commit=0, deny_rollback=0):
        remaining = {"COMMIT": deny_commit, "ROLLBACK": deny_rollback}

        def authorizer(action, arg1, arg2, dbname, trigger):
            if action == sqlite3.SQLITE_TRANSACTION:
                op = str(arg1).upper()
                if remaining.get(op, 0) > 0:
                    remaining[op] -= 1
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(authorizer)
        return remaining

    def test_owner_commit_failure_rolls_back_and_next_write_is_clean(self):
        key = "commit-fail-owner"
        first = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key, "display_name": "已提交",
            "tags": ["旧"],
        }, expected_revision=0)
        self.assertEqual(first["revision"], 1)
        counts_before = {
            table: self.count(table) for table in (TABLE, TAG_TABLE, REVISION_TABLE)
        }
        self._install_authorizer(self.store.db, deny_commit=1)
        try:
            with self.assertRaises(sqlite3.Error):
                self.annotations.upsert({
                    "build_id": BUILD_A, "var_key": key, "display_name": "未提交",
                    "tags": ["新"], "author": "failed-writer",
                }, expected_revision=1)
        finally:
            self.store.db.set_authorizer(None)

        # The failed COMMIT was rolled back, not left open for later writes.
        self.assertFalse(self.store.db.in_transaction)
        self.assertEqual(
            {table: self.count(table) for table in counts_before}, counts_before,
        )
        self.assertEqual(self.annotations.get(BUILD_A, key), first)
        check = sqlite3.connect(self.temp_path / "gateway.sqlite3")
        try:
            self.assertEqual(check.execute(
                "SELECT display_name, revision FROM variable_annotations "
                "WHERE build_id=? AND var_key=?", (BUILD_A, key),
            ).fetchone(), ("已提交", 1))
            self.assertEqual(check.execute(
                f"SELECT COUNT(*) FROM {REVISION_TABLE} WHERE build_id=? AND var_key=?",
                (BUILD_A, key),
            ).fetchone()[0], 1)
        finally:
            check.close()

        # The failed attempt consumed no revision: the next write starts from
        # the actually committed revision and is durable for other connections.
        self.clock.advance(5)
        second = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key, "display_name": "重试成功",
            "tags": ["新"],
        }, expected_revision=1)
        self.assertEqual(second["revision"], 2)
        self.assertEqual(self.annotations.get(BUILD_A, key), second)
        check = sqlite3.connect(self.temp_path / "gateway.sqlite3")
        try:
            self.assertEqual(check.execute(
                "SELECT display_name, revision FROM variable_annotations "
                "WHERE build_id=? AND var_key=?", (BUILD_A, key),
            ).fetchone(), ("重试成功", 2))
            self.assertEqual(check.execute(
                f"SELECT revision, action FROM {REVISION_TABLE} "
                "WHERE build_id=? AND var_key=? ORDER BY revision", (BUILD_A, key),
            ).fetchall(), [(1, "create"), (2, "update")])
            self.assertEqual(check.execute(
                f"SELECT tag FROM {TAG_TABLE} WHERE build_id=? AND var_key=? ORDER BY tag",
                (BUILD_A, key),
            ).fetchall(), [("新",)])
        finally:
            check.close()

    def test_owner_rollback_failure_marks_shared_connection_unusable(self):
        key = "rollback-fail-owner"
        self._install_authorizer(self.store.db, deny_commit=1, deny_rollback=1)
        try:
            with self.assertRaises(sqlite3.Error):
                self.annotations.upsert({
                    "build_id": BUILD_A, "var_key": key, "display_name": "不应持久化",
                }, expected_revision=0)
            # The shared/owner connection cannot be discarded here; it must
            # fail closed instead of silently joining the stale transaction.
            with self.assertRaises(RuntimeError) as caught:
                self.annotations.get(BUILD_A, key)
            self.assertIn("回滚失败", str(caught.exception))
            with self.assertRaises(RuntimeError):
                self.annotations.upsert({
                    "build_id": BUILD_A, "var_key": key, "display_name": "不得成功",
                }, expected_revision=0)
        finally:
            self.store.db.set_authorizer(None)
            if self.store.db.in_transaction:
                self.store.db.rollback()
            self.annotations._shared_broken = False

        self.assertFalse(self.store.db.in_transaction)
        self.assertIsNone(self.annotations.get(BUILD_A, key))
        self.assertEqual(self.count(TABLE), 0)
        self.assertEqual(self.count(REVISION_TABLE), 0)
        recovered = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key, "display_name": "恢复后写入",
        }, expected_revision=0)
        self.assertEqual(recovered["revision"], 1)
        self.assertEqual(self.annotations.get(BUILD_A, key), recovered)

    def test_worker_commit_failure_recovers_on_same_thread(self):
        key = "commit-fail-worker"
        first = self.annotations.upsert({
            "build_id": BUILD_A, "var_key": key, "display_name": "已提交",
        }, expected_revision=0)
        errors, saved = [], []

        def worker():
            conn = self.annotations._conn()
            self._install_authorizer(conn, deny_commit=1)
            try:
                try:
                    self.annotations.upsert({
                        "build_id": BUILD_A, "var_key": key, "display_name": "未提交",
                    }, expected_revision=1)
                except sqlite3.Error as exc:
                    errors.append(exc)
                finally:
                    conn.set_authorizer(None)
                self.assertFalse(conn.in_transaction)
                # Same worker thread -> lazily reuses the rolled-back companion.
                saved.append(self.annotations.upsert({
                    "build_id": BUILD_A, "var_key": key,
                    "display_name": "工作线程重试", "tags": ["并发"],
                }, expected_revision=1))
            finally:
                self.annotations.close()

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(timeout=20)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1, errors)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["revision"], 2)
        self.assertEqual(saved[0]["display_name"], "工作线程重试")
        self.assertEqual(self.annotations.get(BUILD_A, key), saved[0])
        check = sqlite3.connect(self.temp_path / "gateway.sqlite3")
        try:
            self.assertEqual(check.execute(
                "SELECT display_name, revision FROM variable_annotations "
                "WHERE build_id=? AND var_key=?", (BUILD_A, key),
            ).fetchone(), ("工作线程重试", 2))
            self.assertEqual(check.execute(
                f"SELECT revision, action FROM {REVISION_TABLE} "
                "WHERE build_id=? AND var_key=? ORDER BY revision", (BUILD_A, key),
            ).fetchall(), [(1, "create"), (2, "update")])
        finally:
            check.close()

    def test_worker_rollback_failure_discards_poisoned_companion(self):
        key = "rollback-fail-worker"
        errors, saved = [], []
        info = {}

        def worker():
            conn = self.annotations._conn()
            info["old_conn"] = conn
            self._install_authorizer(conn, deny_commit=1, deny_rollback=1)
            try:
                try:
                    self.annotations.upsert({
                        "build_id": BUILD_A, "var_key": key, "display_name": "未提交",
                    }, expected_revision=0)
                except sqlite3.Error as exc:
                    errors.append(exc)
            finally:
                # The fix closes the poisoned companion during the failed
                # rollback, so do not touch the old connection again here.
                pass
            # Rollback also failed, so the companion must have been closed and
            # forgotten; the next call on this thread gets a fresh connection.
            info["forgotten"] = getattr(self.annotations._local, "connection", None) is None
            try:
                saved.append(self.annotations.upsert({
                    "build_id": BUILD_A, "var_key": key,
                    "display_name": "新连接成功", "tags": ["恢复"],
                }, expected_revision=0))
                info["new_conn"] = self.annotations._conn()
            finally:
                self.annotations.close()

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(timeout=20)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1, errors)
        self.assertTrue(info.get("forgotten"))
        self.assertIsNot(info.get("new_conn"), info.get("old_conn"))
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["revision"], 1)
        self.assertEqual(saved[0]["display_name"], "新连接成功")
        self.assertEqual(self.annotations.get(BUILD_A, key), saved[0])
        self.assertEqual(self.count(REVISION_TABLE), 1)
        self.assertEqual(self.count(TAG_TABLE), 1)
        # The failed transaction left no row, no revision and no lock behind.
        check = sqlite3.connect(self.temp_path / "gateway.sqlite3", timeout=1.0)
        try:
            self.assertEqual(check.execute(
                "SELECT display_name, revision FROM variable_annotations "
                "WHERE build_id=? AND var_key=?", (BUILD_A, key),
            ).fetchone(), ("新连接成功", 1))
            self.assertEqual(check.execute(
                f"SELECT COUNT(*) FROM {REVISION_TABLE} WHERE build_id=? AND var_key=?",
                (BUILD_A, key),
            ).fetchone()[0], 1)
        finally:
            check.close()

    def test_caller_owned_outer_transaction_keeps_savepoint_semantics(self):
        conn = self.store.db
        key = "savepoint-key"
        # An outer caller transaction owns the commit; its rollback discards
        # the annotation write that joined it.
        conn.execute("BEGIN IMMEDIATE")
        try:
            inside = self.annotations.upsert({
                "build_id": BUILD_A, "var_key": key, "display_name": "外层回滚",
            }, expected_revision=0)
            self.assertEqual(inside["revision"], 1)
            self.assertEqual(self.annotations.get(BUILD_A, key), inside)
            conn.rollback()
        finally:
            if conn.in_transaction:
                conn.rollback()
        self.assertIsNone(self.annotations.get(BUILD_A, key))
        self.assertEqual(self.count(REVISION_TABLE), 0)

        # A failing inner write rolls back only to its savepoint; the outer
        # transaction stays usable and its earlier write can still commit.
        conn.execute("BEGIN IMMEDIATE")
        try:
            kept = self.annotations.upsert({
                "build_id": BUILD_A, "var_key": key, "display_name": "外层保留",
            }, expected_revision=0)
            with self.assertRaises(AnnotationValidationError):
                self.annotations.upsert({
                    "build_id": BUILD_A, "var_key": key,
                    "provenance": "code-ai", "force": True,
                    # force bypasses provenance protection; missing confidence
                    # still raises AnnotationValidationError inside the savepoint.
                }, expected_revision=1)
            self.assertTrue(conn.in_transaction)
            self.assertEqual(self.annotations.get(BUILD_A, key), kept)
            conn.commit()
        finally:
            if conn.in_transaction:
                conn.rollback()
        self.assertEqual(self.annotations.get(BUILD_A, key), kept)
        self.assertEqual(
            [entry["action"] for entry in self.annotations.revisions(BUILD_A, key)],
            ["create"],
        )
        check = sqlite3.connect(self.temp_path / "gateway.sqlite3")
        try:
            self.assertEqual(check.execute(
                "SELECT display_name, revision FROM variable_annotations "
                "WHERE build_id=? AND var_key=?", (BUILD_A, key),
            ).fetchone(), ("外层保留", 1))
        finally:
            check.close()


if __name__ == "__main__":
    unittest.main()
