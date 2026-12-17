#ifndef SMARTCAR_AGENT_LOOP_H
#define SMARTCAR_AGENT_LOOP_H

#include "agent.h"

/* A polling, single-core UART or USB adapter for ports without FreeRTOS. */
void Agent_Loop_Init(void);
/* If false, retain the byte and retry it after polling TX. */
bool Agent_Loop_RxByte(uint8_t byte);
void Agent_Loop_Poll(uint32_t milliseconds);

/* The board function copies the full accepted byte range before returning true. */
bool Agent_Board_TrySend(const uint8_t *bytes, size_t count);

#endif
