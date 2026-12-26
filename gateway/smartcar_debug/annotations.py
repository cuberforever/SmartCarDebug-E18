"""Variable semantic annotations and manual tags stored in the gateway SQLite DB.

This is a **data layer only**.  It owns four tables in the gateway's existing
``gateway.sqlite3`` (the ``Store.db`` connection used by ``FlashRecords`` and
``History``): current annotations, a normalized tag index, an append-only
revision log and a tiny schema-version table.  It never writes to ``idx`` /
``state`` and deleting an annotation never deletes or changes a variable.

Design boundaries:

* An annotation is keyed by ``(build_id, var_key)``.  It describes *one symbol
  in one firmware build*; it is not a project-wide logical definition yet.
* ``provenance`` is one of ``manual`` / ``code-ai`` / ``imported``.  A human
  (``manual``) may overwrite anything.  ``code-ai`` and ``imported`` may not
  silently overwrite a ``manual`` annotation, and ``code-ai`` may not silently
  overwrite ``imported``.  An explicit ``force=True`` (user confirmed) bypasses
  that protection.  Every write is recorded in the revision log so a previous
  annotation can be restored.
* AI output is only a *candidate*.  :func:`suggest_from_source` (and
  :meth:`VariableAnnotations.suggest_from_source`) never touches the database.
  It returns fields, per-field confidence and evidence; a human must confirm
  the candidate before any explicit ``upsert`` call persists it.
* ``range`` is a display / expected range only.  It is NOT a parameter-write
  safety range, approval, or authorization.
* Variable tags live in the host gateway database.  They are not MCU LOG
  messages, are not sent to the MCU and do not change subscriptions.

The Store connection is used on the thread that created it.  Other threads get
lazily-created companion connections to the *same* SQLite file (the pattern
used by ``History``), because ``Store`` opens sqlite3 with its default
thread affinity.  This class never closes the Store connection; ``close()``
only closes the calling thread's companion connection, if any.

Construct the instance on the same thread that created the ``Store`` (usually
the application startup/lifespan thread), then share it with worker threads.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
import json
import math
import re
import sqlite3
import threading
import time


TABLE = "variable_annotations"
TAG_TABLE = "variable_annotation_tags"
REVISION_TABLE = "variable_annotation_revisions"
META_TABLE = "variable_annotation_meta"

SCHEMA_VERSION = 1
PROVENANCES = ("manual", "code-ai", "imported")

COLUMNS = (
    "build_id", "var_key", "display_name", "description", "unit", "range_json",
    "enum_labels_json", "tags_json", "provenance", "confidence", "author",
    "created_at", "updated_at", "revision",
)
RECORD_KEYS = (
    "build_id", "var_key", "display_name", "description", "unit", "range",
    "enum_labels", "tags", "provenance", "confidence", "author",
    "created_at", "updated_at", "revision",
)
TAG_COLUMNS = ("build_id", "var_key", "tag", "tag_key")
REVISION_COLUMNS = (
    "build_id", "var_key", "revision", "action", "snapshot_json", "actor",
    "recorded_at",
)

MAX_BUILD_ID = 128
MAX_VAR_KEY = 256
MAX_DISPLAY_NAME = 256
MAX_DESCRIPTION = 4000
MAX_UNIT = 64
MAX_AUTHOR = 128
MAX_TAGS = 32
MAX_TAG_LENGTH = 64
MAX_ENUM_LABELS = 256
MAX_ENUM_KEY = 64
MAX_ENUM_LABEL = 128
MAX_LIMIT = 500
MAX_SOURCE_TEXT = 500_000
MAX_CANDIDATES = 8
MAX_EVIDENCE = 16
MAX_EVIDENCE_LENGTH = 500

ANNOTATION_FIELDS = (
    "display_name", "description", "unit", "range", "enum_labels", "tags",
    "provenance", "confidence", "author",
)
_CANDIDATE_FIELDS = ("display_name", "description", "unit", "range", "enum_labels", "tags")
_READ_ONLY_FIELDS = ("created_at", "updated_at", "revision")
_INPUT_KEYS = frozenset(("build_id", "var_key") + ANNOTATION_FIELDS + _READ_ONLY_FIELDS)

_DDL_TABLES = (
    f"""
    CREATE TABLE IF NOT EXISTS {TABLE} (
        build_id TEXT NOT NULL,
        var_key TEXT NOT NULL,
        display_name TEXT,
        description TEXT,
        unit TEXT,
        range_json TEXT,
        enum_labels_json TEXT NOT NULL DEFAULT '{{}}',
        tags_json TEXT NOT NULL DEFAULT '[]',
        provenance TEXT NOT NULL CHECK (provenance IN ('manual', 'code-ai', 'imported')),
        confidence REAL CHECK (confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)),
        author TEXT,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        revision INTEGER NOT NULL CHECK (revision >= 1),
        PRIMARY KEY (build_id, var_key)
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS {TAG_TABLE} (
        build_id TEXT NOT NULL,
        var_key TEXT NOT NULL,
        tag TEXT NOT NULL,
        tag_key TEXT NOT NULL,
        PRIMARY KEY (build_id, var_key, tag_key)
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS {REVISION_TABLE} (
        build_id TEXT NOT NULL,
        var_key TEXT NOT NULL,
        revision INTEGER NOT NULL,
        action TEXT NOT NULL CHECK (action IN ('create', 'update', 'delete', 'restore')),
        snapshot_json TEXT NOT NULL,
        actor TEXT,
        recorded_at INTEGER NOT NULL,
        PRIMARY KEY (build_id, var_key, revision)
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS {META_TABLE} (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
)
_DDL_INDEXES = (
    f"CREATE INDEX IF NOT EXISTS idx_variable_annotations_updated ON {TABLE} (updated_at DESC, build_id, var_key)",
    f"CREATE INDEX IF NOT EXISTS idx_variable_annotation_tags_lookup ON {TAG_TABLE} (tag_key, build_id, var_key)",
)
_DDL = _DDL_TABLES + _DDL_INDEXES

SCHEMA = ";\n".join(statement.strip() for statement in _DDL) + ";\n"

# Future schema upgrades: {target_version: (sql_statement, ...)}.  Version 1 is
# the initial schema; every later version must be additive and idempotent-ish
# because it runs once inside a write transaction.  A database with a *newer*
# version than this code supports is rejected rather than modified.
_MIGRATIONS: dict[int, tuple[str, ...]] = {}

_EXPECTED_TABLES = {
    TABLE: COLUMNS,
    TAG_TABLE: TAG_COLUMNS,
    REVISION_TABLE: REVISION_COLUMNS,
    META_TABLE: ("key", "value"),
}

_SELECT = "SELECT " + ", ".join(COLUMNS) + " FROM " + TABLE
_SELECT_ALIASED = "SELECT " + ", ".join("a." + name for name in COLUMNS) + " FROM " + TABLE + " a"
_REVISION_SELECT = "SELECT " + ", ".join(REVISION_COLUMNS) + " FROM " + REVISION_TABLE
_UPSERT_SQL = (
    f"INSERT INTO {TABLE} ({', '.join(COLUMNS)}) VALUES ({', '.join('?' for _ in COLUMNS)}) "
    "ON CONFLICT(build_id, var_key) DO UPDATE SET "
    + ", ".join(f"{name}=excluded.{name}" for name in COLUMNS if name not in ("build_id", "var_key"))
)
_SAVEPOINT = "variable_annotations_sp"
_ORDER = " ORDER BY a.updated_at DESC, a.build_id ASC, a.var_key ASC"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class AnnotationError(Exception):
    """Base class for annotation errors (mapped to HTTP 4xx/5xx by the API)."""


class AnnotationValidationError(AnnotationError, ValueError):
    """Invalid input; the HTTP layer should map this to 422."""


class AnnotationConflict(AnnotationError):
    """Optimistic-locking or provenance conflict; map this to HTTP 409.

    ``code`` is ``"revision_mismatch"`` or ``"provenance_protected"``.
    ``existing`` is the current annotation record (or ``None``).  It is a
    plain dict snapshot suitable for a conflict response body.
    """

    def __init__(self, message, *, code="revision_mismatch", existing=None):
        super().__init__(message)
        self.code = code
        self.existing = existing

    def to_dict(self):
        return {"code": self.code, "message": str(self), "existing": self.existing}


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

def _now_ms():
    return int(time.time() * 1000)


def _finite_number(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AnnotationValidationError(f"{label} 必须是有限数字")
    if isinstance(value, float) and not math.isfinite(value):
        raise AnnotationValidationError(f"{label} 必须是有限数字")
    return value


def _required_key(value, label, limit):
    if not isinstance(value, str) or not value.strip():
        raise AnnotationValidationError(f"{label} 必须是非空字符串")
    value = value.strip()
    if len(value) > limit:
        raise AnnotationValidationError(f"{label} 超过 {limit} 字符限制")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise AnnotationValidationError(f"{label} 不能包含空白或控制字符")
    return value


def _optional_text(value, label, limit, *, multiline=False):
    if value is None:
        return None
    if not isinstance(value, str):
        raise AnnotationValidationError(f"{label} 必须是字符串或 null")
    value = value.strip()
    if not value:
        return None
    if len(value) > limit:
        raise AnnotationValidationError(f"{label} 超过 {limit} 字符限制")
    if multiline:
        if any((ord(ch) < 32 and ch not in "\n\t") or ord(ch) == 127 for ch in value):
            raise AnnotationValidationError(f"{label} 包含控制字符")
    elif any(ch in "\r\n\t" or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise AnnotationValidationError(f"{label} 不能包含换行、制表符或控制字符")
    return value


def _normalize_provenance(value):
    if not isinstance(value, str) or value not in PROVENANCES:
        raise AnnotationValidationError("provenance 必须是 manual、code-ai 或 imported")
    return value


def _normalize_confidence(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AnnotationValidationError("confidence 必须是 0–1 的有限数字或 null")
    if isinstance(value, float) and not math.isfinite(value):
        raise AnnotationValidationError("confidence 必须是 0–1 的有限数字或 null")
    if not 0 <= value <= 1:
        raise AnnotationValidationError("confidence 必须在 0–1 之间")
    return float(value)


def _normalize_range(value):
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise AnnotationValidationError("range 必须是含 min/max 的映射或 null")
    unknown = [name for name in value if name not in ("min", "max")]
    if unknown:
        raise AnnotationValidationError(
            "range 只支持 min/max，未知字段：" + "、".join(str(name) for name in unknown)
        )
    result = {}
    for name in ("min", "max"):
        raw = value.get(name)
        if raw is None:
            continue
        result[name] = _finite_number(raw, f"range.{name}")
    if not result:
        raise AnnotationValidationError("range 至少需要 min 或 max；清除范围请传 null")
    if "min" in result and "max" in result and result["min"] > result["max"]:
        raise AnnotationValidationError("range.min 不能大于 range.max")
    return result


def _normalize_enum_labels(value):
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise AnnotationValidationError("enum_labels 必须是“原始值 → 标签”的映射或 null")
    if len(value) > MAX_ENUM_LABELS:
        raise AnnotationValidationError(f"enum_labels 最多 {MAX_ENUM_LABELS} 项")
    result = {}
    for raw_key, raw_label in value.items():
        if isinstance(raw_key, bool) or not isinstance(raw_key, (str, int)):
            raise AnnotationValidationError("enum_labels 的键必须是字符串或整数")
        key = str(raw_key).strip()
        if not key:
            raise AnnotationValidationError("enum_labels 的键不能为空")
        if len(key) > MAX_ENUM_KEY:
            raise AnnotationValidationError(f"enum_labels 的键超过 {MAX_ENUM_KEY} 字符限制")
        if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in key):
            raise AnnotationValidationError("enum_labels 的键不能包含空白或控制字符")
        label = _optional_text(raw_label, "enum_labels 的标签", MAX_ENUM_LABEL)
        if label is None:
            raise AnnotationValidationError("enum_labels 的标签必须是非空字符串")
        if key in result:
            raise AnnotationValidationError(f"enum_labels 存在重复键：{key}")
        result[key] = label
    return result


def _normalize_tags(value):
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise AnnotationValidationError("tags 必须是字符串数组或 null")
    if len(value) > MAX_TAGS:
        raise AnnotationValidationError(f"tags 最多 {MAX_TAGS} 个")
    result, seen = [], set()
    for item in value:
        if not isinstance(item, str):
            raise AnnotationValidationError("tags 的每一项都必须是字符串")
        tag = " ".join(item.split())
        if not tag:
            raise AnnotationValidationError("tags 不能包含空字符串")
        if len(tag) > MAX_TAG_LENGTH:
            raise AnnotationValidationError(f"标签超过 {MAX_TAG_LENGTH} 字符限制")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in tag):
            raise AnnotationValidationError("标签不能包含控制字符")
        key = tag.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(tag)
    return result


def _normalize_tag_filter(tag):
    if not isinstance(tag, str):
        raise AnnotationValidationError("tag 必须是非空字符串")
    tag = " ".join(tag.split())
    if not tag:
        raise AnnotationValidationError("tag 必须是非空字符串")
    if len(tag) > MAX_TAG_LENGTH:
        raise AnnotationValidationError(f"tag 超过 {MAX_TAG_LENGTH} 字符限制")
    return tag.casefold()


def _normalize_field(field, value):
    if field == "display_name":
        return _optional_text(value, "display_name", MAX_DISPLAY_NAME)
    if field == "description":
        return _optional_text(value, "description", MAX_DESCRIPTION, multiline=True)
    if field == "unit":
        return _optional_text(value, "unit", MAX_UNIT)
    if field == "range":
        return _normalize_range(value)
    if field == "enum_labels":
        return _normalize_enum_labels(value)
    if field == "tags":
        return _normalize_tags(value)
    if field == "provenance":
        return _normalize_provenance(value)
    if field == "confidence":
        return _normalize_confidence(value)
    if field == "author":
        return _optional_text(value, "author", MAX_AUTHOR)
    raise AnnotationValidationError(f"未知标注字段：{field}")


def _default_fields():
    return {
        "display_name": None, "description": None, "unit": None, "range": None,
        "enum_labels": {}, "tags": [], "provenance": "manual", "confidence": None,
        "author": None,
    }


def _has_content(fields):
    return bool(
        fields["display_name"] or fields["description"] or fields["unit"]
        or fields["range"] is not None or fields["enum_labels"] or fields["tags"]
    )


def _validate_expected_revision(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise AnnotationValidationError("expected_revision 必须是非负整数或 null")
    return value


def _require_bool(value, label):
    if type(value) is not bool:
        raise AnnotationValidationError(f"{label} 必须是布尔值")
    return value


def _validate_limit(value, *, default, allow_none=False):
    if value is None and allow_none:
        return None
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_LIMIT:
        raise AnnotationValidationError(f"limit 必须是 1–{MAX_LIMIT} 的整数")
    return value


def _validate_offset(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise AnnotationValidationError("offset 必须是非负整数")
    return value


def _json_dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _load_json(text, default):
    if text is None:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _row_to_record(row):
    data = dict(zip(COLUMNS, row))
    range_value = _load_json(data.pop("range_json"), None)
    if not isinstance(range_value, dict):
        range_value = None
    enum_labels = _load_json(data.pop("enum_labels_json"), {})
    if not isinstance(enum_labels, dict):
        enum_labels = {}
    tags = _load_json(data.pop("tags_json"), [])
    if not isinstance(tags, list):
        tags = []
    data["range"] = range_value
    data["enum_labels"] = enum_labels
    data["tags"] = [tag for tag in tags if isinstance(tag, str)]
    return data


def _record_to_values(record):
    return (
        record["build_id"], record["var_key"], record["display_name"],
        record["description"], record["unit"],
        _json_dump(record["range"]) if record["range"] is not None else None,
        _json_dump(record["enum_labels"]), _json_dump(record["tags"]),
        record["provenance"], record["confidence"], record["author"],
        record["created_at"], record["updated_at"], record["revision"],
    )


def _tag_key(tag):
    return " ".join(tag.split()).casefold()


# ---------------------------------------------------------------------------
# Source inference (candidate generation only -- no persistence)
# ---------------------------------------------------------------------------

_RANGE_RE = re.compile(
    r"(?:range|范围|正常范围)\s*(?:[:=：]\s*)?"
    r"([+-]?\d+(?:\.\d+)?)\s*(?:\.\.|~|～|至|到|,|，|\bto\b)\s*([+-]?\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_UNIT_EXPLICIT_RE = re.compile(
    r"(?:unit|单位)\s*[:=：]\s*([^\s,;，；。\]\)）]{1,24})", re.IGNORECASE
)
_UNIT_BRACKET_RE = re.compile(r"[\[(（]\s*([^\s,;，；。\]\)）]{1,24})\s*[\])）]")
_UNIT_KNOWN = {
    "v", "mv", "a", "ma", "rpm", "hz", "khz", "mhz", "ms", "us", "ns", "s",
    "rad", "deg", "m", "cm", "mm", "km", "n", "nm", "w", "mw", "kw", "c", "k",
    "pa", "kpa", "bar", "pwm", "pcs", "counts", "lsb", "step", "steps", "g",
    "kg", "mah", "wh",
}
_STOP_TOKENS = {
    "the", "and", "for", "get", "set", "is", "are", "was", "to", "of", "in",
    "on", "at", "by", "with", "this", "that", "var", "value", "val", "data",
    "result", "tmp",
}
_ENUM_RE = re.compile(
    r"(?:typedef\s+)?enum\s+([A-Za-z_]\w*)?\s*\{([^{}]*)\}\s*([A-Za-z_]\w*)?\s*;",
    re.S,
)
_COMMENT_RE = re.compile(r"/\*.*?\*/|//[^\n]*", re.S)
_DESCRIPTION_PREFIX_RE = re.compile(
    r"^\s*(?:含义|说明|描述|备注|desc(?:ription)?|name|显示名称?)\s*[:=：]\s*",
    re.IGNORECASE,
)


def _prepare_var(var):
    """Return ``(normalized_info, build_id)`` for a variable descriptor."""

    if isinstance(var, Mapping):
        data = dict(var)
    elif is_dataclass(var) and not isinstance(var, type):
        data = asdict(var)
    else:
        raise AnnotationValidationError("var 必须是变量元数据映射或 dataclass")

    def as_text(name, limit=1024):
        value = data.get(name)
        if value is None:
            return None
        if not isinstance(value, str):
            raise AnnotationValidationError(f"var.{name} 必须是字符串或 null")
        if len(value) > limit:
            raise AnnotationValidationError(f"var.{name} 超过 {limit} 字符限制")
        return value.strip() or None

    key = as_text("key") or as_text("var_key")
    name = as_text("name")
    if key is None and name is None:
        raise AnnotationValidationError("var 至少需要 name 或 key")
    build_id = data.get("build_id")
    if build_id is not None:
        if not isinstance(build_id, str) or len(build_id) > MAX_BUILD_ID:
            raise AnnotationValidationError(
                f"var.build_id 必须是最多 {MAX_BUILD_ID} 字符的字符串或 null"
            )
        build_id = build_id.strip() or None
    info = {
        "key": key, "name": name, "file": as_text("file"),
        "type_name": as_text("type_name"), "scope": as_text("scope"),
        "unit": as_text("unit", MAX_UNIT),
    }
    line = data.get("line")
    info["line"] = line if type(line) is int and line >= 0 else None
    return info, build_id


def _validate_source_text(source_text):
    if not isinstance(source_text, str):
        raise AnnotationValidationError("source_text 必须是字符串")
    if len(source_text) > MAX_SOURCE_TEXT:
        raise AnnotationValidationError(f"source_text 超过 {MAX_SOURCE_TEXT} 字符限制")
    return source_text


def _clean_comment(text):
    text = re.sub(r"[ \t]*\r?\n[ \t]*\*?[ \t]*", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"^(?:\*\s*)+", "", text).strip()
    return text or None


def _comment_at(lines, index):
    """Return a cleaned comment on the declaration line or directly above it."""

    line = lines[index]
    matches = []
    for match in re.finditer(r"/\*(.*?)\*/", line):
        matches.append((match.start(), match.group(1)))
    for match in re.finditer(r"//(.*)$", line):
        matches.append((match.start(), match.group(1)))
    if matches:
        matches.sort(key=lambda item: item[0])
        return _clean_comment(matches[0][1])

    cursor = index - 1
    if cursor < 0:
        return None
    if lines[cursor].strip().endswith("*/"):
        block = []
        while cursor >= 0 and len(block) < 8:
            block.append(lines[cursor])
            if "/*" in lines[cursor]:
                break
            cursor -= 1
        block_text = "\n".join(reversed(block))
        match = re.search(r"/\*(.*?)\*/", block_text, re.S)
        if match:
            return _clean_comment(match.group(1))

    block = []
    cursor = index - 1
    while cursor >= 0 and len(block) < 2 and lines[cursor].strip().startswith("//"):
        block.append(lines[cursor].strip()[2:].strip())
        cursor -= 1
    if block:
        return _clean_comment(" ".join(reversed(block)))
    return None


def _find_declaration_line(lines, name):
    """Find the first declaration/use line for ``name``; be careful with members."""

    def token_line(identifier):
        pattern = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(identifier) + r"(?![A-Za-z0-9_])")
        for index, line in enumerate(lines):
            if pattern.search(line):
                return index
        return None

    if "." in name:
        # Struct members are usually not declared by their dotted path.  Only
        # accept a unique base-name occurrence; ambiguity means "no evidence".
        base = name.rsplit(".", 1)[-1]
        pattern = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(base) + r"(?![A-Za-z0-9_])")
        hits = [index for index, line in enumerate(lines) if pattern.search(line)]
        return hits[0] if len(hits) == 1 else None
    return token_line(name)


def _blank_comments(text):
    """Replace C comments with spaces while preserving line breaks."""

    def blank(match):
        return "".join(ch if ch == "\n" else " " for ch in match.group(0))

    return _COMMENT_RE.sub(blank, text)


def _looks_like_unit(token):
    token = token.strip().strip("。.,;，；")
    if not token or len(token) > 24 or any(ch.isspace() for ch in token):
        return False
    if token.casefold() in _UNIT_KNOWN:
        return True
    return any(ch in token for ch in "/%°µμ℃")


def _clean_description(comment):
    text = _RANGE_RE.sub(" ", comment)
    text = _UNIT_EXPLICIT_RE.sub(" ", text)
    text = _DESCRIPTION_PREFIX_RE.sub("", text)
    text = re.sub(r"[\(（]\s*[\)）]", " ", text)
    text = re.sub(r"(?:[,;，；]\s*){2,}", "，", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"^[\s,;，；:：|]+|[\s,;，；:：|]+$", "", text)
    return text if len(text) >= 2 else None


def _parse_number(text):
    text = text.strip()
    if re.fullmatch(r"[+-]?\d+", text):
        return int(text)
    return float(text)


def _infer_comment_fields(comment):
    fields, confidences, evidence = {}, {}, []
    description = _clean_description(comment)

    match = _UNIT_EXPLICIT_RE.search(comment)
    unit = None
    if match:
        unit = match.group(1).strip().strip("。.,;，；")
        if unit and len(unit) <= MAX_UNIT:
            fields["unit"] = unit
            confidences["unit"] = 0.75
            evidence.append(f"单位来自注释中的 unit/单位 标注：{unit}")
    else:
        match = _UNIT_BRACKET_RE.search(comment)
        candidate = match.group(1).strip().strip("。.,;，；") if match else None
        if candidate and _looks_like_unit(candidate):
            unit = candidate
            confidences["unit"] = 0.55
            evidence.append(f"单位来自注释括号：{unit}")
        elif _looks_like_unit(comment):
            unit = comment.strip().strip("。.,;，；")
            confidences["unit"] = 0.5
            evidence.append(f"单位来自注释：{unit}")
        if unit:
            fields["unit"] = unit

    match = _RANGE_RE.search(comment)
    if match:
        low, high = _parse_number(match.group(1)), _parse_number(match.group(2))
        if low <= high:
            fields["range"] = {"min": low, "max": high}
            confidences["range"] = 0.7
            evidence.append(f"范围来自注释：{low} .. {high}（仅显示/期望范围）")

    if description and not (unit and description.casefold() == unit.casefold()):
        fields["description"] = description[:MAX_DESCRIPTION]
        confidences["description"] = 0.4
        evidence.append("描述来自声明旁的源码注释")
    return fields, confidences, evidence


def _parse_enumerators(body):
    labels, next_value = {}, 0
    for part in body.split(","):
        item = part.strip()
        if not item:
            continue
        match = re.fullmatch(r"([A-Za-z_]\w*)\s*(?:=\s*(.+))?", item, re.S)
        if not match:
            return None
        name, expression = match.group(1), match.group(2)
        if expression is None:
            value = next_value
        else:
            literal = re.fullmatch(r"([+-]?)\s*(0[xX][0-9a-fA-F]+|\d+)", expression.strip())
            if not literal:
                return None
            digits = literal.group(2)
            raw = int(digits, 16) if digits.lower().startswith("0x") else int(digits, 10)
            value = -raw if literal.group(1) == "-" else raw
        labels.setdefault(str(value), name)
        next_value = value + 1
    return labels or None


def _infer_enum(source, info, declaration_line):
    if not source or "enum" not in source:
        return None, None, None
    cleaned = _COMMENT_RE.sub(" ", source)
    type_name = info.get("type_name")
    for match in _ENUM_RE.finditer(cleaned):
        text = match.group(0).lstrip()
        is_typedef = text.startswith("typedef")
        tag = match.group(1)
        alias = match.group(3) if is_typedef else None
        names = {item for item in (tag, alias) if item}
        matched = bool(type_name and type_name in names)
        if not matched and declaration_line:
            if tag and re.search(r"\benum\s+" + re.escape(tag) + r"\b", declaration_line):
                matched = True
            elif alias and re.search(r"\b" + re.escape(alias) + r"\b", declaration_line):
                matched = True
        if not matched:
            continue
        labels = _parse_enumerators(match.group(2))
        if not labels:
            continue
        enum_name = alias or tag or "anonymous"
        confidence = 0.7 if (type_name and type_name in names) else 0.55
        return labels, confidence, f"枚举来自源码 enum {enum_name}（{len(labels)} 项，未校验枚举表达式语义）"
    return None, None, None


def _identifier_tags(name):
    if not isinstance(name, str) or not name.strip():
        return []
    if re.fullmatch(r"[0-9a-fA-F]{16,}", name.strip()):
        return []
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    tokens = [token.casefold() for token in re.split(r"[^A-Za-z0-9]+", spaced) if token]
    result = []
    for token in tokens:
        if len(token) < 2 or token.isdigit() or token in _STOP_TOKENS:
            continue
        if len(token) > MAX_TAG_LENGTH:
            continue
        if token not in result:
            result.append(token)
        if len(result) >= 8:
            break
    return result


def heuristic_provider(var, source_text):
    """Default rule-based candidate provider (pure; no DB/file/network access).

    It only reads the variable descriptor and the caller-supplied source text.
    The rules are deliberately conservative: an inline/preceding comment can
    propose a description, unit or range; an ``enum`` block whose type matches
    the variable can propose ``enum_labels``; identifier tokens can propose
    tags.  It never proposes ``display_name``.  Everything is a candidate with
    per-field confidence and evidence, never a fact.
    """

    info, _ = _prepare_var(var)
    source = _validate_source_text(source_text)
    name = info.get("name") or ""
    lines = source.splitlines() if source else []
    code_lines = _blank_comments(source).splitlines() if source else []
    declaration_index = _find_declaration_line(code_lines, name) if name else None
    declaration_line = lines[declaration_index] if declaration_index is not None else None

    fields, confidence, evidence = {}, {}, []
    comment = _comment_at(lines, declaration_index) if declaration_index is not None else None
    if comment:
        evidence.append("声明注释：" + comment[:300])
        comment_fields, comment_confidence, comment_evidence = _infer_comment_fields(comment)
        fields.update(comment_fields)
        confidence.update(comment_confidence)
        evidence.extend(comment_evidence)

    tags = _identifier_tags(name)
    if tags:
        fields["tags"] = tags
        confidence["tags"] = 0.35
        evidence.append("标签来自标识符分词：" + "、".join(tags))

    enum_labels, enum_confidence, enum_evidence = _infer_enum(source, info, declaration_line)
    if enum_labels:
        fields["enum_labels"] = enum_labels
        confidence["enum_labels"] = enum_confidence
        evidence.append(enum_evidence)

    if not fields:
        return []
    notes = "内置启发式规则 heuristic-v1，不调用外部模型；仅作候选，需人工确认。"
    return [{
        "fields": fields,
        "confidence": max(confidence.values()),
        "field_confidence": {key: confidence[key] for key in fields},
        "evidence": evidence[:MAX_EVIDENCE],
        "notes": notes,
    }]


def _normalize_candidate(item):
    if not isinstance(item, Mapping):
        raise AnnotationValidationError("候选必须是映射对象")
    unknown = [name for name in item if name not in ("fields", "confidence", "field_confidence", "evidence", "notes")]
    if unknown:
        raise AnnotationValidationError("候选包含未知字段：" + "、".join(sorted(str(name) for name in unknown)))
    raw_fields = item.get("fields")
    if not isinstance(raw_fields, Mapping) or not raw_fields:
        raise AnnotationValidationError("候选 fields 必须是非空映射")
    unknown = [name for name in raw_fields if name not in _CANDIDATE_FIELDS]
    if unknown:
        raise AnnotationValidationError(
            "候选 fields 含不支持或只读的字段：" + "、".join(sorted(str(name) for name in unknown))
        )
    fields = {}
    for name in _CANDIDATE_FIELDS:
        if name not in raw_fields:
            continue
        value = _normalize_field(name, raw_fields[name])
        if value is None or value == {} or value == []:
            continue
        fields[name] = value
    if not fields:
        raise AnnotationValidationError("候选 fields 没有有效内容")

    confidence = _normalize_confidence(item.get("confidence"))
    if confidence is None:
        raise AnnotationValidationError("候选必须提供 0–1 的 confidence")
    raw_field_confidence = item.get("field_confidence")
    field_confidence = {name: confidence for name in fields}
    if raw_field_confidence is not None:
        if not isinstance(raw_field_confidence, Mapping):
            raise AnnotationValidationError("候选 field_confidence 必须是映射")
        unknown = [name for name in raw_field_confidence if name not in fields]
        if unknown:
            raise AnnotationValidationError(
                "候选 field_confidence 含未知字段：" + "、".join(sorted(str(name) for name in unknown))
            )
        for name, value in raw_field_confidence.items():
            normalized = _normalize_confidence(value)
            if normalized is None:
                raise AnnotationValidationError("候选 field_confidence 的值必须是 0–1 的数字")
            field_confidence[name] = normalized

    raw_evidence = item.get("evidence")
    evidence = []
    if raw_evidence is not None:
        if isinstance(raw_evidence, (str, bytes)) or not isinstance(raw_evidence, (list, tuple)):
            raise AnnotationValidationError("候选 evidence 必须是字符串数组")
        if len(raw_evidence) > MAX_EVIDENCE:
            raise AnnotationValidationError(f"候选 evidence 最多 {MAX_EVIDENCE} 条")
        for entry in raw_evidence:
            if not isinstance(entry, str) or not entry.strip():
                raise AnnotationValidationError("候选 evidence 的每一项都必须是非空字符串")
            if len(entry) > MAX_EVIDENCE_LENGTH:
                raise AnnotationValidationError(f"候选 evidence 单条超过 {MAX_EVIDENCE_LENGTH} 字符限制")
            evidence.append(entry.strip())

    notes = _optional_text(item.get("notes"), "候选 notes", 1000, multiline=True)
    return {
        "fields": fields, "confidence": confidence,
        "field_confidence": field_confidence, "evidence": evidence, "notes": notes,
    }


def _normalize_candidates(raw):
    if raw is None:
        return []
    if isinstance(raw, Mapping):
        if "candidates" in raw:
            raw_list = raw["candidates"]
        elif "fields" in raw:
            raw_list = [raw]
        else:
            raise AnnotationValidationError("适配器返回的映射缺少 candidates 或 fields")
    else:
        raw_list = raw
    if isinstance(raw_list, (str, bytes)) or not isinstance(raw_list, (list, tuple)):
        raise AnnotationValidationError("适配器必须返回候选列表、单个候选或 {candidates: [...]}")
    if len(raw_list) > MAX_CANDIDATES:
        raise AnnotationValidationError(f"候选最多 {MAX_CANDIDATES} 个")
    return [_normalize_candidate(item) for item in raw_list]


def suggest_from_source(var, source_text, *, provider=None):
    """Generate candidate annotations from source text; **never writes a DB**.

    ``var`` is a variable descriptor mapping (for example one ``variables[]``
    entry of the gateway index, plus optional ``build_id``) or a dataclass.
    ``provider`` is an optional adapter ``provider(var, source_text)`` returning
    a candidate, a list of candidates or ``{"candidates": [...]}``.  ``None``
    uses the built-in deterministic :func:`heuristic_provider`.  Adapter
    exceptions propagate; adapter output is validated field-by-field and
    rejected (``ValueError``) rather than silently repaired.

    Returns an envelope; see ``docs/变量标注与标签设计.md``.  The envelope has
    ``persisted: False`` and ``requires_confirmation: True``.  Nothing here
    opens a database connection, so a candidate can never be mistaken for a
    stored annotation.
    """

    info, build_id = _prepare_var(var)
    source = _validate_source_text(source_text)
    if provider is None:
        generator = "heuristic-v1"
        raw = heuristic_provider(info, source)
    elif callable(provider):
        generator = getattr(provider, "__name__", None) or type(provider).__name__ or "custom"
        raw = provider(dict(info), source)
    else:
        raise AnnotationValidationError("provider 必须是可调用对象或 null")

    candidates = _normalize_candidates(raw)
    warnings = ["候选只是推断，不是事实；未写入数据库。必须由人工确认并显式调用 upsert 后才会保存。"]
    if not candidates:
        warnings.append("没有足够的源码证据，未生成候选；不会凭空猜测。")
    if provider is not None:
        warnings.append("候选来自外部适配器；字段格式已校验，内容真实性仍需人工判断。")
    return {
        "build_id": build_id,
        "var_key": info["key"] or info["name"],
        "var": info,
        "generator": generator,
        "provenance": "code-ai",
        "persisted": False,
        "requires_confirmation": True,
        "candidates": candidates,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Index metadata helpers (read-only; `idx` is owned by Store)
# ---------------------------------------------------------------------------

def _load_index_map(conn, build_id):
    """Read index variable metadata for file search; best effort, read-only."""

    try:
        row = conn.execute("SELECT body FROM idx WHERE build_id=?", (build_id,)).fetchone()
    except sqlite3.Error:
        return {}
    if row is None:
        return {}
    try:
        body = json.loads(row[0])
    except (TypeError, ValueError):
        return {}
    variables = body.get("variables") if isinstance(body, dict) else None
    if not isinstance(variables, list):
        return {}
    result = {}
    for item in variables:
        if not isinstance(item, dict):
            continue
        key = item.get("key")
        if not isinstance(key, str):
            continue
        result[key] = {
            "key": key, "name": item.get("name"), "file": item.get("file"),
            "type_name": item.get("type_name"), "scope": item.get("scope"),
            "line": item.get("line"),
        }
    return result


def _portable_file(value):
    value = value.strip().replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    return value.casefold()


def _haystack(record, variable):
    parts = [
        record["var_key"], record["display_name"], record["description"], record["unit"],
        *record["tags"], *record["enum_labels"].values(),
    ]
    if variable:
        for name in ("name", "file", "type_name", "scope"):
            value = variable.get(name)
            if isinstance(value, str):
                parts.append(value)
    return [part.casefold() for part in parts if isinstance(part, str) and part]


# ---------------------------------------------------------------------------
# Main class
# ---------------------------------------------------------------------------

class VariableAnnotations:
    """Build-scoped semantic annotations and manual tags in the Store DB.

    ``store`` may be a :class:`smartcar_debug.store.Store` (its ``.db`` is
    used) or an existing ``sqlite3.Connection``.  The connection is never
    closed by this class.  ``clock`` is an optional callable returning epoch
    milliseconds, used to make ``created_at`` / ``updated_at`` deterministic in
    tests; it defaults to the wall clock.

    Public operations are serialized with an ``RLock``.  Writes use
    ``BEGIN IMMEDIATE`` (or a savepoint when the caller already has a
    transaction open), so read-modify-write merges and optimistic revision
    checks are atomic even across instances/connections of the same database.
    """

    def __init__(self, store, *, clock=None):
        db = getattr(store, "db", None)
        if db is None and isinstance(store, sqlite3.Connection):
            db = store
        if not isinstance(db, sqlite3.Connection):
            raise TypeError("VariableAnnotations 需要 Store（含 .db）或 sqlite3.Connection")
        self.store = store if hasattr(store, "db") else None
        self.db = db
        self._owner = threading.get_ident()
        self._local = threading.local()
        self._lock = threading.RLock()
        # Set when a rollback failure leaves the shared/owner connection in an
        # unknown transaction state and it cannot be discarded (see _write_tx).
        self._shared_broken = False
        if clock is None:
            self._clock = _now_ms
        elif callable(clock):
            self._clock = clock
        else:
            raise TypeError("clock 必须是返回 epoch 毫秒的可调用对象")
        self._db_path = None
        try:
            for item in db.execute("PRAGMA database_list").fetchall():
                if item[1] == "main" and item[2]:
                    self._db_path = item[2]
                    break
        except sqlite3.Error:
            self._db_path = None
        try:
            db.execute("PRAGMA busy_timeout=5000")
        except sqlite3.Error:
            pass
        self._ensure_schema()

    # -- connection / transaction / schema -----------------------------------

    def _conn(self):
        if threading.get_ident() == self._owner:
            if self._shared_broken:
                raise RuntimeError(
                    "变量标注数据库连接在回滚失败后已不可用；请重启网关或重新创建 VariableAnnotations"
                )
            return self.db
        conn = getattr(self._local, "connection", None)
        if conn is not None:
            return conn
        if self._db_path:
            conn = sqlite3.connect(self._db_path, timeout=5.0)
            try:
                conn.execute("PRAGMA busy_timeout=5000")
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                except sqlite3.Error:
                    pass
            except sqlite3.Error:
                conn.close()
                raise
            self._local.connection = conn
            return conn
        # In-memory / unnamed database: a companion connection would be a
        # different database, so only the shared connection can be used.
        if self._shared_broken:
            raise RuntimeError(
                "变量标注数据库连接在回滚失败后已不可用；请重启网关或重新创建 VariableAnnotations"
            )
        try:
            self.db.execute("SELECT 1")
        except sqlite3.ProgrammingError as exc:
            raise RuntimeError(
                "VariableAnnotations 跨线程访问需要文件型 SQLite 数据库；"
                "内存数据库请使用 sqlite3.connect(..., check_same_thread=False)"
            ) from exc
        return self.db

    def _discard_companion(self, conn):
        """Close and forget a poisoned per-thread companion connection.

        Returns ``True`` when ``conn`` was the lazily-created companion of the
        calling thread and has been discarded so the next access reconnects.
        The Store's own / caller-supplied connection is never closed here.
        """

        if conn is self.db or getattr(self._local, "connection", None) is not conn:
            return False
        try:
            conn.close()
        except sqlite3.Error:
            pass
        self._local.connection = None
        return True

    @contextmanager
    def _write_tx(self):
        with self._lock:
            conn = self._conn()
            if conn.in_transaction:
                # The caller (or Store) already owns a transaction: join it
                # with a savepoint and leave the final commit to the caller.
                conn.execute(f"SAVEPOINT {_SAVEPOINT}")
                try:
                    yield conn
                except BaseException:
                    try:
                        conn.execute(f"ROLLBACK TO {_SAVEPOINT}")
                        conn.execute(f"RELEASE {_SAVEPOINT}")
                    except sqlite3.Error:
                        # Best effort only: never mask the original error, and
                        # leave the caller-owned outer transaction to its owner.
                        try:
                            conn.execute(f"RELEASE {_SAVEPOINT}")
                        except sqlite3.Error:
                            pass
                    raise
                else:
                    conn.execute(f"RELEASE {_SAVEPOINT}")
                return

            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                # commit() belongs inside the guard: a failed commit may leave
                # the transaction open, and reusing that connection would make
                # later writes silently join (and never commit) the stale
                # transaction.  Roll back first, then never reuse a connection
                # whose rollback also failed.
                conn.commit()
            except BaseException:
                try:
                    if conn.in_transaction:
                        conn.rollback()
                except sqlite3.Error:
                    if not self._discard_companion(conn):
                        self._shared_broken = True
                raise

    def _ensure_schema(self):
        with self._lock:
            try:
                with self._write_tx() as conn:
                    # Tables first, then version check / migrations, then
                    # indexes.  That order lets later schema versions add a
                    # column and index in a migration without older code's
                    # index DDL failing before the migration can run.
                    for statement in _DDL_TABLES:
                        conn.execute(statement)
                    row = conn.execute(
                        f"SELECT value FROM {META_TABLE} WHERE key='schema_version'"
                    ).fetchone()
                    if row is None:
                        if not self._tables_have_columns(conn):
                            raise RuntimeError(
                                "数据库中存在同名但结构不兼容的变量标注表；请先备份并人工迁移，"
                                "本模块不会自动删除或改写旧表"
                            )
                        conn.execute(
                            f"INSERT OR REPLACE INTO {META_TABLE} (key, value) VALUES ('schema_version', ?)",
                            (str(SCHEMA_VERSION),),
                        )
                        version = SCHEMA_VERSION
                    else:
                        try:
                            version = int(row[0])
                        except (TypeError, ValueError) as exc:
                            raise RuntimeError("变量标注表的 schema_version 损坏") from exc
                    if version > SCHEMA_VERSION:
                        raise RuntimeError(
                            f"变量标注库版本 {version} 高于当前代码支持的 {SCHEMA_VERSION}；"
                            "请升级网关，本模块不会修改更高版本的库"
                        )
                    while version < SCHEMA_VERSION:
                        target = version + 1
                        steps = _MIGRATIONS.get(target)
                        if steps is None:
                            raise RuntimeError(f"缺少变量标注库 v{version} → v{target} 的迁移步骤")
                        for statement in steps:
                            conn.execute(statement)
                        version = target
                        conn.execute(
                            f"UPDATE {META_TABLE} SET value=? WHERE key='schema_version'",
                            (str(version),),
                        )
                    for statement in _DDL_INDEXES:
                        conn.execute(statement)
                    self._verify_schema(conn)
            except sqlite3.Error as exc:
                raise RuntimeError(f"无法建立变量标注表：{exc}") from exc

    @staticmethod
    def _tables_have_columns(conn):
        for table, expected in _EXPECTED_TABLES.items():
            try:
                rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
            except sqlite3.Error:
                return False
            names = {row[1] for row in rows}
            if not set(expected).issubset(names):
                return False
        return True

    @staticmethod
    def _verify_schema(conn):
        for table, expected in _EXPECTED_TABLES.items():
            rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
            names = {row[1] for row in rows}
            missing = [name for name in expected if name not in names]
            if missing:
                raise RuntimeError(
                    f"变量标注表 {table} 结构不兼容，缺少列：{', '.join(missing)}；"
                    "请备份后人工迁移"
                )

    def close(self):
        """Close only the calling thread's companion connection, if any.

        The Store's own ``store.db`` / the connection passed by the caller is
        never closed here; the owner remains responsible for it.
        """

        conn = getattr(self._local, "connection", None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            self._local.connection = None

    # Alias matching History's writer-thread API.
    release_thread_connection = close

    def _now(self):
        try:
            value = self._clock()
        except Exception as exc:  # pragma: no cover - defensive
            raise RuntimeError("clock 调用失败") from exc
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RuntimeError("clock 必须返回非负 epoch 毫秒")
        if isinstance(value, float):
            if not math.isfinite(value):
                raise RuntimeError("clock 必须返回非负 epoch 毫秒")
        if value < 0:
            raise RuntimeError("clock 必须返回非负 epoch 毫秒")
        return int(value)

    def _rows(self, sql, params=()):
        with self._lock:
            return self._conn().execute(sql, params).fetchall()

    @staticmethod
    def _load(conn, build_id, var_key):
        row = conn.execute(
            _SELECT + " WHERE build_id=? AND var_key=?", (build_id, var_key)
        ).fetchone()
        return _row_to_record(row) if row is not None else None

    @staticmethod
    def _next_revision(conn, build_id, var_key):
        row = conn.execute(
            f"SELECT COALESCE(MAX(revision), 0) FROM {REVISION_TABLE} WHERE build_id=? AND var_key=?",
            (build_id, var_key),
        ).fetchone()
        return int(row[0]) + 1

    @staticmethod
    def _record_history(conn, record, action, actor, recorded_at):
        conn.execute(
            f"INSERT INTO {REVISION_TABLE} ({', '.join(REVISION_COLUMNS)}) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                record["build_id"], record["var_key"], record["revision"], action,
                _json_dump(record), actor, recorded_at,
            ),
        )

    @staticmethod
    def _persist(conn, record):
        """Insert/replace the current row and its normalized tag index rows."""

        conn.execute(_UPSERT_SQL, _record_to_values(record))
        conn.execute(
            f"DELETE FROM {TAG_TABLE} WHERE build_id=? AND var_key=?",
            (record["build_id"], record["var_key"]),
        )
        if record["tags"]:
            conn.executemany(
                f"INSERT INTO {TAG_TABLE} ({', '.join(TAG_COLUMNS)}) VALUES (?, ?, ?, ?)",
                [
                    (record["build_id"], record["var_key"], tag, _tag_key(tag))
                    for tag in record["tags"]
                ],
            )

    # -- write operations ----------------------------------------------------

    def upsert(self, record, *, expected_revision=None, force=False):
        """Create or merge an annotation for ``(build_id, var_key)``.

        ``record`` is a mapping with ``build_id`` and ``var_key`` plus any of
        ``display_name``, ``description``, ``unit``, ``range``,
        ``enum_labels``, ``tags``, ``provenance``, ``confidence`` and
        ``author``.  Only fields present in the mapping are changed; absent
        fields keep their previous value on update.  ``None`` clears optional
        text/range, ``[]`` clears tags and ``{}`` clears enum labels.  A
        ``display_name``/``description``/``unit`` of whitespace is treated as
        ``None``.  Server-managed fields returned by ``get``/``list``
        (``created_at``, ``updated_at``, ``revision``) are accepted and ignored
        so a read record can be edited and written back safely.

        ``provenance`` defaults to ``manual`` on create and is sticky on update
        unless explicitly supplied.  ``code-ai`` requires a 0–1 ``confidence``.
        When provenance changes and the caller did not supply ``author`` (or
        ``confidence``), the old value is cleared instead of being misattributed
        to the previous author/source.

        ``expected_revision`` is an optional optimistic lock: ``0`` means
        "must not exist yet", ``n > 0`` means "current revision must be n".
        A mismatch raises :class:`AnnotationConflict` with code
        ``revision_mismatch``.  A ``manual`` annotation may be overwritten by
        anyone; ``code-ai`` cannot overwrite ``manual`` or ``imported``, and
        ``imported`` cannot overwrite ``manual`` unless ``force=True``
        (explicit user confirmation).  The returned dict is the stored record.
        """

        build_id, var_key, provided = _normalize_record_input(record)
        expected_revision = _validate_expected_revision(expected_revision)
        _require_bool(force, "force")

        with self._write_tx() as conn:
            existing = self._load(conn, build_id, var_key)
            current = existing["revision"] if existing is not None else 0
            if expected_revision is not None and expected_revision != current:
                raise AnnotationConflict(
                    _revision_message(expected_revision, current),
                    code="revision_mismatch", existing=existing,
                )
            now = self._now()
            fields = _merge_fields(existing, provided)
            _check_override(existing, fields["provenance"], force=force)
            if fields["provenance"] == "code-ai" and fields["confidence"] is None:
                raise AnnotationValidationError("provenance 为 code-ai 时必须保留 0–1 的 confidence")
            if not _has_content(fields):
                raise AnnotationValidationError("标注内容不能全为空；如需移除标注请调用 delete()")

            revision = self._next_revision(conn, build_id, var_key)
            if existing is not None and revision <= existing["revision"]:  # pragma: no cover
                revision = existing["revision"] + 1
            result = {
                "build_id": build_id, "var_key": var_key,
                "display_name": fields["display_name"],
                "description": fields["description"],
                "unit": fields["unit"],
                "range": fields["range"],
                "enum_labels": fields["enum_labels"],
                "tags": fields["tags"],
                "provenance": fields["provenance"],
                "confidence": fields["confidence"],
                "author": fields["author"],
                "created_at": existing["created_at"] if existing is not None else now,
                "updated_at": now,
                "revision": revision,
            }
            self._persist(conn, result)
            self._record_history(
                conn, result, "create" if existing is None else "update",
                result["author"], now,
            )
            return result

    def delete(self, build_id, var_key, *, expected_revision=None, author=None):
        """Remove an annotation and its tag index rows; never touches variables.

        Returns ``True`` if an annotation was removed and ``False`` if none
        existed (an absent annotation is not an error).  ``expected_revision``
        behaves like :meth:`upsert` (``None`` skips the check; ``0`` expects
        absence; a positive value must equal the current revision).  The
        deleted content is kept in the revision log as a ``delete`` entry, so
        the revision numbers continue monotonically if the annotation is
        recreated.  ``idx``/``state`` and any other table are not modified.
        """

        build_id = _required_key(build_id, "build_id", MAX_BUILD_ID)
        var_key = _required_key(var_key, "var_key", MAX_VAR_KEY)
        expected_revision = _validate_expected_revision(expected_revision)
        author = _optional_text(author, "author", MAX_AUTHOR)

        with self._write_tx() as conn:
            existing = self._load(conn, build_id, var_key)
            current = existing["revision"] if existing is not None else 0
            if expected_revision is not None and expected_revision != current:
                raise AnnotationConflict(
                    _revision_message(expected_revision, current),
                    code="revision_mismatch", existing=existing,
                )
            if existing is None:
                return False
            now = self._now()
            revision = self._next_revision(conn, build_id, var_key)
            conn.execute(
                f"INSERT INTO {REVISION_TABLE} ({', '.join(REVISION_COLUMNS)}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (build_id, var_key, revision, "delete", _json_dump(existing), author, now),
            )
            conn.execute(
                f"DELETE FROM {TAG_TABLE} WHERE build_id=? AND var_key=?", (build_id, var_key)
            )
            conn.execute(f"DELETE FROM {TABLE} WHERE build_id=? AND var_key=?", (build_id, var_key))
            return True

    def revisions(self, build_id, var_key):
        """Return the append-only revision log for one annotation, newest first.

        Each entry is ``{revision, action, snapshot, actor, recorded_at}``.
        ``action`` is ``create`` / ``update`` / ``delete`` / ``restore``.
        ``snapshot`` is the annotation state produced by that action; for a
        ``delete`` entry it is the annotation content that was removed and its
        inner ``revision`` is the last live revision.  Snapshots are history,
        not current state.
        """

        build_id = _required_key(build_id, "build_id", MAX_BUILD_ID)
        var_key = _required_key(var_key, "var_key", MAX_VAR_KEY)
        rows = self._rows(
            _REVISION_SELECT + " WHERE build_id=? AND var_key=? ORDER BY revision DESC",
            (build_id, var_key),
        )
        result = []
        for row in rows:
            data = dict(zip(REVISION_COLUMNS, row))
            try:
                snapshot = json.loads(data["snapshot_json"])
            except (TypeError, ValueError) as exc:
                raise RuntimeError(
                    f"修订快照损坏：{data['build_id']}/{data['var_key']} r{data['revision']}"
                ) from exc
            if not isinstance(snapshot, dict):
                raise RuntimeError(
                    f"修订快照损坏：{data['build_id']}/{data['var_key']} r{data['revision']}"
                )
            result.append({
                "revision": data["revision"], "action": data["action"],
                "snapshot": snapshot, "actor": data["actor"],
                "recorded_at": data["recorded_at"],
            })
        return result

    def restore(self, build_id, var_key, revision, *, expected_revision=None,
                force=False, author=None):
        """Restore the annotation content recorded at a previous positive revision.

        Restoring is an explicit, human-triggered rollback: it writes a new
        revision whose content comes from the target snapshot (including the
        snapshot's provenance/confidence).  If that would replace a current
        ``manual`` annotation with ``code-ai``/``imported`` content (or an
        ``imported`` annotation with ``code-ai``), ``force=True`` is required
        after user confirmation, mirroring :meth:`upsert`'s override rules.
        ``delete`` entries cannot be restored as content; use :meth:`delete`
        to remove the current annotation.  Restoring after a delete recreates
        the annotation with the next monotonic revision.
        """

        build_id = _required_key(build_id, "build_id", MAX_BUILD_ID)
        var_key = _required_key(var_key, "var_key", MAX_VAR_KEY)
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            raise AnnotationValidationError("revision 必须是正整数")
        expected_revision = _validate_expected_revision(expected_revision)
        _require_bool(force, "force")
        author = _optional_text(author, "author", MAX_AUTHOR)

        with self._write_tx() as conn:
            existing = self._load(conn, build_id, var_key)
            current = existing["revision"] if existing is not None else 0
            if expected_revision is not None and expected_revision != current:
                raise AnnotationConflict(
                    _revision_message(expected_revision, current),
                    code="revision_mismatch", existing=existing,
                )
            row = conn.execute(
                f"SELECT action, snapshot_json FROM {REVISION_TABLE} "
                "WHERE build_id=? AND var_key=? AND revision=?",
                (build_id, var_key, revision),
            ).fetchone()
            if row is None:
                raise AnnotationValidationError(f"找不到修订版本：{revision}")
            if row[0] == "delete":
                raise AnnotationValidationError("不能恢复到删除版本；如需删除标注请调用 delete()")
            try:
                snapshot = json.loads(row[1])
                fields = _fields_from_snapshot(snapshot)
            except (TypeError, ValueError) as exc:
                raise RuntimeError(f"修订快照损坏：{build_id}/{var_key} r{revision}") from exc
            _check_override(existing, fields["provenance"], force=force)

            now = self._now()
            new_revision = self._next_revision(conn, build_id, var_key)
            if existing is not None and new_revision <= existing["revision"]:  # pragma: no cover
                new_revision = existing["revision"] + 1
            result = {
                "build_id": build_id, "var_key": var_key,
                "display_name": fields["display_name"],
                "description": fields["description"],
                "unit": fields["unit"],
                "range": fields["range"],
                "enum_labels": fields["enum_labels"],
                "tags": fields["tags"],
                "provenance": fields["provenance"],
                "confidence": fields["confidence"],
                "author": author if author is not None else fields["author"],
                "created_at": existing["created_at"] if existing is not None else now,
                "updated_at": now,
                "revision": new_revision,
            }
            self._persist(conn, result)
            self._record_history(conn, result, "restore", author, now)
            return result

    # -- read operations -----------------------------------------------------

    def get(self, build_id, var_key):
        """Return one annotation record, or ``None`` when it is not annotated."""

        build_id = _required_key(build_id, "build_id", MAX_BUILD_ID)
        var_key = _required_key(var_key, "var_key", MAX_VAR_KEY)
        with self._lock:
            row = self._conn().execute(
                _SELECT + " WHERE build_id=? AND var_key=?", (build_id, var_key)
            ).fetchone()
        return _row_to_record(row) if row is not None else None

    def existing_keys(self, build_id, keys):
        """Fetch only current keys. Do not expose other annotations to a provider."""
        build_id = _required_key(build_id, "build_id", MAX_BUILD_ID)
        found = set()
        with self._lock:
            conn = self._conn()
            for start in range(0, len(keys), 400):
                batch = keys[start:start + 400]
                marks = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f"SELECT var_key FROM {TABLE} WHERE build_id=? AND var_key IN ({marks})",
                    (build_id, *batch),
                )
                found.update(key for key, in rows)
        return found

    def list(self, build_id=None, *, tag=None, provenance=None, limit=None, offset=0):
        """List annotations, optionally filtered by build / exact tag / provenance.

        Without ``limit`` all matching rows are returned (ordered by
        ``updated_at`` descending, then build/var key).  ``tag`` is an exact,
        case-insensitive tag match; see :meth:`search` for query/file/paging.
        """

        if build_id is not None:
            build_id = _required_key(build_id, "build_id", MAX_BUILD_ID)
        tag_key = _normalize_tag_filter(tag) if tag is not None else None
        if provenance is not None:
            provenance = _normalize_provenance(provenance)
        limit = _validate_limit(limit, default=None, allow_none=True)
        offset = _validate_offset(offset)

        clauses, params = [], []
        if build_id is not None:
            clauses.append("a.build_id=?")
            params.append(build_id)
        if provenance is not None:
            clauses.append("a.provenance=?")
            params.append(provenance)
        if tag_key is not None:
            clauses.append(
                f"EXISTS (SELECT 1 FROM {TAG_TABLE} t WHERE t.build_id=a.build_id "
                "AND t.var_key=a.var_key AND t.tag_key=?)"
            )
            params.append(tag_key)
        sql = _SELECT_ALIASED
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += _ORDER
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        elif offset:
            sql += " LIMIT -1 OFFSET ?"
            params.append(offset)
        rows = self._rows(sql, params)
        return [_row_to_record(row) for row in rows]

    def search(self, query=None, *, build_id=None, var_key=None, tag=None, file=None,
               provenance=None, limit=50, offset=0):
        """Search annotations by free text, exact tag, file, key and/or provenance.

        ``query`` is a case-insensitive substring search over var key, display
        name, description, unit, tags, enum labels and the variable metadata
        read (read-only) from the Store's ``idx`` table: name, file, type and
        scope.  Whitespace-separated terms are ANDed.  ``file`` is a
        case-insensitive substring match on the indexed project-relative file
        path (``\\`` and ``/`` are equivalent); annotations whose build has no
        index / whose var key is not in the index cannot match a ``file``
        filter.  Orphan annotations still appear without a file filter with
        ``variable: null``.  ``var_key`` is an exact, parameterized SQL filter
        on the annotation key (combined with all other filters before
        ``limit``/``offset`` are applied); leading/trailing whitespace is
        stripped and empty / internal-whitespace / control-character / >256
        character keys are rejected like every other key.

        Returns ``{"items": [{"annotation": record, "variable": {...}|None}],
        "total": n, "limit": l, "offset": o, "has_more": bool}``.  Results are
        ordered by ``updated_at`` descending, then build/var key.  Nothing is
        written; ``idx`` is only read.
        """

        if build_id is not None:
            build_id = _required_key(build_id, "build_id", MAX_BUILD_ID)
        if var_key is not None:
            var_key = _required_key(var_key, "var_key", MAX_VAR_KEY)
        if query is not None and not isinstance(query, str):
            raise AnnotationValidationError("query 必须是字符串或 null")
        tokens = (query or "").casefold().split()
        if len(query or "") > 1000:
            raise AnnotationValidationError("query 超过 1000 字符限制")
        tag_key = _normalize_tag_filter(tag) if tag is not None else None
        if provenance is not None:
            provenance = _normalize_provenance(provenance)
        file_filter = None
        if file is not None:
            file_filter = _optional_text(file, "file", 1024)
            if file_filter is None:
                raise AnnotationValidationError("file 必须是非空字符串或 null")
            file_filter = _portable_file(file_filter)
        limit = _validate_limit(limit, default=50)
        offset = _validate_offset(offset)

        clauses, params = [], []
        if build_id is not None:
            clauses.append("a.build_id=?")
            params.append(build_id)
        if var_key is not None:
            clauses.append("a.var_key=?")
            params.append(var_key)
        if provenance is not None:
            clauses.append("a.provenance=?")
            params.append(provenance)
        if tag_key is not None:
            clauses.append(
                f"EXISTS (SELECT 1 FROM {TAG_TABLE} t WHERE t.build_id=a.build_id "
                "AND t.var_key=a.var_key AND t.tag_key=?)"
            )
            params.append(tag_key)
        sql = _SELECT_ALIASED
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += _ORDER

        with self._lock:
            conn = self._conn()
            rows = conn.execute(sql, params).fetchall()
            index_cache = {}

            def variables_for(key):
                if key not in index_cache:
                    index_cache[key] = _load_index_map(conn, key)
                return index_cache[key]

            matches = []
            for row in rows:
                record = _row_to_record(row)
                variable = variables_for(record["build_id"]).get(record["var_key"])
                if file_filter is not None:
                    indexed_file = variable.get("file") if variable else None
                    if not isinstance(indexed_file, str) or file_filter not in _portable_file(indexed_file):
                        continue
                if tokens and not _match_query(_haystack(record, variable), tokens):
                    continue
                matches.append((record, variable))

        total = len(matches)
        page = matches[offset:offset + limit]
        items = [{"annotation": record, "variable": variable} for record, variable in page]
        return {
            "items": items, "total": total, "limit": limit, "offset": offset,
            "has_more": offset + len(page) < total,
        }

    # -- history / LOG enrichment helpers ------------------------------------

    def annotations_for(self, build_id, var_keys):
        """Return ``{var_key: annotation}`` for existing annotations of a build.

        Convenience for history/LOG enrichment: missing or invalid keys are
        simply absent from the result.  Read-only.
        """

        build_id = _required_key(build_id, "build_id", MAX_BUILD_ID)
        if isinstance(var_keys, (str, bytes)) or not isinstance(var_keys, Iterable):
            raise AnnotationValidationError("var_keys 必须是 var_key 的可迭代对象")
        keys, seen = [], set()
        for item in var_keys:
            key = _required_key(item, "var_key", MAX_VAR_KEY)
            if key not in seen:
                seen.add(key)
                keys.append(key)
        result = {}
        if not keys:
            return result
        with self._lock:
            conn = self._conn()
            for start in range(0, len(keys), 400):
                chunk = keys[start:start + 400]
                placeholders = ", ".join("?" for _ in chunk)
                rows = conn.execute(
                    _SELECT + f" WHERE build_id=? AND var_key IN ({placeholders})",
                    (build_id, *chunk),
                ).fetchall()
                for row in rows:
                    record = _row_to_record(row)
                    result[record["var_key"]] = record
        return result

    def enrich_items(self, build_id, items, *, var_key_field="var_key",
                     target_field="annotation", fields=None):
        """Return copies of history/LOG items with their current annotation attached.

        Each item mapping is copied and gets ``target_field`` set to the
        matching annotation record (or ``None`` when there is no annotation /
        no var key).  ``fields`` optionally projects the annotation to a subset
        of record keys (for example ``["tags", "display_name", "unit"]`` for a
        thin event payload).  Inputs are not mutated and nothing is written;
        the caller supplies the build id of the recording session/event so that
        annotations from a different firmware build are never mixed in.
        """

        build_id = _required_key(build_id, "build_id", MAX_BUILD_ID)
        if not isinstance(var_key_field, str) or not var_key_field:
            raise AnnotationValidationError("var_key_field 必须是非空字符串")
        if not isinstance(target_field, str) or not target_field:
            raise AnnotationValidationError("target_field 必须是非空字符串")
        projection = None
        if fields is not None:
            if isinstance(fields, (str, bytes)) or not isinstance(fields, (list, tuple)):
                raise AnnotationValidationError("fields 必须是字段名数组或 null")
            projection = []
            for name in fields:
                if not isinstance(name, str) or name not in RECORD_KEYS:
                    raise AnnotationValidationError(f"未知标注字段：{name}")
                if name not in projection:
                    projection.append(name)
        if isinstance(items, (str, bytes, Mapping)) or not isinstance(items, Iterable):
            raise AnnotationValidationError("items 必须是条目映射的列表")
        items = list(items)
        for item in items:
            if not isinstance(item, Mapping):
                raise AnnotationValidationError("items 的每一项都必须是映射对象")

        keys = []
        for item in items:
            key = item.get(var_key_field)
            if not isinstance(key, str) or not key.strip():
                continue
            try:
                keys.append(_required_key(key, "var_key", MAX_VAR_KEY))
            except AnnotationValidationError:
                continue
        by_key = self.annotations_for(build_id, keys)

        result = []
        for item in items:
            copy = dict(item)
            key = copy.get(var_key_field)
            record = by_key.get(key) if isinstance(key, str) else None
            if record is not None and projection is not None:
                record = {name: record[name] for name in projection}
            copy[target_field] = record
            result.append(copy)
        return result

    # -- AI candidate boundary ------------------------------------------------

    def suggest_from_source(self, var, source_text, *, provider=None):
        """See :func:`suggest_from_source`; candidates are never persisted."""

        return suggest_from_source(var, source_text, provider=provider)


def _match_query(haystack, tokens):
    for token in tokens:
        if not any(_token_matches_part(token, part) for part in haystack):
            return False
    return True


_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def _token_matches_part(token, part):
    """Substring match; CJK tokens also match as an in-order subsequence.

    This lets a query such as "左轮速度" find a display name "左轮实际速度"
    while ASCII tokens remain plain substring matches.
    """

    if token in part:
        return True
    if not _CJK_RE.search(token):
        return False
    remaining = iter(part)
    return all(char in remaining for char in token)


def _normalize_record_input(record):
    if not isinstance(record, Mapping):
        raise AnnotationValidationError("标注必须是映射对象")
    unknown = [str(name) for name in record if name not in _INPUT_KEYS]
    if unknown:
        raise AnnotationValidationError("未知字段：" + "、".join(sorted(unknown)))
    build_id = _required_key(record.get("build_id"), "build_id", MAX_BUILD_ID)
    var_key = _required_key(record.get("var_key"), "var_key", MAX_VAR_KEY)
    provided = {}
    for field in ANNOTATION_FIELDS:
        if field in record:
            provided[field] = _normalize_field(field, record[field])
    return build_id, var_key, provided


def _merge_fields(existing, provided):
    fields = _default_fields()
    if existing is not None:
        for name in ANNOTATION_FIELDS:
            fields[name] = existing[name]
    provenance_given = "provenance" in provided
    confidence_given = "confidence" in provided
    author_given = "author" in provided
    for name, value in provided.items():
        fields[name] = value
    old_provenance = existing["provenance"] if existing is not None else None
    if existing is None:
        if not provenance_given:
            fields["provenance"] = "manual"
    elif provenance_given and fields["provenance"] != old_provenance:
        # A new source must not inherit the previous source's confidence or
        # author unless the caller explicitly provides them.
        if not confidence_given:
            fields["confidence"] = None
        if not author_given:
            fields["author"] = None
    return fields


def _check_override(existing, new_provenance, *, force):
    if existing is None or force:
        return
    old = existing["provenance"]
    if old == "manual" and new_provenance in ("code-ai", "imported"):
        label = "AI 推断" if new_provenance == "code-ai" else "导入内容"
        raise AnnotationConflict(
            f"当前是人工标注（manual），{label}不能自动覆盖；"
            "如确需覆盖请由用户确认后传 force=true",
            code="provenance_protected", existing=existing,
        )
    if old == "imported" and new_provenance == "code-ai":
        raise AnnotationConflict(
            "当前是导入标注（imported），AI 推断不能自动覆盖；"
            "如确需覆盖请由用户确认后传 force=true",
            code="provenance_protected", existing=existing,
        )


def _revision_message(expected, current):
    if expected == 0:
        return f"期望新建标注（版本 0），但当前已存在版本 {current}；请重新加载后再保存"
    return f"标注已被其他操作修改：期望版本 {expected}，当前版本 {current}；请重新加载后再保存"


def _fields_from_snapshot(snapshot):
    if not isinstance(snapshot, Mapping):
        raise AnnotationValidationError("修订快照必须是映射对象")
    fields = _default_fields()
    for name in ANNOTATION_FIELDS:
        if name in snapshot:
            fields[name] = _normalize_field(name, snapshot[name])
    if fields["provenance"] == "code-ai" and fields["confidence"] is None:
        raise AnnotationValidationError("修订快照中的 code-ai 标注缺少 confidence")
    if not _has_content(fields):
        raise AnnotationValidationError("修订快照中的标注内容为空")
    return fields


__all__ = [
    "VariableAnnotations", "AnnotationError", "AnnotationValidationError",
    "AnnotationConflict", "suggest_from_source", "heuristic_provider",
    "TABLE", "TAG_TABLE", "REVISION_TABLE", "META_TABLE", "COLUMNS",
    "RECORD_KEYS", "TAG_COLUMNS", "REVISION_COLUMNS", "SCHEMA", "SCHEMA_VERSION",
    "PROVENANCES",
    "ANNOTATION_FIELDS", "MAX_LIMIT", "MAX_SOURCE_TEXT",
]
