"""P0 regressions for gateway-owned confirmed Flash save records.

The module under test never talks to the MCU: it is the owner gateway's SQLite
ledger for manual writes whose RAM readback and PERSIST ACK already succeeded.
"""

from __future__ import annotations

import math
from pathlib import Path
import struct
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.flash_records import (  # noqa: E402
    COLUMNS,
    FlashRecords,
    SCHEMA,
    TABLE,
    record_state,
)
from smartcar_debug.index import Variable  # noqa: E402
from smartcar_debug.mock import demo_index  # noqa: E402
from smartcar_debug.store import Store  # noqa: E402

BUILD_A = "a" * 32
BUILD_B = "b" * 32
INDEX_A = "1" * 64
INDEX_B = "2" * 64
DEVICE = "serial-test"


def float_hex(value):
    return struct.pack("<f", value).hex()


def make_record(**overrides):
    record = dict(
        device_id=DEVICE,
        build_id=BUILD_A,
        var_key="key-speed",
        name="speed",
        type_name="float",
        size=4,
        address=0x20000010,
        raw_hex=float_hex(1.5),
        value=1.5,
        result="saved",
        confirmed_at=1_700_000_000_123,
        boot_id="boot-a",
        writer="pc-pair",
        request_id="req-1",
        index_digest=INDEX_A,
    )
    if "raw" in overrides and "raw_hex" not in overrides:
        record.pop("raw_hex", None)
    record.update(overrides)
    return record


class FlashRecordsTestCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp_path = Path(temp.name)
        self.store = Store(self.temp_path)
        self.addCleanup(self.store.db.close)
        self.records = FlashRecords(self.store)

    def count(self):
        return self.store.db.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]


