"""SCSF 样本流协议/缓冲原型回归（纯标准库，无网络、无串口、无真实板子）。

运行（仓库根目录）::

    python -m unittest tests.test_sample_stream -v

覆盖：帧布局与 128-bit var_key、全部标量类型往返、批量/压缩/分片/粘包、
坏 CRC 与重新同步、逐通道缺口占位、显式 GAP 与重复过滤、队列溢出/过期/背压、
时间锚点、会话切换、重连补洞（同实例/种子解码器/清空待发队列）、生命周期、
配置与载荷上限、解压规模限制。
"""

from __future__ import annotations

import math
import random
import struct
import sys
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

import smartcar_debug.sample_stream as ss  # noqa: E402

SESSION_A = "00112233445566778899aabbccddeeff"
SESSION_B = "ffeeddccbbaa99887766554433221100"
# 与 E2E_Host_Edge.md 真机示例同形状的 128-bit（32 hex）变量 key。
KEY_A = "fab1a91c76820e2b1c06b3b385013462"
KEY_B = "26e1f16dd01bcfb9bedc419a3b0e1a2a"
KEY_C = "0123456789abcdef0123456789abcdef"
ANCHOR_MS = 1_700_000_000_000

F32 = ss.SampleType.F32
F64 = ss.SampleType.F64

_FIELD_NAMES = ("magic", "version", "type", "flags", "reserved", "frag_index",
                "frag_count", "session_raw", "source_us", "frame_seq", "body_len")


# ---------------------------------------------------------------------------
# 辅助工具（独立于被测编码器，手工拆/拼帧以校验线格式）
# ---------------------------------------------------------------------------

def sample(channel=1, key=KEY_A, value=1.5, source_us=1000, *,
           value_type=F32, seq=None, generation=0, mcu_seq=None):
    return ss.Sample(channel=channel, var_key=key, value_type=value_type, value=value,
                     source_us=source_us, seq=seq, generation=generation, mcu_seq=mcu_seq)


def make_encoder(session=SESSION_A, *, anchor_source_us=1000, anchor_epoch_ms=ANCHOR_MS,
                 **options):
    """默认关闭压缩以便精确断言分片/长度；需要压缩的用例显式传 compress=True。"""

    options.setdefault("compress", False)
    return ss.StreamEncoder(session, anchor_source_us=anchor_source_us,
                            anchor_epoch_ms=anchor_epoch_ms, **options)


def frame_parts(frame):
    values = dict(zip(_FIELD_NAMES, ss.FRAME_HEADER.unpack_from(frame, 0)))
    body = bytes(frame[ss.FRAME_HEADER_BYTES:len(frame) - ss.FRAME_TRAILER_BYTES])
    return values, body


def build_frame(values, body):
    fields = dict(values)
    fields["body_len"] = len(body)
    data = ss.FRAME_HEADER.pack(*(fields[name] for name in _FIELD_NAMES)) + body
    return data + ss.FRAME_TRAILER.pack(zlib.crc32(data) & 0xFFFFFFFF)


def rewrite_frame(frame, *, mutate=None, body=None):
    values, old_body = frame_parts(frame)
    if mutate:
        values.update(mutate)
    return build_frame(values, old_body if body is None else body)


def frame_types(frames):
    return [frame_parts(frame)[0]["type"] for frame in frames]


def kinds(events):
    return [type(event).__name__ for event in events]


def batches(events):
    return [event for event in events if isinstance(event, ss.SampleBatch)]


def gaps(events):
    return [event for event in events if isinstance(event, ss.GapPlaceholder)]


def samples_of(events):
    return [item for event in batches(events) for item in event.samples]


def decode_frames(frames, decoder=None):
    decoder = decoder or ss.StreamDecoder()
    return decoder.feed(b"".join(frames)), decoder


class FakeClock:
    def __init__(self, now_ms=1000):
        self.now = now_ms

    def __call__(self):
        return self.now

    def advance(self, amount_ms):
        self.now += amount_ms


# ---------------------------------------------------------------------------
# 线格式、常量与 128-bit var_key
# ---------------------------------------------------------------------------

