"""Reliable HTTPS control and session-bound UDP telemetry between gateways."""

from __future__ import annotations

import asyncio
from collections import Counter, deque
from dataclasses import dataclass
from hashlib import sha256
import hmac
import ipaddress
import math
import secrets
import socket
import ssl
import struct
import time
from urllib.parse import urlsplit

import httpx

from .images import CHUNK_PAYLOAD, IMAGE_HEADER, ImageAssembler

SAMPLE = struct.Struct("<16sIQd")
UDP_HEADER = struct.Struct("<4sIIB")
UDP_MAGIC = b"SCV1"
TAG_BYTES = 16
UDP_LIMIT = 1200
SAMPLES_PER_PACKET = (UDP_LIMIT - UDP_HEADER.size - TAG_BYTES) // SAMPLE.size


@dataclass
class Peer:
    key: bytes
    host: str
    port: int
    principal: str
    device: str
    session: str
    deadline: float
    number: int = 0
    images: bool = False


class EdgeStreams:
    def __init__(self, ttl):
        self.ttl = ttl
        self.peers = {}
        self.channels = {}

    def register(self, host, port, principal, device, session):
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError("UDP 接收端口无效")
        ipaddress.ip_address(host)
        self.expire()
        if len(self.peers) >= 32:
            raise ValueError("车端远程连接数已达上限")
        key = secrets.token_bytes(32)
        listener = secrets.token_hex(16)
        self.peers[listener] = Peer(key, host, port, principal, device, session, time.monotonic() + self.ttl)
        if ":" not in host and socket.AF_INET not in self.channels:
            self._open(socket.AF_INET)
        if ":" in host and socket.AF_INET6 not in self.channels:
            self._open(socket.AF_INET6)
        return dict(connection_id=listener, udp_key=key.hex(), device_id=device, session_id=session)

    def _open(self, family):
        transmitter = socket.socket(family, socket.SOCK_DGRAM)
        transmitter.setblocking(False)
        self.channels[family] = transmitter

    def renew(self, connection, principal, host, session, images=False):
        self.expire()
        peer = self.peers.get(connection)
        if not peer or (peer.principal, peer.host, peer.session) != (principal, host, session):
            raise ValueError("远程接收租约已失效")
        peer.deadline = time.monotonic() + self.ttl
        peer.images = images is True

    def expire(self):
        now = time.monotonic()
        for connection, peer in tuple(self.peers.items()):
            if peer.deadline < now:
                self.peers.pop(connection)

    def publish(self, device, session, generation, samples):
        self.expire()
        peers = [peer for peer in self.peers.values() if (peer.device, peer.session) == (device, session)]
        if not peers:
            return
        for start in range(0, len(samples), SAMPLES_PER_PACKET):
            rows = samples[start:start + SAMPLES_PER_PACKET]
            payload = b"".join(SAMPLE.pack(bytes.fromhex(key), seq & 0xFFFFFFFF, micros,
                                          float(value) if value is not None else math.nan)
                               for key, seq, micros, value in rows)
            for peer in peers:
                self.send(peer, generation, len(rows), payload)

    def send(self, peer, generation, count, payload):
        peer.number = (peer.number + 1) & 0xFFFFFFFF
        data = UDP_HEADER.pack(UDP_MAGIC, peer.number, generation, count) + payload
        signed = data + hmac.digest(peer.key, data, "sha256")[:TAG_BYTES]
        sock = self.channels[socket.AF_INET6 if ":" in peer.host else socket.AF_INET]
        try:
            sock.sendto(signed, (peer.host, peer.port))
        except OSError:
            return

    def image_peers(self, device, session):
        return [peer for peer in self.peers.values() if peer.images and (peer.device, peer.session) == (device, session)]

    def publish_image(self, peers, generation, image):
        for offset in range(0, len(image.data), CHUNK_PAYLOAD):
            data = IMAGE_HEADER.pack(image.stream, image.frame, image.micros, image.width, image.height,
                                     image.stride, image.format, len(image.data), offset)
            data += image.data[offset:offset + CHUNK_PAYLOAD]
            for peer in peers:
                self.send(peer, generation, 0, data)

    def close(self):
        for channel in self.channels.values():
            channel.close()
        self.channels.clear()


