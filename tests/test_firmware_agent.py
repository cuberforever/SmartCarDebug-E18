"""Cross-check the actual C Agent against gateway v2 bytes on a fake port."""

from __future__ import annotations

import os
from pathlib import Path
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug import agent_protocol as wire
from smartcar_debug.log_index import file_key

CODE = ROOT / "E18/code/core"
BARE = ROOT / "examples/baremetal"
FIXTURE = ROOT / "tests/firmware"
BASE = 0x20000000
CC = shutil.which(os.environ.get("CC", "gcc")) or shutil.which("clang") or shutil.which("cc")


def step(op: str, n: int = 0) -> bytes:
    return struct.pack("<cI", op.encode("ascii"), n)


def rx(data: bytes) -> bytes:
    return step("R", len(data)) + data


def command(cmd: int, data: bytes = b"", seq: int = 7) -> bytes:
    return rx(wire.build_frame(cmd, seq, data))


def read(offset: int, size: int = 1) -> bytes:
    return command(wire.CMD_READ, struct.pack("<IB", BASE + offset, size))


def group(index: int, generation: int, period: int, fields) -> bytes:
    return command(wire.CMD_GROUP_SET, wire.GROUP_SET.pack(index, generation, period, len(fields)) +
                   b"".join(struct.pack("<IB", BASE + offset, size) for offset, size in fields))


def trigger(request: int, action: int = 1) -> bytes:
    return command(wire.CMD_TRIGGER, wire.TRIGGER.pack(action, request))


HELLO = command(wire.CMD_HELLO)


