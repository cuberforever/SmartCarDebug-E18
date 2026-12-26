#include "agent.h"
#include "agent_codec.h"
#if AGENT_ENABLE_LOG
#include "agent_log.h"
#endif
#if AGENT_ENABLE_IMAGE
#include "agent_image.h"
#endif

/* The command owner reuses this buffer for encoded RX, decoded RX and the
 * optional parameter list. TX and sampling never borrow the RX storage. */
static uint8_t s_rx[AGENT_MAX_COBS_FRAME];
static size_t s_rx_length;
static bool s_rx_discard;
static bool s_session_active;
static uint32_t s_now;
static uint32_t s_last_command;

typedef struct
{
    uint32_t generation;
    uint16_t period;
    uint8_t first;
    uint8_t count;
} agent_group_t;

/* The wire limit is 32 slots TOTAL, not 32 per group. Separate width and
 * address arrays avoid padding and unaligned loads on strict-alignment MCUs. */
typedef struct
{
    agent_group_t group[AGENT_GROUP_COUNT];
    uint32_t address[AGENT_GROUP_SLOTS];
    uint8_t width[AGENT_GROUP_SLOTS];
} agent_plan_t;

typedef struct
{
    uint32_t next;
    uint32_t sequence;
    bool active;
} agent_schedule_t;

static agent_plan_t s_plans[2];
static uint8_t s_active;
static agent_schedule_t s_schedule[AGENT_GROUP_COUNT];

#if AGENT_ENABLE_TRIGGER
static agent_trigger_handler_t s_trigger;
static void *s_trigger_context;
static uint32_t s_trigger_last;

void Agent_SetTriggerHandler(agent_trigger_handler_t handler, void *context)
{
    s_trigger = handler;
    s_trigger_context = handler ? context : NULL;
}

static agent_status_t handle_trigger(const uint8_t *payload, uint16_t length)
{
    uint32_t request;
    if (length != 5U)
    {
        return AGENT_STATUS_PAYLOAD_LENGTH;
    }
    request = agent_read_u32_le(payload + 1U);
    if (request <= s_trigger_last)
    {
        return AGENT_STATUS_TRIGGER_REJECTED;
    }
    /* Consume before calling out: a rejected or lost-ACK request must never
     * become valid on a later retry in the same HELLO session. */
    s_trigger_last = request;
    return payload[0] && s_trigger && s_trigger(payload[0], request, s_trigger_context)
               ? AGENT_STATUS_OK : AGENT_STATUS_TRIGGER_REJECTED;
}
#endif

static uint32_t feature_mask(void)
{
    uint32_t result = (AGENT_ENABLE_STATS ? AGENT_FEATURE_STATS : 0U) |
                      (AGENT_ENABLE_LOG ? AGENT_FEATURE_LOG : 0U) |
                      (AGENT_ENABLE_PARAM_FLASH ? AGENT_FEATURE_PARAM_FLASH | AGENT_FEATURE_PARAM_LIST : 0U);
#if AGENT_ENABLE_TRIGGER
    if (s_trigger)
    {
        result |= AGENT_FEATURE_TRIGGER;
    }
#endif
    return result;
}

static int agent_send_payload(agent_channel_t channel, uint8_t command, uint16_t sequence,
                              const uint8_t *payload, size_t length)
{
    uint8_t wire[AGENT_MAX_WIRE_FRAME];
    size_t size = encode_payload(command, sequence, payload, length, wire, sizeof(wire));
    return size ? Agent_PortSubmit(channel, wire, size) : -1;
}

static void agent_send_ack(uint16_t sequence, uint8_t request_command, agent_status_t status)
{
    const uint8_t payload[] = {request_command, (uint8_t)status};
    agent_send_payload(AGENT_CONTROL, AGENT_CMD_ACK, sequence, payload, sizeof(payload));
}

#if AGENT_ENABLE_LOG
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

agent_status_t Agent_ValidateAccess(uint32_t address, uint8_t length, bool write)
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

/* READ, WRITE and Flash commands use one address/width validation path.
 * PARAM_REMOVE prefixes the scalar with the expected 16-byte build ID. */
