#ifndef SMARTCAR_AGENT_PORT_H
#define SMARTCAR_AGENT_PORT_H

#include "agent.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Once after board clocks and RAM are ready, before starting the scheduler.
 * Failure is fatal: tasks or peripherals may already have been allocated. */
bool Agent_PortStart(void);

/* Call frequently from the main loop on polling ports. RTOS ports own their
 * tasks and need no polling. Never call the RX parser from a second context. */
void Agent_PortRunOnce(void);

#ifdef __cplusplus
}
#endif
#endif
