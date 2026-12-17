"""Bounded image assembly for Agent v2 and simulated streams."""

from collections import OrderedDict
from dataclasses import dataclass
import struct
import time

GRAY8, BINARY_MSB = 1, 2
IMAGE_HEADER = struct.Struct("<BIQHHHBII")
OVERLAY_HEADER = struct.Struct("<BIH")
FRAME_LIMIT = 256 * 1024
CHUNK_PAYLOAD = 480 - IMAGE_HEADER.size


@dataclass
class Image:
    stream: int
    frame: int
    micros: int
    width: int
    height: int
    stride: int
    format: int
    data: bytes

    def wire(self, device_id):
        identity = device_id.encode()
        return bytes([2, len(identity)]) + identity + IMAGE_HEADER.pack(
            self.stream, self.frame, self.micros, self.width, self.height, self.stride,
            self.format, len(self.data), 0) + self.data


class ImageAssembler:
    def __init__(self):
        self.pending = OrderedDict()
        self.completed = OrderedDict()
        self.drops = 0

    def expire(self, now):
        for key, value in tuple(self.pending.items()):
            if value[0] + 0.2 <= now:
                del self.pending[key]
                self.drops += 1

    def feed(self, payload, now=None):
        now = time.monotonic() if now is None else now
        self.expire(now)
        if len(payload) <= IMAGE_HEADER.size:
            return None
        stream, frame, micros, width, height, stride, format, total, offset = IMAGE_HEADER.unpack_from(payload)
        chunk = payload[IMAGE_HEADER.size:]
        key = (stream, frame)
        minimum = {GRAY8: width, BINARY_MSB: (width + 7) // 8}.get(format)
        if (key in self.completed or minimum is None or not width or not height or stride < minimum or total != stride * height
                or not 0 < total <= FRAME_LIMIT or offset % CHUNK_PAYLOAD or offset >= total
                or len(chunk) != min(CHUNK_PAYLOAD, total - offset)):
            return None
        metadata = (stream, frame, micros, width, height, stride, format, total)
        if key not in self.pending:
            if len(self.pending) >= 2:
                self.pending.popitem(last=False)
                self.drops += 1
            self.pending[key] = (now, metadata, bytearray(total), set())
        _, previous, buffer, blocks = self.pending[key]
        if previous != metadata:
            del self.pending[key]
            self.drops += 1
            return None
        if offset in blocks and buffer[offset:offset + len(chunk)] != chunk:
            del self.pending[key]
            self.drops += 1
            return None
        buffer[offset:offset + len(chunk)] = chunk
        blocks.add(offset)
        if len(blocks) * CHUNK_PAYLOAD < total:
            return None
        del self.pending[key]
        self.completed[key] = now
        if len(self.completed) > 8:
            self.completed.popitem(last=False)
        return Image(*metadata[:-1], bytes(buffer))


def mock_image(micros, frame):
    width, height = 188, 120
    pixels = bytes((x * 255 // (width - 1) + frame * (y % 7)) % 256
                   for y in range(height) for x in range(width))
    return Image(0, frame, micros, width, height, width, GRAY8, pixels)
