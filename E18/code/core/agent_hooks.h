#ifndef SMARTCAR_AGENT_HOOKS_H
#define SMARTCAR_AGENT_HOOKS_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "agent_config.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Implement these seven functions in exactly one board adapter. None of them
 * may re-enter the Agent. A single-threaded polling loop can use empty locks. */
typedef enum
{
    AGENT_CONTROL = 0,
    AGENT_TELEMETRY = 1,
    AGENT_IMAGE = 2
} agent_channel_t;

/* Copy one complete COBS frame, delimiter included. Return 0 on acceptance
 * or -1 on backpressure. The pointer is invalid after return. Never wait. */
int Agent_PortSubmit(agent_channel_t channel, const uint8_t *data, size_t length);

/* Addresses are 32-bit target addresses, never host pointers. Authorize the
 * whole range and direction. Read/Write receive aligned 1/2/4-byte accesses
 * only, in target byte order. Shared scalars need volatile or synchronization. */
bool Agent_PortMemoryAllowed(uint32_t address, uint8_t length, bool write);
void Agent_PortRead(uint32_t address, uint8_t *data, uint8_t length);
void Agent_PortWrite(uint32_t address, const uint8_t *data, uint8_t length);

/* Bounded critical section shared by sampling, configuration, LOG and image.
 * No wire I/O, address callbacks or application events inside this lock. */
void Agent_PortLock(void);
void Agent_PortUnlock(void);

/* The build ID matches the ELF. The boot token is stable across HELLOs. */
void Agent_PortIdentity(uint8_t build[16], uint64_t *boot, uint8_t *big_endian);

typedef struct
{
    uint32_t dropped[3];
    uint32_t peak_bytes[3];
    uint32_t timeouts;
    uint32_t link_resets;
    uint32_t rx_overflows;
    uint32_t missed_sample_ticks;
    uint32_t max_interval_us;
} agent_tx_stats_t;

#if AGENT_ENABLE_STATS
void Agent_PortStats(agent_tx_stats_t *stats);
#endif

#ifdef __cplusplus
}
#endif
#endif
