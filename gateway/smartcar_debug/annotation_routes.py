"""HTTP API for variable semantic annotations and manual tags.

This module turns the existing :mod:`smartcar_debug.annotations` data layer
into a FastAPI ``APIRouter``.  It is never registered automatically: the app
wires it explicitly with ``app.include_router(create_annotation_router(...))``
after creating one shared ``VariableAnnotations(store)``.

Scope (v1.0)
------------

Manual annotation is the primary, official flow: manual CRUD, search by
display name / tags / ``var_key`` / file / build, optimistic locking, the
explicit ``force`` confirmation, revision history and restore.  AI candidate
generation is optional and deferred: the suggestion endpoints stay available
as pure, non-persisting helpers, but the manual flow does not depend on them
and no Codex client or model is required.  Array/struct bulk annotations,
cross-firmware inheritance, import/export/Excel/team sharing, waveform
legends and AI model API configuration are deferred to v1.1.

Design notes (local-trusted / small-team deployment)
-----------------------------------------------------

* Authorization is injected, never re-implemented.  **Every** route -- list,
  get, revisions, upsert, delete, restore and the AI suggestion aliases --
  calls ``require_edit(request)`` at the start of the handler.  Reads reuse
  the same edit permission as writes (local caller or paired Edge caller);
  there is no separate read token, read role, read guard or write switch.
  ``HTTPException`` raised by ``require_edit`` (401/403) passes through
  unchanged.
* ``require_edit`` must synchronously return the authenticated actor as a
  non-empty string after stripping (``"local"`` or a pairing name).  Anything
  else -- ``None``, ``False``, an empty/blank string, a non-``str`` or an
  un-awaited coroutine/awaitable -- fails closed with 500
  ``{"detail": "授权依赖未返回有效主体"}`` before any database access or
  write.  An awaitable is ``close()``-d so Python does not emit a "never
  awaited" warning.  ``author`` in a request body is ignored; the actor is
  always written instead.
* Errors: unknown annotation -> 404, ``AnnotationValidationError`` -> 422,
  conflict -> 409 with top-level ``code``/``existing``, busy SQLite -> 503.
  Plain ``ValueError`` (and any other unexpected exception) is **not** mapped
  to 422: it propagates to the normal 500 handling and the internal exception
  text is never echoed in the response.  ``force`` is read only from the JSON
  body of an explicit write and defaults to ``False``; query-string ``force``
  is never honoured.  The front end asks the user in a confirmation dialog
  and then sends ``force: true``; there is no extra confirmation token.
* An upsert body must contain at least one editable business field
  (``display_name``, ``description``, ``unit``, ``range``, ``enum_labels``,
  ``tags``, ``provenance``, ``confidence``).  A patch carrying only
  ``author`` / read-only fields / ``expected_revision`` / ``force`` / ``{}``
  is rejected with 422 before the data layer is called, so it can neither
  append an empty revision nor change the author.  The data layer's merge
  semantics are unchanged: a business field that is present but ends up
  empty still goes through the data layer's "标注内容不能全为空" 422.
* AI suggestions call the pure :func:`smartcar_debug.annotations.suggest_from_source`
  function with the built-in deterministic heuristic provider.  The route
  never resolves or touches the ``VariableAnnotations`` instance, so it
  cannot persist a candidate.  Only caller-supplied ``source_text`` is
  analyzed; no file is read, no path is accepted, and no custom provider can
  be selected over HTTP.  Candidates are returned with ``persisted: False``
  and ``requires_confirmation: True``; a human clicks "adopt" in the UI and
  the client sends an explicit upsert to store the chosen candidate.
* ``GET /api/v1/annotations`` filters ``var_key`` natively in the data layer:
  ``VariableAnnotations.search(..., var_key=...)`` adds a parameterized
  exact-match condition (validated with the same key rules as path keys), so
  ``total`` / ``has_more`` / pagination stay correct without route-level
  multi-page scanning, de-duplication or in-memory filtering.  Orphan
  annotations (no index entry) remain listable.
* Bodies are bounded *before* JSON parsing.  The suggestion endpoint has its
  own larger cap because ``source_text`` may be up to ``MAX_SOURCE_TEXT``
  characters (500,000).  The worst-case JSON escape of one non-BMP character
  is 12 ASCII bytes, so 500,000 characters need at most 6,000,000 bytes; the
  8 MiB cap is sufficient.  The 1 MiB write cap is an independent transport
  limit covering routine maximum-size legal fields (about 678 KB), not a
  promise for arbitrary whitespace or over-long numeric expressions.
* Every SQL statement stays inside ``annotations.py`` (parameterized); this
  module builds no SQL.  Path keys are only used as bound values.  As in the
  data layer, ``var_key`` is recommended to be the 32-hex index key; keys
  containing ``/`` cannot be addressed through the two path segments.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import functools
import inspect
import json
import sqlite3
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .annotations import (
    ANNOTATION_FIELDS,
    AnnotationConflict,
    AnnotationValidationError,
    MAX_BUILD_ID,
    MAX_LIMIT,
    MAX_SOURCE_TEXT,
    MAX_VAR_KEY,
    VariableAnnotations,
    suggest_from_source,
)

DEFAULT_PREFIX = "/api/v1/annotations"

#: Cap for POST/PUT/DELETE/restore bodies.  Every routine valid annotation is
#: below this even when JSON escapes non-ASCII characters; 1 MiB is a hard
#: upper bound on memory spent on a single write body.
MAX_ANNOTATION_BODY_BYTES = 1024 * 1024

#: Cap for POST /suggestions bodies.  ``source_text`` is limited to 500,000
#: characters; 8 MiB lets even maximally escaped surrogate pairs plus the
#: ``var`` descriptor fit, so the data layer's 422 fires for >500,000 chars
#: instead of the transport's 413.  Larger bodies are rejected with 413.
MAX_SUGGEST_BODY_BYTES = 8 * 1024 * 1024

#: Detail returned when the injected ``require_edit`` does not synchronously
#: return a usable actor string.  The request fails closed before any DB work.
INVALID_ACTOR_DETAIL = "授权依赖未返回有效主体"

# JSON body keys for PUT/POST upsert.  ``created_at``/``updated_at``/``revision``
# are accepted and ignored exactly like the data layer does, so a record read
# from GET can be edited and written back.  ``author`` is accepted for shape
# compatibility but always overwritten with the authenticated actor.
_RECORD_BODY_KEYS = frozenset(ANNOTATION_FIELDS) | {"created_at", "updated_at", "revision"}
_UPSERT_BODY_KEYS = _RECORD_BODY_KEYS | {"build_id", "var_key", "expected_revision", "force"}
_RESTORE_BODY_KEYS = frozenset({"revision", "expected_revision", "force", "author"})
_DELETE_BODY_KEYS = frozenset({"expected_revision", "author"})
_SUGGEST_BODY_KEYS = frozenset({"var", "source_text"})

#: The only body fields that can change annotation content.  An upsert patch
#: must include at least one of them; metadata/read-only/control fields alone
#: are an empty update and are rejected at the HTTP layer.
_EDITABLE_FIELD_ORDER = (
    "display_name", "description", "unit", "range", "enum_labels", "tags",
    "provenance", "confidence",
)
_EDITABLE_FIELDS = frozenset(_EDITABLE_FIELD_ORDER)

_SERVICE_METHODS = ("get", "search", "upsert", "delete", "revisions", "restore")


# ---------------------------------------------------------------------------
# Error mapping helpers
# ---------------------------------------------------------------------------

def _error(status_code: int, detail: str, **extra: Any) -> JSONResponse:
    """Build the existing ``{"detail": ...}`` style error with optional extras."""

    return JSONResponse(status_code=status_code, content={"detail": detail, **extra})


def _sqlite_busy(exc: sqlite3.OperationalError) -> bool:
    """Return True only for lock/busy failures, not every OperationalError."""

    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in (5, 6):  # SQLITE_BUSY / SQLITE_LOCKED
        return True
    text = str(exc).casefold()
    return any(token in text for token in (
        "database is locked", "database table is locked",
        "database schema is locked", "database is busy",
    ))


def _map_errors(handler):
    """Translate data-layer exceptions into the HTTP contract.

    Only ``AnnotationValidationError`` maps to 422.  Plain ``ValueError`` (and
    every other unexpected exception) is left alone so FastAPI's normal 500
    handling applies; its internal exception text is never echoed in the
    response.  ``HTTPException`` (auth, body-too-large) is not caught and
    therefore propagates unchanged.  Busy ``sqlite3.OperationalError`` maps to
    503; other ``OperationalError`` instances propagate (500) and are never
    disguised as 4xx/503.
    """

    @functools.wraps(handler)
    async def wrapped(*args, **kwargs):
        try:
            return await handler(*args, **kwargs)
        except AnnotationConflict as exc:
            return _error(409, str(exc), code=exc.code, existing=exc.existing)
        except AnnotationValidationError as exc:
            return _error(422, str(exc) or "请求参数无效")
        except sqlite3.OperationalError as exc:
            if _sqlite_busy(exc):
                return _error(503, "标注库繁忙，请稍后重试", code="busy")
            raise

    return wrapped


# ---------------------------------------------------------------------------
# Small validation / body helpers (SQL itself stays in annotations.py)
# ---------------------------------------------------------------------------

async def _default_bounded_body(request: Request, maximum: int) -> bytes:
    """Fallback mirror of ``app.bounded_body`` for standalone use/tests."""

    data = bytearray()
    async for chunk in request.stream():
        if len(chunk) > maximum - len(data):
            raise HTTPException(413, "上传超出限制")
        data.extend(chunk)
    return bytes(data)


def _normalize_key(value: Any, label: str, limit: int) -> str:
    """Mirror the data layer's key normalization for path keys."""

    if not isinstance(value, str) or not value.strip():
        raise AnnotationValidationError(f"{label} 必须是非空字符串")
    value = value.strip()
    if len(value) > limit:
        raise AnnotationValidationError(f"{label} 超过 {limit} 字符限制")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise AnnotationValidationError(f"{label} 不能包含空白或控制字符")
    return value


