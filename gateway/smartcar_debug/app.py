"""Both gateway roles assemble the same API and device services."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import copy
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
import httpx
from urllib.parse import quote

from . import __version__
from .annotations import VariableAnnotations
from .history import HistoryNotFoundError, HistoryValidationError
from .history_sync import HistorySync, HistorySyncError
from .index import MAX_ARTIFACT, MAX_INDEX
from .mock import MockTransport, demo_index
from .remote import RemoteHTTPError, RemoteTransport
from .retention_service import RetentionService
from .recording_library import inventory, recover
from .recording_storage import recover_deletions, remove_segment, storage
from .serial_device import ports
from .store import Store
from .workbench import Client, Conflict, Workbench

SERVICE = "smartcar-debug"


async def bounded_body(request, maximum):
    data = bytearray()
    async for chunk in request.stream():
        if len(chunk) > maximum - len(data):
            raise HTTPException(413, "上传超出限制")
        data.extend(chunk)
    return bytes(data)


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


def create_app(settings):
    logs_enabled = os.environ.get("SMARTCAR_LOGS", "1") != "0"

    @asynccontextmanager
    async def lifespan(app):
        nonlocal store, edge_id, bench
        store = Store(settings.data_dir)
        app.state.store = store
        # One shared annotation service per process, created on the same
        # thread as the Store.  Routes were registered in create_app and
        # resolve it lazily from app.state at request time.
        app.state.annotations = VariableAnnotations(store)
        bench = Workbench(settings, store, instance_id)
        app.state.bench = bench
        edge_id = settings.edge_id or store.get("edge_id")
        if settings.mode == "edge" and not edge_id:
            edge_id = uuid4().hex
            store.put("edge_id", edge_id)
        if settings.demo:
            names = ("demo-a", "demo-b") if settings.mode == "host" else (f"{edge_id}-mcu",)
            for name in names:
                index = store.insert(demo_index(name), "demo")
                bench.add_device(name, name, MockTransport(index), index)
        worker = asyncio.create_task(bench.collect())
        recover_deletions(bench.history, bench.recorder)
        retention = RetentionService(bench.history, bench.recorder, settings)
        saved_policy = store.get("retention/policy", {})
        if isinstance(saved_policy, dict) and saved_policy:
            try:
                retention.update_policy(saved_policy)
            except ValueError:
                pass
        app.state.retention = retention
        retention_worker = asyncio.create_task(retention.run())
        app.state.retention_task = retention_worker
        log_worker = None
        if logs_enabled:
            from .log_service import LogService

            app.state.log_service = LogService(bench)
            bench.log_service = app.state.log_service
            log_worker = asyncio.create_task(app.state.log_service.run())
        connector = asyncio.create_task(managed_serial()) if settings.mode == "edge" and settings.serial_port else None
        file_watcher = asyncio.create_task(watch_firmware()) if settings.mode == "host" and settings.watch_elf else None
        try:
            yield
        finally:
            retention.request_stop()
            retention_task = getattr(app.state, "retention_task", retention_worker)
            if retention_task is not None:
                _done, pending = await asyncio.wait({retention_task}, timeout=15)
                if pending:
                    retention_task.cancel()
                await asyncio.gather(retention_task, return_exceptions=True)
            worker.cancel()
            if log_worker:
                log_worker.cancel()
                await asyncio.gather(log_worker, return_exceptions=True)
            if connector:
                connector.cancel()
                await asyncio.gather(connector, return_exceptions=True)
            if file_watcher:
                file_watcher.cancel()
                await asyncio.gather(file_watcher, return_exceptions=True)
            await asyncio.gather(worker, return_exceptions=True)
            if bench.recorder.active:
                bench.recorder.stop("网关停止")
            if bench.recorder.thread:
                await asyncio.to_thread(bench.recorder.thread.join, 3)
            bench.history.close()
            await asyncio.gather(*(device.close() for device in bench.devices.values()), return_exceptions=True)
            bench.streams.close()
            bench.vofa.close()
            store.db.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    store = None
    bench = None

    @app.middleware("http")
    async def proxy_remote_services(request: Request, call_next):
        prefix = "/api/v1/annotations"
        annotation_route = request.url.path == prefix or request.url.path.startswith(prefix + "/")
        retention_route = request.url.path in {"/api/v1/retention", "/api/v1/retention/run"}
        if bench is not None and settings.mode == "host" and (annotation_route or retention_route):
            unit = bench.devices.get(bench.config.get("selected"))
            backend = unit.backend if unit is not None else None
            if isinstance(backend, RemoteTransport):
                if backend.closed or getattr(backend.http, "is_closed", False):
                    return JSONResponse({"detail": "远端连接已断开，请重新连接香橙派"}, status_code=409)
                body = await request.body()
                route = request.url.path.removeprefix("/api/v1/")
                try:
                    response = await backend.http.request(
                        request.method, route,
                        params=list(request.query_params.multi_items()),
                        content=body if body else None,
                        headers={"content-type": request.headers.get("content-type")}
                        if body and request.headers.get("content-type") else None,
                    )
                except (ValueError, OSError, TimeoutError, httpx.HTTPError, RuntimeError) as exc:
                    return JSONResponse(
                        {"detail": str(exc) or "远端标注服务不可达"}, status_code=409,
                    )
                return Response(
                    content=response.content, status_code=response.status_code,
                    media_type=response.headers.get("content-type"),
                )
        return await call_next(request)
    parse_gate = asyncio.Lock()
    instance_id = uuid4().hex
    edge_id = settings.edge_id

    def principal(request):
        token = request.headers.get("authorization", "")
        if settings.mode != "edge" or request.url.scheme != "https" or not token.startswith("Bearer "):
            return None
        if len(token) > 263:
            return None
        fingerprint = sha256(token[7:].encode()).hexdigest()
        return next((name for name, expected in settings.pairing.items()
                     if hmac.compare_digest(fingerprint, expected)), None)

    def require_local(request):
        peer = request.client.host if request.client else ""
        host = request.url.hostname
        if peer not in {"127.0.0.1", "::1", "testclient"} or host not in {"127.0.0.1", "::1", "localhost", "testserver"}:
            raise HTTPException(403, "当前连接只允许查看")
        origin = request.headers.get("origin")
        if origin and origin != f"{request.url.scheme}://{request.headers.get('host')}":
            raise HTTPException(403, "请求来源与网关不同")

    def require_edit(request):
        if caller := principal(request):
            origin = request.headers.get("origin")
            if origin and origin != f"{request.url.scheme}://{request.headers.get('host')}":
                raise HTTPException(403, "请求来源与网关不同")
            return caller
        require_local(request)
        return "local"

    if logs_enabled:
        from .log_service import install_routes

        install_routes(app, require_edit, principal, bounded_body)

    from .annotation_routes import create_annotation_router

    app.include_router(create_annotation_router(
        require_edit=require_edit,
        bounded_body=bounded_body,
    ))

    async def managed_serial():
        delay = 1
        while True:
            if not bench.managed["configured"]:
                if bench.set_managed("disabled"):
                    bench.publish()
                await asyncio.sleep(2)
                continue
            if bench.config.get("stop_managed_serial"):
                if bench.set_managed("paused", attempts=0):
                    bench.publish()
                bench.managed_wake.clear()
                try:
                    await asyncio.wait_for(bench.managed_wake.wait(), timeout=2)
                except TimeoutError:
                    pass
                continue
            if any(device.backend.online for device in bench.devices.values()):
                if bench.set_managed("online", attempts=0, error=""):
                    bench.publish()
                delay = 1
                await asyncio.sleep(1)
                continue
            attempts = bench.managed["attempts"] + 1
            if bench.set_managed("connecting", attempts=attempts):
                bench.publish()
            try:
                await bench.connect_serial(None, settings.serial_port)
            except (OSError, ValueError, TimeoutError) as exc:
                message = str(exc) or type(exc).__name__
                if bench.set_managed("retrying", attempts=attempts, error=message, retry_ms=delay * 1000):
                    bench.publish()
                bench.managed_wake.clear()
                try:
                    await asyncio.wait_for(bench.managed_wake.wait(), timeout=delay)
                except TimeoutError:
                    delay = min(30, delay * 2)
                else:
                    delay = 1
                continue
            delay = 1
            if bench.set_managed("online", attempts=0, error=""):
                bench.publish()
            await asyncio.sleep(1)

    async def parse_index(raw, source):
        async with parse_gate:
            cached = store.parse_existing(raw)
            if cached:
                return cached
            store.parses += 1
            value = await asyncio.to_thread(store.parse, raw)
            return store.insert(value, source)

    async def watch_firmware():
        artifact = Path(settings.watch_elf)
        previous = None
        handled = None
        while True:
            await asyncio.sleep(1)
            try:
                before = artifact.stat()
                fingerprint = (before.st_size, before.st_mtime_ns)
                if fingerprint == previous and fingerprint != handled and before.st_size <= MAX_ARTIFACT:
                    data = await asyncio.to_thread(artifact.read_bytes)
                    after = artifact.stat()
                    if fingerprint == (after.st_size, after.st_mtime_ns):
                        handled = fingerprint
                        await parse_index(data, "host-build")
                previous = fingerprint
            except (OSError, ValueError, TypeError):
                continue
            except Exception:
                # An interrupted or invalid build must not replace the active index.
                continue

    @app.get("/api/v1/health")
    async def health(request: Request):
        ca_loaded = False
        if settings.remote_ca:
            try:
                ca_loaded = Path(settings.remote_ca).is_file()
            except OSError:
                ca_loaded = False
        return dict(service=SERVICE, api_version=1, instance_id=instance_id, mode=settings.mode,
                    edge_id=edge_id, name=settings.name, demo=settings.demo, parses=store.parses,
                    paired=principal(request) is not None, mcu_handshake="v2-direct", watch_schemes=True,
                    version=__version__, config_path=settings.config_path,
                    tls=bool(settings.tls_cert), remote_ca=ca_loaded,
                    managed=bench.managed_view(),
                    capabilities=["indexes", "mock" if settings.demo else "serial",
                                  "workbench", "workspace" if settings.mode == "host" else "vehicle",
                                  "schemes", "groups", "demand", "flash_records", "flash_boot_list",
                                  "scheme_export", "scheme_import", "reconnect",
                                  "vofa_selection", "managed_recover", "log_groups",
                                  "annotations"])

    @app.get("/api/v1/devices")
    async def devices_list():
        return [device.state() for device in bench.devices.values()]

    @app.get("/api/v1/retention")
    async def retention_status():
        """Read-only automatic-retention status (no delete/run endpoint)."""

        service = getattr(app.state, "retention", None)
        if service is None:
            return RetentionService.static_status(settings)
        return service.status()

    @app.post("/api/v1/retention")
    async def retention_update(request: Request):
        require_edit(request)
        data = await read_command(request)
        service = getattr(app.state, "retention", None)
        if service is None:
            raise HTTPException(503, "保留服务尚未启动")
        try:
            status = service.update_policy(data)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        store.put("retention/policy", service.policy_settings())
        if status.get("enabled"):
            task = getattr(app.state, "retention_task", None)
            if task is None or task.done():
                app.state.retention_task = asyncio.create_task(service.run())
        return status

    @app.post("/api/v1/retention/run")
    async def retention_run(request: Request):
        require_edit(request)
        service = getattr(app.state, "retention", None)
        if service is None:
            raise HTTPException(503, "保留服务尚未启动")
        return await asyncio.to_thread(service.run_once)

    @app.get("/api/v1/ports")
    async def port_list(request: Request):
        require_local(request)
        return [] if settings.demo else await asyncio.to_thread(ports)

    @app.post("/api/v1/connect")
    async def connect(request: Request):
        require_edit(request)
        command = await read_command(request)
        if settings.mode == "edge" and (not settings.serial_port or command.get("port") != settings.serial_port):
            raise HTTPException(403, "Edge 只连接部署时明确配置的串口")
        try:
            return await bench.connect_serial(command.get("stable_id"), command.get("port"), command.get("baud"))
        except (ValueError, OSError, TimeoutError) as exc:
            raise HTTPException(422, str(exc) or "设备连接超时") from exc

    @app.post("/api/v1/managed/recover")
    async def recover_managed(request: Request):
        require_edit(request)
        raw = await request.body()
        data = {}
        if raw:
            try:
                data = json.loads(raw)
            except ValueError as exc:
                raise HTTPException(422, "请求格式无效") from exc
        if settings.mode == "edge":
            if data.get("device_id"):
                target = bench.devices.get(data["device_id"])
                if target is None:
                    raise HTTPException(404, "设备不存在")
                if data.get("session_id") and data["session_id"] != target.backend.session:
                    raise HTTPException(409, "设备会话已切换")
            try:
                return await bench.recover_managed()
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        unit = bench.devices.get(bench.config["selected"])
        if not unit or not isinstance(unit.backend, RemoteTransport):
            raise HTTPException(422, "请先选择一台远程车辆")
        try:
            return await unit.backend.request("POST", "managed/recover", json={
                "device_id": remote_id(unit), "session_id": unit.backend.session,
            })
        except remote_errors as exc:
            raise HTTPException(409, str(exc) or "远端托管恢复失败") from exc

    def handshake(unit):
        return {
            "protocol": unit.backend.protocol,
            "build_id": unit.backend.build_id,
            "slots": unit.backend.slots,
            "min_period": unit.backend.min_period,
            "param_flash": bool((unit.backend.remote if isinstance(unit.backend, RemoteTransport) else {})
                                .get("param_flash", getattr(unit.backend, "features", 0) & 4)),
            "image": bool(getattr(unit.backend, "image_supported", False)),
            "transport": "remote" if isinstance(unit.backend, RemoteTransport) else "usb_cdc",
        }

    def remote_id(unit):
        value = (getattr(unit.backend, "remote", {}) or {}).get("device_id")
        if not value:
            raise HTTPException(409, "远端设备标识尚未建立")
        return value

    remote_errors = (ValueError, OSError, TimeoutError, httpx.HTTPError)

    async def history_remote(path, params, request=None):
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

    @app.post("/api/v1/devices/{device_id}/reconnect")
    async def reconnect_device(device_id: str, request: Request):
        require_edit(request)
        raw = await request.body()
        data = {}
        if raw:
            try:
                data = json.loads(raw)
            except ValueError as exc:
                raise HTTPException(422, "请求格式无效") from exc
        unit = bench.devices.get(device_id)
        if unit is None:
            raise HTTPException(404, "找不到设备")
        if isinstance(unit.backend, RemoteTransport):
            try:
                managed = await unit.backend.request("POST", "managed/recover", json={
                    "device_id": remote_id(unit), "session_id": unit.backend.session,
                })
            except remote_errors as exc:
                raise HTTPException(409, str(exc) or "远端网关不可达") from exc
            try:
                await unit.backend.refresh()
            except remote_errors as exc:
                raise HTTPException(409, str(exc) or "远端刷新失败") from exc
            return {"device_id": device_id, "state": managed.get("state"),
                    "paused": managed.get("paused"), "retry_at": managed.get("retry_at"),
                    "last_error": managed.get("last_error"), "managed": managed,
                    "handshake": handshake(unit), "snapshot": bench.snapshot()}
        try:
            result = await bench.reconnect(device_id, data.get("session_id"))
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except (ValueError, OSError, TimeoutError) as exc:
            raise HTTPException(422, str(exc) or "重连失败") from exc
        managed = result if "paused" in result else bench.managed_view()
        current = bench.devices.get(device_id) or unit
        return {"device_id": device_id, "state": managed.get("state"),
                "paused": managed.get("paused"), "retry_at": managed.get("retry_at"),
                "last_error": managed.get("last_error"), "managed": managed,
                "handshake": handshake(current), "snapshot": bench.snapshot()}

    @app.get("/api/v1/demand")
    async def demand(device_id: str = ""):
        unit = bench.devices.get(device_id or bench.config["selected"])
        if unit is None:
            raise HTTPException(404, "设备不存在")
        if isinstance(unit.backend, RemoteTransport):
            try:
                remote = await unit.backend.request("GET", "demand", params={
                    "device_id": remote_id(unit)})
            except remote_errors as exc:
                raise HTTPException(409, str(exc)) from exc
            return dict(remote, device_id=unit.key)
        return bench.demand_view(unit)

    @app.get("/api/v1/flash")
    @app.get("/api/v1/flash/records")
    async def flash_records(request: Request, device_id: str = ""):
        require_edit(request)
        unit = bench.devices.get(device_id or bench.config["selected"])
        if unit is None:
            raise HTTPException(404, "设备不存在")
        if isinstance(unit.backend, RemoteTransport):
            try:
                remote = await unit.backend.request("GET", "flash",
                                                     params={"device_id": remote_id(unit)})
            except remote_errors as exc:
                raise HTTPException(409, str(exc)) from exc
            result = dict(remote, device_id=unit.key, source="edge")
            boot = result.pop("boot_list", None)
            if (isinstance(boot, dict) and unit.backend.online and unit.index
                    and remote.get("device_id") == boot.get("device_id") == remote_id(unit)
                    and remote.get("build_id") == boot.get("build_id") == unit.backend.build_id
                    and boot.get("session_id") == unit.backend.session
                    and boot.get("index_digest") == unit.index["digest"]):
                result["boot_list"] = dict(boot, device_id=unit.key)
            return result
        return await bench.flash_view(unit)

    @app.get("/api/v1/schemes/export")
    async def scheme_export(request: Request, scheme_id: str = "", name: str = "", device_id: str = ""):
        require_edit(request)
        ref = scheme_id or name
        if device_id:
            unit = bench.devices.get(device_id)
            if unit is None:
                raise HTTPException(404, "设备不存在")
            if isinstance(unit.backend, RemoteTransport):
                try:
                    return await unit.backend.request("GET", "schemes/export",
                                                      params={"scheme_id": scheme_id, "name": name})
                except remote_errors as exc:
                    raise HTTPException(409, str(exc)) from exc
        try:
            return bench.export_scheme(ref)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/v1/schemes/import")
    async def scheme_import(request: Request):
        require_edit(request)
        try:
            data = json.loads(await bounded_body(request, 1024 * 1024))
        except (ValueError, RecursionError) as exc:
            raise HTTPException(422, "请求格式无效") from exc
        if not isinstance(data, dict):
            raise HTTPException(422, "请求格式无效")
        document = data.get("document") if "document" in data else data
        target = data.get("target_device_id") or ""
        device_id = data.get("device_id") or ""
        unit = bench.devices.get(device_id) if device_id else None
        if unit is not None and isinstance(unit.backend, RemoteTransport):
            remote_target = remote_id(unit) if target in {"", unit.key} else target
            try:
                answer = await unit.backend.request("POST", "schemes/import", json={
                    "document": document, "name": data.get("name", ""),
                    "target_device_id": remote_target,
                })
            except remote_errors as exc:
                raise HTTPException(409, str(exc)) from exc
            try:
                await unit.backend.refresh()
            except remote_errors as exc:
                raise HTTPException(409, str(exc) or "远端刷新失败") from exc
            return {"snapshot": bench.snapshot(), "import_report": answer.get("import_report", {})}
        if target and target in bench.devices:
            unit = bench.devices[target]
            if isinstance(unit.backend, RemoteTransport):
                remote_target = remote_id(unit)
                try:
                    answer = await unit.backend.request("POST", "schemes/import", json={
                        "document": document, "name": data.get("name", ""),
                        "target_device_id": remote_target,
                    })
                except remote_errors as exc:
                    raise HTTPException(409, str(exc)) from exc
                try:
                    await unit.backend.refresh()
                except remote_errors as exc:
                    raise HTTPException(409, str(exc) or "远端刷新失败") from exc
                return {"snapshot": bench.snapshot(), "import_report": answer.get("import_report", {})}
        try:
            return await bench.import_scheme(document, data.get("name"), target or None)
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/v1/edges")
    async def edges(request: Request):
        require_local(request)
        return list(store.get("edges", {}).values())

    @app.post("/api/v1/edges")
    async def join_edge(request: Request):
        require_local(request)
        command = await read_command(request)
        endpoint = str(command.get("endpoint") or "").strip()
        edge_id = str(command.get("edge_id") or "").strip()
        alias = str(command.get("alias") or "").strip()
        token = command.get("token") or settings.edge_token or os.environ.get("SMARTCAR_EDGE_TOKEN", "")
        try:
            if not endpoint:
                raise ValueError("????????")
            if not edge_id or not alias:
                verify = settings.remote_ca or True
                async with httpx.AsyncClient(timeout=8, verify=verify, trust_env=False) as client:
                    response = await client.get(endpoint.rstrip("/") + "/api/v1/health")
                    response.raise_for_status()
                    health = response.json()
                edge_id = edge_id or str(health.get("edge_id") or "").strip()
                alias = alias or str(health.get("name") or edge_id).strip()
            return await bench.connect_remote(endpoint, edge_id, alias, token)
        except remote_errors as exc:
            raise HTTPException(422, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(502, "无法连接车端 HTTPS 服务") from exc

    @app.post("/api/v1/remote/udp")
    async def register_udp(request: Request):
        caller = principal(request)
        if not caller:
            raise HTTPException(403, "UDP 数据需要 HTTPS 配对")
        data = await read_command(request)
        unit = bench.devices.get(data.get("device_id"))
        if not unit or not unit.backend.online or unit.backend.session != data.get("session_id"):
            raise HTTPException(409, "设备会话已过期")
        try:
            return bench.streams.register(request.client.host, data.get("port"), caller, unit.key, unit.backend.session)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/v1/remote/heartbeat")
    async def heartbeat(request: Request):
        caller = principal(request)
        if not caller:
            raise HTTPException(403, "UDP 数据需要 HTTPS 配对")
        data = await read_command(request)
        try:
            bench.streams.renew(data.get("connection_id"), caller, request.client.host, data.get("session_id"),
                                data.get("images", False))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": True}

    @app.get("/api/v1/workspace")
    async def workspace():
        return bench.snapshot()

    @app.get("/api/v1/latest")
    async def latest():
        bench.last_client = asyncio.get_running_loop().time()
        bench.idled = False
        # Legacy fields (session_id/values) are unchanged; per_key adds the
        # variable-level receipt timestamp/age/sequence/generation so writers
        # can reject a stale target key even while the device as a whole is
        # fresh.
        return {key: device.latest()
                for key, device in bench.devices.items() if device.backend.online}

    @app.get("/api/v1/vofa")
    async def vofa_status(request: Request):
        require_local(request)
        status = bench.vofa.status()
        unit = bench.devices.get(bench.config["selected"])
        name, scheme, _ = bench._active_scheme(bench.config)
        status["selection"] = copy.deepcopy(
            (scheme or {}).get("vofa") or bench.config.get("vofa") or {})
        status["log_forwarding"] = "plugin"
        status["capabilities"] = {"gateway_wave": True, "gateway_log": False, "firewater": False}
        return status

    @app.post("/api/v1/vofa")
    async def vofa_control(request: Request):
        require_local(request)
        if settings.mode != "host":
            raise HTTPException(403, "在运行 VOFA+ 的电脑上使用本机 Host")
        command = await read_command(request)
        async with bench.lock:
            if command.get("action") == "stop":
                bench.vofa.close()
                unit = bench.devices.get(bench.config["selected"])
                if unit and unit.backend.online:
                    try:
                        await unit.configure(bench.desired(unit, bench.config))
                    except (ValueError, OSError, TimeoutError):
                        pass
                bench.publish()
                return bench.vofa.status()
            if command.get("action") not in {"start", "select"}:
                raise HTTPException(422, "未知 VOFA 操作")
            unit = bench.devices.get(bench.config["selected"])
            if not unit or not unit.backend.online or not unit.index or (
                    unit.key, unit.backend.session, unit.index["digest"]) != (
                        command.get("device_id"), command.get("session_id"), command.get("index")):
                raise HTTPException(409, "设备或固件索引已切换")
            keys = command.get("keys")
            port = command.get("port", 9871)
            period_ms = command.get("period_ms", 20)
            try:
                if not isinstance(keys, list) or not 1 <= len(keys) <= 32:
                    raise ValueError("请选择 1–32 个变量")
                if len(set(keys)) != len(keys) or any(key not in unit.variables for key in keys):
                    raise ValueError("VOFA 波形变量重复或不在当前索引")
                config = copy.deepcopy(bench.config)
                await bench.save_vofa(config, unit, {
                    "wave": {"keys": list(keys), "port": port, "period_ms": period_ms},
                })
                if command.get("action") == "select":
                    bench.commit(config)
                    return bench.vofa.status()
                started = bench.vofa.start(unit, keys, port, period_ms)
                try:
                    await unit.configure(bench.desired(unit, config))
                except BaseException:
                    bench.vofa.close()
                    raise
                bench.commit(config)
                return started
            except (OSError, ValueError) as exc:
                raise HTTPException(422, str(exc)) from exc

    @app.get("/api/v1/history/storage")
    async def recording_storage(request: Request, device_id: str):
        require_edit(request)
        if device_id not in bench.devices:
            raise HTTPException(404, "设备不存在")
        remote = await history_remote("history/storage", {"device_id": device_id})
        if remote is not None:
            return remote
        result = await asyncio.to_thread(storage, bench.recorder)
        result.update(await asyncio.to_thread(inventory, bench.history, bench.recorder, device_id))
        result["owner"] = device_id
        return result

    @app.get("/api/v1/history/firmware")
    async def firmware_library(request: Request, device_id: str, digest: str = ""):
        require_edit(request)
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
            return await get_index(digest)
        active = {u.index["digest"] for u in bench.devices.values() if u.index}
        return [dict(row, active=row["digest"] in active) for row in store.list_indexes()]

    @app.post("/api/v1/history/recover")
    @app.post("/api/v1/history/remove-index")
    async def library_action(request: Request):
        require_edit(request)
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
                with store.db:
                    if not store.db.execute("DELETE FROM idx WHERE digest=?", (digest,)).rowcount:
                        raise HTTPException(409, "索引已变化，请刷新")
                store.cached.pop(digest, None)
                return {"deleted": digest}
            else:
                backend = None
        if backend:
            try:
                return await backend.request("POST", "history/" + action, json=forwarded, timeout=120)
            except remote_errors as exc:
                raise HTTPException(409, "车端未确认操作，请刷新核对 · " + str(exc)) from exc

        def repair():
            with app.state.retention._run_lock:
                return recover(bench.history, bench.recorder, body)
        try:
            return await asyncio.to_thread(repair)
        except (KeyError, ValueError, TypeError, OverflowError, OSError) as exc:
            raise HTTPException(409, "无法恢复索引 · " + str(exc)) from exc

    @app.post("/api/v1/history/remove-segment")
    async def remove_recording_segment(request: Request):
        require_edit(request)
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
                with app.state.retention._run_lock:
                    return remove_segment(bench.history, bench.recorder, body.get("recorded_device") or key, body.get("name"), body.get("size_bytes"))
            try:
                return await asyncio.to_thread(remove)
            except (KeyError, ValueError, OSError, OverflowError) as exc:
                raise HTTPException(409, "分片无法删除，请确认录制已停止并刷新列表") from exc

    @app.get("/api/v1/recordings")
    async def recordings(request: Request):
        require_edit(request)
        return bench.recorder.file_list()

    @app.post("/api/v1/history/archive")
    async def archive_history(request: Request):
        require_edit(request)
        data = await read_command(request)
        device_id = data.get("device_id") or bench.config.get("selected")
        unit = bench.devices.get(device_id)
        if unit is None:
            raise HTTPException(404, "设备不存在")
        destination = data.get("destination")
        if not isinstance(destination, str) or not destination.strip():
            raise HTTPException(422, "destination 必须是非空目录路径")
        booleans = ("include_samples", "include_events", "include_incomplete", "include_corrupt")
        options = {}
        for name in booleans:
            value = data.get(name)
            if value is not None and type(value) is not bool:
                raise HTTPException(422, f"{name} 必须是布尔值")
            if value is not None:
                options[name] = value
        session_ids = data.get("session_ids")
        if session_ids is not None and (
                not isinstance(session_ids, list)
                or any(not isinstance(item, str) or not item for item in session_ids)):
            raise HTTPException(422, "session_ids 必须是非空字符串数组")
        build_id = data.get("build_id")
        if build_id is not None and (not isinstance(build_id, str) or not build_id):
            raise HTTPException(422, "build_id 必须是非空字符串")
        if isinstance(unit.backend, RemoteTransport):
            backend = unit.backend
            edge_device = backend.remote.get("device_id")
            if not edge_device:
                raise HTTPException(409, "远端设备标识尚未建立")
            base_url = backend.endpoint
            token = backend.token or None
            ca_file = settings.remote_ca or None
            allow_insecure = base_url.lower().startswith("http://")
        else:
            scheme = "https" if settings.tls_cert else "http"
            host = "127.0.0.1" if settings.listen in {"127.0.0.1", "::1"} else settings.listen
            base_url = f"{scheme}://{host}:{settings.port}"
            edge_device = unit.key
            token = None
            ca_file = None
            allow_insecure = scheme == "http"
        try:
            def sync():
                client = HistorySync(
                    base_url, device_id=edge_device, destination=destination,
                    ca_file=ca_file, token=token, allow_insecure_http=allow_insecure,
                    **options,
                )
                return client.sync(build_id=build_id, session_ids=session_ids).to_dict()
            report = await asyncio.to_thread(sync)
        except HistorySyncError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"ok": bool(report.get("ok")), "device_id": device_id, "report": report}

    @app.get("/api/v1/history/sessions")
    async def history_sessions(request: Request, device_id: str = "", build_id: str = "",
                               session_id: str = "", status: str = "", incomplete: bool | None = None,
                               origin: str = "", from_ms: int | None = None, to_ms: int | None = None,
                               page: int = 1, page_size: int = 20, order: str = "desc"):
        require_edit(request)
        params = dict(device_id=device_id or None, build_id=build_id or None,
                      session_id=session_id or None, status=status or None,
                      incomplete=incomplete, origin=origin or None,
                      from_ms=from_ms, to_ms=to_ms, page=page, page_size=page_size, order=order)
        remote = await history_remote("history/sessions", params, request)
        if remote is not None:
            return remote
        return history_local(bench.history.list_sessions, **params)

    @app.get("/api/v1/history/sessions/{session_id}")
    async def history_session(session_id: str, request: Request, device_id: str = ""):
        require_edit(request)
        params = dict(device_id=device_id or None)
        remote = await history_remote("history/sessions/" + quote(session_id, safe=""), params, request)
        if remote is not None:
            return remote
        return history_local(bench.history.get_session, session_id)

    @app.get("/api/v1/history/segments")
    async def history_segments(request: Request, device_id: str = "", build_id: str = "",
                               session_id: str = "", include_incomplete: bool = True,
                               include_corrupt: bool = True, verify: str = "auto",
                               from_ms: int | None = None, to_ms: int | None = None,
                               from_us: int | None = None, to_us: int | None = None,
                               page: int = 1, page_size: int = 100):
        require_edit(request)
        params = dict(device_id=device_id or None, build_id=build_id or None,
                      session_id=session_id or None, include_incomplete=include_incomplete,
                      include_corrupt=include_corrupt, verify=verify,
                      from_ms=from_ms, to_ms=to_ms, from_us=from_us, to_us=to_us,
                      page=page, page_size=page_size)
        remote = await history_remote("history/segments", params, request)
        if remote is not None:
            return remote
        return history_local(bench.history.list_segments, **params)

    @app.get("/api/v1/history/samples")
    async def history_samples(request: Request, device_id: str = "", build_id: str = "",
                              session_id: str = "", var_key: str = "", var_keys: str = "",
                              call_site: str = "", source: str = "", line: int | None = None,
                              from_ms: int | None = None, to_ms: int | None = None,
                              from_us: int | None = None, to_us: int | None = None,
                              max_points: int | None = None, include_incomplete: bool = True,
                              include_corrupt: bool = True, page: int = 1,
                              page_size: int | None = None, order: str = "asc"):
        require_edit(request)
        keys = [item.strip() for item in var_keys.split(",") if item.strip()] or None
        params = dict(device_id=device_id or None, build_id=build_id or None,
                      session_id=session_id or None, var_key=var_key or None, var_keys=keys,
                      call_site=call_site or None, source=source or None, line=line,
                      from_ms=from_ms, to_ms=to_ms, from_us=from_us, to_us=to_us,
                      max_points=max_points, include_incomplete=include_incomplete,
                      include_corrupt=include_corrupt, page=page, page_size=page_size, order=order)
        remote = await history_remote("history/samples", params, request)
        if remote is not None:
            return remote
        return history_local(bench.history.query_samples, **params)

    @app.get("/api/v1/history/events")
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
        kinds_list = [item.strip() for item in kinds.split(",") if item.strip()] or None
        params = dict(device_id=device_id or None, build_id=build_id or None,
                      session_id=session_id or None, kind=kind or None, kinds=kinds_list,
                      var_key=var_key or None, call_site=call_site or None,
                      source=source or None, line=line, file_key=file_key, site_id=site_id,
                      actor=actor or None, request_id=request_id or None, level=level or None,
                      text=text or None, text_contains=text_contains or None,
                      from_ms=from_ms, to_ms=to_ms, from_us=from_us, to_us=to_us,
                      page=page, page_size=page_size, order=order)
        remote = await history_remote("history/events", params, request)
        if remote is not None:
            return remote
        return history_local(bench.history.query_events, **params)

    @app.get("/api/v1/history/params")
    async def history_params(request: Request, device_id: str = "", build_id: str = "",
                             session_id: str = "", var_key: str = "", result: str = "",
                             actor: str = "", request_id: str = "", from_ms: int | None = None,
                             to_ms: int | None = None, page: int = 1, page_size: int = 100,
                             order: str = "desc"):
        require_edit(request)
        params = dict(device_id=device_id or None, build_id=build_id or None,
                      session_id=session_id or None, var_key=var_key or None,
                      result=result or None, actor=actor or None, request_id=request_id or None,
                      from_ms=from_ms, to_ms=to_ms, page=page, page_size=page_size, order=order)
        remote = await history_remote("history/params", params, request)
        if remote is not None:
            return remote
        return history_local(bench.history.query_params, **params)

    @app.get("/api/v1/history/stats")
    async def history_stats(request: Request, device_id: str = "", build_id: str = "",
                            session_id: str = "", var_key: str = "", var_keys: str = "",
                            call_site: str = "", source: str = "", line: int | None = None,
                            from_ms: int | None = None, to_ms: int | None = None,
                            from_us: int | None = None, to_us: int | None = None,
                            include_incomplete: bool = True, include_corrupt: bool = True):
        require_edit(request)
        keys = [item.strip() for item in var_keys.split(",") if item.strip()] or None
        params = dict(device_id=device_id or None, build_id=build_id or None,
                      session_id=session_id or None, var_key=var_key or None, var_keys=keys,
                      call_site=call_site or None, source=source or None, line=line,
                      from_ms=from_ms, to_ms=to_ms, from_us=from_us, to_us=to_us,
                      include_incomplete=include_incomplete, include_corrupt=include_corrupt)
        remote = await history_remote("history/stats", params, request)
        if remote is not None:
            return remote
        return history_local(bench.history.stats, **params)

    @app.get("/api/v1/recordings/{filename}")
    async def download_recording(filename: str, request: Request, device_id: str = ""):
        require_edit(request)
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

    async def read_command(request):
        raw = await bounded_body(request, 32 * 1024)
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("请求不是对象")
            return data
        except (ValueError, RecursionError) as exc:
            raise HTTPException(422, "请求格式无效") from exc

    @app.post("/api/v1/workspace")
    async def change(request: Request):
        caller = require_edit(request)
        command = await read_command(request)
        try:
            bench.last_client = asyncio.get_running_loop().time()
            bench.idled = False
            return await bench.change(command, caller)
        except Conflict as exc:
            return JSONResponse(dict(detail=str(exc), snapshot=bench.snapshot()), status_code=409)
        except RemoteHTTPError as exc:
            if exc.status == 409:
                # Preserve the Edge workspace conflict: the client needs both
                # the Edge detail and a fresh Host snapshot to recompute its
                # base_revision/edge_revision and retry.  Other remote statuses
                # keep the existing /workspace ValueError -> 422 semantics.
                return JSONResponse(dict(detail=str(exc), snapshot=bench.snapshot()), status_code=409)
            raise HTTPException(422, str(exc) or "设备未及时确认") from exc
        except (OSError, KeyError, TypeError, ValueError, TimeoutError) as exc:
            raise HTTPException(422, str(exc) or "设备未及时确认") from exc

    @app.websocket("/api/v1/events")
    async def events(socket: WebSocket):
        if origin := socket.headers.get("origin"):
            scheme = "https" if socket.url.scheme == "wss" else "http"
            if origin != f"{scheme}://{socket.headers.get('host')}":
                await socket.close(code=1008)
                return
        await socket.accept()
        client = Client()
        client.control(bench.snapshot())
        bench.clients.add(client)
        bench.idled = False

        async def send():
            while not client.overrun:
                if not client.status.empty():
                    await socket.send_json(client.status.get_nowait())
                elif client.data:
                    await socket.send_bytes(client.data.popleft())
                elif client.image:
                    image, client.image = client.image, None
                    await socket.send_bytes(image)
                else:
                    client.wake.clear()
                    await client.wake.wait()

        async def receive():
            while True:
                message = await socket.receive()
                if message["type"] == "websocket.disconnect":
                    return
                payload = message.get("text")
                if payload and len(payload) <= 512:
                    try:
                        intent = json.loads(payload)
                        unit = intent.get("image_device") if isinstance(intent, dict) else None
                        client.image_device = unit if isinstance(unit, str) and unit in bench.devices else None
                        client.image = None
                    except ValueError:
                        continue

        tasks = (asyncio.create_task(send()), asyncio.create_task(receive()))
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        finally:
            for task in tasks:
                task.cancel()
            bench.clients.discard(client)
            bench.last_client = asyncio.get_running_loop().time()
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
                if client.overrun:
                    await socket.close(code=1013)
            except (WebSocketDisconnect, asyncio.CancelledError):
                pass

    @app.get("/api/v1/indexes")
    async def index_list():
        return store.list_indexes()

    @app.post("/api/v1/indexes/edge/{kind}")
    async def upload_edge_index(request: Request, kind: str, device_id: str, session_id: str):
        require_edit(request)
        if kind not in ("elf", "import"):
            raise HTTPException(404, "不支持的索引格式")
        data = await bounded_body(request, MAX_ARTIFACT if kind == "elf" else MAX_INDEX)
        unit = bench.devices.get(device_id)
        if (not unit or not isinstance(unit.backend, RemoteTransport)
                or bench.config["selected"] != device_id or unit.backend.session != session_id):
            raise HTTPException(409, "目标香橙派或设备会话已切换")
        try:
            index = await unit.backend.request("POST", f"indexes/{kind}", content=data, timeout=90)
        except RemoteHTTPError as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(502, "未收到香橙派的有效响应，请检查连接") from exc
        try:
            return store.insert(index, "edge-cache")
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(422, f"香橙派已接收，本地索引缓存失败：{exc}") from exc

    @app.post("/api/v1/indexes/elf")
    async def import_elf(request: Request):
        require_edit(request)
        raw = await bounded_body(request, MAX_ARTIFACT)
        try:
            return await parse_index(raw, settings.mode)
        except Exception as exc:
            raise HTTPException(422, "无法解析 ELF/AXF 或保存索引") from exc

    @app.post("/api/v1/indexes/import")
    async def import_index(request: Request):
        require_edit(request)
        data = await bounded_body(request, MAX_INDEX)
        try:
            return store.insert(json.loads(data), "portable")
        except (TypeError, ValueError, RecursionError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/v1/indexes/{key}")
    async def get_index(key: str):
        try:
            return store.index(key)
        except KeyError as exc:
            raise HTTPException(404, "找不到索引") from exc

    site = Path(__file__).parent / "web"
    if site.is_dir():
        app.mount("/", StaticFiles(directory=site, html=True))
    return app
