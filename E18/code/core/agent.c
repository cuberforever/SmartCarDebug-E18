#include "agent.h"
#include "agent_log.h"
#if AGENT_ENABLE_IMAGE
#include "agent_image.h"
#endif

#include <stdint.h>
#include <string.h>

#define AGENT_HEADER_SIZE       (6U)
#define AGENT_MAX_FRAME         (AGENT_HEADER_SIZE + AGENT_V2_MAX_PAYLOAD)
#define AGENT_MAX_COBS_FRAME    (AGENT_MAX_FRAME + AGENT_MAX_FRAME / 254U + 1U)
#define AGENT_MAX_WIRE_FRAME    (AGENT_MAX_COBS_FRAME + 1U)
static uint8_t s_rx_encoded[AGENT_MAX_COBS_FRAME];
static size_t s_rx_encoded_length;
static bool s_rx_discard;
static uint8_t s_rx_frame[AGENT_MAX_FRAME];
static volatile bool s_session_active;
static uint32_t s_now;
static uint32_t s_last_command;

typedef struct
{
    uint32_t address;
    uint8_t size;
} agent_field_t;

typedef struct
{
    uint32_t generation;
    uint16_t period;
    uint8_t count;
    agent_field_t field[AGENT_GROUP_SLOTS];
} agent_group_t;

typedef struct
{
    uint32_t next;
    uint32_t sequence;
    bool active;
} agent_schedule_t;

static agent_group_t s_groups[AGENT_GROUP_COUNT][2];
static uint8_t s_active[AGENT_GROUP_COUNT];
static agent_schedule_t s_schedule[AGENT_GROUP_COUNT];

static uint16_t agent_read_u16_le(const uint8_t *data)
{
    return (uint16_t)((uint16_t)data[0] | ((uint16_t)data[1] << 8U));
}

static uint32_t agent_read_u32_le(const uint8_t *data)
{
    return (uint32_t)data[0] |
           ((uint32_t)data[1] << 8U) |
           ((uint32_t)data[2] << 16U) |
           ((uint32_t)data[3] << 24U);
}

static void agent_write_u16_le(uint8_t *data, uint16_t value)
{
    data[0] = (uint8_t)(value & 0xFFU);
    data[1] = (uint8_t)((value >> 8U) & 0xFFU);
}

static void agent_write_u32_le(uint8_t *data, uint32_t value)
{
    agent_write_u16_le(data, (uint16_t)value);
    agent_write_u16_le(data + 2U, (uint16_t)(value >> 16U));
}

static void agent_write_u64_le(uint8_t *data, uint64_t value)
{
    agent_write_u32_le(data, (uint32_t)value);
    agent_write_u32_le(data + 4U, (uint32_t)(value >> 32U));
}

static size_t agent_cobs_encode(const uint8_t header[AGENT_HEADER_SIZE],
                                const uint8_t *payload, size_t payload_length,
                                uint8_t *output,
                                size_t capacity)
{
    size_t output_length = 0U;
    size_t code_index = 0U;
    uint8_t code = 1U;
    size_t index;
    const size_t length = AGENT_HEADER_SIZE + payload_length;

    if (capacity < 2U)
    {
        return 0U;
    }

    output[output_length++] = 0U;
    for (index = 0U; index < length; ++index)
    {
        uint8_t byte = index < AGENT_HEADER_SIZE ? header[index] : payload[index - AGENT_HEADER_SIZE];
        if (byte == 0U)
        {
            output[code_index] = code;
            if (output_length >= capacity)
            {
                return 0U;
            }
            code_index = output_length;
            output[output_length++] = 0U;
            code = 1U;
        }
        else
        {
            if (output_length >= capacity)
            {
                return 0U;
            }
            output[output_length++] = byte;
            ++code;
            if (code == 0xFFU)
            {
                output[code_index] = code;
                if (output_length >= capacity)
                {
                    return 0U;
                }
                code_index = output_length;
                output[output_length++] = 0U;
                code = 1U;
            }
        }
    }

    output[code_index] = code;
    if (output_length >= capacity)
    {
        return 0U;
    }
    output[output_length++] = 0U;
    return output_length;
}

