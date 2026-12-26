#ifndef AGENT_H
#define AGENT_H

#include "agent_hooks.h"

#ifdef __cplusplus
extern "C" {
#endif

#define AGENT_CMD_STATS              (12U)
#define AGENT_CMD_PERSIST            (22U)
#define AGENT_CMD_PARAM_LIST         (23U)
#define AGENT_CMD_PARAM_REMOVE       (24U)
#define AGENT_CMD_TRIGGER            (25U)
#define AGENT_CMD_CAPS_EXT           (29U)
#define AGENT_FEATURE_STATS          (1U << 0U)
#define AGENT_FEATURE_LOG            (1U << 1U)
#define AGENT_FEATURE_PARAM_FLASH    (1U << 2U)
#define AGENT_FEATURE_PARAM_LIST     (1U << 3U)
#define AGENT_FEATURE_TRIGGER        (1U << 4U)
#define AGENT_TRIGGER_START          (1U)

typedef enum
{
    AGENT_CMD_HELLO = 0,
    AGENT_CMD_WRITE = 4,
    AGENT_CMD_ACK = 5,
    AGENT_CMD_CAPS = 8,
    AGENT_CMD_GROUP_SET = 9,
    AGENT_CMD_GROUP_CLEAR = 10,
    AGENT_CMD_GROUP_SAMPLE = 11,
    AGENT_CMD_READ = 13,
    AGENT_CMD_READ_VALUE = 14,
    AGENT_CMD_PING = 15,
    AGENT_CMD_IMAGE_CTRL = 16,
    AGENT_CMD_IMAGE_CHUNK = 17
} agent_command_t;

typedef enum
{
    AGENT_STATUS_OK = 0,
    AGENT_STATUS_VERSION = 1,
    AGENT_STATUS_COMMAND = 2,
    AGENT_STATUS_PAYLOAD_LENGTH = 3,
    AGENT_STATUS_ADDRESS_ZERO = 4,
    AGENT_STATUS_ADDRESS_OVERFLOW = 5,
    AGENT_STATUS_ADDRESS_RANGE = 6,
    AGENT_STATUS_ALIGNMENT = 7,
    AGENT_STATUS_LENGTH = 8,
    AGENT_STATUS_PERIOD = 9,
    AGENT_STATUS_SUB_FULL = 10,
    AGENT_STATUS_SUB_UNKNOWN = 11,
    AGENT_STATUS_SUB_EXISTS = 12,
    AGENT_STATUS_VALUE_CHANGED = 13,
    AGENT_STATUS_FLASH = 14,
    AGENT_STATUS_TRIGGER_REJECTED = 15
} agent_status_t;

/* Shared validation for live access, sampling and Flash restore. */
agent_status_t Agent_ValidateAccess(uint32_t address, uint8_t length, bool write);

/* One command owner. Feed arbitrary transport fragments in order. Call Process
 * before RX each iteration and SampleV2 from one timer task, or call Poll
 * for both in a single loop. Init drops partial frames and session state. */
void Agent_Init(void);
void Agent_RxBytes(const uint8_t *data, size_t length);
void Agent_Process(uint32_t now_ms);
void Agent_Poll(uint32_t now_ms);
void Agent_SampleV2(uint32_t now_ms, uint64_t now_us);

#if AGENT_ENABLE_TRIGGER
/* Register on the command owner before HELLO. NULL disables the capability.
 * The binding survives Init and reconnects. Validate interlocks and enqueue
 * a bounded event only. Returning true confirms acceptance, not execution. */
typedef bool (*agent_trigger_handler_t)(uint8_t action_id, uint32_t request_id, void *context);
void Agent_SetTriggerHandler(agent_trigger_handler_t handler, void *context);
#endif

#if AGENT_ENABLE_PARAM_FLASH
void Agent_RestoreParameters(void);
size_t Agent_ParameterList(uint8_t payload[AGENT_V2_MAX_PAYLOAD]);
agent_status_t Agent_RemoveParameter(const uint8_t build[16], uint32_t address,
                                     const uint8_t *expected, uint8_t length);
agent_status_t Agent_SaveParameter(uint32_t address, const uint8_t *value, uint8_t length);
#endif

#if AGENT_ENABLE_IMAGE
int Agent_SendImageChunk(uint16_t sequence, const uint8_t *data, size_t length);
#endif

#ifdef __cplusplus
}
#endif

#endif /* AGENT_H */