class SavedRecordTests(FlashRecordsTestCase):
    def test_saved_record_round_trip_and_schema(self):
        original = make_record()
        saved = self.records.save(original)

        # save() returns the canonical confirmed record (no boot-view fields).
        self.assertEqual(saved["device_id"], DEVICE)
        self.assertEqual(saved["build_id"], BUILD_A)
        self.assertEqual(saved["var_key"], "key-speed")
        self.assertEqual(saved["name"], "speed")
        self.assertEqual(saved["type_name"], "float")
        self.assertEqual(saved["size"], 4)
        self.assertEqual(saved["address"], 0x20000010)
        self.assertEqual(saved["raw_hex"], float_hex(1.5))
        self.assertEqual(saved["value"], 1.5)
        self.assertEqual(saved["result"], "saved")
        self.assertEqual(saved["confirmed_at"], 1_700_000_000_123)
        self.assertEqual(saved["boot_id"], "boot-a")
        self.assertEqual(saved["writer"], "pc-pair")
        self.assertEqual(saved["request_id"], "req-1")
        self.assertEqual(saved["index_digest"], INDEX_A)
        self.assertNotIn("state", saved)

        rows = self.records.list(DEVICE, BUILD_A, boot_id="boot-a",
                                 current_values={"key-speed": 2.0})
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["raw_hex"], original["raw_hex"])
        self.assertEqual(row["value"], 1.5)
        self.assertEqual(row["state"], "verified_this_boot")
        self.assertEqual(row["current_value"], 2.0)

        tables = {entry[0] for entry in self.store.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn(TABLE, tables)
        # The schema constant is the one the shared Store connection created.
        self.assertIn("CREATE TABLE IF NOT EXISTS flash_records", SCHEMA)

        info = {entry[1]: entry for entry in self.store.db.execute(f"PRAGMA table_info({TABLE})")}
        for column in ("device_id", "build_id", "var_key", "name", "type_name", "size",
                       "address", "raw_hex", "value_json", "result", "confirmed_at",
                       "boot_id", "writer", "request_id", "index_digest"):
            self.assertIn(column, info)
        primary_key = [name for name, entry in info.items() if entry[5]]
        self.assertEqual(primary_key, ["device_id", "build_id", "var_key"])
        self.assertEqual(len(primary_key), 3)

    def test_accepts_type_and_raw_aliases(self):
        record = make_record()
        record.pop("type_name")
        record.pop("raw_hex")
        record["type"] = "unsigned"
        record["raw"] = b"\x07"
        record["size"] = 1
        record["value"] = 7
        saved = self.records.save(record)
        self.assertEqual(saved["type_name"], "unsigned")
        self.assertEqual(saved["raw_hex"], "07")
        self.assertEqual(saved["value"], 7)

    def test_defaults_writer_to_local_and_stamps_confirmed_at(self):
        before = int(time.time() * 1000)
        saved = self.records.save(make_record(writer=None, confirmed_at=None))
        after = int(time.time() * 1000)
        self.assertEqual(saved["writer"], "local")
        self.assertGreaterEqual(saved["confirmed_at"], before)
        self.assertLessEqual(saved["confirmed_at"], after)

    def test_optional_address_and_request_id_become_null(self):
        saved = self.records.save(make_record(address=None, request_id=None))
        self.assertIsNone(saved["address"])
        self.assertIsNone(saved["request_id"])
        row = self.records.list(DEVICE, BUILD_A)[0]
        self.assertIsNone(row["address"])
        self.assertIsNone(row["request_id"])


class IsolationAndOverwriteTests(FlashRecordsTestCase):
    def test_same_key_overwrites_with_latest_confirmation(self):
        self.records.save(make_record(value=1.5, raw_hex=float_hex(1.5), boot_id="boot-a",
                                      confirmed_at=1000, writer="local", request_id="req-old"))
        second = self.records.save(make_record(value=2.25, raw_hex=float_hex(2.25), boot_id="boot-b",
                                               confirmed_at=2000, writer="pc-pair",
                                               request_id="req-new", index_digest=INDEX_B))
        self.assertEqual(second["value"], 2.25)
        self.assertEqual(self.count(), 1)

        rows = self.records.list(DEVICE, BUILD_A, boot_id="boot-b")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["value"], 2.25)
        self.assertEqual(row["raw_hex"], float_hex(2.25))
        self.assertEqual(row["boot_id"], "boot-b")
        self.assertEqual(row["confirmed_at"], 2000)
        self.assertEqual(row["writer"], "pc-pair")
        self.assertEqual(row["request_id"], "req-new")
        self.assertEqual(row["index_digest"], INDEX_B)
        self.assertEqual(row["state"], "verified_this_boot")

        # The same saved row is only "last confirmed" under another/unknown boot.
        self.assertEqual(self.records.list(DEVICE, BUILD_A, boot_id="boot-a")[0]["state"],
                         "last_confirmed")
        self.assertEqual(self.records.list(DEVICE, BUILD_A)[0]["state"], "last_confirmed")

    def test_different_build_and_device_are_isolated(self):
        self.records.save(make_record(build_id=BUILD_A, var_key="k1", name="alpha", value=1.5))
        self.records.save(make_record(build_id=BUILD_B, var_key="k1", name="beta", value=2.5,
                                      raw_hex=float_hex(2.5), index_digest=INDEX_B))
        self.records.save(make_record(device_id="edge-other", build_id=BUILD_A, var_key="k1",
                                      name="gamma", value=3.5, raw_hex=float_hex(3.5)))
        self.assertEqual(self.count(), 3)

        rows_a = self.records.list(DEVICE, BUILD_A)
        rows_b = self.records.list(DEVICE, BUILD_B)
        rows_c = self.records.list("edge-other", BUILD_A)
        self.assertEqual([(r["device_id"], r["build_id"], r["name"]) for r in rows_a],
                         [(DEVICE, BUILD_A, "alpha")])
        self.assertEqual([(r["device_id"], r["build_id"], r["name"]) for r in rows_b],
                         [(DEVICE, BUILD_B, "beta")])
        self.assertEqual([(r["device_id"], r["build_id"], r["name"]) for r in rows_c],
                         [("edge-other", BUILD_A, "gamma")])
        self.assertEqual(self.records.list(DEVICE, "c" * 32), [])
        self.assertEqual(self.records.list("unknown-device", BUILD_A), [])

    def test_list_orders_by_name_for_a_stable_ui(self):
        self.records.save(make_record(var_key="k-z", name="z_speed"))
        self.records.save(make_record(var_key="k-a", name="A_speed"))
        self.records.save(make_record(var_key="k-m", name="m_speed"))
        self.assertEqual([row["name"] for row in self.records.list(DEVICE, BUILD_A)],
                         ["A_speed", "m_speed", "z_speed"])


