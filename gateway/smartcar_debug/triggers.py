"""Short-lived, one-use operator commands, independent of debug write access."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import secrets
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from .agent_protocol import FEATURE_TRIGGER
from .mock import MockTransport
from .remote import RemoteTransport
from .api_access import require_direct

ARM_SECONDS = 5
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Ticket:
    value: str
    deadline: float
    target: tuple


class TriggerService:
    """One armed action for the selected local device of a workbench.

    All mutations share the workbench lock with device selection, lease changes
    and reconnects. Nothing is stored in SQLite or restored after a restart.
    """

    def __init__(self, bench, *, clock=time.monotonic):
        self.bench = bench
        self.clock = clock
        self.actions = {int(key): label.strip() for key, label in bench.settings.trigger_actions.items()}
        self.ticket: Ticket | None = None

    def _selected(self):
        return self.bench.devices.get(self.bench.config.get("selected"))

    def _blocked(self, unit):
        if not unit:
            return "请先在工作台选择设备"
        backend = unit.backend
        if isinstance(backend, RemoteTransport):
            return "请在车辆本机的触屏上操作"
        if not backend.online or not backend.session:
            return "设备已离线，请重新连接"
        if not isinstance(backend, MockTransport) and not self.bench.settings.trigger_enabled:
            return "网关尚未启用触发指令"
        if not backend.build_id:
            return "无法确认运行程序的构建标识"
        if not getattr(backend, "features", 0) & FEATURE_TRIGGER or not callable(getattr(backend, "trigger", None)):
            return "当前程序未注册触发回调"
        if unit.lease():
            return "调参控制权正在使用，请先释放控制权"
        return ""

    def status(self, local=True):
        unit = self._selected()
        backend = unit.backend if unit else None
        reason = self._blocked(unit) if local else "仅支持在网关本机触发"
        return dict(
            enabled=not reason, reason=reason, demo=isinstance(backend, MockTransport),
            device_id=unit.key if unit else None, name=unit.name if unit else "",
            session_id=backend.session if backend else None, build_id=backend.build_id if backend else None,
            actions=[{"id": key, "label": label} for key, label in self.actions.items()],
        )

    def _target(self, data, *, fire):
        required = {"device_id", "session_id", "action_id"}
        if fire:
            required.add("ticket")
        if set(data) != required or any(not isinstance(data[k], str) or not 1 <= len(data[k]) <= 128
                                        for k in required - {"action_id"}):
            raise HTTPException(422, "触发参数不完整或包含多余字段")
        if type(data["action_id"]) is not int or data["action_id"] not in self.actions:
            raise HTTPException(422, "指令不在网关允许列表内")
        unit = self._selected()
        if not unit or (unit.key, unit.backend.session) != (data["device_id"], data["session_id"]):
            raise HTTPException(409, "设备或会话已切换，请重新确认")
        if reason := self._blocked(unit):
            raise HTTPException(409, reason)
        # Revision also catches switching away and back to the same device.
        target = (unit.key, unit.backend.session, unit.backend.build_id,
                  self.bench.config["revision"], data["action_id"])
        return unit, target

    async def arm(self, data):
        async with self.bench.lock:
            _, target = self._target(data, fire=False)
            self.ticket = Ticket(secrets.token_hex(24), self.clock() + ARM_SECONDS, target)
            return dict(ticket=self.ticket.value, expires_in_ms=ARM_SECONDS * 1000)

    async def fire(self, data):
        async with self.bench.lock:
            ticket = self.ticket
            if not ticket or data.get("ticket") != ticket.value:
                raise HTTPException(409, "解锁已失效，请重新解锁")
            # Consume even on rejection, lost ACK, cancellation or timeout.
            self.ticket = None
            unit, target = self._target(data, fire=True)
            if self.clock() >= ticket.deadline or target != ticket.target:
                raise HTTPException(409, "解锁已过期或目标已变化，请重新解锁")
            backend = unit.backend
            context = (unit.key, backend.session, data["action_id"])
            try:
                number = await backend.trigger(data["action_id"], deadline=ticket.deadline)
            except (TimeoutError, OSError) as exc:
                logger.warning("trigger outcome unknown device=%s session=%s action=%d", *context)
                raise HTTPException(504, "指令结果未知，请现场确认车辆状态，切勿重复发送") from exc
            except ValueError as exc:
                logger.info("trigger rejected device=%s session=%s action=%d", *context)
                raise HTTPException(409, str(exc)) from exc
            logger.info("trigger accepted device=%s session=%s action=%d id=%d", *context, number)
            return dict(accepted=True, request_id=number, demo=isinstance(backend, MockTransport))


def trigger_router(require_local, read_command):
    router = APIRouter(prefix="/api/v1/triggers")

    def operator(request):
        require_local(request)
        # Pairing, a write lease or a reverse-proxied connection grants no
        # physical command access. Keep bearer tokens off the operator path.
        require_direct(request)

    def response(result):
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @router.get("")
    async def status(request: Request):
        try:
            operator(request)
        except HTTPException:
            local = False
        else:
            local = True
        return response(request.app.state.triggers.status(local))

    async def command(request):
        operator(request)
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise HTTPException(415, "触发指令需要 JSON 请求")
        return await read_command(request, maximum=1024)

    @router.post("/arm")
    async def arm(request: Request):
        return response(await request.app.state.triggers.arm(await command(request)))

    @router.post("/fire")
    async def fire(request: Request):
        return response(await request.app.state.triggers.fire(await command(request)))

    return router
