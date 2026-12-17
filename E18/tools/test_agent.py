from __future__ import annotations

import json
from pathlib import Path
import struct
import tempfile
import unittest

from agent_bridge import AgentBridge, subscribe_payload, write_payload
from agent_cli import (
    AgentError,
    build_parser,
    decode_value,
    encode_value,
    flatten_type,
    load_index,
    read_elf_endianness,
    scalar_format,
    select_variable,
    validate_variable,
)
from agent_protocol import (
    CMD_SUB_ADD,
    CMD_WRITE,
    MAX_FRAME,
    CobsDecoder,
    build_frame,
    cobs_decode,
    cobs_encode,
    parse_frame,
)


class CobsTests(unittest.TestCase):
    def test_reference_vectors(self) -> None:
        vectors = [
            (
                "01 02 07 00 08 00 03 34 12 00 20 01 14 00",
                "04 01 02 07 02 08 04 03 34 12 04 20 01 14 01 00",
            ),
            (
                "01 04 08 00 06 00 34 12 00 20 01 2a",
                "04 01 04 08 02 06 03 34 12 04 20 01 2a 00",
            ),
        ]
        for raw_hex, wire_hex in vectors:
            self.assertEqual(cobs_encode(bytes.fromhex(raw_hex)).hex(" "), wire_hex)

    def test_round_trip(self) -> None:
        samples = [b"", b"\x00", b"\x00\x00", b"abc", bytes(range(256))]
        samples.append(bytes([0x7F]) * 254)
        samples.append(bytes([0x7F]) * 255)
        for sample in samples:
            encoded = cobs_encode(sample)
            self.assertEqual(encoded[-1], 0)
            self.assertEqual(cobs_decode(encoded[:-1]), sample)

    def test_decoder_handles_chunks_and_multiple_frames(self) -> None:
        first = build_frame(CMD_SUB_ADD, 7, bytes.fromhex("03 34 12 00 20 01 14 00"))
        second = build_frame(CMD_WRITE, 8, bytes.fromhex("34 12 00 20 01 2a"))
        decoder = CobsDecoder()
        output = []
        stream = first + second
        for index in range(0, len(stream), 3):
            output.extend(decoder.feed(stream[index:index + 3]))
        self.assertEqual(len(output), 2)
        self.assertEqual(parse_frame(output[0]).command, CMD_SUB_ADD)
        self.assertEqual(parse_frame(output[1]).command, CMD_WRITE)

    def test_decoder_discards_bad_and_overlong_frames(self) -> None:
        decoder = CobsDecoder()
        self.assertEqual(decoder.feed(b"\x02\x00"), [])
        self.assertEqual(decoder.feed(b"\x01" + b"A" * (MAX_FRAME + 20) + b"\x00"), [])
        valid = build_frame(CMD_SUB_ADD, 9, b"")
        self.assertEqual(decoder.feed(valid), [cobs_decode(valid[:-1])])


class FrameTests(unittest.TestCase):
    def test_little_endian_header_and_payload(self) -> None:
        wire = build_frame(CMD_WRITE, 0x1234, b"abcd")
        raw = cobs_decode(wire[:-1])
        self.assertEqual(raw[:2], bytes([1, CMD_WRITE]))
        self.assertEqual(raw[2:4], b"\x34\x12")
        self.assertEqual(raw[4:6], b"\x04\x00")
        frame = parse_frame(raw)
        self.assertEqual(frame.sequence, 0x1234)
        self.assertEqual(frame.payload, b"abcd")

    def test_rejects_bad_payload_length(self) -> None:
        self.assertIsNone(parse_frame(struct.pack("<BBHH", 1, 0, 0, 20) + b"short"))


class BridgeTests(unittest.TestCase):
    def test_subscribe_payload(self) -> None:
        payload = subscribe_payload({
            "id": 3,
            "address": 0x20001234,
            "size": 1,
            "period": 20,
        })
        self.assertEqual(payload.hex(" "), "03 34 12 00 20 01 14 00")
        with self.assertRaises(ValueError):
            subscribe_payload({"id": 1, "address": 0x20000000, "size": 3, "period": 20})
        with self.assertRaises(ValueError):
            subscribe_payload({"id": 1, "address": 0x20000000, "size": 1, "period": 19})

    def test_write_payload(self) -> None:
        payload = write_payload({
            "address": 0x20001234,
            "size": 1,
            "data_hex": "2a",
        })
        self.assertEqual(payload.hex(" "), "34 12 00 20 01 2a")
        with self.assertRaises(ValueError):
            write_payload({"address": 0x20000000, "size": 2, "data_hex": "2a"})

    def test_command_dispatch(self) -> None:
        bridge = object.__new__(AgentBridge)
        sent = []
        bridge.send = lambda command, payload, request, request_id=None: sent.append(
            (command, payload, request, request_id)
        )
        self.assertTrue(bridge.handle({"command": "hello", "request_id": "h1"}))
        self.assertTrue(bridge.handle({
            "command": "subscribe", "id": 3, "address": 0x20001234,
            "size": 1, "period": 20, "request_id": "s1",
        }))
        self.assertTrue(bridge.handle({
            "command": "write", "address": 0x20001234, "size": 1,
            "data_hex": "2a", "request_id": "w1",
        }))
        self.assertFalse(bridge.handle({"command": "shutdown"}))
        self.assertEqual([item[2] for item in sent], ["hello", "subscribe", "write"])