class LayoutTests(unittest.TestCase):
    def test_wire_constants(self):
        self.assertEqual(ss.MAGIC, b"SCSF")
        self.assertEqual(ss.VERSION, 1)
        self.assertEqual(ss.FRAME_HEADER.size, 48)
        self.assertEqual(ss.FRAME_TRAILER.size, 4)
        self.assertEqual(ss.FRAME_OVERHEAD, 52)
        self.assertEqual(ss.BATCH_COUNT.size, 2)
        self.assertEqual(ss.SAMPLE_RECORD.size, 40)
        self.assertEqual(ss.START_BODY.size, 16)
        self.assertEqual(ss.GAP_BODY.size, 32)
        self.assertEqual(ss.END_BODY.size, 1)
        self.assertEqual(ss.MIN_FRAME_BYTES, 52 + 2 + 40 + 1)
        self.assertEqual([int(kind) for kind in ss.SampleType],
                         [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11])
        self.assertEqual(dict(ss.SAMPLE_TYPE_SIZES), {
            ss.SampleType.BOOL: 1, ss.SampleType.I8: 1, ss.SampleType.U8: 1,
            ss.SampleType.I16: 2, ss.SampleType.U16: 2, ss.SampleType.I32: 4,
            ss.SampleType.U32: 4, ss.SampleType.I64: 8, ss.SampleType.U64: 8,
            ss.SampleType.F32: 4, ss.SampleType.F64: 8,
        })
        self.assertEqual(ss.GAP_REASON_CODES["backpressure"], 1)
        self.assertEqual(ss.GAP_REASON_CODES["reconnect"], 3)
        self.assertEqual(ss.END_REASON_CODES, {"normal": 0, "error": 1})

    def test_wire_layout_start_and_batch_fields(self):
        encoder = make_encoder()
        frames = encoder.encode_batch([
            sample(1, KEY_A, 2.5, 1500, generation=7, mcu_seq=42)])
        self.assertEqual(frame_types(frames), [ss.FRAME_START, ss.FRAME_BATCH])

        start = frames[0]
        fields, body = frame_parts(start)
        self.assertEqual(fields["magic"], b"SCSF")
        self.assertEqual(fields["version"], 1)
        self.assertEqual(fields["type"], ss.FRAME_START)
        self.assertEqual(fields["flags"], 0)
        self.assertEqual(fields["reserved"], 0)
        self.assertEqual((fields["frag_index"], fields["frag_count"]), (0, 1))
        self.assertEqual(fields["session_raw"], bytes.fromhex(SESSION_A))
        self.assertEqual(fields["source_us"], 1000)            # 配置的锚点源时间
        self.assertEqual(fields["frame_seq"], 0)
        self.assertEqual(fields["body_len"], 16)
        self.assertEqual(body, struct.pack("<QQ", 1000, ANCHOR_MS))
        self.assertEqual(len(start), 48 + 16 + 4)
        self.assertEqual(struct.unpack("<I", start[-4:])[0],
                         zlib.crc32(start[:-4]) & 0xFFFFFFFF)

        batch = frames[1]
        fields, body = frame_parts(batch)
        self.assertEqual(fields["type"], ss.FRAME_BATCH)
        self.assertEqual((fields["frag_index"], fields["frag_count"]), (0, 1))
        self.assertEqual(fields["frame_seq"], 1)               # 批游标 / batch_id
        self.assertEqual(fields["source_us"], 1500)            # 批内最小 source_us
        self.assertEqual(fields["body_len"], 46)               # 2 + (40 + 4)
        self.assertEqual(struct.unpack_from("<H", body, 0)[0], 1)
        # BATCH body：count(2) 之后是 sample record（手工按偏移核对，防字段错位）。
        self.assertEqual(struct.unpack_from("<H", body, 2)[0], 1)             # channel
        self.assertEqual(body[4], int(F32))                                   # value_type
        self.assertEqual(body[5], 4)                                          # value_size
        self.assertEqual(body[6:22], bytes.fromhex(KEY_A))                    # 16B var_key
        self.assertEqual(struct.unpack_from("<I", body, 22)[0], 7)           # generation
        self.assertEqual(struct.unpack_from("<I", body, 26)[0], 42)          # mcu_seq
        self.assertEqual(struct.unpack_from("<I", body, 30)[0], 0)           # 镜像流 seq
        self.assertEqual(struct.unpack_from("<Q", body, 34)[0], 1500)        # source_us
        self.assertEqual(struct.unpack_from("<f", body, 42)[0], 2.5)         # F32 payload
        self.assertEqual(struct.unpack("<I", batch[-4:])[0],
                         zlib.crc32(batch[:-4]) & 0xFFFFFFFF)

    def test_var_key_helpers_are_128_bit_and_lossless(self):
        raw = bytes.fromhex(KEY_A)
        self.assertEqual(len(raw), 16)
        self.assertEqual(ss.var_key_bytes(KEY_A), raw)
        self.assertEqual(ss.var_key_bytes(KEY_A.upper()), raw)
        self.assertEqual(ss.var_key_bytes(raw), raw)
        self.assertEqual(ss.var_key_bytes(bytearray(raw)), raw)
        self.assertEqual(ss.var_key_text(raw), KEY_A)
        self.assertEqual(ss.var_key_text(KEY_A.upper()), KEY_A)
        # 不能当 u32 截断：只差末 8 个 hex 的两个 key 必须区分。
        other = raw[:12] + bytes.fromhex("00000001")
        self.assertNotEqual(ss.var_key_bytes(KEY_A), ss.var_key_bytes(other.hex()))
        self.assertEqual(ss.var_key_text(other), other.hex())

        for bad in ("", "abc", "z" * 32, KEY_A[:-2], KEY_A + "00", b"short", b"\x00" * 15,
                    b"\x00" * 17):
            with self.assertRaises(ValueError, msg=repr(bad)):
                ss.var_key_bytes(bad)
        with self.assertRaises(TypeError):
            ss.var_key_bytes(123)  # type: ignore[arg-type]

        from_bytes = sample(1, raw, 1.0, 10)
        from_upper = sample(1, KEY_A.upper(), 1.0, 10)
        self.assertEqual(from_bytes.var_key, KEY_A)
        self.assertEqual(from_upper.var_key, KEY_A)
        self.assertIsInstance(from_upper.var_key, str)

    def test_session_id_helpers_and_cli_forms(self):
        raw = bytes.fromhex(SESSION_A)
        self.assertEqual(ss.session_bytes(SESSION_A), raw)
        self.assertEqual(ss.session_bytes(SESSION_A.upper()), raw)
        self.assertEqual(ss.session_bytes(raw), raw)
        self.assertEqual(ss.session_text(raw), SESSION_A)
        self.assertEqual(ss.session_text(SESSION_A.upper()), SESSION_A)
        for bad in ("", "abc", "z" * 32, SESSION_A[:-2], b"short"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                ss.session_bytes(bad)
        with self.assertRaises(TypeError):
            ss.session_bytes(123)  # type: ignore[arg-type]
        self.assertEqual(ss.StreamEncoder(raw).session_id, SESSION_A)
        self.assertEqual(ss.StreamEncoder(SESSION_A.upper()).session_id, SESSION_A)


# ---------------------------------------------------------------------------
# 编码/解码往返
# ---------------------------------------------------------------------------

class RoundTripTests(unittest.TestCase):
    def test_all_scalar_types_roundtrip(self):
        cases = [
            (ss.SampleType.BOOL, [False, True]),
            (ss.SampleType.I8, [-128, 127]),
            (ss.SampleType.U8, [0, 255]),
            (ss.SampleType.I16, [-32768, 32767]),
            (ss.SampleType.U16, [0, 65535]),
            (ss.SampleType.I32, [-(2 ** 31), 2 ** 31 - 1]),
            (ss.SampleType.U32, [0, 2 ** 32 - 1]),
            (ss.SampleType.I64, [-(2 ** 63), 2 ** 63 - 1]),
            (ss.SampleType.U64, [0, 2 ** 64 - 1]),
            (ss.SampleType.F32, [1.5, -0.25]),
            (ss.SampleType.F64, [math.pi, -1e300]),
        ]
        inputs = []
        ordinal = 0
        for index, (value_type, values) in enumerate(cases, start=1):
            key = f"{index:032x}"
            for value in values:
                inputs.append(sample(index, key, value, 1000 + ordinal * 100,
                                     value_type=value_type, generation=5,
                                     mcu_seq=1000 + ordinal))
                ordinal += 1
        encoder = make_encoder()
        frames = encoder.encode_batch(inputs)
        self.assertEqual(frame_types(frames), [ss.FRAME_START, ss.FRAME_BATCH])
        events, decoder = decode_frames(frames)
        self.assertEqual(kinds(events),
                         ["SessionChanged", "SessionStart", "SampleBatch"])
        self.assertEqual(len(batches(events)), 1)
        output = samples_of(events)
        self.assertEqual(len(output), len(inputs))
        for index, (got, want) in enumerate(zip(output, inputs)):
            self.assertEqual(got.channel, want.channel, index)
            self.assertEqual(got.var_key, want.var_key, index)
            self.assertEqual(got.value_type, want.value_type, index)
            self.assertEqual(got.source_us, want.source_us, index)
            self.assertEqual(got.seq, index % 2, index)       # 每通道 2 条：seq 0,1
            self.assertEqual(got.generation, 5, index)
            self.assertEqual(got.mcu_seq, 1000 + index, index)
            if want.value_type is ss.SampleType.F32:
                expected = struct.unpack("<f", struct.pack("<f", float(want.value)))[0]
                self.assertEqual(got.value, expected, index)
            elif want.value_type is ss.SampleType.F64:
                self.assertEqual(got.value, float(want.value), index)
            elif want.value_type is ss.SampleType.BOOL:
                self.assertIs(got.value, want.value, index)
            else:
                self.assertEqual(got.value, want.value, index)
                self.assertIsInstance(got.value, int, index)
        self.assertEqual(decoder.stats.batches, 1)
        self.assertEqual(decoder.stats.samples, len(inputs))
        self.assertEqual(decoder.stats.implicit_gaps, 0)
        self.assertEqual(decoder.stats.payload_errors, 0)
        self.assertEqual(decoder.issues, [])

    def test_nan_and_infinity_are_preserved(self):
        inputs = [
            sample(1, KEY_A, math.nan, 100, value_type=F32),
            sample(1, KEY_A, math.inf, 200, value_type=F32),
            sample(1, KEY_A, -math.inf, 300, value_type=F32),
            sample(2, KEY_B, math.nan, 100, value_type=F64),
            sample(2, KEY_B, -0.0, 200, value_type=F64),
            sample(2, KEY_B, 1e300, 300, value_type=F64),
        ]
        events, decoder = decode_frames(make_encoder().encode_batch(inputs))
        output = samples_of(events)
        self.assertEqual(len(output), 6)
        self.assertTrue(math.isnan(output[0].value))
        self.assertTrue(math.isinf(output[1].value) and output[1].value > 0)
        self.assertTrue(math.isinf(output[2].value) and output[2].value < 0)
        self.assertTrue(math.isnan(output[3].value))
        self.assertEqual(math.copysign(1.0, output[4].value), -1.0)
        self.assertEqual(output[5].value, 1e300)
        self.assertEqual(output[0].value_type, F32)
        self.assertEqual(output[3].value_type, F64)
        self.assertEqual(decoder.stats.payload_errors, 0)

    def test_sample_metadata_and_time_anchor(self):
        inputs = [
            sample(1, KEY_A, 1.25, 5000, generation=7, mcu_seq=100),
            sample(2, KEY_B, -3.5, 5600, generation=9, mcu_seq=101),
            sample(1, KEY_A, 2.25, 6100, generation=7, mcu_seq=102),
        ]
        encoder = make_encoder(anchor_source_us=4000, anchor_epoch_ms=ANCHOR_MS)
        events, decoder = decode_frames(encoder.encode_batch(inputs))
        self.assertEqual(kinds(events),
                         ["SessionChanged", "SessionStart", "SampleBatch"])
        changed, start, batch = events
        self.assertIsNone(changed.previous)
        self.assertEqual(changed.current, SESSION_A)
        self.assertEqual(start.session_id, SESSION_A)
        self.assertFalse(start.repeated)
        self.assertEqual(start.anchor, ss.TimeAnchor(4000, ANCHOR_MS))
        self.assertEqual(decoder.anchor, ss.TimeAnchor(4000, ANCHOR_MS))
        # 与现有 history.py 同一公式：anchor_ms + (source_us - anchor_us) // 1000。
        self.assertEqual(decoder.time_ms(4000), ANCHOR_MS)
        self.assertEqual(decoder.time_ms(6100), ANCHOR_MS + 2)
        self.assertEqual(decoder.time_ms(3999), ANCHOR_MS - 1)
        self.assertEqual(batch.batch_id, 1)
        self.assertEqual(batch.source_us, 5000)
        first, second, third = batch.samples
        self.assertEqual((first.channel, first.var_key, first.source_us, first.seq,
                          first.generation, first.mcu_seq),
                         (1, KEY_A, 5000, 0, 7, 100))
        self.assertEqual((second.channel, second.var_key, second.source_us, second.seq,
                          second.generation, second.mcu_seq),
                         (2, KEY_B, 5600, 0, 9, 101))
        self.assertEqual((third.channel, third.seq, third.generation, third.mcu_seq),
                         (1, 1, 7, 102))
        self.assertEqual(encoder.next_seq, {1: 2, 2: 1})
        self.assertEqual(encoder.anchor, ss.TimeAnchor(4000, ANCHOR_MS))

    def test_mcu_seq_defaults_to_stream_seq_but_explicit_source_metadata_kept(self):
        encoder = make_encoder()
        inputs = [
            sample(1, KEY_A, 1.0, 1000),
            sample(1, KEY_A, 2.0, 1100),
            sample(1, KEY_A, 3.0, 1200, seq=9, generation=3, mcu_seq=77),
            sample(1, KEY_A, 4.0, 1300, seq=10, generation=3),
        ]
        output = samples_of(decode_frames(encoder.encode_batch(inputs))[0])
        self.assertEqual([(item.seq, item.mcu_seq, item.generation) for item in output],
                         [(0, 0, 0), (1, 1, 0), (9, 77, 3), (10, 10, 3)])

    def test_auto_start_anchor_is_min_sample_source(self):
        encoder = ss.StreamEncoder(SESSION_A, anchor_epoch_ms=ANCHOR_MS, compress=False)
        self.assertFalse(encoder.started)
        frames = encoder.encode_batch([
            sample(1, KEY_A, 1.0, 5000),
            sample(1, KEY_A, 2.0, 3000),
        ])
        self.assertTrue(encoder.started)
        self.assertEqual(encoder.anchor, ss.TimeAnchor(3000, ANCHOR_MS))
        events, decoder = decode_frames(frames)
        start = next(event for event in events if isinstance(event, ss.SessionStart))
        self.assertEqual(start.anchor, ss.TimeAnchor(3000, ANCHOR_MS))
        self.assertEqual(decoder.time_ms(3500), ANCHOR_MS)
        self.assertEqual(decoder.time_ms(4500), ANCHOR_MS + 1)

    def test_configured_anchor_wins_over_sample_time(self):
        encoder = make_encoder(anchor_source_us=500, anchor_epoch_ms=ANCHOR_MS)
        events, decoder = decode_frames(encoder.encode_batch([sample(1, KEY_A, 1.0, 5500)]))
        self.assertEqual(decoder.anchor, ss.TimeAnchor(500, ANCHOR_MS))
        self.assertEqual(decoder.time_ms(5500), ANCHOR_MS + 5)
        self.assertEqual(events[1].anchor, ss.TimeAnchor(500, ANCHOR_MS))

    def test_start_explicit_and_idempotent_resend(self):
        encoder = make_encoder()
        first = encoder.start()
        self.assertEqual(len(first), 1)
        events, decoder = decode_frames(first)
        self.assertEqual(kinds(events), ["SessionChanged", "SessionStart"])
        self.assertFalse(events[1].repeated)
        # 重连可重发 START：同 session/同锚点，客户端标 repeated，不触发 SessionChanged。
        repeated = encoder.start()
        again = decoder.feed(b"".join(repeated))
        self.assertEqual(kinds(again), ["SessionStart"])
        self.assertTrue(again[0].repeated)
        self.assertEqual(again[0].anchor, ss.TimeAnchor(1000, ANCHOR_MS))
        self.assertEqual(decoder.stats.session_switches, 0)
        self.assertEqual(decoder.stats.anchor_conflicts, 0)
        # 同一 session 不允许改锚点。
        with self.assertRaises(ss.StreamStateError):
            encoder.start(anchor_source_us=1001)
        with self.assertRaises(ss.StreamStateError):
            encoder.start(anchor_epoch_ms=ANCHOR_MS + 1)
        # 用相同值重发可以。
        same = encoder.start(anchor_source_us=1000, anchor_epoch_ms=ANCHOR_MS)
        self.assertEqual(kinds(decoder.feed(b"".join(same))), ["SessionStart"])

    def test_zero_samples_are_a_noop(self):
        encoder = make_encoder()
        self.assertEqual(encoder.encode_batch([]), [])
        self.assertFalse(encoder.started)
        self.assertEqual(encoder.next_seq, {})
        self.assertEqual(encoder.stats.frames, 0)
        result = encoder.enqueue([])
        self.assertEqual((result.batches, result.samples, result.dropped_batches,
                          result.queued_batches, result.queued_bytes), (0, 0, 0, 0, 0))
        self.assertFalse(encoder.started)
        self.assertEqual(encoder.drain(), [])
        decoder = ss.StreamDecoder()
        self.assertEqual(decoder.feed(b""), [])
        self.assertIsNone(decoder.session_id)
        self.assertIsNone(decoder.anchor)
        self.assertIsNone(decoder.resume_state())
        self.assertEqual(decoder.stats.bytes_in, 0)
        self.assertEqual(decoder.issues, [])

    def test_batch_split_by_sample_count(self):
        encoder = make_encoder(max_batch_samples=3)
        inputs = [sample(1, KEY_A, float(index), 1000 + index * 100) for index in range(10)]
        frames = encoder.encode_batch(inputs)
        batched = [frame for frame in frames if frame_parts(frame)[0]["type"] == ss.FRAME_BATCH]
        self.assertEqual(len(batched), 4)
        self.assertEqual([struct.unpack_from("<H", frame_parts(frame)[1], 0)[0]
                          for frame in batched], [3, 3, 3, 1])
        self.assertEqual([frame_parts(frame)[0]["frame_seq"] for frame in batched],
                         [1, 2, 3, 4])
        events, decoder = decode_frames(frames)
        self.assertEqual(len(batches(events)), 4)
        self.assertEqual([len(batch.samples) for batch in batches(events)], [3, 3, 3, 1])
        output = samples_of(events)
        self.assertEqual([item.seq for item in output], list(range(10)))
        self.assertEqual([item.value for item in output], [float(index) for index in range(10)])
        self.assertEqual(decoder.stats.samples, 10)
        self.assertEqual(decoder.stats.implicit_gaps, 0)

    def test_batch_split_by_uncompressed_bytes(self):
        # F64 record = 40 + 8 = 48 B；2 条 body = 2 + 96 = 98 B，正好不超过 max_batch_bytes。
        encoder = make_encoder(max_batch_bytes=98, max_batch_samples=100,
                               max_frame_bytes=1024)
        inputs = [sample(1, KEY_A, float(index) + 0.5, 1000 + index * 100,
                         value_type=F64, generation=2, mcu_seq=index) for index in range(5)]
        frames = encoder.encode_batch(inputs)
        batch_bodies = [frame_parts(frame)[1] for frame in frames
                        if frame_parts(frame)[0]["type"] == ss.FRAME_BATCH]
        self.assertEqual([struct.unpack_from("<H", body, 0)[0] for body in batch_bodies],
                         [2, 2, 1])
        self.assertTrue(all(len(body) <= 98 for body in batch_bodies))
        events, decoder = decode_frames(frames)
        self.assertEqual([len(batch.samples) for batch in batches(events)], [2, 2, 1])
        self.assertEqual(len(samples_of(events)), 5)
        self.assertEqual(decoder.stats.implicit_gaps, 0)

    def test_stream_sequence_wraps_at_32_bits(self):
        encoder = make_encoder()
        inputs = [
            sample(1, KEY_A, 1.0, 1000, seq=0xFFFFFFFE),
            sample(1, KEY_A, 2.0, 1100, seq=0xFFFFFFFF),
            sample(1, KEY_A, 3.0, 1200),          # 自动：回绕为 0
            sample(1, KEY_A, 4.0, 1300),          # 自动：1
        ]
        output = samples_of(decode_frames(encoder.encode_batch(inputs))[0])
        self.assertEqual([item.seq for item in output], [0xFFFFFFFE, 0xFFFFFFFF, 0, 1])
        self.assertEqual(encoder.next_seq, {1: 2})

    def test_encoder_rejects_explicit_seq_going_backwards(self):
        encoder = make_encoder()
        encoder.encode_batch([sample(1, KEY_A, 1.0, 1000), sample(1, KEY_A, 2.0, 1100)])
        with self.assertRaises(ValueError):
            encoder.encode_batch([sample(1, KEY_A, 3.0, 1200, seq=1)])
        # 失败的调用不改状态。
        self.assertEqual(encoder.next_seq, {1: 2})


# ---------------------------------------------------------------------------
# 分片 / 粘包 / 坏 CRC / 重新同步
# ---------------------------------------------------------------------------

class FramingTests(unittest.TestCase):
    def test_sticky_frames_and_arbitrary_chunk_boundaries(self):
        encoder = make_encoder()
        frames = []
        for batch_index in range(3):
            frames.extend(encoder.encode_batch([
                sample(1, KEY_A, float(batch_index) + 0.25, 1000 + batch_index * 1000 + i * 10)
                for i in range(4)]))
        stream = b"".join(frames)
        whole_events, whole_decoder = decode_frames(frames)

        bytewise_decoder = ss.StreamDecoder()
        bytewise_events = []
        for byte in stream:
            bytewise_events.extend(bytewise_decoder.feed(bytes([byte])))

        chunked_decoder = ss.StreamDecoder()
        chunked_events = []
        position = 0
        sizes = [1, 3, 7, 2, 31, 5, 64, 1, 13, 4]
        index = 0
        while position < len(stream):
            size = sizes[index % len(sizes)]
            chunked_events.extend(chunked_decoder.feed(stream[position:position + size]))
            position += size
            index += 1

        self.assertEqual(bytewise_events, whole_events)
        self.assertEqual(chunked_events, whole_events)
        self.assertEqual(kinds(whole_events), ["SessionChanged", "SessionStart"] +
                         ["SampleBatch"] * 3)
        self.assertEqual(len(samples_of(whole_events)), 12)
        for decoder in (whole_decoder, bytewise_decoder, chunked_decoder):
            self.assertEqual(decoder.buffered_bytes, 0)
            self.assertEqual(decoder.stats.crc_errors, 0)
            self.assertEqual(decoder.stats.samples, 12)
            self.assertEqual(decoder.stats.bytes_in, len(stream))
            self.assertEqual(decoder.issues, [])

    def test_truncated_frame_buffers_until_last_byte_arrives(self):
        encoder = make_encoder()
        start = encoder.start()
        batch = encoder.encode_batch([sample(1, KEY_A, 1.5, 1000)])
        self.assertEqual(len(batch), 1)
        decoder = ss.StreamDecoder()
        self.assertEqual(kinds(decoder.feed(b"".join(start))),
                         ["SessionChanged", "SessionStart"])
        self.assertEqual(decoder.feed(batch[0][:-1]), [])
        self.assertEqual(decoder.buffered_bytes, len(batch[0]) - 1)
        self.assertEqual(decoder.stats.crc_errors, 0)
        events = decoder.feed(batch[0][-1:])
        self.assertEqual(kinds(events), ["SampleBatch"])
        self.assertEqual(decoder.buffered_bytes, 0)

    def test_fragmentation_roundtrip_and_shared_frame_seq(self):
        # 容量 = 256 - 52 = 204；12 条 F64 记录 body = 2 + 12*48 = 578 → 3 个分片。
        encoder = make_encoder(max_frame_bytes=256, compress=False, max_batch_samples=100)
        inputs = [sample(1, KEY_A, float(index) + 0.5, 2000 + index * 100,
                         value_type=F64, generation=4, mcu_seq=50 + index)
                  for index in range(12)]
        frames = encoder.encode_batch(inputs)
        self.assertEqual(frame_types(frames),
                         [ss.FRAME_START, ss.FRAME_BATCH, ss.FRAME_BATCH, ss.FRAME_BATCH])
        parts = [frame_parts(frame)[0] for frame in frames[1:]]
        self.assertEqual([part["frag_index"] for part in parts], [0, 1, 2])
        self.assertEqual([part["frag_count"] for part in parts], [3, 3, 3])
        self.assertEqual({part["frame_seq"] for part in parts}, {1})
        self.assertEqual({part["source_us"] for part in parts}, {2000})
        self.assertTrue(all(len(frame) <= 256 for frame in frames))
        self.assertEqual(encoder.stats.batches, 1)
        self.assertEqual(encoder.stats.samples, 12)

        events, decoder = decode_frames(frames)
        self.assertEqual(kinds(events), ["SessionChanged", "SessionStart", "SampleBatch"])
        output = samples_of(events)
        self.assertEqual(len(output), 12)
        self.assertEqual([item.seq for item in output], list(range(12)))
        self.assertEqual([item.mcu_seq for item in output], list(range(50, 62)))
        self.assertEqual(batches(events)[0].batch_id, 1)
        self.assertEqual(batches(events)[0].source_us, 2000)
        self.assertEqual(decoder.stats.fragment_frames, 3)
        self.assertEqual(decoder.stats.incomplete_frames, 0)
        self.assertEqual(decoder.inflight_fragments, 0)
        self.assertEqual(decoder.stats.implicit_gaps, 0)

    def test_fragmented_batches_survive_sticky_and_bytewise_feeds(self):
        encoder = make_encoder(max_frame_bytes=256, compress=False, max_batch_samples=8)
        inputs = [sample(1, KEY_A, float(index), 1000 + index * 10) for index in range(20)]
        frames = encoder.encode_batch(inputs)
        batch_frames = [frame for frame in frames
                        if frame_parts(frame)[0]["type"] == ss.FRAME_BATCH]
        self.assertGreater(len(batch_frames), 3)
        fragmented_headers = [frame_parts(frame)[0] for frame in batch_frames
                              if frame_parts(frame)[0]["frag_count"] > 1]
        # 每个多分片 BATCH 的全部帧（frag_count>1 的那些帧）都会被解码器按片计数。
        expected_fragments = len(fragmented_headers)
        self.assertGreater(expected_fragments, 0)
        stream = b"".join(frames)

        whole, whole_decoder = decode_frames(frames)
        bytewise_decoder = ss.StreamDecoder()
        bytewise = []
        for byte in stream:
            bytewise.extend(bytewise_decoder.feed(bytes([byte])))
        self.assertEqual(bytewise, whole)
        self.assertEqual(len(samples_of(whole)), 20)
        self.assertEqual([item.seq for item in samples_of(whole)], list(range(20)))
        for decoder in (whole_decoder, bytewise_decoder):
            self.assertEqual(decoder.stats.fragment_frames, expected_fragments)
            self.assertEqual(decoder.stats.incomplete_frames, 0)
            self.assertEqual(decoder.stats.implicit_gaps, 0)
            self.assertEqual(decoder.buffered_bytes, 0)

    def test_compressed_and_fragmented_batch_roundtrip(self):
        # 1000 条重复 F32：zlib 可显著缩小，但压缩载荷仍大于 1 帧容量 → 压缩+分片同时发生。
        encoder = make_encoder(max_frame_bytes=4096, compress=True,
                               compression_min_bytes=16, max_batch_samples=2048)
        inputs = [sample(1, KEY_A, 2.5, 1000 + index * 10, generation=1, mcu_seq=index)
                  for index in range(1000)]
        frames = encoder.encode_batch(inputs)
        batch_frames = [frame for frame in frames
                        if frame_parts(frame)[0]["type"] == ss.FRAME_BATCH]
        self.assertGreater(len(batch_frames), 1)
        headers = [frame_parts(frame)[0] for frame in batch_frames]
        self.assertTrue(all(header["flags"] & ss.FLAG_COMPRESSED for header in headers))
        self.assertTrue(all(header["frag_count"] == len(batch_frames) for header in headers))
        self.assertTrue(all(len(frame) <= 4096 for frame in frames))
        # 压缩后确实比原始 body 小（原始 body = 2 + 1000*44）。
        compressed_payload = b"".join(frame_parts(frame)[1] for frame in batch_frames)
        self.assertLess(len(compressed_payload), 2 + 1000 * 44)

        events, decoder = decode_frames(frames)
        self.assertEqual(kinds(events), ["SessionChanged", "SessionStart", "SampleBatch"])
        self.assertEqual(len(samples_of(events)), 1000)
        self.assertTrue(all(item.value == 2.5 for item in samples_of(events)))
        self.assertEqual(decoder.stats.payload_errors, 0)
        self.assertEqual(decoder.stats.incomplete_frames, 0)
        self.assertEqual(decoder.stats.samples, 1000)
        self.assertEqual(encoder.stats.batches, 1)

    def test_incompressible_batch_is_sent_raw(self):
        rng = random.Random(20261216)
        key = bytes(rng.getrandbits(8) for _ in range(16))
        item = ss.Sample(channel=1, var_key=key, value_type=F64,
                         value=rng.uniform(-1e9, 1e9), source_us=rng.getrandbits(63),
                         generation=rng.getrandbits(32), mcu_seq=rng.getrandbits(32))
        # 单条高熵记录：zlib 压缩后反而更大，编码器必须回退为原始 body 且 flags=0。
        encoder = make_encoder(compress=True, compression_min_bytes=0)
        frames = encoder.encode_batch([item])
        batch_frames = [frame for frame in frames
                        if frame_parts(frame)[0]["type"] == ss.FRAME_BATCH]
        self.assertEqual(len(batch_frames), 1)
        self.assertEqual(frame_parts(batch_frames[0])[0]["flags"] & ss.FLAG_COMPRESSED, 0)
        self.assertEqual(frame_parts(batch_frames[0])[0]["body_len"], 2 + 40 + 8)
        self.assertEqual(frame_parts(batch_frames[0])[0]["flags"], 0)
        output = samples_of(decode_frames(frames)[0])
        self.assertEqual(len(output), 1)
        self.assertEqual(output[0].value, item.value)
        self.assertEqual(output[0].var_key, item.var_key)
        self.assertEqual(output[0].generation, item.generation)
        self.assertEqual(output[0].mcu_seq, item.mcu_seq)

    def test_bad_crc_drops_frame_and_next_batch_reports_sequence_gap(self):
        encoder = make_encoder()
        start = encoder.start()
        baseline = encoder.encode_batch([sample(1, KEY_A, float(i), 500 + i * 100,
                                                generation=6, mcu_seq=i) for i in range(2)])
        lost = encoder.encode_batch([sample(1, KEY_A, float(i), 1000 + i * 100,
                                            generation=6, mcu_seq=10 + i) for i in range(5)])
        following = encoder.encode_batch([sample(1, KEY_A, float(i), 2000 + i * 100,
                                                 generation=6, mcu_seq=20 + i) for i in range(5)])
        self.assertEqual((len(baseline), len(lost), len(following)), (1, 1, 1))
        corrupt = bytearray(lost[0])
        corrupt[len(corrupt) // 2] ^= 0x01
        decoder = ss.StreamDecoder()
        events = decoder.feed(b"".join(start + baseline + [bytes(corrupt)] + following))
        self.assertEqual(kinds(events),
                         ["SessionChanged", "SessionStart", "SampleBatch",
                          "GapPlaceholder", "SampleBatch"])
        gap = gaps(events)[0]
        self.assertEqual((gap.channel, gap.var_key, gap.from_seq, gap.to_seq, gap.count,
                          gap.reason, gap.reason_code, gap.source, gap.generation),
                         (1, KEY_A, 2, 6, 5, "missing", 0, "sequence", 6))
        self.assertEqual(gap.detected_source_us, 2000)   # 触发样本时间，不是缺失样本时间
        self.assertEqual([item.seq for item in samples_of(events)],
                         [0, 1, 7, 8, 9, 10, 11])
        self.assertEqual([item.mcu_seq for item in samples_of(events)],
                         [0, 1, 20, 21, 22, 23, 24])
        self.assertEqual(decoder.stats.crc_errors, 1)
        self.assertEqual(decoder.stats.bytes_discarded, len(corrupt))
        self.assertEqual(decoder.stats.frames_ok, 3)     # START + baseline + following
        self.assertEqual(decoder.stats.batches, 2)
        self.assertEqual(decoder.stats.samples, 7)
        self.assertEqual(decoder.stats.implicit_gaps, 1)
        self.assertEqual(decoder.stats.payload_errors, 0)
        self.assertTrue(any(issue.kind == "crc" for issue in decoder.issues))

        # 后续帧继续按同一期望（12 起）解析，无额外缺口。
        third = encoder.encode_batch([sample(1, KEY_A, float(i), 3000 + i * 100,
                                             generation=6, mcu_seq=30 + i) for i in range(3)])
        more = decoder.feed(b"".join(third))
        self.assertEqual(kinds(more), ["SampleBatch"])
        self.assertEqual([item.seq for item in more[0].samples], [12, 13, 14])
        self.assertEqual(decoder.stats.implicit_gaps, 1)

    def test_corrupt_crc_only_in_trailer_is_rejected(self):
        frames = make_encoder().encode_batch([sample(1, KEY_A, 1.5, 1000)])
        corrupt = bytearray(frames[1])
        corrupt[-1] ^= 0x80
        decoder = ss.StreamDecoder()
        events = decoder.feed(frames[0] + bytes(corrupt))
        self.assertEqual(kinds(events), ["SessionChanged", "SessionStart"])
        self.assertEqual(decoder.stats.crc_errors, 1)
        self.assertEqual(decoder.stats.samples, 0)

    def test_garbage_prefix_and_between_frames_are_skipped(self):
        encoder = make_encoder()
        frames = encoder.encode_batch([sample(1, KEY_A, 1.0, 1000)])
        frames += encoder.encode_batch([sample(1, KEY_A, 2.0, 1100)])
        prefix = b"noise!"
        garbage = b"xyz-not-a-frame"
        stream = prefix + frames[0] + frames[1] + garbage + frames[2]
        decoder = ss.StreamDecoder()
        events = decoder.feed(stream)
        self.assertEqual(kinds(events),
                         ["SessionChanged", "SessionStart", "SampleBatch", "SampleBatch"])
        self.assertEqual([item.value for item in samples_of(events)], [1.0, 2.0])
        self.assertEqual(decoder.stats.crc_errors, 0)
        self.assertEqual(decoder.stats.bytes_discarded, len(prefix) + len(garbage))
        self.assertGreaterEqual(decoder.stats.resync_events, 2)
        self.assertTrue(all(issue.kind == "resync" for issue in decoder.issues))
        self.assertEqual(decoder.buffered_bytes, 0)

    def test_bad_magic_resyncs_to_following_frame(self):
        encoder = make_encoder()
        frames = encoder.encode_batch([sample(1, KEY_A, 1.5, 1000)])
        frames += encoder.encode_batch([sample(1, KEY_A, 2.5, 1100)])
        bad_start = bytearray(frames[0])
        bad_start[0] ^= 0xFF
        decoder = ss.StreamDecoder()
        events = decoder.feed(bytes(bad_start) + frames[1] + frames[2])
        self.assertEqual(kinds(events), ["SessionChanged", "SampleBatch", "SampleBatch"])
        self.assertEqual(decoder.stats.header_errors, 0)
        self.assertEqual(decoder.stats.resync_events, 1)
        self.assertEqual(decoder.stats.bytes_discarded, len(frames[0]))
        self.assertEqual(len(samples_of(events)), 2)
        self.assertIsNone(decoder.anchor)       # START 被丢，锚点未知；样本仍可收
        self.assertIsNone(decoder.time_ms(1000))

    def test_bad_version_resyncs_to_following_frame(self):
        encoder = make_encoder()
        frames = encoder.encode_batch([sample(1, KEY_A, 1.5, 1000)])
        frames += encoder.encode_batch([sample(1, KEY_A, 2.5, 1100)])
        bad_start = rewrite_frame(frames[0], mutate={"version": 2})
        decoder = ss.StreamDecoder()
        events = decoder.feed(bad_start + frames[2])
        self.assertEqual(kinds(events), ["SessionChanged", "SampleBatch"])
        self.assertEqual(decoder.stats.header_errors, 1)
        self.assertEqual(decoder.stats.bytes_discarded, len(bad_start))
        self.assertEqual(len(samples_of(events)), 1)
        self.assertEqual(decoder.stats.samples, 1)
        # 第一帧被丢后首个有效样本是 seq=1：新解码器把它当基线，不凭猜测补 0 号缺口。
        self.assertEqual([item.seq for item in samples_of(events)], [1])

    def test_crc_valid_but_illegal_logical_fields_are_rejected(self):
        encoder = make_encoder()
        frames = encoder.encode_batch([sample(1, KEY_A, 1.5, 1000)])
        frames += encoder.encode_batch([sample(1, KEY_A, 2.5, 1100)])
        # 非法 flags（保留位）
        bad_flags = rewrite_frame(frames[1], mutate={"flags": 0x80})
        # 非法 type
        bad_type = rewrite_frame(frames[1], mutate={"type": 99})
        decoder = ss.StreamDecoder()
        events = decoder.feed(frames[0] + bad_flags + bad_type + frames[2])
        self.assertEqual(kinds(events), ["SessionChanged", "SessionStart", "SampleBatch"])
        self.assertEqual(decoder.stats.protocol_errors, 2)
        self.assertEqual([item.value for item in samples_of(events)], [2.5])
        self.assertEqual(len(decoder.issues), 2)
        self.assertTrue(all(issue.kind == "protocol" for issue in decoder.issues))

    def test_compressed_flag_on_plain_batch_is_payload_error(self):
        encoder = make_encoder()
        frames = encoder.encode_batch([sample(1, KEY_A, 1.5, 1000)])
        frames += encoder.encode_batch([sample(1, KEY_A, 2.5, 1100)])
        lying = rewrite_frame(frames[1], mutate={"flags": ss.FLAG_COMPRESSED})
        decoder = ss.StreamDecoder()
        events = decoder.feed(frames[0] + lying + frames[2])
        # 坏批未建立序号状态；下一批首样本 seq=1 作为基线（不凭空报 0 号缺口）。
        self.assertEqual(kinds(events), ["SessionChanged", "SessionStart", "SampleBatch"])
        self.assertEqual(decoder.stats.payload_errors, 1)
        self.assertTrue(any(issue.kind == "payload" for issue in decoder.issues))
        self.assertEqual([item.value for item in samples_of(events)], [2.5])
        self.assertEqual([item.seq for item in samples_of(events)], [1])

    def test_zero_count_batch_body_is_rejected_without_state_change(self):
        encoder = make_encoder()
        frames = encoder.encode_batch([sample(1, KEY_A, 1.5, 1000)])
        frames += encoder.encode_batch([sample(1, KEY_A, 2.5, 1100)])
        fields, _body = frame_parts(frames[1])
        empty_batch = build_frame(fields, struct.pack("<H", 0))
        decoder = ss.StreamDecoder()
        events = decoder.feed(frames[0] + empty_batch + frames[2])
        self.assertEqual(kinds(events), ["SessionChanged", "SessionStart", "SampleBatch"])
        self.assertEqual(decoder.stats.payload_errors, 1)
        self.assertEqual(decoder.stats.samples, 1)
        self.assertEqual([item.seq for item in samples_of(events)], [1])

    def test_lost_fragment_reports_fragment_lost_and_sequence_gap(self):
        # 容量 = 512 - 52 = 460。
        encoder = make_encoder(max_frame_bytes=512, compress=False, max_batch_samples=100)
        frames = encoder.encode_batch([sample(1, KEY_A, float(i), 1000 + i * 10)
                                       for i in range(5)])                 # 1 个 BATCH 帧
        fragmented = encoder.encode_batch([sample(1, KEY_A, float(i), 2000 + i * 10,
                                                  value_type=F64, generation=8,
                                                  mcu_seq=100 + i) for i in range(20)])
        tail = encoder.encode_batch([sample(1, KEY_A, float(i), 3000 + i * 10,
                                            generation=8, mcu_seq=200 + i) for i in range(5)])
        frag_frames = [frame for frame in fragmented
                       if frame_parts(frame)[0]["type"] == ss.FRAME_BATCH]
        self.assertEqual(len(frag_frames), 3)
        self.assertEqual(frame_parts(frag_frames[0])[0]["frag_count"], 3)
        # 丢中间分片：只喂 frag0、frag2，再喂下一逻辑帧（tail）。
        stream = frames[0] + frames[1] + frag_frames[0] + frag_frames[2] + b"".join(tail)
        decoder = ss.StreamDecoder()
        events = decoder.feed(stream)
        self.assertEqual(kinds(events),
                         ["SessionChanged", "SessionStart", "SampleBatch", "FragmentLost",
                          "GapPlaceholder", "SampleBatch"])
        lost = next(event for event in events if isinstance(event, ss.FragmentLost))
        self.assertEqual((lost.frame_seq, lost.received_fragments, lost.fragment_count),
                         (2, 2, 3))
        gap = gaps(events)[0]
        self.assertEqual((gap.channel, gap.from_seq, gap.to_seq, gap.count,
                          gap.source, gap.reason, gap.generation),
                         (1, 5, 24, 20, "sequence", "missing", 8))
        output = samples_of(events)
        self.assertEqual([item.seq for item in output], [0, 1, 2, 3, 4, 25, 26, 27, 28, 29])
        self.assertEqual(decoder.stats.incomplete_frames, 1)
        self.assertEqual(decoder.stats.fragment_frames, 2)
        self.assertEqual(decoder.inflight_fragments, 0)
        self.assertEqual(decoder.stats.implicit_gaps, 1)
        self.assertEqual(decoder.stats.samples, 10)


# ---------------------------------------------------------------------------
# 缺口检测、显式 GAP、重复/迟到样本
# ---------------------------------------------------------------------------

class GapDetectionTests(unittest.TestCase):
    def test_lost_middle_batch_emits_gap_placeholder(self):
        encoder = make_encoder()
        batches_frames = []
        for batch_index in range(3):
            batches_frames.append(encoder.encode_batch([
                sample(1, KEY_A, float(batch_index * 10 + i), 1000 + batch_index * 1000 + i * 100,
                       generation=3, mcu_seq=100 + batch_index * 10 + i) for i in range(5)]))
        # batches_frames[0] 是 [START, Batch0]，1/2 是 [Batch1]/[Batch2]。
        stream = b"".join(batches_frames[0] + batches_frames[2])   # 丢掉 Batch1 (seq 5..9)
        decoder = ss.StreamDecoder()
        events = decoder.feed(stream)
        self.assertEqual(kinds(events),
                         ["SessionChanged", "SessionStart", "SampleBatch",
                          "GapPlaceholder", "SampleBatch"])
        gap = gaps(events)[0]
        self.assertEqual((gap.session_id, gap.channel, gap.var_key, gap.from_seq, gap.to_seq,
                          gap.count, gap.reason, gap.reason_code, gap.source, gap.generation),
                         (SESSION_A, 1, KEY_A, 5, 9, 5, "missing", 0, "sequence", 3))
        # 检测提示时间是触发样本（下一批第一条）的 source_us，而非缺失区间。
        self.assertEqual(gap.detected_source_us, 3000)
        output = samples_of(events)
        self.assertEqual([item.seq for item in output], [0, 1, 2, 3, 4, 10, 11, 12, 13, 14])
        self.assertEqual([item.mcu_seq for item in output],
                         [100, 101, 102, 103, 104, 120, 121, 122, 123, 124])
        self.assertEqual(decoder.stats.implicit_gaps, 1)
        self.assertEqual(decoder.stats.explicit_gaps, 0)
        self.assertEqual(decoder.stats.samples, 10)
        self.assertEqual(decoder.stats.batches, 2)

    def test_lost_batch_emits_gap_per_interleaved_channel(self):
        encoder = make_encoder()
        frames = []
        for batch_index in range(3):
            values = []
            for item_index in range(4):
                values.append(sample(1, KEY_A, float(batch_index * 10 + item_index),
                                     1000 + batch_index * 1000 + item_index * 10,
                                     generation=2, mcu_seq=10 + batch_index * 10 + item_index))
                values.append(sample(2, KEY_B, float(batch_index * 10 + item_index) + 0.5,
                                     1000 + batch_index * 1000 + item_index * 10,
                                     generation=2, mcu_seq=10 + batch_index * 10 + item_index))
            frames.append(encoder.encode_batch(values))
        stream = b"".join(frames[0] + frames[2])
        events, decoder = decode_frames([stream])
        gap_events = gaps(events)
        self.assertEqual(len(gap_events), 2)
        self.assertEqual([(gap.channel, gap.var_key, gap.from_seq, gap.count)
                          for gap in gap_events],
                         [(1, KEY_A, 4, 4), (2, KEY_B, 4, 4)])
        self.assertTrue(all(gap.source == "sequence" and gap.reason == "missing"
                            for gap in gap_events))
        self.assertEqual([item.seq for item in samples_of(events) if item.channel == 1],
                         [0, 1, 2, 3, 8, 9, 10, 11])
        self.assertEqual([item.seq for item in samples_of(events) if item.channel == 2],
                         [0, 1, 2, 3, 8, 9, 10, 11])
        self.assertEqual(decoder.stats.implicit_gaps, 2)

    def test_skip_advances_next_seq_and_explicit_gap_prevents_implicit_gap(self):
        encoder = make_encoder()
        first = encoder.encode_batch([sample(1, KEY_A, float(i), 1000 + i * 100,
                                             generation=4, mcu_seq=10 + i) for i in range(5)])
        skipped = encoder.skip(1, 3, reason="upstream_gap", generation=4)
        self.assertEqual(frame_types(skipped), [ss.FRAME_GAP])
        self.assertEqual(encoder.next_seq, {1: 8})
        tail = encoder.encode_batch([sample(1, KEY_A, float(i), 3000 + i * 100,
                                            generation=4) for i in range(3)])
        self.assertEqual([frame_parts(frame)[0]["frame_seq"] for frame in tail], [3])

        gap_fields, gap_body = frame_parts(skipped[0])
        self.assertEqual(gap_fields["source_us"], 1400)  # 最后已知 source_us 提示
        self.assertEqual(ss.GAP_BODY.unpack(gap_body),
                         (1, ss.GAP_REASON_CODES["upstream_gap"], 0, 4,
                          bytes.fromhex(KEY_A), 5, 3))

        events, decoder = decode_frames(first + skipped + tail)
        self.assertEqual(kinds(events),
                         ["SessionChanged", "SessionStart", "SampleBatch",
                          "GapPlaceholder", "SampleBatch"])
        gap = gaps(events)[0]
        self.assertEqual((gap.channel, gap.var_key, gap.generation, gap.from_seq, gap.to_seq,
                          gap.count, gap.reason, gap.reason_code, gap.source),
                         (1, KEY_A, 4, 5, 7, 3, "upstream_gap",
                          ss.GAP_REASON_CODES["upstream_gap"], "explicit"))
        self.assertEqual([item.seq for item in samples_of(events)],
                         [0, 1, 2, 3, 4, 8, 9, 10])
        self.assertEqual(decoder.stats.implicit_gaps, 0)
        self.assertEqual(decoder.stats.explicit_gaps, 1)
        self.assertEqual(decoder.stats.duplicate_gap_frames, 0)

    def test_skip_before_start_emits_start_then_gap(self):
        encoder = make_encoder()
        frames = encoder.skip(1, 2, reason="upstream_gap", var_key=KEY_A, generation=5)
        self.assertEqual(frame_types(frames), [ss.FRAME_START, ss.FRAME_GAP])
        events, decoder = decode_frames(frames)
        self.assertEqual(kinds(events),
                         ["SessionChanged", "SessionStart", "GapPlaceholder"])
        gap = gaps(events)[0]
        self.assertEqual((gap.from_seq, gap.to_seq, gap.count, gap.source,
                          gap.reason, gap.generation, gap.var_key),
                         (0, 1, 2, "explicit", "upstream_gap", 5, KEY_A))
        # seq 0..1 被 skip；后续自动 seq 从 2 开始，显式 GAP 已推进期望，不应再报隐式缺口。
        tail = encoder.encode_batch([sample(1, KEY_A, 9.0, 1500, generation=5)])
        more = decoder.feed(b"".join(tail))
        self.assertEqual(kinds(more), ["SampleBatch"])
        self.assertEqual(more[0].samples[0].seq, 2)
        self.assertEqual(decoder.stats.implicit_gaps, 0)
        self.assertEqual(decoder.stats.explicit_gaps, 1)

    def test_gap_for_already_allocated_range_and_duplicate_gap(self):
        encoder = make_encoder()
        start = encoder.start()
        lost = encoder.encode_batch([sample(1, KEY_A, float(i), 1000 + i * 100,
                                            generation=7, mcu_seq=10 + i) for i in range(5)])
        del lost  # 模拟已分配 seq 0..4 的帧在发送前被丢弃
        gap_frame = encoder.gap(1, 0, 5, reason="backpressure", generation=7)
        tail = encoder.encode_batch([sample(1, KEY_A, float(i), 2000 + i * 100,
                                            generation=7) for i in range(5)])
        self.assertEqual([frame_parts(frame)[0]["frame_seq"] for frame in tail], [3])
        decoder = ss.StreamDecoder()
        events = decoder.feed(b"".join(start + gap_frame + tail))
        self.assertEqual(kinds(events),
                         ["SessionChanged", "SessionStart", "GapPlaceholder", "SampleBatch"])
        gap = gaps(events)[0]
        self.assertEqual((gap.from_seq, gap.to_seq, gap.count, gap.reason, gap.source,
                          gap.var_key, gap.generation),
                         (0, 4, 5, "backpressure", "explicit", KEY_A, 7))
        self.assertEqual([item.seq for item in samples_of(events)], [5, 6, 7, 8, 9])
        self.assertEqual(decoder.stats.implicit_gaps, 0)
        # 重复的 GAP 帧完全落在已覆盖区间：不重复 emit，只计数。
        again = decoder.feed(b"".join(gap_frame))
        self.assertEqual(again, [])
        self.assertEqual(decoder.stats.duplicate_gap_frames, 1)
        self.assertEqual(decoder.stats.explicit_gaps, 1)

    def test_explicit_gap_partial_overlap_is_trimmed(self):
        encoder = make_encoder()
        start = encoder.start()
        first = encoder.encode_batch([sample(1, KEY_A, float(i), 1000 + i * 100,
                                             mcu_seq=10 + i) for i in range(5)])
        # 期望 5；声明 3..7：3、4 已被覆盖，只剩 5..7 应占位。
        overlap = encoder.gap(1, 3, 5, reason="backpressure", generation=2)
        # 只给 seq=8 的显式样本（源 seq 8；镜像流 seq 8），后面不再产生隐式缺口。
        tail = encoder.encode_batch([sample(1, KEY_A, 8.0, 2000, seq=8,
                                            generation=2, mcu_seq=200)])
        decoder = ss.StreamDecoder()
        events = decoder.feed(b"".join(start + first + overlap + tail))
        gap = gaps(events)[0]
        self.assertEqual((gap.from_seq, gap.to_seq, gap.count, gap.reason, gap.source),
                         (5, 7, 3, "backpressure", "explicit"))
        self.assertEqual([item.seq for item in samples_of(events)], [0, 1, 2, 3, 4, 8])
        self.assertEqual(decoder.stats.implicit_gaps, 0)
        self.assertEqual(decoder.stats.explicit_gaps, 1)

    def test_explicit_gap_ahead_of_expected_emits_implicit_prefix(self):
        encoder = make_encoder()
        start = encoder.start()
        first = encoder.encode_batch([sample(1, KEY_A, float(i), 1000 + i * 100) for i in range(5)])
        # 期望 5；显式 GAP 从 8 开始、覆盖 8..9 → 5..7 由解码器补隐式占位。
        ahead = encoder.gap(1, 8, 2, reason="reconnect", generation=3)
        tail = encoder.encode_batch([sample(1, KEY_A, 10.0, 2500, seq=10, generation=3)])
        decoder = ss.StreamDecoder()
        events = decoder.feed(b"".join(start + first + ahead + tail))
        self.assertEqual(kinds(events),
                         ["SessionChanged", "SessionStart", "SampleBatch",
                          "GapPlaceholder", "GapPlaceholder", "SampleBatch"])
        implicit, explicit = gaps(events)
        self.assertEqual((implicit.from_seq, implicit.to_seq, implicit.count,
                          implicit.reason, implicit.source),
                         (5, 7, 3, "missing", "sequence"))
        self.assertEqual((explicit.from_seq, explicit.to_seq, explicit.count,
                          explicit.reason, explicit.source),
                         (8, 9, 2, "reconnect", "explicit"))
        self.assertEqual([item.seq for item in samples_of(events)], [0, 1, 2, 3, 4, 10])
        self.assertEqual(decoder.stats.implicit_gaps, 1)
        self.assertEqual(decoder.stats.explicit_gaps, 1)

    def test_replayed_batches_are_filtered_as_duplicates(self):
        encoder = make_encoder()
        start = encoder.start()
        first = encoder.encode_batch([sample(1, KEY_A, float(i), 1000 + i * 100) for i in range(3)])
        second = encoder.encode_batch([sample(1, KEY_A, float(i), 2000 + i * 100) for i in range(3)])
        decoder = ss.StreamDecoder()
        events = decoder.feed(b"".join(start + first + second))
        self.assertEqual(kinds(events), ["SessionChanged", "SessionStart", "SampleBatch",
                                         "SampleBatch"])
        self.assertEqual([item.seq for item in samples_of(events)], [0, 1, 2, 3, 4, 5])
        # 重放第一、二批：全部落后于期望值，过滤掉且不产生缺口事件。
        replayed = decoder.feed(b"".join(first + second))
        self.assertEqual(replayed, [])
        self.assertEqual(decoder.stats.duplicate_samples, 6)
        self.assertEqual(decoder.stats.samples, 6)
        self.assertEqual(decoder.stats.implicit_gaps, 0)
        self.assertEqual(decoder.resume_state().channels, {1: 6})
        third = encoder.encode_batch([sample(1, KEY_A, 6.0, 3000)])
        more = decoder.feed(b"".join(third))
        self.assertEqual(kinds(more), ["SampleBatch"])
        self.assertEqual(more[0].samples[0].seq, 6)

    def test_fresh_decoder_first_sample_is_a_baseline_not_a_gap(self):
        encoder = make_encoder()
        encoder.encode_batch([sample(1, KEY_A, float(i), 1000 + i * 100) for i in range(5)])
        later = encoder.encode_batch([sample(1, KEY_A, float(i), 9000 + i * 100) for i in range(5)])
        # 新解码器只收到后续批（seq 5..9）：第一条是基线，不报 0..4 缺口（无法知道之前存在过）。
        events, decoder = decode_frames(later)
        self.assertEqual(kinds(events), ["SessionChanged", "SampleBatch"])
        self.assertEqual(gaps(events), [])
        self.assertEqual([item.seq for item in samples_of(events)], [5, 6, 7, 8, 9])
        self.assertEqual(decoder.stats.implicit_gaps, 0)
        self.assertEqual(decoder.resume_state().channels, {1: 10})


# ---------------------------------------------------------------------------
# 有界队列 / 背压 / TTL
# ---------------------------------------------------------------------------

class QueueTests(unittest.TestCase):
    def test_enqueue_drain_normal_path(self):
        clock = FakeClock()
        encoder = make_encoder(queue_max_batches=10, queue_max_age_ms=None, clock_ms=clock)
        for batch_index in range(3):
            report = encoder.enqueue([
                sample(1, KEY_A, float(batch_index * 2 + i),
                       1000 + batch_index * 1000 + i * 100)
                for i in range(2)])
            self.assertEqual((report.batches, report.samples, report.dropped_batches,
                              report.dropped_samples, report.dropped_ranges),
                             (1, 2, 0, 0, ()))
            self.assertEqual(report.queued_batches, batch_index + 1)
        self.assertEqual(encoder.queued_batches, 3)
        self.assertEqual(encoder.queued_samples, 6)
        self.assertEqual(encoder.queued_control_frames, 1)       # START 等控制帧
        self.assertEqual(encoder.queued_frames, 4)
        self.assertAlmostEqual(encoder.queue_pressure, 0.3)
        self.assertFalse(encoder.backpressured)
        frames = encoder.drain()
        self.assertEqual(frame_types(frames),
                         [ss.FRAME_START] + [ss.FRAME_BATCH] * 3)
        self.assertEqual((encoder.queued_batches, encoder.queued_bytes,
                          encoder.queued_frames), (0, 0, 0))
        events, decoder = decode_frames(frames)
        self.assertEqual(kinds(events), ["SessionChanged", "SessionStart"] +
                         ["SampleBatch"] * 3)
        self.assertEqual([item.seq for item in samples_of(events)], list(range(6)))
        self.assertEqual([item.value for item in samples_of(events)],
                         [0.0, 1.0, 2.0, 3.0, 4.0, 5.0])
        self.assertEqual(decoder.stats.implicit_gaps, 0)
        self.assertEqual(encoder.stats.dropped_batches, 0)
        self.assertEqual(encoder.stats.expired_batches, 0)

    def test_queue_overflow_drops_oldest_batch_with_explicit_gap(self):
        clock = FakeClock()
        encoder = make_encoder(queue_max_batches=2, queue_max_age_ms=None, clock_ms=clock)
        reports = []
        for batch_index in range(3):
            reports.append(encoder.enqueue([
                sample(1, KEY_A, float(batch_index), 1000 + batch_index * 1000,
                       generation=3, mcu_seq=10 + batch_index)]))
        self.assertEqual([report.dropped_batches for report in reports], [0, 0, 1])
        dropped = reports[2]
        self.assertEqual(dropped.dropped_samples, 1)
        self.assertEqual(dropped.dropped_ranges,
                         (ss.DroppedRange(channel=1, var_key=KEY_A, from_seq=0, count=1,
                                          reason="backpressure", generation=3),))
        self.assertEqual((dropped.queued_batches, dropped.queued_bytes), (2, 196))
        self.assertEqual((encoder.stats.dropped_batches, encoder.stats.dropped_samples,
                          encoder.stats.expired_batches), (1, 1, 0))
        self.assertEqual(encoder.queued_batches, 2)

        frames = encoder.drain()
        self.assertEqual(frame_types(frames),
                         [ss.FRAME_START, ss.FRAME_GAP, ss.FRAME_BATCH, ss.FRAME_BATCH])
        gap_fields, _gap_body = frame_parts(frames[1])
        self.assertEqual(gap_fields["frame_seq"], 4)   # 比 B/C 的 2/3 晚分配，但排在它们之前
        events, decoder = decode_frames(frames)
        self.assertEqual(kinds(events),
                         ["SessionChanged", "SessionStart", "GapPlaceholder",
                          "SampleBatch", "SampleBatch"])
        gap = gaps(events)[0]
        self.assertEqual((gap.channel, gap.var_key, gap.generation, gap.from_seq, gap.to_seq,
                          gap.count, gap.reason, gap.reason_code, gap.source),
                         (1, KEY_A, 3, 0, 0, 1, "backpressure",
                          ss.GAP_REASON_CODES["backpressure"], "explicit"))
        self.assertEqual([item.seq for item in samples_of(events)], [1, 2])
        self.assertEqual([item.mcu_seq for item in samples_of(events)], [11, 12])
        self.assertEqual(decoder.stats.implicit_gaps, 0)
        self.assertEqual(decoder.stats.explicit_gaps, 1)

    def test_queue_expiry_on_enqueue_emits_gap_with_expired_reason(self):
        clock = FakeClock(1000)
        encoder = make_encoder(queue_max_batches=10, queue_max_age_ms=500, clock_ms=clock)
        first = encoder.enqueue([sample(1, KEY_A, 0.0, 1000, generation=6, mcu_seq=70)])
        self.assertEqual((first.batches, first.dropped_batches), (1, 0))
        clock.advance(499)
        self.assertEqual(encoder.prune(), ())          # 499 < 500 未过期
        self.assertEqual(encoder.queued_batches, 1)
        clock.advance(1)                               # age == 500 → 过期
        second = encoder.enqueue([sample(1, KEY_A, 1.0, 1600, generation=6, mcu_seq=71)])
        self.assertEqual(second.dropped_batches, 1)
        self.assertEqual(second.dropped_samples, 1)
        self.assertEqual(second.dropped_ranges,
                         (ss.DroppedRange(channel=1, var_key=KEY_A, from_seq=0, count=1,
                                          reason="expired", generation=6),))
        self.assertEqual((second.queued_batches, second.queued_bytes), (1, 98))
        self.assertEqual((encoder.stats.expired_batches, encoder.stats.dropped_batches,
                          encoder.stats.dropped_samples), (1, 1, 1))

        frames = encoder.drain()
        self.assertEqual(frame_types(frames),
                         [ss.FRAME_START, ss.FRAME_GAP, ss.FRAME_BATCH])
        events, decoder = decode_frames(frames)
        self.assertEqual(kinds(events),
                         ["SessionChanged", "SessionStart", "GapPlaceholder", "SampleBatch"])
        gap = gaps(events)[0]
        self.assertEqual((gap.from_seq, gap.count, gap.reason, gap.source, gap.generation),
                         (0, 1, "expired", "explicit", 6))
        self.assertEqual([item.seq for item in samples_of(events)], [1])
        self.assertEqual(decoder.stats.implicit_gaps, 0)

    def test_prune_reports_expired_ranges_without_enqueue(self):
        clock = FakeClock(1000)
        encoder = make_encoder(queue_max_batches=10, queue_max_age_ms=300, clock_ms=clock)
        encoder.enqueue([sample(1, KEY_A, 0.0, 1000)])
        clock.advance(300)
        dropped = encoder.prune()
        self.assertEqual(len(dropped), 1)
        self.assertEqual((dropped[0].from_seq, dropped[0].reason, dropped[0].count),
                         (0, "expired", 1))
        self.assertEqual((encoder.queued_batches, encoder.queued_bytes), (0, 0))
        self.assertEqual(encoder.queued_control_frames, 2)   # START + GAP
        self.assertEqual(encoder.prune(), ())                # 幂等

    def test_queue_byte_limit_evicts_oldest(self):
        clock = FakeClock()
        encoder = make_encoder(queue_max_batches=100, queue_max_bytes=200,
                               queue_max_age_ms=None, clock_ms=clock)
        # 单样本 F32 BATCH 线长 = 52 + 2 + 44 = 98 B；200 只能放 2 批。
        reports = [encoder.enqueue([sample(1, KEY_A, float(i), 1000 + i * 100)])
                   for i in range(3)]
        self.assertEqual([report.dropped_batches for report in reports], [0, 0, 1])
        self.assertEqual((encoder.queued_batches, encoder.queued_bytes), (2, 196))
        self.assertEqual(reports[2].dropped_ranges[0].from_seq, 0)
        events, decoder = decode_frames(encoder.drain())
        self.assertEqual([item.seq for item in samples_of(events)], [1, 2])
        self.assertEqual(len(gaps(events)), 1)
        self.assertEqual(decoder.stats.implicit_gaps, 0)

    def test_single_batch_larger_than_queue_is_dropped_with_gap(self):
        clock = FakeClock()
        encoder = make_encoder(queue_max_batches=1, queue_max_bytes=50,
                               queue_max_age_ms=None, clock_ms=clock)
        report = encoder.enqueue([sample(1, KEY_A, 1.0, 1000, generation=9)])
        self.assertEqual((report.batches, report.dropped_batches, report.dropped_samples,
                          report.queued_batches, report.queued_bytes), (1, 1, 1, 0, 0))
        self.assertEqual(encoder.stats.dropped_batches, 1)
        frames = encoder.drain()
        self.assertEqual(frame_types(frames), [ss.FRAME_START, ss.FRAME_GAP])
        events, decoder = decode_frames(frames)
        self.assertEqual(kinds(events),
                         ["SessionChanged", "SessionStart", "GapPlaceholder"])
        self.assertEqual((gaps(events)[0].count, gaps(events)[0].reason),
                         (1, "backpressure"))
        self.assertEqual(samples_of(events), [])
        # 随后入队的样本仍从 seq=1 继续，显式 GAP 已让新解码器期望为 1。
        report2 = encoder.enqueue([sample(1, KEY_A, 2.0, 1500, generation=9)])
        self.assertEqual(report2.dropped_batches, 1)    # 队列上限仍装不下单批 → 再次丢弃
        self.assertEqual(encoder.next_seq, {1: 2})

    def test_backpressure_watermark(self):
        clock = FakeClock()
        encoder = make_encoder(queue_max_batches=5, queue_max_age_ms=None, clock_ms=clock)
        for batch_index in range(3):
            encoder.enqueue([sample(1, KEY_A, float(batch_index), 1000 + batch_index)])
        self.assertAlmostEqual(encoder.queue_pressure, 0.6)
        self.assertFalse(encoder.backpressured)
        encoder.enqueue([sample(1, KEY_A, 9.0, 5000)])
        self.assertAlmostEqual(encoder.queue_pressure, 0.8)
        self.assertTrue(encoder.backpressured)          # 高水位：>= 80%
        encoder.enqueue([sample(1, KEY_A, 10.0, 6000)])
        self.assertAlmostEqual(encoder.queue_pressure, 1.0)
        self.assertTrue(encoder.backpressured)
        encoder.enqueue([sample(1, KEY_A, 11.0, 7000)])   # 满后丢最旧，仍 5 批
        self.assertEqual(encoder.queued_batches, 5)
        self.assertEqual(encoder.stats.dropped_batches, 1)

    def test_drain_respects_limits_and_is_atomic_for_fragmented_batch(self):
        clock = FakeClock()
        encoder = make_encoder(queue_max_batches=10, queue_max_age_ms=None, clock_ms=clock,
                               max_frame_bytes=300)
        for batch_index in range(3):
            encoder.enqueue([sample(1, KEY_A, float(batch_index), 1000 + batch_index * 100)])
        first = encoder.drain(max_frames=1)
        second = encoder.drain(max_frames=1)
        rest = encoder.drain(max_frames=2)
        self.assertEqual(frame_types(first), [ss.FRAME_START])
        self.assertEqual(frame_types(second), [ss.FRAME_BATCH])
        self.assertEqual(frame_types(rest), [ss.FRAME_BATCH, ss.FRAME_BATCH])
        self.assertEqual(encoder.queued_frames, 0)
        events, decoder = decode_frames(first + second + rest)
        self.assertEqual([item.seq for item in samples_of(events)], [0, 1, 2])
        self.assertEqual(gaps(events), [])

        # 一个 10 样本的批在 max_frame_bytes=300 下分 2 片：drain(max_frames=1) 仍整批返回。
        encoder.enqueue([sample(1, KEY_A, float(i), 5000 + i * 10) for i in range(10)])
        chunk = encoder.drain(max_frames=1)
        self.assertEqual(len(chunk), 2)
        self.assertEqual([frame_parts(frame)[0]["type"] for frame in chunk],
                         [ss.FRAME_BATCH, ss.FRAME_BATCH])
        self.assertEqual({frame_parts(frame)[0]["frame_seq"] for frame in chunk}, {4})
        self.assertEqual([frame_parts(frame)[0]["frag_index"] for frame in chunk], [0, 1])
        events, decoder = decode_frames(chunk)
        self.assertEqual([item.value for item in samples_of(events)],
                         [float(i) for i in range(10)])
        self.assertEqual(decoder.stats.incomplete_frames, 0)

        # max_bytes 小于整批：返回空队列后的第一条原子项（整批），保证进展。
        encoder.enqueue([sample(1, KEY_A, 42.0, 9000)])
        chunk = encoder.drain(max_bytes=1)
        self.assertEqual(len(chunk), 1)
        self.assertGreater(len(chunk[0]), 1)

    def test_empty_queue_drain_is_empty(self):
        encoder = make_encoder(clock_ms=FakeClock())
        self.assertEqual(encoder.drain(), [])
        self.assertEqual(encoder.drain(max_frames=1, max_bytes=1), [])
        self.assertEqual(encoder.queued_batches, 0)
        self.assertFalse(encoder.backpressured)


# ---------------------------------------------------------------------------
# 时间锚点
# ---------------------------------------------------------------------------

class TimeAnchorTests(unittest.TestCase):
    def test_anchor_mapping_floor_division(self):
        anchor = ss.TimeAnchor(source_anchor_us=1_000_000, epoch_anchor_ms=ANCHOR_MS)
        self.assertEqual(anchor.to_epoch_ms(1_000_000), ANCHOR_MS)
        self.assertEqual(anchor.to_epoch_ms(1_000_999), ANCHOR_MS)
        self.assertEqual(anchor.to_epoch_ms(1_001_000), ANCHOR_MS + 1)
        self.assertEqual(anchor.to_epoch_ms(1_002_500), ANCHOR_MS + 2)
        self.assertEqual(anchor.to_epoch_ms(999_500), ANCHOR_MS - 1)  # 负数向下取整
        self.assertEqual(anchor.to_epoch_ms(0), ANCHOR_MS - 1000)
        with self.assertRaises(ValueError):
            anchor.to_epoch_ms(-1)
        with self.assertRaises(ValueError):
            anchor.to_epoch_ms(1 << 64)
        with self.assertRaises(ValueError):
            ss.TimeAnchor(-1, 0)
        with self.assertRaises(ValueError):
            ss.TimeAnchor(0, 1 << 64)

    def test_same_session_anchor_conflict_keeps_first(self):
        encoder = make_encoder()
        frames = encoder.encode_batch([sample(1, KEY_A, 1.0, 1500)])
        decoder = ss.StreamDecoder()
        events = decoder.feed(b"".join(frames))
        self.assertEqual(decoder.anchor, ss.TimeAnchor(1000, ANCHOR_MS))
        self.assertEqual(decoder.time_ms(1500), ANCHOR_MS)

        # 伪造同一 session 但换了锚点的 START：解码器保留首锚点，不让镜像时间轴漂移。
        fields, body = frame_parts(frames[0])
        new_anchor_body = struct.pack("<QQ", 1000, ANCHOR_MS + 99_000)
        forged = build_frame(fields, new_anchor_body)
        conflict_events = decoder.feed(forged)
        self.assertEqual(kinds(conflict_events), ["SessionStart"])
        self.assertTrue(conflict_events[0].repeated)
        self.assertEqual(conflict_events[0].anchor, ss.TimeAnchor(1000, ANCHOR_MS))
        self.assertEqual(decoder.anchor, ss.TimeAnchor(1000, ANCHOR_MS))
        self.assertEqual(decoder.time_ms(1500), ANCHOR_MS)
        self.assertEqual(decoder.stats.anchor_conflicts, 1)
        self.assertTrue(any(issue.kind == "anchor" for issue in decoder.issues))

        # 新 session 的新锚点可以接受。
        other = ss.StreamEncoder(SESSION_B, anchor_source_us=2000,
                                 anchor_epoch_ms=ANCHOR_MS + 50_000, compress=False)
        other_events = decoder.feed(b"".join(other.encode_batch([sample(1, KEY_B, 2.0, 2500)])))
        self.assertEqual(kinds(other_events),
                         ["SessionChanged", "SessionStart", "SampleBatch"])
        self.assertEqual(decoder.anchor, ss.TimeAnchor(2000, ANCHOR_MS + 50_000))
        self.assertEqual(decoder.time_ms(2499), ANCHOR_MS + 50_000)
        self.assertEqual(decoder.stats.anchor_conflicts, 1)

    def test_seeded_decoder_has_no_anchor_until_start(self):
        encoder = make_encoder()
        encoder.encode_batch([sample(1, KEY_A, 1.0, 1500), sample(1, KEY_A, 2.0, 1600)])
        state = ss.ResumeState(SESSION_A, {1: 2})
        decoder = ss.StreamDecoder(resume_state=state)
        self.assertEqual(decoder.session_id, SESSION_A)
        self.assertIsNone(decoder.anchor)
        self.assertIsNone(decoder.time_ms(1500))
        self.assertEqual(decoder.resume_state(), state)
        later = encoder.encode_batch([sample(1, KEY_A, 3.0, 1700)])
        events = decoder.feed(b"".join(later))     # 没有 START
        self.assertEqual(kinds(events), ["SampleBatch"])
        self.assertIsNone(decoder.anchor)
        self.assertIsNone(decoder.time_ms(1700))
        self.assertEqual(decoder.stats.session_switches, 0)


# ---------------------------------------------------------------------------
# 会话切换 / 重连
# ---------------------------------------------------------------------------

class SessionAndReconnectTests(unittest.TestCase):
    def test_session_switch_resets_sequence_state_and_anchor(self):
        encoder_a = make_encoder(anchor_source_us=1000, anchor_epoch_ms=ANCHOR_MS)
        encoder_b = ss.StreamEncoder(SESSION_B, anchor_source_us=9000,
                                     anchor_epoch_ms=ANCHOR_MS + 60_000, compress=False)
        frames_a = encoder_a.encode_batch([
            sample(1, KEY_A, float(i), 1100 + i * 100) for i in range(3)])
        frames_b = encoder_b.encode_batch([
            sample(1, KEY_B, float(i) + 0.5, 9100 + i * 100) for i in range(2)])
        decoder = ss.StreamDecoder()
        events = decoder.feed(b"".join(frames_a + frames_b))
        self.assertEqual(kinds(events),
                         ["SessionChanged", "SessionStart", "SampleBatch",
                          "SessionChanged", "SessionStart", "SampleBatch"])
        first_change, first_start, first_batch, second_change, second_start, second_batch = events
        self.assertEqual((first_change.previous, first_change.current), (None, SESSION_A))
        self.assertEqual((second_change.previous, second_change.current),
                         (SESSION_A, SESSION_B))
        self.assertEqual(second_start.session_id, SESSION_B)
        self.assertFalse(second_start.repeated)
        self.assertEqual(second_start.anchor, ss.TimeAnchor(9000, ANCHOR_MS + 60_000))
        self.assertEqual(second_change.frame_seq, second_start.frame_seq)
        self.assertEqual([item.channel for item in first_batch.samples], [1, 1, 1])
        self.assertEqual([item.var_key for item in first_batch.samples], [KEY_A] * 3)
        # 新 session 的镜像流 seq 从 0 重新开始：不能误报跨会话缺口。
        self.assertEqual([item.seq for item in second_batch.samples], [0, 1])
        self.assertEqual([item.var_key for item in second_batch.samples], [KEY_B] * 2)
        self.assertEqual(gaps(events), [])
        self.assertEqual(decoder.session_id, SESSION_B)
        self.assertEqual(decoder.anchor, ss.TimeAnchor(9000, ANCHOR_MS + 60_000))
        self.assertEqual(decoder.time_ms(9200), ANCHOR_MS + 60_000)   # 200 us → 0 ms
        self.assertEqual(decoder.time_ms(10_000), ANCHOR_MS + 60_001)  # +1000 us → +1 ms
        self.assertEqual(decoder.resume_state().session_id, SESSION_B)
        self.assertEqual(decoder.resume_state().channels, {1: 2})
        self.assertEqual((decoder.stats.sessions, decoder.stats.session_switches), (2, 1))
        self.assertEqual(decoder.stats.implicit_gaps, 0)

    def test_session_switch_discards_old_pending_fragments(self):
        encoder_a = make_encoder(max_frame_bytes=256, compress=False, max_batch_samples=100)
        frag_frames = encoder_a.encode_batch([
            sample(1, KEY_A, float(i), 2000 + i * 100, value_type=F64) for i in range(12)])
        batch_frames = [frame for frame in frag_frames
                        if frame_parts(frame)[0]["type"] == ss.FRAME_BATCH]
        self.assertEqual(len(batch_frames), 3)
        encoder_b = ss.StreamEncoder(SESSION_B, anchor_source_us=5000,
                                     anchor_epoch_ms=ANCHOR_MS + 1, compress=False)
        frames_b = encoder_b.encode_batch([sample(1, KEY_B, 7.5, 5100)])
        decoder = ss.StreamDecoder()
        # 只喂 A 的 START + 第 0 个分片，再切到 B：A 的未完成组应判丢，不能混入 B。
        events = decoder.feed(frag_frames[0] + batch_frames[0] + b"".join(frames_b))
        self.assertEqual(kinds(events),
                         ["SessionChanged", "SessionStart", "FragmentLost",
                          "SessionChanged", "SessionStart", "SampleBatch"])
        lost = next(event for event in events if isinstance(event, ss.FragmentLost))
        self.assertEqual((lost.session_id, lost.frame_seq, lost.received_fragments,
                          lost.fragment_count), (SESSION_A, 1, 1, 3))
        self.assertEqual(decoder.session_id, SESSION_B)
        self.assertEqual(decoder.inflight_fragments, 0)
        self.assertEqual(decoder.anchor, ss.TimeAnchor(5000, ANCHOR_MS + 1))
        output = samples_of(events)
        self.assertEqual(len(output), 1)
        self.assertEqual((output[0].channel, output[0].var_key, output[0].value), (1, KEY_B, 7.5))
        self.assertEqual(decoder.stats.incomplete_frames, 1)
        self.assertEqual(decoder.stats.session_switches, 1)

    def test_reconnect_same_decoder_resume_emits_gap_and_no_implicit_gap(self):
        encoder = make_encoder(compress=False)
        decoder = ss.StreamDecoder()
        first = encoder.encode_batch([
            sample(1, KEY_A, float(i), 1000 + i * 100, generation=5, mcu_seq=10 + i)
            for i in range(5)])
        events = decoder.feed(b"".join(first))
        self.assertEqual([item.seq for item in samples_of(events)], [0, 1, 2, 3, 4])
        self.assertEqual(decoder.resume_state(), ss.ResumeState(SESSION_A, {1: 5}))

        # 离线期间服务端继续产生批次但客户端没收到（seq 5..14）。
        offline_1 = encoder.encode_batch([
            sample(1, KEY_A, float(i), 2000 + i * 100, generation=5, mcu_seq=20 + i)
            for i in range(5)])
        offline_2 = encoder.encode_batch([
            sample(1, KEY_A, float(i), 3000 + i * 100, generation=5, mcu_seq=30 + i)
            for i in range(5)])
        self.assertTrue(offline_1 and offline_2)
        state = decoder.resume_state()
        resume_frames = encoder.resume(state)
        self.assertEqual(frame_types(resume_frames), [ss.FRAME_START, ss.FRAME_GAP])
        self.assertEqual(frame_parts(resume_frames[0])[0]["frame_seq"], 4)
        resume_events = decoder.feed(b"".join(resume_frames))
        self.assertEqual(kinds(resume_events), ["SessionStart", "GapPlaceholder"])
        self.assertTrue(resume_events[0].repeated)
        self.assertEqual(resume_events[0].anchor, ss.TimeAnchor(1000, ANCHOR_MS))
        gap = resume_events[1]
        self.assertEqual((gap.channel, gap.var_key, gap.generation, gap.from_seq, gap.to_seq,
                          gap.count, gap.reason, gap.reason_code, gap.source),
                         (1, KEY_A, 5, 5, 14, 10, "reconnect",
                          ss.GAP_REASON_CODES["reconnect"], "explicit"))
        self.assertEqual(decoder.stats.implicit_gaps, 0)
        self.assertEqual(decoder.stats.explicit_gaps, 1)
        self.assertEqual(decoder.stats.session_switches, 0)
        self.assertEqual(encoder.queued_frames, 0)

        # 重连后的新样本从 seq 15 接着来；不再产生隐式缺口，锚点不变。
        tail = encoder.encode_batch([
            sample(1, KEY_A, float(i), 5000 + i * 100, generation=5, mcu_seq=50 + i)
            for i in range(3)])
        tail_events = decoder.feed(b"".join(tail))
        self.assertEqual(kinds(tail_events), ["SampleBatch"])
        self.assertEqual([item.seq for item in tail_events[0].samples], [15, 16, 17])
        self.assertEqual(decoder.anchor, ss.TimeAnchor(1000, ANCHOR_MS))
        self.assertEqual(decoder.stats.implicit_gaps, 0)
        self.assertEqual(decoder.stats.samples, 8)
        self.assertEqual(decoder.resume_state(), ss.ResumeState(SESSION_A, {1: 18}))
        self.assertEqual(encoder.next_seq, {1: 18})

    def test_reconnect_fresh_seeded_decoder_matches_same_instance(self):
        encoder = make_encoder()
        decoder = ss.StreamDecoder()
        first = encoder.encode_batch([sample(1, KEY_A, float(i), 1000 + i * 100,
                                             generation=2, mcu_seq=300 + i) for i in range(3)])
        decoder.feed(b"".join(first))
        self.assertTrue(encoder.encode_batch([sample(1, KEY_A, float(i), 2000 + i * 100,
                                                     generation=2, mcu_seq=310 + i)
                                              for i in range(4)]))
        state = decoder.resume_state()
        resume_frames = encoder.resume(state)
        tail = encoder.encode_batch([sample(1, KEY_A, 9.0, 4000, generation=2, mcu_seq=399)])

        fresh = ss.StreamDecoder(resume_state=state)
        self.assertEqual(fresh.resume_state(), state)
        events = fresh.feed(b"".join(resume_frames + tail))
        self.assertEqual(kinds(events),
                         ["SessionStart", "GapPlaceholder", "SampleBatch"])
        # 种子只恢复 seq 期望，不带锚点；新实例首次见到 START 时 repeated=False。
        self.assertFalse(events[0].repeated)
        self.assertEqual(events[0].anchor, ss.TimeAnchor(1000, ANCHOR_MS))
        gap = events[1]
        self.assertEqual((gap.from_seq, gap.to_seq, gap.count, gap.reason), (3, 6, 4, "reconnect"))
        self.assertEqual([item.seq for item in events[2].samples], [7])
        self.assertEqual(events[2].samples[0].mcu_seq, 399)
        self.assertEqual(fresh.anchor, ss.TimeAnchor(1000, ANCHOR_MS))
        self.assertEqual(fresh.stats.session_switches, 0)
        self.assertEqual(fresh.stats.implicit_gaps, 0)
        self.assertEqual(fresh.resume_state().channels, {1: 8})
        self.assertEqual(encoder.next_seq, {1: 8})

    def test_reconnect_with_queue_clears_pending_and_does_not_replay(self):
        clock = FakeClock()
        encoder = make_encoder(compress=False, queue_max_batches=10,
                               queue_max_age_ms=None, clock_ms=clock)
        decoder = ss.StreamDecoder()
        encoder.enqueue([sample(1, KEY_A, float(i), 1000 + i * 100, generation=3,
                                mcu_seq=10 + i) for i in range(5)])
        seen = decoder.feed(b"".join(encoder.drain()))
        self.assertEqual([item.seq for item in samples_of(seen)], [0, 1, 2, 3, 4])

        # 断线期间待发队列里还压着两批（seq 5..14），客户端没收到。
        encoder.enqueue([sample(1, KEY_A, float(i), 2000 + i * 100, generation=3,
                                mcu_seq=20 + i) for i in range(5)])
        encoder.enqueue([sample(1, KEY_A, float(i), 3000 + i * 100, generation=3,
                                mcu_seq=30 + i) for i in range(5)])
        self.assertEqual(encoder.queued_batches, 2)
        self.assertGreater(encoder.queued_bytes, 0)
        state = decoder.resume_state()
        resume_frames = encoder.resume(state)
        self.assertEqual(encoder.queued_batches, 0)
        self.assertEqual(encoder.queued_bytes, 0)
        self.assertEqual(encoder.queued_control_frames, 0)
        self.assertEqual(encoder.queued_frames, 0)
        self.assertEqual(encoder.drain(), [])          # 旧待发批被清空，不重放
        self.assertEqual(encoder.stats.dropped_batches, 0)

        events = decoder.feed(b"".join(resume_frames))
        self.assertEqual(kinds(events), ["SessionStart", "GapPlaceholder"])
        gap = events[1]
        self.assertEqual((gap.reason, gap.from_seq, gap.to_seq, gap.count, gap.generation),
                         ("reconnect", 5, 14, 10, 3))
        # resume 后新入队的数据从 seq 15 继续。
        encoder.enqueue([sample(1, KEY_A, 9.0, 5000, generation=3, mcu_seq=50)])
        tail = encoder.drain()
        self.assertEqual(frame_types(tail), [ss.FRAME_BATCH])
        tail_events = decoder.feed(b"".join(tail))
        self.assertEqual(kinds(tail_events), ["SampleBatch"])
        self.assertEqual(tail_events[0].samples[0].seq, 15)
        self.assertEqual(decoder.stats.implicit_gaps, 0)
        self.assertEqual(decoder.stats.explicit_gaps, 1)
        self.assertEqual(decoder.stats.duplicate_samples, 0)
        self.assertEqual(decoder.stats.samples, 6)
        self.assertEqual(decoder.resume_state().channels, {1: 16})

    def test_resume_only_reports_observed_channels(self):
        encoder = make_encoder()
        decoder = ss.StreamDecoder()
        first = encoder.encode_batch([
            sample(1, KEY_A, 1.0, 1000), sample(2, KEY_B, 2.0, 1000),
            sample(1, KEY_A, 1.5, 1100), sample(1, KEY_A, 2.5, 1200),
            sample(2, KEY_B, 2.5, 1100),
        ])
        decoder.feed(b"".join(first))
        state = decoder.resume_state()
        self.assertEqual(state.channels, {1: 3, 2: 2})
        # 离线期间只有 channel 2 继续产生 2 条；channel 1 无新数据。
        self.assertTrue(encoder.encode_batch([sample(2, KEY_B, 3.0, 2000),
                                              sample(2, KEY_B, 4.0, 2100)]))
        resume_frames = encoder.resume(state)
        self.assertEqual(frame_types(resume_frames), [ss.FRAME_START, ss.FRAME_GAP])
        resume_events = decoder.feed(b"".join(resume_frames))
        self.assertEqual(kinds(resume_events), ["SessionStart", "GapPlaceholder"])
        gap = resume_events[1]
        self.assertEqual((gap.channel, gap.var_key, gap.from_seq, gap.to_seq, gap.count),
                         (2, KEY_B, 2, 3, 2))
        # 之后两个通道都继续：channel1 从 3、channel2 从 4 接上，不报隐式缺口。
        tail = encoder.encode_batch([sample(1, KEY_A, 3.0, 3000),
                                     sample(2, KEY_B, 5.0, 3100)])
        tail_events = decoder.feed(b"".join(tail))
        self.assertEqual(kinds(tail_events), ["SampleBatch"])
        by_channel = {item.channel: item.seq for item in tail_events[0].samples}
        self.assertEqual(by_channel, {1: 3, 2: 4})
        self.assertEqual(decoder.stats.implicit_gaps, 0)
        self.assertEqual(decoder.resume_state().channels, {1: 4, 2: 5})

    def test_resume_empty_checkpoint_and_unstarted_encoder(self):
        encoder = make_encoder()
        self.assertEqual(frame_types(encoder.resume(None)), [ss.FRAME_START])
        self.assertTrue(encoder.started)
        decoder = ss.StreamDecoder()
        events = decoder.feed(b"".join(encoder.start()))
        self.assertEqual(kinds(events), ["SessionChanged", "SessionStart"])
        self.assertEqual(decoder.resume_state(), ss.ResumeState(SESSION_A, {}))
        self.assertEqual(encoder.next_seq, {})

        fresh = make_encoder()
        with self.assertRaises(ss.ResumeMismatchError):
            fresh.resume(ss.ResumeState(SESSION_A, {1: 0}))
        self.assertFalse(fresh.started)
        # 空检查点在尚未启动的编码器上允许：建立 START，不产生 GAP。
        empty_frames = fresh.resume(ss.ResumeState(SESSION_A, {}))
        self.assertEqual(frame_types(empty_frames), [ss.FRAME_START])
        self.assertTrue(fresh.started)

    def test_resume_mismatch_is_rejected_without_clearing_pending_queue(self):
        clock = FakeClock()
        encoder = make_encoder(compress=False, queue_max_batches=10,
                               queue_max_age_ms=None, clock_ms=clock)
        decoder = ss.StreamDecoder()
        encoder.enqueue([sample(1, KEY_A, float(i), 1000 + i * 100) for i in range(5)])
        decoder.feed(b"".join(encoder.drain()))
        encoder.enqueue([sample(1, KEY_A, 6.0, 2000)])     # 待发队列里保留一项
        self.assertEqual(encoder.queued_batches, 1)
        before = encoder.queued_bytes
        self.assertEqual(encoder.next_seq, {1: 6})

        bad_states = [
            ss.ResumeState(SESSION_B, {1: 0}),     # session 不一致
            ss.ResumeState(SESSION_A, {1: 99}),    # 检查点超前于服务端 next_seq
            ss.ResumeState(SESSION_A, {7: 0}),     # 编码器从未发出过的 channel
        ]
        for state in bad_states:
            with self.assertRaises(ss.ResumeMismatchError, msg=repr(state)):
                encoder.resume(state)
            self.assertEqual(encoder.queued_batches, 1)
            self.assertEqual(encoder.queued_bytes, before)
            self.assertEqual(encoder.next_seq, {1: 6})
            self.assertFalse(encoder.closed)
        # 失败的 resume 未清空队列：仍可正常 drain。
        frames = encoder.drain()
        self.assertEqual(frame_types(frames), [ss.FRAME_BATCH])
        events = decoder.feed(b"".join(frames))
        self.assertEqual([item.seq for item in samples_of(events)], [5])

        # 正确检查点仍可正常重连。
        good = encoder.resume(ss.ResumeState(SESSION_A, {1: 6}))
        self.assertEqual(frame_types(good), [ss.FRAME_START])
        self.assertEqual(encoder.queued_batches, 0)


# ---------------------------------------------------------------------------
# 生命周期：HEARTBEAT / END / 关闭状态
# ---------------------------------------------------------------------------

class LifecycleTests(unittest.TestCase):
    def test_heartbeat_roundtrip_and_auto_start(self):
        encoder = make_encoder()
        frames = encoder.heartbeat(source_us=777)
        self.assertEqual(frame_types(frames), [ss.FRAME_START, ss.FRAME_HEARTBEAT])
        self.assertEqual(frame_parts(frames[1])[0]["source_us"], 777)
        self.assertEqual(frame_parts(frames[1])[0]["body_len"], 0)
        events, decoder = decode_frames(frames)
        self.assertEqual(kinds(events),
                         ["SessionChanged", "SessionStart", "Heartbeat"])
        heartbeat = events[2]
        self.assertEqual((heartbeat.session_id, heartbeat.frame_seq, heartbeat.source_us),
                         (SESSION_A, 1, 777))
        self.assertEqual(encoder.stats.heartbeat_frames, 1)
        self.assertEqual(decoder.stats.heartbeats, 1)

        # 已启动后 heartbeat 用最后已知 source_us 作为默认提示。
        encoder.encode_batch([sample(1, KEY_A, 1.0, 1500)])
        frames = encoder.heartbeat()
        self.assertEqual(frame_types(frames), [ss.FRAME_HEARTBEAT])
        hb = decoder.feed(b"".join(frames))[0]
        self.assertEqual(hb.source_us, 1500)
        self.assertEqual(decoder.stats.heartbeats, 2)

    def test_end_closes_encoder_and_decoder_reports_reason(self):
        encoder = make_encoder()
        start_and_batch = encoder.encode_batch([sample(1, KEY_A, 1.5, 1000)])
        end_frames = encoder.end("normal")
        self.assertEqual(frame_types(end_frames), [ss.FRAME_END])
        fields, body = frame_parts(end_frames[0])
        self.assertEqual((fields["source_us"], body), (1000, b"\x00"))
        self.assertTrue(encoder.closed)
        events, decoder = decode_frames(start_and_batch + end_frames)
        self.assertEqual(kinds(events),
                         ["SessionChanged", "SessionStart", "SampleBatch", "SessionEnd"])
        end = events[-1]
        self.assertEqual((end.session_id, end.reason, end.reason_code), (SESSION_A, "normal", 0))
        self.assertEqual(decoder.stats.ends, 1)

        with self.assertRaises(ss.StreamClosedError):
            encoder.encode_batch([sample(1, KEY_A, 2.0, 2000)])
        with self.assertRaises(ss.StreamClosedError):
            encoder.enqueue([sample(1, KEY_A, 2.0, 2000)])
        with self.assertRaises(ss.StreamClosedError):
            encoder.start()
        with self.assertRaises(ss.StreamClosedError):
            encoder.skip(1, 1)
        with self.assertRaises(ss.StreamClosedError):
            encoder.gap(1, 1, 1)
        with self.assertRaises(ss.StreamClosedError):
            encoder.resume(None)
        with self.assertRaises(ss.StreamClosedError):
            encoder.heartbeat()
        with self.assertRaises(ss.StreamClosedError):
            encoder.end()
        # 拒绝的调用未改写 END 计数。
        self.assertEqual(encoder.stats.end_frames, 1)

    def test_end_error_reason_and_guards(self):
        encoder = make_encoder()
        with self.assertRaises(ss.StreamStateError):
            encoder.end()                        # 尚未 start
        self.assertFalse(encoder.closed)
        with self.assertRaises(ValueError):
            encoder.start()
            encoder.end("bogus")
        self.assertFalse(encoder.closed)         # 未知 reason 不改状态
        end = encoder.end("error")
        self.assertEqual(frame_parts(end[0])[1], b"\x01")
        events = ss.StreamDecoder().feed(b"".join(end))
        # 新解码器只收到 END：激活 session 后报告 error（END 不强制要求先见 START）。
        self.assertEqual(kinds(events), ["SessionChanged", "SessionEnd"])
        self.assertEqual((events[1].reason, events[1].reason_code), ("error", 1))


# ---------------------------------------------------------------------------
# 上限、配置与异常输入
# ---------------------------------------------------------------------------

class LimitsAndValidationTests(unittest.TestCase):
    def test_encoder_config_validation(self):
        bad_kwargs = [
            {"anchor_source_us": -1}, {"anchor_source_us": 1 << 64},
            {"anchor_epoch_ms": -1}, {"anchor_epoch_ms": 1 << 64},
            {"max_frame_bytes": ss.MIN_FRAME_BYTES - 1},
            {"max_frame_bytes": ss.MAX_FRAME_BYTES_HARD + 1},
            {"max_batch_samples": 0}, {"max_batch_samples": ss.MAX_BATCH_SAMPLES_HARD + 1},
            {"max_batch_bytes": ss.MIN_BATCH_BYTES - 1},
            {"max_batch_bytes": ss.MAX_BATCH_BYTES_HARD + 1},
            {"max_fragments": 0}, {"max_fragments": ss.MAX_FRAGMENTS_HARD + 1},
            {"compress": 1}, {"compression_level": -1}, {"compression_level": 10},
            {"compression_min_bytes": -1},
            {"queue_max_batches": 0}, {"queue_max_bytes": 0},
            {"queue_max_age_ms": 0}, {"queue_max_age_ms": -1},
            {"clock_ms": 123}, {"wall_clock_ms": "now"},
        ]
        for kwargs in bad_kwargs:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises((ValueError, TypeError)):
                    ss.StreamEncoder(SESSION_A, **kwargs)
        for bad_session in ("", "abc", "z" * 32, SESSION_A[:-2], b"short", None, 123):
            with self.subTest(session=bad_session):
                with self.assertRaises((ValueError, TypeError)):
                    ss.StreamEncoder(bad_session)
        # 合法边界：最小帧/批配置可构造；age=None 禁用 TTL。
        encoder = ss.StreamEncoder(SESSION_A, max_frame_bytes=ss.MIN_FRAME_BYTES,
                                   max_batch_bytes=ss.MIN_BATCH_BYTES,
                                   queue_max_age_ms=None)
        self.assertEqual((encoder.max_frame_bytes, encoder.max_batch_bytes), (95, 43))
        self.assertIsNone(encoder.queue_max_age_ms)

    def test_decoder_config_validation(self):
        bad_kwargs = [
            {"max_frame_bytes": ss.MIN_FRAME_BYTES - 1},
            {"max_frame_bytes": ss.MAX_FRAME_BYTES_HARD + 1},
            {"max_batch_samples": 0}, {"max_batch_samples": ss.MAX_BATCH_SAMPLES_HARD + 1},
            {"max_batch_bytes": ss.MIN_BATCH_BYTES - 1},
            {"max_batch_bytes": ss.MAX_BATCH_BYTES_HARD + 1},
            {"max_fragments": 0}, {"max_fragments": ss.MAX_FRAGMENTS_HARD + 1},
            {"resume_state": object()},
        ]
        for kwargs in bad_kwargs:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises((ValueError, TypeError)):
                    ss.StreamDecoder(**kwargs)
        with self.assertRaises(ValueError):
            ss.ResumeState("not-a-session", {})
        with self.assertRaises(ValueError):
            ss.ResumeState(SESSION_A, {0: 1})
        with self.assertRaises(ValueError):
            ss.ResumeState(SESSION_A, {1: 1 << 32})
        with self.assertRaises(TypeError):
            ss.ResumeState(SESSION_A, [(1, 2)])  # type: ignore[arg-type]

    def test_sample_field_validation(self):
        bad_samples = [
            dict(channel=0), dict(channel=65536), dict(var_key="abc"),
            dict(var_key="z" * 32), dict(var_key=b"short"),
            dict(source_us=-1), dict(source_us=1 << 64),
            dict(seq=-1), dict(seq=1 << 32), dict(generation=-1), dict(generation=1 << 32),
            dict(mcu_seq=-1), dict(mcu_seq=1 << 32), dict(value_type=99),
            dict(value_type=True),
        ]
        for override in bad_samples:
            kwargs = dict(channel=1, var_key=KEY_A, value_type=F32, value=1.0, source_us=1000)
            kwargs.update(override)
            with self.subTest(override=override):
                with self.assertRaises(ValueError):
                    ss.Sample(**kwargs)
        with self.assertRaises(TypeError):
            ss.Sample(1, None, F32, 1.0, 1000)  # type: ignore[arg-type]

    def test_invalid_values_do_not_mutate_encoder(self):
        encoder = make_encoder()
        bad_samples = [
            sample(1, KEY_A, 2, 1000, value_type=ss.SampleType.BOOL),
            sample(1, KEY_A, 128, 1000, value_type=ss.SampleType.I8),
            sample(1, KEY_A, -1, 1000, value_type=ss.SampleType.U8),
            sample(1, KEY_A, 40000, 1000, value_type=ss.SampleType.I16),
            sample(1, KEY_A, -1, 1000, value_type=ss.SampleType.U16),
            sample(1, KEY_A, 2 ** 31, 1000, value_type=ss.SampleType.I32),
            sample(1, KEY_A, -1, 1000, value_type=ss.SampleType.U32),
            sample(1, KEY_A, 2 ** 63, 1000, value_type=ss.SampleType.I64),
            sample(1, KEY_A, -1, 1000, value_type=ss.SampleType.U64),
            sample(1, KEY_A, 1e300, 1000, value_type=F32),
            sample(1, KEY_A, "not-a-number", 1000, value_type=F64),
            sample(1, KEY_A, 1.5, 1000, value_type=ss.SampleType.I32),
            sample(1, KEY_A, True, 1000, value_type=F32),
        ]
        for bad in bad_samples:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    encoder.encode_batch([bad])
                self.assertFalse(encoder.started)
                self.assertEqual(encoder.next_seq, {})
                self.assertEqual(encoder.stats.frames, 0)
        # 同 channel 不能更换 var_key；失败也不写状态。
        encoder.encode_batch([sample(1, KEY_A, 1.0, 1000)])
        with self.assertRaises(ValueError):
            encoder.encode_batch([sample(1, KEY_B, 2.0, 1100)])
        self.assertEqual(encoder.next_seq, {1: 1})
        # 混合有效/无效的一批整体不产生任何帧（预校验全部样本之后才提交）。
        with self.assertRaises(ValueError):
            encoder.encode_batch([sample(2, KEY_B, 2.0, 1200),
                                  sample(2, KEY_B, 300, 1300, value_type=ss.SampleType.U8)])
        self.assertEqual(encoder.next_seq, {1: 1})
        self.assertEqual(encoder.stats.samples, 1)
        # 之后合法输入仍能继续，seq 从 1 接着来。
        events, _ = decode_frames(encoder.encode_batch([sample(1, KEY_A, 3.0, 1400)]))
        self.assertEqual([item.seq for item in samples_of(events)], [1])

    def test_single_sample_too_large_is_atomic_and_bool_still_fits(self):
        encoder = make_encoder(max_frame_bytes=ss.MIN_FRAME_BYTES, max_batch_bytes=ss.MIN_BATCH_BYTES)
        with self.assertRaises(ss.FrameTooLargeError):
            encoder.encode_batch([sample(1, KEY_A, 1.5, 1000)])
        self.assertFalse(encoder.started)
        self.assertEqual(encoder.next_seq, {})
        self.assertEqual(encoder.stats.frames, 0)
        self.assertEqual(encoder.stats.samples, 0)
        # BOOL 记录 41 B + count 2 = 43 B = 最小帧的 payload 容量；正好可装。
        frames = encoder.encode_batch([sample(1, KEY_A, True, 1000, value_type=ss.SampleType.BOOL)])
        self.assertEqual(frame_types(frames), [ss.FRAME_START, ss.FRAME_BATCH])
        self.assertEqual(len(frames[1]), ss.MIN_FRAME_BYTES)
        output = samples_of(decode_frames(frames)[0])
        self.assertEqual((output[0].value, output[0].seq), (True, 0))

        # 单条 F64 记录 48 B + 2 = 50 B > max_batch_bytes=43 → 同样拒绝。
        other = make_encoder(max_frame_bytes=1024, max_batch_bytes=ss.MIN_BATCH_BYTES)
        with self.assertRaises(ss.FrameTooLargeError):
            other.encode_batch([sample(1, KEY_A, 1.5, 1000, value_type=F64)])
        self.assertFalse(other.started)

    def test_fragment_limit_triggers_balanced_split(self):
        # 容量 = 128 - 52 = 76；F64 记录 48：2 条 body=98（2 片），3 条 body=146（2 片），
        # 4 条 body=194（3 片 > max_fragments=2）→ 5 条应按 2+3 拆成两批。
        encoder = make_encoder(max_frame_bytes=128, max_fragments=2, compress=False,
                               max_batch_samples=100)
        inputs = [sample(1, KEY_A, float(index) + 0.5, 1000 + index * 100,
                         value_type=F64, generation=1, mcu_seq=index) for index in range(5)]
        frames = encoder.encode_batch(inputs)
        batch_frames = [frame for frame in frames
                        if frame_parts(frame)[0]["type"] == ss.FRAME_BATCH]
        self.assertTrue(all(len(frame) <= 128 for frame in frames))
        self.assertTrue(all(frame_parts(frame)[0]["frag_count"] <= 2 for frame in batch_frames))
        self.assertEqual(encoder.stats.batches, 2)
        self.assertEqual(encoder.stats.samples, 5)
        first_batch_seq = frame_parts(batch_frames[0])[0]["frame_seq"]
        first_ids = {frame_parts(frame)[0]["frame_seq"] for frame in batch_frames
                     if frame_parts(frame)[0]["frag_count"] == 2}
        self.assertEqual(len(first_ids), 2)           # 2+3 两条逻辑批，各 2 片
        self.assertIn(first_batch_seq, first_ids)
        events, decoder = decode_frames(frames)
        self.assertEqual([len(batch.samples) for batch in batches(events)], [2, 3])
        self.assertEqual([item.seq for item in samples_of(events)], [0, 1, 2, 3, 4])
        self.assertEqual(decoder.stats.implicit_gaps, 0)
        self.assertEqual(decoder.stats.incomplete_frames, 0)

    def test_default_limits_large_batch_is_fragmented_and_decoded(self):
        encoder = make_encoder(compress=False)       # 默认 16 KiB 帧 / 2048 样本 / 64 分片
        inputs = [sample(1, KEY_A, float(index), 1000 + index * 10) for index in range(2048)]
        frames = encoder.encode_batch(inputs)
        batch_frames = [frame for frame in frames
                        if frame_parts(frame)[0]["type"] == ss.FRAME_BATCH]
        self.assertTrue(all(len(frame) <= ss.MAX_FRAME_BYTES for frame in frames))
        body_size = 2 + 2048 * 44
        self.assertTrue(all(len(frame_parts(frame)[1]) <=
                            ss.MAX_FRAME_BYTES - ss.FRAME_OVERHEAD for frame in batch_frames))
        expected_fragments = math.ceil(body_size / (ss.MAX_FRAME_BYTES - ss.FRAME_OVERHEAD))
        self.assertEqual(len(batch_frames), expected_fragments)
        self.assertLessEqual(len(batch_frames), ss.MAX_FRAGMENTS)
        self.assertEqual(len({frame_parts(frame)[0]["frame_seq"] for frame in batch_frames}), 1)
        events, decoder = decode_frames(frames)
        output = samples_of(events)
        self.assertEqual(len(output), 2048)
        self.assertEqual([item.seq for item in output[:3]], [0, 1, 2])
        self.assertEqual(output[-1].seq, 2047)
        self.assertEqual(decoder.stats.fragment_frames, expected_fragments)
        self.assertEqual(decoder.stats.samples, 2048)
        self.assertEqual(decoder.stats.incomplete_frames, 0)
        self.assertEqual(encoder.stats.batches, 1)
        self.assertEqual(encoder.stats.samples, 2048)

    def test_decoder_frame_limit_rejects_oversized_frame(self):
        encoder = make_encoder(max_frame_bytes=1024, compress=False)
        frames = encoder.encode_batch([sample(1, KEY_A, 1.5, 1000)])
        self.assertGreater(len(frames[1]), ss.MIN_FRAME_BYTES)
        decoder = ss.StreamDecoder(max_frame_bytes=ss.MIN_FRAME_BYTES)
        events = decoder.feed(b"".join(frames))
        self.assertEqual(kinds(events), ["SessionChanged", "SessionStart"])
        self.assertEqual(decoder.stats.header_errors, 1)
        self.assertEqual(decoder.stats.samples, 0)
        self.assertTrue(any(issue.kind == "header" for issue in decoder.issues))
        # 无法确认后续 magic 时最多保留 3 字节（可能是下一个 SCSF 的前缀）。
        self.assertLess(decoder.buffered_bytes, len(ss.MAGIC))

    def test_decoder_batch_sample_limit_rejects_payload(self):
        encoder = make_encoder(max_batch_samples=10, compress=False)
        frames = encoder.encode_batch([sample(1, KEY_A, float(i), 1000 + i * 10) for i in range(10)])
        decoder = ss.StreamDecoder(max_batch_samples=5)
        events = decoder.feed(b"".join(frames))
        self.assertEqual(kinds(events), ["SessionChanged", "SessionStart"])
        self.assertEqual(decoder.stats.payload_errors, 1)
        self.assertEqual(decoder.stats.samples, 0)
        self.assertEqual(decoder.stats.implicit_gaps, 0)

    def test_decoder_batch_byte_limit_rejects_payload(self):
        encoder = make_encoder(compress=False)
        frames = encoder.encode_batch([sample(1, KEY_A, float(i), 1000 + i * 10) for i in range(50)])
        body_size = 2 + 50 * 44
        decoder = ss.StreamDecoder(max_batch_bytes=body_size - 1)
        events = decoder.feed(b"".join(frames))
        self.assertEqual(kinds(events), ["SessionChanged", "SessionStart"])
        self.assertEqual(decoder.stats.payload_errors, 1)
        self.assertEqual(decoder.stats.samples, 0)
        self.assertTrue(any("max_batch_bytes" in issue.detail for issue in decoder.issues))

    def test_decoder_decompression_limit_blocks_oversized_output(self):
        # 200 条重复 F32：未压缩 body=8802 B，zlib 压缩后约 1 KB，单帧即可承载。
        encoder = make_encoder(max_frame_bytes=4096, compress=True, compression_min_bytes=16,
                               max_batch_bytes=65536)
        frames = encoder.encode_batch([sample(1, KEY_A, 2.5, 1000 + i * 10)
                                       for i in range(200)])
        batch_frames = [frame for frame in frames
                        if frame_parts(frame)[0]["type"] == ss.FRAME_BATCH]
        self.assertEqual(len(batch_frames), 1)
        self.assertTrue(frame_parts(batch_frames[0])[0]["flags"] & ss.FLAG_COMPRESSED)
        self.assertLess(frame_parts(batch_frames[0])[0]["body_len"], 2048)
        # 解码端上限 2048：压缩载荷可收下，但解压结果 8802 B 超限，必须整批拒绝。
        decoder = ss.StreamDecoder(max_batch_bytes=2048, max_frame_bytes=4096)
        events = decoder.feed(b"".join(frames))
        self.assertEqual(decoder.stats.samples, 0)
        self.assertEqual(decoder.stats.payload_errors, 1)
        self.assertFalse(any(isinstance(event, ss.SampleBatch) for event in events))
        self.assertEqual(decoder.buffered_bytes, 0)
        self.assertTrue(any("解压后超过" in issue.detail for issue in decoder.issues),
                        [issue.detail for issue in decoder.issues])

    def test_decoder_fragment_limit_rejects_header(self):
        encoder = make_encoder(max_frame_bytes=256, compress=False, max_batch_samples=100)
        frames = encoder.encode_batch([sample(1, KEY_A, float(i), 1000 + i * 10,
                                              value_type=F64) for i in range(12)])
        self.assertEqual(frame_parts(frames[1])[0]["frag_count"], 3)
        decoder = ss.StreamDecoder(max_fragments=2)
        events = decoder.feed(b"".join(frames))
        self.assertEqual(kinds(events), ["SessionChanged", "SessionStart"])
        self.assertEqual(decoder.stats.samples, 0)
        self.assertGreaterEqual(decoder.stats.header_errors, 1)
        self.assertEqual(decoder.inflight_fragments, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
