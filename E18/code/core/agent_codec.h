#ifndef SMARTCAR_AGENT_CODEC_H
#define SMARTCAR_AGENT_CODEC_H

/* Private v2 wire helpers. One header keeps a single-source core build. */
#include "agent.h"
#include <string.h>

#define AGENT_MAX_FRAME         (AGENT_HEADER_SIZE + AGENT_V2_MAX_PAYLOAD)
#define AGENT_MAX_COBS_FRAME    (AGENT_MAX_WIRE_FRAME - 1U)

static inline uint16_t agent_read_u16_le(const uint8_t *data)
{
    return (uint16_t)((uint16_t)data[0] | ((uint16_t)data[1] << 8U));
}

static inline uint32_t agent_read_u32_le(const uint8_t *data)
{
    return (uint32_t)data[0] |
           ((uint32_t)data[1] << 8U) |
           ((uint32_t)data[2] << 16U) |
           ((uint32_t)data[3] << 24U);
}

static inline void agent_write_u16_le(uint8_t *data, uint16_t value)
{
    data[0] = (uint8_t)(value & 0xFFU);
    data[1] = (uint8_t)((value >> 8U) & 0xFFU);
}

static inline void agent_write_u32_le(uint8_t *data, uint32_t value)
{
    agent_write_u16_le(data, (uint16_t)value);
    agent_write_u16_le(data + 2U, (uint16_t)(value >> 16U));
}

static inline void agent_write_u64_le(uint8_t *data, uint64_t value)
{
    agent_write_u32_le(data, (uint32_t)value);
    agent_write_u32_le(data + 4U, (uint32_t)(value >> 32U));
}

/* Encode the header and payload directly into the output buffer. The extra
 * byte for each full 254-byte run is included in AGENT_WIRE_SIZE(). */
static inline size_t encode_payload(uint8_t command, uint16_t sequence,
                                    const uint8_t *payload, size_t length,
                                    uint8_t *output, size_t capacity)
{
    uint8_t header[AGENT_HEADER_SIZE] = {AGENT_PROTOCOL_VERSION, command};
    size_t i, code_at = 0U, used = 1U;
    uint8_t code = 1U;
    if (length > AGENT_V2_MAX_PAYLOAD || (!payload && length) || !output ||
        capacity < AGENT_HEADER_SIZE + length + 2U)
    {
        return 0U;
    }
    agent_write_u16_le(header + 2U, sequence);
    agent_write_u16_le(header + 4U, (uint16_t)length);
    for (i = 0U; i < AGENT_HEADER_SIZE + length; ++i)
    {
        uint8_t byte = i < AGENT_HEADER_SIZE ? header[i] : payload[i - AGENT_HEADER_SIZE];
        if (byte)
        {
            output[used++] = byte;
            if (++code != 0xFFU)
            {
                continue;
            }
            /* A full run needs one extra code byte, even at the end. */
            if (capacity < AGENT_WIRE_SIZE(length))
            {
                return 0U;
            }
        }
        output[code_at] = code;
        code_at = used++;
        code = 1U;
    }
    output[code_at] = code;
    output[used++] = 0U;
    return used;
}

/* The write cursor always trails the read cursor, so in-place decoding is
 * safe. The first malformed run rejects the entire delimited frame. */
static inline bool agent_cobs_decode(const uint8_t *encoded, size_t length,
                                     uint8_t *decoded, size_t capacity, size_t *decoded_length)
{
    size_t src = 0U, dst = 0U;
    while (src < length)
    {
        uint8_t code = encoded[src++];
        size_t count = (size_t)code - 1U;
        if (!code || count > length - src || count > capacity - dst)
        {
            return false;
        }
        if (count)
        {
            memmove(decoded + dst, encoded + src, count);
            src += count;
            dst += count;
        }
        if (code != 0xFFU && src < length)
        {
            if (dst == capacity)
            {
                return false;
            }
            decoded[dst++] = 0U;
        }
    }
    *decoded_length = dst;
    return true;
}

#endif