static void handle_scalar(uint8_t command, uint16_t sequence, const uint8_t *payload, uint16_t length)
{
    const size_t prefix = command == AGENT_CMD_PARAM_REMOVE ? 16U : 0U;
    const bool write = command != AGENT_CMD_READ;
    agent_status_t status = AGENT_STATUS_PAYLOAD_LENGTH;
    if (length >= prefix + 5U)
    {
        const uint8_t *data = payload + prefix;
        uint32_t address = agent_read_u32_le(data);
        uint8_t width = data[4];
        if (length == prefix + 5U + (write ? width : 0U))
        {
            status = Agent_ValidateAccess(address, width, write);
        }
        if (status == AGENT_STATUS_OK)
        {
            if (!write)
            {
                uint8_t value[4];
                Agent_PortRead(address, value, width);
                agent_send_payload(AGENT_CONTROL, AGENT_CMD_READ_VALUE, sequence, value, width);
                return;
            }
#if AGENT_ENABLE_PARAM_FLASH
            if (command == AGENT_CMD_PERSIST)
            {
                status = Agent_SaveParameter(address, data + 5U, width);
            }
            else if (command == AGENT_CMD_PARAM_REMOVE)
            {
                status = Agent_RemoveParameter(payload, address, data + 5U, width);
            }
            else
#endif
            {
                Agent_PortWrite(address, data + 5U, width);
            }
        }
    }
    agent_send_ack(sequence, command, status);
}

static void reset_session(bool active)
{
#if AGENT_ENABLE_IMAGE
    Agent_ImageRate(0U);
#endif
#if AGENT_ENABLE_LOG
    Agent_LogReset();
#endif
#if AGENT_ENABLE_TRIGGER
    s_trigger_last = 0U;
#endif
    Agent_PortLock();
    memset(s_plans[s_active].group, 0, sizeof(s_plans[0].group));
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
    if (feature_mask())
    {
        payload[3] |= 128U;
    }
    uint64_t boot;
    Agent_PortIdentity(payload + 10U, &boot, payload + 1U);
    agent_write_u16_le(payload + 4U, 1U);
    agent_write_u16_le(payload + 6U, AGENT_GROUP_SLOTS);
    agent_write_u16_le(payload + 8U, AGENT_V2_MAX_PAYLOAD);
    agent_write_u64_le(payload + 26U, boot);
    agent_send_payload(AGENT_CONTROL, AGENT_CMD_CAPS, sequence, payload, sizeof(payload));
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
    const agent_plan_t *current = &s_plans[s_active];
    agent_plan_t *next = &s_plans[s_active ^ 1U];
    uint8_t id, i, used = 0U;
    agent_group_t change = {0};

    if (!length || data[0] >= AGENT_GROUP_COUNT)
    {
        return AGENT_STATUS_PAYLOAD_LENGTH;
    }
    id = data[0];
    if (command == AGENT_CMD_GROUP_SET)
    {
        if (length < 8U)
        {
            return AGENT_STATUS_PAYLOAD_LENGTH;
        }
        change.generation = agent_read_u32_le(data + 1U);
        change.period = agent_read_u16_le(data + 5U);
        change.count = data[7];
        if (!change.period || !change.generation)
        {
            return AGENT_STATUS_PERIOD;
        }
        if (!change.count || change.count > AGENT_GROUP_SLOTS || length != 8U + 5U * change.count)
        {
            return AGENT_STATUS_PAYLOAD_LENGTH;
        }
    }
    else if (length != 1U)
    {
        return AGENT_STATUS_PAYLOAD_LENGTH;
    }

    /* Repack the inactive plan outside the lock. Any validation failure
     * leaves both the active plan and every sampling deadline untouched. */
    for (i = 0U; i < AGENT_GROUP_COUNT; ++i)
    {
        if (i != id)
        {
            agent_group_t group = current->group[i];
            memcpy(next->address + used, current->address + group.first, group.count * sizeof(uint32_t));
            memcpy(next->width + used, current->width + group.first, group.count);
            group.first = used;
            next->group[i] = group;
            used += group.count;
        }
    }
    if (used + change.count > AGENT_GROUP_SLOTS)
    {
        return AGENT_STATUS_SUB_FULL;
    }
    change.first = used;
    for (i = 0U; i < change.count; ++i)
    {
        const uint8_t *field = data + 8U + 5U * i;
        uint32_t address = agent_read_u32_le(field);
        agent_status_t status = Agent_ValidateAccess(address, field[4], false);
        if (status != AGENT_STATUS_OK)
        {
            return status;
        }
        next->address[used] = address;
        next->width[used++] = field[4];
    }
    next->group[id] = change;
    Agent_PortLock();
    s_active ^= 1U;
    memset(&s_schedule[id], 0, sizeof(s_schedule[id]));
    Agent_PortUnlock();
    return AGENT_STATUS_OK;
}

