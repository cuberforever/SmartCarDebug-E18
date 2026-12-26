#ifndef SMARTCAR_AGENT_MEMORY_H
#define SMARTCAR_AGENT_MEMORY_H

/* Optional helpers for directly addressable, native-endian MCU RAM.
 * A process with virtual wire addresses should supply its own port instead. */
#include "agent_hooks.h"
#include <string.h>

typedef struct
{
    uint32_t start;
    uint32_t end;   /* exclusive */
    bool writable;
} agent_memory_range_t;

/* Agent_ValidateAccess already checks scalar width, alignment and overflow.
 * Test end - address so the range check itself cannot wrap. */
static inline bool Agent_MemoryAllowed(const agent_memory_range_t *ranges, size_t count,
                                       uint32_t address, uint8_t length, bool write)
{
    size_t i;
    for (i = 0U; i < count; ++i)
    {
        if (length && address >= ranges[i].start && address < ranges[i].end &&
            length <= ranges[i].end - address && (!write || ranges[i].writable))
        {
            return true;
        }
    }
    return false;
}

/* Use one aligned volatile access. Wire buffers can be unaligned. */
static inline void Agent_MemoryRead(uint32_t address, uint8_t *data, uint8_t length)
{
    switch (length)
    {
        case 1U:
            data[0] = *(volatile const uint8_t *)(uintptr_t)address;
            break;
        case 2U:
        {
            uint16_t value = *(volatile const uint16_t *)(uintptr_t)address;
            memcpy(data, &value, sizeof(value));
            break;
        }
        case 4U:
        {
            uint32_t value = *(volatile const uint32_t *)(uintptr_t)address;
            memcpy(data, &value, sizeof(value));
            break;
        }
        default:
            break;
    }
}

static inline void Agent_MemoryWrite(uint32_t address, const uint8_t *data, uint8_t length)
{
    switch (length)
    {
        case 1U:
            *(volatile uint8_t *)(uintptr_t)address = data[0];
            break;
        case 2U:
        {
            uint16_t value;
            memcpy(&value, data, sizeof(value));
            *(volatile uint16_t *)(uintptr_t)address = value;
            break;
        }
        case 4U:
        {
            uint32_t value;
            memcpy(&value, data, sizeof(value));
            *(volatile uint32_t *)(uintptr_t)address = value;
            break;
        }
        default:
            break;
    }
}

#endif
