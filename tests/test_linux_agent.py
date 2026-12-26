"""Exercise the same native C Agent over Linux IPC and a pseudo-serial link.

SMARTCAR_TEST_DEMO and SMARTCAR_TEST_RUNNER can select a cross-built binary
and e.g. qemu-loongarch64. No test connects to a physical device.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import secrets
import select
import ssl
from pathlib import Path
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.agent_transport import Rejected
from smartcar_debug.app import create_app
from smartcar_debug.local_device import (
    CATALOG, ENTRY, LOGICAL_ARCH, LocalSocketTransport, catalog_index, read_catalog,
)
from smartcar_debug.preflight import check_settings
from smartcar_debug.serial_device import SerialTransport, resolve_port
from smartcar_debug.settings import Settings
from smartcar_debug.target import SerialTarget


def row(slot=1, kind=3, flags=0, name=b"ticks", file=b"demo.c"):
    return ENTRY.pack(slot, kind, flags, len(name), len(file), 37) + name + file


async def parse(*entries, magic=b"SCL1"):
    reader = asyncio.StreamReader()
    reader.feed_data(CATALOG.pack(magic, len(entries)) + b"".join(entries))
    reader.feed_eof()
    return await read_catalog(reader)


class CatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_registered_slots_are_stable_typed_and_collision_free(self):
        one = row()
        two = row(65535, 7, 1, b"pid.gain")
        fields = await parse(two, one)
        index = catalog_index(fields, "a" * 32, "little")
        self.assertEqual(index, catalog_index(await parse(one, two), "a" * 32, "little"))
        self.assertEqual(index["arch"], LOGICAL_ARCH)
        self.assertEqual(fields[0].address, 4)
        self.assertFalse(fields[0].writable)
        self.assertEqual(fields[1].address, 65535 * 4)
        self.assertEqual((fields[1].encoding, fields[1].size, fields[1].writable), ("float", 4, True))
        self.assertEqual(fields[1].key, (await parse(two))[0].key)
        self.assertNotEqual(index["digest"], catalog_index(fields, "b" * 32, "little")["digest"])

    async def test_reject_corrupt_duplicate_and_untrusted_catalogs(self):
        for entries in ((row(0),), (row(kind=9),), (row(flags=3),), (row(), row(1, name=b"other")),
                        (row(), row(2)), (row(file=b"../a.c"),), (row(file=b"D:\\main.c"),),
                        (row(name=b"a\nb"),), (row(name=b"\xff"),), (row(name=b""),),
                        (row(name=b"x" * 128),), (row(),) * 257):
            with self.subTest(first=entries[0][:20]), self.assertRaises(ValueError):
                await parse(*entries)
        with self.assertRaises(ValueError):
            await parse(row(), magic=b"BAD!")
        with self.assertRaises(asyncio.IncompleteReadError):
            await parse(row()[:-1])
        with self.assertRaises(ValueError):
            catalog_index([], None, "little")

    async def test_registered_access_checks_entire_row(self):
        fields = await parse(row())
        session = LocalSocketTransport("/unused")
        field, = fields
        session.fields = {field.key: field}
        session.validate_variable(field)
        with self.assertRaises(ValueError):
            session.validate_variable(field, write=True)
        for changed in (replace(field, address=8), replace(field, writable=True), replace(field, size=4)):
            with self.assertRaises(ValueError):
                session.validate_variable(changed)


LINUX = sys.platform.startswith("linux")
CAN_BUILD = bool(os.environ.get("SMARTCAR_TEST_DEMO") or (shutil.which("make") and shutil.which("cc")))


@unittest.skipUnless(LINUX and shutil.which("make") and shutil.which("cc"), "requires the Linux demo toolchain")
class LinuxDemoLaunchTests(unittest.TestCase):
    def test_demo_uses_the_interpreter_in_a_path_with_spaces(self):
        with tempfile.TemporaryDirectory() as td:
            # Alias the entire environment so pyvenv.cfg and its site-packages
            # stay visible, including when the real executable is a symlink.
            base = Path(sys.executable).absolute()
            alias = Path(td) / "调试 工具 $demo's"
            alias.symlink_to(base.parent.parent, target_is_directory=True)
            python = alias / base.parent.name / base.name
            entry = ROOT / "examples/linux/run_demo.py"
            env = dict(os.environ, PYTHONPATH=str(ROOT / "gateway"), PYTHONUTF8="1")
            child = subprocess.Popen([str(python), str(entry), "--port", "0"], cwd=td,
                                     env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                self.assertTrue(select.select([child.stdout], [], [], 30)[0], "demo startup timed out")
                first_line = child.stdout.readline()
                self.assertRegex(first_line, r"http://127\.0\.0\.1:\d+/", first_line)
            finally:
                if child.poll() is None:
                    child.terminate()
                try:
                    output, _ = child.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.communicate()
                    raise
            self.assertEqual(child.returncode, 0, output)
            self.assertNotIn("Traceback", output)


@unittest.skipUnless(LINUX and CAN_BUILD, "requires Linux and a native or emulated C example")
class LinuxIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        out = tempfile.TemporaryDirectory()
        cls.addClassCleanup(out.cleanup)
        binary = os.environ.get("SMARTCAR_TEST_DEMO")
        if not binary:
            subprocess.run(["make", "-s", "-C", str(ROOT / "examples/linux"), "OUT=" + out.name],
                           check=True, timeout=90)
            binary = str(Path(out.name) / "smartcar-demo")
        runner = os.environ.get("SMARTCAR_TEST_RUNNER")
        cls.command = ([runner] if runner else []) + [str(Path(binary).resolve())]

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.path = self.folder / "control.sock"

    @contextmanager
    def running(self):
        process = subprocess.Popen([*self.command, self.path], stdout=subprocess.DEVNULL)
        try:
            def ready():
                try:
                    return (self.path.is_socket() and self.path.stat().st_mode & 0o777 == 0o600)
                except FileNotFoundError:
                    return False  # Abandoned socket being replaced.
            self.wait_for(lambda: ready() or process.poll() is not None)
            self.assertIsNone(process.poll())
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)

    def wait_for(self, fn, timeout=6):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = fn()
            if value:
                return value
            time.sleep(0.025)
        self.fail("Linux Agent did not reach the expected state in time")

    def settings(self, **kwargs):
        return Settings(mode="edge", local_socket=str(self.path), data_dir=self.folder / "data",
                        edge_id="test-vehicle", name="Linux 车辆", **kwargs)

    @contextmanager
    def paired_edge(self):
        """A second gateway process, private trust root, UDP and no persistent state."""
        cert, key = self.folder / "test.crt", self.folder / "test.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", str(key), "-out", str(cert)], capture_output=True, check=True, timeout=20)
        token = secrets.token_hex(24)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            endpoint = f"https://127.0.0.1:{port}"
            cfg = self.folder / "edge.toml"
            cfg.write_text(
                f'mode="edge"\nedge_id="car-test"\nport={port}\nname="同机测试"\n'
                f'local_socket="{self.path}"\ndata_dir="{self.folder / "data"}"\n'
                f'tls_cert="{cert}"\ntls_key="{key}"\ntrigger_enabled=true\n'
                f'[pairing]\ntest="{sha256(token.encode()).hexdigest()}"\n', encoding="utf-8")
            worker = (
                "import socket,sys,uvicorn; "
                "from smartcar_debug.app import create_app; "
                "from smartcar_debug.settings import Settings; "
                "s=Settings.load(sys.argv[1]); "
                "c=uvicorn.Config(create_app(s),ssl_certfile=s.tls_cert,ssl_keyfile=s.tls_key,"
                "log_level='error',proxy_headers=False); "
                "uvicorn.Server(c).run(sockets=[socket.socket(fileno=int(sys.argv[2]))])"
            )
            process = subprocess.Popen([sys.executable, "-B", "-c", worker, cfg, str(sock.fileno())],
                                       pass_fds=(sock.fileno(),), cwd=self.folder,
                                       env=dict(os.environ, PYTHONPATH=str(ROOT / "gateway")))
        try:
            with httpx.Client(base_url=endpoint + "/api/v1/", timeout=2, trust_env=False,
                              verify=ssl.create_default_context(cafile=str(cert)),
                              headers={"Authorization": "Bearer " + token}) as remote:
                def online():
                    self.assertIsNone(process.poll(), "isolated Edge terminated early")
                    try:
                        health = remote.get("health").json()
                        return health["paired"] and health["managed"]["state"] == "online"
                    except httpx.HTTPError:
                        return False
                self.wait_for(online, timeout=12)
                yield remote, endpoint, token, cert
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    @unittest.skipUnless(shutil.which("openssl"), "openssl required for the ephemeral HTTPS gateway")
    def test_paired_host_receives_registered_values_but_cannot_trigger_or_rebind(self):
        with self.running(), self.paired_edge() as (edge, endpoint, token, cert):
            host = create_app(Settings(data_dir=self.folder / "host", remote_ca=str(cert)))
            with TestClient(host) as http:
                join = http.post("/api/v1/edges", json={"endpoint": endpoint, "token": token})
                self.assertEqual(join.status_code, 200, join.text)
                workspace = lambda: http.get("/api/v1/workspace").json()
                current = workspace()
                unit, = current["devices"]
                self.assertEqual(unit["transport"], "remote")
                self.assertEqual(unit["source_transport"], "local_socket")
                self.assertEqual(unit["device_id"], current["selected"])
                index = http.get("/api/v1/indexes/" + unit["active_index"]).json()
                self.assertEqual(index["arch"], LOGICAL_ARCH)
                gain = next(v for v in index["variables"] if v["name"] == "gain")
                target = {"device_id": unit["device_id"], "session_id": unit["session_id"]}
                edge_unit, = edge.get("devices").json()
                self.assertEqual(edge_unit["active_index"], unit["active_index"])

                def change(action, **body):
                    snap = workspace()
                    options = dict(base_revision=snap["revision"], edge_revision=snap["devices"][0]["edge_revision"],
                                   client_id="paired-host", request_id=uuid4().hex, action=action, **target)
                    return http.post("/api/v1/workspace", json=options | body)

                self.assertEqual(change("watch_temporary", period=10, key=gain["key"]).status_code, 200)

                def latest():
                    values = http.get("/api/v1/latest").json()[unit["device_id"]]["values"]
                    return values.get(gain["key"])

                self.wait_for(lambda: latest() == 1.25)
                control = change("control")
                self.assertEqual(control.status_code, 200, control.text)
                response = change("write", control_id=control.json()["control_id"], key=gain["key"],
                                  index=index["digest"], value=2.5)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["state"], "verified")
                self.assertEqual(change("release", control_id=control.json()["control_id"]).status_code, 200)
                self.wait_for(lambda: latest() == 2.5)
                self.assertEqual(change("bind", index=index["digest"]).status_code, 422)
                upload = http.post("/api/v1/indexes/edge/import", params=target, json=index)
                self.assertEqual(upload.status_code, 409)
                self.assertEqual(change("scheme_create", name="过期", edge_revision=-1).status_code, 409)
                self.assertEqual(change("watch_temporary", key=gain["key"], period=50,
                                        session_id="stale").status_code, 409)
                self.assertFalse(http.get("/api/v1/triggers").json()["enabled"])
                self.assertEqual(http.post("/api/v1/triggers/arm", json=dict(target, action_id=1)).status_code, 409)
                edge_target = dict(target, device_id=edge_unit["device_id"], action_id=1)
                self.assertEqual(edge.post("triggers/arm", json=edge_target).status_code, 403)
                self.assertEqual(edge.get("devices").json()[0]["active_index"], index["digest"])

    def test_socket_ownership_and_stale_socket_recovery(self):
        self.path.write_text("keep")
        self.assertFalse(check_settings(Settings(mode="edge", data_dir=self.folder,
                                                  serial_port=str(self.path)))["ok"])
        failed = subprocess.run([*self.command, self.path], capture_output=True, timeout=5)
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(self.path.read_text(), "keep")
        self.path.unlink()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
            stale.bind(str(self.path))
        with self.running():
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
            competing = subprocess.run([*self.command, self.path], capture_output=True, timeout=5)
            self.assertNotEqual(competing.returncode, 0)
            self.assertTrue(self.path.is_socket())
            self.assertTrue(check_settings(self.settings())["ok"])
            self.path.chmod(0o660)
            self.assertFalse(check_settings(self.settings())["ok"])
        self.assertFalse(self.path.exists())
        self.folder.chmod(0o755)
        denied = subprocess.run([*self.command, self.path], capture_output=True, timeout=5)
        self.assertNotEqual(denied.returncode, 0)

    def test_managed_auto_index_watch_verified_write_and_trigger(self):
        app = create_app(self.settings(trigger_enabled=True, trigger_actions={"1": "发车", "2": "拒绝示例"}))
        with self.running(), TestClient(app) as http:
            self.wait_for(lambda: http.get("/api/v1/health").json()["managed"]["state"] == "online")
            workspace = lambda: http.get("/api/v1/workspace").json()
            current = workspace()
            unit, = current["devices"]
            self.assertEqual(unit["source_transport"], "local_socket")
            self.assertEqual(unit["transport"], "local_socket")
            self.assertEqual(unit["name"], "Linux 车辆")
            self.assertFalse(unit["param_flash"])
            self.assertEqual(http.post("/api/v1/connect", json={"port": "bogus"}).status_code, 403)
            index = http.get("/api/v1/indexes/" + unit["active_index"]).json()
            self.assertEqual(index["arch"], LOGICAL_ARCH)
            fields = {v["name"]: v["key"] for v in index["variables"]}
            self.assertEqual(set(fields), {"ticks", "gain", "trim", "starts"})
            target = {"device_id": unit["device_id"], "session_id": unit["session_id"]}

            def change(action, **body):
                req = dict(target, action=action, client_id="linux-test", base_revision=workspace()["revision"],
                           request_id=uuid4().hex, **body)
                return http.post("/api/v1/workspace", json=req)

            def read(name):
                latest = http.get("/api/v1/latest").json()
                return latest[unit["device_id"]]["values"].get(fields[name])

            previous_revision = workspace()["revision"]
            self.assertEqual(change("bind", index=unit["active_index"]).status_code, 422)
            self.assertEqual(workspace()["revision"], previous_revision)
            for key in fields.values():
                r = change("watch_temporary", period=10, key=key)
                self.assertEqual(r.status_code, 200, r.text)
            # The first subscription can deliver ticks before the other three
            # commands reach the agent. Wait for a complete set, including zeroes.
            def received_all():
                values = http.get("/api/v1/latest").json()[unit["device_id"]]["values"]
                return all(key in values for key in fields.values())

            self.wait_for(received_all)
            self.assertGreater(read("ticks"), 0)
            self.assertEqual(read("gain"), 1.25)
            control = change("control").json()["control_id"]
            self.assertFalse(http.get("/api/v1/triggers").json()["enabled"])
            for name, value in (("gain", 2.5), ("trim", -124)):
                r = change("write", control_id=control, index=unit["active_index"], key=fields[name], value=value)
                self.assertEqual(r.json()["state"], "verified", r.text)
                self.assertEqual(r.json()["value"], value)
            self.assertEqual(change("write", control_id=control, index=unit["active_index"],
                                    key=fields["ticks"], value=999).status_code, 422)
            self.assertEqual(change("release", control_id=control).status_code, 200)
            for action, code in ((2, 409), (1, 200)):
                req = dict(target, action_id=action)
                token = http.post("/api/v1/triggers/arm", json=req).json()
                req.update(ticket=token["ticket"])
                response = http.post("/api/v1/triggers/fire", json=req)
                self.assertEqual(response.status_code, code, response.text)
                self.assertEqual(http.post("/api/v1/triggers/fire", json=req).status_code, 409)
            self.wait_for(lambda: read("starts") == 1)
            self.assertEqual(read("gain"), 2.5)

    def test_disable_pause_recover_and_new_session(self):
        app = create_app(self.settings())
        with self.running(), TestClient(app) as http:
            def device():
                rows = http.get("/api/v1/devices").json()
                return rows[0] if rows and rows[0]["online"] else None
            first = self.wait_for(device)
            status = http.get("/api/v1/triggers").json()
            self.assertFalse(status["enabled"])
            self.assertIn("未启用", status["reason"])
            target = dict(device_id=first["device_id"], session_id=first["session_id"])
            self.assertEqual(http.post("/api/v1/triggers/arm", json=dict(target, action_id=1)).status_code, 409)
            revision = http.get("/api/v1/workspace").json()["revision"]
            req = dict(target, action="disconnect", request_id="1", client_id="local", base_revision=revision)
            self.assertEqual(http.post("/api/v1/workspace", json=req).status_code, 200)
            self.assertTrue(http.get("/api/v1/health").json()["managed"]["paused"])
            self.assertEqual(http.post("/api/v1/managed/recover", json=target).status_code, 200)
            second = self.wait_for(device)
            self.assertEqual(first["device_id"], second["device_id"])
            self.assertEqual(first["active_index"], second["active_index"])
            self.assertNotEqual(first["session_id"], second["session_id"])
            self.assertEqual(http.post("/api/v1/managed/recover", json=target).status_code, 409)

    def test_managed_edge_connects_to_configured_non_enumerated_uart(self):
        import pty
        import tty

        with self.running(), socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(3)
            stream.connect(str(self.path))
            # Bridge only the v2 stream. The registry is an IPC-specific preamble.
            def receive(count):
                data = stream.recv(count, socket.MSG_WAITALL)
                self.assertEqual(len(data), count)
                return data

            magic, count = CATALOG.unpack(receive(CATALOG.size))
            self.assertEqual(magic, b"SCL1")
            for _ in range(count):
                _, _, _, n, f, _ = ENTRY.unpack(receive(ENTRY.size))
                receive(n + f)
            master, slave = pty.openpty()
            tty.setraw(slave)
            stop = threading.Event()
            errors = []

            def forward():
                try:
                    while not stop.is_set():
                        ready, _, _ = select.select([master, stream], [], [], 0.05)
                        if master in ready:
                            stream.sendall(os.read(master, 4096))
                        if stream in ready:
                            data = stream.recv(4096)
                            if not data:
                                return
                            os.write(master, data)
                except OSError as exc:
                    errors.append(exc)

            pump = threading.Thread(target=forward, daemon=True)
            try:
                pump.start()
                settings = Settings(mode="edge", edge_id="test-uart", data_dir=self.folder / "uart",
                                    serial_port=os.ttyname(slave), trigger_enabled=True,
                                    serial_target=SerialTarget(LOGICAL_ARCH, ((4, 4 * 65536),), False))
                self.assertTrue(check_settings(settings)["ok"])
                app = create_app(settings)
                with patch("smartcar_debug.workbench.ports", return_value=[]), TestClient(app) as client:
                    self.wait_for(lambda: client.get("/api/v1/health").json()["managed"]["state"] == "online")
                    device, = client.get("/api/v1/devices").json()
                    self.assertEqual(device["source_transport"], "usb_cdc")
                    self.assertTrue(device["build_id"])
                    self.assertIsNone(device["active_index"])
                    self.assertEqual(device["protocol"], 2)
                    # The explicit port is still the only allowed connect target.
                    self.assertEqual(client.post("/api/v1/connect", json={"port": "/dev/null"}).status_code, 403)
                    target = {"device_id": device["device_id"], "session_id": device["session_id"], "action_id": 1}
                    armed = client.post("/api/v1/triggers/arm", json=target)
                    self.assertEqual(armed.status_code, 200, armed.text)
                    result = client.post("/api/v1/triggers/fire", json=dict(target, ticket=armed.json()["ticket"]))
                    self.assertTrue(result.json()["accepted"], result.text)
            finally:
                stop.set()
                pump.join(timeout=2)
                os.close(master)
                os.close(slave)
            self.assertFalse(pump.is_alive())
            self.assertEqual(errors, [])

    def test_pseudo_serial_path_uses_the_same_agent_v2_wire_protocol(self):
        """Forward v2 bytes between a PTY slave and the unmodified C Agent."""
        import pty
        import tty

        async def run():
            master, slave = pty.openpty()
            tty.setraw(slave)
            path = os.ttyname(slave)
            with self.assertRaises(ValueError):
                resolve_port([], None, path)
            self.assertEqual(resolve_port([], None, path, configured=True)["port"], path)
            reader, writer = await asyncio.open_unix_connection(str(self.path))
            fields = await read_catalog(reader)
            by_name = {v.name: v for v in fields}
            loop = asyncio.get_running_loop()
            loop.add_reader(master, lambda: writer.write(os.read(master, 1024)))

            async def forward():
                while data := await reader.read(1024):
                    os.write(master, data)

            pump = asyncio.create_task(forward())
            serial = SerialTransport(os.ttyname(slave), 115200,
                                     target=SerialTarget(LOGICAL_ARCH, ((4, 4 * 65536),)))
            try:
                await serial.connect()
                gain = by_name["gain"]
                await serial.configure({gain.key: (gain, 10)})
                self.assertEqual(await serial.write(gain, gain.encode(3.5, "little"), "little"), 3.5)
                with self.assertRaises(Rejected):
                    await serial.trigger(2, deadline=time.monotonic() + 5)
                self.assertEqual(await serial.trigger(1, deadline=time.monotonic() + 5), 2)
                await asyncio.sleep(0.1)
                self.assertEqual(serial.samples()[-1][3], 3.5)
            finally:
                await serial.close()
                loop.remove_reader(master)
                pump.cancel()
                await asyncio.gather(pump, return_exceptions=True)
                writer.close()
                await writer.wait_closed()
                os.close(master)
                os.close(slave)

        with self.running():
            asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
