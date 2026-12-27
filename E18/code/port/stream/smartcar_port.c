#include "smartcar_port.h"
#include "agent_codec.h"
#include <string.h>

#if AGENT_ENABLE_LOG || AGENT_ENABLE_IMAGE || AGENT_ENABLE_PARAM_FLASH
#error "The polling stream port has no LOG, image or Flash driver"
#endif

/* The largest control reply in this profile is STATS (44 bytes). CAPS
 * uses 34 bytes, READ_VALUE at most 4. HELLO always needs two free slots. */
#define STREAM_CONTROL_SLOTS 4U
#define STREAM_CRC_BYTES 2U
#define STREAM_CONTROL_BYTES AGENT_WIRE_SIZE(44U + STREAM_CRC_BYTES)
#define STREAM_SAMPLE_BYTES AGENT_WIRE_SIZE(AGENT_SAMPLE_MAX_PAYLOAD + STREAM_CRC_BYTES)
#define STREAM_UART_MAX (AGENT_WIRE_SIZE(AGENT_V2_MAX_PAYLOAD + STREAM_CRC_BYTES) - 1U)
#define STREAM_SPI_HEADER 12U
#define STREAM_SPI_PAYLOAD (SMARTCAR_SPI_SLOT_SIZE - STREAM_SPI_HEADER)
#if AGENT_MAX_WIRE_FRAME > STREAM_SPI_PAYLOAD
#error "An Agent frame must fit one SPI slot"
#endif

typedef struct
{
    uint8_t *data;
    uint16_t *length;
    size_t stride, capacity;
    size_t head, count;
#if AGENT_ENABLE_STATS
    size_t queued;
#endif
} stream_lane_t;

static uint8_t stream_control[STREAM_CONTROL_SLOTS * STREAM_CONTROL_BYTES];
static uint8_t stream_samples[AGENT_GROUP_COUNT * STREAM_SAMPLE_BYTES];
static uint16_t stream_control_lengths[STREAM_CONTROL_SLOTS];
static uint16_t stream_sample_lengths[AGENT_GROUP_COUNT];
static stream_lane_t stream_lanes[2];

static smartcar_port_t stream_port;
static struct
{
    uint32_t last_input;
    bool has_input, resync;
    uint8_t rx[64];
    uint8_t uart_frame[STREAM_UART_MAX];
    uint16_t uart_used;
    size_t offset, length, sent;
    agent_channel_t sending;
    bool prepared, have_seq, last_hello;
    uint16_t tx_seq, rx_seq, hello_seq;
#if AGENT_ENABLE_STATS
    uint8_t inflight[2];
#endif
} stream_io;

#if AGENT_ENABLE_STATS
static agent_tx_stats_t stream_stats;
#define STREAM_COUNT(field) (++stream_stats.field)
void Agent_PortStats(agent_tx_stats_t *out) { *out = stream_stats; }
#else
#define STREAM_COUNT(field) ((void)0)
#endif

static void stream_clear_queues(void)
{
    size_t i;
    for (i = 0; i < 2U; ++i)
    {
        stream_lanes[i].head = stream_lanes[i].count = 0U;
#if AGENT_ENABLE_STATS
        stream_lanes[i].queued = 0U;
#endif
    }
}

static bool stream_valid_config(const smartcar_port_t *p)
{
    size_t i, j;
    uint8_t nonzero = 0U;
    if (!p || !p->millis || !p->build_id || !p->boot_id ||
        (p->mode != SMARTCAR_UART && p->mode != SMARTCAR_CDC && p->mode != SMARTCAR_SPI) ||
        (p->mode != SMARTCAR_SPI && (!p->uart_read || !p->uart_write)) ||
        (p->read == NULL) != (p->write == NULL) ||
        p->range_count > 32U || (p->range_count && !p->ranges))
        return false;
    for (i = 0; i < 16U; ++i)
        nonzero |= p->build_id[i];
    for (i = 0; i < p->range_count; ++i)
    {
        const agent_memory_range_t *r = p->ranges + i;
        if (!r->start || r->start >= r->end)
            return false;
        for (j = 0; j < i; ++j)
            if (r->start < p->ranges[j].end && p->ranges[j].start < r->end)
                return false;
    }
    return nonzero != 0U;
}