class RemoteHTTPError(ValueError):
    """Non-2xx answer from the remote Edge gateway.

    Subclasses ``ValueError`` so every existing caller that only treats a
    failed remote request as ``ValueError`` keeps working.  Callers that
    must preserve the Edge business status (for example the Host workspace
    proxy turning an Edge 409 back into 409 + snapshot) can inspect
    ``status`` and ``detail`` instead of parsing the message.
    """

    def __init__(self, status, detail=None):
        self.status = int(status)
        self.detail = detail
        super().__init__(str(detail or f"Edge HTTP {self.status}"))


class RemoteTransport(asyncio.DatagramProtocol):
    def __init__(self, endpoint, alias, edge_id, token, ca):
        self.endpoint, self.alias, self.edge_id, self.token = endpoint.rstrip("/"), alias, edge_id, token
        tls = ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()
        self.http = httpx.AsyncClient(base_url=self.endpoint + "/api/v1/", timeout=3, verify=tls,
                                      trust_env=False, headers={"Authorization": f"Bearer {token}"} if token else {})
        self.remote = {}
        self.snapshot = {}
        self.received = deque(maxlen=8192)
        self.connection = None
        self.transport = None
        self.task = None
        self.counters = Counter()
        self.last_number = None
        self.peer_ips = set()
        self.online = False
        self.session = ""
        self.build_id = None
        self.protocol = 0
        self.slots = 0
        self.min_period = 20
        self.generation = 0
        self.index = None
        self.arch, self.endian, self.bits = "EM_ARM", "little", 32
        self.rtt = 0.0
        self.image_supported = False
        self.image_requested = False
        self.image_assembler = ImageAssembler()
        self.latest_image = None
        self.closed = False

    async def connect(self):
        url = urlsplit(self.endpoint)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password
                or url.path or url.query or url.fragment or (self.token and url.scheme != "https")):
            raise ValueError("请输入车端 HTTPS 地址。HTTP 仅可用于免凭据预览。")
        loop = asyncio.get_running_loop()
        targets = await loop.getaddrinfo(url.hostname, url.port or (443 if url.scheme == "https" else 80),
                                         type=socket.SOCK_DGRAM)
        self.peer_ips = {target[4][0] for target in targets}
        if not self.peer_ips or not all(ipaddress.ip_address(addr).is_private for addr in self.peer_ips):
            raise ValueError("仅允许连接专用局域网 Edge")
        health = await self.request("GET", "health")
        if (health.get("mode"), health.get("api_version"), health.get("service"), health.get("edge_id")) != (
                "edge", 1, "smartcar-debug", self.edge_id):
            raise ValueError("远端服务、API 版本或车辆身份不匹配")
        if health.get("mcu_handshake") != "v2-direct":
            raise ValueError("请将 Edge 更新到支持 v2 直握手的版本")
        await self.refresh()
        if self.token:
            family = socket.AF_INET if any(":" not in host for host in self.peer_ips) else socket.AF_INET6
            local = ("0.0.0.0", 0) if family == socket.AF_INET else ("::", 0)
            self.transport, _ = await loop.create_datagram_endpoint(lambda: self, local_addr=local, family=family)
            if self.online:
                await self.subscribe()
        self.task = asyncio.create_task(self._poll())
        return self

    async def request(self, method, route, **kwargs):
        if self.closed or getattr(self.http, "is_closed", False):
            raise ValueError("远端连接已断开，请重新连接香橙派")
        try:
            result = await self.http.request(method, route, **kwargs)
        except RuntimeError as exc:
            if self.closed or getattr(self.http, "is_closed", False):
                raise ValueError("远端连接已断开，请重新连接香橙派") from exc
            raise
        if result.is_error:
            try:
                payload = result.json()
            except ValueError:
                payload = None
            detail = payload.get("detail") if isinstance(payload, dict) else None
            raise RemoteHTTPError(result.status_code, detail)
        return result.json()

    async def refresh(self):
        start = time.monotonic()
        snapshot = await self.request("GET", "workspace")
        if snapshot.get("type") != "snapshot" or len(snapshot["devices"]) > 1:
            raise ValueError("车端设备列表不符合预期")
        unit = next(iter(snapshot["devices"]), {})
        changed = (self.session != unit.get("session_id", "") or self.generation != unit.get("generation", 0))
        index = unit.get("active_index")
        if index != (self.index or {}).get("digest"):
            from .index import validate_index
            self.index = validate_index(await self.request("GET", f"indexes/{index}")) if index else None
            if self.index:
                self.arch, self.endian, self.bits = (self.index[k] for k in ("arch", "endian", "bits"))
        if changed:
            self.received.clear()
            self.image_assembler = ImageAssembler()
            self.latest_image = None
        if self.session != unit.get("session_id"):
            self.connection = None
            self.last_number = None
        self.online = unit.get("online", False)
        self.session = unit.get("session_id", "")
        self.build_id = unit.get("build_id")
        self.protocol = unit.get("protocol", 0)
        self.slots = unit.get("slots", 0)
        self.min_period = unit.get("min_period", 20)
        self.generation = unit.get("generation", 0)
        self.image_supported = unit.get("image", False) and bool(self.token)
        self.snapshot, self.remote = snapshot, unit
        self.rtt = time.monotonic() - start

    async def subscribe(self):
        self.connection = await self.request("POST", "remote/udp", json=dict(
            device_id=self.remote["device_id"], session_id=self.session,
            port=self.transport.get_extra_info("sockname")[1]))
        self.last_number = None

    async def _poll(self):
        next_renew = 0
        while not self.closed:
            await asyncio.sleep(0.35)
            try:
                await self.refresh()
                now = time.monotonic()
                if self.online and self.transport and now >= next_renew:
                    if not self.connection:
                        await self.subscribe()
                    else:
                        await self.request("POST", "remote/heartbeat", json=dict(
                            connection_id=self.connection["connection_id"], session_id=self.session,
                            images=self.image_requested))
                    next_renew = now + 2
            except (httpx.HTTPError, OSError, ValueError):
                self.online = False
                self.connection = None

    def datagram_received(self, packet, addr):
        if (addr[0] not in self.peer_ips or not self.online or not self.connection or
                not self.index or not UDP_HEADER.size + TAG_BYTES <= len(packet) <= UDP_LIMIT):
            return
        data, tag = packet[:-TAG_BYTES], packet[-TAG_BYTES:]
        key = bytes.fromhex(self.connection["udp_key"])
        if not hmac.compare_digest(tag, hmac.digest(key, data, "sha256")[:TAG_BYTES]):
            return
        magic, number, generation, count = UDP_HEADER.unpack_from(data)
        if (magic != UDP_MAGIC or generation != self.generation or
                (count and len(data) != UDP_HEADER.size + count * SAMPLE.size)):
            return
        if self.last_number is not None:
            distance = (number - self.last_number) & 0xFFFFFFFF
            if distance == 0 or distance >= 0x80000000:
                if not count and self.image_requested:
                    self.receive_image(data[UDP_HEADER.size:])
                return
            self.counters["udp_gaps"] += distance - 1
        self.last_number = number
        self.counters["udp_packets"] += 1
        if not count:
            if self.image_requested:
                self.receive_image(data[UDP_HEADER.size:])
            return
        for variable, sequence, micros, value in SAMPLE.iter_unpack(data[UDP_HEADER.size:]):
            self.received.append((variable.hex(), sequence, micros, value if math.isfinite(value) else None))

    def receive_image(self, payload):
        image = self.image_assembler.feed(payload)
        if image:
            self.latest_image = image

    async def image_control(self, enabled):
        self.image_requested = enabled
        if not enabled:
            self.latest_image = None
            self.image_assembler = ImageAssembler()

    def image(self):
        result, self.latest_image = self.latest_image, None
        return result

    def configure(self, desired):
        raise ValueError("在车辆所属 Edge 上修改订阅")

    def samples(self):
        result = list(self.received)
        self.received.clear()
        return result

    async def close(self):
        self.closed = True
        self.online = False
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.transport:
            self.transport.close()
        await self.http.aclose()