class BootStateTests(FlashRecordsTestCase):
    def test_boot_id_same_different_and_unknown(self):
        self.records.save(make_record(boot_id="boot-a"))
        self.assertEqual(self.records.list(DEVICE, BUILD_A, boot_id="boot-a")[0]["state"],
                         "verified_this_boot")
        self.assertEqual(self.records.list(DEVICE, BUILD_A, boot_id="boot-b")[0]["state"],
                         "last_confirmed")
        self.assertEqual(self.records.list(DEVICE, BUILD_A, boot_id=None)[0]["state"],
                         "last_confirmed")
        self.assertEqual(self.records.list(DEVICE, BUILD_A, boot_id="")[0]["state"],
                         "last_confirmed")

        # A record saved without a boot token can never claim this-boot verification.
        self.records.save(make_record(boot_id=None))
        self.assertEqual(self.records.list(DEVICE, BUILD_A, boot_id="boot-a")[0]["state"],
                         "last_confirmed")
        self.assertIsNone(self.records.list(DEVICE, BUILD_A)[0]["boot_id"])

        # A newer save in the current boot turns "verified" again.
        self.records.save(make_record(boot_id="boot-c"))
        self.assertEqual(self.records.list(DEVICE, BUILD_A, boot_id="boot-c")[0]["state"],
                         "verified_this_boot")

    def test_record_state_only_claims_two_states(self):
        self.assertEqual(record_state("boot-a", "boot-a"), "verified_this_boot")
        self.assertEqual(record_state("boot-a", "boot-b"), "last_confirmed")
        self.assertEqual(record_state("boot-a", None), "last_confirmed")
        self.assertEqual(record_state(None, "boot-a"), "last_confirmed")
        self.assertEqual(record_state("", ""), "last_confirmed")
        self.assertEqual(record_state(None, None), "last_confirmed")


class CurrentValueTests(FlashRecordsTestCase):
    def test_current_value_is_unknown_without_caller_snapshot(self):
        self.records.save(make_record())
        for kwargs in ({}, {"current_values": None}, {"current_values": {}},
                       {"current_values": {"other": 1}},
                       {"current_values": {"key-speed": None}}):
            row = self.records.list(DEVICE, BUILD_A, boot_id="boot-a", **kwargs)[0]
            self.assertIsNone(row["current_value"], kwargs)
            self.assertEqual(row["state"], "verified_this_boot")

    def test_falsy_and_non_finite_current_values(self):
        self.records.save(make_record())
        zero = self.records.list(DEVICE, BUILD_A, current_values={"key-speed": 0})[0]
        self.assertEqual(zero["current_value"], 0)
        self.assertIsNot(zero["current_value"], None)
        false = self.records.list(DEVICE, BUILD_A, current_values={"key-speed": False})[0]
        self.assertIs(false["current_value"], False)
        nan = self.records.list(DEVICE, BUILD_A, current_values={"key-speed": math.nan})[0]
        self.assertIsNone(nan["current_value"])
        inf = self.records.list(DEVICE, BUILD_A, current_values={"key-speed": math.inf})[0]
        self.assertIsNone(inf["current_value"])

    def test_current_values_must_be_a_mapping(self):
        self.records.save(make_record())
        with self.assertRaises(ValueError):
            self.records.list(DEVICE, BUILD_A, current_values=[1.5])

    def test_current_values_do_not_modify_the_confirmed_value(self):
        self.records.save(make_record(value=1.5))
        row = self.records.list(DEVICE, BUILD_A, boot_id="boot-a",
                                current_values={"key-speed": 9.75})[0]
        self.assertEqual(row["current_value"], 9.75)
        self.assertEqual(row["value"], 1.5)
        self.assertEqual(self.records.list(DEVICE, BUILD_A)[0]["value"], 1.5)


class RejectedSaveTests(FlashRecordsTestCase):
    def test_failed_or_unknown_persist_does_not_replace_old_record(self):
        self.records.save(make_record())
        baseline = self.records.list(DEVICE, BUILD_A, boot_id="boot-a")[0]

        for result in ("failed", "unknown", None, "", "SAVED"):
            with self.subTest(result=result):
                with self.assertRaises(ValueError):
                    self.records.save(make_record(result=result, value=9.75,
                                                  raw_hex=float_hex(9.75), confirmed_at=9999))

        self.assertEqual(self.count(), 1)
        rows = self.records.list(DEVICE, BUILD_A, boot_id="boot-a")
        self.assertEqual(rows, [baseline])
        self.assertEqual(rows[0]["value"], 1.5)
        self.assertEqual(rows[0]["confirmed_at"], 1_700_000_000_123)

    def test_malformed_records_are_rejected_without_touching_old_record(self):
        self.records.save(make_record())
        baseline = self.records.list(DEVICE, BUILD_A, boot_id="boot-a")[0]

        invalid = [
            {"size": 2},                      # 4 raw bytes do not match size
            {"raw_hex": "zz"},
            {"raw_hex": ""},
            {"raw_hex": "0"},
            {"raw": b"\x01\x02"},
            {"value": float("nan")},
            {"value": float("inf")},
            {"value": object()},
            {"address": -1},
            {"address": True},
            {"confirmed_at": -5},
            {"confirmed_at": True},
            {"confirmed_at": "yesterday"},
            {"index_digest": ""},
            {"device_id": ""},
            {"build_id": "   "},
            {"var_key": None},
            {"name": ""},
            {"type_name": ""},
            {"size": True},
            {"size": 0},
            {"boot_id": 12},
            {"request_id": 12},
            {"writer": 12},
        ]
        for overrides in invalid:
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    self.records.save(make_record(**overrides))

        # Missing fields and non-mapping input are rejected too.
        for missing in ("device_id", "build_id", "var_key", "name", "type_name", "size",
                        "raw_hex", "value", "result", "index_digest"):
            record = make_record()
            record.pop(missing)
            with self.subTest(missing=missing):
                with self.assertRaises(ValueError):
                    self.records.save(record)
        with self.assertRaises(ValueError):
            self.records.save(["not", "a", "record"])

        self.assertEqual(self.count(), 1)
        self.assertEqual(self.records.list(DEVICE, BUILD_A, boot_id="boot-a"), [baseline])

    def test_rejected_save_for_a_new_key_creates_nothing(self):
        with self.assertRaises(ValueError):
            self.records.save(make_record(var_key="new-key", result="unknown"))
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.records.list(DEVICE, BUILD_A), [])


