"""Bounded WebSocket delivery for the workbench and its status-only display."""

from __future__ import annotations

import asyncio
from collections import deque
import json

from fastapi import WebSocket, WebSocketDisconnect


def panel_snapshot(item):
    """A touchscreen needs the selected target, never full schemes or values."""
    view = {key: item.get(key) for key in ("type", "instance_id", "revision", "selected")}
    fields = ("device_id", "name", "session_id", "build_id", "online", "simulated",
              "transport", "source_transport", "link_state")
    view["devices"] = [{key: unit.get(key) for key in fields} for unit in item.get("devices", ())
                       if unit.get("device_id") == view["selected"]]
    return view


class Client:
    def __init__(self, *, status_only=False):
        self.status_only = status_only
        self.status = asyncio.Queue(maxsize=32)
        self.data = deque(maxlen=8)
        self.wake = asyncio.Event()
        self.overrun = False
        self.image = None
        self.image_device = None

    def control(self, item):
        if self.status_only:
            if item.get("type") != "snapshot":
                return
            item = panel_snapshot(item)
        if self.status.full():
            self.overrun = True
        else:
            self.status.put_nowait(item)
        self.wake.set()

    def samples(self, item):
        self.data.append(item)
        self.wake.set()


async def events(socket: WebSocket):
    bench = socket.app.state.bench
    if origin := socket.headers.get("origin"):
        scheme = "https" if socket.url.scheme == "wss" else "http"
        if origin != f"{scheme}://{socket.headers.get('host')}":
            await socket.close(code=1008)
            return
    await socket.accept()
    client = Client(status_only=socket.query_params.get("status_only") == "1")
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
            if not client.status_only and payload and len(payload) <= 512:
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
