"""Registered scalars from a Linux application on the same machine.

A bounded catalog precedes the normal Agent v2 stream on this transport only.
An id maps to a logical 4-byte slot. A native pointer never crosses the socket.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
import os
import socket
import struct

from . import agent_protocol as wire
from .agent_transport import AgentTransport
from .index import FORMAT, PARSER, Variable, digest, validate_index


CATALOG = struct.Struct("<4sH")
ENTRY = struct.Struct("<HBBBBI")
MAX_FIELDS = 256
# Wire type -> (DWARF encoding, fixed width, human-readable C type).
FIELD_TYPES = {
    1: ("unsigned", 1, "uint8_t"), 2: ("signed", 1, "int8_t"),
    3: ("unsigned", 2, "uint16_t"), 4: ("signed", 2, "int16_t"),
    5: ("unsigned", 4, "uint32_t"), 6: ("signed", 4, "int32_t"),
    7: ("float", 4, "float"), 8: ("boolean", 1, "bool"),
}
LOGICAL_ARCH = "EM_SMARTCAR"


async def read_catalog(reader):
    magic, count = CATALOG.unpack(await reader.readexactly(CATALOG.size))
    if magic != b"SCL1" or count > MAX_FIELDS:
        raise ValueError("车控程序的注册表版本或变量数量无效")
    fields, names = {}, set()
    for _ in range(count):
        entry = await reader.readexactly(ENTRY.size)
        key, kind, flags, n, f, line = ENTRY.unpack(entry)
        if (not key or key in fields or kind not in FIELD_TYPES or flags > 1
                or not 1 <= n <= 127 or not 1 <= f <= 127):
            raise ValueError("车控程序的变量编号、类型、访问权限或长度无效")
        name = (await reader.readexactly(n)).decode("utf-8")
        source = (await reader.readexactly(f)).decode("utf-8")
        if (not name.isprintable() or not source.isprintable() or not name.strip() or name in names
                or not source.strip() or source in {".", ".."} or any(c in source for c in "/\\:")):
            raise ValueError("车控程序的变量名称或源文件名无效")
        names.add(name)
        encoding, size, type_name = FIELD_TYPES[kind]
        fields[key] = Variable(
            digest(["linux-agent-v1", key, name, kind])[:32], name, source, source,
            "global", line, key * 4, size, encoding, type_name, ".registered", bool(flags), True,
        )
    return [fields[key] for key in sorted(fields)]


def catalog_index(fields, build_id, endian):
    """Use the normal portable index format, with an explicit logical ABI."""
    if not build_id:
        raise ValueError("同机程序必须提供非零构建标识")
    rows = [asdict(field) for field in fields]
    document = dict(format=FORMAT, parser=PARSER, build_id=build_id,
                    artifact=digest(["SCL1", build_id, endian, rows]),
                    arch=LOGICAL_ARCH, bits=32, endian=endian, variables=rows)
    return validate_index(dict(document, digest=digest(document)))


class LocalSocketTransport(AgentTransport):
    transport = "local_socket"

    def __init__(self, path):
        super().__init__()
        self.path = path
        self.arch = LOGICAL_ARCH
        self.writer = self.reader_task = None
        self.fields = {}
        self.index = None

    async def _open_link(self):
        if not hasattr(asyncio, "open_unix_connection") or not hasattr(socket, "SO_PEERCRED"):
            raise ValueError("同机连接需要支持 Unix socket 和 SO_PEERCRED 的 Linux 系统")
        async with asyncio.timeout(3):
            reader, self.writer = await asyncio.open_unix_connection(self.path)
            sock = self.writer.get_extra_info("socket")
            creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("=iII"))
            _, uid, _ = struct.unpack("=iII", creds)
            if uid != os.geteuid():
                raise PermissionError("车控程序和网关需要使用同一服务账户")
            try:
                fields = await read_catalog(reader)
            except asyncio.IncompleteReadError as exc:
                raise ConnectionError("车控程序注册表未传输完成") from exc
        self.fields = {field.key: field for field in fields}
        self.reader_task = asyncio.create_task(self._read(reader))

    async def _handshake(self):
        await super()._handshake()
        if self.features & (wire.FEATURE_PARAM_FLASH | wire.FEATURE_PARAM_LIST):
            raise ValueError("注册变量模式不支持 MCU 的 Flash 参数命令")
        self.index = catalog_index(self.fields.values(), self.build_id, self.endian)

    def validate_variable(self, variable, write=False):
        if self.fields.get(variable.key) != variable or (write and not variable.writable):
            raise ValueError("变量不在车控程序的注册表内或未开放写入")

    async def _read(self, reader):
        decoder = wire.CobsDecoder()
        try:
            while data := await reader.read(8192):
                self._receive(decoder.feed(data))
        except OSError:
            pass
        finally:
            self._lost()

    async def _send(self, data, *, deadline=None):
        # No await between the session deadline check and queueing this write.
        self.writer.write(data)
        await asyncio.wait_for(self.writer.drain(), 0.25)

    async def _close_link(self):
        if self.reader_task:
            self.reader_task.cancel()
            await asyncio.gather(self.reader_task, return_exceptions=True)
            self.reader_task = None
        if self.writer:
            self.writer.close()
            try:
                await asyncio.wait_for(self.writer.wait_closed(), 0.5)
            except (OSError, TimeoutError):
                pass
            self.writer = None