@unittest.skipUnless(CC, "a native C compiler is required for the firmware harness")
class FirmwareTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.bin = Path(tmp.name)

        def build(name, *sources, flags=(), std="c11"):
            args = [CC, f"-std={std}", "-Os", "-Wall", "-Wextra", "-Werror", "-I", CODE,
                    "-I", CODE / "flash", "-I", BARE, *flags, *sources, "-o", cls.bin / (name + ".exe")]
            subprocess.run(args, cwd=cls.bin, check=True, timeout=60)

        build("core", CODE / "agent.c", FIXTURE / "agent_host.c")
        build("trigger", CODE / "agent.c", FIXTURE / "agent_host.c", flags=["-DAGENT_ENABLE_TRIGGER=1"])
        build("features", CODE / "agent.c", CODE / "agent_log.c", CODE / "agent_image.c", FIXTURE / "agent_host.c",
              flags=["-DAGENT_ENABLE_STATS=1", "-DAGENT_ENABLE_LOG=1", "-DAGENT_ENABLE_IMAGE=1",
                     "-DAGENT_ENABLE_TRIGGER=1"])
        build("bare", CODE / "agent.c", BARE / "agent_loop.c", BARE / "agent_direct.c", FIXTURE / "baremetal.c",
              std="c99", flags=["-pedantic-errors", "-Wsign-conversion"])
        # The adapter fixture supplies the platform primitives before including
        # production C. Keep these empty SDK placeholders out of the source tree.
        for name in ("FreeRTOS", "task", "semphr", "stream_buffer", "MIMXRT1064", "zf_driver_usb_cdc"):
            (cls.bin / (name + ".h")).touch()
        build("usb", CODE / "agent.c", FIXTURE / "rt1064_usb.c",
              flags=["-I", cls.bin, "-I", CODE.parent, "-I", CODE.parent / "port/rt1064"])
        build("flash", ROOT / "vscode-extension/test/flash-list.c", CODE / "flash/flash_store.c",
              CODE / "flash/parameter_store.c", flags=["-DAGENT_ENABLE_PARAM_FLASH=1"])

    def execute(self, target, data=b""):
        return subprocess.run([self.bin / (target + ".exe")], input=data, stdout=subprocess.PIPE,
                              check=True, cwd=self.bin, timeout=10).stdout

    def frames(self, data, target="core"):
        output = self.execute(target, data)
        frames = [wire.parse_frame(row) for row in wire.CobsDecoder().feed(output)]
        self.assertNotIn(None, frames)
        # Catch discarded garbage, malformed frames and noncanonical COBS.
        self.assertEqual(output, b"".join(wire.build_frame(f.command, f.sequence, f.payload) for f in frames))
        return frames

    def test_bare_metal_adapter_and_flash_fixture(self):
        self.assertEqual(self.execute("bare"), b"")
        self.assertIn(b"Flash protocol and boot table OK", self.execute("flash"))

    def test_rt1064_rx_wrap_backpressure_link_epoch_and_overflow(self):
        self.assertEqual(self.execute("usb"), b"")

    def test_fragmentation_overlength_and_resync(self):
        rng = random.Random(98765)
        frame = wire.build_frame(wire.CMD_HELLO, 65535)
        # A lost packet, truncated run, wrong wire version and oversized frames
        # must not execute a command or contaminate the next delimited frame.
        chunks = [b"\0\x09\x12\0", wire.cobs_encode(struct.pack("<BBHH", 1, 0, 2, 0)),
                  b"\x01" * 600 + b"\0", b"\x01" * 488 + b"\0", b"\xff" * 800 + b"\0"]
        data = b"".join(rx(x) for x in chunks) + b"".join(rx(bytes([b])) for b in frame)
        packets = [wire.build_frame(99, n, rng.randbytes(n)) for n in (0, 1, 252, 253, 254, 255, 479, 480)]
        packets += [wire.build_frame(99, 481, b"\x55" * 480)]
        replies = self.frames(data + rx(b"".join(packets)))
        self.assertEqual([(f.command, f.sequence) for f in replies[:2]], [(5, 65535), (8, 65535)])
        self.assertEqual(wire.CAPS.unpack(replies[1].payload),
                         (32, 0, 7, 4, 1, 32, 480, bytes([42]) * 16, 0x123456789ABCDEF0))
        self.assertEqual([f.sequence for f in replies[2:]], [0, 1, 252, 253, 254, 255, 479, 480, 481])
        self.assertTrue(all(f.payload == bytes([99, wire.STATUS_COMMAND]) for f in replies[2:]))

    def test_session_expiry_partial_rx_reset_and_wrap(self):
        ping = command(wire.CMD_PING)
        frame = wire.build_frame(wire.CMD_PING, 101)
        data = ping + step("P", 0xFFFFFFFE) + HELLO + step("P", 5997) + ping
        data += step("P", 11997) + ping + rx(frame[:3]) + step("I") + rx(frame[3:]) + HELLO
        replies = self.frames(data)
        self.assertEqual([(f.payload[0], f.payload[1]) for f in replies if f.command == wire.CMD_ACK],
                         [(15, 1), (0, 0), (15, 0), (15, 1), (0, 0)])

    def test_live_write_and_read_share_validation(self):
        def write(address, width, body):
            return command(wire.CMD_WRITE, struct.pack("<IB", address, width) + body)
        value = bytes.fromhex("123400AB")
        data = HELLO + write(BASE, 4, value) + read(0, 4) + read(128)
        data += write(BASE + 128, 1, b"x") + write(BASE + 1, 2, b"xx")
        data += write(0, 1, b"x") + write(0xFFFFFFFF, 1, b"x") + write(BASE, 3, b"xxx")
        data += write(BASE, 2, b"x") + read(0, 4)
        replies = self.frames(data)[2:]
        self.assertEqual([f.payload[1] for f in replies if f.command == wire.CMD_ACK], [0, 6, 7, 4, 5, 8, 3])
        self.assertEqual([f.payload for f in replies if f.command == wire.CMD_READ_VALUE], [value, b"\0", value])

    def test_plan_repack_is_atomic_and_preserves_unrelated_deadlines(self):
        field = [(0, 4)]
        data = HELLO + command(4, struct.pack("<IBI", BASE, 4, 0x137)) + group(0, 4, 2, field * 29)
        data += group(1, 10, 5, [(0, 1), (2, 2)]) + group(3, 20, 1, field) + step("S", 100)
        data += group(1, 11, 1, field * 3) + group(0, 5, 7, [(1, 4)]) + step("S", 102)
        data += command(wire.CMD_GROUP_CLEAR, b"\x03") + group(0, 6, 10, field * 30) + step("S", 105)
        data += HELLO + step("S", 1000) + group(2, 40, 2, field * 32) + step("S", 0xFFFFFFFF) + step("S", 3)
        replies = self.frames(data)
        self.assertEqual([f.payload[1] for f in replies if f.command == 5 and f.payload[0] == 9],
                         [0, 0, 0, wire.STATUS_SUB_FULL, wire.STATUS_ALIGNMENT, 0, 0])
        samples = [f for f in replies if f.command == wire.CMD_GROUP_SAMPLE]
        self.assertEqual([wire.GROUP_SAMPLE.unpack_from(f.payload) for f in samples], [
            (0, 4, 1, 100000), (1, 10, 1, 100000), (3, 20, 1, 100000),
            (0, 4, 2, 102000), (3, 20, 3, 102000), (0, 6, 1, 105000),
            (1, 10, 2, 105000), (2, 40, 1, 0xFFFFFFFF * 1000), (2, 40, 3, 3000)])
        self.assertEqual(samples[6].payload[17:], b"\x37\0\0")
        self.assertEqual(samples[-1].payload[17:], struct.pack("<I", 0x137) * 32)

    def test_random_group_updates_preserve_slot_order_and_total_limit(self):
        rng = random.Random(3452)
        # One millisecond periods let a small independent model predict every
        # sample after each switch, including untouched groups and failed SETs.
        plans, expected = {}, []
        data = bytearray(HELLO)
        ram = rng.randbytes(128)
        for offset in range(0, 128, 4):
            data += command(4, struct.pack("<IB", BASE + offset, 4) + ram[offset:offset + 4])
        for now in range(1, 513):
            index = rng.randrange(4)
            if rng.randrange(5):
                fields = []
                for _ in range(rng.randint(1, 20)):
                    size = rng.choice([1, 2, 4])
                    fields.append((rng.randrange(128 // size) * size, size))
                data += group(index, now, 1, fields)
                used = sum(len(p[1]) for k, p in plans.items() if k != index)
                if used + len(fields) <= 32:
                    plans[index] = (now, fields)
            else:
                data += command(10, bytes([index]))
                plans.pop(index, None)
            data += step("S", now)
            for key, (start, fields) in sorted(plans.items()):
                expected.append(wire.GROUP_SAMPLE.pack(key, start, now - start + 1, now * 1000) +
                                b"".join(ram[a:a+w] for a, w in fields))
        replies = self.frames(data)
        self.assertEqual([f.payload for f in replies if f.command == wire.CMD_GROUP_SAMPLE], expected)

    def test_rejected_or_truncated_frames_do_not_commit_partial_writes(self):
        rng = random.Random(413)
        original = b"abcd"
        packet = wire.build_frame(4, 7, struct.pack("<IB", BASE, 4) + b"bad!")
        chunks = [packet[:n] + b"\0" for n in range(1, len(packet) - 1)]
        chunks += [wire.cobs_encode(struct.pack("<BBHH", 2, 4, 42, n) + struct.pack("<IB", BASE, 4) +
                                   rng.randbytes(4)) for n in [0, 1, 8, 10, 255, 480, 65535]]
        data = HELLO + command(4, struct.pack("<IB", BASE, 4) + original)
        replies = self.frames(data + rx(b"".join(chunks)) + read(0, 4))
        self.assertEqual(len(replies), 4)
        self.assertEqual(replies[-1].payload, original)

    def test_trigger_is_opt_in_and_does_not_retry(self):
        ext = command(wire.CMD_CAPS_EXT)
        self.assertEqual(self.frames(HELLO + ext + trigger(1))[-1].payload, b"\x19\x02")
        disabled = self.frames(HELLO + trigger(1), "trigger")
        self.assertEqual(disabled[1].payload[3], 4)
        self.assertEqual(disabled[-1].payload, b"\x19\x0f")
        data = step("T", 1) + trigger(1) + HELLO + ext + trigger(0)
        data += command(25, b"\x01") + trigger(1, 0) + trigger(1) + trigger(2, 99) + trigger(2)
        data += step("D") + trigger(8) + trigger(8) + trigger(3) + read(0) + read(4, 4)
        data += trigger(0xFFFFFFFF) + trigger(1) + step("I") + HELLO + trigger(1) + read(0)
        data += step("T", 0) + HELLO + trigger(1)
        replies = self.frames(data, "trigger")
        self.assertEqual([f.payload[3] for f in replies if f.command == wire.CMD_CAPS], [132, 132, 4])
        self.assertEqual([wire.CAPS_EXT.unpack(f.payload)[0] for f in replies if f.command == 29], [16])
        self.assertEqual([f.payload[1] for f in replies if f.command == 5 and f.payload[0] == 25],
                         [1, 15, 3, 15, 15, 15, 15, 15, 15, 0, 15, 0, 15])
        self.assertEqual([f.payload for f in replies if f.command == 14], [b"\2", struct.pack("<I", 8), b"\4"])

    def test_stats_log_image_and_late_registration(self):
        rule = wire.LOG_SET_HEADER.pack(9, 1, 0) + wire.LOG_RULE.pack(file_key("fake.c"), 42, 13, 25, 0)
        data = HELLO + command(29) + step("T", 1) + HELLO + command(29) + command(12)
        data += command(19, rule) + step("L") * 2 + command(21)
        data += command(16, b"\x0a") + step("V") * 2 + read(1)
        data += HELLO + step("L") + step("V") + read(1)
        replies = self.frames(data, "features")
        payloads = lambda cmd: [f.payload for f in replies if f.command == cmd]
        self.assertEqual([wire.CAPS_EXT.unpack(x)[0] for x in payloads(29)], [3, 19])
        self.assertEqual(payloads(12), [wire.STATS.pack(*range(1, 12))])
        self.assertEqual(payloads(20), [wire.LOG_EVENT.pack(9, 1, 123456, 13, 0) + b"rpm=1024"])
        self.assertEqual(payloads(21), [wire.LOG_STATS.pack(48, 1, 1, 0, 1, 0, 1)])
        self.assertEqual([len(p) for p in payloads(17)], [480, 88])
        for p, offset in zip(payloads(17), [0, 452]):
            self.assertEqual(struct.unpack_from("<BIQHHHBII", p), (3, 19, 987654, 32, 16, 32, 1, 512, offset))
            self.assertEqual(p[28:], b"\xae" * (len(p) - 28))
        self.assertEqual(payloads(14), [b"\1", b"\1"])


if __name__ == "__main__":
    unittest.main()