/* Snapshot only when a sample is due. All port reads and TX calls run after
 * unlocking. Command updates cannot recycle the plan underneath a reader. */
static uint8_t take_due(uint32_t now, agent_plan_t *plan, uint32_t *sequence)
{
    uint8_t id, due = 0U;
    Agent_PortLock();
    if (s_session_active)
    {
        const agent_plan_t *current = &s_plans[s_active];
        for (id = 0U; id < AGENT_GROUP_COUNT; ++id)
        {
            const agent_group_t *group = &current->group[id];
            agent_schedule_t *schedule = &s_schedule[id];
            uint32_t elapsed;
            if (!group->count || (schedule->active && (int32_t)(now - schedule->next) < 0))
            {
                continue;
            }
            if (!schedule->active)
            {
                schedule->next = now;
                schedule->active = true;
            }
            elapsed = (now - schedule->next) / group->period + 1U;
            schedule->sequence += elapsed;
            schedule->next += elapsed * group->period;
            sequence[id] = schedule->sequence;
            due |= (uint8_t)(1U << id);
        }
        if (due)
        {
            *plan = *current;
        }
    }
    Agent_PortUnlock();
    return due;
}

void Agent_SampleV2(uint32_t now_ms, uint64_t now_us)
{
    agent_plan_t plan;
    uint32_t sequence[AGENT_GROUP_COUNT];
    uint8_t due = take_due(now_ms, &plan, sequence);
    uint8_t id;
    for (id = 0U; id < AGENT_GROUP_COUNT; ++id)
    {
        const agent_group_t *group = &plan.group[id];
        uint8_t payload[AGENT_SAMPLE_MAX_PAYLOAD];
        uint8_t wire[AGENT_WIRE_SIZE(AGENT_SAMPLE_MAX_PAYLOAD)];
        size_t used = 17U, size;
        uint8_t i;
        if (!(due & (1U << id)))
        {
            continue;
        }
        payload[0] = id;
        agent_write_u32_le(payload + 1U, group->generation);
        agent_write_u32_le(payload + 5U, sequence[id]);
        agent_write_u64_le(payload + 9U, now_us);
        for (i = group->first; i < group->first + group->count; ++i)
        {
            Agent_PortRead(plan.address[i], payload + used, plan.width[i]);
            used += plan.width[i];
        }
        size = encode_payload(AGENT_CMD_GROUP_SAMPLE, (uint16_t)sequence[id], payload, used,
                              wire, sizeof(wire));
        if (size)
        {
            (void)Agent_PortSubmit(AGENT_TELEMETRY, wire, size);
        }
    }
}

