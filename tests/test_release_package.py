"""Exercise only a disposable release and a RAM-backed stream simulator."""

from __future__ import annotations

from binascii import crc_hqx
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch
import venv
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "gateway"))
import package_release as release
from smartcar_debug import agent_protocol as wire
from smartcar_debug import spi_transport as spi

CC = shutil.which(os.environ.get("CC", "gcc")) or shutil.which("clang") or shutil.which("cc")
CAN_BUILD = all(importlib.util.find_spec(module) for module in ("pip", "setuptools"))


def contents(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


class ReleaseSourceTests(unittest.TestCase):
    def test_manifest_includes_all_product_assets(self):
        runtime = release.runtime_files()
        _, wheel, vsix = release.release_names(runtime)
        expected = {f.relative_to(ROOT).as_posix() for pattern in (
            "gateway/smartcar_debug/*.py", "gateway/smartcar_debug/web/*.js",
            "gateway/smartcar_debug/web/*.css", "gateway/smartcar_debug/web/*.html",
            "vscode-extension/*.js", "vscode-extension/ui/*.js", "vscode-extension/ui/*.css",
            "vscode-extension/resources/*.svg",
        ) for f in ROOT.glob(pattern)}
        expected.update("vscode-extension/" + name for name in ("package.json", "offline-index.py", "mcp-launch.py"))
        self.assertEqual(set(runtime), expected, "Review additions to tools/release/runtime.txt")
        plain = release.supplements(wheel, vsix)
        self.assertEqual({name for name in plain if name.startswith("MCU/")}, {
            "MCU/smartcar_port.c", "MCU/smartcar_port.h", "MCU/README.md"})
        for stem in ("uart", "spi", "edge", "local", "two-devices"):
            config = tomllib.loads(plain[f"Gateway/deploy/linux/{stem}.toml.example"].decode())
            self.assertIs(config["trigger_enabled"], False)
            self.assertFalse(config.get("pairing"))
        self.assertNotIn(b"E18/", plain["Gateway/examples/linux/Makefile"])
        self.assertIn(wheel.encode(), plain["Gateway/README.md"])
        self.assertIn(vsix.encode(), plain["VSIX/README.md"])

    def test_runtime_rejects_unsafe_or_repeated_names(self):
        for name in ("../secret.py", "gateway/smartcar_debug/.env", "vscode-extension/test/index.js",
                     "vscode-extension/package.json\nvscode-extension/package.json"):
            with self.subTest(name=name), patch.object(release, "text", return_value=name):
                with self.assertRaises(ValueError):
                    release.runtime_files()

    def test_unknown_mcu_include_or_nested_optional_branch_requires_review(self):
        for source in ('#include "other.h"', "#if AGENT_ENABLE_IMAGE\n#if NEW\n#endif\n#endif"):
            with self.subTest(source=source), patch.object(release, "text", return_value=source):
                with self.assertRaises(ValueError):
                    release.section("file.c", set())

    @unittest.skipUnless(CC, "native GCC or Clang required for the MCU port")
    def test_amalgamated_c99_uart_cdc_and_spi_with_gateway_protocol(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, data in release.mcu_files().items():
            (directory / Path(name).name).write_bytes(data)
        example = re.search(r"```c\n(.*?)\n```", release.text("tools/release/MCU.md"), re.S)
        self.assertIsNotNone(example)
        (directory / "quickstart.c").write_text(example[1], encoding="utf-8")
        compiler = [CC, "-std=c99", "-Wall", "-Wextra", "-Werror", "-I."]
        subprocess.run([*compiler, "-c", "quickstart.c"], cwd=directory, check=True, timeout=60)
        # A copy ensures the demo cannot accidentally find a checkout header
        # via its own source directory. No E18 includes or SDK paths are given.
        shutil.copyfile(ROOT / "E18/code/tests/stream_demo.c", directory / "demo.c")
        shutil.copyfile(ROOT / "E18/code/tests/stream_smoke.c", directory / "smoke.c")
        smoke = directory / "smoke.exe"
        subprocess.run([*compiler, "smartcar_port.c", "smoke.c", "-o", smoke],
                       cwd=directory, check=True, timeout=60)
        subprocess.run([smoke], cwd=directory, check=True, timeout=10)
        exe = directory / "simulator.exe"
        for optional in (False, True):
            flags = ["-DAGENT_ENABLE_TRIGGER=1", "-DAGENT_ENABLE_STATS=1"] if optional else []
            subprocess.run([*compiler, *flags, "smartcar_port.c", "demo.c", "-o", exe],
                           cwd=directory, check=True, timeout=60)
            for mode in ("uart", "cdc", "spi"):
                with self.subTest(mode=mode, optional=optional):
                    self.check_exchange(exe, mode, optional)

    def check_exchange(self, exe: Path, mode: str, optional: bool):
        access = struct.pack("<IB", 0x20000000, 4)
        read_only = struct.pack("<IB", 0x20000040, 4)
        value = struct.pack("<I", 0x1234)
        commands = [
            wire.build_frame(wire.CMD_HELLO, 1),
            wire.build_frame(wire.CMD_WRITE, 2, access + value),
            wire.build_frame(wire.CMD_READ, 3, access),
            wire.build_frame(wire.CMD_WRITE, 4, read_only + value),
            wire.build_frame(wire.CMD_GROUP_SET, 5, wire.GROUP_SET.pack(0, 42, 10, 1) + access),
            wire.build_frame(wire.CMD_TRIGGER, 6, wire.TRIGGER.pack(1, 1)),
            wire.build_frame(wire.CMD_CAPS_EXT, 7),
        ]
        if mode == "uart":
            commands = [wire.uart_encode(frame) for frame in commands]
            # A valid write was accepted. Neither an old, unprotected packet nor
            # a bad checksum may elicit an ACK or alter the next read result.
            overwrite = access + struct.pack("<I", 0xDEADBEEF)
            plain = wire.build_frame(wire.CMD_WRITE, 98, overwrite)
            encoded = wire.uart_encode(wire.build_frame(wire.CMD_WRITE, 99, overwrite))
            protected = wire.cobs_decode(encoded[:-1])
            self.assertEqual(protected[-2:], struct.pack("<H", crc_hqx(protected[:-2], 0xFFFF)))
            corrupt = protected[:-1] + bytes([protected[-1] ^ 1])
            self.assertIsNone(wire.uart_decode(corrupt))
            commands[2:2] = [plain, wire.cobs_encode(corrupt)]
        elif mode == "spi":
            # Full duplex returns the pending reply on a subsequent slot.
            commands = [spi.encode_slot(spi.SPI_SLOT_REQUEST, i, frame)
                        for i, frame in enumerate([*commands, b"", b""])]
        result = subprocess.run([exe, mode], input=b"".join(commands), stdout=subprocess.PIPE,
                                cwd=exe.parent, check=True, timeout=10)
        data = result.stdout
        if mode == "spi":
            size = spi.SPI_SLOT_SIZE
            self.assertEqual(len(data), len(commands) * size)
            data = b"".join(spi.decode_slot(data[i:i + size], expected_kind=spi.SPI_SLOT_RESPONSE).payload
                            for i in range(0, len(data), size))
        decoder = wire.CobsDecoder(wire.UART_MAX_FRAME if mode == "uart" else wire.MAX_FRAME)
        packets = decoder.feed(data)
        if mode == "uart":
            for raw in packets:
                self.assertEqual(raw[-2:], struct.pack("<H", crc_hqx(raw[:-2], 0xFFFF)))
                self.assertEqual(wire.uart_decode(raw), raw[:-2])
            packets = [wire.uart_decode(raw) for raw in packets]
        frames = [wire.parse_frame(raw) for raw in packets]
        self.assertNotIn(None, frames)
        replies = {(frame.command, frame.sequence): frame.payload for frame in frames}
        self.assertNotIn((wire.CMD_ACK, 98), replies)
        self.assertNotIn((wire.CMD_ACK, 99), replies)
        self.assertEqual(replies[wire.CMD_ACK, 1], bytes([wire.CMD_HELLO, wire.STATUS_OK]))
        self.assertEqual(wire.CAPS.unpack(replies[wire.CMD_CAPS, 1])[-2].hex(), "00112233445566778899aabbccddeeff")
        self.assertEqual(replies[wire.CMD_ACK, 2], bytes([wire.CMD_WRITE, wire.STATUS_OK]))
        self.assertEqual(replies[wire.CMD_READ_VALUE, 3], value)
        self.assertEqual(replies[wire.CMD_ACK, 4], bytes([wire.CMD_WRITE, wire.STATUS_ADDRESS_RANGE]))
        self.assertTrue(any(f.command == wire.CMD_GROUP_SAMPLE and f.payload[wire.GROUP_SAMPLE.size:] == value
                            for f in frames))
        status = wire.STATUS_TRIGGER_REJECTED if optional else wire.STATUS_COMMAND
        self.assertEqual(replies[wire.CMD_ACK, 6], bytes([wire.CMD_TRIGGER, status]))
        if optional:
            # A compiled-in callback API without a registered handler grants no capability.
            self.assertEqual(replies[wire.CMD_CAPS_EXT, 7], wire.CAPS_EXT.pack(wire.FEATURE_STATS))


@unittest.skipUnless(CAN_BUILD, "offline wheel build requires pip and setuptools")
class ReleaseArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.folder = Path(tmp.name)
        cls.archive = release.build(cls.folder)
        cls.payload = cls.archive.read_bytes()
        cls.files = contents(cls.payload)
        cls.runtime = release.runtime_files()
        _, wheel, vsix = release.release_names(cls.runtime)
        cls.wheel = "Gateway/" + wheel
        cls.vsix = "VSIX/" + vsix

    def test_one_zip_and_only_three_components(self):
        self.assertEqual(list(self.folder.iterdir()), [self.archive])
        self.assertEqual({key.split("/")[0] for key in self.files}, {"MCU", "Gateway", "VSIX"})
        self.assertEqual({key for key in self.files if key.startswith("VSIX/")}, {self.vsix, "VSIX/README.md"})
        self.assertEqual([key for key in self.files if key.endswith(".whl")], [self.wheel])
        for name in self.files:
            self.assertNotRegex(name, r"(^|/)(E18|_local|tests?|libraries|__pycache__)/|\.(axf|elf|pem|key|db|mcap|toml)$")
        nested = contents(self.files[self.wheel])
        self.assertIn("smartcar_debug/web/drive.html", nested)
        self.assertIn("smartcar_debug/web/index.html", nested)
        self.assertIn("smartcar_debug/spi_device.py", nested)
        self.assertIn("smartcar_debug/link_budget.py", nested)
        self.assertIn(b"Provides-Extra: spi", next(body for key, body in nested.items() if key.endswith("/METADATA")))
        self.assertEqual(contents(self.files[self.vsix])["extension/watch-plans.js"],
                         nested["smartcar_debug/web/watch-plans.js"])
        release.verify(self.payload, self.runtime)

    @unittest.skipUnless(importlib.util.find_spec("elftools"), "MCP requires the gateway's pyelftools dependency")
    def test_packaged_mcp_from_an_installed_wheel_without_a_checkout(self):
        # This wheel is pure Python. Populate an isolated environment from its
        # verified payload, using the existing test environment for dependencies.
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env_dir = directory / "Gateway/.venv"
        venv.EnvBuilder(with_pip=False).create(env_dir)
        python = env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        site = Path(subprocess.check_output(
            [python, "-I", "-B", "-X", "utf8", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            cwd=directory, encoding="utf-8", timeout=20).strip())
        self.assertTrue(site.resolve().is_relative_to(env_dir.resolve()))
        for name, data in contents(self.files[self.wheel]).items():
            target = site / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        dependency = Path(importlib.util.find_spec("elftools").origin).parent
        shutil.copytree(dependency, site / "elftools", ignore=shutil.ignore_patterns("__pycache__"))
        launcher = directory / "mcp-launch.py"
        launcher.write_bytes(contents(self.files[self.vsix])["extension/mcp-launch.py"])
        marker = directory / "mcp.disabled"
        args = [python, "-I", "-B", launcher, "--installed", marker, "--data-dir", directory / "data",
                "--base-url", "http://127.0.0.1:1", "--audit-log", directory / "audit.jsonl"]
        # Only tools/list is used. The stdio process must not contact a Host.
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("SMARTCAR_", "PYTHON"))}
        shadow = directory / "shadow/smartcar_debug"
        shadow.mkdir(parents=True)
        (shadow / "__init__.py").write_text("raise RuntimeError('unexpected override')\n", encoding="utf-8")
        env["PYTHONPATH"] = str(shadow.parent)
        request = b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
        result = subprocess.run(args, cwd=directory, env=env, input=request, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        names = {item["name"] for item in json.loads(result.stdout)["result"]["tools"]}
        self.assertIn("smartcar_list_devices", names)
        self.assertIn("smartcar_status", names)
        self.assertFalse(any("trigger" in name for name in names))
        marker.touch()
        blocked = subprocess.run(args, cwd=directory, env=env, input=request, capture_output=True, timeout=20)
        self.assertEqual(blocked.returncode, 1)
        self.assertEqual(blocked.stdout, b"")
        self.assertIn(b"disabled", blocked.stderr)

    def test_deterministic_rebuild_and_failed_replace_preserve_the_existing_zip(self):
        with self.assertRaises(FileExistsError):
            release.build(self.folder)
        with patch.object(release, "build_components", side_effect=ValueError("test failure")):
            with self.assertRaisesRegex(ValueError, "test failure"):
                release.build(self.folder, overwrite=True)
        self.assertEqual(self.payload, self.archive.read_bytes())
        rebuilt = release.build(self.folder, overwrite=True)
        self.assertEqual(hashlib.sha256(rebuilt.read_bytes()).digest(), hashlib.sha256(self.payload).digest())

    def test_verify_rejects_changed_sources_extra_files_and_nested_contamination(self):
        for key, value in (("MCU/smartcar_port.h", b"stale"), ("../unexpected", b"secret"),
                           ("Gateway/private.key", b"private"), ("VSIX/another.vsix", b"x")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                release.verify(release.pack({**self.files, key: value}), self.runtime)
        for key in (self.wheel, self.vsix):
            package = contents(self.files[key])
            with self.subTest(key=key), self.assertRaises(ValueError):
                package["unexpected.txt"] = b"do not ship"
                release.verify(release.pack({**self.files, key: release.pack(package)}), self.runtime)

    def test_wheel_record_must_match_the_actual_metadata(self):
        package = contents(self.files[self.wheel])
        metadata = next(name for name in package if name.endswith("/METADATA"))
        package[metadata] += b"\nchanged metadata"
        with self.assertRaisesRegex(ValueError, "RECORD"):
            release.verify(release.pack({**self.files, self.wheel: release.pack(package)}), self.runtime)

    @unittest.skipUnless(sys.platform.startswith("linux") and CC and shutil.which("make"),
                         "Linux, make and a C compiler are required for the same-board example")
    def test_linux_example_builds_from_the_extracted_archive_alone(self):
        destination = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, data in self.files.items():
            if name.startswith("Gateway/examples/linux/"):
                path = destination / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        demo = destination / "Gateway/examples/linux"
        subprocess.run(["make", f"CC={CC}"], cwd=demo, check=True, timeout=60)
        self.assertTrue((demo / "build/smartcar-demo").is_file())


if __name__ == "__main__":
    unittest.main()