static bool agent_cobs_decode(const uint8_t *encoded,
                              size_t length,
                              uint8_t *decoded,
                              size_t capacity,
                              size_t *decoded_length)
{
    size_t source_index = 0U;
    size_t destination_index = 0U;

    while (source_index < length)
    {
        uint8_t code = encoded[source_index++];
        size_t run_length;

        if (code == 0U)
        {
            return false;
        }
        run_length = (size_t)code - 1U;
        if (run_length > (length - source_index))
        {
            return false;
        }
        if (run_length > (capacity - destination_index))
        {
            return false;
        }
        if (run_length > 0U)
        {
            memcpy(&decoded[destination_index], &encoded[source_index], run_length);
        }
        source_index += run_length;
        destination_index += run_length;

        if ((code != 0xFFU) && (source_index < length))
        {
            if (destination_index >= capacity)
            {
                return false;
            }
            decoded[destination_index++] = 0U;
        }
    }

    *decoded_length = destination_index;
    return true;
}

static size_t encode_payload(uint8_t command, uint16_t sequence, const uint8_t *payload,
                             size_t length, uint8_t *output, size_t capacity)
{
    uint8_t header[AGENT_HEADER_SIZE] = {AGENT_PROTOCOL_VERSION, command};
    if (length > AGENT_V2_MAX_PAYLOAD)
    {
        return 0U;
    }
    agent_write_u16_le(header + 2U, sequence);
    agent_write_u16_le(header + 4U, (uint16_t)length);
    return agent_cobs_encode(header, payload, length, output, capacity);
}

static int agent_send_payload(agent_channel_t channel, uint8_t command, uint16_t sequence,
                              const uint8_t *payload, size_t length)
{
    uint8_t wire[AGENT_MAX_WIRE_FRAME];
    size_t size = encode_payload(command, sequence, payload, length, wire, sizeof(wire));
    return size ? Agent_PortSubmit(channel, wire, size) : -1;
}

#if AGENT_ENABLE_LOG
size_t Agent_LogNext(uint8_t *output, size_t capacity, bool alarm)
{
    unsigned budget;
    agent_log_record_t record;
    for (budget = 0U; budget < 16U && Agent_LogPortTake(&record, alarm); ++budget)
    {
        uint8_t data[19U + AGENT_LOG_BODY];
        if (!Agent_LogRecordCurrent(&record))
        {
            continue;
        }
        agent_write_u32_le(data, record.ticket.generation);
        agent_write_u32_le(data + 4U, record.sequence);
        agent_write_u64_le(data + 8U, record.ticket.micros);
        agent_write_u16_le(data + 16U, record.ticket.id);
        data[18] = record.truncated;
#if AGENT_LOG_FROM_ISR
        Agent_LogRenderEvent(&record);
#endif
        memcpy(data + 19U, record.text, record.length);
        return encode_payload(AGENT_CMD_LOG_EVENT, (uint16_t)record.sequence, data,
                              19U + record.length, output, capacity);
    }
    return 0U;
}

static void send_log_stats(uint16_t sequence)
{
    uint8_t data[26];
    agent_log_stats_t stats = Agent_LogStats();
    agent_write_u16_le(data, AGENT_LOG_CAPACITY);
    agent_write_u32_le(data + 2U, stats.formatted);
    agent_write_u32_le(data + 6U, stats.sent);
    agent_write_u32_le(data + 10U, stats.queue_drops);
    agent_write_u32_le(data + 14U, stats.rate_limited);
    agent_write_u32_le(data + 18U, stats.truncated);
    agent_write_u32_le(data + 22U, stats.peak_depth);
    agent_send_payload(AGENT_CONTROL, AGENT_CMD_LOG_STATS, sequence, data, sizeof(data));
}
#endif

static void agent_send_ack(uint16_t sequence, uint8_t request_command, uint8_t status)
{
    uint8_t payload[2];

    payload[0] = request_command;
    payload[1] = status;
    agent_send_payload(AGENT_CONTROL, AGENT_CMD_ACK, sequence, payload, sizeof(payload));
}