static void agent_dispatch_frame(const uint8_t *frame, size_t frame_length)
{
    agent_status_t status = AGENT_STATUS_PAYLOAD_LENGTH;
    uint8_t command;
    uint16_t sequence, length;
    const uint8_t *data;

    if (frame_length < AGENT_HEADER_SIZE || frame[0] != AGENT_PROTOCOL_VERSION)
    {
        return;
    }
    command = frame[1];
    sequence = agent_read_u16_le(frame + 2U);
    length = agent_read_u16_le(frame + 4U);
    if (length > AGENT_V2_MAX_PAYLOAD || frame_length != AGENT_HEADER_SIZE + length)
    {
        return;
    }
    data = frame + AGENT_HEADER_SIZE;
    if (command == AGENT_CMD_HELLO)
    {
        if (!length)
        {
            reset_session(true);
            s_last_command = s_now;
            agent_send_ack(sequence, command, AGENT_STATUS_OK);
            send_caps(sequence);
        }
        else
        {
            agent_send_ack(sequence, command, AGENT_STATUS_PAYLOAD_LENGTH);
        }
        return;
    }
    if (!s_session_active)
    {
        agent_send_ack(sequence, command, AGENT_STATUS_VERSION);
        return;
    }
    s_last_command = s_now;

    /* Queries returning their own response leave immediately. All other
     * paths, including invalid query lengths, share one ACK below. */
    switch (command)
    {
        case AGENT_CMD_CAPS_EXT:
            if (!feature_mask())
            {
                status = AGENT_STATUS_COMMAND;
            }
            else if (!length)
            {
                uint8_t features[4];
                agent_write_u32_le(features, feature_mask());
                agent_send_payload(AGENT_CONTROL, command, sequence, features, sizeof(features));
                return;
            }
            break;
#if AGENT_ENABLE_STATS
        case AGENT_CMD_STATS:
            if (!length)
            {
                send_stats(sequence);
                return;
            }
            break;
#endif
#if AGENT_ENABLE_LOG
        case AGENT_CMD_LOG_SET:
            status = Agent_LogSet(data, length);
            break;
        case AGENT_CMD_LOG_STATS:
            if (!length)
            {
                send_log_stats(sequence);
                return;
            }
            break;
#endif
        case AGENT_CMD_GROUP_SET:
        case AGENT_CMD_GROUP_CLEAR:
            status = set_group(command, data, length);
            break;
        case AGENT_CMD_PING:
            if (!length)
            {
                status = AGENT_STATUS_OK;
            }
            break;
#if AGENT_ENABLE_IMAGE
        case AGENT_CMD_IMAGE_CTRL:
            if (length == 1U && data[0] <= 100U)
            {
                Agent_ImageRate(data[0]);
                status = AGENT_STATUS_OK;
            }
            break;
#endif
#if AGENT_ENABLE_TRIGGER
        case AGENT_CMD_TRIGGER:
            status = handle_trigger(data, length);
            break;
#endif
#if AGENT_ENABLE_PARAM_FLASH
        case AGENT_CMD_PARAM_LIST:
            if (!length)
            {
                /* A list query has no body. Its header is already local. */
                size_t size = Agent_ParameterList(s_rx);
                if (size)
                {
                    agent_send_payload(AGENT_CONTROL, command, sequence, s_rx, size);
                    return;
                }
                status = AGENT_STATUS_FLASH;
            }
            break;
        case AGENT_CMD_PARAM_REMOVE:
        case AGENT_CMD_PERSIST:
#endif
        case AGENT_CMD_WRITE:
        case AGENT_CMD_READ:
            handle_scalar(command, sequence, data, length);
            return;
        default:
            status = AGENT_STATUS_COMMAND;
            break;
    }
    agent_send_ack(sequence, command, status);
}

void Agent_Init(void)
{
    reset_session(false);
    s_rx_length = 0U;
    s_rx_discard = false;
    s_now = 0U;
    s_last_command = 0U;
}

void Agent_RxBytes(const uint8_t *data, size_t length)
{
    size_t index;
    if (!data)
    {
        return;
    }
    for (index = 0U; index < length; ++index)
    {
        if (!data[index])
        {
            size_t decoded;
            if (!s_rx_discard && s_rx_length &&
                agent_cobs_decode(s_rx, s_rx_length, s_rx, AGENT_MAX_FRAME, &decoded))
            {
                agent_dispatch_frame(s_rx, decoded);
            }
            s_rx_length = 0U;
            s_rx_discard = false;
        }
        else if (s_rx_length < sizeof(s_rx))
        {
            s_rx[s_rx_length++] = data[index];
        }
        else
        {
            /* Keep the buffer full until the next delimiter. */
            s_rx_discard = true;
        }
    }
}

void Agent_Process(uint32_t now_ms)
{
    s_now = now_ms;
    if (s_session_active && now_ms - s_last_command >= AGENT_SESSION_TIMEOUT_MS)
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
    bool active;
    Agent_PortLock();
    active = s_session_active;
    Agent_PortUnlock();
    return active ? agent_send_payload(AGENT_IMAGE, AGENT_CMD_IMAGE_CHUNK, sequence, data, length) : -1;
}
#endif
