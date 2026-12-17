#!/usr/bin/env python3
"""Command-line client for the RT1064 variable Agent."""

from __future__ import annotations

import argparse
from collections import deque
import json
from pathlib import Path
import struct
import sys
import time
from typing import Any

import serial

from agent_protocol import (
    CMD_ACK,
    CMD_HELLO,
    CMD_SAMPLE,
    CMD_SUB_ADD,
    CMD_SUB_DEL,
    CMD_WRITE,
    STATUS_NAMES,
    STATUS_OK,
    CobsDecoder,
    Frame,
    build_frame,
    parse_frame,
)


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INDEX = ROOT / "out" / "E18" / "e18_freertos_debug" / "address_index.json"


class AgentError(RuntimeError):
    pass


def load_index(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise AgentError(f"cannot read index {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise AgentError(f"invalid JSON in {path}: {exc}") from exc
    if data.get("schema_version") != 1 or not isinstance(data.get("variables"), list):
        raise AgentError("unsupported address index schema")
    return data


def select_variable(index: dict[str, Any], name: str, file: str | None = None,
                    line: int | None = None) -> dict[str, Any]:
    matches = [v for v in index["variables"] if v.get("name") == name]
    if file:
        matches = [v for v in matches if file.lower() in str(v.get("file", "")).lower()]
    if line is not None:
        matches = [v for v in matches if int(v.get("line") or 0) == line]
    if not matches:
        raise AgentError(f"variable not found: {name}")
    if len(matches) != 1:
        locations = ", ".join(f"{v.get('file')}:{v.get('line')}" for v in matches)
        raise AgentError(f"variable name is ambiguous: {name} ({locations})")
    return matches[0]


def flatten_type(type_info: dict[str, Any] | None) -> str:
    if not type_info:
        return ""
    kind = type_info.get("kind")
    if kind == "qualifier":
        prefix = []
        if type_info.get("const"):
            prefix.append("const")
        if type_info.get("volatile"):
            prefix.append("volatile")
        return " ".join(prefix + [flatten_type(type_info.get("target"))]).strip()
    if kind == "typedef":
        return type_info.get("name") or flatten_type(type_info.get("target"))
    if kind == "pointer":
        return flatten_type(type_info.get("target")) + " *"
    if kind == "array":
        return f"{flatten_type(type_info.get('target'))}[{type_info.get('count') or '?'}]"
    return type_info.get("name") or kind or ""


def scalar_format(type_info: dict[str, Any] | None) -> str:
    current = type_info
    seen: set[int] = set()
    while current and current.get("kind") in ("typedef", "qualifier"):
        identity = id(current)
        if identity in seen:
            raise AgentError("cyclic DWARF type")
        seen.add(identity)
        current = current.get("target")
    if not current or current.get("kind") != "base" or current.get("error"):
        raise AgentError("only scalar base types are supported")

    size = int(current.get("size") or 0)
    name = str(current.get("name") or "").lower()
    encoding = str(current.get("encoding") or "")
    if size not in (1, 2, 4):
        raise AgentError("only 1, 2 and 4 byte scalars are supported")
    if name == "float" or encoding == "4":
        if size != 4:
            raise AgentError("unsupported float size")
        return "f"
    is_float = "float" in name or "double" in name
    if is_float:
        raise AgentError("only 32-bit float is supported")
    is_signed = encoding == "5" or name in {
        "char", "signed char", "short", "short int", "signed short",
        "int", "signed int", "long", "long int",
    }
    is_unsigned = encoding in ("7", "8") or name in {
        "unsigned char", "unsigned short", "unsigned short int",
        "unsigned int", "unsigned long", "unsigned long int",
    }
    if is_signed:
        return {1: "b", 2: "h", 4: "i"}[size]
    if is_unsigned:
        return {1: "B", 2: "H", 4: "I"}[size]
    raise AgentError(f"unsupported scalar type: {flatten_type(type_info)}")


def read_elf_endianness(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            header = stream.read(6)
    except OSError as exc:
        raise AgentError(f"cannot read ELF artifact {path}: {exc}") from exc
    if len(header) < 6 or header[:4] != b"\x7fELF":
        raise AgentError(f"not an ELF file: {path}")
    if header[5] == 1:
        return "<"
    if header[5] == 2:
        return ">"
    raise AgentError(f"unknown ELF byte order: {path}")


def _same_variable(first: dict[str, Any], second: dict[str, Any]) -> bool:
    keys = ("name", "address", "size", "file", "line")
    return all(first.get(key) == second.get(key) for key in keys)


def validate_variable(index: dict[str, Any], variable: dict[str, Any], endian: str,
                      for_write: bool) -> str:
    address = int(variable.get("address") or 0)
    size = int(variable.get("size") or 0)
    if address <= 0:
        raise AgentError("variable has no nonzero direct address")
    if size not in (1, 2, 4):
        raise AgentError("variable size must be 1, 2 or 4 bytes")
    if address % size:
        raise AgentError("variable address is not aligned to its size")
    fmt = scalar_format(variable.get("type"))
    if struct.calcsize(endian + fmt) != size:
        raise AgentError("DWARF type size does not match the variable size")
    if for_write:
        if not variable.get("agent_accessible") or not variable.get("writable"):
            raise AgentError("ELF does not mark this variable as writable")
        start = address
        end = address + size
        for other in index["variables"]:
            if _same_variable(variable, other):
                continue
            other_start = int(other.get("address") or 0)
            other_size = int(other.get("size") or 0)
            if other_size <= 0:
                continue
            if start < other_start + other_size and other_start < end:
                raise AgentError(
                    f"variable range overlaps {other.get('name')} at "
                    f"0x{other_start:08X} ({other_size} bytes)"
                )
    return fmt


def encode_value(text: str, fmt: str, endian: str) -> bytes:
    try:
        value = float(text) if fmt == "f" else int(text, 0)
        return struct.pack(endian + fmt, value)
    except (ValueError, OverflowError, struct.error) as exc:
        raise AgentError(f"value cannot be encoded as {fmt}: {text}") from exc


def decode_value(data: bytes, fmt: str, endian: str) -> Any:
    if len(data) != struct.calcsize(endian + fmt):
        raise AgentError("SAMPLE payload length does not match the indexed variable")
    return struct.unpack(endian + fmt, data)[0]


class AgentSerial:
    def __init__(self, port: str, baudrate: int = 115200, timeout: float = 1.0) -> None:
        self.timeout = timeout
        self.decoder = CobsDecoder()
        self.frames: deque[Frame] = deque()
        self.sequence = 1
        self.serial = serial.Serial(port=port, baudrate=baudrate, timeout=0.05,
                                    write_timeout=1.0)

    def __enter__(self) -> "AgentSerial":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def close(self) -> None:
        self.serial.close()

    def next_sequence(self) -> int:
        sequence = self.sequence
        self.sequence = (self.sequence + 1) & 0xFFFF
        return sequence

    def send(self, command: int, payload: bytes = b"") -> int:
        sequence = self.next_sequence()
        self.serial.write(build_frame(command, sequence, payload))
        self.serial.flush()
        return sequence

    def _fill_frames(self, timeout: float) -> None:
        if timeout <= 0:
            return
        chunk = self.serial.read(1024)
        if not chunk:
            return
        for raw in self.decoder.feed(chunk):
            frame = parse_frame(raw)
            if frame is not None:
                self.frames.append(frame)

    def wait_ack(self, request_command: int, sequence: int,
                 timeout: float | None = None) -> int:
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:
            for index, frame in enumerate(self.frames):
                if (frame.command == CMD_ACK and frame.sequence == sequence and
                        len(frame.payload) >= 2 and frame.payload[0] == request_command):
                    del self.frames[index]
                    return frame.payload[1]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AgentError(
                    f"timeout waiting for {request_command} ACK (sequence {sequence})"
                )
            self._fill_frames(min(0.05, remaining))

    def wait_sample(self, subscription_id: int, timeout: float | None = None,
                    predicate=None) -> Frame:
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:
            for index, frame in enumerate(self.frames):
                if (frame.command == CMD_SAMPLE and len(frame.payload) >= 1 and
                        frame.payload[0] == subscription_id and
                        (predicate is None or predicate(frame))):
                    del self.frames[index]
                    return frame
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AgentError(f"timeout waiting for SAMPLE id {subscription_id}")
            self._fill_frames(min(0.05, remaining))


def _check_ack(status: int, operation: str) -> None:
    if status != STATUS_OK:
        name = STATUS_NAMES.get(status, f"UNKNOWN({status})")
        raise AgentError(f"{operation} failed: {name}")


def _subscription_payload(subscription_id: int, address: int, size: int,
                          period_ms: int) -> bytes:
    if not 0 <= subscription_id <= 0xFF:
        raise AgentError("subscription id must be between 0 and 255")
    if period_ms < 20:
        raise AgentError("sampling period must be at least 20 ms")
    return struct.pack("<BIBH", subscription_id, address, size, period_ms)


def _open_agent(args: argparse.Namespace) -> AgentSerial:
    if not args.port:
        raise AgentError("--port is required for this command")
    return AgentSerial(args.port, args.baud, args.timeout)


def command_list(args: argparse.Namespace) -> int:
    index = load_index(args.index)
    print(f"index: {args.index}")
    print(f"artifact: {index.get('artifact', '')}")
    print(f"sha256: {index.get('artifact_sha256', '')}")
    print("name                 address   size type                         writable file:line")
    for variable in sorted(index["variables"], key=lambda item: str(item.get("name", ""))):
        address = int(variable.get("address") or 0)
        print(
            f"{str(variable.get('name', '')):<20} "
            f"0x{address:08X} {int(variable.get('size') or 0):>4} "
            f"{flatten_type(variable.get('type')):<28} "
            f"{'yes' if variable.get('writable') else 'no':<8} "
            f"{variable.get('file', '')}:{variable.get('line', '')}"
        )
    return 0


def command_hello(args: argparse.Namespace) -> int:
    with _open_agent(args) as agent:
        sequence = agent.send(CMD_HELLO)
        _check_ack(agent.wait_ack(CMD_HELLO, sequence), "HELLO")
    print("HELLO ok (protocol version 1)")
    return 0


def command_watch(args: argparse.Namespace) -> int:
    index = load_index(args.index)
    variable = select_variable(index, args.name, args.file, args.line)
    artifact = Path(index.get("artifact", ""))
    endian = read_elf_endianness(artifact)
    fmt = validate_variable(index, variable, endian, for_write=False)
    address = int(variable["address"])
    size = int(variable["size"])
    payload = _subscription_payload(args.id, address, size, args.period)

    with _open_agent(args) as agent:
        subscribed = False
        try:
            sequence = agent.send(CMD_SUB_ADD, payload)
            _check_ack(agent.wait_ack(CMD_SUB_ADD, sequence), "SUB_ADD")
            subscribed = True
            for _ in range(args.count):
                sample = agent.wait_sample(args.id, timeout=max(args.timeout, args.period / 1000 * 3))
                value = decode_value(sample.payload[1:], fmt, endian)
                print(f"seq={sample.sequence} id={args.id} value={value}")
        finally:
            if subscribed:
                sequence = agent.send(CMD_SUB_DEL, bytes([args.id]))
                _check_ack(agent.wait_ack(CMD_SUB_DEL, sequence), "SUB_DEL")
    return 0


def command_cancel(args: argparse.Namespace) -> int:
    if not 0 <= args.id <= 0xFF:
        raise AgentError("subscription id must be between 0 and 255")
    with _open_agent(args) as agent:
        sequence = agent.send(CMD_SUB_DEL, bytes([args.id]))
        _check_ack(agent.wait_ack(CMD_SUB_DEL, sequence), "SUB_DEL")
    print(f"subscription {args.id} cancelled")
    return 0


def command_write(args: argparse.Namespace) -> int:
    index = load_index(args.index)
    variable = select_variable(index, args.name, args.file, args.line)
    artifact = Path(index.get("artifact", ""))
    endian = read_elf_endianness(artifact)
    fmt = validate_variable(index, variable, endian, for_write=True)
    address = int(variable["address"])
    size = int(variable["size"])
    target = encode_value(args.value, fmt, endian)
    subscription = _subscription_payload(args.id, address, size, args.period)

    with _open_agent(args) as agent:
        subscribed = False
        try:
            sequence = agent.send(CMD_SUB_ADD, subscription)
            _check_ack(agent.wait_ack(CMD_SUB_ADD, sequence), "SUB_ADD")
            subscribed = True
            initial = agent.wait_sample(args.id)
            current = decode_value(initial.payload[1:], fmt, endian)
            target_value = decode_value(target, fmt, endian)
            print(f"index: {args.index}")
            print(f"artifact sha256: {index.get('artifact_sha256', '')}")
            print(f"variable: {args.name} ({flatten_type(variable.get('type'))})")
            print(f"address: 0x{address:08X}")
            print(f"current: {current}")
            print(f"target:  {target_value}")
            if input("Type YES to write: ").strip() != "YES":
                print("write cancelled")
                return 1

            sequence = agent.send(CMD_WRITE, struct.pack("<IB", address, size) + target)
            _check_ack(agent.wait_ack(CMD_WRITE, sequence), "WRITE")
            sample = agent.wait_sample(
                args.id,
                predicate=lambda frame: frame.payload[1:] == target and frame.sequence != initial.sequence,
            )
            verified = decode_value(sample.payload[1:], fmt, endian)
            print(f"verified: {verified} (seq={sample.sequence})")
        finally:
            if subscribed:
                sequence = agent.send(CMD_SUB_DEL, bytes([args.id]))
                _check_ack(agent.wait_ack(CMD_SUB_DEL, sequence), "SUB_DEL")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="RT1064 variable Agent client")
    parser.add_argument("--index", type=Path, default=DEFAULT_INDEX)
    parser.add_argument("--port")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--timeout", type=float, default=1.0)
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("list", help="list indexed variables")

    subparsers.add_parser("hello", help="check the Agent link")

    watch = subparsers.add_parser("watch", help="subscribe and print samples")
    watch.add_argument("name")
    watch.add_argument("--id", type=int, required=True)
    watch.add_argument("--period", type=int, default=20)
    watch.add_argument("--count", type=int, default=5)
    watch.add_argument("--file")
    watch.add_argument("--line", type=int)
    watch.set_defaults(handler=command_watch)

    cancel = subparsers.add_parser("cancel", help="cancel a subscription")
    cancel.add_argument("--id", type=int, required=True)
    cancel.set_defaults(handler=command_cancel)

    write = subparsers.add_parser("write", help="write an indexed variable and verify it")
    write.add_argument("name")
    write.add_argument("value")
    write.add_argument("--id", type=int, required=True)
    write.add_argument("--period", type=int, default=20)
    write.add_argument("--file")
    write.add_argument("--line", type=int)
    write.set_defaults(handler=command_write)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            return command_list(args)
        if args.command == "hello":
            return command_hello(args)
        if args.command == "watch":
            if args.count < 1:
                raise AgentError("--count must be at least 1")
            return command_watch(args)
        if args.command == "cancel":
            return command_cancel(args)
        if args.command == "write":
            return command_write(args)
    except (AgentError, serial.SerialException) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
