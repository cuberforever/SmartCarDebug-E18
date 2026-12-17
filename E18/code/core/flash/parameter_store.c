#include "agent.h"

#if AGENT_ENABLE_PARAM_FLASH
#include "flash_store.h"
#include <string.h>

#define PARAMETER_SCHEMA  0x50415201U
#define PARAMETER_LIMIT   32U

typedef struct
{
    uint32_t address;
    uint8_t length;
    uint8_t value[4];
} parameter_entry_t;

typedef struct
{
    uint8_t build[16];
    parameter_entry_t entries[PARAMETER_LIMIT];
} parameter_record_t;

static parameter_record_t parameters;
static bool available;
extern const uint8_t smartcar_build_id[16];

static bool valid(uint32_t address, uint8_t length)
{
    return (length == 1U || length == 2U || length == 4U) && address &&
           address <= UINT32_MAX - length && !(address & (length - 1U)) &&
           Agent_PortMemoryAllowed(address, length, true);
}

static bool overlaps(const parameter_entry_t *entry, uint32_t address, uint8_t length)
{
    return entry->length && address < entry->address + entry->length &&
           entry->address < address + length;
}

void Agent_RestoreParameters(void)
{
    available = FlashStore_Init();
    bool loaded = available && FlashStore_Load(PARAMETER_SCHEMA, &parameters, sizeof(parameters));
    if (!loaded || memcmp(parameters.build, smartcar_build_id, sizeof(parameters.build)))
    {
        memset(&parameters, 0, sizeof(parameters));
        memcpy(parameters.build, smartcar_build_id, sizeof(parameters.build));
        /* Retire the previous build even if the user later rolls back. */
        if (loaded)
        {
            available = FlashStore_Save(PARAMETER_SCHEMA, &parameters, sizeof(parameters));
        }
        return;
    }
    for (size_t i = 0U; i < PARAMETER_LIMIT; ++i)
    {
        parameter_entry_t *entry = &parameters.entries[i];
        bool accept = valid(entry->address, entry->length);
        for (size_t j = 0U; accept && j < i; ++j)
        {
            accept = !overlaps(&parameters.entries[j], entry->address, entry->length);
        }
        if (accept)
        {
            Agent_PortWrite(entry->address, entry->value, entry->length);
        }
        else
        {
            memset(entry, 0, sizeof(*entry));
        }
    }
}

/* Wire format is independent of compiler alignment and native endianness. */
size_t Agent_ParameterList(uint8_t payload[AGENT_V2_MAX_PAYLOAD])
{
#if 17U + 9U * PARAMETER_LIMIT > AGENT_V2_MAX_PAYLOAD
#error "Parameter list exceeds a v2 frame"
#endif
    if (!available)
    {
        return 0U;
    }
    memcpy(payload, parameters.build, 16U);
    size_t used = 17U;
    payload[16] = 0U;
    for (size_t i = 0U; i < PARAMETER_LIMIT; ++i)
    {
        const parameter_entry_t *entry = &parameters.entries[i];
        if (!entry->length)
        {
            continue;
        }
        ++payload[16];
        for (unsigned shift = 0U; shift < 32U; shift += 8U)
        {
            payload[used++] = (uint8_t)(entry->address >> shift);
        }
        payload[used++] = entry->length;
        memcpy(payload + used, entry->value, entry->length);
        used += entry->length;
    }
    return used;
}

static agent_status_t commit(parameter_entry_t *slot, const parameter_entry_t *replacement)
{
    parameter_entry_t previous = *slot;
    *slot = *replacement;
    if (FlashStore_Save(PARAMETER_SCHEMA, &parameters, sizeof(parameters)))
    {
        return AGENT_STATUS_OK;
    }
    *slot = previous;
    /* A failed erase/write may have damaged the only persistent copy. */
    available = false;
    return AGENT_STATUS_FLASH;
}

agent_status_t Agent_RemoveParameter(const uint8_t build[16], uint32_t address,
                                     const uint8_t *expected, uint8_t length)
{
    if (!available)
    {
        return AGENT_STATUS_FLASH;
    }
    if (!valid(address, length))
    {
        return AGENT_STATUS_ADDRESS_RANGE;
    }
    if (memcmp(build, parameters.build, sizeof(parameters.build)))
    {
        return AGENT_STATUS_VALUE_CHANGED;
    }
    for (size_t i = 0U; i < PARAMETER_LIMIT; ++i)
    {
        parameter_entry_t *entry = &parameters.entries[i];
        if (entry->length && entry->address == address)
        {
            if (entry->length != length || memcmp(entry->value, expected, length))
            {
                return AGENT_STATUS_VALUE_CHANGED;
            }
            const parameter_entry_t empty = {0};
            return commit(entry, &empty);
        }
    }
    return AGENT_STATUS_SUB_UNKNOWN;
}

agent_status_t Agent_SaveParameter(uint32_t address, const uint8_t *value, uint8_t length)
{
    uint8_t current[4];
    if (!available)
    {
        return AGENT_STATUS_FLASH;
    }
    if (!valid(address, length))
    {
        return AGENT_STATUS_ADDRESS_RANGE;
    }
    Agent_PortRead(address, current, length);
    if (memcmp(current, value, length) != 0)
    {
        return AGENT_STATUS_VALUE_CHANGED;
    }
    parameter_entry_t *slot = NULL;
    for (size_t i = 0U; i < PARAMETER_LIMIT; ++i)
    {
        parameter_entry_t *entry = &parameters.entries[i];
        if (!entry->length)
        {
            if (!slot)
            {
                slot = entry;
            }
        }
        else if (entry->address == address)
        {
            slot = entry;
        }
        else if (overlaps(entry, address, length))
        {
            return AGENT_STATUS_ADDRESS_RANGE;
        }
    }
    if (!slot)
    {
        return AGENT_STATUS_SUB_FULL;
    }
    parameter_entry_t replacement = {0};
    replacement.address = address;
    replacement.length = length;
    memcpy(replacement.value, value, length);
    return commit(slot, &replacement);
}
#endif
