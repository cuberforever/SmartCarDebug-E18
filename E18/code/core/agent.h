#ifndef AGENT_H
#define AGENT_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define AGENT_PROTOCOL_VERSION       (2U)
#define AGENT_V2_MAX_PAYLOAD         (480U)
#define AGENT_GROUP_COUNT            (4U)
#define AGENT_GROUP_SLOTS            (32U)
#ifndef AGENT_ENABLE_IMAGE
#define AGENT_ENABLE_IMAGE          (0)
#endif
#ifndef AGENT_ENABLE_STATS
#define AGENT_ENABLE_STATS          (0)
#endif

#define AGENT_CMD_STATS              (12U)
#define AGENT_CMD_PERSIST            (22U)
#define AGENT_CMD_PARAM_LIST         (23U)
#define AGENT_CMD_PARAM_REMOVE       (24U)
#define AGENT_FEATURE_PARAM_LIST     (1U << 3U)
#define AGENT_CMD_CAPS_EXT           (29U)
#define AGENT_FEATURE_STATS          (1U << 0U)
#define AGENT_FEATURE_LOG            (1U << 1U)
#define AGENT_FEATURE_PARAM_FLASH    (1U << 2U)
#ifndef AGENT_ENABLE_PARAM_FLASH
#define AGENT_ENABLE_PARAM_FLASH     (0)
#endif
#if defined(SMARTCAR_ENABLE_FLASH) && !SMARTCAR_ENABLE_FLASH
#undef AGENT_ENABLE_PARAM_FLASH
#define AGENT_ENABLE_PARAM_FLASH     (0)
#endif
#ifndef AGENT_ENABLE_LOG
#define AGENT_ENABLE_LOG             (0)
#endif

typedef enum
{
    AGENT_CMD_HELLO = 0,
    AGENT_CMD_WRITE = 4,
    AGENT_CMD_ACK = 5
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
    AGENT_STATUS_FLASH = 14
} agent_status_t;

/*
 * Variables shared with firmware tasks must be volatile or protected by
 * task-side synchronization. The Agent performs aligned single 8/16/32-bit
 * accesses for the supported scalar sizes.
 */
typedef enum
{
    AGENT_CONTROL = 0,
    AGENT_TELEMETRY = 1,
    AGENT_IMAGE = 2
} agent_channel_t;

int Agent_PortSubmit(agent_channel_t channel, const uint8_t *data, size_t length);
bool Agent_PortMemoryAllowed(uint32_t address, uint8_t length, bool write);
void Agent_PortRead(uint32_t address, uint8_t *data, uint8_t length);
void Agent_PortWrite(uint32_t address, const uint8_t *data, uint8_t length);
void Agent_PortLock(void);
void Agent_PortUnlock(void);
void Agent_PortIdentity(uint8_t build[16], uint64_t *boot, uint8_t *big_endian);
#if AGENT_ENABLE_PARAM_FLASH
void Agent_RestoreParameters(void);
size_t Agent_ParameterList(uint8_t payload[AGENT_V2_MAX_PAYLOAD]);
agent_status_t Agent_RemoveParameter(const uint8_t build[16], uint32_t address,
                                     const uint8_t *expected, uint8_t length);
agent_status_t Agent_SaveParameter(uint32_t address, const uint8_t *value, uint8_t length);
#endif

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

void Agent_Init(void);
void Agent_RxBytes(const uint8_t *data, size_t length);
void Agent_Process(uint32_t now_ms);
void Agent_Poll(uint32_t now_ms);
void Agent_SampleV2(uint32_t now_ms, uint64_t now_us);

#if AGENT_ENABLE_IMAGE
int Agent_SendImageChunk(uint16_t sequence, const uint8_t *data, size_t length);
#endif

#ifdef __cplusplus
}
#endif

#endif /* AGENT_H */
