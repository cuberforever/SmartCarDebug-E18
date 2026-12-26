import json
import os
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from smartcar_debug import agent_protocol as wire
from smartcar_debug.chip_profile import RT1064, serial_profile
from smartcar_debug.serial_device import SerialTransport
from smartcar_debug.settings import Settings
from smartcar_debug.target import SerialTarget
from smartcar_debug.workbench import Device


class ChipTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "gateway.json"
        env = patch.dict(os.environ, SMARTCAR_PORT_PROFILE=str(self.path))
        env.start()
        self.addCleanup(env.stop)
        self.build = bytes(range(16))
        self.config = dict(arch="EM_RISCV", build_id=self.build.hex(),
                           ram=[["0x80000000", "0x80000100"]])
        self.path.write_text(json.dumps(self.config))

    def test_bad_profiles_fail_closed(self):
        for edit in (dict(arch=""), dict(build_id="0"*32), dict(ram=[]),
                     dict(ram=[["0x10", "0x8"]]), dict(ram=self.config["ram"]*2),
                     dict(unknown=True)):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                self.path.write_text(json.dumps(self.config | edit))
                serial_profile()
        self.path.unlink()
        with self.assertRaises(ValueError):
            serial_profile()

    async def test_serial_and_flash_use_same_profile(self):
        transport = SerialTransport("unused", 115200)
        with patch("smartcar_debug.serial_device.serial.Serial"), patch.object(wire, "wake_cdc_port") as wake:
            transport._open()
            wake.assert_not_called()
            with patch.dict(os.environ, clear=True):
                SerialTransport("unused", 115200)._open()
            wake.assert_called_once()

        def caps(build):
            return wire.CAPS.pack(32, 0, 7, 4, 1, 32, 480, build, 1)
        transport.command = AsyncMock(return_value=caps(bytes(16)))
        with self.assertRaisesRegex(ValueError, "build_id"):
            await transport._handshake()
        transport.command = AsyncMock(return_value=caps(self.build))
        await transport._handshake()
        self.assertEqual(transport.arch, "EM_RISCV")
        var = SimpleNamespace(address=0x800000fc, size=4, readable=True, writable=True)
        device = SimpleNamespace(backend=transport, variables={"v": var})
        self.assertIs(Device.variable(device, "v", write=True), var)
        payload = self.build + struct.pack("<BIBI", 1, var.address, 4, 42)
        self.assertIn(var.address, wire.parse_param_list(payload, self.build.hex(), transport.profile))
        with self.assertRaises(wire.ProtocolError):
            wire.parse_param_list(payload, self.build.hex(), RT1064)
        for var.address in (0x20000000, 0x800000ff, 0x80000100):
            with self.assertRaises(ValueError):
                Device.variable(device, "v")

    async def test_explicit_toml_target_keeps_build_and_memory_checks(self):
        config = Path(self.path).with_suffix(".toml")
        config.write_text('[serial_target]\narch = "EM_RISCV"\nwake_cdc = false\n'
                          'ram = [[0x80000000, 0x80000100]]\n'
                          f'build_id = "{self.build.hex()}"\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "SMARTCAR_PORT_PROFILE"):
            Settings.load(config)
        with patch.dict(os.environ):
            del os.environ["SMARTCAR_PORT_PROFILE"]
            settings = Settings.load(config)
            target = settings.serial_target
            self.assertFalse(target.wake_cdc)
            self.assertTrue(target.allows(0x800000fc, 4))
            self.assertFalse(target.allows(0x80000100, 4))
            self.assertFalse(target.allows(0x20000000, 4))
            transport = SerialTransport("unused", 115200, target=target)
            with self.assertRaisesRegex(ValueError, "build_id"):
                transport.command = AsyncMock(return_value=wire.CAPS.pack(32, 0, 7, 4, 1, 32, 480, bytes(16), 1))
                await transport._handshake()
            transport.command = AsyncMock(return_value=wire.CAPS.pack(32, 0, 7, 4, 1, 32, 480, self.build, 1))
            await transport._handshake()
            self.assertEqual(transport.build_id, self.build.hex())
        with self.assertRaisesRegex(ValueError, "SMARTCAR_PORT_PROFILE"):
            SerialTransport("unused", 115200, target=target)

    def test_bad_toml_build_pins_fail_closed(self):
        for bad in (None, False, 7, "0" * 32, "F" * 32, "1" * 31, "x" * 32):
            with self.subTest(build=bad), self.assertRaisesRegex(ValueError, "build_id"):
                SerialTarget.from_config({"arch": "EM_ARM", "ram": [[8, 16]], "build_id": bad})