class StoreCompatibilityTests(FlashRecordsTestCase):
    def test_uses_store_connection_without_disturbing_store_state(self):
        self.store.put("probe", {"ok": True, "中文": [1, 2]})
        index = self.store.insert(demo_index("flash-device"), "test")
        variable = Variable(**index["variables"][0])

        self.records.save(make_record(
            build_id=index["build_id"], var_key=variable.key, name=variable.name,
            type_name=variable.type_name, size=variable.size, address=variable.address,
            raw_hex=variable.encode(7, index["endian"]).hex(), value=7,
            index_digest=index["digest"],
        ))

        # Existing Store operations continue to work through the same connection.
        self.assertEqual(self.store.get("probe"), {"ok": True, "中文": [1, 2]})
        self.assertEqual(self.store.index(index["digest"])["digest"], index["digest"])
        self.assertEqual([row["digest"] for row in self.store.list_indexes()], [index["digest"]])

        raw = self.store.db.execute(
            f"SELECT device_id, build_id, var_key, result FROM {TABLE}").fetchall()
        self.assertEqual(raw, [(DEVICE, index["build_id"], variable.key, "saved")])
        rows = self.records.list(DEVICE, index["build_id"], boot_id="boot-a",
                                 current_values={variable.key: 7})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "verified_this_boot")
        self.assertEqual(rows[0]["current_value"], 7)

    def test_raw_connection_facade_is_accepted_and_schema_is_idempotent(self):
        facade = FlashRecords(self.store.db)
        facade.save(make_record())
        again = FlashRecords(self.store)
        self.assertEqual(len(again.list(DEVICE, BUILD_A)), 1)
        # Column set matches the exported COLUMNS contract.
        info = [entry[1] for entry in self.store.db.execute(f"PRAGMA table_info({TABLE})")]
        self.assertEqual(info, list(COLUMNS))

    def test_records_survive_store_reopen(self):
        self.records.save(make_record())
        self.store.db.close()

        reopened = Store(self.temp_path)
        self.addCleanup(reopened.db.close)
        records = FlashRecords(reopened)
        rows = records.list(DEVICE, BUILD_A)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["value"], 1.5)
        self.assertEqual(rows[0]["state"], "last_confirmed")  # no current boot token known
        # Writes continue through the reopened connection.
        records.save(make_record(value=2.5, raw_hex=float_hex(2.5), boot_id="boot-b"))
        self.assertEqual(records.list(DEVICE, BUILD_A, boot_id="boot-b")[0]["value"], 2.5)

    def test_internal_cleanup_is_not_a_vehicle_delete_api(self):
        self.records.save(make_record(build_id=BUILD_A, var_key="k1", name="one"))
        self.records.save(make_record(build_id=BUILD_A, var_key="k2", name="two"))
        self.records.save(make_record(build_id=BUILD_B, var_key="k1", name="three",
                                      index_digest=INDEX_B))
        self.assertEqual(self.records._purge_for_tests(device_id=DEVICE, build_id=BUILD_A,
                                                       var_key="k1"), 1)
        self.assertEqual([row["var_key"] for row in self.records.list(DEVICE, BUILD_A)], ["k2"])
        self.assertEqual(len(self.records.list(DEVICE, BUILD_B)), 1)
        self.assertEqual(self.records._purge_for_tests(build_id=BUILD_A), 1)
        self.assertEqual(self.records.list(DEVICE, BUILD_A), [])
        self.assertEqual(self.records._purge_for_tests(), 1)
        self.assertEqual(self.records.list(DEVICE, BUILD_B), [])

        # No fake vehicle-side enumeration, restore or delete surface is exposed.
        for name in ("delete", "remove", "restore", "enumerate", "device_list"):
            self.assertFalse(hasattr(self.records, name), name)


if __name__ == "__main__":
    unittest.main()