bool SmartCar_Start(const smartcar_port_t *config)
{
    if (!stream_valid_config(config))
    {
        const smartcar_port_t empty = {0};
        stream_port = empty;
        return false;
    }
    stream_port = *config;
    return Agent_PortStart();
}

bool Agent_PortStart(void)
{
    if (!stream_port.mode)
        return false;
    stream_lanes[0].data = stream_control;
    stream_lanes[0].length = stream_control_lengths;
    stream_lanes[0].stride = STREAM_CONTROL_BYTES;
    stream_lanes[0].capacity = STREAM_CONTROL_SLOTS;
    stream_lanes[1].data = stream_samples;
    stream_lanes[1].length = stream_sample_lengths;
    stream_lanes[1].stride = STREAM_SAMPLE_BYTES;
    stream_lanes[1].capacity = AGENT_GROUP_COUNT;
    SmartCar_Reset();
#if AGENT_ENABLE_STATS
    memset(&stream_stats, 0, sizeof(stream_stats));
#endif
    return true;
}

void SmartCar_Reset(void)
{
    memset(&stream_io, 0, sizeof(stream_io));
    stream_clear_queues();
    STREAM_COUNT(link_resets);
    Agent_Init();
}

void Agent_PortLock(void) {}
void Agent_PortUnlock(void) {}

void Agent_PortIdentity(uint8_t build[16], uint64_t *boot, uint8_t *big_endian)
{
    const uint16_t one = 1U;
    if (stream_port.mode)
        memcpy(build, stream_port.build_id, 16U);
    else
        memset(build, 0, 16U);
    *boot = stream_port.boot_id;
    *big_endian = *(const unsigned char *)&one == 0U;
}

bool Agent_PortMemoryAllowed(uint32_t address, uint8_t length, bool write)
{
    return (length == 1U || length == 2U || length == 4U) &&
           address && address <= UINT32_MAX - length && !(address & (length - 1U)) &&
           Agent_MemoryAllowed(stream_port.ranges, stream_port.range_count, address, length, write);
}

void Agent_PortRead(uint32_t address, uint8_t *data, uint8_t length)
{
    if (!data || !Agent_PortMemoryAllowed(address, length, false))
        return;
    if (stream_port.read)
        stream_port.read(stream_port.context, address, data, length);
    else
        Agent_MemoryRead(address, data, length);
}

void Agent_PortWrite(uint32_t address, const uint8_t *data, uint8_t length)
{
    if (!data || !Agent_PortMemoryAllowed(address, length, true))
        return;
    if (stream_port.write)
        stream_port.write(stream_port.context, address, data, length);
    else
        Agent_MemoryWrite(address, data, length);
}

/* CRC-16/CCITT-FALSE. UART covers raw v2 bytes. SPI passes its prefix and
 * payload separately, omitting the stored CRC and zero padding. */
static uint16_t stream_crc_update(uint16_t seed, const uint8_t *data, size_t length)
{
    uint32_t crc = seed;
    size_t i;
    for (i = 0; i < length; ++i)
    {
        unsigned bit;
        crc ^= (uint32_t)data[i] << 8U;
        for (bit = 0; bit < 8U; ++bit)
            crc = ((crc << 1U) ^ ((crc & 0x8000U) ? 0x1021U : 0U)) & 0xFFFFU;
    }
    return (uint16_t)crc;
}

/* All outbound frames in this port are shorter than a 254-byte COBS run.
 * Decode directly into the reserved queue slot, leaving its first byte for
 * the code. Append the checksum without changing the v2 length field. */
#if STREAM_CONTROL_BYTES > 254U || STREAM_SAMPLE_BYTES > 254U
#error "UART TX needs multi-run COBS encoding for larger reply types"
#endif
static size_t stream_protect(uint8_t *dst, size_t capacity, const uint8_t *wire, size_t n)
{
    size_t raw, i, code = 0U;
    if (wire[n - 1U] || !agent_cobs_decode(wire, n - 1U, dst + 1U, capacity - 4U, &raw) ||
        raw < AGENT_HEADER_SIZE || dst[1] != AGENT_PROTOCOL_VERSION ||
        raw != AGENT_HEADER_SIZE + agent_read_u16_le(dst + 5U))
        return 0U;
    agent_write_u16_le(dst + 1U + raw, stream_crc_update(0xFFFFU, dst + 1U, raw));
    for (i = 1U; i <= raw + STREAM_CRC_BYTES; ++i)
    {
        if (!dst[i])
        {
            dst[code] = (uint8_t)(i - code);
            code = i;
        }
    }
    dst[code] = (uint8_t)(i - code);
    dst[i] = 0U;
    return i + 1U;
}

