"""Two optional targets share one HTTP listener and one pairing on the board.

Keep their Agent transports, sessions, storage and UDP queues independent.
Only the fixed Linux API prefix is multiplexed. A PC selection never chooses
which program receives a local touchscreen command.
"""

from dataclasses import replace
from pathlib import Path

from starlette.datastructures import QueryParams
from starlette.responses import JSONResponse

from .target import RT1064

LINUX_PATH = "/targets/linux"
API = "/api/v1/"


def split_targets(settings):
    def device_settings(**kwargs):
        return replace(settings, two_devices=False, panel_target="auto", **kwargs)

    # Keep the original MCU directory so a serial relay can be upgraded in place.
    directory = Path(settings.data_dir) / "linux-device"
    if directory.is_symlink() or directory.resolve() == Path(settings.data_dir).resolve():
        raise ValueError("Linux 设备需要独立的数据目录")
    mcu = device_settings(local_socket="", trigger_enabled=settings.trigger_enabled and
                          settings.display_target == "mcu")
    linux = device_settings(serial_port="", serial_transport="usb_cdc", spi=None,
                            serial_target=RT1064, edge_web="off", data_dir=directory,
                            name=f"{settings.name} · Linux", edge_id=settings.edge_id + "-linux",
                            trigger_enabled=settings.trigger_enabled and settings.display_target == "linux")
    targets = [dict(kind=kind, edge_id=config.edge_id, name=f"{settings.name} · {label}",
                    panel=kind == settings.display_target)
               for kind, label, config in (("mcu", "MCU", mcu), ("linux", "Linux", linux))]
    return mcu, linux, targets


class TargetRouter:
    def __init__(self, app, *, linux, display_target):
        self.root = app
        self.linux = linux
        self.linux_panel = display_target == "linux"

    async def __call__(self, scope, receive, send):
        kind = scope["type"]
        if kind not in {"http", "websocket"}:
            return await self.root(scope, receive, send)
        path = scope["path"]
        if path.startswith(LINUX_PATH + API):
            route = path[len(LINUX_PATH):]
            # Only the configured board panel at the root owns trigger URLs.
            if route.startswith(API + "triggers"):
                if kind == "websocket":
                    return await send({"type": "websocket.close", "code": 1008})
                response = JSONResponse({"detail": "请使用本机操作面板"}, status_code=403)
                return await response(scope, receive, send)
            rewrite = dict(scope, path=route, raw_path=route.encode("utf-8"))
            return await self.linux(rewrite, receive, send)
        if self.linux_panel:
            is_status = (kind == "websocket" and path == API + "events"
                         and QueryParams(scope.get("query_string", b"")).get("status_only") == "1")
            if is_status or path.startswith(API + "triggers"):
                return await self.linux(scope, receive, send)
        return await self.root(scope, receive, send)
