"""History queries, recording inventory and downloads for Host and Edge."""

from __future__ import annotations

import asyncio
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from .api_access import read_command
from .history import HistoryNotFoundError, HistoryValidationError
from .history_query_runner import HistoryQueryClosed, HistoryQueryQueueFull, HistoryQueryRunner
from .recording_library import inventory, recover
from .recording_storage import remove_segment, storage
from .remote import RemoteTransport
from .remote_api import remote_errors, remote_id


def history_forward_params(params):
    """Build Edge query params for a proxied History request.

    The local Host route parses comma-separated ``var_keys``/``kinds`` into
    lists.  Forwarding a list directly through httpx produces repeated query
    keys (``var_keys=one&var_keys=two``), while the Edge route declares a
    single string parameter and would only keep the last value.  Turn every
    sequence value back into one comma-joined string and drop local-only keys
    and ``None`` values.  ``device_id`` is filled in by ``history_remote``
    with the Edge device id.
    """

    forwarded = {}
    for key, value in params.items():
        if value is None or key == "device_id":
            continue
        if isinstance(value, (list, tuple, set)):
            items = sorted(value, key=str) if isinstance(value, set) else value
            text = ",".join(str(item) for item in items)
            if text:
                forwarded[key] = text
            continue
        forwarded[key] = value
    return forwarded


async def history_remote(bench, path, params, request=None):
    library = request is not None and request.query_params.get("scope") == "library"
    device_id = params.get("device_id") or bench.config.get("selected")
    unit = bench.devices.get(device_id)
    if library:
        if unit is None:
            raise HTTPException(404, "设备不存在")
        params["device_id"] = None
    if unit is None or not isinstance(unit.backend, RemoteTransport):
        return None
    forwarded = history_forward_params(params)
    if not library:
        forwarded["device_id"] = remote_id(unit)
    backend = unit.backend
    http = getattr(backend, "http", None)
    if http is not None and hasattr(http, "request"):
        # Do not go through RemoteTransport.request(): it collapses every
        # Edge error status into ValueError, which used to become 409.
        # Preserve the Edge business status (404/422/5xx) verbatim.
        try:
            response = await http.request("GET", path, params=forwarded)
        except remote_errors as exc:
            raise HTTPException(409, str(exc) or "远端网关不可达") from exc
        if response.is_error:
            try:
                payload = response.json()
                detail = payload.get("detail") if isinstance(payload, dict) else None
            except ValueError:
                detail = None
            if detail is None or detail == "" or detail == []:
                detail = f"Edge HTTP {response.status_code}"
            raise HTTPException(response.status_code, detail)
        try:
            result = response.json()
        except ValueError as exc:
            raise HTTPException(502, "远端历史响应不是有效 JSON") from exc
    else:
        # Test doubles / older backends without an HTTP client.
        try:
            result = await backend.request("GET", path, params=forwarded)
        except remote_errors as exc:
            status = getattr(exc, "status_code", None)
            if not isinstance(status, int):
                # RemoteHTTPError exposes ``status`` (``status_code`` is
                # accepted for older test doubles); preserve 404/422 from
                # an Edge proxy even when the backend has no raw client.
                status = getattr(exc, "status", None)
            if isinstance(status, int) and 400 <= status <= 599:
                raise HTTPException(status, str(exc) or f"Edge HTTP {status}") from exc
            raise HTTPException(409, str(exc) or "远端网关不可达") from exc
    if isinstance(result, dict) and "device_id" in result:
        result["device_id"] = unit.key
    return result


def history_local(function, *args, **params):
    """Call a local History query with the documented HTTP error mapping.

    Only explicit not-found/validation exceptions are mapped (404/422).
    SQLite/IO/RuntimeError and unexpected plain ValueError are left to the
    ASGI server as 500, so internal faults are never disguised as 422.
    """

    try:
        return function(*args, **params)
    except HistoryNotFoundError as exc:
        detail = exc.args[0] if exc.args else "找不到录制历史"
        raise HTTPException(404, str(detail)) from exc
    except HistoryValidationError as exc:
        raise HTTPException(422, str(exc)) from exc