int Agent_PortSubmit(agent_channel_t channel, const uint8_t *data, size_t length)
{
    stream_lane_t *q;
    size_t tail;
    if (!stream_port.mode || (channel != AGENT_CONTROL && channel != AGENT_TELEMETRY))
        return -1;
    q = &stream_lanes[channel];
    if (!data || !length || length > q->stride - STREAM_CRC_BYTES || q->count == q->capacity)
    {
        STREAM_COUNT(dropped[channel]);
        return -1;
    }
    tail = (q->head + q->count) % q->capacity;
    if (stream_port.mode == SMARTCAR_UART)
    {
        length = stream_protect(q->data + tail * q->stride, q->stride, data, length);
        if (!length)
        {
            STREAM_COUNT(dropped[channel]);
            return -1;
        }
    }
    else
        memcpy(q->data + tail * q->stride, data, length);
    q->length[tail] = (uint16_t)length;
    ++q->count;
#if AGENT_ENABLE_STATS
    q->queued += length;
    if (q->queued > stream_stats.peak_bytes[channel])
        stream_stats.peak_bytes[channel] = (uint32_t)q->queued;
#endif
    return 0;
}

static void stream_pop(stream_lane_t *q)
{
#if AGENT_ENABLE_STATS
    q->queued -= q->length[q->head];
#endif
    q->head = (q->head + 1U) % q->capacity;
    --q->count;
}

static bool stream_has_room(void)
{
    return stream_lanes[AGENT_CONTROL].count <= STREAM_CONTROL_SLOTS - 2U;
}

static uint32_t stream_tick(void)
{
    uint32_t now = stream_port.millis(stream_port.context);
    /* Polling an empty SPI slot must never keep a command session alive.
     * An already armed SPI slot belongs to the board until CS rises. */
    if (stream_io.has_input && now - stream_io.last_input >= AGENT_SESSION_TIMEOUT_MS)
    {
        stream_io.has_input = stream_io.have_seq = false;
        if (stream_io.sent)
            stream_io.resync = true;
        stream_io.length = stream_io.offset = stream_io.sent = 0U;
        stream_io.uart_used = 0U;
        stream_clear_queues();
        STREAM_COUNT(timeouts);
        Agent_Init();
    }
    Agent_Process(now);
    return now;
}

/* Collect one delimited frame. Overlong input remains invalid through the
 * next delimiter, even when a valid-looking command follows the bad prefix. */
static bool stream_checked_rx(const uint8_t *p, size_t n)
{
    uint8_t *frame = stream_io.uart_frame;
    bool end = p[n - 1U] == 0U;
    size_t used = stream_io.uart_used, raw, body, wire;
    if (end)
        --n;
    if (used + n > sizeof(stream_io.uart_frame))
    {
        if (used <= sizeof(stream_io.uart_frame))
            STREAM_COUNT(rx_overflows);
        stream_io.uart_used = end ? 0U : (uint16_t)(sizeof(stream_io.uart_frame) + 1U);
        return false;
    }
    memcpy(frame + used, p, n);
    used += n;
    stream_io.uart_used = end ? 0U : (uint16_t)used;
    if (!end || !agent_cobs_decode(frame, used, frame, AGENT_MAX_FRAME + STREAM_CRC_BYTES, &raw) ||
        raw < AGENT_HEADER_SIZE + STREAM_CRC_BYTES || frame[0] != AGENT_PROTOCOL_VERSION)
        return false;
    body = raw - STREAM_CRC_BYTES;
    if (body != AGENT_HEADER_SIZE + agent_read_u16_le(frame + 4U) ||
        agent_read_u16_le(frame + body) != stream_crc_update(0xFFFFU, frame, body))
        return false;

    /* Reuse the two checksum bytes as headroom. A v2 frame has at most two
     * COBS codes, so the encoder cannot overtake the input payload. */
    memmove(frame + AGENT_HEADER_SIZE + 2U, frame + AGENT_HEADER_SIZE, body - AGENT_HEADER_SIZE);
    wire = encode_payload(frame[1], agent_read_u16_le(frame + 2U), frame + AGENT_HEADER_SIZE + 2U,
                          body - AGENT_HEADER_SIZE, frame, sizeof(stream_io.uart_frame));
    if (!wire)
        return false;
    Agent_RxBytes(frame, wire);
    return true;
}