def _validate_page(limit: Any, offset: Any) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise AnnotationValidationError(f"limit 必须是 1–{MAX_LIMIT} 的整数")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise AnnotationValidationError("offset 必须是非负整数")


def _query_text(query: str | None, q: str | None) -> str | None:
    if query is not None and q is not None and query != q:
        raise AnnotationValidationError("query 与 q 不能同时提供不同的值")
    return query if query is not None else q


def _reject_unknown(data: dict, allowed: frozenset[str]) -> None:
    unknown = sorted(str(name) for name in data if name not in allowed)
    if unknown:
        raise AnnotationValidationError("未知字段：" + "、".join(unknown))


async def _read_bytes(request: Request, *, maximum: int, body_reader) -> bytes:
    raw = await body_reader(request, maximum)
    if raw is None:
        return b""
    if isinstance(raw, str):
        return raw.encode("utf-8")
    return bytes(raw)


async def _read_json_object(
    request: Request, *, maximum: int, body_reader, optional: bool = False,
) -> dict:
    raw = await _read_bytes(request, maximum=maximum, body_reader=body_reader)
    if not raw.strip():
        if optional:
            return {}
        raise AnnotationValidationError("请求体必须是非空 JSON 对象")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise AnnotationValidationError("请求体不是有效 JSON") from exc
    if not isinstance(data, dict):
        raise AnnotationValidationError("请求体必须是 JSON 对象")
    return data


