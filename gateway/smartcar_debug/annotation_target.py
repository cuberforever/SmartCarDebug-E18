"""Bounded annotation writes for local jobs and authenticated Host → Edge calls."""

from __future__ import annotations

import re
import sqlite3

from fastapi import HTTPException
import httpx

from .annotation_model import candidate
from .annotation_routes import _annotation_call
from .annotations import AnnotationConflict, AnnotationValidationError
from .remote import RemoteTransport

SCOPE = ("device_id", "session_id", "build_id", "index_digest")
MAX_ITEMS = 8192
MAX_BATCH = 24
CHANGED = "设备、会话或变量索引已变化，请刷新后重新生成"


def scope_from(data):
    scope = {k: data.get(k) for k in SCOPE}
    if not all(isinstance(v, str) and v and len(v) <= 512 and v.isprintable() for v in scope.values()):
        raise HTTPException(422, "请提供完整的设备、会话、构建和索引信息")
    return scope


def keys_from(keys, maximum=MAX_ITEMS):
    if (not isinstance(keys, list) or not 1 <= len(keys) <= maximum
            or any(not isinstance(k, str) or not re.fullmatch("[0-9a-f]{32}", k) for k in keys)
            or len(set(keys)) != len(keys)):
        raise HTTPException(422, f"请选择 1 至 {maximum} 个互不重复的有效变量")
    return keys


def current(bench, scope, *, epoch=None):
    unit = bench.devices.get(bench.config.get("selected"))
    if (not unit or unit.key != scope["device_id"] or not unit.backend.online
            or unit.backend.session != scope["session_id"] or unit.backend.build_id != scope["build_id"]
            or not unit.index or unit.index.get("build_id") != scope["build_id"]
            or unit.index.get("digest") != scope["index_digest"]
            or epoch is not None and epoch != bench.selection_epoch):
        raise HTTPException(409, CHANGED)
    backend = unit.backend
    if isinstance(backend, RemoteTransport):
        if not backend.token:
            raise HTTPException(403, "远端标注需要已配对的网关")
        if (backend.closed or not backend.remote.get("device_id")
                or (backend.index or {}).get("digest") != scope["index_digest"]):
            raise HTTPException(409, CHANGED)
    return unit


def _changes(items, action):
    """Only accept the exact label fields the model is allowed to propose."""
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_BATCH:
        raise HTTPException(422, "标注批次大小无效")
    changes = []
    try:
        for item in items:
            if action == "apply" and set(item) == {"var_key", "fields", "confidence"}:
                if not isinstance(item["fields"], dict) or "confidence" in item["fields"]:
                    raise ValueError
                fields = candidate(dict(item["fields"], confidence=item["confidence"]))
                changes.append(dict(var_key=item["var_key"], **fields))
            elif (action == "undo" and set(item) == {"var_key", "revision"}
                  and type(item["revision"]) is int and 1 <= item["revision"] < 2**63):
                changes.append(item)
            else:
                raise ValueError
    except (ValueError, TypeError, KeyError):
        raise HTTPException(422, "标注字段或版本无效") from None
    return changes


def _save_batch(store, build, action, job_id, items):
    # SQLite compares and writes each revision inside a single transaction.
    # Reusing a variable key after a delete cannot reuse its old revision.
    author = "AI/" + job_id
    results = []
    for item in items:
        key = item["var_key"]
        try:
            if action == "apply":
                record = store.upsert(dict(build_id=build, var_key=key, **item["fields"],
                                           provenance="code-ai", author=author,
                                           confidence=item["confidence"]), expected_revision=0)
                result = dict(state="saved", revision=record["revision"])
            else:
                existing = store.get(build, key)
                if (not existing or existing["provenance"] != "code-ai" or existing["author"] != author
                        or existing["revision"] != item["revision"]):
                    result = dict(state="skipped", reason="标注已修改或移除，保留当前版本")
                else:
                    store.delete(build, key, expected_revision=item["revision"], author=author)
                    result = dict(state="undone")
        except AnnotationConflict:
            result = dict(state="skipped", reason="其他操作已修改标注，保留当前版本")
        except AnnotationValidationError:
            result = dict(state="failed", reason="标注字段未通过校验")
        except sqlite3.Error:
            result = dict(state="failed", reason="标注数据库写入失败")
        results.append(dict(var_key=key, **result))
    return {"results": results}


class AnnotationTarget:
    def __init__(self, bench, store):
        self.bench, self.store = bench, store

    async def local(self, data, *, epoch=None):
        scope = scope_from(data)
        action = data.get("action")
        if action == "existing" and set(data) == {*SCOPE, "action", "var_keys"}:
            keys = keys_from(data["var_keys"])
        elif (action in ("apply", "undo") and set(data) == {*SCOPE, "action", "job_id", "items"}
              and isinstance(data["job_id"], str) and re.fullmatch("[0-9a-f]{32}", data["job_id"])):
            items = _changes(data["items"], action)
            keys = keys_from([item["var_key"] for item in items], MAX_BATCH)
        else:
            raise HTTPException(422, "标注同步请求无效")
        # Serialize only the short SQLite operation with device selection.
        # No outbound HTTP or model inference is performed under this lock.
        async with self.bench.lock:
            unit = current(self.bench, scope, epoch=epoch)
            if isinstance(unit.backend, RemoteTransport) or any(k not in unit.variables for k in keys):
                raise HTTPException(409, CHANGED)
            build = scope["build_id"]
            try:
                if action == "existing":
                    found = await _annotation_call(self.store, self.store.existing_keys, build, keys)
                    return {"existing": sorted(found)}
                return await _annotation_call(self.store, _save_batch, self.store, build, action,
                                              data["job_id"], items)
            except sqlite3.Error:
                raise HTTPException(503, "标注数据库暂时不可用") from None

    async def request(self, job, action, **payload):
        backend = current(self.bench, job.scope, epoch=job.epoch).backend
        data = dict(job.scope, action=action, **payload)
        if not isinstance(backend, RemoteTransport):
            return await self.local(data, epoch=job.epoch)
        data["device_id"] = backend.remote["device_id"]
        try:
            result = await backend.request("POST", "annotation-ai/edge", json=data)
            if not isinstance(result, dict):
                raise ValueError
            if action == "existing":
                found = result["existing"]
                if not isinstance(found, list) or not set(found) <= set(payload["var_keys"]):
                    raise ValueError
                return {"existing": found}
            rows = result["results"]
            if not isinstance(rows, list) or len(rows) != len(payload["items"]):
                raise ValueError
            checked = []
            for src, row in zip(payload["items"], rows):
                state = row["state"]
                if src["var_key"] != row["var_key"] or state not in (
                        "saved" if action == "apply" else "undone", "skipped", "failed"):
                    raise ValueError
                value = dict(state=state, var_key=src["var_key"])
                if state == "saved":
                    if type(row["revision"]) is not int or not 1 <= row["revision"] < 2**63:
                        raise ValueError
                    value["revision"] = row["revision"]
                if state in ("skipped", "failed"):
                    value["reason"] = "标注已变化，保留当前版本" if state == "skipped" else "远端标注写入失败"
                checked.append(value)
            return {"results": checked}
        except (ValueError, OSError, TimeoutError, RuntimeError, httpx.HTTPError, TypeError, KeyError):
            raise HTTPException(409, "远端标注同步失败，请检查会话、配对和两端网关版本，再刷新标注") from None