static agent_status_t agent_validate_access(uint32_t address, uint8_t length, bool write)
{
    if ((length != 1U) && (length != 2U) && (length != 4U))
    {
        return AGENT_STATUS_LENGTH;
    }
    if (address == 0U)
    {
        return AGENT_STATUS_ADDRESS_ZERO;
    }
    if ((uint32_t)length > (UINT32_MAX - address))
    {
        return AGENT_STATUS_ADDRESS_OVERFLOW;
    }
    if ((address & ((uint32_t)length - 1U)) != 0U)
    {
        return AGENT_STATUS_ALIGNMENT;
    }
    if (!Agent_PortMemoryAllowed(address, length, write))
    {
        return AGENT_STATUS_ADDRESS_RANGE;
    }
    return AGENT_STATUS_OK;
}

static void agent_handle_write(uint16_t sequence, const uint8_t *payload, uint16_t payload_length)
{
    uint32_t address;
    uint8_t length;
    agent_status_t status;

    if (payload_length < 5U)
    {
        agent_send_ack(sequence, AGENT_CMD_WRITE, AGENT_STATUS_PAYLOAD_LENGTH);
        return;
    }

    address = agent_read_u32_le(payload);
    length = payload[4];
    if (payload_length != (uint16_t)(5U + length))
    {
        agent_send_ack(sequence, AGENT_CMD_WRITE, AGENT_STATUS_PAYLOAD_LENGTH);
        return;
    }

    status = agent_validate_access(address, length, true);
    if (status != AGENT_STATUS_OK)
    {
        agent_send_ack(sequence, AGENT_CMD_WRITE, (uint8_t)status);
        return;
    }

    Agent_PortWrite(address, &payload[5], length);
    agent_send_ack(sequence, AGENT_CMD_WRITE, AGENT_STATUS_OK);
}

static void reset_session(bool active)
{
#if AGENT_ENABLE_IMAGE
    Agent_ImageRate(0U);
#endif
#if AGENT_ENABLE_LOG
    Agent_LogReset();
#endif
    Agent_PortLock();
    memset(s_groups, 0, sizeof(s_groups));
    memset(s_active, 0, sizeof(s_active));
    memset(s_schedule, 0, sizeof(s_schedule));
    s_session_active = active;
    Agent_PortUnlock();
}

static void send_caps(uint16_t sequence)
{
    uint8_t payload[34] = {32U, 0U, 7U, AGENT_GROUP_COUNT};
#if AGENT_ENABLE_IMAGE
    payload[3] |= 16U;
#endif
#if AGENT_ENABLE_STATS || AGENT_ENABLE_LOG || AGENT_ENABLE_PARAM_FLASH
    payload[3] |= 128U;
#endif
    uint64_t boot;
    Agent_PortIdentity(payload + 10U, &boot, payload + 1U);
    agent_write_u16_le(payload + 4U, 1U);
    agent_write_u16_le(payload + 6U, AGENT_GROUP_SLOTS);
    agent_write_u16_le(payload + 8U, AGENT_V2_MAX_PAYLOAD);
    agent_write_u64_le(payload + 26U, boot);
    agent_send_payload(AGENT_CONTROL, 8U, sequence, payload, sizeof(payload));
}

#if AGENT_ENABLE_STATS
static void send_stats(uint16_t sequence)
{
    uint8_t payload[44];
    agent_tx_stats_t stats;
    unsigned i;
    Agent_PortStats(&stats);
    for (i = 0U; i < 3U; ++i)
    {
        agent_write_u32_le(payload + i * 4U, stats.dropped[i]);
        agent_write_u32_le(payload + 12U + i * 4U, stats.peak_bytes[i]);
    }
    agent_write_u32_le(payload + 24U, stats.timeouts);
    agent_write_u32_le(payload + 28U, stats.link_resets);
    agent_write_u32_le(payload + 32U, stats.rx_overflows);
    agent_write_u32_le(payload + 36U, stats.missed_sample_ticks);
    agent_write_u32_le(payload + 40U, stats.max_interval_us);
    agent_send_payload(AGENT_CONTROL, AGENT_CMD_STATS, sequence, payload, sizeof(payload));
}
#endif

