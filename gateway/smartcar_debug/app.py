"""Both gateway roles assemble the same API and device services."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import copy
import json
import os
from pathlib import Path
from urllib.parse import unquote
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
import httpx

from . import __version__
from .api_access import GatewayAccess, bounded_body, read_command, require_direct
from .triggers import trigger_router
from .annotation_ai import annotation_ai_router
from .runtime import gateway_runtime
from .history_routes import history_forward_params as history_forward_params, history_router
from .remote_api import remote_errors, remote_id
from .history_sync import HistorySync, HistorySyncError
from .index import MAX_ARTIFACT, MAX_INDEX
from .remote import RemoteHTTPError, RemoteTransport, discover_edge
from .retention_service import RetentionService
from .serial_device import ports
from .workbench import Conflict
from .event_stream import events
from .edge_targets import LINUX_PATH, TargetRouter, split_targets

SERVICE = "smartcar-debug"


def create_app(settings):
    if settings.two_devices:
        mcu, linux, targets = split_targets(settings)
        companion = _single_app(linux, target_path=LINUX_PATH)
        app = _single_app(mcu, companion=companion, targets=targets)
        app.add_middleware(TargetRouter, linux=companion, display_target=settings.display_target)
        app.state.linux_device = companion
        return app
    return _single_app(settings)


def _single_app(settings, *, companion=None, targets=None, target_path=""):
    logs_enabled = os.environ.get("SMARTCAR_LOGS", "1") != "0"

    @asynccontextmanager
    async def lifespan(app):
        nonlocal store, edge_id, bench
        async with AsyncExitStack() as stack:
            store, bench, edge_id = await stack.enter_async_context(
                gateway_runtime(app, settings, instance_id, logs_enabled, parse_index))
            if companion is not None:
                await stack.enter_async_context(companion.router.lifespan_context(companion))
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    store = None
    bench = None

    @app.middleware("http")
    async def proxy_remote_services(request: Request, call_next):
        prefix = "/api/v1/annotations"
        annotation_route = request.url.path == prefix or request.url.path.startswith(prefix + "/")
        if bench is not None and annotation_route:
            unit = bench.devices.get(bench.config.get("selected"))
            identities = {"x-smartcar-instance": instance_id,
                          "x-smartcar-device": unit.key if unit else "",
                          "x-smartcar-session": unit.backend.session if unit else ""}
            if any(k in request.headers and unquote(request.headers[k]) != expected
                   for k, expected in identities.items()):
                return JSONResponse({"detail": "设备或会话已切换，请重新打开标注"}, status_code=409)
        retention_route = request.url.path in {"/api/v1/retention", "/api/v1/retention/run"}
        if bench is not None and settings.mode == "host" and (annotation_route or retention_route):
            unit = bench.devices.get(bench.config.get("selected"))
            backend = unit.backend if unit is not None else None
            if isinstance(backend, RemoteTransport):
                if backend.closed or getattr(backend.http, "is_closed", False):
                    return JSONResponse({"detail": "远端连接已断开，请重新连接香橙派"}, status_code=409)
                try:
                    # A Host forwarding credentials to a paired Edge must first
                    # check its own caller and enforce the destination's limits.
                    require_local(request)
                    maximum = 32 * 1024
                    if annotation_route:
                        suggested = request.url.path.rstrip("/") in {prefix + "/suggest", prefix + "/suggestions"}
                        maximum = MAX_SUGGEST_BODY_BYTES if suggested else MAX_ANNOTATION_BODY_BYTES
                    body = await bounded_body(request, maximum)
                except HTTPException as exc:
                    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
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
    access = GatewayAccess(settings)
    require_local, require_edit, principal = access.require_local, access.require_edit, access.principal
    app.include_router(trigger_router(require_local, read_command))
    app.include_router(annotation_ai_router(access))
    app.include_router(history_router(require_edit))

    if logs_enabled:
        from .log_service import install_routes

        install_routes(app, require_edit, principal, bounded_body)

    from .annotation_routes import MAX_ANNOTATION_BODY_BYTES, MAX_SUGGEST_BODY_BYTES, create_annotation_router

    app.include_router(create_annotation_router(
        require_edit=require_edit,
        bounded_body=bounded_body,
    ))

    def check_index_target(request):
        # Direct imports populate the local catalog without a device. Paired
        # Host uploads include the Edge-local identity, including during bind.
        if request is None:
            return  # The local Host firmware watcher has no HTTP request.
        params = request.query_params
        if settings.mode != "edge" or not any(k in params for k in ("device_id", "session_id", "instance_id")):
            return
        device_id, session_id = params.get("device_id"), params.get("session_id")
        unit = bench.devices.get(device_id)
        if (not unit or not session_id or bench.config["selected"] != device_id
                or not unit.backend.online or unit.backend.session != session_id
                or unit.source_transport == "local_socket" or params.get("instance_id", instance_id) != instance_id):
            raise HTTPException(409, "车端 MCU 已离线或设备会话已切换，未保存索引")

    async def parse_index(raw, source, request=None):
        async with parse_gate:
            check_index_target(request)
            cached = store.parse_existing(raw)
            if cached:
                return cached
            store.parses += 1
            value = await asyncio.to_thread(store.parse, raw)
            check_index_target(request)
            return store.insert(value, source)

    @app.get("/api/v1/health")
    async def health(request: Request):
        if settings.demo:
            links = ["mock"]
        elif settings.local_socket:
            links = ["local_socket"]
        elif settings.spi:
            links = ["spi"]
        elif settings.mode == "host" or settings.serial_transport == "uart":
            links = ["serial", "uart"]
        else:
            links = ["serial"]
        ca_loaded = False
        if settings.remote_ca:
            try:
                ca_loaded = Path(settings.remote_ca).is_file()
            except OSError:
                ca_loaded = False
        return dict(service=SERVICE, api_version=1, instance_id=instance_id, mode=settings.mode,
                    edge_id=edge_id, name=settings.name, demo=settings.demo, parses=store.parses,
                    **({"targets": targets} if targets else {}),
                    paired=principal(request) is not None, mcu_handshake="v2-direct", watch_schemes=True,
                    version=__version__, config_path=settings.config_path, web_ui=settings.web_ui,
                    tls=bool(settings.tls_cert), remote_ca=ca_loaded,
                    managed=bench.managed_view(),
                    capabilities=["indexes", *links,
                                  "workbench", "workspace" if settings.mode == "host" else "vehicle",
                                  "schemes", "groups", "demand", "flash_records", "flash_boot_list",
                                  "scheme_export", "scheme_import", "reconnect",
                                  "vofa_selection", "managed_recover", "log_groups",
                                  "annotations", "triggers", "annotation_ai"])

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
        return [] if settings.demo or settings.local_socket or settings.spi else await asyncio.to_thread(ports)

    @app.post("/api/v1/connect")
    async def connect(request: Request):
        require_edit(request)
        command = await read_command(request)
        if settings.mode == "edge" and (
            not settings.serial_port or command.get("port") != settings.serial_port
            or command.get("transport", settings.serial_transport) != settings.serial_transport
            or command.get("baud", settings.baud) != settings.baud
        ):
            raise HTTPException(403, "Edge 只连接部署时明确配置的串口、类型和波特率")
        if "transport" in command and command["transport"] not in ("usb_cdc", "uart"):
            raise HTTPException(422, "请选择 USB CDC 或 UART。SPI 只能在 Linux Edge 配置")
        try:
            return await bench.connect_serial(command.get("stable_id"), command.get("port"), command.get("baud"),
                                              transport=command.get("transport"))
        except (ValueError, OSError, TimeoutError) as exc:
            raise HTTPException(422, str(exc) or "设备连接超时") from exc

    @app.post("/api/v1/managed/recover")
    async def recover_managed(request: Request):
        require_edit(request)
        data = await read_command(request, optional=True)
        if any(key in data and not isinstance(data[key], str) for key in ("device_id", "session_id")):
            raise HTTPException(422, "设备和会话标识必须为字符串")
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
        if (data.get("device_id") and data["device_id"] != unit.key
                or data.get("session_id") and data["session_id"] != unit.backend.session):
            raise HTTPException(409, "设备会话已切换")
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
            "transport": unit.transport,
            "source_transport": unit.source_transport,
        }

    @app.post("/api/v1/devices/{device_id}/reconnect")
    async def reconnect_device(device_id: str, request: Request):
        require_edit(request)
        data = await read_command(request, optional=True)
        if "session_id" in data and not isinstance(data["session_id"], str):
            raise HTTPException(422, "会话标识必须为字符串")
        unit = bench.devices.get(device_id)
        if unit is None:
            raise HTTPException(404, "找不到设备")
        if isinstance(unit.backend, RemoteTransport):
            if data.get("session_id") and data["session_id"] != unit.backend.session:
                raise HTTPException(409, "设备会话已切换")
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
                raise ValueError("请输入车端网关地址")
            if not edge_id or not alias:
                health = await discover_edge(endpoint, settings.remote_ca, bool(token))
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
        _, scheme, _ = bench._active_scheme(bench.config)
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
            base_url = backend.endpoint + getattr(backend, "target_path", "")
            token = backend.token or None
            ca_file = settings.remote_ca or None
            allow_insecure = base_url.lower().startswith("http://")
        else:
            scheme = "https" if settings.tls_cert else "http"
            host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(settings.listen, settings.listen)
            if ":" in host:
                host = f"[{host}]"
            base_url = f"{scheme}://{host}:{settings.port}{target_path}"
            edge_device = unit.key
            token = None
            ca_file = (settings.remote_ca or None) if settings.tls_cert else None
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

    app.add_api_websocket_route("/api/v1/events", events)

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
                or bench.config["selected"] != device_id or not session_id or unit.backend.session != session_id):
            raise HTTPException(409, "目标车端或设备会话已切换")
        # A serial disconnect can retain the last session ID. Check after
        # reading the request body, immediately before relaying to the Edge.
        if not unit.backend.online:
            raise HTTPException(409, "远程设备已离线，未转发索引。请重连后核对设备。")
        if unit.source_transport == "local_socket":
            raise HTTPException(409, "同机车控程序使用自动登记的变量，无需上传固件索引")
        try:
            target = await unit.backend.index_target(session_id)
            if bench.devices.get(device_id) is not unit or bench.config["selected"] != device_id:
                raise HTTPException(409, "目标车端已切换，未转发索引")
            index = await unit.backend.request("POST", f"indexes/{kind}", content=data, params=target, timeout=90)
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
            return await parse_index(raw, settings.mode, request)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(422, "无法解析 ELF/AXF 或保存索引") from exc

    @app.post("/api/v1/indexes/import")
    async def import_index(request: Request):
        require_edit(request)
        data = await bounded_body(request, MAX_INDEX)
        check_index_target(request)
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
    if settings.web_ui == "full" and site.is_dir():
        app.mount("/", StaticFiles(directory=site, html=True))
    elif settings.web_ui == "panel" and site.is_dir():
        # A positive list keeps new workbench assets off the board by default.
        # Edge RPCs above remain accessible to the paired PC Host.
        panel_assets = {"drive.html", "drive.css", "drive-entry.js", "triggers.js"}

        @app.api_route("/", methods=["GET", "HEAD"])
        @app.api_route("/{asset}", methods=["GET", "HEAD"])
        async def panel(request: Request):
            # Use the actual path, never an asset selected via query parameters.
            asset = request.path_params.get("asset", "")
            if asset in {"", "index.html"}:
                asset = "drive.html"
            if asset not in panel_assets:
                raise HTTPException(404, "车端仅提供操作面板，调试请打开电脑 Host")
            require_local(request)
            require_direct(request, navigation=True)
            return FileResponse(site / asset, headers={
                "Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'self'; connect-src 'self' ws: wss:; "
                                           "frame-ancestors 'none'; base-uri 'none'; object-src 'none'",
            })
    return app