class IndexTests(unittest.TestCase):
    @staticmethod
    def scalar(name: str = "uint8_t", size: int = 1, encoding: str = "8",
               volatile: bool = False) -> dict:
        target = {
            "kind": "base",
            "name": "unsigned char" if size == 1 else "unsigned int",
            "size": size,
            "encoding": encoding,
            "const": False,
            "volatile": False,
            "target": None,
            "count": None,
            "members": [],
            "error": None,
        }
        typedef = {
            "kind": "typedef",
            "name": name,
            "size": size,
            "encoding": None,
            "const": False,
            "volatile": False,
            "target": target,
            "count": None,
            "members": [],
            "error": None,
        }
        if not volatile:
            return typedef
        return {
            "kind": "qualifier",
            "name": "volatile",
            "size": size,
            "encoding": None,
            "const": False,
            "volatile": True,
            "target": typedef,
            "count": None,
            "members": [],
            "error": None,
        }

    def setUp(self) -> None:
        self.variable = {
            "name": "test",
            "address": 0x20001234,
            "size": 1,
            "type": self.scalar(volatile=True),
            "writable": True,
            "read_only": False,
            "agent_accessible": True,
            "scope": "global",
            "file": "user/src/main.c",
            "line": 27,
        }
        self.index = {
            "schema_version": 1,
            "artifact": "E18.axf",
            "artifact_sha256": "0" * 64,
            "variables": [self.variable],
        }

    def test_type_helpers(self) -> None:
        self.assertEqual(flatten_type(self.variable["type"]), "volatile uint8_t")
        self.assertEqual(scalar_format(self.variable["type"]), "B")
        self.assertEqual(scalar_format(self.scalar("int16_t", 2, "5")), "h")
        self.assertEqual(scalar_format(self.scalar("float", 4, "4")), "f")

    def test_variable_validation(self) -> None:
        self.assertEqual(validate_variable(self.index, self.variable, "<", True), "B")
        self.variable["address"] = 0
        with self.assertRaises(AgentError):
            validate_variable(self.index, self.variable, "<", True)

    def test_write_rejects_read_only_and_overlap(self) -> None:
        self.variable["agent_accessible"] = False
        with self.assertRaises(AgentError):
            validate_variable(self.index, self.variable, "<", True)
        self.variable["agent_accessible"] = True
        self.index["variables"].append({
            **self.variable,
            "name": "other",
            "address": 0x20001234,
            "size": 1,
        })
        with self.assertRaises(AgentError):
            validate_variable(self.index, self.variable, "<", True)

    def test_value_encoding(self) -> None:
        self.assertEqual(encode_value("0x2a", "B", "<"), b"\x2a")
        self.assertEqual(encode_value("-2", "b", "<"), b"\xfe")
        self.assertEqual(encode_value("0x1234", "H", "<"), b"\x34\x12")
        self.assertEqual(decode_value(b"\x34\x12", "H", "<"), 0x1234)
        self.assertEqual(decode_value(encode_value("1.5", "f", "<"), "f", "<"), 1.5)

    def test_select_variable_and_ambiguity(self) -> None:
        self.assertIs(select_variable(self.index, "test"), self.variable)
        self.index["variables"].append({**self.variable, "line": 40})
        with self.assertRaises(AgentError):
            select_variable(self.index, "test")
        self.assertIs(select_variable(self.index, "test", line=27), self.variable)

    def test_elf_endianness_and_index_loading(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            elf = root / "E18.axf"
            elf.write_bytes(b"\x7fELF\x01\x01" + b"\x00" * 26)
            self.assertEqual(read_elf_endianness(elf), "<")
            index_path = root / "address_index.json"
            index_path.write_text(json.dumps(self.index), encoding="utf-8")
            self.assertEqual(load_index(index_path)["schema_version"], 1)

    def test_cli_global_options_before_subcommand(self) -> None:
        args = build_parser().parse_args(["--index", "foo", "list"])
        self.assertEqual(args.command, "list")
        self.assertEqual(str(args.index), "foo")


if __name__ == "__main__":
    unittest.main()
