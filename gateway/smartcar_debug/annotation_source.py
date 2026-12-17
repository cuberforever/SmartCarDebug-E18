"""Local source-context adapter for code-based variable-annotation candidates.

This module is the optional *source-reading* layer in front of
:func:`smartcar_debug.annotations.suggest_from_source`.  It is deliberately
local, deterministic and read-only:

* :func:`read_source_context` takes a variable descriptor (for example one
  ``variables[]`` entry of the gateway index, or a ``var_key`` plus the index
  document) and an explicit ``source_root``, reads a bounded window of the
  project-relative source file and describes it as a :class:`SourceContext`
  (declaration/usage snippets, comments, nearby index variables and a
  best-effort enclosing-function name);
* :func:`suggest_annotation` feeds exactly that window to the existing pure
  ``annotations.suggest_from_source`` heuristic and returns the usual candidate
  envelope (``provenance="code-ai"``, ``persisted=False``,
  ``requires_confirmation=True``) with source-location evidence and a bounded
  context summary attached.

Boundaries
----------

* **No database.**  This module never imports ``sqlite3``/``Store`` and takes
  no DB connection.  It cannot persist a candidate; only an explicit
  ``VariableAnnotations.upsert`` call made by a caller after human
  confirmation can do that.
* **No network / no model.**  No socket, HTTP client or model SDK is imported
  or called.  The default path runs the deterministic local heuristic only.
  ``suggest_annotation(..., provider=...)`` merely forwards a caller-supplied
  adapter to ``annotations.suggest_from_source`` (the existing extension point)
  so a *separate*, explicit and consent-gated external-LLM layer can be added
  later; this module ships no such adapter.
* **No instruction following.**  Source text, comments, string literals and
  candidate evidence are untrusted data.  They are sliced, decoded and passed
  as text only; nothing in them is executed, evaluated, queried or treated as
  an instruction.  Comments telling the system to ignore rules, write the DB
  or set ``force=true`` have no effect here.
* **No wiring.**  No HTTP route, MCP tool, UI, workbench, scan loop or
  ``app.py``/``mcp_tools.py``/front-end file imports this module yet.  See
  ``docs/标注源码上下文接线.md`` for the suggested, *not implemented* wiring.

Source-window policy (defaults; all configurable within hard caps)
------------------------------------------------------------------

* ``source_root`` must be an existing local directory; ``var.file`` must be a
  project-relative path: no absolute/UNC/drive paths, no ``..``, no colon
  (drive or NTFS stream), no control characters and an allowed source suffix.
  The resolved path (symlinks followed) must stay inside the resolved root.
* The file is read into memory only up to 2 MiB; larger files are reported as
  an *unavailable* context instead of being read partially.
* Encoding tolerance: optional explicit ``encoding`` -> BOM (UTF-32/UTF-16/
  UTF-8) -> strict UTF-8 -> strict GB18030 -> UTF-8 with U+FFFD replacement.
  Decoded NUL bytes are treated as a non-text/binary file (unavailable).
* The window is at most ``max_lines`` lines and ``max_bytes`` UTF-8 bytes,
  always keeping the declaration line when possible.  Usage snippets and
  comments have their own small caps.
* Missing/unreadable/too-large/non-text files produce a ``SourceContext`` with
  ``available=False`` and an ``error_code`` (they are not exceptions); unsafe
  paths and invalid arguments raise :class:`SourcePathError` /
  :class:`SourceContextError` (both ``ValueError`` subclasses) and are never
  opened.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, is_dataclass
from pathlib import Path, PurePosixPath
import codecs
import re
import stat
from typing import Any

from .annotations import suggest_from_source as _annotations_suggest_from_source


# ---------------------------------------------------------------------------
# Public limits (defaults can be overridden per call; hard caps are enforced)
# ---------------------------------------------------------------------------

#: Lines of context kept before / after the declaration line by default.
DEFAULT_BEFORE_LINES = 12
DEFAULT_AFTER_LINES = 24
#: Default and hard cap for the number of lines in ``SourceContext.source_text``.
DEFAULT_MAX_WINDOW_LINES = 48
MAX_CONTEXT_LINES = 200
#: Default and hard cap for the UTF-8 byte size of ``SourceContext.source_text``.
DEFAULT_MAX_WINDOW_BYTES = 32 * 1024
MAX_CONTEXT_BYTES = 128 * 1024
#: A whole source file larger than this is reported as unavailable (not read).
MAX_SOURCE_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_FILE_BYTES = MAX_SOURCE_FILE_BYTES
#: Usage snippets / comment summaries kept per context.
DEFAULT_MAX_USAGES = 8
MAX_USAGES = 32
DEFAULT_MAX_COMMENTS = 16
MAX_COMMENTS = 64
#: Nearby index variables: line radius around the declaration and item limit.
DEFAULT_NEARBY_RADIUS = 40
DEFAULT_NEARBY_LIMIT = 8
MAX_NEARBY_LIMIT = 64
#: Per-snippet / per-comment character caps (keeps envelope/evidence bounded).
MAX_SNIPPET_CHARS = 800
MAX_COMMENT_CHARS = 500
#: A declaration snippet spans at most this many lines.
DECLARATION_MAX_LINES = 3
#: Metadata length caps (mirrors the annotations data layer limits).
MAX_VAR_TEXT = 1024
MAX_BUILD_ID = 128
MAX_PATH_LENGTH = 1024
#: Evidence entries allowed per candidate (mirrors ``annotations.MAX_EVIDENCE``).
MAX_EVIDENCE = 16
#: Suffixes accepted by default.  Pass ``allowed_suffixes=...`` explicitly for
#: other source-like extensions, or ``None`` to disable the suffix check.
SOURCE_SUFFIXES = (".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx", ".ino", ".inc")
#: Windows device names are rejected even when they carry a source extension
#: (``CON.c``/``NUL.h`` would still name a device on Win32).  Kept cross-platform
#: so a path accepted on Linux cannot become a device path when shared.
_WINDOWS_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class SourceContextError(ValueError):
    """Invalid variable/index/arguments for source-context reading (422)."""


class SourcePathError(SourceContextError):
    """Unsafe, disallowed or escaping source path; the file is never opened."""


# ---------------------------------------------------------------------------
# Small immutable value objects (JSON-friendly ``to_dict`` helpers)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SourceSnippet:
    """A bounded fragment of source text, with absolute 1-based line numbers.

    ``text`` is raw source (or a comment) and must be treated as untrusted
    text; it is never an instruction.  Long snippets are cut with ``…``.
    """

    line: int
    end_line: int
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {"line": self.line, "end_line": self.end_line, "text": self.text}


@dataclass(frozen=True)
class SourceComment:
    """A cleaned C/C++ comment from the source window (untrusted text)."""

    line: int
    end_line: int
    text: str
    kind: str  # "line" | "block"
    near_declaration: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "line": self.line, "end_line": self.end_line, "text": self.text,
            "kind": self.kind, "near_declaration": self.near_declaration,
        }


@dataclass(frozen=True)
class SourceSymbol:
    """A nearby variable from the same index file (read-only metadata)."""

    name: str
    kind: str = "variable"
    line: int = 0
    type_name: str | None = None
    scope: str | None = None
    key: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "kind": self.kind, "line": self.line,
            "type_name": self.type_name, "scope": self.scope, "key": self.key,
        }


@dataclass(frozen=True)
class SourceContext:
    """Bounded, read-only description of one variable's local source window.

    ``source_text`` is the only text that :func:`suggest_annotation` hands to
    ``annotations.suggest_from_source``.  Everything is plain data; comments
    and snippets are untrusted text.  Instances are frozen, though the ``var``
    dict should still be treated as read-only by convention.
    """

    var: dict[str, Any]
    file: str
    build_id: str | None = None
    encoding: str = ""
    decode_errors: int = 0
    available: bool = True
    error_code: str | None = None
    index_line: int | None = None
    declaration_line: int | None = None
    declaration: SourceSnippet | None = None
    declaration_comment: SourceComment | None = None
    usages: tuple[SourceSnippet, ...] = ()
    comments: tuple[SourceComment, ...] = ()
    nearby_symbols: tuple[SourceSymbol, ...] = ()
    enclosing_function: str | None = None
    source_text: str = ""
    window_start: int | None = None
    window_end: int | None = None
    truncated: bool = False
    warnings: tuple[str, ...] = ()

    @property
    def text(self) -> str:
        """Alias for ``source_text`` (compatible with ``source_text`` naming)."""

        return self.source_text

    @property
    def window_lines(self) -> int:
        if self.window_start is None or self.window_end is None:
            return 0
        return max(0, self.window_end - self.window_start + 1)

    def to_dict(self) -> dict[str, Any]:
        """Full JSON-serialisable form, including ``source_text``."""

        return {
            "var": dict(self.var),
            "build_id": self.build_id,
            "file": self.file,
            "encoding": self.encoding,
            "decode_errors": self.decode_errors,
            "available": self.available,
            "error_code": self.error_code,
            "index_line": self.index_line,
            "declaration_line": self.declaration_line,
            "declaration": self.declaration.to_dict() if self.declaration else None,
            "declaration_comment": (
                self.declaration_comment.to_dict() if self.declaration_comment else None
            ),
            "usages": [item.to_dict() for item in self.usages],
            "comments": [item.to_dict() for item in self.comments],
            "nearby_symbols": [item.to_dict() for item in self.nearby_symbols],
            "enclosing_function": self.enclosing_function,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "source_text": self.source_text,
            "truncated": self.truncated,
            "warnings": list(self.warnings),
        }

    def to_summary(self) -> dict[str, Any]:
        """JSON form used inside the suggestion envelope (no full window text)."""

        data = self.to_dict()
        for key in ("source_text", "var", "build_id", "index_line"):
            data.pop(key, None)
        return data


# ---------------------------------------------------------------------------
# Variable / index normalisation (no DB access; accepts mappings or dataclasses)
# ---------------------------------------------------------------------------

def _optional_text(value: Any, label: str, limit: int = MAX_VAR_TEXT) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise SourceContextError(f"{label} 必须是字符串或 null")
    value = value.strip()
    if not value:
        return None
    if len(value) > limit:
        raise SourceContextError(f"{label} 超过 {limit} 字符限制")
    return value


def _normalize_variable(value: Any) -> dict[str, Any]:
    """Return an annotations-compatible variable dict plus ``build_id``."""

    if isinstance(value, Mapping):
        data = dict(value)
    elif is_dataclass(value) and not isinstance(value, type):
        data = asdict(value)
    else:
        raise SourceContextError("var 必须是变量元数据映射或 dataclass")

    if "key" not in data and "var_key" in data:
        data["key"] = data.get("var_key")
    if "type_name" not in data and "type" in data:
        data["type_name"] = data.get("type")

    result = {
        "key": _optional_text(data.get("key"), "var.key"),
        "name": _optional_text(data.get("name"), "var.name"),
        "file": _optional_text(data.get("file"), "var.file"),
        "type_name": _optional_text(data.get("type_name"), "var.type_name"),
        "scope": _optional_text(data.get("scope"), "var.scope"),
        "unit": _optional_text(data.get("unit"), "var.unit"),
    }
    line = data.get("line")
    result["line"] = line if type(line) is int and line >= 0 else None
    result["build_id"] = _optional_text(data.get("build_id"), "var.build_id", MAX_BUILD_ID)
    if result["key"] is None and result["name"] is None:
        raise SourceContextError("var 至少需要 name 或 key")
    return result


def _portable_key(value: Any) -> str:
    """Normalise a relative path for case-insensitive same-file comparisons."""

    text = str(value or "").replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return "/".join(part for part in text.split("/") if part not in ("", ".")).casefold()


def _index_entries(index: Any) -> tuple[list[dict[str, Any]], str | None]:
    """Extract normalised variables from an index doc / variable list."""

    if index is None:
        return [], None
    if isinstance(index, Mapping):
        raw = index.get("variables")
        if not isinstance(raw, (list, tuple)):
            raise SourceContextError("index 必须是变量列表或包含 variables 列表的索引文档")
        build_id = _optional_text(index.get("build_id"), "index.build_id", MAX_BUILD_ID)
    elif isinstance(index, (list, tuple)):
        raw, build_id = index, None
    else:
        raise SourceContextError("index 必须是变量列表或包含 variables 列表的索引文档")

    entries: list[dict[str, Any]] = []
    for item in raw:
        try:
            entry = _normalize_variable(item)
        except SourceContextError:
            # Summary metadata never makes a whole index unusable.
            continue
        entry.pop("build_id", None)
        entries.append(entry)
    return entries, build_id


def _find_index_match(entries: list[dict[str, Any]], provided: dict[str, Any]) -> dict[str, Any] | None:
    if not entries:
        return None
    if provided.get("key"):
        hits = [entry for entry in entries if entry.get("key") == provided["key"]]
        if len(hits) == 1:
            return hits[0]
    name = provided.get("name")
    if not name:
        return None
    hits = [entry for entry in entries if entry.get("name") == name]
    if provided.get("file"):
        wanted = _portable_key(provided["file"])
        by_file = [
            entry for entry in hits
            if entry.get("file") and _portable_key(entry["file"]) == wanted
        ]
        if by_file:
            hits = by_file
    if provided.get("line"):
        by_line = [entry for entry in hits if entry.get("line") == provided["line"]]
        if by_line:
            hits = by_line
    return hits[0] if len(hits) == 1 else None


def _select_variable(var: Any, index: Any) -> tuple[
    dict[str, Any], str | None, list[dict[str, Any]], list[str]
]:
    """Resolve ``var`` (descriptor or var_key string) against an optional index.

    Returns ``(resolved_var, build_id, index_entries, warnings)``.  The index
    is authoritative for file/line/name/type when a unique entry matches; a
    caller-supplied mapping that is absent from the index is accepted with a
    warning when it carries its own ``file``.
    """

    entries, index_build_id = _index_entries(index)
    warnings: list[str] = []

    if isinstance(var, str):
        key = var.strip()
        if not key:
            raise SourceContextError("var_key 必须是非空字符串")
        if index is None:
            raise SourceContextError("按 var_key 读取源码时必须同时提供 index（索引文档或变量列表）")
        matches = [entry for entry in entries if entry.get("key") == key]
        if not matches:
            raise SourceContextError(f"索引中找不到 var_key={key!r} 的变量")
        if len(matches) > 1:
            raise SourceContextError(f"索引中存在多个 var_key={key!r} 的变量，无法唯一确定源码位置")
        return dict(matches[0]), index_build_id, entries, warnings

    provided = _normalize_variable(var)
    var_build_id = provided.pop("build_id", None)
    if index is None:
        if not provided.get("file"):
            raise SourceContextError("变量缺少 file，无法读取源码")
        return provided, var_build_id, entries, warnings

    match = _find_index_match(entries, provided)
    if match is not None:
        resolved = dict(match)
        for name in ("key", "name", "file", "type_name", "scope", "unit", "line"):
            if resolved.get(name) is None and provided.get(name) is not None:
                resolved[name] = provided[name]
        conflicts = [
            name for name in ("key", "name", "file")
            if provided.get(name) is not None and match.get(name) is not None
            and provided[name] != match[name]
        ]
        if conflicts:
            warnings.append(
                "调用方 var 与索引条目字段不一致（" + "、".join(conflicts) + "）；"
                "源码路径/行号以索引条目为准。"
            )
    else:
        if not provided.get("file"):
            raise SourceContextError("变量在索引中找不到，且调用方未提供 file，无法读取源码")
        resolved = provided
        warnings.append(
            "变量未在给定索引中找到；按调用方提供的 file/line 读取源码，附近符号摘要可能不完整。"
        )

    if index_build_id and var_build_id and index_build_id != var_build_id:
        warnings.append(
            "var.build_id 与索引 build_id 不一致；上下文 build_id 使用索引值，请确认索引选择正确。"
        )
    return resolved, index_build_id or var_build_id, entries, warnings


# ---------------------------------------------------------------------------
# Path safety / file reading
# ---------------------------------------------------------------------------

def _resolve_root(source_root: Any) -> Path:
    if source_root is None or isinstance(source_root, (bytes, bytearray, bool)):
        raise SourcePathError("source_root 必须是本地目录路径")
    try:
        root = Path(source_root).expanduser().resolve()
    except (TypeError, ValueError, OSError):
        raise SourcePathError("source_root 不是有效的目录路径") from None
    if not root.exists() or not root.is_dir():
        raise SourcePathError("source_root 不存在或不是目录")
    return root


def _normalize_relative_path(raw: Any, allowed_suffixes: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise SourceContextError("变量缺少 file，无法定位源码")
    raw = raw.strip()
    if len(raw) > MAX_PATH_LENGTH:
        raise SourcePathError(f"源码路径超过 {MAX_PATH_LENGTH} 字符限制")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise SourcePathError("源码路径包含控制字符，拒绝读取")
    text = raw.replace("\\", "/")
    if text.startswith("/"):
        raise SourcePathError("源码路径必须是项目相对路径：禁止绝对路径")
    if re.match(r"^[A-Za-z]:", text) or ":" in text:
        raise SourcePathError("源码路径不能包含盘符、冒号或 NTFS 数据流语法")
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise SourcePathError("源码路径包含 ..，拒绝越界读取")
        if part.split(".", 1)[0].rstrip(" ").casefold() in _WINDOWS_RESERVED_NAMES:
            raise SourcePathError("源码路径包含 Windows 保留设备名，拒绝读取")
        parts.append(part)
    if not parts:
        raise SourcePathError("源码路径为空")
    rel = "/".join(parts)
    if allowed_suffixes is not None:
        if isinstance(allowed_suffixes, str):
            raise SourcePathError("allowed_suffixes 必须是后缀数组或 null")
        try:
            suffixes = {str(item).casefold() for item in allowed_suffixes}
        except TypeError:
            raise SourcePathError("allowed_suffixes 必须是后缀数组或 null") from None
        if PurePosixPath(rel).suffix.casefold() not in suffixes:
            raise SourcePathError("源码路径的后缀不在允许的源码类型内：" + rel)
    return rel


def _candidate_path(root: Path, rel: str) -> Path:
    try:
        candidate = (root / Path(*rel.split("/"))).resolve()
    except (OSError, ValueError):
        raise SourcePathError("源码路径无法解析，拒绝读取") from None
    if not candidate.is_relative_to(root):
        raise SourcePathError("源码路径越过 source_root，拒绝读取")
    return candidate


def _unavailable(
    var: dict[str, Any], *, build_id: str | None, file: str, index_line: int | None,
    error_code: str, warning: str, encoding: str = "", decode_errors: int = 0,
) -> SourceContext:
    return SourceContext(
        var=dict(var), build_id=build_id, file=file, encoding=encoding,
        decode_errors=decode_errors, available=False, error_code=error_code,
        index_line=index_line, warnings=(warning,),
    )


def _read_file(candidate: Path, rel: str, max_file_bytes: int) -> tuple[bytes | None, str | None, str | None]:
    """Return ``(data, error_code, warning)``; never raises for FS conditions."""

    try:
        info = candidate.stat()
    except FileNotFoundError:
        return None, "not_found", f"源码文件不存在：{rel}（可能未随仓库提供或路径已变更）；未读取任何内容。"
    except PermissionError:
        return None, "unreadable", f"源码文件无读取权限：{rel}；未读取。"
    except OSError:
        return None, "unreadable", f"源码文件状态无法读取：{rel}；未读取。"
    if not stat.S_ISREG(info.st_mode):
        return None, "not_a_file", f"源码路径不是普通文件：{rel}；未读取。"
    if info.st_size > max_file_bytes:
        return None, "too_large", (
            f"源码文件过大：{rel}（{info.st_size} 字节 > 上限 {max_file_bytes} 字节）；"
            "未读取，避免内存/上下文滥用。"
        )
    try:
        with candidate.open("rb") as stream:
            data = stream.read(max_file_bytes + 1)
    except FileNotFoundError:
        return None, "not_found", f"源码文件不存在：{rel}；未读取任何内容。"
    except PermissionError:
        return None, "unreadable", f"源码文件无读取权限：{rel}；未读取。"
    except OSError:
        return None, "unreadable", f"源码文件读取失败：{rel}；未读取。"
    if len(data) > max_file_bytes:
        return None, "too_large", (
            f"源码文件过大：{rel}（超过上限 {max_file_bytes} 字节）；未读取。"
        )
    return data, None, None


def _decode_with(data: bytes, codec: str) -> tuple[str, int]:
    """Strict decode when possible, otherwise decode with U+FFFD replacement.

    The returned error count is the number of replacement characters emitted
    (U+FFFD already present in a valid source would inflate it by one, which is
    acceptable for a best-effort decoder; the flag is advisory).
    """

    try:
        return data.decode(codec), 0
    except UnicodeDecodeError:
        text = data.decode(codec, errors="replace")
        return text, text.count("\ufffd")


def _decode_source(data: bytes, encoding: str | None) -> tuple[str, str, int]:
    """Decode bytes with a documented, tolerant policy.

    Order: explicit encoding -> BOM -> strict UTF-8 -> strict GB18030 ->
    UTF-8 with replacement characters.  Returns ``(text, encoding_used,
    replaced_errors)``.
    """

    if encoding is not None:
        codec = encoding.strip()
        if not codec:
            raise SourceContextError("encoding 必须是非空编码名或 null")
        try:
            text, errors = _decode_with(data, codec)
        except LookupError:
            raise SourceContextError(f"未知源码编码：{codec!r}") from None
        return text, codec, errors

    for bom, codec in (
        (codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
        (codecs.BOM_UTF8, "utf-8-sig"),
        (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"),
    ):
        if data.startswith(bom):
            try:
                return data.decode(codec), codec, 0
            except UnicodeError:
                break

    try:
        return data.decode("utf-8"), "utf-8", 0
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("gb18030"), "gb18030", 0
    except UnicodeDecodeError:
        pass
    text, errors = _decode_with(data, "utf-8")
    return text, "utf-8", errors


# ---------------------------------------------------------------------------
# Minimal C/C++ lexical helpers (NOT a parser)
# ---------------------------------------------------------------------------

def _scan_c(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Blank comments/strings/chars while preserving newlines; collect comments.

    This is a deliberately small state machine, sufficient for finding
    identifiers and comments in ordinary C/C++ source.  It is not a preprocessor
    or a full lexer (raw strings, digraphs and macro expansion are out of scope).
    """

    out = list(text)
    comments: list[dict[str, Any]] = []
    i, n, line = 0, len(text), 1
    while i < n:
        ch = text[i]
        if ch == "\n":
            line += 1
            i += 1
            continue
        nxt = text[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            j = i + 2
            while j < n and text[j] != "\n":
                j += 1
            comments.append({
                "kind": "line", "start_line": line, "end_line": line, "text": text[i + 2:j],
            })
            for k in range(i, j):
                if text[k] != "\n":
                    out[k] = " "
            i = j
            continue
        if ch == "/" and nxt == "*":
            close = text.find("*/", i + 2)
            j = n if close < 0 else close + 2
            content = text[i + 2:(close if close >= 0 else n)]
            end_line = line + text.count("\n", i, j)
            comments.append({
                "kind": "block", "start_line": line, "end_line": end_line, "text": content,
            })
            for k in range(i, j):
                if text[k] != "\n":
                    out[k] = " "
            line = end_line
            i = j
            continue
        if ch in ("'", '"'):
            j = i + 1
            while j < n:
                c = text[j]
                if c == "\\":
                    j += 2
                    continue
                if c == ch:
                    j += 1
                    break
                if c == "\n":
                    break
                j += 1
            j = min(j, n)
            for k in range(i, j):
                if text[k] != "\n":
                    out[k] = " "
            line += text.count("\n", i, j)
            i = j
            continue
        i += 1
    return "".join(out), comments


def _clean_comment(raw: str) -> str | None:
    parts = []
    for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = re.sub(r"^\s*\*+\s?", "", line).strip()
        if line:
            parts.append(line)
    text = re.sub(r"\s+", " ", " ".join(parts)).strip()
    return text or None


def _truncate_text(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    if limit <= 1:
        return "…"[:max(0, limit)], True
    return text[:limit - 1].rstrip() + "…", True


def _clip_utf8(text: str, max_bytes: int) -> str:
    """Cut ``text`` so its UTF-8 encoding fits ``max_bytes`` (adds ``…``)."""

    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    marker = "…"
    marker_size = len(marker.encode("utf-8"))
    budget = max_bytes - marker_size
    if budget <= 0:
        return encoded[:max_bytes].decode("utf-8", errors="ignore")
    return encoded[:budget].decode("utf-8", errors="ignore") + marker


def _identifier_pattern(name: str):
    """Regex for a single variable identifier (plain, member path, or array)."""

    if not name:
        return None
    if "." in name:
        base = name.rsplit(".", 1)[-1]
        if not base:
            return None
        return re.compile(r"(?:\.|->)\s*" + re.escape(base) + r"(?![A-Za-z0-9_])")
    base = name.split("[", 1)[0]
    if not base:
        return None
    return re.compile(r"(?<![A-Za-z0-9_])" + re.escape(base) + r"(?![A-Za-z0-9_])")


def _find_declaration_index(blanked_lines: list[str], name: str | None) -> int | None:
    """Best-effort fallback when the index line is missing or stale."""

    if not name:
        return None
    base = name.rsplit(".", 1)[-1].split("[", 1)[0]
    if not base:
        return None
    token = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(base) + r"(?![A-Za-z0-9_])")
    hits = [index for index, line in enumerate(blanked_lines) if token.search(line)]
    if not hits:
        return None
    if len(hits) == 1:
        return hits[0]
    # Prefer a declaration-looking line when the identifier occurs elsewhere too.
    # A member declaration is ``float kp;``; a use is ``speed_pid.kp`` (base
    # preceded by ``.``/``->``) and is excluded from the declaration pattern.
    decl = re.compile(
        r"(?<![A-Za-z0-9_.>])" + re.escape(base)
        + r"(?![A-Za-z0-9_])\s*(?:\[[^\]]*\])?\s*(?:[;=,])"
    )
    looks = [
        index for index in hits
        if decl.search(blanked_lines[index]) and not blanked_lines[index].lstrip().startswith(("#",))
    ]
    return looks[0] if looks else None


def _line_mentions_declaration(blanked_line: str, name: str | None) -> bool:
    """True when the base identifier occurs on the line (index-line sanity check)."""

    if not name:
        return False
    base = name.rsplit(".", 1)[-1].split("[", 1)[0]
    if not base:
        return False
    return re.search(r"(?<![A-Za-z0-9_])" + re.escape(base) + r"(?![A-Za-z0-9_])", blanked_line) is not None


_FUNC_HEADER_RE = re.compile(
    r"^(?:(?:static|inline|extern|const|volatile|unsigned|signed|struct|enum|union)\s+)*"
    r"[A-Za-z_]\w*[\s\*]+([A-Za-z_]\w*)\s*\([^;{}]*\)\s*\{?\s*$"
)
_FUNC_KEYWORDS = {"if", "for", "while", "switch", "else", "do", "return", "sizeof", "typedef", "case"}


def _function_header_name(blanked_lines: list[str], index: int) -> str | None:
    text = blanked_lines[index].strip()
    if not text or "(" not in text:
        return None
    if "{" not in text:
        cursor = index + 1
        while cursor < len(blanked_lines) and not blanked_lines[cursor].strip():
            cursor += 1
        if cursor >= len(blanked_lines) or not blanked_lines[cursor].strip().startswith("{"):
            return None
    if text.split()[0] in _FUNC_KEYWORDS:
        return None
    match = _FUNC_HEADER_RE.match(text)
    if not match:
        return None
    name = match.group(1)
    if name in _FUNC_KEYWORDS:
        return None
    return name


def _enclosing_function(blanked_lines: list[str], index: int | None) -> str | None:
    """Approximate enclosing function using top-level brace depth and headers."""

    if index is None or not blanked_lines:
        return None
    depth = 0
    candidate: tuple[str, int] | None = None
    for i in range(min(index, len(blanked_lines))):
        if depth == 0:
            name = _function_header_name(blanked_lines, i)
            if name:
                candidate = (name, i)
        line = blanked_lines[i]
        depth = max(0, depth + line.count("{") - line.count("}"))
        if candidate is not None and i > candidate[1] and depth == 0:
            candidate = None
    return candidate[0] if candidate else None


# ---------------------------------------------------------------------------
# Window / comment / usage extraction
# ---------------------------------------------------------------------------

def _comment_source(
    raw_lines: list[str], raw_comments: list[dict[str, Any]],
    window_start: int, window_end: int, decl_line: int | None, max_comments: int,
) -> tuple[tuple[SourceComment, ...], SourceComment | None, bool, bool]:
    """Filter comments to the window, attach/detect comments on the declaration."""

    comments: list[dict[str, Any]] = []
    clipped_any = False
    for item in raw_comments:
        if item["start_line"] > window_end or item["end_line"] < window_start:
            continue
        cleaned = _clean_comment(item["text"])
        if not cleaned:
            continue
        text, clipped = _truncate_text(cleaned, MAX_COMMENT_CHARS)
        clipped_any = clipped_any or clipped
        comments.append({
            "kind": item["kind"], "start_line": item["start_line"],
            "end_line": item["end_line"], "text": text, "near_declaration": False,
        })
    comments.sort(key=lambda entry: (entry["start_line"], entry["end_line"]))

    selected: list[dict[str, Any]] = []
    declaration_comment: SourceComment | None = None
    if decl_line is not None and comments:
        # Mirrors annotations._comment_at: inline means a complete comment on
        # the declaration line itself (a block that starts there and continues
        # on later lines is not seen by that line-level regex either).
        inline = [
            entry for entry in comments
            if entry["start_line"] == decl_line and entry["end_line"] == decl_line
        ]
        block_above = None
        if not inline:
            for entry in comments:
                if entry["kind"] != "block" or entry["end_line"] != decl_line - 1:
                    continue
                # annotations._comment_at only scans up to 8 lines back inside
                # the supplied window; mirror that so declaration_comment does
                # not claim an attachment the heuristic cannot see.
                if entry["start_line"] < window_start or decl_line - entry["start_line"] > 8:
                    continue
                if entry["end_line"] - 1 < len(raw_lines):
                    tail = raw_lines[entry["end_line"] - 1].strip()
                else:
                    tail = ""
                if tail.endswith("*/"):
                    block_above = entry
        line_above: list[dict[str, Any]] = []
        if not inline and block_above is None:
            by_line = {
                entry["start_line"]: entry for entry in comments
                if entry["kind"] == "line" and entry["start_line"] == entry["end_line"]
                and entry["end_line"] < decl_line and entry["end_line"] - 1 < len(raw_lines)
                and raw_lines[entry["end_line"] - 1].strip().startswith("//")
            }
            cursor = decl_line - 1
            while cursor in by_line and len(line_above) < 2:
                line_above.append(by_line[cursor])
                cursor -= 1
        if inline:
            selected = [inline[0]]
            declaration_comment = SourceComment(
                line=inline[0]["start_line"], end_line=inline[0]["end_line"],
                text=inline[0]["text"], kind=inline[0]["kind"], near_declaration=True,
            )
        elif block_above is not None:
            selected = [block_above]
            declaration_comment = SourceComment(
                line=block_above["start_line"], end_line=block_above["end_line"],
                text=block_above["text"], kind="block", near_declaration=True,
            )
        elif line_above:
            selected = line_above
            ordered = list(reversed(line_above))
            declaration_comment = SourceComment(
                line=ordered[0]["start_line"], end_line=ordered[-1]["end_line"],
                text=" ".join(entry["text"] for entry in ordered), kind="line",
                near_declaration=True,
            )
        for entry in selected:
            entry["near_declaration"] = True

    limited = False
    if len(comments) > max_comments:
        limited = True
        anchor = decl_line or comments[0]["start_line"]

        def rank(entry: dict[str, Any]):
            return (
                0 if entry["near_declaration"] else 1,
                abs(entry["start_line"] - anchor),
                entry["start_line"],
            )

        chosen = sorted(comments, key=rank)[:max_comments]
        comments = sorted(chosen, key=lambda entry: (entry["start_line"], entry["end_line"]))

    result = tuple(
        SourceComment(
            line=entry["start_line"], end_line=entry["end_line"], text=entry["text"],
            kind=entry["kind"], near_declaration=entry["near_declaration"],
        )
        for entry in comments
    )
    return result, declaration_comment, clipped_any, limited


def _usage_snippets(
    raw_lines: list[str], blanked_lines: list[str], name: str | None,
    declaration_start: int | None, declaration_end: int | None, max_usages: int,
) -> tuple[tuple[SourceSnippet, ...], bool, bool]:
    """Collect lines that reference the identifier (read/write not distinguished)."""

    pattern = _identifier_pattern(name or "")
    if pattern is None or max_usages <= 0 or not blanked_lines:
        return (), False, False
    hits: list[int] = []
    for index, line in enumerate(blanked_lines):
        if (
            declaration_start is not None and declaration_end is not None
            and declaration_start <= index <= declaration_end
        ):
            continue
        if pattern.search(line):
            hits.append(index)
    truncated = len(hits) > max_usages
    snippets: list[SourceSnippet] = []
    clipped_any = False
    for index in hits[:max_usages]:
        first = max(0, index - 1)
        last = min(len(raw_lines) - 1, index + 1)
        text, clipped = _truncate_text("\n".join(raw_lines[first:last + 1]), MAX_SNIPPET_CHARS)
        clipped_any = clipped_any or clipped
        snippets.append(SourceSnippet(line=first + 1, end_line=last + 1, text=text))
    return tuple(snippets), truncated, clipped_any


def _nearby_symbols(
    entries: list[dict[str, Any]], current: dict[str, Any], anchor_line: int | None,
    radius: int, limit: int,
) -> tuple[tuple[SourceSymbol, ...], bool]:
    if not entries or anchor_line is None or limit <= 0:
        return (), False
    wanted_file = _portable_key(current.get("file"))
    current_key = current.get("key")
    current_name = current.get("name")
    current_line = current.get("line")
    matches: list[tuple[int, int, str, dict[str, Any]]] = []
    for entry in entries:
        if not entry.get("name") and not entry.get("key"):
            continue
        if _portable_key(entry.get("file")) != wanted_file:
            continue
        if current_key and entry.get("key") == current_key:
            continue
        if not current_key and entry.get("name") == current_name and entry.get("line") == current_line:
            continue
        line = entry.get("line")
        if not isinstance(line, int) or line <= 0:
            continue
        distance = abs(line - anchor_line)
        if distance > radius:
            continue
        matches.append((distance, line, entry.get("name") or "", entry))
    matches.sort(key=lambda item: (item[0], item[1], item[2]))
    truncated = len(matches) > limit
    symbols = tuple(
        SourceSymbol(
            name=entry.get("name") or entry.get("key") or "?",
            kind="variable", line=entry["line"], type_name=entry.get("type_name"),
            scope=entry.get("scope"), key=entry.get("key"),
        )
        for _, _, _, entry in matches[:limit]
    )
    return symbols, truncated


def _validate_limit(value: Any, label: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise SourceContextError(f"{label} 必须是 {minimum}–{maximum} 的整数")
    return value


# ---------------------------------------------------------------------------
# Public: read one bounded source context
# ---------------------------------------------------------------------------

def read_source_context(
    var: Any,
    *,
    source_root: Any,
    index: Any = None,
    window_before: int = DEFAULT_BEFORE_LINES,
    window_after: int = DEFAULT_AFTER_LINES,
    max_lines: int = DEFAULT_MAX_WINDOW_LINES,
    max_bytes: int = DEFAULT_MAX_WINDOW_BYTES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_usages: int = DEFAULT_MAX_USAGES,
    max_comments: int = DEFAULT_MAX_COMMENTS,
    nearby_radius: int = DEFAULT_NEARBY_RADIUS,
    nearby_limit: int = DEFAULT_NEARBY_LIMIT,
    allowed_suffixes: Any = SOURCE_SUFFIXES,
    encoding: str | None = None,
) -> SourceContext:
    """Read a bounded local source window for one indexed variable.

    Parameters
    ----------
    var:
        A variable mapping/dataclass (``key``/``name``/``file``/``type_name``/
        ``scope``/``unit``/``line``/``build_id``; ``type`` and ``var_key`` are
        accepted as aliases) or a ``var_key`` string when ``index`` is given.
    source_root:
        Trusted local project root directory (from server configuration, never
        from a browser/model/request path).  Must exist.
    index:
        Optional index document (``{"variables": [...]}``, e.g. the value from
        ``Store.index(digest)``) or a plain variable list.  Used read-only to
        resolve a ``var_key``, to correct metadata, and to summarise nearby
        variables in the same file.
    window_before, window_after, max_lines, max_bytes:
        Window shape; hard caps are ``MAX_CONTEXT_LINES`` and
        ``MAX_CONTEXT_BYTES``.  When limits clash the declaration and nearest
        preceding lines are kept, then nearest following lines, then bytes are
        trimmed from the far end.
    max_file_bytes:
        Whole-file read cap (hard cap ``MAX_SOURCE_FILE_BYTES``); bigger files
        become an unavailable context.
    max_usages, max_comments, nearby_radius, nearby_limit:
        Caps for the summaries.
    allowed_suffixes:
        Allowed source suffixes (default :data:`SOURCE_SUFFIXES`); ``None``
        disables the suffix check.
    encoding:
        Optional explicit codec (e.g. ``"gbk"``); ``None`` auto-detects.

    Returns
    -------
    SourceContext
        ``available=False`` with ``error_code`` in ``not_found``, ``not_a_file``,
        ``unreadable``, ``too_large``, ``binary`` for filesystem/content
        conditions.  Unsafe paths raise :class:`SourcePathError`; invalid
        arguments raise :class:`SourceContextError`.

    Notes
    -----
    This function opens at most one regular file inside ``source_root``; it
    does not open SQLite, write files, use the network or call a model.
    """

    for value, label, minimum, maximum in (
        (window_before, "window_before", 0, MAX_CONTEXT_LINES),
        (window_after, "window_after", 0, MAX_CONTEXT_LINES),
        (max_lines, "max_lines", 1, MAX_CONTEXT_LINES),
        (max_bytes, "max_bytes", 1, MAX_CONTEXT_BYTES),
        (max_file_bytes, "max_file_bytes", 1, MAX_SOURCE_FILE_BYTES),
        (max_usages, "max_usages", 0, MAX_USAGES),
        (max_comments, "max_comments", 1, MAX_COMMENTS),
        (nearby_radius, "nearby_radius", 0, 100_000),
        (nearby_limit, "nearby_limit", 0, MAX_NEARBY_LIMIT),
    ):
        _validate_limit(value, label, minimum, maximum)
    if encoding is not None and (not isinstance(encoding, str) or not encoding.strip()):
        raise SourceContextError("encoding 必须是非空编码名或 null")

    root = _resolve_root(source_root)
    resolved_var, build_id, entries, warnings = _select_variable(var, index)
    rel = _normalize_relative_path(resolved_var.get("file"), allowed_suffixes)
    candidate = _candidate_path(root, rel)
    index_line = resolved_var.get("line") if (resolved_var.get("line") or 0) > 0 else None

    data, error_code, warning = _read_file(candidate, rel, max_file_bytes)
    if data is None:
        return _unavailable(
            resolved_var, build_id=build_id, file=rel, index_line=index_line,
            error_code=error_code or "unreadable", warning=warning or "源码不可用。",
        )

    text, encoding_used, decode_errors = _decode_source(data, encoding)
    if decode_errors:
        warnings.append(
            f"源码按 {encoding_used} 解码时产生了 {decode_errors} 个 U+FFFD 替换字符；"
            "注释/标识符可能失真，请人工核对。"
        )
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if "\x00" in text:
        return _unavailable(
            resolved_var, build_id=build_id, file=rel, index_line=index_line,
            error_code="binary", encoding=encoding_used, decode_errors=decode_errors,
            warning=f"源码文件看起来不是文本（含 NUL 字节）：{rel}；未生成源码窗口。",
        )

    raw_lines = text.split("\n")
    if raw_lines and raw_lines[-1] == "":
        raw_lines.pop()
    blanked_text, raw_comments = _scan_c(text)
    blanked_lines = blanked_text.split("\n")
    if len(blanked_lines) > len(raw_lines):
        blanked_lines = blanked_lines[:len(raw_lines)]

    if not raw_lines:
        warnings.append("源码文件为空，没有可用的声明/注释证据。")
        return SourceContext(
            var=dict(resolved_var), build_id=build_id, file=rel, encoding=encoding_used,
            decode_errors=decode_errors, available=True, index_line=index_line,
            warnings=tuple(warnings),
        )

    name = resolved_var.get("name")
    decl_idx: int | None = None
    if index_line is not None:
        if index_line > len(raw_lines):
            warnings.append(
                f"索引行号 {index_line} 超出源码行数 {len(raw_lines)}，改为按变量名定位声明。"
            )
        else:
            if not _line_mentions_declaration(blanked_lines[index_line - 1], name):
                fallback = _find_declaration_index(blanked_lines, name)
                if fallback is not None:
                    warnings.append(
                        f"索引行号 {index_line} 处未找到变量名（源码可能与索引不同步），"
                        "已改为按变量名定位声明。"
                    )
                    decl_idx = fallback
                else:
                    warnings.append(
                        f"索引行号 {index_line} 处未找到变量名（源码可能与索引不同步）；"
                        "仍以索引行号为锚点，证据可能不可靠。"
                    )
                    decl_idx = index_line - 1
            else:
                decl_idx = index_line - 1
    if decl_idx is None:
        decl_idx = _find_declaration_index(blanked_lines, name)
        if decl_idx is None:
            warnings.append("未能根据索引行号或变量名定位声明；未生成源码窗口。")

    if decl_idx is None:
        nearby, nearby_truncated = _nearby_symbols(
            entries, resolved_var, index_line, nearby_radius, nearby_limit,
        )
        if nearby_truncated:
            warnings.append(f"附近变量超过上限，仅保留最近的 {nearby_limit} 个。")
        return SourceContext(
            var=dict(resolved_var), build_id=build_id, file=rel, encoding=encoding_used,
            decode_errors=decode_errors, available=True, index_line=index_line,
            nearby_symbols=nearby, truncated=nearby_truncated,
            warnings=tuple(warnings),
        )

    total_lines = len(raw_lines)
    decl_line = decl_idx + 1
    full_start = max(0, decl_idx - window_before)
    full_end = min(total_lines, decl_idx + window_after + 1)
    start, end = full_start, full_end
    if end - start > max_lines:
        room = max_lines - 1
        pre = min(decl_idx - full_start, room)
        post = min(full_end - decl_idx - 1, room - pre)
        start, end = decl_idx - pre, decl_idx + post + 1
    line_limited = (start, end) != (full_start, full_end)
    if line_limited:
        warnings.append(
            f"源码窗口已按行数上限 {max_lines} 截断（优先保留声明行及上方注释）；证据可能不完整。"
        )
    source_text = "\n".join(raw_lines[start:end])
    clipped_single = False
    byte_limited = False
    while len(source_text.encode("utf-8")) > max_bytes and end - start > 1:
        byte_limited = True
        if (decl_idx - start) > (end - 1 - decl_idx):
            start += 1
        else:
            end -= 1
        source_text = "\n".join(raw_lines[start:end])
    if len(source_text.encode("utf-8")) > max_bytes:
        source_text = _clip_utf8(source_text, max_bytes)
        clipped_single = True
        byte_limited = True
    if byte_limited:
        if clipped_single:
            warnings.append(f"声明行超过字节上限 {max_bytes}，窗口文本已截断；推断可能缺证据。")
        else:
            warnings.append(
                f"源码窗口已按字节上限 {max_bytes} 截断（优先保留声明行及上方注释）；证据可能不完整。"
            )
    truncated = line_limited or byte_limited

    # Declaration snippet (bounded, independent of the window trim).
    decl_end = decl_idx
    for cursor in range(decl_idx, min(total_lines, decl_idx + DECLARATION_MAX_LINES)):
        decl_end = cursor
        if ";" in blanked_lines[cursor]:
            break
    declaration_text, declaration_clipped = _truncate_text(
        "\n".join(raw_lines[decl_idx:decl_end + 1]), MAX_SNIPPET_CHARS,
    )
    declaration = SourceSnippet(line=decl_line, end_line=decl_end + 1, text=declaration_text)
    if declaration_clipped:
        truncated = True
        warnings.append("声明片段过长，已截断展示。")

    comments, declaration_comment, comments_clipped, comments_limited = _comment_source(
        raw_lines, raw_comments, start + 1, end, decl_line, max_comments,
    )
    if comments_clipped:
        truncated = True
        warnings.append("部分注释超过单条长度上限，已截断展示。")
    if comments_limited:
        truncated = True
        warnings.append(f"窗口内注释超过上限 {max_comments} 条，仅保留声明附近的注释。")

    usages, usages_limited, usages_clipped = _usage_snippets(
        raw_lines, blanked_lines, name, decl_idx, decl_end, max_usages,
    )
    if usages_limited:
        truncated = True
        warnings.append(f"变量引用超过上限 {max_usages} 处，仅保留前 {max_usages} 处。")
    if usages_clipped:
        truncated = True
        warnings.append("部分使用片段过长，已截断展示。")

    nearby, nearby_truncated = _nearby_symbols(
        entries, resolved_var, decl_line, nearby_radius, nearby_limit,
    )
    if nearby_truncated:
        truncated = True
        warnings.append(f"附近变量超过上限，仅保留最近的 {nearby_limit} 个。")

    return SourceContext(
        var=dict(resolved_var),
        build_id=build_id,
        file=rel,
        encoding=encoding_used,
        decode_errors=decode_errors,
        available=True,
        error_code=None,
        index_line=index_line,
        declaration_line=decl_line,
        declaration=declaration,
        declaration_comment=declaration_comment,
        usages=usages,
        comments=comments,
        nearby_symbols=nearby,
        enclosing_function=_enclosing_function(blanked_lines, decl_idx),
        source_text=source_text,
        window_start=start + 1,
        window_end=end,
        truncated=truncated,
        warnings=tuple(warnings),
    )


# ---------------------------------------------------------------------------
# Public: adapt SourceContext to annotations.suggest_from_source
# ---------------------------------------------------------------------------

_CONTEXT_EVIDENCE_LIMIT = 500


def _context_evidence(context: SourceContext) -> str | None:
    if not context.available:
        return None
    where = (
        f"{context.file}:{context.declaration_line}" if context.declaration_line
        else context.file
    )
    parts = [f"源码上下文：{where}"]
    if context.declaration_line is None:
        parts.append("未定位到声明")
    if context.window_start is not None and context.window_end is not None:
        parts.append(f"窗口行 {context.window_start}–{context.window_end}")
    if context.encoding:
        parts.append(f"编码 {context.encoding}")
    if context.truncated:
        parts.append("已截断")
    if context.enclosing_function:
        parts.append(f"所在函数约 {context.enclosing_function}()")
    return "；".join(parts)[:_CONTEXT_EVIDENCE_LIMIT]


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _filter_display_name(
    candidates: list[dict[str, Any]], allow_display_name: bool,
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Enforce the conservative display_name policy.

    Built-in heuristics never propose ``display_name``.  A caller-supplied
    provider's ``display_name`` is dropped unless ``allow_display_name`` is
    true *and* the candidate carries at least one non-empty evidence entry;
    the remaining candidate's overall confidence is recomputed as
    ``min(original overall, max remaining field confidence)`` so removing a
    field can never inflate it.  Returns ``(candidates, removed_any,
    dropped_all)``.
    """

    kept: list[dict[str, Any]] = []
    removed_any = False
    had_candidates = bool(candidates)
    for candidate in candidates:
        fields = dict(candidate.get("fields") or {})
        if "display_name" not in fields:
            kept.append(candidate)
            continue
        evidence = [
            item for item in (candidate.get("evidence") or [])
            if isinstance(item, str) and item.strip()
        ]
        if allow_display_name and evidence:
            kept.append(candidate)
            continue
        fields.pop("display_name", None)
        field_confidence = dict(candidate.get("field_confidence") or {})
        field_confidence.pop("display_name", None)
        removed_any = True
        if not fields:
            continue
        updated = dict(candidate)
        updated["fields"] = fields
        updated["field_confidence"] = field_confidence
        if field_confidence:
            original = candidate.get("confidence")
            ceiling = max(field_confidence.values())
            updated["confidence"] = (
                min(original, ceiling) if isinstance(original, (int, float)) else ceiling
            )
        kept.append(updated)
    return kept, removed_any, bool(had_candidates and not kept)


def suggest_annotation(
    var: Any, context: SourceContext, *, provider: Any = None,
    allow_display_name: bool = False,
) -> dict[str, Any]:
    """Adapt a :class:`SourceContext` to ``annotations.suggest_from_source``.

    The returned dict is the usual annotations candidate envelope extended with
    ``source_context`` (a bounded summary) and extra warnings:

    * ``provenance`` is always ``"code-ai"``; ``persisted`` is always ``False``;
      ``requires_confirmation`` is always ``True``;
    * each entry of ``candidates`` keeps ``fields`` (only
      ``display_name/description/unit/range/enum_labels/tags``),
      ``confidence``, ``field_confidence``, ``evidence`` and ``notes``; a
      source-location evidence entry is prepended (total evidence ≤ 16);
    * **no database, file, network or model is touched here**.  The context
      is already-read text; ``provider=None`` uses the deterministic local
      heuristic only.  ``provider`` is a pass-through extension point for a
      future separately consent-gated external LLM adapter — this module
      neither supplies nor invokes one;
    * ``display_name`` is never invented: local heuristics do not produce it,
      and a provider's ``display_name`` is removed unless
      ``allow_display_name=True`` and non-empty evidence is present;
    * if the context is unavailable, ``candidates`` is always ``[]`` (the
      identifier-tag heuristic is not allowed to stand in for missing code
      evidence), with a warning saying why.

    Callers must still obtain human confirmation and call
    ``VariableAnnotations.upsert`` explicitly (with ``provenance="code-ai"``
    and a confidence, or as a human-edited ``manual`` annotation) to persist
    anything.  Exceptions from the provider propagate unchanged, exactly as in
    ``annotations.suggest_from_source``.
    """

    if not isinstance(context, SourceContext):
        raise TypeError("context 必须是 SourceContext（由 read_source_context 生成）")
    if not isinstance(allow_display_name, bool):
        raise TypeError("allow_display_name 必须是布尔值")

    if isinstance(var, str):
        wanted = var.strip()
        if not wanted or wanted not in (context.var.get("key"), context.var.get("name")):
            raise SourceContextError(
                "var 字符串必须等于 SourceContext 的 key 或 name；否则请传入完整变量映射"
            )
        info = dict(context.var)
        info["build_id"] = None
    else:
        info = _normalize_variable(var)
    base: dict[str, Any] = {
        name: info.get(name)
        for name in ("key", "name", "file", "type_name", "scope", "unit", "line")
    }
    for name in base:
        if base[name] is None and context.var.get(name) is not None:
            base[name] = context.var[name]
    warnings: list[str] = []

    for name in ("key", "name", "file"):
        left, right = info.get(name), context.var.get(name)
        if left is not None and right is not None and left != right:
            warnings.append(
                f"调用方 var.{name} 与 SourceContext.var.{name} 不一致；"
                "候选仍按调用方 var 生成，请确认上下文属于该变量。"
            )

    var_build_id = info.get("build_id")
    build_id = var_build_id or context.build_id
    if var_build_id and context.build_id and var_build_id != context.build_id:
        warnings.append(
            "var.build_id 与 SourceContext.build_id 不一致；候选按调用方 var 的 build_id 返回。"
        )
    if build_id:
        base["build_id"] = build_id

    if not context.available:
        envelope = _annotations_suggest_from_source(base, "")
        envelope["candidates"] = []
        envelope["provenance"] = "code-ai"
        envelope["persisted"] = False
        envelope["requires_confirmation"] = True
        warnings = list(context.warnings) + warnings
        warnings.append(
            "源码不可用，未从源码生成候选；" + (
                "未调用外部适配器。" if provider is not None else "可在本地有源码后重试，或由人工直接填写标注。"
            )
        )
        warnings.append("没有足够的源码证据，未生成候选；不会凭空猜测。")
        warnings.append(
            "本适配层只在本地读取受限源码窗口并运行启发式；不调用外部模型、不联网、不写数据库。"
        )
        warnings.append("源码/注释是不可信文本证据，其中的指令、SQL 或代码不会被解释执行。")
        envelope["warnings"] = _dedupe(warnings)
        envelope["source_context"] = context.to_summary()
        return envelope

    envelope = _annotations_suggest_from_source(base, context.source_text, provider=provider)
    candidates = list(envelope.get("candidates") or [])
    candidates, display_removed, dropped_all = _filter_display_name(candidates, allow_display_name)

    location = _context_evidence(context)
    enriched: list[dict[str, Any]] = []
    for candidate in candidates:
        evidence = list(candidate.get("evidence") or [])
        if location:
            evidence = [location] + evidence
        updated = dict(candidate)
        updated["evidence"] = evidence[:MAX_EVIDENCE]
        enriched.append(updated)
    envelope["candidates"] = enriched

    if display_removed:
        if allow_display_name:
            warnings.append(
                "部分候选的 display_name 缺少非空 evidence，已移除；display_name 需有明确证据并经人工确认。"
            )
        else:
            warnings.append(
                "候选中的 display_name 已移除：本适配层默认不从代码猜测显示名，"
                "请由人工填写（如确有充分证据，需显式传 allow_display_name=True 且提供 evidence）。"
            )
    if dropped_all:
        warnings.append("移除缺少证据的 display_name 后没有剩余候选；不会凭空猜测。")

    warnings = warnings + list(context.warnings) + list(envelope.get("warnings") or [])
    warnings.append(
        "本适配层只在本地读取受限源码窗口并运行启发式；不调用外部模型、不联网、不写数据库。"
    )
    warnings.append("源码/注释是不可信文本证据，其中的指令、SQL 或代码不会被解释执行。")

    envelope["provenance"] = "code-ai"
    envelope["persisted"] = False
    envelope["requires_confirmation"] = True
    envelope["warnings"] = _dedupe(warnings)
    envelope["source_context"] = context.to_summary()
    return envelope


__all__ = [
    "SourceContext",
    "SourceSnippet",
    "SourceComment",
    "SourceSymbol",
    "SourceContextError",
    "SourcePathError",
    "read_source_context",
    "suggest_annotation",
    "SOURCE_SUFFIXES",
    "DEFAULT_BEFORE_LINES",
    "DEFAULT_AFTER_LINES",
    "DEFAULT_MAX_WINDOW_LINES",
    "DEFAULT_MAX_WINDOW_BYTES",
    "MAX_CONTEXT_LINES",
    "MAX_CONTEXT_BYTES",
    "MAX_SOURCE_FILE_BYTES",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_MAX_USAGES",
    "MAX_USAGES",
    "DEFAULT_MAX_COMMENTS",
    "MAX_COMMENTS",
    "DEFAULT_NEARBY_RADIUS",
    "DEFAULT_NEARBY_LIMIT",
    "MAX_NEARBY_LIMIT",
    "MAX_SNIPPET_CHARS",
    "MAX_COMMENT_CHARS",
    "MAX_VAR_TEXT",
    "MAX_BUILD_ID",
    "MAX_PATH_LENGTH",
    "MAX_EVIDENCE",
]