static bool stream_uart_receive(uint32_t now)
{
    if (stream_io.offset == stream_io.length && stream_has_room())
    {
        int n = stream_port.uart_read(stream_port.context, stream_io.rx, sizeof(stream_io.rx));
        if (n < 0 || (size_t)n > sizeof(stream_io.rx))
            return false;
        stream_io.offset = 0U;
        stream_io.length = (size_t)n;
    }
    /* Stop before the next command if the two HELLO replies might not fit.
     * Leave any unread suffix in this port, even when it came from DMA. */
    while (stream_io.offset < stream_io.length && stream_has_room())
    {
        const uint8_t *p = stream_io.rx + stream_io.offset;
        size_t n = stream_io.length - stream_io.offset;
        size_t previous = stream_lanes[AGENT_CONTROL].count;
        const uint8_t *end = (const uint8_t *)memchr(p, 0, n);
        if (end)
            n = (size_t)(end - p) + 1U;
        stream_io.offset += n;
        if (stream_port.mode == SMARTCAR_UART)
        {
            if (!stream_checked_rx(p, n))
                continue;
        }
        else
            Agent_RxBytes(p, n);
        /* Only a successful HELLO produces two control replies. Drop stale
         * unsent samples, but never cut a frame already visible to the peer. */
        if (stream_lanes[AGENT_CONTROL].count == previous + 2U)
        {
            stream_lane_t *q = &stream_lanes[AGENT_TELEMETRY];
            q->count = (stream_io.sent && stream_io.sending == AGENT_TELEMETRY) ? 1U : 0U;
#if AGENT_ENABLE_STATS
            q->queued = q->count ? q->length[q->head] : 0U;
#endif
        }
        stream_io.last_input = now;
        stream_io.has_input = true;
    }
    return true;
}

static void stream_uart_send(void)
{
    unsigned budget;
    if (stream_io.resync)
    {
        /* A timeout can abandon a partially written COBS frame. Terminate it
         * before the fresh HELLO response, even if the transmitter is busy. */
        const uint8_t delimiter = 0U;
        int n = stream_port.uart_write(stream_port.context, &delimiter, 1U);
        if (n != 1)
        {
            if (n)
                SmartCar_Reset();
            return;
        }
        stream_io.resync = false;
    }
    for (budget = 0U; budget < STREAM_CONTROL_SLOTS + AGENT_GROUP_COUNT; ++budget)
    {
        stream_lane_t *q;
        size_t left;
        int n;
        /* A partial telemetry frame must finish before switching to control. */
        if (!stream_io.sent)
            stream_io.sending = stream_lanes[AGENT_CONTROL].count ? AGENT_CONTROL : AGENT_TELEMETRY;
        q = &stream_lanes[stream_io.sending];
        if (!q->count)
            return;
        left = q->length[q->head] - stream_io.sent;
        n = stream_port.uart_write(stream_port.context,
                                   q->data + q->head * q->stride + stream_io.sent, left);
        if (n < 0 || (size_t)n > left)
        {
            SmartCar_Reset();
            return;
        }
        if ((size_t)n < left)
        {
            stream_io.sent += (size_t)n;
            return;
        }
        stream_io.sent = 0U;
        stream_pop(q);
    }
}

void SmartCar_Poll(void)
{
    uint32_t now;
    if (!stream_port.mode)
        return;
    now = stream_tick();
    if (stream_port.mode != SMARTCAR_SPI && !stream_uart_receive(now))
    {
        SmartCar_Reset();
        return;
    }
    Agent_SampleV2(now, (uint64_t)now * 1000U);
    if (stream_port.mode != SMARTCAR_SPI)
        stream_uart_send();
}

void Agent_PortRunOnce(void) { SmartCar_Poll(); }

/* CCITT-FALSE covers the first ten bytes and used payload, excluding the
 * two-byte checksum field itself and all trailing padding. */
static uint16_t stream_crc(const uint8_t *slot, size_t length)
{
    return stream_crc_update(stream_crc_update(0xFFFFU, slot, 10U), slot + STREAM_SPI_HEADER, length);
}

