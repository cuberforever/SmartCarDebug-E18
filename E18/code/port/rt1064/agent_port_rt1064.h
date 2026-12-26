#ifndef AGENT_PORT_RT1064_H
#define AGENT_PORT_RT1064_H

#include "agent_port.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Override per target without editing the portable Agent. Byte counts exclude
 * FreeRTOS's ring sentinel. Stack size uses StackType_t words. */
#ifndef AGENT_RT1064_CONTROL_BYTES
#define AGENT_RT1064_CONTROL_BYTES    2048U
#endif
#ifndef AGENT_RT1064_TELEMETRY_BYTES
#define AGENT_RT1064_TELEMETRY_BYTES  6144U
#endif
#ifndef AGENT_RT1064_IMAGE_BYTES
#define AGENT_RT1064_IMAGE_BYTES      16384U
#endif
#ifndef AGENT_RT1064_LOG_ALARM_SLOTS
#define AGENT_RT1064_LOG_ALARM_SLOTS  4U
#endif
#ifndef AGENT_RT1064_LOG_ORDINARY_SLOTS
#define AGENT_RT1064_LOG_ORDINARY_SLOTS 12U
#endif
#ifndef AGENT_RT1064_TX_TIMEOUT_MS
#define AGENT_RT1064_TX_TIMEOUT_MS    10U
#endif
#ifndef AGENT_RT1064_RX_STACK_WORDS
#define AGENT_RT1064_RX_STACK_WORDS   4096U
#endif

/* Call once, after board clocks/application defaults and before the scheduler.
 * Initializes the core, restores optional parameters, starts CDC and creates
 * RX, TX, sampling and optional image tasks. Failure requires a board reset. */
bool Agent_RT1064_Start(void);

/* Existing integrations owning their own RX task may still call Init and
 * these hooks instead of Start. Do not mix the two initialization paths. */
bool Agent_RT1064_Init(void);
bool Agent_RT1064_CanReceive(void);
bool Agent_RT1064_CheckLink(void);
void Agent_RT1064_RxOverflow(void);
agent_tx_stats_t Agent_RT1064_TxStats(void);

#ifdef __cplusplus
}
#endif
#endif
