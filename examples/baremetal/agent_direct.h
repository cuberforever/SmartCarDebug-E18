#ifndef SMARTCAR_AGENT_DIRECT_H
#define SMARTCAR_AGENT_DIRECT_H

#include "agent_loop.h"
#include "agent_memory.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Optional polling adapter for a single-core MCU with a flat 32-bit RAM map.
 * Keep the ranges and build ID alive until the last call into the Agent.
 * A true return means the loop has been initialized and is ready for RX. */
bool Agent_DirectStart(const agent_memory_range_t *ranges, size_t count,
                       const uint8_t build_id[16], uint64_t boot_id);

#ifdef __cplusplus
}
#endif
#endif