bool SmartCar_SpiPrepare(uint8_t tx[SMARTCAR_SPI_SLOT_SIZE])
{
    size_t used = 0U;
    unsigned lane;
    if (stream_port.mode != SMARTCAR_SPI || !tx || stream_io.prepared)
        return false;
    (void)stream_tick();
    memset(tx, 0, SMARTCAR_SPI_SLOT_SIZE);
    tx[0] = 'S';
    tx[1] = 'P';
    tx[2] = 1U;
    tx[3] = 2U;
    agent_write_u16_le(tx + 6U, stream_io.tx_seq++);
    for (lane = 0; lane < 2U; ++lane)
    {
        stream_lane_t *q = &stream_lanes[lane];
#if AGENT_ENABLE_STATS
        stream_io.inflight[lane] = 0U;
#endif
        while (q->count)
        {
            size_t n = q->length[q->head];
            if (n > STREAM_SPI_PAYLOAD - used)
                break;
            memcpy(tx + STREAM_SPI_HEADER + used, q->data + q->head * q->stride, n);
            used += n;
            stream_pop(q);
#if AGENT_ENABLE_STATS
            ++stream_io.inflight[lane];
#endif
        }
    }
    agent_write_u16_le(tx + 8U, (uint16_t)used);
    agent_write_u16_le(tx + 10U, stream_crc(tx, used));
    stream_io.prepared = true;
    return true;
}

/* SPI accepts exactly one complete command, never a fragment or a batch.
 * Use the same decoder as the core. A malformed slot cannot seed its RX state. */
static bool stream_command(const uint8_t *wire, size_t n, bool *hello, uint16_t *sequence)
{
    uint8_t frame[AGENT_MAX_FRAME];
    size_t size;
    if (n < AGENT_HEADER_SIZE + 2U || wire[n - 1U] || memchr(wire, 0, n - 1U) ||
        !agent_cobs_decode(wire, n - 1U, frame, sizeof(frame), &size) ||
        size < AGENT_HEADER_SIZE || frame[0] != AGENT_PROTOCOL_VERSION ||
        size != AGENT_HEADER_SIZE + agent_read_u16_le(frame + 4U))
        return false;
    *hello = frame[1] == AGENT_CMD_HELLO && size == AGENT_HEADER_SIZE;
    *sequence = agent_read_u16_le(frame + 2U);
    return true;
}

bool SmartCar_SpiComplete(const uint8_t *rx, size_t length)
{
    size_t n;
    uint16_t seq, command_seq = 0U;
    bool hello = false;
    uint32_t now;
    if (stream_port.mode != SMARTCAR_SPI || !stream_io.prepared)
        return false;
    stream_io.prepared = false;
    now = stream_tick();
    if (!rx || length != SMARTCAR_SPI_SLOT_SIZE)
    {
#if AGENT_ENABLE_STATS
        stream_stats.dropped[0] += stream_io.inflight[0];
        stream_stats.dropped[1] += stream_io.inflight[1];
#endif
        return false;
    }
    n = agent_read_u16_le(rx + 8U);
    if (rx[0] != 'S' || rx[1] != 'P' || rx[2] != 1U || rx[3] != 1U ||
        rx[4] || rx[5] || n > AGENT_MAX_WIRE_FRAME ||
        agent_read_u16_le(rx + 10U) != stream_crc(rx, n) ||
        (n && !stream_command(rx + STREAM_SPI_HEADER, n, &hello, &command_seq)))
        return false;
    seq = agent_read_u16_le(rx + 6U);
    if (stream_io.have_seq)
    {
        uint16_t delta = (uint16_t)(seq - stream_io.rx_seq);
        /* A new host may restart its counter. Only a valid HELLO establishes
         * a new baseline. Ignore a verbatim repeat of the last transaction. */
        if (hello ? (!delta && stream_io.last_hello && command_seq == stream_io.hello_seq)
                  : (!delta || delta >= 0x8000U))
            return false;
    }
    stream_io.have_seq = true;
    stream_io.rx_seq = seq;
    stream_io.last_hello = hello;
    stream_io.hello_seq = command_seq;
    if (!n)
        return true;
    if (hello)
        stream_clear_queues();
    if (!stream_has_room())
    {
        STREAM_COUNT(rx_overflows);
        return false;
    }
    stream_io.has_input = true;
    stream_io.last_input = now;
    Agent_RxBytes(rx + STREAM_SPI_HEADER, n);
    return true;
}