static agent_status_t set_group(uint8_t command, const uint8_t *data, uint16_t length)
{
    uint8_t id;
    uint8_t i;
    unsigned total;
    agent_group_t *candidate;
    agent_status_t status;
    if (length < 1U || data[0] >= AGENT_GROUP_COUNT || (command == 10U && length != 1U)
        || (command == 9U && length < 8U))
    {
        return AGENT_STATUS_PAYLOAD_LENGTH;
    }
    id = data[0];
    candidate = &s_groups[id][s_active[id] ^ 1U];
    candidate->count = 0U;
    if (command == 9U)
    {
        const uint8_t count = data[7];
        candidate->generation = agent_read_u32_le(data + 1U);
        candidate->period = agent_read_u16_le(data + 5U);
        if (!candidate->period || !candidate->generation)
        {
            return AGENT_STATUS_PERIOD;
        }
        if (!count || count > AGENT_GROUP_SLOTS || length != 8U + 5U * count)
        {
            return AGENT_STATUS_PAYLOAD_LENGTH;
        }
        total = count;
        for (i = 0U; i < AGENT_GROUP_COUNT; ++i)
        {
            if (i != id)
            {
                total += s_groups[i][s_active[i]].count;
            }
        }
        if (total > AGENT_GROUP_SLOTS)
        {
            return AGENT_STATUS_SUB_FULL;
        }
        for (i = 0U; i < count; ++i)
        {
            const uint8_t *field = data + 8U + 5U * i;
            candidate->field[i].address = agent_read_u32_le(field);
            candidate->field[i].size = field[4];
            status = agent_validate_access(candidate->field[i].address, field[4], false);
            if (status != AGENT_STATUS_OK)
            {
                return status;
            }
        }
        candidate->count = count;
    }
    Agent_PortLock();
    s_active[id] ^= 1U;
    memset(&s_schedule[id], 0, sizeof(s_schedule[id]));
    Agent_PortUnlock();
    return AGENT_STATUS_OK;
}

static void handle_read(uint16_t sequence, const uint8_t *data, uint16_t length)
{
    uint8_t value[4];
    uint32_t address;
    agent_status_t result;
    if (length != 5U)
    {
        agent_send_ack(sequence, 13U, AGENT_STATUS_PAYLOAD_LENGTH);
        return;
    }
    address = agent_read_u32_le(data);
    result = agent_validate_access(address, data[4], false);
    if (result != AGENT_STATUS_OK)
    {
        agent_send_ack(sequence, 13U, (uint8_t)result);
        return;
    }
    Agent_PortRead(address, value, data[4]);
    agent_send_payload(AGENT_CONTROL, 14U, sequence, value, data[4]);
}

void Agent_SampleV2(uint32_t now_ms, uint64_t now_us)
{
    uint8_t id;
    if (!s_session_active)
    {
        return;
    }
    /* On RTOS ports this is the sole, higher-priority sampling task on the command core. */
    for (id = 0U; id < AGENT_GROUP_COUNT; ++id)
    {
        const agent_group_t *group = &s_groups[id][s_active[id]];
        agent_schedule_t *schedule = &s_schedule[id];
        uint8_t payload[17U + AGENT_GROUP_SLOTS * 4U];
        size_t used = 17U;
        uint8_t i;
        if (!group->count || (schedule->active && (int32_t)(now_ms - schedule->next) < 0))
        {
            continue;
        }
        if (!schedule->active)
        {
            schedule->next = now_ms;
            schedule->active = true;
        }
        {
            uint32_t elapsed = (now_ms - schedule->next) / group->period + 1U;
            schedule->sequence += elapsed;
            schedule->next += elapsed * group->period;
        }
        payload[0] = id;
        agent_write_u32_le(payload + 1U, group->generation);
        agent_write_u32_le(payload + 5U, schedule->sequence);
        agent_write_u64_le(payload + 9U, now_us);
        for (i = 0U; i < group->count; ++i)
        {
            Agent_PortRead(group->field[i].address, payload + used, group->field[i].size);
            used += group->field[i].size;
        }
        agent_send_payload(AGENT_TELEMETRY, 11U, (uint16_t)schedule->sequence, payload, used);
    }
}

