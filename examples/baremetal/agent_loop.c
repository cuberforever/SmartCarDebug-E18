#include "agent_loop.h"
#include <string.h>

#define RECORD_SIZE (512U)
#define CONTROL_SLOTS (3U)
#define SAMPLE_SLOTS (4U)

typedef struct
{
    size_t bytes;
    uint8_t data[RECORD_SIZE];
} agent_record_t;

typedef struct
{
    agent_record_t *records;
    unsigned capacity;
    unsigned read;
    unsigned pending;
} agent_ring_t;

static agent_record_t control_records[CONTROL_SLOTS];
static agent_record_t sample_records[SAMPLE_SLOTS];
static agent_ring_t control = {control_records, CONTROL_SLOTS, 0U, 0U};
static agent_ring_t sample = {sample_records, SAMPLE_SLOTS, 0U, 0U};

int Agent_PortSubmit(agent_channel_t channel, const uint8_t *data, size_t length)
{
    agent_ring_t *ring;
    unsigned index;
    if (channel == AGENT_IMAGE || !length || length > RECORD_SIZE)
    {
        return -1;
    }
    ring = channel == AGENT_CONTROL ? &control : &sample;
    if (ring->pending == ring->capacity)
    {
        return -1;
    }
    index = (ring->read + ring->pending) % ring->capacity;
    ring->records[index].bytes = length;
    memcpy(ring->records[index].data, data, length);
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
    if (ring->pending && Agent_Board_TrySend(ring->records[ring->read].data, ring->records[ring->read].bytes))
    {
        ring->read = (ring->read + 1U) % ring->capacity;
        --ring->pending;
    }
}
