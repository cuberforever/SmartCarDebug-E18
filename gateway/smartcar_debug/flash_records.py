"""Gateway-owned ledger of confirmed Flash parameter saves.

A row exists only after a manual write sequence was verified by the owner
gateway: the RAM write was read back, and the MCU acknowledged ``PERSIST``
(``result == "saved"``).  Failures and unknown PERSIST outcomes must not call
:meth:`FlashRecords.save`; if they do, the call is rejected and the previous
confirmed row is left untouched.

This module never talks to the MCU.  It deliberately does not implement or
advertise vehicle-side enumeration, restore or deletion.  Each row records the
last save the gateway confirmed for one ``(device_id, build_id, var_key)``;
``state`` only says whether that save belongs to the currently known MCU boot
token:

* ``verified_this_boot`` -- the saved ``boot_id`` equals the current boot token.
* ``last_confirmed`` -- different, missing or unknown boot token.

The module reuses the SQLite connection owned by ``Store`` (``store.db``) so
records live next to the gateway's indexes and workspace state.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
import math
import re
import sqlite3
import threading
import time


TABLE = "flash_records"

COLUMNS = (
    "device_id", "build_id", "var_key", "name", "type_name", "size",
    "address", "raw_hex", "value_json", "result", "confirmed_at",
    "boot_id", "writer", "request_id", "index_digest",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS flash_records (
    device_id TEXT NOT NULL,
    build_id TEXT NOT NULL,
    var_key TEXT NOT NULL,
    name TEXT NOT NULL,
    type_name TEXT NOT NULL,
    size INTEGER NOT NULL,
    address INTEGER,
    raw_hex TEXT NOT NULL,
    value_json TEXT NOT NULL,
    result TEXT NOT NULL CHECK (result = 'saved'),
    confirmed_at INTEGER NOT NULL,
    boot_id TEXT,
    writer TEXT NOT NULL,
    request_id TEXT,
    index_digest TEXT NOT NULL,
    PRIMARY KEY (device_id, build_id, var_key)
)
"""

_SELECT = "SELECT " + ", ".join(COLUMNS) + " FROM " + TABLE
_HEX = re.compile(r"^[0-9a-f]+$")

__all__ = ["FlashRecords", "SCHEMA", "TABLE", "COLUMNS", "record_state"]


def record_state(saved_boot_id, current_boot_id):
    """Return the only two states this ledger may claim.

    This is *not* a vehicle-side verification.  It only compares the boot token
    captured when the save was confirmed with the currently known boot token.
    """

    if (isinstance(saved_boot_id, str) and saved_boot_id
            and isinstance(current_boot_id, str) and current_boot_id
            and saved_boot_id == current_boot_id):
        return "verified_this_boot"
    return "last_confirmed"


def _required_text(value, label, limit):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} 必须是非空字符串")
    if len(value) > limit:
        raise ValueError(f"{label} 超过 {limit} 字符限制")
    return value


def _normalize(record):
    """Validate a save request and return values in column order."""

    if not isinstance(record, Mapping):
        raise ValueError("Flash 记录必须是映射对象")

    device_id = _required_text(record.get("device_id"), "device_id", 256)
    build_id = _required_text(record.get("build_id"), "build_id", 128)
    var_key = _required_text(record.get("var_key"), "var_key", 128)
    name = _required_text(record.get("name"), "name", 512)
    type_value = record.get("type_name")
    if type_value is None:
        type_value = record.get("type")
    type_name = _required_text(type_value, "type_name", 128)

    size = record.get("size")
    if type(size) is not int or not 0 < size <= 64:
        raise ValueError("size 必须是 1–64 之间的整数")

    address = record.get("address")
    if address is not None and (type(address) is not int or address < 0):
        raise ValueError("address 必须是非负整数或 null")

    # Only a successful PERSIST ACK may create a confirmed record.  Failed or
    # unknown outcomes must leave the previous record untouched.
    if record.get("result") != "saved":
        raise ValueError("只有 PERSIST 已成功确认的记录才能保存（result 必须为 'saved'）")

    raw_value = record.get("raw_hex")
    if raw_value is None:
        raw_value = record.get("raw")
    if isinstance(raw_value, (bytes, bytearray, memoryview)):
        raw = bytes(raw_value)
    elif isinstance(raw_value, str):
        text = raw_value.strip().lower()
        if not text or len(text) % 2 or not _HEX.fullmatch(text):
            raise ValueError("raw_hex 必须是非空、偶数长度的十六进制字符串")
        try:
            raw = bytes.fromhex(text)
        except ValueError as exc:  # defensive: regex already checked
            raise ValueError("raw_hex 不是有效的十六进制") from exc
    else:
        raise ValueError("raw_hex 必须是十六进制字符串或 bytes")
    if len(raw) != size:
        raise ValueError("raw_hex 的字节数与 size 不一致")

    if "value" not in record:
        raise ValueError("缺少确认后的可读值 value")
    value = record["value"]
    try:
        value_json = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ValueError("确认值必须是有限数字、字符串、布尔值、null 或可 JSON 序列化的容器") from exc

    confirmed_at = record.get("confirmed_at")
    if confirmed_at is None:
        confirmed_at = int(time.time() * 1000)
    elif (type(confirmed_at) is bool or not isinstance(confirmed_at, (int, float))
          or not math.isfinite(confirmed_at) or confirmed_at < 0):
        raise ValueError("confirmed_at 必须是非负 epoch 毫秒")
    confirmed_at = int(confirmed_at)

    boot_id = record.get("boot_id")
    if boot_id is not None:
        if not isinstance(boot_id, str) or len(boot_id) > 256:
            raise ValueError("boot_id 必须是最多 256 字符的字符串或 null")
        boot_id = boot_id.strip() or None

    writer = record.get("writer")
    if writer is None:
        writer = "local"
    if not isinstance(writer, str) or len(writer) > 255:
        raise ValueError("writer 必须是配对方名或 local")
    writer = writer.strip() or "local"

    request_id = record.get("request_id")
    if request_id is not None:
        if not isinstance(request_id, str) or len(request_id) > 255:
            raise ValueError("request_id 必须是最多 255 字符的字符串或 null")
        request_id = request_id.strip() or None

    index_digest = _required_text(record.get("index_digest"), "index_digest", 128)

    return (
        device_id, build_id, var_key, name, type_name, size, address,
        raw.hex(), value_json, "saved", confirmed_at, boot_id, writer,
        request_id, index_digest,
    )


