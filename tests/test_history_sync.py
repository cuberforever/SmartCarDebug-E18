"""PC-side history archive prototype regressions (no board, no serial).

These tests use a local loopback mock of the existing Edge HTTP contract
(``/api/v1/history/*`` and ``/api/v1/recordings/{filename}``) plus a local TLS
server generated with the system ``openssl`` when available.  They never touch
a real Edge, the Board, serial ports, or the user's running Host service.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.history_sync import (  # noqa: E402
    DEFAULT_PAGE_SIZES,
    HISTORY_PATHS,
    HistorySync,
    HistorySyncConfigError,
    HistorySyncHTTPError,
    HistorySyncIncompleteError,
    HistorySyncIntegrityError,
    HistorySyncPathError,
    HistorySyncProtocolError,
    HistorySyncTransportError,
    RECORDING_PATH,
    resolve_device_id,
    response_hashes,
    safe_segment_filename,
    segment_hashes,
)

TOKEN = "e18-pc-sync-secret-token-7f3a"
DEVICE = "serial-0123456789abcdef"
BUILD = "build-e18"
SID_A = "a" * 32
SID_B = "b" * 32
SID_C = "c" * 32
T0 = 1_700_000_000_000
PAGE_SIZES = {"sessions": 2, "segments": 2, "samples": 2, "events": 2}
SESSIONS_PATH = HISTORY_PATHS["sessions"]
SEGMENTS_PATH = HISTORY_PATHS["segments"]
SAMPLES_PATH = HISTORY_PATHS["samples"]
EVENTS_PATH = HISTORY_PATHS["events"]


# ---------------------------------------------------------------------------
# Local mock gateway
# ---------------------------------------------------------------------------


def make_payload(name: str, size: int) -> bytes:
    seed = hashlib.sha256(name.encode("utf-8")).digest()
    data = (seed * (size // len(seed) + 1))[:size]
    prefix = b"MCAP0\r\n"
    return prefix + data[len(prefix):]


def _digest(gateway: "MockGateway", name: str, payload: bytes, algorithm: str) -> str:
    if name in gateway.wrong_hashes:
        return "0" * (64 if algorithm == "sha256" else 32)
    return hashlib.new(algorithm, payload).hexdigest()


class MockGateway:
    """A tiny loopback replica of the read-only Edge history/recording routes."""

    def __init__(self, *, token: str = TOKEN, device_id: str = DEVICE,
                 supports_range: bool = True, include_hashes: bool = False,
                 include_md5: bool = False, header_hashes: bool = False,
                 tls_cert: str | None = None, tls_key: str | None = None):
        self.token = token
        self.device_id = device_id
        self.supports_range = supports_range
        self.include_hashes = include_hashes
        self.include_md5 = include_md5
        self.header_hashes = header_hashes
        self.echo_auth = False
        self.sessions: list[dict] = []
        self.segments: list[dict] = []
        self.events: list[dict] = []
        self.samples: list[dict] = []
        self.payloads: dict[str, bytes] = {}
        self.missing_payloads: set[str] = set()
        self.wrong_hashes: set[str] = set()
        self.workspace_devices: list[dict] = []
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        self.scripted: dict[str, list[tuple[int, str]]] = {}
        self.redirects: dict[str, str] = {}
        self.interrupt: dict[str, int] = {}
        self.cut_after: int | None = None
        self.bad_pagination: str | None = None
        self.httpd = _ThreadingHTTPServer(("127.0.0.1", 0), _MockHandler)
        self.httpd.gateway = self
        self.scheme = "http"
        if tls_cert:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certfile=str(tls_cert), keyfile=str(tls_key))
            self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
            self.scheme = "https"
        self.port = self.httpd.server_address[1]
        self.base_url = f"{self.scheme}://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    def close(self) -> None:
        try:
            self.httpd.shutdown()
        finally:
            self.httpd.server_close()
            self.thread.join(timeout=5)

    # -- test helpers -------------------------------------------------------
    def script(self, path: str, *entries: tuple[int, str]) -> None:
        with self.lock:
            self.scripted.setdefault(path, []).extend(entries)

    def reset_requests(self) -> None:
        with self.lock:
            self.requests = []

    def requests_for(self, path: str) -> list[dict]:
        with self.lock:
            return [item for item in self.requests if item["path"] == path]

    def recorded_downloads(self) -> list[dict]:
        with self.lock:
            return [item for item in self.requests if item["path"].startswith(RECORDING_PATH)]


class _ThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):  # noqa: D401 - silence disconnect noise
        exc = sys.exc_info()[1]
        if isinstance(exc, (ssl.SSLError, ConnectionError, OSError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class _MockHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "HistorySyncMock/1"

    def log_message(self, fmt, *args):  # noqa: D401 - keep test output clean
        pass

    # -- low-level response helpers ----------------------------------------
    def _json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        self.close_connection = True

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
        gateway: MockGateway = self.server.gateway
        parsed = urlsplit(self.path)
        path = parsed.path
        raw = parse_qs(parsed.query, keep_blank_values=True)
        query = {key: values[-1] for key, values in raw.items()}
        authorization = self.headers.get("Authorization", "")
        with gateway.lock:
            gateway.requests.append({
                "method": "GET", "path": path, "query": query,
                "authorization": authorization, "range": self.headers.get("Range"),
            })
        try:
            self._handle(gateway, path, query, authorization)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.close_connection = True

    def _handle(self, gateway: MockGateway, path: str, query: dict,
                authorization: str) -> None:
        if path.startswith("/api/v1/"):
            expected = gateway.token
            if expected is not None and authorization != f"Bearer {expected}":
                detail = f"invalid credentials: {authorization}" if gateway.echo_auth else "invalid token"
                self._json(403, {"detail": detail})
                return
        # Scripted HTTP failures (409 retries, 404/422 permanence, ...).
        with gateway.lock:
            queue = gateway.scripted.get(path)
            scripted = queue.pop(0) if queue else None
        if scripted is not None:
            status, detail = scripted
            self._json(status, {"detail": detail})
            return
        location = gateway.redirects.get(path)
        if location is not None:
            try:
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
            except OSError:
                pass
            self.close_connection = True
            return
        if path == "/api/v1/workspace":
            self._json(200, {"type": "snapshot", "devices": gateway.workspace_devices})
            return
        resource = next((name for name, route in HISTORY_PATHS.items() if route == path), None)
        if resource is not None:
            self._history(gateway, resource, query)
            return
        if path.startswith(RECORDING_PATH):
            name = unquote(path[len(RECORDING_PATH):])
            payload = gateway.payloads.get(name)
            if payload is None or name in gateway.missing_payloads:
                self._json(404, {"detail": "找不到录制分段"})
                return
            self._serve_download(gateway, name, payload)
            return
        self._json(404, {"detail": "not found"})

    # -- history envelopes --------------------------------------------------
    def _history(self, gateway: MockGateway, resource: str, query: dict) -> None:
        # Mirror Edge/History semantics: device_id is a filter, so an unknown or
        # Host-local id yields an empty envelope rather than a 4xx error.
        requested_device = query.get("device_id")
        try:
            page = int(query.get("page", "1"))
            raw_size = query.get("page_size")
            page_size = int(raw_size) if raw_size is not None else {
                "sessions": 20, "segments": 100, "samples": 500, "events": 100,
            }[resource]
        except ValueError:
            self._json(422, {"detail": "page/page_size 必须是整数"})
            return
        if page < 1 or page_size < 1:
            self._json(422, {"detail": "page/page_size 必须 ≥1"})
            return
        limits = {"sessions": 200, "segments": 500, "samples": 10_000, "events": 1_000}
        page_size = min(page_size, limits[resource])
        sid = query.get("session_id")

        if resource == "sessions":
            items = [dict(item) for item in gateway.sessions
                     if item.get("device_id") == requested_device]
            if sid:
                items = [item for item in items if item.get("session_id") == sid]
            if query.get("build_id"):
                items = [item for item in items if item.get("build_id") == query["build_id"]]
            items.sort(key=lambda item: (item.get("started_at", 0), item.get("session_id", "")))
            if query.get("order") == "desc":
                items.reverse()
            key = "sessions"
        elif resource == "segments":
            items = []
            for item in gateway.segments:
                if item.get("device_id") != requested_device:
                    continue
                if sid and item.get("session_id") != sid:
                    continue
                if query.get("build_id") and item.get("build_id") != query["build_id"]:
                    continue
                include_incomplete = query.get("include_incomplete", "true") != "false"
                include_corrupt = query.get("include_corrupt", "true") != "false"
                if not include_incomplete and item.get("incomplete"):
                    continue
                if not include_corrupt and item.get("corrupt"):
                    continue
                entry = dict(item)
                name = entry.get("name", "")
                payload = gateway.payloads.get(name)
                if payload is not None and name not in gateway.missing_payloads:
                    if gateway.include_hashes:
                        entry["sha256"] = _digest(gateway, name, payload, "sha256")
                    if gateway.include_md5:
                        entry["md5"] = _digest(gateway, name, payload, "md5")
                items.append(entry)
            items.sort(key=lambda item: (item.get("session_id", ""), item.get("ordinal", 0)))
            key = "segments"
        elif resource == "samples":
            items = [dict(item) for item in gateway.samples
                     if item.get("device_id") == requested_device
                     and (not sid or item.get("session_id") == sid)]
            if query.get("build_id"):
                items = [item for item in items if item.get("build_id") == query["build_id"]]
            items.sort(key=lambda item: (item.get("time_ms") or 0, item.get("var_key", ""),
                                         item.get("seq", 0)))
            if query.get("order") == "desc":
                items.reverse()
            key = "samples"
        else:
            items = [dict(item) for item in gateway.events
                     if item.get("device_id") == requested_device
                     and (not sid or item.get("session_id") == sid)]
            if query.get("build_id"):
                items = [item for item in items if item.get("build_id") == query["build_id"]]
            items.sort(key=lambda item: (item.get("ts_ms") or 0, item.get("event_id") or 0))
            if query.get("order") == "desc":
                items.reverse()
            key = "events"

        total = len(items)
        start = (page - 1) * page_size
        page_items = items[start:start + page_size]
        envelope = {"total": total, "page": page, "page_size": page_size,
                    "has_more": page * page_size < total}
        if resource == "sessions" and gateway.bad_pagination == "empty" and page == 2:
            envelope = {"sessions": [], "total": 3, "page": 2, "page_size": page_size,
                        "has_more": True}
        elif resource == "sessions" and gateway.bad_pagination == "missing":
            envelope = {key: page_items, "page": page, "page_size": page_size}
        else:
            envelope[key] = page_items
            if resource == "samples":
                envelope.update(raw_total=total, downsampled=False)
        self._json(200, envelope)

    # -- recording download -------------------------------------------------
    def _serve_download(self, gateway: MockGateway, name: str, payload: bytes) -> None:
        total = len(payload)
        range_header = self.headers.get("Range")
        start = 0
        partial = False
        if gateway.supports_range and range_header:
            match = re.fullmatch(r"bytes=(\d+)-", range_header.strip())
            if not match:
                self._json(416, {"detail": "unsupported range"})
                return
            start = int(match.group(1))
            if start >= total:
                try:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{total}")
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                except OSError:
                    pass
                return
            partial = start > 0

        with gateway.lock:
            remaining = gateway.interrupt.get(name, 0)
            if remaining > 0:
                gateway.interrupt[name] = remaining - 1
        cut = False
        cut_at = 0
        if remaining > 0 and start == 0:
            cut = True
            cut_at = gateway.cut_after if gateway.cut_after is not None else max(1, total // 2)
            if not 0 < cut_at < total:
                cut_at = max(1, total // 2)

        status = 206 if partial else 200
        body = payload[start:] if partial else payload
        declared_length = (total - start) if cut else len(body)
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/mcap")
            self.send_header("Content-Length", str(declared_length))
            self.send_header("Connection", "close")
            if gateway.supports_range:
                self.send_header("Accept-Ranges", "bytes")
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{total - 1}/{total}")
            if gateway.header_hashes:
                self.send_header("X-Content-SHA256", _digest(gateway, name, payload, "sha256"))
                self.send_header("Content-MD5", base64.b64encode(
                    hashlib.md5(payload).digest()).decode("ascii"))
            self.end_headers()
            if cut:
                self.wfile.write(payload[start:cut_at])
                self.wfile.flush()
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


def build_gateway(**kwargs) -> MockGateway:
    gateway = MockGateway(**kwargs)
    specs = [
        (SID_A, [9000, 7000, 5000]),
        (SID_B, [8000, 6000]),
        (SID_C, [4000]),
    ]
    event_id = 1
    for index, (sid, sizes) in enumerate(specs):
        started = T0 + index * 100_000
        stopped = started + 60_000
        gateway.sessions.append({
            "session_id": sid, "device_id": DEVICE, "device_name": "E18",
            "build_id": BUILD, "index_digest": "idx-" + BUILD,
            "started_at": started, "stopped_at": stopped, "reason": "用户停止",
            "status": "completed", "incomplete": False, "complete": True,
            "active": False, "unfinished": False, "folder": "/var/lib/smartcar/recordings",
            "origin": "manual", "samples": 5, "dropped": 0, "gaps": 0, "events": 5,
            "segment_count": len(sizes), "variables": [], "meta": {"mcu_session_id": f"mcu-{index}"},
            "duration_ms": 60_000, "updated_at": stopped + 1,
        })
        for ordinal, size in enumerate(sizes):
            name = f"{sid}-{ordinal:04d}.mcap"
            gateway.payloads[name] = make_payload(name, size)
            gateway.segments.append({
                "session_id": sid, "device_id": DEVICE, "build_id": BUILD,
                "ordinal": ordinal, "name": name, "started_at": started + ordinal * 1000,
                "ended_at": started + ordinal * 1000 + 900, "started_us": ordinal * 1_000_000,
                "ended_us": ordinal * 1_000_000 + 999, "size_bytes": size, "samples": 5,
                "complete": True, "incomplete": False, "corrupt": False,
                "status": "complete", "error": "", "missing": False,
                "close_reason": "stopped", "indexed": True,
            })
        for number in range(5):
            gateway.events.append({
                "event_id": event_id, "session_id": sid, "device_id": DEVICE,
                "build_id": BUILD, "kind": "log", "ts_ms": started + 1000 + number * 1000,
                "source_us": 1_000_000 + number * 1000, "call_site": "app/main.c:10",
                "source": "app/main.c", "line": 10, "file_key": 1, "site_id": number,
                "var_key": None, "level": "info", "text": f"event {index}-{number}",
                "data": {"seq": number}, "actor": None, "request_id": None,
                "recorded_at": started + 1500 + number * 1000,
            })
            event_id += 1
            gateway.samples.append({
                "session_id": sid, "device_id": DEVICE, "build_id": BUILD,
                "var_key": "v1", "name": "speed", "file": "app/main.c", "line": 10,
                "seq": number + 1, "source_us": 1_000_000 + number * 1000,
                "time_ms": started + 1000 + number * 1000,
                "value": float(number) * 1.5, "generation": 1,
                "segment": f"{sid}-0000.mcap", "downsampled": False, "role": None,
            })
    gateway.workspace_devices = [{"device_id": DEVICE, "name": "E18"}]
    return gateway


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# Shared fixture base
# ---------------------------------------------------------------------------


class HistorySyncTestBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="smartcar-history-sync-")
        self.root = Path(self.temp.name)
        self.archive = self.root / "archive"
        self.gateway: MockGateway | None = None
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        try:
            if self.gateway is not None:
                self.gateway.close()
        finally:
            self.temp.cleanup()

    def start_gateway(self, **kwargs) -> MockGateway:
        if self.gateway is not None:
            self.gateway.close()
        self.gateway = build_gateway(**kwargs)
        return self.gateway

    def make_sync(self, *, token: str = TOKEN, device_id: str = DEVICE,
                  page_sizes: dict | None = None, retries: int = 2, backoff: float = 0.0,
                  **kwargs) -> HistorySync:
        assert self.gateway is not None
        return HistorySync(
            self.gateway.base_url, token=token, device_id=device_id,
            destination=self.archive, ca_file=kwargs.pop("ca_file", None),
            page_sizes=page_sizes or PAGE_SIZES, retries=retries, backoff=backoff,
            allow_insecure_http=True, **kwargs)

    def session_dir(self, sid: str) -> Path:
        return self.archive / DEVICE / "sessions" / sid

    def recordings_dir(self, sid: str) -> Path:
        return self.session_dir(sid) / "recordings"


# ---------------------------------------------------------------------------
# Path safety, hash parsing and configuration
# ---------------------------------------------------------------------------


class PathAndHashTests(unittest.TestCase):
    def test_safe_segment_filename_accepts_edge_names_and_rejects_traversal(self):
        good = [
            f"{SID_A}-0000.mcap", f"{SID_A}-0012.mcap.incomplete",
            "segment-1.mcap", "A_b-2.mcap.incomplete",
        ]
        for name in good:
            self.assertEqual(safe_segment_filename(name), name)
        bad = [
            "", ".", "..", "../evil.mcap", "..\\evil.mcap", "sub/evil.mcap",
            "sub\\evil.mcap", "/tmp/evil.mcap", "C:\\evil.mcap", "C:evil.mcap",
            "\\\\server\\share\\evil.mcap", "evil.mcap/..", "evil.mcap\\..",
            "evil.exe", "evil.mcap.", "evil.mcap ", "evil.mcap\x00",
            "evil\n.mcap", ".hidden.mcap", "..mcap", "con.mcap", "COM1.mcap",
            "a" * 200 + ".mcap", None, 12,
        ]
        for name in bad:
            with self.subTest(name=name):
                with self.assertRaises(HistorySyncPathError):
                    safe_segment_filename(name)

    def test_segment_hashes_supports_optional_shapes(self):
        sha = "ab" * 32
        md5 = "cd" * 16
        self.assertEqual(segment_hashes({"sha256": sha.upper()}), {"sha256": sha})
        self.assertEqual(segment_hashes({"md5": md5}), {"md5": md5})
        self.assertEqual(segment_hashes({"hash": "sha256:" + sha}), {"sha256": sha})
        self.assertEqual(segment_hashes({"checksum": "md5:" + md5}), {"md5": md5})
        self.assertEqual(segment_hashes({"digest": sha}), {"sha256": sha})
        self.assertEqual(segment_hashes({"hashes": {"SHA-256": sha, "md5": md5}}),
                         {"sha256": sha, "md5": md5})
        self.assertEqual(segment_hashes({}), {})
        self.assertEqual(segment_hashes({"sha256": None, "md5": ""}), {})
        for bad in ({"sha256": "xyz"}, {"hashes": ["not", "a", "map"]},
                    {"hash": "sha256:nothex"}, {"sha256": sha, "hashes": {"sha256": "00" * 32}},
                    {"checksum": "1234"}):
            with self.subTest(bad=bad):
                with self.assertRaises(HistorySyncProtocolError):
                    segment_hashes(bad)

    def test_response_hashes_supports_headers(self):
        data = b"payload"
        sha = hashlib.sha256(data).hexdigest()
        md5 = hashlib.md5(data).hexdigest()
        self.assertEqual(response_hashes({"X-Content-SHA256": sha}), {"sha256": sha})
        self.assertEqual(response_hashes({"X-Checksum-SHA256": sha.upper()}), {"sha256": sha})
        self.assertEqual(response_hashes({"Content-MD5": base64.b64encode(
            hashlib.md5(data).digest()).decode()}), {"md5": md5})
        self.assertEqual(response_hashes({"Digest": f"sha-256={base64.b64encode(
            hashlib.sha256(data).digest()).decode()}"}), {"sha256": sha})
        self.assertEqual(response_hashes({"Content-Digest": f"sha-256=:{base64.b64encode(
            hashlib.sha256(data).digest()).decode()}:"}), {"sha256": sha})
        self.assertEqual(response_hashes({"Digest": "sha-512=AAAA"}), {})
        with self.assertRaises(HistorySyncProtocolError):
            response_hashes({"Content-MD5": "not-base64!!"})
        with self.assertRaises(HistorySyncProtocolError):
            response_hashes({"X-Content-SHA256": "zz"})


class ConfigTests(HistorySyncTestBase):
    def _sync(self, base_url: str, **kwargs) -> HistorySync:
        params = dict(device_id=DEVICE, destination=self.archive, token="", allow_insecure_http=False)
        params.update(kwargs)
        return HistorySync(base_url, **params)

    def test_base_url_and_plain_http_policy(self):
        with self.assertRaises(HistorySyncConfigError):
            self._sync("http://192.168.1.20:8765")  # remote HTTP forbidden
        with self.assertRaises(HistorySyncConfigError):
            self._sync("http://127.0.0.1:8765", token=TOKEN)  # no token over plain HTTP by default
        with self.assertRaises(HistorySyncConfigError):
            self._sync("https://root:pw@127.0.0.1:8765", token=TOKEN)
        with self.assertRaises(HistorySyncConfigError):
            self._sync("https://127.0.0.1:8765/api/v1", token=TOKEN)
        with self.assertRaises(HistorySyncConfigError):
            self._sync("https://127.0.0.1:8765/?x=1", token=TOKEN)
        with self.assertRaises(HistorySyncConfigError):
            self._sync("ftp://127.0.0.1:8765")
        with self.assertRaises(HistorySyncConfigError):
            self._sync("https://127.0.0.1:notaport", token=TOKEN)
        # Loopback preview without credentials is allowed; explicit test opt-in allows a token.
        self.assertEqual(self._sync("http://127.0.0.1:8765/").base_url, "http://127.0.0.1:8765")
        self.assertEqual(self._sync("http://127.0.0.1:8765", token=TOKEN,
                                    allow_insecure_http=True).base_url, "http://127.0.0.1:8765")
        sync = self._sync("https://127.0.0.1:8765", token=TOKEN)
        self.assertEqual(sync.base_url, "https://127.0.0.1:8765")
        self.assertNotIn(TOKEN, repr(sync))
        self.assertIn("***", repr(sync))

    def test_tls_context_always_verifies(self):
        sync = self._sync("https://127.0.0.1:8765", token=TOKEN)
        context = sync._http._ssl_context
        self.assertIsNotNone(context)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        # No public knob or attribute turns verification off.
        self.assertFalse(hasattr(sync._http, "verify"))
        self.assertFalse(hasattr(sync, "insecure"))

    def test_token_and_config_validation(self):
        for token in ("bad\ntoken", "bad\rtoken", " leading", "trailing ", "a\tb"):
            with self.subTest(token=token):
                with self.assertRaises(HistorySyncConfigError):
                    self._sync("https://127.0.0.1:8765", token=token)
        for kwargs in (dict(timeout=0), dict(timeout=-1), dict(timeout=True),
                       dict(retries=True), dict(retries=-1), dict(retries=21),
                       dict(backoff=-0.1), dict(backoff=31), dict(chunk_size=10),
                       dict(chunk_size=True), dict(include_samples="yes"),
                       dict(include_incomplete=1)):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(HistorySyncConfigError):
                    self._sync("https://127.0.0.1:8765", token=TOKEN, **kwargs)
        with self.assertRaises(HistorySyncConfigError):
            self._sync("https://127.0.0.1:8765", token=TOKEN, ca_file=self.root / "missing-ca.pem")
        with self.assertRaises(HistorySyncConfigError):
            self._sync("http://127.0.0.1:8765", ca_file=self.root / "missing-ca.pem")
        with self.assertRaises(HistorySyncPathError):
            self._sync("https://127.0.0.1:8765", token=TOKEN, device_id="../dev")
        with self.assertRaises(HistorySyncConfigError):
            self._sync("https://127.0.0.1:8765", token=TOKEN, destination="")
        blocker = self.root / "not-a-dir"
        blocker.write_text("x", encoding="utf-8")
        with self.assertRaises(HistorySyncConfigError):
            HistorySync("https://127.0.0.1:8765", device_id=DEVICE, destination=blocker, token=TOKEN)
        for sizes in ({"sessions": 201}, {"segments": 501}, {"samples": 10_001},
                      {"events": 1_001}, {"bogus": 1}, {"sessions": True}, {"sessions": 0}):
            with self.subTest(sizes=sizes):
                with self.assertRaises(HistorySyncConfigError):
                    self._sync("https://127.0.0.1:8765", token=TOKEN, page_sizes=sizes)
        # Default page sizes stay within the Edge maxima.
        for resource, value in DEFAULT_PAGE_SIZES.items():
            self.assertGreater(value, 0)


# ---------------------------------------------------------------------------
# Full archive, pagination, incremental skip
# ---------------------------------------------------------------------------


class SyncArchiveTests(HistorySyncTestBase):
    def test_full_sync_paginates_all_resources_and_archives(self):
        gateway = self.start_gateway()
        sync = self.make_sync(include_samples=True)

        report = sync.sync()

        self.assertTrue(report.ok, report.errors)
        self.assertEqual(report.device_id, DEVICE)
        self.assertEqual(report.destination, str(self.archive.resolve()))
        self.assertEqual([item.session_id for item in report.sessions], [SID_A, SID_B, SID_C])
        self.assertTrue(all(item.status == "complete" for item in report.sessions))
        counts = report.counts()
        self.assertEqual(counts["sessions"], {"total": 3, "complete": 3, "partial": 0, "failed": 0})
        self.assertEqual(counts["segments"], {"downloaded": 6, "skipped": 0, "failed": 0,
                                              "bytes_downloaded": 39000})
        self.assertEqual(counts["events"], {"sessions_archived": 3, "sessions_skipped": 0,
                                            "sessions_failed": 0, "items": 15})
        self.assertEqual(counts["samples"], {"sessions_archived": 3, "sessions_skipped": 0,
                                             "sessions_failed": 0, "items": 15})
        # No server digest was supplied: the first archive is a local baseline
        # only and must not be reported as server-verified.
        self.assertEqual(report.integrity, {
            "segments": 6, "server_hash_verified": 0, "manifest_hash_verified": 0,
            "unverified_segments": 6, "skipped_without_digest": 0, "failed_segments": 0,
            "all_server_hash_verified": False, "all_digest_verified": False,
        })

        # Every session was paged (page size 2): 3 sessions => 2 pages, events/samples => 3 pages each.
        self.assertEqual(len(gateway.requests_for(SESSIONS_PATH)), 2)
        # Segments are queried per session: 3 => 2 pages; 2 => 1; 1 => 1.
        self.assertEqual(len(gateway.requests_for(SEGMENTS_PATH)), 4)
        self.assertEqual(len(gateway.requests_for(EVENTS_PATH)), 9)
        self.assertEqual(len(gateway.requests_for(SAMPLES_PATH)), 9)
        self.assertEqual(len(gateway.recorded_downloads()), 6)
        second_pages = [item for item in gateway.requests if item["query"].get("page") == "2"]
        self.assertTrue(any(item["path"] == SAMPLES_PATH for item in second_pages))

        # Every request carried the token and (for history) the Edge-facing device id.
        for request in gateway.requests:
            self.assertEqual(request["authorization"], f"Bearer {TOKEN}")
            if request["path"].startswith("/api/v1/history/"):
                self.assertEqual(request["query"].get("device_id"), DEVICE)
            if request["path"].startswith("/api/v1/history/samples"):
                self.assertEqual(request["query"].get("order"), "asc")

        # Archive layout, raw snapshots, JSONL views and manifests.
        for session in gateway.sessions:
            sid = session["session_id"]
            sdir = self.session_dir(sid)
            self.assertEqual(json.loads((sdir / "session.json").read_text(encoding="utf-8")), session)
            listed = json.loads((sdir / "segments.json").read_text(encoding="utf-8"))
            self.assertEqual([item["name"] for item in listed],
                             [seg["name"] for seg in gateway.segments if seg["session_id"] == sid])
            events = read_jsonl(sdir / "events.jsonl")
            samples = read_jsonl(sdir / "samples.jsonl")
            self.assertEqual(len(events), 5)
            self.assertEqual(len(samples), 5)
            self.assertEqual({item["session_id"] for item in events}, {sid})
            # Ascending archive order is independent of the API default (events default desc).
            self.assertEqual([item["event_id"] for item in events],
                             sorted(item["event_id"] for item in events))
            self.assertEqual([item["seq"] for item in samples], [1, 2, 3, 4, 5])
            manifest = json.loads((sdir / "manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(manifest["complete"])
            self.assertEqual(manifest["session_id"], sid)
            self.assertEqual(manifest["device_id"], DEVICE)
            self.assertEqual(manifest["events"]["complete"], True)
            self.assertEqual(manifest["events"]["count"], 5)
            self.assertEqual(manifest["samples"]["count"], 5)
            self.assertEqual(len(manifest["segments"]), session["segment_count"])
            for name in [seg["name"] for seg in gateway.segments if seg["session_id"] == sid]:
                target = sdir / "recordings" / name
                self.assertEqual(target.read_bytes(), gateway.payloads[name])
                entry = next(item for item in manifest["segments"] if item["name"] == name)
                self.assertEqual(entry["size"], len(gateway.payloads[name]))
                self.assertEqual(entry["sha256"], hashlib.sha256(gateway.payloads[name]).hexdigest())
                # No hash was supplied by the server: client computed and recorded it.
                self.assertFalse(entry["hash_verified"])
                self.assertEqual(entry["hash_source"], "none")
                self.assertEqual(json.loads((sdir / "segments.json").read_text(encoding="utf-8"))
                                 [0]["session_id"], sid)
            self.assertEqual(manifest["integrity"], {
                "segments": session["segment_count"], "server_hash_verified": 0,
                "manifest_hash_verified": 0,
                "unverified_segments": session["segment_count"],
                "all_server_hash_verified": False, "all_digest_verified": False,
            })
            self.assertFalse(list(sdir.rglob("*.part")))
            self.assertFalse(list(sdir.rglob("*.tmp")))

        saved = json.loads((self.archive / "sync-report.json").read_text(encoding="utf-8"))
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["counts"], counts)
        self.assertEqual(saved["device_id"], DEVICE)
        self.assertNotIn(TOKEN, (self.archive / "sync-report.json").read_text(encoding="utf-8"))

    def test_second_sync_skips_existing_segments_and_stable_snapshots(self):
        gateway = self.start_gateway()
        sync = self.make_sync(include_samples=True)
        first = sync.sync()
        self.assertTrue(first.ok, first.errors)
        first_mtimes = {
            path: path.stat().st_mtime_ns
            for path in self.archive.rglob("*") if path.is_file()
        }
        gateway.reset_requests()

        second = sync.sync()

        self.assertTrue(second.ok, second.errors)
        counts = second.counts()
        self.assertEqual(counts["segments"], {"downloaded": 0, "skipped": 6, "failed": 0,
                                              "bytes_downloaded": 0})
        self.assertEqual(counts["events"]["sessions_skipped"], 3)
        self.assertEqual(counts["events"]["sessions_archived"], 0)
        self.assertEqual(counts["events"]["items"], 15)
        self.assertEqual(counts["samples"]["sessions_skipped"], 3)
        self.assertEqual(counts["samples"]["items"], 15)
        # Skips are now backed by the first archive's manifest SHA-256 (still
        # not a server digest): no skip happened without a digest match.
        self.assertEqual(second.integrity, {
            "segments": 6, "server_hash_verified": 0, "manifest_hash_verified": 6,
            "unverified_segments": 0, "skipped_without_digest": 0, "failed_segments": 0,
            "all_server_hash_verified": False, "all_digest_verified": True,
        })
        self.assertEqual(gateway.recorded_downloads(), [])
        self.assertEqual(gateway.requests_for(EVENTS_PATH), [])
        self.assertEqual(gateway.requests_for(SAMPLES_PATH), [])
        # Listings still happen so newly completed segments can be discovered.
        self.assertEqual(len(gateway.requests_for(SESSIONS_PATH)), 2)
        self.assertEqual(len(gateway.requests_for(SEGMENTS_PATH)), 4)
        for path, mtime in first_mtimes.items():
            if path.name in ("sync-report.json", "manifest.json", "session.json", "segments.json"):
                continue  # metadata snapshots are rewritten atomically on every run
            self.assertEqual(path.stat().st_mtime_ns, mtime, path)
        for session in second.sessions:
            self.assertEqual(session.status, "complete")
            self.assertEqual(session.events["status"], "skipped")
            self.assertEqual(session.samples["status"], "skipped")
            self.assertTrue(all(seg.status == "skipped" for seg in session.segments))
            self.assertTrue(all(seg.manifest_hash_verified for seg in session.segments))
            self.assertFalse(any(seg.hash_verified for seg in session.segments))
            self.assertTrue(all(seg.hash_source == "manifest" for seg in session.segments))
        manifest = json.loads((self.session_dir(SID_A) / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["integrity"], {
            "segments": 3, "server_hash_verified": 0, "manifest_hash_verified": 3,
            "unverified_segments": 0, "all_server_hash_verified": False,
            "all_digest_verified": True,
        })
        self.assertTrue(all(item["hash_source"] == "manifest" for item in manifest["segments"]))

        # refresh_snapshots forces re-export without re-downloading segments.
        gateway.reset_requests()
        third = sync.sync(refresh_snapshots=True)
        self.assertTrue(third.ok, third.errors)
        self.assertEqual(third.counts()["segments"]["skipped"], 6)
        self.assertEqual(third.counts()["segments"]["downloaded"], 0)
        self.assertEqual(third.integrity["manifest_hash_verified"], 6)
        self.assertEqual(third.integrity["skipped_without_digest"], 0)
        self.assertTrue(third.integrity["all_digest_verified"])
        self.assertFalse(third.integrity["all_server_hash_verified"])
        self.assertEqual(third.counts()["events"]["sessions_archived"], 3)
        self.assertEqual(third.counts()["samples"]["sessions_archived"], 3)
        self.assertEqual(gateway.recorded_downloads(), [])

    def test_existing_file_with_wrong_size_or_hash_is_redownloaded(self):
        gateway = self.start_gateway(include_hashes=True)
        sync = self.make_sync()
        first = sync.sync()
        self.assertTrue(first.ok, first.errors)
        for session in first.sessions:
            self.assertTrue(all(seg.hash_verified for seg in session.segments), session.segments)
        target_hash = self.recordings_dir(SID_A) / f"{SID_A}-0000.mcap"
        target_size = self.recordings_dir(SID_A) / f"{SID_A}-0001.mcap"
        # Same size, different content: only the server-provided hash can catch this.
        data = bytearray(target_hash.read_bytes())
        data[20] ^= 0xFF
        target_hash.write_bytes(bytes(data))
        # Truncated local file: size check catches this even without hashes.
        target_size.write_bytes(target_size.read_bytes()[:-123])
        gateway.reset_requests()

        second = sync.sync()

        self.assertTrue(second.ok, second.errors)
        counts = second.counts()
        self.assertEqual(counts["segments"]["downloaded"], 2)
        self.assertEqual(counts["segments"]["skipped"], 4)
        downloaded = {item["path"].rsplit("/", 1)[-1] for item in gateway.recorded_downloads()}
        self.assertEqual(downloaded, {target_hash.name, target_size.name})
        self.assertEqual(target_hash.read_bytes(), gateway.payloads[target_hash.name])
        self.assertEqual(target_size.read_bytes(), gateway.payloads[target_size.name])
        restored = next(item for item in second.sessions if item.session_id == SID_A)
        by_name = {seg.name: seg for seg in restored.segments}
        self.assertEqual(by_name[target_hash.name].status, "downloaded")
        self.assertTrue(by_name[target_hash.name].hash_verified)
        self.assertEqual(by_name[target_size.name].status, "downloaded")
        self.assertEqual({seg.status for seg in restored.segments
                          if seg.name not in (target_hash.name, target_size.name)}, {"skipped"})
        self.assertTrue(all(seg.hash_verified for seg in restored.segments))
        self.assertTrue(all(seg.hash_source == "server" for seg in restored.segments))
        self.assertEqual(second.integrity["server_hash_verified"], 6)
        self.assertTrue(second.integrity["all_server_hash_verified"])
        self.assertTrue(second.integrity["all_digest_verified"])

    def test_header_hash_is_verified_when_present(self):
        gateway = self.start_gateway(header_hashes=True)
        sync = self.make_sync()
        report = sync.sync()
        self.assertTrue(report.ok, report.errors)
        segmented = [seg for session in report.sessions for seg in session.segments]
        self.assertEqual(len(segmented), 6)
        self.assertTrue(all(seg.hash_verified for seg in segmented))
        manifest = json.loads((self.session_dir(SID_A) / "manifest.json").read_text(encoding="utf-8"))
        for entry in manifest["segments"]:
            payload = gateway.payloads[entry["name"]]
            self.assertEqual(entry["sha256"], hashlib.sha256(payload).hexdigest())
            self.assertTrue(entry["hash_verified"])

    def test_hash_mismatch_blocks_promotion_and_can_be_retried(self):
        gateway = self.start_gateway(include_hashes=True)
        bad_name = f"{SID_A}-0001.mcap"
        gateway.wrong_hashes.add(bad_name)
        sync = self.make_sync(retries=1)
        report = sync.sync()
        self.assertFalse(report.ok)
        self.assertEqual(report.counts()["segments"]["failed"], 1)
        self.assertEqual(report.counts()["segments"]["downloaded"], 5)
        failed = [entry for entry in report.errors if entry["scope"] == "segment"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["segment"], bad_name)
        self.assertEqual(failed[0]["type"], "HistorySyncIntegrityError")
        self.assertEqual(failed[0]["attempts"], 2)
        self.assertIn("sha256", failed[0]["message"])
        self.assertFalse((self.recordings_dir(SID_A) / bad_name).exists())
        self.assertFalse((self.recordings_dir(SID_A) / (bad_name + ".part")).exists())
        self.assertNotIn(bad_name, {item["name"] for item in json.loads(
            (self.session_dir(SID_A) / "manifest.json").read_text(encoding="utf-8"))["segments"]})
        saved = json.loads((self.archive / "sync-report.json").read_text(encoding="utf-8"))
        self.assertFalse(saved["ok"])
        self.assertEqual(saved["counts"]["segments"]["failed"], 1)

        gateway.wrong_hashes.discard(bad_name)
        gateway.reset_requests()
        repaired = sync.sync()
        self.assertTrue(repaired.ok, repaired.errors)
        self.assertEqual(repaired.counts()["segments"]["downloaded"], 1)
        self.assertEqual(repaired.counts()["segments"]["skipped"], 5)
        self.assertEqual((self.recordings_dir(SID_A) / bad_name).read_bytes(),
                         gateway.payloads[bad_name])

    def test_incomplete_segments_are_skipped_by_default_and_opt_in(self):
        gateway = self.start_gateway()
        name = f"{SID_A}-0009.mcap.incomplete"
        payload = make_payload(name, 3500)
        gateway.payloads[name] = payload
        gateway.segments.append({
            "session_id": SID_A, "device_id": DEVICE, "build_id": BUILD, "ordinal": 9,
            "name": name, "size_bytes": 3000, "samples": 2, "complete": False,
            "incomplete": True, "corrupt": False, "status": "incomplete", "error": "",
            "missing": False, "indexed": True,
        })
        sync = self.make_sync()
        first = sync.sync()
        self.assertTrue(first.ok, first.errors)
        self.assertEqual(first.counts()["segments"]["downloaded"], 6)
        self.assertFalse((self.recordings_dir(SID_A) / name).exists())
        # Default segments query filters at the server; samples/events are unaffected.
        for request in gateway.requests_for(SEGMENTS_PATH):
            self.assertEqual(request["query"].get("include_incomplete"), "false")

        gateway.reset_requests()
        second = sync.sync(include_incomplete=True, include_samples=False, include_events=False)
        self.assertTrue(second.ok, second.errors)
        self.assertEqual(second.counts()["segments"]["downloaded"], 1)
        self.assertEqual(second.counts()["segments"]["skipped"], 6)
        # Live incomplete sizes are not a strict expectation (the mock lists a stale 3000
        # while the file is 3500 bytes); the download still succeeds and records the real size.
        target = self.recordings_dir(SID_A) / name
        self.assertEqual(target.read_bytes(), payload)
        manifest = json.loads((self.session_dir(SID_A) / "manifest.json").read_text(encoding="utf-8"))
        entry = next(item for item in manifest["segments"] if item["name"] == name)
        self.assertTrue(entry["incomplete"])
        self.assertEqual(entry["size"], len(payload))
        self.assertEqual(len(gateway.recorded_downloads()), 1)

    def test_session_filter_and_snapshot_toggles(self):
        self.start_gateway()
        sync = self.make_sync()
        report = sync.sync(session_ids=[SID_B], include_samples=False, include_events=False)
        self.assertTrue(report.ok, report.errors)
        self.assertEqual([item.session_id for item in report.sessions], [SID_B])
        self.assertEqual(report.counts()["segments"]["downloaded"], 2)
        self.assertIsNone(report.sessions[0].events)
        self.assertIsNone(report.sessions[0].samples)
        self.assertFalse((self.session_dir(SID_A)).exists())
        self.assertFalse((self.session_dir(SID_C)).exists())
        self.assertFalse((self.session_dir(SID_B) / "events.jsonl").exists())
        self.assertFalse((self.session_dir(SID_B) / "samples.jsonl").exists())
        self.assertEqual(self.gateway.requests_for(EVENTS_PATH), [])
        self.assertEqual(self.gateway.requests_for(SAMPLES_PATH), [])
        # Filtered sync only lists the chosen session's segments, never other sessions'.
        queried = {request["query"].get("session_id")
                   for request in self.gateway.requests_for(SEGMENTS_PATH)}
        self.assertEqual(queried, {SID_B})


# ---------------------------------------------------------------------------
# Round 3: manifest-derived integrity, no unverified skips, samples opt-in
# ---------------------------------------------------------------------------


class HistoryIntegrityRound3Tests(HistorySyncTestBase):
    @staticmethod
    def _session(report, sid=SID_A):
        return next(item for item in report.sessions if item.session_id == sid)

    def test_default_sync_does_not_export_samples(self):
        gateway = self.start_gateway()
        sync = self.make_sync()
        self.assertFalse(sync.include_samples)

        report = sync.sync()

        self.assertTrue(report.ok, report.errors)
        self.assertEqual(gateway.requests_for(SAMPLES_PATH), [])
        self.assertEqual(report.counts()["samples"], {
            "sessions_archived": 0, "sessions_skipped": 0,
            "sessions_failed": 0, "items": 0,
        })
        self.assertEqual(report.counts()["events"]["sessions_archived"], 3)
        self.assertEqual(report.counts()["segments"]["downloaded"], 6)
        for session in report.sessions:
            self.assertIsNone(session.samples)
            sdir = self.session_dir(session.session_id)
            self.assertFalse((sdir / "samples.jsonl").exists())
            self.assertTrue((sdir / "events.jsonl").is_file())
            manifest = json.loads((sdir / "manifest.json").read_text(encoding="utf-8"))
            self.assertIsNone(manifest["samples"])
            self.assertEqual(manifest["events"]["count"], 5)
            self.assertEqual(manifest["events"]["hash_source"], "none")

        # Opt in explicitly for the derived sample snapshot; events/segments
        # stay incremental and are not re-queried/re-downloaded.
        gateway.reset_requests()
        opted = sync.sync(include_samples=True)
        self.assertTrue(opted.ok, opted.errors)
        self.assertEqual(len(gateway.requests_for(SAMPLES_PATH)), 9)  # 3 pages * 3 sessions
        self.assertEqual(opted.counts()["samples"], {
            "sessions_archived": 3, "sessions_skipped": 0,
            "sessions_failed": 0, "items": 15,
        })
        self.assertEqual(opted.counts()["events"]["sessions_skipped"], 3)
        self.assertEqual(opted.counts()["segments"]["skipped"], 6)
        self.assertEqual(gateway.recorded_downloads(), [])
        for session in opted.sessions:
            self.assertIsNotNone(session.samples)
            self.assertEqual(session.samples["status"], "archived")
            self.assertEqual(session.samples["count"], 5)
            sdir = self.session_dir(session.session_id)
            self.assertEqual(len(read_jsonl(sdir / "samples.jsonl")), 5)
            manifest = json.loads((sdir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["samples"]["count"], 5)
            self.assertEqual(manifest["samples"]["sha256"],
                             hashlib.sha256((sdir / "samples.jsonl").read_bytes()).hexdigest())
        self.assertEqual(opted.integrity["manifest_hash_verified"], 6)
        self.assertEqual(opted.integrity["skipped_without_digest"], 0)

    def test_manifest_sha_detects_same_length_tamper_without_server_hash(self):
        gateway = self.start_gateway()  # No server digest anywhere in this scenario.
        sync = self.make_sync()
        first = sync.sync()
        self.assertTrue(first.ok, first.errors)
        self.assertEqual(first.integrity["server_hash_verified"], 0)
        self.assertEqual(first.integrity["unverified_segments"], 6)
        self.assertFalse(first.integrity["all_server_hash_verified"])

        tampered_name = f"{SID_A}-0000.mcap"
        target = self.recordings_dir(SID_A) / tampered_name
        original = target.read_bytes()
        tampered = bytearray(original)
        tampered[20] ^= 0x01
        self.assertEqual(len(tampered), len(original))
        target.write_bytes(bytes(tampered))
        gateway.reset_requests()

        second = sync.sync()

        self.assertTrue(second.ok, second.errors)
        self.assertEqual(second.counts()["segments"], {
            "downloaded": 1, "skipped": 5, "failed": 0,
            "bytes_downloaded": len(original),
        })
        self.assertEqual([item["path"] for item in gateway.recorded_downloads()],
                         [RECORDING_PATH + tampered_name])
        self.assertEqual(target.read_bytes(), original)
        restored = self._session(second, SID_A)
        by_name = {seg.name: seg for seg in restored.segments}
        repaired = by_name[tampered_name]
        self.assertEqual(repaired.status, "downloaded")
        self.assertFalse(repaired.hash_verified)
        self.assertTrue(repaired.manifest_hash_verified)
        self.assertEqual(repaired.hash_source, "manifest")
        for name, other in by_name.items():
            if name == tampered_name:
                continue
            self.assertEqual(other.status, "skipped", name)
            self.assertFalse(other.hash_verified, name)
            self.assertTrue(other.manifest_hash_verified, name)
            self.assertEqual(other.hash_source, "manifest", name)
        self.assertEqual(second.integrity, {
            "segments": 6, "server_hash_verified": 0, "manifest_hash_verified": 6,
            "unverified_segments": 0, "skipped_without_digest": 0, "failed_segments": 0,
            "all_server_hash_verified": False, "all_digest_verified": True,
        })
        manifest = json.loads((self.session_dir(SID_A) / "manifest.json")
                              .read_text(encoding="utf-8"))
        entry = next(item for item in manifest["segments"] if item["name"] == tampered_name)
        self.assertEqual(entry["sha256"], hashlib.sha256(original).hexdigest())
        self.assertFalse(entry["hash_verified"])
        self.assertEqual(entry["hash_source"], "manifest")
        self.assertEqual(manifest["integrity"], {
            "segments": 3, "server_hash_verified": 0, "manifest_hash_verified": 3,
            "unverified_segments": 0, "all_server_hash_verified": False,
            "all_digest_verified": True,
        })
        saved = json.loads((self.archive / "sync-report.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["integrity"], second.integrity)
        self.assertFalse(saved["integrity"]["all_server_hash_verified"])
        self.assertEqual(saved["integrity"]["skipped_without_digest"], 0)

        # Once repaired, all six files skip again via the verified baseline.
        gateway.reset_requests()
        third = sync.sync()
        self.assertTrue(third.ok, third.errors)
        self.assertEqual(third.counts()["segments"]["skipped"], 6)
        self.assertEqual(third.counts()["segments"]["downloaded"], 0)
        self.assertEqual(third.integrity["manifest_hash_verified"], 6)
        self.assertEqual(third.integrity["skipped_without_digest"], 0)
        self.assertEqual(gateway.recorded_downloads(), [])

    def test_missing_manifest_forces_redownload_not_unverified_skip(self):
        gateway = self.start_gateway()
        sync = self.make_sync()
        first = sync.sync()
        self.assertTrue(first.ok, first.errors)
        manifest_path = self.session_dir(SID_A) / "manifest.json"
        manifest_path.unlink()
        gateway.reset_requests()

        second = sync.sync()

        self.assertTrue(second.ok, second.errors)
        self.assertEqual(second.counts()["segments"]["downloaded"], 3)
        self.assertEqual(second.counts()["segments"]["skipped"], 3)
        expected_downloads = {
            RECORDING_PATH + f"{SID_A}-{ordinal:04d}.mcap" for ordinal in range(3)
        }
        self.assertEqual({item["path"] for item in gateway.recorded_downloads()},
                         expected_downloads)
        recreated_session = self._session(second, SID_A)
        for seg in recreated_session.segments:
            self.assertEqual(seg.status, "downloaded", seg.name)
            self.assertFalse(seg.hash_verified, seg.name)
            self.assertFalse(seg.manifest_hash_verified, seg.name)
            self.assertEqual(seg.hash_source, "none", seg.name)
        self.assertEqual(second.integrity["unverified_segments"], 3)
        self.assertEqual(second.integrity["manifest_hash_verified"], 3)
        self.assertEqual(second.integrity["skipped_without_digest"], 0)
        self.assertFalse(second.integrity["all_server_hash_verified"])
        self.assertFalse(second.integrity["all_digest_verified"])
        recreated = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertTrue(recreated["complete"])
        self.assertEqual(recreated["integrity"]["unverified_segments"], 3)
        self.assertEqual(recreated["integrity"]["manifest_hash_verified"], 0)
        self.assertFalse(recreated["integrity"]["all_server_hash_verified"])
        self.assertTrue(all(item["hash_source"] == "none" for item in recreated["segments"]))

    def test_manifest_entry_without_sha_is_redownloaded(self):
        gateway = self.start_gateway()
        sync = self.make_sync()
        first = sync.sync()
        self.assertTrue(first.ok, first.errors)
        manifest_path = self.session_dir(SID_A) / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        missing_sha_name = f"{SID_A}-0001.mcap"
        for entry in manifest["segments"]:
            if entry["name"] == missing_sha_name:
                entry.pop("sha256", None)
                entry["hash_verified"] = False
                # Even a stale label must not authorise a skip without a digest.
                entry["hash_source"] = "manifest"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
        target = self.recordings_dir(SID_A) / missing_sha_name
        original = target.read_bytes()
        tampered = bytearray(original)
        tampered[20] ^= 0xAA
        target.write_bytes(bytes(tampered))
        gateway.reset_requests()

        second = sync.sync()

        self.assertTrue(second.ok, second.errors)
        self.assertEqual(second.counts()["segments"]["downloaded"], 1)
        self.assertEqual(second.counts()["segments"]["skipped"], 5)
        self.assertEqual([item["path"] for item in gateway.recorded_downloads()],
                         [RECORDING_PATH + missing_sha_name])
        self.assertEqual(target.read_bytes(), original)
        repaired = next(seg for seg in self._session(second, SID_A).segments
                        if seg.name == missing_sha_name)
        self.assertEqual(repaired.status, "downloaded")
        self.assertFalse(repaired.hash_verified)
        self.assertFalse(repaired.manifest_hash_verified)
        self.assertEqual(repaired.hash_source, "none")
        self.assertEqual(second.integrity["unverified_segments"], 1)
        self.assertEqual(second.integrity["manifest_hash_verified"], 5)
        self.assertEqual(second.integrity["skipped_without_digest"], 0)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        entry = next(item for item in manifest["segments"] if item["name"] == missing_sha_name)
        self.assertEqual(entry["sha256"], hashlib.sha256(original).hexdigest())
        self.assertEqual(entry["hash_source"], "none")

    def test_redownload_still_mismatching_manifest_fails_then_recovers(self):
        gateway = self.start_gateway()
        sync = self.make_sync(retries=1)
        first = sync.sync()
        self.assertTrue(first.ok, first.errors)
        name = f"{SID_A}-0002.mcap"
        target = self.recordings_dir(SID_A) / name
        part = target.parent / (name + ".part")
        manifest_path = self.session_dir(SID_A) / "manifest.json"
        baseline = next(item["sha256"] for item in json.loads(
            manifest_path.read_text(encoding="utf-8"))["segments"] if item["name"] == name)
        original = gateway.payloads[name]
        self.assertEqual(hashlib.sha256(original).hexdigest(), baseline)
        target.unlink()
        # Edge bytes change (same length) without any server digest: a fresh
        # download no longer matches the first-archive baseline.
        changed = bytearray(original)
        changed[30] ^= 0x7F
        gateway.payloads[name] = bytes(changed)
        self.assertEqual(len(changed), len(original))
        gateway.reset_requests()

        second = sync.sync()

        self.assertFalse(second.ok)
        self.assertEqual(second.counts()["segments"]["failed"], 1)
        self.assertEqual(second.counts()["segments"]["skipped"], 5)
        self.assertEqual(second.counts()["segments"]["downloaded"], 0)
        failed = [entry for entry in second.errors if entry["scope"] == "segment"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["segment"], name)
        self.assertEqual(failed[0]["type"], "HistorySyncIntegrityError")
        self.assertEqual(failed[0]["attempts"], 2)
        self.assertIn("sha256", failed[0]["message"])
        self.assertIn("manifest", failed[0]["message"])
        self.assertFalse(target.exists())
        self.assertFalse(part.exists())
        self.assertEqual(len(gateway.recorded_downloads()), 2)  # retries=1
        self.assertEqual(second.integrity["failed_segments"], 1)
        self.assertEqual(second.integrity["skipped_without_digest"], 0)
        self.assertFalse(second.integrity["all_digest_verified"])
        self.assertFalse(second.integrity["all_server_hash_verified"])
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertFalse(manifest["complete"])
        retained = next(item for item in manifest["segments"] if item["name"] == name)
        self.assertEqual(retained["sha256"], baseline)

        # Restoring the server bytes lets the retry match the stored baseline
        # and complete the archive again.
        gateway.payloads[name] = original
        gateway.reset_requests()
        third = sync.sync()
        self.assertTrue(third.ok, third.errors)
        self.assertEqual(third.counts()["segments"]["downloaded"], 1)
        self.assertEqual(third.counts()["segments"]["skipped"], 5)
        self.assertEqual(target.read_bytes(), original)
        repaired = next(seg for seg in self._session(third, SID_A).segments if seg.name == name)
        self.assertEqual(repaired.status, "downloaded")
        self.assertFalse(repaired.hash_verified)
        self.assertTrue(repaired.manifest_hash_verified)
        self.assertEqual(repaired.hash_source, "manifest")
        self.assertTrue(third.integrity["all_digest_verified"])
        self.assertFalse(third.integrity["all_server_hash_verified"])

    def test_tampered_snapshots_are_reexported_against_manifest_sha(self):
        gateway = self.start_gateway()
        sync = self.make_sync(include_samples=True)
        first = sync.sync()
        self.assertTrue(first.ok, first.errors)
        sdir = self.session_dir(SID_A)
        events_path = sdir / "events.jsonl"
        samples_path = sdir / "samples.jsonl"
        original_events = events_path.read_bytes()
        original_samples = samples_path.read_bytes()
        events_path.write_bytes(original_events + b'{"tampered":true}\n')
        changed_samples = bytearray(original_samples)
        changed_samples[-2] ^= 0x01
        samples_path.write_bytes(bytes(changed_samples))
        gateway.reset_requests()

        second = sync.sync()

        self.assertTrue(second.ok, second.errors)
        restored = self._session(second, SID_A)
        self.assertEqual(restored.events["status"], "archived")
        self.assertEqual(restored.samples["status"], "archived")
        self.assertEqual(restored.events["count"], 5)
        self.assertEqual(restored.samples["count"], 5)
        self.assertEqual(events_path.read_bytes(), original_events)
        self.assertEqual(samples_path.read_bytes(), original_samples)
        self.assertEqual(len(gateway.requests_for(EVENTS_PATH)), 3)  # 5 events, page size 2
        self.assertEqual(len(gateway.requests_for(SAMPLES_PATH)), 3)
        other = self._session(second, SID_B)
        self.assertEqual(other.events["status"], "skipped")
        self.assertEqual(other.samples["status"], "skipped")
        manifest = json.loads((sdir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["events"]["sha256"],
                         hashlib.sha256(original_events).hexdigest())
        self.assertEqual(manifest["samples"]["sha256"],
                         hashlib.sha256(original_samples).hexdigest())

        # Re-exported snapshots satisfy the manifest baseline on the next run.
        gateway.reset_requests()
        third = sync.sync()
        self.assertTrue(third.ok, third.errors)
        self.assertEqual(gateway.requests_for(EVENTS_PATH), [])
        self.assertEqual(gateway.requests_for(SAMPLES_PATH), [])
        third_a = self._session(third, SID_A)
        self.assertEqual(third_a.events["status"], "skipped")
        self.assertEqual(third_a.samples["status"], "skipped")
        self.assertTrue(third_a.events["manifest_hash_verified"])
        self.assertEqual(third_a.events["hash_source"], "manifest")
        self.assertTrue(third_a.samples["manifest_hash_verified"])
        self.assertEqual(third_a.samples["hash_source"], "manifest")

    def test_server_hash_supersedes_stale_manifest_baseline(self):
        gateway = self.start_gateway()  # First archive has no server digest.
        sync = self.make_sync()
        first = sync.sync()
        self.assertTrue(first.ok, first.errors)
        name = f"{SID_A}-0000.mcap"
        target = self.recordings_dir(SID_A) / name
        old_bytes = gateway.payloads[name]
        old_sha = hashlib.sha256(old_bytes).hexdigest()
        self.assertEqual(target.read_bytes(), old_bytes)

        # Edge later exposes digests and re-materialises this one segment.
        new_bytes = bytearray(old_bytes)
        new_bytes[10] ^= 0x3C
        gateway.payloads[name] = bytes(new_bytes)
        gateway.include_hashes = True
        gateway.reset_requests()

        second = sync.sync()

        self.assertTrue(second.ok, second.errors)
        self.assertEqual(second.counts()["segments"]["downloaded"], 1)
        self.assertEqual(second.counts()["segments"]["skipped"], 5)
        self.assertEqual(target.read_bytes(), bytes(new_bytes))
        repaired = next(seg for seg in self._session(second, SID_A).segments if seg.name == name)
        self.assertEqual(repaired.status, "downloaded")
        self.assertTrue(repaired.hash_verified)
        self.assertFalse(repaired.manifest_hash_verified)
        self.assertEqual(repaired.hash_source, "server")
        self.assertEqual(repaired.sha256, hashlib.sha256(bytes(new_bytes)).hexdigest())
        self.assertNotEqual(old_sha, repaired.sha256)
        entry = next(item for item in json.loads(
            (self.session_dir(SID_A) / "manifest.json").read_text(encoding="utf-8"))["segments"]
            if item["name"] == name)
        self.assertEqual(entry["sha256"], repaired.sha256)
        self.assertTrue(entry["hash_verified"])
        self.assertEqual(entry["hash_source"], "server")
        self.assertEqual(second.integrity["server_hash_verified"], 6)
        self.assertTrue(second.integrity["all_server_hash_verified"])
        self.assertTrue(second.integrity["all_digest_verified"])
        self.assertEqual(second.integrity["skipped_without_digest"], 0)


# ---------------------------------------------------------------------------
# Path traversal and unsafe server data
# ---------------------------------------------------------------------------


class PathTraversalTests(HistorySyncTestBase):
    def test_malicious_segment_name_is_rejected_without_any_write_or_request(self):
        gateway = self.start_gateway()
        evil = f"{SID_A}-0099.mcap"
        for bad_name in ("../escaped.mcap", "..\\escaped.mcap", "nested/escaped.mcap"):
            gateway.segments.append({
                "session_id": SID_A, "device_id": DEVICE, "build_id": BUILD,
                "ordinal": 99, "name": bad_name,
                "size_bytes": 1234, "complete": True, "incomplete": False,
                "corrupt": False, "status": "complete",
            })
        sync = self.make_sync()
        report = sync.sync()
        self.assertFalse(report.ok)
        self.assertEqual(report.counts()["segments"]["downloaded"], 6)
        self.assertEqual(report.counts()["segments"]["failed"], 3)
        path_errors = [entry for entry in report.errors if entry["type"] == "HistorySyncPathError"]
        self.assertEqual(len(path_errors), 3)
        self.assertEqual({entry["scope"] for entry in path_errors}, {"segment"})
        self.assertEqual({entry["segment"] for entry in path_errors},
                         {"../escaped.mcap", "..\\escaped.mcap", "nested/escaped.mcap"})
        # Nothing escaped the archive directory and no traversal name was sent to /recordings.
        self.assertFalse((self.root / "escaped.mcap").exists())
        self.assertFalse((self.archive / "escaped.mcap").exists())
        self.assertFalse((self.archive / DEVICE / "sessions" / "escaped.mcap").exists())
        requested = {item["path"] for item in gateway.recorded_downloads()}
        self.assertFalse(any("escaped" in path for path in requested))
        self.assertFalse(any(not path.startswith(RECORDING_PATH) for path in requested))
        self.assertEqual(len(requested), 6)

        gateway.reset_requests()
        with self.assertRaises(HistorySyncPathError):
            sync.download_segment("../escaped.mcap", session_id=SID_A)
        with self.assertRaises(HistorySyncPathError):
            sync.download_segment("C:\\escaped.mcap", session_id=SID_A)
        with self.assertRaises(HistorySyncPathError):
            sync.download_segment("ok.mcap", session_id="../escape")
        self.assertEqual(gateway.requests, [])

    def test_unsafe_session_id_is_rejected_without_creating_directories(self):
        gateway = self.start_gateway()
        bad_session = dict(gateway.sessions[0])
        bad_session.update(session_id="../../escaped-session",
                           started_at=T0 + 500_000, stopped_at=T0 + 560_000)
        gateway.sessions.append(bad_session)
        sync = self.make_sync()
        report = sync.sync()
        self.assertFalse(report.ok)
        failed = [item for item in report.sessions if item.session_id == "../../escaped-session"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0].status, "failed")
        self.assertEqual(failed[0].errors[0]["scope"], "session")
        self.assertEqual(failed[0].errors[0]["type"], "HistorySyncPathError")
        self.assertEqual(report.counts()["sessions"]["failed"], 1)
        self.assertEqual(report.counts()["segments"]["downloaded"], 6)
        escape = self.root / "escaped-session"
        self.assertFalse(escape.exists())
        self.assertFalse((self.archive / "escaped-session").exists())
        self.assertFalse(any(".." in item["path"] for item in gateway.recorded_downloads()))
        # A manifest/report still exists for the healthy sessions.
        self.assertTrue((self.session_dir(SID_A) / "manifest.json").is_file())

    def test_symlinked_target_is_not_followed(self):
        self.start_gateway()
        sync = self.make_sync()
        sync.sync()
        target = self.recordings_dir(SID_A) / f"{SID_A}-0000.mcap"
        outside = self.root / "outside.bin"
        outside.write_bytes(b"do not touch")
        target.unlink()
        try:
            target.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available for this test user")
        report = sync.sync()
        # The symlink must not be treated as a valid archived file nor written through.
        self.assertFalse(report.ok)
        self.assertEqual(outside.read_bytes(), b"do not touch")
        failed = [entry for entry in report.errors if entry.get("segment") == target.name]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["type"], "HistorySyncPathError")


# ---------------------------------------------------------------------------
# HTTP error handling, retry and redaction
# ---------------------------------------------------------------------------


class HttpErrorTests(HistorySyncTestBase):
    def test_409_is_retried_then_succeeds(self):
        gateway = self.start_gateway()
        gateway.script(SESSIONS_PATH, (409, "远端设备标识尚未建立"), (409, "Edge 暂不可达"))
        sync = self.make_sync(retries=2)
        report = sync.sync()
        self.assertTrue(report.ok, report.errors)
        self.assertEqual(report.counts()["sessions"]["total"], 3)
        # Two scripted 409s + page 1 + page 2 = four sessions requests.
        self.assertEqual(len(gateway.requests_for(SESSIONS_PATH)), 4)

    def test_409_exhausted_raises_after_bounded_retries(self):
        gateway = self.start_gateway()
        gateway.script(SESSIONS_PATH, (409, "Edge 暂不可达"), (409, "Edge 暂不可达"))
        sync = self.make_sync(retries=1)
        with self.assertRaises(HistorySyncHTTPError) as caught:
            list(sync.iter_sessions())
        self.assertEqual(caught.exception.status, 409)
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(caught.exception.attempts, 2)
        self.assertIn("Edge 暂不可达", str(caught.exception))
        self.assertEqual(len(gateway.requests_for(SESSIONS_PATH)), 2)
        self.assertFalse((self.archive / "sync-report.json").exists())

    def test_404_and_422_are_permanent_and_preserve_detail(self):
        gateway = self.start_gateway()
        sync = self.make_sync(retries=3)
        gateway.script(SESSIONS_PATH, (404, "找不到录制会话"))
        with self.assertRaises(HistorySyncHTTPError) as caught:
            list(sync.iter_sessions())
        self.assertEqual(caught.exception.status, 404)
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(caught.exception.attempts, 1)
        self.assertEqual(len(gateway.requests_for(SESSIONS_PATH)), 1)
        self.assertIn("找不到录制会话", str(caught.exception))

        gateway.reset_requests()
        gateway.script(SESSIONS_PATH, (422, "page_size 必须是 ≥1 的整数"))
        with self.assertRaises(HistorySyncHTTPError) as caught:
            list(sync.iter_sessions())
        self.assertEqual(caught.exception.status, 422)
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(caught.exception.attempts, 1)
        self.assertEqual(len(gateway.requests_for(SESSIONS_PATH)), 1)
        self.assertIn("page_size 必须是 ≥1 的整数", str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))

    def test_5xx_is_retried(self):
        gateway = self.start_gateway()
        gateway.script(SESSIONS_PATH, (503, "暂时不可用"))
        sync = self.make_sync(retries=1)
        sessions = list(sync.iter_sessions())
        self.assertEqual(len(sessions), 3)
        self.assertEqual(len(gateway.requests_for(SESSIONS_PATH)), 3)  # 503 retry + 2 pages

    def test_redirects_are_not_followed(self):
        gateway = self.start_gateway()
        gateway.redirects[SESSIONS_PATH] = "/api/v1/redirect-target"
        gateway.script("/api/v1/redirect-target", (200, "redirect target should never be requested"))
        sync = self.make_sync(retries=2)
        with self.assertRaises((HistorySyncHTTPError, HistorySyncProtocolError)) as caught:
            list(sync.iter_sessions())
        if isinstance(caught.exception, HistorySyncHTTPError):
            self.assertEqual(caught.exception.status, 302)
            self.assertFalse(caught.exception.retryable)
        self.assertEqual(gateway.requests_for("/api/v1/redirect-target"), [])
        self.assertEqual(len(gateway.requests_for(SESSIONS_PATH)), 1)

    def test_wrong_token_fails_closed_and_never_echoes_token(self):
        gateway = self.start_gateway()
        gateway.echo_auth = True
        wrong = "wrong-" + TOKEN
        sync = self.make_sync(token=wrong)
        with self.assertLogs("smartcar_debug.history_sync", level="INFO") as captured:
            with self.assertRaises(HistorySyncHTTPError) as caught:
                sync.sync()
        self.assertEqual(caught.exception.status, 403)
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(caught.exception.attempts, 1)
        self.assertEqual(len(gateway.requests_for(SESSIONS_PATH)), 1)
        message = str(caught.exception)
        self.assertNotIn(wrong, message)
        self.assertNotIn(TOKEN, message)
        self.assertNotIn(wrong, "\n".join(captured.output))
        self.assertNotIn(TOKEN, "\n".join(captured.output))
        self.assertFalse((self.archive / "sync-report.json").exists())
        # The server did receive the wrong Bearer header (no auth bypass attempted).
        request = gateway.requests_for(SESSIONS_PATH)[0]
        self.assertEqual(request["authorization"], f"Bearer {wrong}")

    def test_404_download_is_recorded_and_other_segments_continue(self):
        gateway = self.start_gateway()
        missing = f"{SID_A}-0001.mcap"
        gateway.missing_payloads.add(missing)
        sync = self.make_sync(retries=2, include_samples=True)
        report = sync.sync()
        self.assertFalse(report.ok)
        counts = report.counts()
        self.assertEqual(counts["segments"]["downloaded"], 5)
        self.assertEqual(counts["segments"]["failed"], 1)
        failed = [entry for entry in report.errors if entry["scope"] == "segment"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["segment"], missing)
        self.assertEqual(failed[0]["status"], 404)
        self.assertEqual(failed[0]["attempts"], 1)  # 404 is not retried
        self.assertEqual(len(gateway.recorded_downloads()), 6)  # 5 successes + this one failure
        self.assertFalse((self.recordings_dir(SID_A) / missing).exists())
        session = next(item for item in report.sessions if item.session_id == SID_A)
        self.assertEqual(session.status, "partial")
        self.assertEqual(session.events["status"], "archived")
        self.assertEqual(session.samples["status"], "archived")
        self.assertNotIn(missing, {item.name for item in session.segments if item.status != "failed"})

        gateway.missing_payloads.discard(missing)
        gateway.reset_requests()
        repaired = sync.sync()
        self.assertTrue(repaired.ok, repaired.errors)
        self.assertEqual(repaired.counts()["segments"]["downloaded"], 1)
        self.assertEqual(repaired.counts()["segments"]["skipped"], 5)
        self.assertEqual((self.recordings_dir(SID_A) / missing).read_bytes(),
                         gateway.payloads[missing])

    def test_incomplete_pagination_is_not_treated_as_complete(self):
        gateway = self.start_gateway()
        gateway.bad_pagination = "empty"
        sync = self.make_sync()
        with self.assertRaises(HistorySyncProtocolError) as caught:
            list(sync.iter_sessions())
        self.assertIn("has_more", str(caught.exception))
        self.assertEqual(len(gateway.requests_for(SESSIONS_PATH)), 2)

        gateway.bad_pagination = "missing"
        gateway.reset_requests()
        with self.assertRaises(HistorySyncProtocolError) as caught:
            list(sync.iter_sessions())
        self.assertIn("has_more", str(caught.exception))
        self.assertEqual(len(gateway.requests_for(SESSIONS_PATH)), 1)

    def test_wrong_device_id_yields_empty_archive_and_resolve_avoids_the_pitfall(self):
        gateway = self.start_gateway()
        # Edge treats device_id as a filter: passing the Host-local edge-... key
        # to an Edge is not an HTTP error, it simply matches zero sessions.
        sync = self.make_sync(device_id="edge-deadbeef")
        report = sync.sync()
        self.assertTrue(report.ok)
        self.assertEqual(report.counts()["sessions"]["total"], 0)
        self.assertEqual(gateway.recorded_downloads(), [])
        history_requests = [item for item in gateway.requests
                            if item["path"].startswith("/api/v1/history/")]
        self.assertTrue(history_requests)
        self.assertTrue(all(item["query"].get("device_id") == "edge-deadbeef"
                            for item in history_requests))
        # A zero-session archive is still written; report.ok alone cannot detect
        # a wrong device mapping, which is why resolve_device_id matters.
        saved = json.loads((self.archive / "sync-report.json").read_text(encoding="utf-8"))
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["counts"]["sessions"]["total"], 0)

        # The mapping helper reads the Edge-facing id from the workspace snapshot.
        gateway.reset_requests()
        resolved = resolve_device_id(gateway.base_url, token=TOKEN, allow_insecure_http=True)
        self.assertEqual(resolved, DEVICE)
        repaired = self.make_sync(device_id=resolved)
        fixed = repaired.sync()
        self.assertTrue(fixed.ok, fixed.errors)
        self.assertEqual(fixed.counts()["sessions"]["total"], 3)
        self.assertEqual(fixed.counts()["segments"]["downloaded"], 6)


class DeviceDiscoveryTests(HistorySyncTestBase):
    def test_resolve_device_id_from_workspace(self):
        gateway = self.start_gateway()
        # Single device: no name needed.
        self.assertEqual(resolve_device_id(gateway.base_url, token=TOKEN,
                                           allow_insecure_http=True), DEVICE)
        gateway.workspace_devices = [
            {"device_id": DEVICE, "name": "E18"},
            {"device_id": "serial-other", "name": "E18-2"},
        ]
        with self.assertRaises(HistorySyncConfigError):
            resolve_device_id(gateway.base_url, token=TOKEN, allow_insecure_http=True)
        self.assertEqual(resolve_device_id(gateway.base_url, token=TOKEN,
                                           allow_insecure_http=True, name="E18"), DEVICE)
        self.assertEqual(resolve_device_id(gateway.base_url, token=TOKEN,
                                           allow_insecure_http=True, name="E18-2"), "serial-other")
        with self.assertRaises(HistorySyncConfigError):
            resolve_device_id(gateway.base_url, token=TOKEN, allow_insecure_http=True,
                              name="missing")
        # The resolved id is directly usable for history queries.
        gateway.workspace_devices = [{"device_id": DEVICE, "name": "E18"}]
        sync = self.make_sync(device_id=DEVICE)
        report = sync.sync()
        self.assertTrue(report.ok, report.errors)
        for request in gateway.requests_for(SESSIONS_PATH):
            self.assertEqual(request["query"].get("device_id"), DEVICE)

    def test_workspace_endpoint_still_requires_a_valid_token(self):
        gateway = self.start_gateway()
        gateway.workspace_devices = [{"device_id": DEVICE, "name": "E18"}]
        with self.assertRaises(HistorySyncHTTPError) as caught:
            resolve_device_id(gateway.base_url, token="wrong", allow_insecure_http=True)
        self.assertEqual(caught.exception.status, 403)


# ---------------------------------------------------------------------------
# Download interruption / resume
# ---------------------------------------------------------------------------


class DownloadResumeTests(HistorySyncTestBase):
    def test_interrupted_download_resumes_with_range_206(self):
        gateway = self.start_gateway(supports_range=True)
        target_name = f"{SID_A}-0000.mcap"
        gateway.cut_after = 3000
        gateway.interrupt[target_name] = 1
        sync = self.make_sync(retries=2)
        report = sync.sync()
        self.assertTrue(report.ok, report.errors)
        downloads = [item for item in gateway.recorded_downloads()
                     if item["path"] == RECORDING_PATH + target_name]
        self.assertEqual(len(downloads), 2)
        self.assertIsNone(downloads[0]["range"])
        self.assertEqual(downloads[1]["range"], "bytes=3000-")
        target = self.recordings_dir(SID_A) / target_name
        self.assertEqual(target.read_bytes(), gateway.payloads[target_name])
        self.assertFalse((self.recordings_dir(SID_A) / (target_name + ".part")).exists())
        session = next(item for item in report.sessions if item.session_id == SID_A)
        seg = next(item for item in session.segments if item.name == target_name)
        self.assertEqual(seg.status, "downloaded")
        self.assertEqual(seg.attempts, 2)
        self.assertEqual(seg.sha256, hashlib.sha256(gateway.payloads[target_name]).hexdigest())
        self.assertEqual(seg.size, 9000)

    def test_interrupted_download_restarts_safely_when_range_is_unsupported(self):
        gateway = self.start_gateway(supports_range=False)
        target_name = f"{SID_A}-0000.mcap"
        gateway.cut_after = 2500
        gateway.interrupt[target_name] = 1
        sync = self.make_sync(retries=2)
        report = sync.sync()
        self.assertTrue(report.ok, report.errors)
        downloads = [item for item in gateway.recorded_downloads()
                     if item["path"] == RECORDING_PATH + target_name]
        self.assertEqual(len(downloads), 2)
        self.assertIsNone(downloads[0]["range"])
        # The client tried to resume, but the server ignored Range and sent a full 200.
        self.assertEqual(downloads[1]["range"], "bytes=2500-")
        target = self.recordings_dir(SID_A) / target_name
        self.assertEqual(target.read_bytes(), gateway.payloads[target_name])
        self.assertFalse((self.recordings_dir(SID_A) / (target_name + ".part")).exists())
        session = next(item for item in report.sessions if item.session_id == SID_A)
        seg = next(item for item in session.segments if item.name == target_name)
        self.assertEqual(seg.attempts, 2)
        self.assertEqual(seg.size, 9000)

    def test_part_survives_a_failed_run_and_resumes_next_run(self):
        gateway = self.start_gateway(supports_range=True)
        target_name = f"{SID_A}-0000.mcap"
        gateway.cut_after = 3333
        gateway.interrupt[target_name] = 1
        sync = self.make_sync(retries=0)
        first = sync.sync()
        self.assertFalse(first.ok)
        self.assertEqual(first.counts()["segments"]["downloaded"], 5)
        self.assertEqual(first.counts()["segments"]["failed"], 1)
        target = self.recordings_dir(SID_A) / target_name
        part = self.recordings_dir(SID_A) / (target_name + ".part")
        self.assertFalse(target.exists())
        self.assertTrue(part.is_file())
        self.assertEqual(part.stat().st_size, 3333)
        failure = [entry for entry in first.errors if entry["scope"] == "segment"][0]
        self.assertEqual(failure["segment"], target_name)
        self.assertEqual(failure["attempts"], 1)
        self.assertIn(failure["type"], ("HistorySyncIncompleteError", "HistorySyncTransportError"))

        gateway.reset_requests()
        second = sync.sync()
        self.assertTrue(second.ok, second.errors)
        self.assertEqual(second.counts()["segments"]["downloaded"], 1)
        self.assertEqual(second.counts()["segments"]["skipped"], 5)
        downloads = [item for item in gateway.recorded_downloads()
                     if item["path"] == RECORDING_PATH + target_name]
        self.assertEqual(len(downloads), 1)
        self.assertEqual(downloads[0]["range"], "bytes=3333-")
        self.assertEqual(target.read_bytes(), gateway.payloads[target_name])
        self.assertFalse(part.exists())
        seg = next(item for item in second.sessions[0].segments if item.name == target_name)
        self.assertEqual(seg.status, "downloaded")
        self.assertEqual(seg.attempts, 1)

    def test_download_retries_exhausted_keeps_part_for_later(self):
        gateway = self.start_gateway(supports_range=True)
        target_name = f"{SID_B}-0000.mcap"
        gateway.cut_after = 1111
        gateway.interrupt[target_name] = 1
        sync = self.make_sync(retries=0)
        # Use the low-level call so the typed exception is visible.
        with self.assertRaises(HistorySyncTransportError) as caught:
            sync.download_segment(target_name, session_id=SID_B, expected_size=8000)
        self.assertTrue(caught.exception.retryable)
        part = self.recordings_dir(SID_B) / (target_name + ".part")
        self.assertTrue(part.exists())
        self.assertEqual(part.stat().st_size, 1111)
        self.assertFalse((self.recordings_dir(SID_B) / target_name).exists())
        # A later call on a healthy server picks up the remaining bytes.
        gateway.reset_requests()
        result = sync.download_segment(target_name, session_id=SID_B, expected_size=8000)
        self.assertEqual(result.status, "downloaded")
        self.assertEqual(result.size, 8000)
        self.assertEqual(result.attempts, 1)
        self.assertEqual((self.recordings_dir(SID_B) / target_name).read_bytes(),
                         gateway.payloads[target_name])
        self.assertFalse(part.exists())
        resumed = [item for item in gateway.recorded_downloads()
                   if item["path"] == RECORDING_PATH + target_name]
        self.assertEqual([item["range"] for item in resumed], ["bytes=1111-"])

    def test_download_existing_file_is_skipped_and_overwrite_forces_refetch(self):
        gateway = self.start_gateway()
        sync = self.make_sync()
        target_name = f"{SID_C}-0000.mcap"
        first = sync.download_segment(target_name, session_id=SID_C, expected_size=4000)
        self.assertEqual(first.status, "downloaded")
        self.assertEqual(first.attempts, 1)
        self.assertFalse(first.hash_verified)
        self.assertFalse(first.manifest_hash_verified)
        self.assertEqual(first.hash_source, "none")
        self.assertEqual(len(gateway.recorded_downloads()), 1)
        # Only a digest match authorises a skip: here the first call's locally
        # recorded SHA-256 is passed as the archive manifest baseline.
        second = sync.download_segment(target_name, session_id=SID_C, expected_size=4000,
                                       manifest_sha256=first.sha256)
        self.assertTrue(second.skipped)
        self.assertEqual(second.attempts, 0)
        self.assertEqual(len(gateway.recorded_downloads()), 1)
        self.assertEqual(second.sha256, hashlib.sha256(gateway.payloads[target_name]).hexdigest())
        self.assertFalse(second.hash_verified)
        self.assertTrue(second.manifest_hash_verified)
        self.assertEqual(second.hash_source, "manifest")
        third = sync.download_segment(target_name, session_id=SID_C, expected_size=4000,
                                      overwrite=True)
        self.assertEqual(third.status, "downloaded")
        self.assertEqual(len(gateway.recorded_downloads()), 2)
        self.assertEqual(third.sha256, hashlib.sha256(gateway.payloads[target_name]).hexdigest())
        self.assertFalse(any(path.name.endswith((".part", ".tmp"))
                             for path in self.archive.rglob("*")))

    def test_download_without_any_digest_is_never_skipped(self):
        gateway = self.start_gateway()
        sync = self.make_sync()
        target_name = f"{SID_C}-0000.mcap"
        first = sync.download_segment(target_name, session_id=SID_C, expected_size=4000)
        self.assertEqual(first.status, "downloaded")

        # Size alone is not a digest anchor: an existing file must be
        # re-downloaded instead of being reported as a verified skip.
        second = sync.download_segment(target_name, session_id=SID_C, expected_size=4000)
        self.assertEqual(second.status, "downloaded")
        self.assertEqual(second.attempts, 1)
        self.assertEqual(len(gateway.recorded_downloads()), 2)

        # A caller-supplied server digest authorises a skip when it still matches.
        third = sync.download_segment(target_name, session_id=SID_C, expected_size=4000,
                                      expected_hashes={"sha256": first.sha256})
        self.assertTrue(third.skipped)
        self.assertTrue(third.hash_verified)
        self.assertEqual(third.hash_source, "server")
        self.assertEqual(len(gateway.recorded_downloads()), 2)

        # Same-length tampering invalidates the digest match and is repaired.
        target = self.recordings_dir(SID_C) / target_name
        data = bytearray(target.read_bytes())
        data[20] ^= 0x5A
        target.write_bytes(bytes(data))
        fourth = sync.download_segment(target_name, session_id=SID_C, expected_size=4000,
                                       expected_hashes={"sha256": first.sha256})
        self.assertEqual(fourth.status, "downloaded")
        self.assertTrue(fourth.hash_verified)
        self.assertEqual(fourth.hash_source, "server")
        self.assertEqual(len(gateway.recorded_downloads()), 3)
        self.assertEqual(target.read_bytes(), gateway.payloads[target_name])


# ---------------------------------------------------------------------------
# Token hygiene
# ---------------------------------------------------------------------------


class TokenHygieneTests(HistorySyncTestBase):
    def test_token_never_appears_in_logs_errors_reports_or_manifests(self):
        gateway = self.start_gateway()
        # One retryable failure exercises the retry log path.
        gateway.script(SESSIONS_PATH, (409, "稍后重试"))
        sync = self.make_sync(retries=1)
        with self.assertLogs("smartcar_debug.history_sync", level="DEBUG") as captured:
            report = sync.sync()
        self.assertTrue(report.ok, report.errors)
        logs = "\n".join(captured.output)
        self.assertNotIn(TOKEN, logs)
        self.assertNotIn("Bearer ", logs)
        self.assertNotIn(TOKEN, json.dumps(report.to_dict(), ensure_ascii=False))
        files = [self.archive / "sync-report.json"]
        files += list(self.archive.rglob("manifest.json"))
        files += list(self.archive.rglob("session.json"))
        files += list(self.archive.rglob("segments.json"))
        for path in files:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(TOKEN, text, path)
            self.assertNotIn("Authorization", text, path)
        self.assertNotIn(TOKEN, repr(sync))

        # Error details echoed by a misbehaving server are redacted too.
        gateway.echo_auth = True
        gateway.reset_requests()
        wrong = "wrong-" + TOKEN
        bad_sync = self.make_sync(token=wrong, retries=0)
        with self.assertLogs("smartcar_debug.history_sync", level="DEBUG") as captured:
            with self.assertRaises(HistorySyncHTTPError) as caught:
                bad_sync.sync()
        self.assertNotIn(wrong, str(caught.exception))
        self.assertNotIn(wrong, "\n".join(captured.output))
        self.assertNotIn(TOKEN, "\n".join(captured.output))


# ---------------------------------------------------------------------------
# TLS: local CA, certificate verification, no bypass
# ---------------------------------------------------------------------------


def _find_openssl() -> str | None:
    found = shutil.which("openssl")
    if found:
        return found
    candidates = [
        Path(r"C:\Program Files\Git\usr\bin\openssl.exe"),
        Path(r"C:\Program Files\Git\mingw64\bin\openssl.exe"),
        Path(r"C:\Program Files\OpenSSL-Win64\bin\openssl.exe"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def _run_openssl(openssl: str, directory: Path, args: list[str]) -> None:
    result = subprocess.run([openssl, *args], cwd=str(directory), capture_output=True,
                            text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError(f"openssl {' '.join(args[:2])} failed: {result.stderr.strip()[:500]}")


def _generate_ca(openssl: str, directory: Path, common_name: str) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    config = directory / "ca.cnf"
    config.write_text(
        "[req]\n"
        "distinguished_name = dn\n"
        "x509_extensions = v3_ca\n"
        "prompt = no\n"
        "[dn]\n"
        f"CN = {common_name}\n"
        "[v3_ca]\n"
        "basicConstraints = critical,CA:TRUE\n"
        "keyUsage = critical,keyCertSign,cRLSign\n",
        encoding="ascii",
    )
    _run_openssl(openssl, directory, [
        "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
        "-keyout", "ca.key", "-out", "ca.crt", "-config", "ca.cnf",
    ])
    return directory / "ca.crt", directory / "ca.key"


def _generate_server_cert(openssl: str, directory: Path, ca_cert: Path, ca_key: Path,
                          san: str = "IP:127.0.0.1,DNS:localhost") -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    config = directory / "server.cnf"
    config.write_text(
        "[req]\ndistinguished_name = dn\nprompt = no\n[dn]\nCN = 127.0.0.1\n",
        encoding="ascii",
    )
    extensions = directory / "server.ext"
    extensions.write_text(
        "basicConstraints = CA:FALSE\n"
        "keyUsage = digitalSignature,keyEncipherment\n"
        "extendedKeyUsage = serverAuth\n"
        f"subjectAltName = {san}\n",
        encoding="ascii",
    )
    _run_openssl(openssl, directory, [
        "req", "-newkey", "rsa:2048", "-nodes", "-keyout", "server.key",
        "-out", "server.csr", "-config", "server.cnf",
    ])
    _run_openssl(openssl, directory, [
        "x509", "-req", "-in", "server.csr", "-CA", str(ca_cert), "-CAkey", str(ca_key),
        "-CAcreateserial", "-out", "server.crt", "-days", "2", "-extfile", "server.ext",
    ])
    return directory / "server.crt", directory / "server.key"


class TlsVerificationTests(HistorySyncTestBase):
    @classmethod
    def setUpClass(cls):
        cls.openssl = _find_openssl()
        if not cls.openssl:
            raise unittest.SkipTest("openssl not found; local TLS generation skipped")
        cls.tls_temp = tempfile.TemporaryDirectory(prefix="smartcar-history-sync-tls-")
        cls.tls_dir = Path(cls.tls_temp.name)
        try:
            cls.ca_cert, cls.ca_key = _generate_ca(cls.openssl, cls.tls_dir / "ca", "HistorySync Test CA")
            cls.server_cert, cls.server_key = _generate_server_cert(
                cls.openssl, cls.tls_dir / "server", cls.ca_cert, cls.ca_key)
            cls.wrong_ca_cert, _ = _generate_ca(cls.openssl, cls.tls_dir / "wrong", "Wrong Test CA")
        except Exception as exc:  # pragma: no cover - environment dependent
            cls.tls_temp.cleanup()
            raise unittest.SkipTest(f"could not generate local TLS fixture: {exc}")

    @classmethod
    def tearDownClass(cls):
        cls.tls_temp.cleanup()

    def test_tls_ca_must_be_trusted(self):
        gateway = self.start_gateway(tls_cert=str(self.server_cert), tls_key=str(self.server_key))
        self.assertTrue(gateway.base_url.startswith("https://127.0.0.1:"))

        # Trusted private CA: HTTPS works end-to-end.
        sync = self.make_sync(ca_file=str(self.ca_cert))
        report = sync.sync()
        self.assertTrue(report.ok, report.errors)
        self.assertEqual(report.counts()["segments"]["downloaded"], 6)

        # No CA supplied -> system trust store rejects our test CA; request never reaches HTTP.
        gateway.reset_requests()
        untrusted = self.make_sync(ca_file=None)
        with self.assertRaises(HistorySyncTransportError) as caught:
            list(untrusted.iter_sessions())
        self.assertIn("TLS", str(caught.exception))
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(caught.exception.attempts, 1)
        self.assertEqual(gateway.requests, [])

        # Wrong CA is rejected just the same; there is no insecure fallback.
        wrong = self.make_sync(ca_file=str(self.wrong_ca_cert))
        with self.assertRaises(HistorySyncTransportError) as caught:
            list(wrong.iter_sessions())
        self.assertIn("TLS", str(caught.exception))
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(gateway.requests, [])
        # Re-running with the correct CA still works after the failed attempts.
        gateway.reset_requests()
        again = sync.sync()
        self.assertTrue(again.ok, again.errors)
        self.assertEqual(again.counts()["segments"]["skipped"], 6)

    def test_hostname_mismatch_is_rejected(self):
        # A certificate that only names another host must not validate for 127.0.0.1.
        other_cert, other_key = _generate_server_cert(
            self.openssl, self.tls_dir / "other", self.ca_cert, self.ca_key,
            san="DNS:only-other.invalid")
        gateway = self.start_gateway(tls_cert=str(other_cert), tls_key=str(other_key))
        sync = self.make_sync(ca_file=str(self.ca_cert))
        with self.assertRaises(HistorySyncTransportError) as caught:
            list(sync.iter_sessions())
        self.assertIn("TLS", str(caught.exception))
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(gateway.requests, [])


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


REAL_EDGE_ID = "edge-sync-test"
REAL_DEVICE = REAL_EDGE_ID + "-mcu"
REAL_SESSION = "0123456789abcdef0123456789abcdef"


class RealEdgeAppContractTests(HistorySyncTestBase):
    """End-to-end smoke against the real Edge FastAPI app over loopback TLS.

    A temporary Edge app is started in demo mode (no serial port) with seeded
    synthetic MCAP history.  This validates the contract the mock cannot prove:
    FastAPI query parsing, auth middleware, the real streaming download (no
    Content-Length / no Range) and the real History sample/event JSON.
    """

    @classmethod
    def setUpClass(cls):
        openssl = _find_openssl()
        if not openssl:
            raise unittest.SkipTest("openssl not found; real Edge app TLS smoke skipped")
        try:
            import uvicorn
            from smartcar_debug.app import create_app
            from smartcar_debug.history import History
            from smartcar_debug.recording import Segment
            from smartcar_debug.settings import Settings
            from smartcar_debug.store import Store
        except ImportError as exc:  # pragma: no cover - environment dependent
            raise unittest.SkipTest(f"real Edge app dependencies unavailable: {exc}")
        cls._real_app = None
        cls._server = None
        cls._thread = None
        cls._temp = tempfile.TemporaryDirectory(prefix="smartcar-history-sync-real-")
        try:
            cls._setup_real_edge(openssl, uvicorn, create_app, History, Segment,
                                 Settings, Store)
        except BaseException:
            cls._teardown_real_edge()
            raise

    @classmethod
    def _setup_real_edge(cls, openssl, uvicorn, create_app, History, Segment,
                         Settings, Store):
        root = Path(cls._temp.name)
        data_dir = root / "edge-data"
        recordings = data_dir / "recordings"
        recordings.mkdir(parents=True)

        store = Store(data_dir)
        history = History(store, recordings)
        try:
            variable = SimpleNamespace(
                key="v1", name="speed", file="app/main.c", unit="m/s", scope="",
                line=10, address=0x20000000, size=4, encoding="float",
                type_name="float", section=".data", writable=True, readable=True)
            meta = {name: getattr(variable, name) for name in (
                "key", "name", "file", "line", "unit", "type_name", "encoding",
                "size", "address", "scope", "section", "writable", "readable")}
            fields = {variable.key: variable}
            history.start_session(
                REAL_SESSION, device_id=REAL_DEVICE, build_id=BUILD,
                index_digest="idx-" + BUILD, started_at=T0, folder=recordings,
                origin="manual", variables=[meta], device_name="E18")
            total_samples = 0
            for ordinal in range(2):
                path = recordings / f"{REAL_SESSION}-{ordinal:04d}.mcap.incomplete"
                info = dict(
                    device=REAL_DEVICE, session_id="mcu-session", build_id=BUILD,
                    index="idx-" + BUILD, epoch="MCU monotonic time in nanoseconds",
                    recording_session_id=REAL_SESSION, started_at_ms=T0,
                    segment_started_at_ms=T0)
                segment = Segment(path, fields, info)
                points = [(ordinal * 10 + item + 1, (ordinal * 10 + item + 1) * 1000,
                           float(ordinal + item) * 0.5 + 1.0) for item in range(3)]
                for seq, micros, value in points:
                    segment.sample("v1", seq, micros, value, 1)
                final = segment.close(True)
                first_us = min(point[1] for point in points)
                last_us = max(point[1] for point in points)
                size = final.stat().st_size
                history.register_segment(
                    REAL_SESSION, ordinal, final.name, started_at=T0 + ordinal * 1000,
                    started_us=first_us, size_bytes=size, samples=len(points))
                history.finish_segment(
                    REAL_SESSION, ordinal, size_bytes=size, samples=len(points),
                    ended_us=last_us, complete=True, close_reason="stopped")
                total_samples += len(points)
            history.finish_session(REAL_SESSION, reason="用户停止", samples=total_samples)
        finally:
            history.close()
            store.db.close()
        cls._expected_payloads = {
            path.name: path.read_bytes() for path in sorted(recordings.glob("*.mcap"))
        }
        assert len(cls._expected_payloads) == 2
        cls._recordings_dir = recordings

        certs = root / "tls"
        ca_cert, ca_key = _generate_ca(openssl, certs / "ca", "HistorySync Real Edge CA")
        server_cert, server_key = _generate_server_cert(
            openssl, certs / "server", ca_cert, ca_key)
        cls.ca_cert = ca_cert
        port = _free_port()
        cls.base_url = f"https://127.0.0.1:{port}"
        settings = Settings(
            mode="edge", listen="127.0.0.1", port=port, data_dir=data_dir,
            name="edge-sync-test", edge_id=REAL_EDGE_ID, demo=True,
            pairing={"pc": hashlib.sha256(TOKEN.encode("utf-8")).hexdigest()})
        previous_logs = os.environ.get("SMARTCAR_LOGS")
        os.environ["SMARTCAR_LOGS"] = "0"
        try:
            app = create_app(settings)
        finally:
            if previous_logs is None:
                os.environ.pop("SMARTCAR_LOGS", None)
            else:
                os.environ["SMARTCAR_LOGS"] = previous_logs
        config = uvicorn.Config(
            app, host="127.0.0.1", port=port, ssl_certfile=str(server_cert),
            ssl_keyfile=str(server_key), log_level="warning", access_log=False,
            lifespan="on")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, name="history-sync-real-edge",
                                  daemon=True)
        thread.start()
        cls._server, cls._thread = server, thread
        deadline = time.time() + 25
        while time.time() < deadline:
            if getattr(server, "started", False):
                break
            if not thread.is_alive():
                raise RuntimeError("uvicorn thread exited before startup")
            time.sleep(0.05)
        else:
            raise RuntimeError("real Edge app did not start within 25s")

        context = ssl.create_default_context(cafile=str(ca_cert))
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                request = urllib.request.Request(
                    cls.base_url + "/api/v1/health",
                    headers={"Authorization": f"Bearer {TOKEN}"})
                with urllib.request.urlopen(request, context=context, timeout=1.5) as response:
                    health = json.loads(response.read().decode("utf-8"))
                if health.get("mode") == "edge":
                    break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("real Edge app health endpoint never became ready")

    @classmethod
    def _teardown_real_edge(cls):
        server = getattr(cls, "_server", None)
        thread = getattr(cls, "_thread", None)
        if server is not None:
            server.should_exit = True
            if thread is not None:
                thread.join(timeout=10)
        cls._server = None
        cls._thread = None
        temp = getattr(cls, "_temp", None)
        if temp is not None:
            try:
                temp.cleanup()
            except OSError:
                pass
            cls._temp = None

    @classmethod
    def tearDownClass(cls):
        cls._teardown_real_edge()

    def test_sync_real_edge_app_over_tls(self):
        resolved = resolve_device_id(self.base_url, ca_file=str(self.ca_cert), token=TOKEN)
        self.assertEqual(resolved, REAL_DEVICE)
        sync = HistorySync(
            self.base_url, token=TOKEN, device_id=resolved, destination=self.archive,
            ca_file=str(self.ca_cert), retries=1, backoff=0.0, include_samples=True)
        report = sync.sync()
        self.assertTrue(report.ok, report.errors)
        counts = report.counts()
        self.assertEqual(counts["sessions"], {"total": 1, "complete": 1,
                                              "partial": 0, "failed": 0})
        self.assertEqual(counts["segments"]["downloaded"], 2)
        self.assertEqual(counts["segments"]["failed"], 0)
        self.assertEqual(counts["samples"]["sessions_archived"], 1)
        self.assertEqual(counts["samples"]["items"], 6)
        self.assertEqual(counts["events"]["sessions_archived"], 1)
        self.assertGreaterEqual(counts["events"]["items"], 2)
        self.assertEqual(report.integrity, {
            "segments": 2, "server_hash_verified": 0, "manifest_hash_verified": 0,
            "unverified_segments": 2, "skipped_without_digest": 0, "failed_segments": 0,
            "all_server_hash_verified": False, "all_digest_verified": False,
        })
        session_dir = self.archive / REAL_DEVICE / "sessions" / REAL_SESSION
        for name, payload in self._expected_payloads.items():
            archived = session_dir / "recordings" / name
            self.assertEqual(archived.read_bytes(), payload)
            self.assertTrue(archived.is_file())
        manifest = json.loads((session_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(manifest["complete"])
        self.assertEqual(len(manifest["segments"]), 2)
        for entry in manifest["segments"]:
            payload = self._expected_payloads[entry["name"]]
            self.assertEqual(entry["sha256"], hashlib.sha256(payload).hexdigest())
            # The current Edge routes expose no hash: the client records its own.
            self.assertFalse(entry["hash_verified"])
            self.assertEqual(entry["hash_source"], "none")
        self.assertEqual(manifest["integrity"], {
            "segments": 2, "server_hash_verified": 0, "manifest_hash_verified": 0,
            "unverified_segments": 2, "all_server_hash_verified": False,
            "all_digest_verified": False,
        })
        samples = read_jsonl(session_dir / "samples.jsonl")
        self.assertEqual(len(samples), 6)
        self.assertEqual({item["session_id"] for item in samples}, {REAL_SESSION})
        self.assertEqual({item["device_id"] for item in samples}, {REAL_DEVICE})

        # Second run is incremental against the real app (and Edge's read-only
        # history routes leave the recorded files untouched).
        before = {name: (session_dir / "recordings" / name).stat().st_mtime_ns
                  for name in self._expected_payloads}
        second = sync.sync()
        self.assertTrue(second.ok, second.errors)
        self.assertEqual(second.counts()["segments"]["downloaded"], 0)
        self.assertEqual(second.counts()["segments"]["skipped"], 2)
        self.assertEqual(second.counts()["events"]["sessions_skipped"], 1)
        self.assertEqual(second.counts()["samples"]["sessions_skipped"], 1)
        self.assertEqual(second.integrity, {
            "segments": 2, "server_hash_verified": 0, "manifest_hash_verified": 2,
            "unverified_segments": 0, "skipped_without_digest": 0, "failed_segments": 0,
            "all_server_hash_verified": False, "all_digest_verified": True,
        })
        for name, mtime in before.items():
            self.assertEqual((session_dir / "recordings" / name).stat().st_mtime_ns, mtime)

        # Same-length corruption of a downloaded segment is detected against
        # the manifest SHA-256 even though this Edge supplies no digest for the
        # segment listing or the download response.  The segment is restored
        # in full; the other segment is still skipped via its baseline.
        tampered_name = sorted(self._expected_payloads)[0]
        tampered_path = session_dir / "recordings" / tampered_name
        corrupted = bytearray(tampered_path.read_bytes())
        corrupted[len(corrupted) // 2] ^= 0x01
        tampered_path.write_bytes(bytes(corrupted))
        self.assertNotEqual(tampered_path.read_bytes(), self._expected_payloads[tampered_name])

        third = sync.sync()
        self.assertTrue(third.ok, third.errors)
        self.assertEqual(third.counts()["segments"]["downloaded"], 1)
        self.assertEqual(third.counts()["segments"]["skipped"], 1)
        self.assertEqual(tampered_path.read_bytes(), self._expected_payloads[tampered_name])
        restored_session = third.sessions[0]
        restored = {seg.name: seg for seg in restored_session.segments}
        self.assertEqual(restored[tampered_name].status, "downloaded")
        self.assertFalse(restored[tampered_name].hash_verified)
        self.assertTrue(restored[tampered_name].manifest_hash_verified)
        self.assertEqual(restored[tampered_name].hash_source, "manifest")
        self.assertEqual(restored_session.samples["status"], "skipped")
        self.assertEqual(restored_session.events["status"], "skipped")
        self.assertEqual(third.integrity["manifest_hash_verified"], 2)
        self.assertEqual(third.integrity["skipped_without_digest"], 0)
        self.assertTrue(third.integrity["all_digest_verified"])
        self.assertFalse(third.integrity["all_server_hash_verified"])

        # TLS verification is enforced against the real TLS listener too.
        untrusted = HistorySync(
            self.base_url, token=TOKEN, device_id=resolved,
            destination=self.archive / "untrusted", retries=0)
        with self.assertRaises(HistorySyncTransportError) as caught:
            list(untrusted.iter_sessions())
        self.assertIn("TLS", str(caught.exception))
        self.assertFalse((self.archive / "untrusted").exists())

    def test_real_edge_auth_does_not_accept_host_key_mapping(self):
        # Sending a Host-style edge-... key directly to Edge is a filter miss,
        # not an error; callers must resolve the Edge-facing id first.
        sync = HistorySync(
            self.base_url, token=TOKEN, device_id="edge-deadbeef",
            destination=self.archive / "wrong-device", ca_file=str(self.ca_cert),
            retries=0, include_samples=False, include_events=False)
        report = sync.sync()
        self.assertTrue(report.ok)
        self.assertEqual(report.counts()["sessions"]["total"], 0)
        self.assertFalse((self.archive / "wrong-device" / "edge-deadbeef").exists())


if __name__ == "__main__":
    unittest.main()
