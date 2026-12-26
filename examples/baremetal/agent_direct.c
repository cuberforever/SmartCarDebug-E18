#include "agent_direct.h"

static const agent_memory_range_t *s_ranges;
static size_t s_count;
static const uint8_t *s_build;
static uint64_t s_boot;

bool Agent_DirectStart(const agent_memory_range_t *ranges, size_t count,
                       const uint8_t build_id[16], uint64_t boot_id)
{
    size_t i, j;
    if (!ranges || !count || !build_id || !boot_id)
    {
        return false;
    }
    for (i = 0U; i < count; ++i)
    {
        if (ranges[i].end <= ranges[i].start)
        {
            return false;
        }
        /* Reject ambiguous permissions on overlapping windows. */
        for (j = 0U; j < i; ++j)
        {
            if (ranges[j].start < ranges[i].end && ranges[i].start < ranges[j].end)
            {
                return false;
            }
        }
    }
    s_ranges = ranges;
    s_count = count;
    s_build = build_id;
    s_boot = boot_id;
    Agent_Loop_Init();
    return true;
}

/* No Agent API may be called in an interrupt or a second task on this port. */
void Agent_PortLock(void) {}
void Agent_PortUnlock(void) {}

void Agent_PortIdentity(uint8_t build[16], uint64_t *boot, uint8_t *big_endian)
{
    const uint16_t one = 1U;
    memcpy(build, s_build, 16U);
    *boot = s_boot;
    *big_endian = *(const unsigned char *)&one == 0U;
}

bool Agent_PortMemoryAllowed(uint32_t address, uint8_t length, bool write)
{
    return Agent_MemoryAllowed(s_ranges, s_count, address, length, write);
}

void Agent_PortRead(uint32_t address, uint8_t *data, uint8_t length)
{
    Agent_MemoryRead(address, data, length);
}

void Agent_PortWrite(uint32_t address, const uint8_t *data, uint8_t length)
{
    Agent_MemoryWrite(address, data, length);
}
