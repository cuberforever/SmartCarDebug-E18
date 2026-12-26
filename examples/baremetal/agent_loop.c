#include "agent_loop.h"
#include <string.h>

/* A polling, single-owner port. A HELLO can enqueue two control replies.
 * Size each lane for its largest wire frame instead of 512 bytes per slot. */
#define CONTROL_SLOTS (3U)
#define SAMPLE_SLOTS  AGENT_GROUP_COUNT

typedef struct
{
    uint8_t *data;
    uint16_t *length;
    size_t stride;
    uint8_t capacity;
    uint8_t read;
    uint8_t pending;
} agent_ring_t;

static uint8_t control_data[CONTROL_SLOTS * AGENT_MAX_WIRE_FRAME];
static uint8_t sample_data[SAMPLE_SLOTS * AGENT_WIRE_SIZE(AGENT_SAMPLE_MAX_PAYLOAD)];
static uint16_t control_length[CONTROL_SLOTS], sample_length[SAMPLE_SLOTS];
static agent_ring_t control = {control_data, control_length, sizeof(control_data) / CONTROL_SLOTS,
                               CONTROL_SLOTS, 0U, 0U};
static agent_ring_t sample = {sample_data, sample_length, sizeof(sample_data) / SAMPLE_SLOTS,
                              SAMPLE_SLOTS, 0U, 0U};

int Agent_PortSubmit(agent_channel_t channel, const uint8_t *data, size_t length)
{
    agent_ring_t *ring = channel == AGENT_CONTROL ? &control : &sample;
    unsigned index;
    if ((channel != AGENT_CONTROL && channel != AGENT_TELEMETRY) ||
        !data || !length || length > ring->stride || ring->pending == ring->capacity)
    {
        return -1;
    }
    index = ((unsigned)ring->read + ring->pending) % ring->capacity;
    ring->length[index] = (uint16_t)length;
    memcpy(ring->data + index * ring->stride, data, length);
    ++ring->pending;
    return 0;
}

void Agent_Loop_Init(void)
{
    control.read = control.pending = sample.read = sample.pending = 0U;
    Agent_Init();
}

bool Agent_Loop_RxByte(uint8_t byte)
{
    if (control.pending + 2U <= control.capacity)
    {
        Agent_RxBytes(&byte, 1U);
        return true;
    }
    return false;
}

void Agent_Loop_Poll(uint32_t milliseconds)
{
    agent_ring_t *ring;
    Agent_Poll(milliseconds);
    ring = control.pending ? &control : &sample;
    if (ring->pending && Agent_Board_TrySend(ring->data + ring->read * ring->stride,
                                             ring->length[ring->read]))
    {
        ring->read = (uint8_t)((ring->read + 1U) % ring->capacity);
        --ring->pending;
    }
}
