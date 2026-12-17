#!/usr/bin/env python3
"""JSON Lines stdio bridge used by the VS Code Agent panel."""

from __future__ import annotations

import argparse
import json
import struct
import sys
import threading
from typing import Any

import serial
from serial.tools import list_ports

from agent_protocol import (
    CMD_ACK,
    CMD_HELLO,
    CMD_SAMPLE,
    CMD_SUB_ADD,
    CMD_SUB_DEL,
    CMD_WRITE,
    PROTOCOL_VERSION,
    STATUS_NAMES,
    CobsDecoder,
    build_frame,
    parse_frame,
    wake_cdc_port,
)


_output_lock = threading.Lock()

# ACK payload carries the command byte it answers; used when the host-side
# sequence lookup fails so the client can still match the response.
ACK_REQUEST_NAMES = {
    CMD_HELLO: "hello",
    CMD_SUB_ADD: "subscribe",
    CMD_SUB_DEL: "unsubscribe",
    CMD_WRITE: "write",
}


def emit(event: str, **fields: Any) -> None:
    message = {"event": event, **fields}
    with _output_lock:
        print(json.dumps(message, ensure_ascii=False), flush=True)


def _integer(command: dict[str, Any], name: str, minimum: int, maximum: int) -> int:
    value = command.get(name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def subscribe_payload(command: dict[str, Any]) -> bytes:
    subscription_id = _integer(command, "id", 0, 0xFF)
    address = _integer(command, "address", 0, 0xFFFFFFFF)
    size = _integer(command, "size", 1, 4)
    period = _integer(command, "period", 20, 0xFFFF)
    if size not in (1, 2, 4):
        raise ValueError("size must be 1, 2 or 4")
    return struct.pack("<BIBH", subscription_id, address, size, period)


def write_payload(command: dict[str, Any]) -> bytes:
    address = _integer(command, "address", 0, 0xFFFFFFFF)
    size = _integer(command, "size", 1, 4)
    if size not in (1, 2, 4):
        raise ValueError("size must be 1, 2 or 4")
    data_hex = command.get("data_hex")
    if not isinstance(data_hex, str):
        raise ValueError("data_hex must be a hexadecimal string")
    try:
        data = bytes.fromhex(data_hex)
    except ValueError as exc:
        raise ValueError("data_hex is not valid hexadecimal") from exc
    if len(data) != size:
        raise ValueError("data_hex length does not match size")
    return struct.pack("<IB", address, size) + data


class AgentBridge:
    def __init__(self, port: str, baudrate: int = 115200) -> None:
        self.serial = serial.Serial(port=port, baudrate=baudrate, timeout=0.05,
                                    write_timeout=1.0)
        wake_cdc_port(self.serial)
        self.decoder = CobsDecoder()
        self.sequence = 1
        self.pending: dict[int, tuple[str, Any]] = {}
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.reader = threading.Thread(target=self._read_loop, name="agent-serial-reader",
                                       daemon=True)

    def start(self) -> None:
        self.reader.start()

    def close(self) -> None:
        self.stop_event.set()
        try:
            self.serial.close()
        except OSError:
            pass
        if self.reader.is_alive():
            self.reader.join(timeout=1.0)

    def send(self, command: int, payload: bytes, request: str,
             request_id: Any = None) -> None:
        with self.lock:
            sequence = self.sequence
            self.sequence = (self.sequence + 1) & 0xFFFF
            self.pending[sequence] = (request, request_id)
            self.serial.write(build_frame(command, sequence, payload))
            self.serial.flush()

    def _read_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                chunk = self.serial.read(1024)
            except (OSError, serial.SerialException) as exc:
                if not self.stop_event.is_set():
                    emit("error", message=f"serial read failed: {exc}")
                break
            if not chunk:
                continue
            for raw in self.decoder.feed(chunk):
                frame = parse_frame(raw)
                if frame is None or frame.version != PROTOCOL_VERSION:
                    continue
                if frame.command == CMD_ACK:
                    if len(frame.payload) < 2:
                        continue
                    with self.lock:
                        request, request_id = self.pending.pop(
                            frame.sequence, (None, None)
                        )
                    status = frame.payload[1]
                    if request is None:
                        request = ACK_REQUEST_NAMES.get(frame.payload[0])
                    emit(
                        "ack",
                        request=request,
                        request_id=request_id,
                        sequence=frame.sequence,
                        status=status,
                        status_name=STATUS_NAMES.get(status, f"UNKNOWN({status})"),
                    )
                elif frame.command == CMD_SAMPLE:
                    if not frame.payload:
                        continue
                    emit(
                        "sample",
                        id=frame.payload[0],
                        sequence=frame.sequence,
                        data_hex=frame.payload[1:].hex(),
                    )

    def handle(self, command: dict[str, Any]) -> bool:
        kind = command.get("command")
        request_id = command.get("request_id")
        if kind == "hello":
            self.send(CMD_HELLO, b"", "hello", request_id)
        elif kind == "subscribe":
            self.send(CMD_SUB_ADD, subscribe_payload(command), "subscribe", request_id)
        elif kind == "unsubscribe":
            subscription_id = _integer(command, "id", 0, 0xFF)
            self.send(CMD_SUB_DEL, bytes([subscription_id]), "unsubscribe", request_id)
        elif kind == "write":
            self.send(CMD_WRITE, write_payload(command), "write", request_id)
        elif kind == "shutdown":
            return False
        else:
            raise ValueError(f"unknown command: {kind}")
        return True


def list_serial_ports() -> list[dict[str, Any]]:
    """Describe every serial port the host can see, for the port picker."""
    ports: list[dict[str, Any]] = []
    for info in list_ports.comports():
        ports.append({
            "device": info.device,
            "name": info.name,
            "description": info.description,
            "hwid": info.hwid,
            "vid": info.vid,
            "pid": info.pid,
            "serial_number": info.serial_number,
            "manufacturer": info.manufacturer,
            "product": info.product,
            "location": info.location,
        })
    ports.sort(key=lambda item: str(item["device"]))
    return ports


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RT1064 Agent stdio bridge")
    parser.add_argument("--port")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--list-ports", action="store_true",
                        help="print the available serial ports as one JSON line and exit")
    args = parser.parse_args(argv)

    if args.list_ports:
        emit("ports", ports=list_serial_ports())
        return 0
    if not args.port:
        parser.error("--port is required unless --list-ports is used")

    try:
        bridge = AgentBridge(args.port, args.baud)
    except (OSError, serial.SerialException) as exc:
        emit("error", message=f"cannot open {args.port}: {exc}")
        return 1

    bridge.start()
    emit("ready", port=args.port, protocol_version=PROTOCOL_VERSION)
    try:
        for line in sys.stdin:
            command: Any = None
            try:
                command = json.loads(line)
                if not isinstance(command, dict):
                    raise ValueError("command must be a JSON object")
                if not bridge.handle(command):
                    break
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                emit("error", message=str(exc),
                     request_id=command.get("request_id") if isinstance(command, dict) else None)
    except KeyboardInterrupt:
        pass
    finally:
        bridge.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