def _resolve_annotations(source, request: Request):
    """Resolve the shared data-layer instance.

    ``source`` may be a ``VariableAnnotations`` instance, a zero-argument
    callable returning one (for example ``lambda: app.state.annotations``), or
    ``None`` to read ``request.app.state.annotations`` lazily.  Resolving
    lazily lets the router be included before the lifespan creates the store.
    """

    target = source if source is not None else getattr(request.app.state, "annotations", None)
    if target is not None and not isinstance(target, VariableAnnotations):
        if not hasattr(target, "upsert") and callable(target):
            target = target()
    if target is None or any(not callable(getattr(target, name, None)) for name in _SERVICE_METHODS):
        raise HTTPException(500, "标注服务未初始化")
    return target


def _actor_from(caller: Any) -> str:
    """Validate the injected ``require_edit`` result and return the actor.

    ``require_edit`` must return synchronously with a non-empty string actor
    (stripped before use).  Anything else fails closed: an un-awaited
    coroutine/awaitable is closed so Python does not warn about it, and the
    request is rejected with 500 before any database access or write.
    """

    if isinstance(caller, str):
        actor = caller.strip()
        if actor:
            return actor
    elif inspect.isawaitable(caller):
        close = getattr(caller, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # pragma: no cover - defensive cleanup only
                pass
    raise HTTPException(500, INVALID_ACTOR_DETAIL)


async def _annotation_call(service, operation, *args, **kwargs):
    """Release the worker's SQLite connection on its actual owning thread.

    AnyIO can reuse a worker beyond this request and even beyond ASGI shutdown.
    Closing on the event-loop thread would leave that companion handle open.
    The application's main Store connection is owned separately.
    """
    def run():
        try:
            return operation(*args, **kwargs)
        finally:
            if isinstance(service, VariableAnnotations):
                service.close()

    return await run_in_threadpool(run)


def _list_sync(
    service, *, build_id, var_key, tag, file, query, provenance, limit, offset,
) -> dict:
    """Run list/search; ``var_key`` is pushed down as a native SQL filter.

    ``VariableAnnotations.search`` validates ``var_key`` with the same rules
    as path keys (strip; reject empty, internal whitespace, control characters
    and over-long values) and applies a parameterized exact-match condition
    before ordering, counting and paging.  ``total``/``has_more`` therefore
    describe the whole filtered set without route-level multi-page scanning,
    de-duplication or in-memory filtering.
    """

    _validate_page(limit, offset)
    return service.search(
        query, build_id=build_id, var_key=var_key, tag=tag, file=file,
        provenance=provenance, limit=limit, offset=offset,
    )


# ---------------------------------------------------------------------------
# Router factory
# ---------------------------------------------------------------------------

def create_annotation_router(
    annotations=None,
    *,
    require_edit: Callable[[Request], Any],
    bounded_body: Callable[[Request, int], Awaitable[bytes]] | None = None,
    prefix: str = DEFAULT_PREFIX,
    max_body_bytes: int = MAX_ANNOTATION_BODY_BYTES,
    max_suggest_body_bytes: int = MAX_SUGGEST_BODY_BYTES,
) -> APIRouter:
    """Build the annotation ``APIRouter`` without touching ``app.py``.

    Parameters
    ----------
    annotations:
        Shared ``VariableAnnotations`` instance, a zero-argument callable
        returning it, or ``None`` to resolve ``request.app.state.annotations``
        on every request.  The latter lets the caller use
        ``app.include_router(...)`` at construction time and assign
        ``app.state.annotations`` later in the lifespan.
    require_edit:
        Existing ``app.require_edit``-style callable.  It is called at the
        start of **every** route (reads included); it must raise
        ``HTTPException`` (401/403) when the caller is not allowed, and
        otherwise synchronously return the authenticated actor string
        (``"local"`` or a pairing name).  Returning anything else fails closed
        with 500 ``{"detail": "授权依赖未返回有效主体"}``.
    bounded_body:
        Existing async ``bounded_body(request, maximum)``.  If omitted, a
        local equivalent that raises ``HTTPException(413, "上传超出限制")`` is
        used.
    prefix:
        Mount prefix; defaults to ``/api/v1/annotations``.
    max_body_bytes / max_suggest_body_bytes:
        Per-request body caps for writes and for suggestions respectively.

    Returns
    -------
    fastapi.APIRouter
        Routes are relative to ``prefix``.  Registration is the caller's job.
    """

    if not callable(require_edit):
        raise TypeError("require_edit 必须是可调用对象")
    if bounded_body is not None and not callable(bounded_body):
        raise TypeError("bounded_body 必须是可调用对象或 None")
    for name, value in (
        ("max_body_bytes", max_body_bytes), ("max_suggest_body_bytes", max_suggest_body_bytes),
    ):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"{name} 必须是正整数")
    if not isinstance(prefix, str) or not prefix.startswith("/"):
        raise ValueError("prefix 必须是以 / 开头的字符串")
    prefix = prefix.rstrip("/") or "/"

    body_reader = bounded_body or _default_bounded_body
    router = APIRouter(prefix=prefix, tags=["annotations"])

    def actor_for(request: Request) -> str:
        # require_edit raises HTTPException (401/403) when the caller is not
        # allowed; a non-str / empty / awaitable result fails closed (500).
        return _actor_from(require_edit(request))

    # -- list / search -------------------------------------------------------

    @router.get("")
    @_map_errors
    async def list_annotations(
        request: Request,
        build_id: str | None = None,
        var_key: str | None = None,
        tag: str | None = None,
        file: str | None = None,
        query: str | None = None,
        q: str | None = None,
        provenance: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ):
        actor_for(request)  # reads reuse the edit permission; actor is ignored
        service = _resolve_annotations(annotations, request)
        query_text = _query_text(query, q)
        return await _annotation_call(
            service, _list_sync, service,
            build_id=build_id, var_key=var_key, tag=tag, file=file,
            query=query_text, provenance=provenance, limit=limit, offset=offset,
        )

    # -- AI candidates (never persists; deliberately does not resolve a DB) --

    @router.post("/suggestions")
    @router.post("/suggest")
    @_map_errors
    async def suggest_annotations(request: Request):
        actor_for(request)  # same permission as every other route; never persists
        data = await _read_json_object(
            request, maximum=max_suggest_body_bytes, body_reader=body_reader,
        )
        _reject_unknown(data, _SUGGEST_BODY_KEYS)
        if "var" not in data:
            raise AnnotationValidationError("缺少 var")
        if "source_text" not in data:
            raise AnnotationValidationError("缺少 source_text")
        var = data["var"]
        source_text = data["source_text"]
        if not isinstance(var, dict):
            raise AnnotationValidationError("var 必须是变量元数据映射")
        if not isinstance(source_text, str):
            raise AnnotationValidationError("source_text 必须是字符串")
        if len(source_text) > MAX_SOURCE_TEXT:
            raise AnnotationValidationError(f"source_text 超过 {MAX_SOURCE_TEXT} 字符限制")
        # Pure function from annotations.py: no DB, no file read, no provider
        # chosen by the caller.  The envelope's persisted=False is untouched.
        return await run_in_threadpool(suggest_from_source, var, source_text)

    # -- revisions / restore -------------------------------------------------

    @router.get("/{build_id}/{var_key}/revisions")
    @_map_errors
    async def list_revisions(build_id: str, var_key: str, request: Request):
        actor_for(request)  # reads reuse the edit permission; actor is ignored
        service = _resolve_annotations(annotations, request)
        build_key = _normalize_key(build_id, "build_id", MAX_BUILD_ID)
        key = _normalize_key(var_key, "var_key", MAX_VAR_KEY)
        entries = await _annotation_call(service, service.revisions, build_key, key)
        return {"items": entries}

    @router.post("/{build_id}/{var_key}/restore")
    @_map_errors
    async def restore_annotation(build_id: str, var_key: str, request: Request):
        actor = actor_for(request)
        service = _resolve_annotations(annotations, request)
        build_key = _normalize_key(build_id, "build_id", MAX_BUILD_ID)
        key = _normalize_key(var_key, "var_key", MAX_VAR_KEY)
        data = await _read_json_object(
            request, maximum=max_body_bytes, body_reader=body_reader,
        )
        _reject_unknown(data, _RESTORE_BODY_KEYS)
        if "revision" not in data:
            raise AnnotationValidationError("缺少 revision")
        revision = data["revision"]
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            raise AnnotationValidationError("revision 必须是正整数")
        expected_revision = data.get("expected_revision")
        if expected_revision is not None and (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int) or expected_revision < 0
        ):
            raise AnnotationValidationError("expected_revision 必须是非负整数或 null")
        force = data.get("force", False)
        if type(force) is not bool:
            raise AnnotationValidationError("force 必须是布尔值")

        # The revision log is append-only, so a missing target can be reported
        # as 404 (unknown resource) before calling restore().  A tombstone is a
        # validation error (422) as in the data layer.
        history = await _annotation_call(service, service.revisions, build_key, key)
        target = next((entry for entry in history if entry["revision"] == revision), None)
        if target is None:
            return _error(404, f"找不到修订版本：{revision}")
        if target["action"] == "delete":
            raise AnnotationValidationError("不能恢复到删除版本；如需删除标注请调用 delete()")
        return await _annotation_call(
            service, service.restore, build_key, key, revision,
            expected_revision=expected_revision, force=force, author=actor,
        )

    # -- single annotation: get / upsert / delete ----------------------------

    @router.get("/{build_id}/{var_key}")
    @_map_errors
    async def get_annotation(build_id: str, var_key: str, request: Request):
        actor_for(request)  # reads reuse the edit permission; actor is ignored
        service = _resolve_annotations(annotations, request)
        build_key = _normalize_key(build_id, "build_id", MAX_BUILD_ID)
        key = _normalize_key(var_key, "var_key", MAX_VAR_KEY)
        record = await _annotation_call(service, service.get, build_key, key)
        if record is None:
            return _error(404, "标注不存在")
        return record

    @router.put("/{build_id}/{var_key}")
    @router.post("/{build_id}/{var_key}")
    @_map_errors
    async def upsert_annotation(build_id: str, var_key: str, request: Request):
        actor = actor_for(request)
        service = _resolve_annotations(annotations, request)
        build_key = _normalize_key(build_id, "build_id", MAX_BUILD_ID)
        key = _normalize_key(var_key, "var_key", MAX_VAR_KEY)
        data = await _read_json_object(
            request, maximum=max_body_bytes, body_reader=body_reader,
        )
        _reject_unknown(data, _UPSERT_BODY_KEYS)

        # An upsert patch must carry at least one editable business field.
        # Metadata alone (author / read-only fields / expected_revision /
        # force / build_id / var_key) or an empty object is an empty update:
        # reject it here, before the data layer, so it cannot append an empty
        # revision or silently change the author.
        if not any(name in data for name in _EDITABLE_FIELDS):
            raise AnnotationValidationError(
                "至少提供一个可编辑字段：" + "、".join(_EDITABLE_FIELD_ORDER)
            )

        # build_id/var_key come from the path.  Echoing the same values in the
        # body (for example a GET record written straight back) is accepted; a
        # mismatch is rejected rather than silently ignored.
        if "build_id" in data:
            body_build = _normalize_key(data["build_id"], "build_id", MAX_BUILD_ID)
            if body_build != build_key:
                raise AnnotationValidationError("请求体中的 build_id 与路径不一致")
        if "var_key" in data:
            body_key = _normalize_key(data["var_key"], "var_key", MAX_VAR_KEY)
            if body_key != key:
                raise AnnotationValidationError("请求体中的 var_key 与路径不一致")

        record = {name: data[name] for name in _RECORD_BODY_KEYS if name in data}
        record["build_id"] = build_key
        record["var_key"] = key
        # Never trust a body-supplied author: the authenticated actor wins.
        record["author"] = actor
        expected_revision = data.get("expected_revision")
        force = data.get("force", False)
        return await _annotation_call(
            service, service.upsert, record,
            expected_revision=expected_revision, force=force,
        )

    @router.delete("/{build_id}/{var_key}")
    @_map_errors
    async def delete_annotation(
        build_id: str, var_key: str, request: Request,
        expected_revision: int | None = None,
    ):
        actor = actor_for(request)
        service = _resolve_annotations(annotations, request)
        build_key = _normalize_key(build_id, "build_id", MAX_BUILD_ID)
        key = _normalize_key(var_key, "var_key", MAX_VAR_KEY)
        data = await _read_json_object(
            request, maximum=max_body_bytes, body_reader=body_reader, optional=True,
        )
        _reject_unknown(data, _DELETE_BODY_KEYS)
        body_expected = data.get("expected_revision")
        if "expected_revision" in data and body_expected is not None:
            if expected_revision is not None and body_expected != expected_revision:
                raise AnnotationValidationError("expected_revision 在查询参数与请求体中不一致")
            expected = body_expected
        else:
            expected = expected_revision
        deleted = await _annotation_call(
            service, service.delete, build_key, key,
            expected_revision=expected, author=actor,
        )
        return {"deleted": bool(deleted), "build_id": build_key, "var_key": key}

    return router


__all__ = [
    "DEFAULT_PREFIX",
    "INVALID_ACTOR_DETAIL",
    "MAX_ANNOTATION_BODY_BYTES",
    "MAX_SUGGEST_BODY_BYTES",
    "create_annotation_router",
]
