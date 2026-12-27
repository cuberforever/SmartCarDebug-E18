"""Wire-level checks against the standalone MCU port. No board or system ports."""

import os
from pathlib import Path
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gateway"))
from smartcar_debug import agent_protocol as wire
from smartcar_debug.spi_transport import decode_slot, encode_slot

CC = shutil.which(os.environ.get("CC", "gcc")) or shutil.which("clang") or shutil.which("cc")
CODE = ROOT / "E18/code"
PORT = CODE / "port/stream"
BASE = 0x20000000
HELLO = wire.build_frame(wire.CMD_HELLO, 9)
WRITE = wire.build_frame(wire.CMD_WRITE, 10, struct.pack("<IBI", BASE, 4, 79))


def read(offset=0):
    return wire.build_frame(wire.CMD_READ, 11, struct.pack("<IB", BASE + offset, 4))


def request(sequence, payload=b""):
    return encode_slot(1, sequence, payload)


@unittest.skipUnless(CC, "requires a native C compiler")
class StreamPortTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        for name, test, flags in [
            ("demo", "stream_demo.c", []),
            ("smoke", "stream_smoke.c", []),
            ("optional", "stream_smoke.c", ["-DAGENT_ENABLE_STATS=1", "-DAGENT_ENABLE_TRIGGER=1"]),
        ]:
            subprocess.run([CC, "-std=c99", "-O2", "-Wall", "-Wextra", "-Werror", "-pedantic-errors",
                            "-I", CODE / "core", "-I", PORT, *flags, CODE / "core/agent.c",
                            PORT / "smartcar_port.c", CODE / "tests" / test, "-o", cls.root / (name + ".exe")],
                           cwd=cls.root, check=True, timeout=60)

    def decode(self, data):
        rows = [wire.parse_frame(f) for f in wire.CobsDecoder().feed(data)]
        self.assertNotIn(None, rows)
        self.assertEqual(data, b"".join(wire.build_frame(f.command, f.sequence, f.payload) for f in rows))
        return rows

    def spi(self, slots):
        raw = subprocess.run([self.root / "demo.exe", "spi"], input=b"".join(slots), cwd=self.root,
                             stdout=subprocess.PIPE, check=True, timeout=10).stdout
        self.assertEqual(len(raw), 512 * len(slots))
        replies = []
        for sequence, pos in enumerate(range(0, len(raw), 512)):
            slot = raw[pos:pos + 512]
            payload = decode_slot(slot, expected_kind=2, expected_sequence=sequence & 0xffff).payload
            self.assertEqual(slot[4:6], b"\0\0")
            self.assertFalse(any(slot[12 + len(payload):]))
            replies.append(self.decode(payload))
        return replies

    def test_foreground_ownership_backpressure_bounds_and_chip_select(self):
        for name in ("smoke.exe", "optional.exe"):
            subprocess.run([self.root / name], cwd=self.root, check=True, timeout=5)

    def test_spi_pipelined_handshake_counter_wrap_and_exactly_one_write(self):
        slots = [request(65535, HELLO), request(0, WRITE), request(0, WRITE),
                 request(1, read()), request(2, read(64)), request(3)]
        frames = self.spi(slots)
        self.assertEqual([[f.command for f in row] for row in frames], [[], [5, 8], [5], [], [14], [14]])
        self.assertEqual([f.sequence for f in frames[1]], [9, 9])
        self.assertEqual(frames[1][0].payload, b"\0\0")
        self.assertEqual(wire.CAPS.unpack(frames[1][1].payload)[-2], bytes.fromhex("00112233445566778899aabbccddeeff"))
        self.assertEqual(frames[2][0].payload, b"\4\0")
        self.assertEqual(frames[4][0].payload, struct.pack("<I", 79))
        self.assertEqual(frames[5][0].payload, struct.pack("<I", 1))

    def test_spi_malformed_slots_never_commit_or_seed_a_later_command(self):
        valid = request(101, WRITE)
        malformed = []
        for index in (0, 1, 2, 3, 4, 5, 8, 9, 10, 11, 15):
            bad = bytearray(valid)
            bad[index] ^= 0x80
            malformed.append(bytes(bad))
        malformed += [
            encode_slot(2, 101, WRITE), encode_slot(3, 101, WRITE),
            request(101, WRITE[:-1]), request(101, WRITE + b"\0"),
            request(101, WRITE[:6] + b"\0" + WRITE[6:]), request(101, HELLO + WRITE),
            request(101, WRITE[:7] + b"\0"), request(101, WRITE[7:]),
            request(101, b"\1" * 499 + b"\0"),
            request(101, wire.cobs_encode(struct.pack("<BBHHIBI", 1, 4, 10, 9, BASE, 4, 88))),
        ]
        frames = self.spi([request(100, HELLO), *malformed, request(101, read(64)), request(102)])
        self.assertTrue(all(not row for row in frames[2:-1]))
        self.assertEqual(frames[-1][0].payload, b"\0" * 4)

    def test_spi_stale_transactions_are_rejected_but_new_hello_can_restart_counter(self):
        frames = self.spi([request(100, HELLO), request(104, WRITE), request(101, WRITE),
                           request(0, wire.build_frame(0, 52)), request(1, read(64)), request(2)])
        self.assertEqual([len(row) for row in frames], [0, 2, 1, 0, 2, 1])
        self.assertEqual(frames[4][0].sequence, 52)
        self.assertEqual(frames[-1][0].payload, struct.pack("<I", 1))

    def uart(self, data):
        raw = subprocess.run([self.root / "demo.exe", "uart"], input=data, cwd=self.root,
                             stdout=subprocess.PIPE, check=True, timeout=10).stdout
        rows = []
        for item in wire.CobsDecoder(wire.UART_MAX_FRAME).feed(raw):
            body = wire.uart_decode(item)
            self.assertIsNotNone(body)
            rows.append(wire.parse_frame(body))
        self.assertEqual(raw, b"".join(wire.uart_encode(wire.build_frame(f.command, f.sequence, f.payload))
                                       for f in rows))
        return rows

    def test_uart_corruption_and_unprotected_writes_are_silent_and_have_no_side_effect(self):
        encode = wire.uart_encode
        protected = encode(WRITE)
        raw = wire.cobs_decode(protected[:-1])
        damaged = []
        # Every one-bit error in command, sequence, length, data or checksum.
        for i in range(8 * len(raw)):
            changed = bytearray(raw)
            changed[i // 8] ^= 1 << (i % 8)
            damaged.append(wire.cobs_encode(changed))
        damaged.extend([WRITE, protected[:-3] + b"\0", b"\x03\0", b"\0",
                        b"\1" * 520 + protected, protected[:6] + b"\0" + protected[6:]])
        rows = self.uart(HELLO + encode(HELLO) + b"".join(damaged) + encode(read(64)) +
                         encode(read()) + protected + encode(read(64)))
        self.assertEqual([f.command for f in rows], [5, 8, 14, 14, 5, 14])
        self.assertEqual([struct.unpack("<I", f.payload)[0] for f in rows if f.command == 14], [0, 1234, 1])

    def test_uart_maximum_and_long_cobs_runs_keep_the_next_command_intact(self):
        # Exercise one- and two-code runs, including the full 480-byte payload.
        lengths = (0, 246, 247, 248, 249, 253, 254, 255, 256, 479, 480)
        queries = [wire.uart_encode(wire.build_frame(99, i, b"\xaa" * n))
                   for i, n in enumerate(lengths)]
        rows = self.uart(wire.uart_encode(HELLO) + b"".join(queries) + wire.uart_encode(read()))
        self.assertEqual([f.sequence for f in rows[2:-1]], list(range(len(queries))))
        self.assertTrue(all(f.payload == bytes((99, wire.STATUS_COMMAND)) for f in rows[2:-1]))
        self.assertEqual(rows[-1].payload, struct.pack("<I", 1234))

    @unittest.skipIf(os.name == "nt", "select on a pipe requires POSIX")
    def test_cdc_and_protected_uart_continue_sampling_while_input_is_idle(self):
        for mode in ("uart", "cdc"):
            with self.subTest(mode=mode):
                self.exercise_stream(mode)

    def exercise_stream(self, mode):
        proc = subprocess.Popen([self.root / "demo.exe", mode], cwd=self.root,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            encode = wire.uart_encode if mode == "uart" else bytes
            decoder = wire.CobsDecoder(wire.UART_MAX_FRAME if mode == "uart" else wire.MAX_FRAME)

            def receive(count):
                rows = []
                deadline = time.monotonic() + 4
                while len(rows) < count:
                    self.assertTrue(select.select([proc.stdout], [], [], max(0, deadline - time.monotonic()))[0])
                    chunk = os.read(proc.stdout.fileno(), 4096)
                    self.assertTrue(chunk)
                    for raw in decoder.feed(chunk):
                        frame = wire.uart_decode(raw) if mode == "uart" else raw
                        self.assertIsNotNone(frame)
                        rows.append(wire.parse_frame(frame))
                self.assertNotIn(None, rows)
                return rows

            def send(data):
                proc.stdin.write(data)
                proc.stdin.flush()

            hello = encode(HELLO)
            send(b"\xff" * 550 + b"\0" + hello[:2])
            send(hello[2:] + encode(WRITE) + encode(read()))
            self.assertEqual([f.command for f in receive(4)], [5, 8, 5, 14])
            denied = wire.build_frame(4, 20, struct.pack("<IBI", BASE + 64, 4, 7))
            send(encode(denied) + encode(read(64)))
            frames = receive(2)
            self.assertEqual(frames[0].payload, bytes((4, wire.STATUS_ADDRESS_RANGE)))
            self.assertEqual(frames[1].payload, struct.pack("<I", 1))
            group = wire.GROUP_SET.pack(0, 73, 5, 1) + struct.pack("<IB", BASE + 68, 4)
            send(encode(wire.build_frame(wire.CMD_GROUP_SET, 21, group)))
            rows = receive(4)
            self.assertEqual(rows[0].command, wire.CMD_ACK)
            self.assertTrue(all(f.command == wire.CMD_GROUP_SAMPLE for f in rows[1:]))
            self.assertNotEqual(rows[1].payload[-4:], rows[3].payload[-4:])
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            proc.stdout.close()


if __name__ == "__main__":
    unittest.main()