def _row_to_record(row):
    data = dict(zip(COLUMNS, row))
    try:
        value = json.loads(data["value_json"])
    except (TypeError, ValueError):
        # Rows are only written by save(); keep a corrupt legacy value readable.
        value = None
    return {
        "device_id": data["device_id"],
        "build_id": data["build_id"],
        "var_key": data["var_key"],
        "name": data["name"],
        "type_name": data["type_name"],
        "size": data["size"],
        "address": data["address"],
        "raw_hex": data["raw_hex"],
        "value": value,
        "result": data["result"],
        "confirmed_at": data["confirmed_at"],
        "boot_id": data["boot_id"],
        "writer": data["writer"],
        "request_id": data["request_id"],
        "index_digest": data["index_digest"],
    }


class FlashRecords:
    """Confirmed Flash save records stored in the owner gateway's SQLite DB.

    ``store`` may be a :class:`smartcar_debug.store.Store` (its ``.db`` is used)
    or an existing ``sqlite3.Connection``.  The connection is never closed by
    this class; the owner of the ``Store`` remains responsible for it.
    """

    def __init__(self, store):
        db = getattr(store, "db", None)
        if db is None and isinstance(store, sqlite3.Connection):
            db = store
        if not isinstance(db, sqlite3.Connection):
            raise TypeError("FlashRecords 需要 Store（含 .db）或 sqlite3.Connection")
        self.store = store if hasattr(store, "db") else None
        self.db = db
        self._lock = threading.RLock()
        self._ensure_schema()

    def _ensure_schema(self):
        with self._lock:
            with self.db:
                self.db.execute(SCHEMA)

    def save(self, record):
        """Insert or overwrite the confirmed save for device+build+var_key.

        ``record`` must describe a manual write that was read back from RAM and
        acknowledged by ``PERSIST``.  ``result`` must be ``"saved"``; failed or
        unknown outcomes are rejected before touching the database.
        """

        values = _normalize(record)
        placeholders = ", ".join("?" for _ in COLUMNS)
        updates = ", ".join(
            f"{name}=excluded.{name}" for name in COLUMNS
            if name not in ("device_id", "build_id", "var_key")
        )
        sql = (
            f"INSERT INTO {TABLE} ({', '.join(COLUMNS)}) VALUES ({placeholders}) "
            f"ON CONFLICT(device_id, build_id, var_key) DO UPDATE SET {updates}"
        )
        key = values[:3]
        with self._lock:
            with self.db:
                self.db.execute(sql, values)
            row = self.db.execute(
                _SELECT + " WHERE device_id=? AND build_id=? AND var_key=?", key,
            ).fetchone()
        if row is None:  # pragma: no cover - SQLite guarantees the upsert
            raise RuntimeError("Flash 记录写入后无法读回")
        return _row_to_record(row)

    def list(self, device_id, build_id, boot_id=None, current_values=None):
        """Return confirmed records for one device and firmware build.

        ``boot_id`` is the *current* MCU boot token, not a filter: rows whose
        saved token equals it are marked ``verified_this_boot``; all others are
        ``last_confirmed``.  ``current_values`` is a ``var_key -> current RAM
        value`` mapping supplied by the caller; missing entries (or non-finite
        floats) yield ``current_value = None``.
        """

        device_id = _required_text(device_id, "device_id", 256)
        build_id = _required_text(build_id, "build_id", 128)
        if current_values is not None and not isinstance(current_values, Mapping):
            raise ValueError("current_values 必须是 var_key → 当前 RAM 值的映射或 None")
        values = current_values if current_values is not None else {}
        with self._lock:
            rows = self.db.execute(
                _SELECT + " WHERE device_id=? AND build_id=?"
                " ORDER BY name COLLATE NOCASE ASC, var_key ASC",
                (device_id, build_id),
            ).fetchall()
        result = []
        for row in rows:
            item = _row_to_record(row)
            item["state"] = record_state(item["boot_id"], boot_id)
            current = values.get(item["var_key"])
            if isinstance(current, float) and not math.isfinite(current):
                current = None
            item["current_value"] = current
            result.append(item)
        return result

    def _purge_for_tests(self, *, device_id=None, build_id=None, var_key=None):
        """Owner/test-only cleanup.  Never expose as vehicle delete or restore.

        Returns the number of removed rows.  This removes gateway ledger rows
        only; it does not delete anything on the MCU.
        """

        clauses, params = [], []
        for column, value in (("device_id", device_id), ("build_id", build_id), ("var_key", var_key)):
            if value is not None:
                _required_text(value, column, 256)
                clauses.append(f"{column}=?")
                params.append(value)
        sql = f"DELETE FROM {TABLE}" + (" WHERE " + " AND ".join(clauses) if clauses else "")
        with self._lock:
            with self.db:
                cursor = self.db.execute(sql, params)
            return cursor.rowcount