static void agent_dispatch_frame(const uint8_t *frame, size_t frame_length)
{
    uint8_t command;
    uint16_t sequence;
    uint16_t payload_length;
    const uint8_t *payload;

    if ((frame_length < AGENT_HEADER_SIZE) || (frame[0] != AGENT_PROTOCOL_VERSION))
    {
        return;
    }
    command = frame[1];
    sequence = agent_read_u16_le(&frame[2]);
    payload_length = agent_read_u16_le(&frame[4]);
    if ((payload_length > AGENT_V2_MAX_PAYLOAD) ||
        (frame_length != (size_t)AGENT_HEADER_SIZE + payload_length))
    {
        return;
    }
    payload = &frame[AGENT_HEADER_SIZE];
    if (command == AGENT_CMD_HELLO)
    {
        if (payload_length != 0U)
        {
            agent_send_ack(sequence, command, AGENT_STATUS_PAYLOAD_LENGTH);
            return;
        }
        reset_session(true);
        s_last_command = s_now;
        agent_send_ack(sequence, command, AGENT_STATUS_OK);
        send_caps(sequence);
        return;
    }
    if (!s_session_active)
    {
        agent_send_ack(sequence, command, AGENT_STATUS_VERSION);
        return;
    }
    s_last_command = s_now;

    switch (command)
    {
#if AGENT_ENABLE_STATS || AGENT_ENABLE_LOG || AGENT_ENABLE_PARAM_FLASH
        case AGENT_CMD_CAPS_EXT:
            if (payload_length != 0U)
            {
                agent_send_ack(sequence, command, AGENT_STATUS_PAYLOAD_LENGTH);
            }
            else
            {
                uint8_t features[4];
                agent_write_u32_le(features, (AGENT_ENABLE_STATS ? AGENT_FEATURE_STATS : 0U) |
                                             (AGENT_ENABLE_LOG ? AGENT_FEATURE_LOG : 0U) |
                                             (AGENT_ENABLE_PARAM_FLASH ? (AGENT_FEATURE_PARAM_FLASH | AGENT_FEATURE_PARAM_LIST) : 0U));
                agent_send_payload(AGENT_CONTROL, command, sequence, features, sizeof(features));
            }
            break;
#endif
#if AGENT_ENABLE_STATS
        case AGENT_CMD_STATS:
            if (payload_length == 0U)
            {
                send_stats(sequence);
            }
            else
            {
                agent_send_ack(sequence, command, AGENT_STATUS_PAYLOAD_LENGTH);
            }
            break;
#endif
#if AGENT_ENABLE_LOG
        case AGENT_CMD_LOG_SET:
            agent_send_ack(sequence, command, (uint8_t)Agent_LogSet(payload, payload_length));
            break;
        case AGENT_CMD_LOG_STATS:
            if (payload_length == 0U)
            {
                send_log_stats(sequence);
            }
            else
            {
                agent_send_ack(sequence, command, AGENT_STATUS_PAYLOAD_LENGTH);
            }
            break;
#endif
        case 9U:
        case 10U:
            agent_send_ack(sequence, command, (uint8_t)set_group(command, payload, payload_length));
            break;
        case 13U:
            handle_read(sequence, payload, payload_length);
            break;
        case 15U:
            agent_send_ack(sequence, command, payload_length ? AGENT_STATUS_PAYLOAD_LENGTH : AGENT_STATUS_OK);
            break;
#if AGENT_ENABLE_IMAGE
        case 16U:
            if ((payload_length == 1U) && (payload[0] <= 100U))
            {
                Agent_ImageRate(payload[0]);
                agent_send_ack(sequence, command, AGENT_STATUS_OK);
            }
            else
            {
                agent_send_ack(sequence, command, AGENT_STATUS_PAYLOAD_LENGTH);
            }
            break;
#endif
        case AGENT_CMD_WRITE:
            agent_handle_write(sequence, payload, payload_length);
            break;
#if AGENT_ENABLE_PARAM_FLASH
        case AGENT_CMD_PARAM_LIST:
        {
            static uint8_t list[AGENT_V2_MAX_PAYLOAD];
            if (payload_length != 0U)
            {
                agent_send_ack(sequence, command, AGENT_STATUS_PAYLOAD_LENGTH);
                break;
            }
            size_t size = Agent_ParameterList(list);
            if (size)
            {
                agent_send_payload(AGENT_CONTROL, command, sequence, list, (uint16_t)size);
            }
            else
            {
                agent_send_ack(sequence, command, AGENT_STATUS_FLASH);
            }
            break;
        }
        case AGENT_CMD_PARAM_REMOVE:
        {
            agent_status_t status = AGENT_STATUS_PAYLOAD_LENGTH;
            if (payload_length >= 21U && payload_length == 21U + payload[20])
            {
                uint32_t address = agent_read_u32_le(payload + 16U);
                status = agent_validate_access(address, payload[20], true);
                if (status == AGENT_STATUS_OK)
                {
                    status = Agent_RemoveParameter(payload, address, payload + 21U, payload[20]);
                }
            }
            agent_send_ack(sequence, command, (uint8_t)status);
            break;
        }
        case AGENT_CMD_PERSIST:
        {
            agent_status_t status = AGENT_STATUS_PAYLOAD_LENGTH;
            if (payload_length >= 5U && payload_length == 5U + payload[4])
            {
                uint32_t address = agent_read_u32_le(payload);
                status = agent_validate_access(address, payload[4], true);
                if (status == AGENT_STATUS_OK)
                {
                    status = Agent_SaveParameter(address, payload + 5U, payload[4]);
                }
            }
            agent_send_ack(sequence, command, (uint8_t)status);
            break;
        }
#endif
        default:
            agent_send_ack(sequence, command, AGENT_STATUS_COMMAND);
            break;
    }
}