def _history_worker(history, function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    finally:
        # Companion connections belong to the calling worker, not the event loop.
        history.release_thread_connection()


async def _local_query(request, function, *args, **kwargs):
    state = request.app.state
    if state.history_queries is None:
        # Keep the existing query semantics for long recordings. Limit queue
        # growth instead of cutting samples or imposing a new result deadline.
        state.history_queries = HistoryQueryRunner(max_workers=2, max_queue=8, default_timeout=None)
    try:
        return await state.history_queries.run(
            _history_worker, state.bench.history, history_local, function, *args, **kwargs)
    except (HistoryQueryQueueFull, HistoryQueryClosed) as exc:
        raise HTTPException(503, "历史查询繁忙，请稍后重试", headers={"Retry-After": "1"}) from exc


def history_router(require_edit):
    router = APIRouter()

    @router.get("/api/v1/history/storage")
    async def recording_storage(request: Request, device_id: str):
        require_edit(request)
        bench = request.app.state.bench
        if device_id not in bench.devices:
            raise HTTPException(404, "设备不存在")
        remote = await history_remote(bench, "history/storage", {"device_id": device_id})
        if remote is not None:
            return remote
        result = await asyncio.to_thread(storage, bench.recorder)
        result.update(await _local_query(request, inventory, bench.history, bench.recorder, device_id))
        result["owner"] = device_id
        return result

    @router.get("/api/v1/history/firmware")
    async def firmware_library(request: Request, device_id: str, digest: str = ""):
        require_edit(request)
        bench = request.app.state.bench
        unit = bench.devices.get(device_id)
        if not unit:
            raise HTTPException(404, "设备不存在")
        if digest and (len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest)):
            raise HTTPException(422, "无效索引")
        if isinstance(unit.backend, RemoteTransport):
            try:
                return await unit.backend.request("GET", "history/firmware", params={
                    "device_id": remote_id(unit), "digest": digest}, timeout=30)
            except remote_errors as exc:
                raise HTTPException(409, "请更新车端网关或刷新索引") from exc
        if digest:
            try:
                return bench.store.index(digest)
            except KeyError as exc:
                raise HTTPException(404, "找不到索引") from exc
        active = {u.index["digest"] for u in bench.devices.values() if u.index}
        return [dict(row, active=row["digest"] in active) for row in bench.store.list_indexes()]

    @router.post("/api/v1/history/recover")
    @router.post("/api/v1/history/remove-index")
    async def library_action(request: Request):
        require_edit(request)
        bench = request.app.state.bench
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise HTTPException(415, "需要 JSON 请求")
        body = await read_command(request)
        action = request.url.path.rsplit("/", 1)[1]
        async with bench.lock:
            key = body.get("device_id")
            unit = bench.devices.get(key) if isinstance(key, str) else None
            if not unit or not body.get("session_id") or body["session_id"] != unit.backend.session:
                raise HTTPException(409, "设备会话已切换")
            if isinstance(unit.backend, RemoteTransport):
                forwarded = {k: body.get(k) for k in ("name", "size_bytes", "mtime", "digest")}
                forwarded.update(device_id=remote_id(unit), session_id=unit.backend.session)
                backend = unit.backend
            elif action == "remove-index":
                digest = body.get("digest")
                if not isinstance(digest, str) or any(
                        u.index and u.index["digest"] == digest for u in bench.devices.values()):
                    raise HTTPException(409, "索引无效或仍在使用")
                with bench.store.db:
                    if not bench.store.db.execute("DELETE FROM idx WHERE digest=?", (digest,)).rowcount:
                        raise HTTPException(409, "索引已变化，请刷新")
                bench.store.cached.pop(digest, None)
                return {"deleted": digest}
            else:
                backend = None
        if backend:
            try:
                return await backend.request("POST", "history/" + action, json=forwarded, timeout=120)
            except remote_errors as exc:
                raise HTTPException(409, "车端未确认操作，请刷新核对 · " + str(exc)) from exc

        def repair():
            with request.app.state.retention._run_lock:
                return recover(bench.history, bench.recorder, body)
        try:
            return await asyncio.to_thread(_history_worker, bench.history, repair)
        except (KeyError, ValueError, TypeError, OverflowError, OSError) as exc:
            raise HTTPException(409, "无法恢复索引 · " + str(exc)) from exc

    @router.post("/api/v1/history/remove-segment")
    async def remove_recording_segment(request: Request):
        require_edit(request)
        bench = request.app.state.bench
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise HTTPException(415, "需要 JSON 请求")
        body = await read_command(request)
        async with bench.lock:
            key = body.get("device_id")
            unit = bench.devices.get(key) if isinstance(key, str) else None
            if not unit or not body.get("session_id") or body["session_id"] != unit.backend.session:
                raise HTTPException(409, "设备会话已切换")
            if isinstance(unit.backend, RemoteTransport):
                try:
                    return await unit.backend.request("POST", "history/remove-segment", json={
                        "device_id": remote_id(unit), "session_id": unit.backend.remote.get("session_id"),
                        "name": body.get("name"), "size_bytes": body.get("size_bytes"),
                        "recorded_device": body.get("recorded_device")})
                except remote_errors as exc:
                    raise HTTPException(409, "车端未确认删除，请检查版本并刷新文件列表") from exc
            def remove():
                with request.app.state.retention._run_lock:
                    return remove_segment(bench.history, bench.recorder, body.get("recorded_device") or key, body.get("name"), body.get("size_bytes"))
            try:
                return await asyncio.to_thread(_history_worker, bench.history, remove)
            except (KeyError, ValueError, OSError, OverflowError) as exc:
                raise HTTPException(409, "分片无法删除，请确认录制已停止并刷新列表") from exc

    @router.get("/api/v1/recordings")
    async def recordings(request: Request):
        require_edit(request)
        bench = request.app.state.bench
        return bench.recorder.file_list()

    @router.get("/api/v1/history/sessions")
    async def history_sessions(request: Request, device_id: str = "", build_id: str = "",
                               session_id: str = "", status: str = "", incomplete: bool | None = None,
                               origin: str = "", from_ms: int | None = None, to_ms: int | None = None,
                               page: int = 1, page_size: int = 20, order: str = "desc"):
        require_edit(request)
        bench = request.app.state.bench
        params = dict(device_id=device_id or None, build_id=build_id or None,
                      session_id=session_id or None, status=status or None,
                      incomplete=incomplete, origin=origin or None,
                      from_ms=from_ms, to_ms=to_ms, page=page, page_size=page_size, order=order)
        remote = await history_remote(bench, "history/sessions", params, request)
        if remote is not None:
            return remote
        return await _local_query(request, bench.history.list_sessions, **params)

    @router.get("/api/v1/history/sessions/{session_id}")
    async def history_session(session_id: str, request: Request, device_id: str = ""):
        require_edit(request)
        bench = request.app.state.bench
        params = dict(device_id=device_id or None)
        remote = await history_remote(bench, "history/sessions/" + quote(session_id, safe=""), params, request)
        if remote is not None:
            return remote
        return await _local_query(request, bench.history.get_session, session_id)

    @router.get("/api/v1/history/segments")
    async def history_segments(request: Request, device_id: str = "", build_id: str = "",
                               session_id: str = "", include_incomplete: bool = True,
                               include_corrupt: bool = True, verify: str = "auto",
                               from_ms: int | None = None, to_ms: int | None = None,
                               from_us: int | None = None, to_us: int | None = None,
                               page: int = 1, page_size: int = 100):
        require_edit(request)
        bench = request.app.state.bench
        params = dict(device_id=device_id or None, build_id=build_id or None,
                      session_id=session_id or None, include_incomplete=include_incomplete,
                      include_corrupt=include_corrupt, verify=verify,
                      from_ms=from_ms, to_ms=to_ms, from_us=from_us, to_us=to_us,
                      page=page, page_size=page_size)
        remote = await history_remote(bench, "history/segments", params, request)
        if remote is not None:
            return remote
        return await _local_query(request, bench.history.list_segments, **params)

    @router.get("/api/v1/history/samples")
    async def history_samples(request: Request, device_id: str = "", build_id: str = "",
                              session_id: str = "", var_key: str = "", var_keys: str = "",
                              call_site: str = "", source: str = "", line: int | None = None,
                              from_ms: int | None = None, to_ms: int | None = None,
                              from_us: int | None = None, to_us: int | None = None,
                              max_points: int | None = None, include_incomplete: bool = True,
                              include_corrupt: bool = True, page: int = 1,
                              page_size: int | None = None, order: str = "asc"):
        require_edit(request)
        bench = request.app.state.bench
        keys = [item.strip() for item in var_keys.split(",") if item.strip()] or None
        params = dict(device_id=device_id or None, build_id=build_id or None,
                      session_id=session_id or None, var_key=var_key or None, var_keys=keys,
                      call_site=call_site or None, source=source or None, line=line,
                      from_ms=from_ms, to_ms=to_ms, from_us=from_us, to_us=to_us,
                      max_points=max_points, include_incomplete=include_incomplete,
                      include_corrupt=include_corrupt, page=page, page_size=page_size, order=order)
        remote = await history_remote(bench, "history/samples", params, request)
        if remote is not None:
            return remote
        return await _local_query(request, bench.history.query_samples, **params)

    @router.get("/api/v1/history/events")
    async def history_events(request: Request, device_id: str = "", build_id: str = "",
                             session_id: str = "", kind: str = "", kinds: str = "",
                             var_key: str = "", call_site: str = "", source: str = "",
                             line: int | None = None, file_key: int | None = None,
                             site_id: int | None = None, actor: str = "", request_id: str = "",
                             level: str = "", text: str = "", text_contains: str = "",
                             from_ms: int | None = None, to_ms: int | None = None,
                             from_us: int | None = None, to_us: int | None = None,
                             page: int = 1, page_size: int = 100, order: str = "desc"):
        require_edit(request)
        bench = request.app.state.bench
        kinds_list = [item.strip() for item in kinds.split(",") if item.strip()] or None
        params = dict(device_id=device_id or None, build_id=build_id or None,
                      session_id=session_id or None, kind=kind or None, kinds=kinds_list,
                      var_key=var_key or None, call_site=call_site or None,
                      source=source or None, line=line, file_key=file_key, site_id=site_id,
                      actor=actor or None, request_id=request_id or None, level=level or None,
                      text=text or None, text_contains=text_contains or None,
                      from_ms=from_ms, to_ms=to_ms, from_us=from_us, to_us=to_us,
                      page=page, page_size=page_size, order=order)
        remote = await history_remote(bench, "history/events", params, request)
        if remote is not None:
            return remote
        return await _local_query(request, bench.history.query_events, **params)

    @router.get("/api/v1/history/params")
    async def history_params(request: Request, device_id: str = "", build_id: str = "",
                             session_id: str = "", var_key: str = "", result: str = "",
                             actor: str = "", request_id: str = "", from_ms: int | None = None,
                             to_ms: int | None = None, page: int = 1, page_size: int = 100,
                             order: str = "desc"):
        require_edit(request)
        bench = request.app.state.bench
        params = dict(device_id=device_id or None, build_id=build_id or None,
                      session_id=session_id or None, var_key=var_key or None,
                      result=result or None, actor=actor or None, request_id=request_id or None,
                      from_ms=from_ms, to_ms=to_ms, page=page, page_size=page_size, order=order)
        remote = await history_remote(bench, "history/params", params, request)
        if remote is not None:
            return remote
        return await _local_query(request, bench.history.query_params, **params)

    @router.get("/api/v1/history/stats")
    async def history_stats(request: Request, device_id: str = "", build_id: str = "",
                            session_id: str = "", var_key: str = "", var_keys: str = "",
                            call_site: str = "", source: str = "", line: int | None = None,
                            from_ms: int | None = None, to_ms: int | None = None,
                            from_us: int | None = None, to_us: int | None = None,
                            include_incomplete: bool = True, include_corrupt: bool = True):
        require_edit(request)
        bench = request.app.state.bench
        keys = [item.strip() for item in var_keys.split(",") if item.strip()] or None
        params = dict(device_id=device_id or None, build_id=build_id or None,
                      session_id=session_id or None, var_key=var_key or None, var_keys=keys,
                      call_site=call_site or None, source=source or None, line=line,
                      from_ms=from_ms, to_ms=to_ms, from_us=from_us, to_us=to_us,
                      include_incomplete=include_incomplete, include_corrupt=include_corrupt)
        remote = await history_remote(bench, "history/stats", params, request)
        if remote is not None:
            return remote
        return await _local_query(request, bench.history.stats, **params)

    @router.get("/api/v1/recordings/{filename}")
    async def download_recording(filename: str, request: Request, device_id: str = ""):
        require_edit(request)
        bench = request.app.state.bench
        import re
        if not re.fullmatch(r"[0-9a-f]{32}-[0-9]+\.mcap(?:\.incomplete)?", filename):
            raise HTTPException(404, "录制分段未完成或不存在")
        if device_id:
            unit = bench.devices.get(device_id)
            if not unit:
                raise HTTPException(404, "设备不存在")
            if isinstance(unit.backend, RemoteTransport):
                client = unit.backend.http
                try:
                    response = await client.send(client.build_request("GET", "recordings/" + filename),
                                                 stream=True)
                except remote_errors as exc:
                    raise HTTPException(502, "车端下载失败") from exc
                if response.status_code != 200:
                    await response.aclose()
                    raise HTTPException(404, "车端分片不可用")

                async def relay():
                    try:
                        async for chunk in response.aiter_bytes():
                            yield chunk
                    finally:
                        await response.aclose()
                return StreamingResponse(relay(), media_type="application/mcap",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})
        file = bench.recorder.folder / filename
        if file.is_symlink() or not file.is_file():
            raise HTTPException(404, "找不到录制分段")

        async def stream():
            with file.open("rb") as source:
                while chunk := await asyncio.to_thread(source.read, 64 * 1024):
                    yield chunk
                    await asyncio.sleep(0.125)
        return StreamingResponse(stream(), media_type="application/mcap",
                                 headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    return router