void Agent_Init(void)
{
    memset(s_rx_encoded, 0, sizeof(s_rx_encoded));
    memset(s_rx_frame, 0, sizeof(s_rx_frame));
    reset_session(false);
    s_rx_encoded_length = 0U;
    s_rx_discard = false;
    s_now = 0U;
    s_last_command = 0U;
}

void Agent_RxBytes(const uint8_t *data, size_t length)
{
    size_t index;

    if ((data == NULL) || (length == 0U))
    {
        return;
    }

    for (index = 0U; index < length; ++index)
    {
        if (data[index] == 0U)
        {
            if (!s_rx_discard && (s_rx_encoded_length > 0U))
            {
                size_t decoded_length = 0U;
                if (agent_cobs_decode(s_rx_encoded,
                                      s_rx_encoded_length,
                                      s_rx_frame,
                                      sizeof(s_rx_frame),
                                      &decoded_length))
                {
                    agent_dispatch_frame(s_rx_frame, decoded_length);
                }
            }
            s_rx_encoded_length = 0U;
            s_rx_discard = false;
        }
        else if (s_rx_discard)
        {
            continue;
        }
        else if (s_rx_encoded_length >= sizeof(s_rx_encoded))
        {
            s_rx_encoded_length = 0U;
            s_rx_discard = true;
        }
        else
        {
            s_rx_encoded[s_rx_encoded_length++] = data[index];
        }
    }
}

void Agent_Process(uint32_t now_ms)
{
    s_now = now_ms;
    if (s_session_active && now_ms - s_last_command >= 6000U)
    {
        reset_session(false);
    }
}

void Agent_Poll(uint32_t now_ms)
{
    Agent_Process(now_ms);
    Agent_SampleV2(now_ms, (uint64_t)now_ms * 1000U);
}

#if AGENT_ENABLE_IMAGE
int Agent_SendImageChunk(uint16_t sequence, const uint8_t *data, size_t length)
{
    return s_session_active ? agent_send_payload(AGENT_IMAGE, 17U, sequence, data, length) : -1;
}
#endif
