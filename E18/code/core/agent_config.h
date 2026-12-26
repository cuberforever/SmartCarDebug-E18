#ifndef SMARTCAR_AGENT_CONFIG_H
#define SMARTCAR_AGENT_CONFIG_H

/* Pass the same -D options to every translation unit. The polling core needs
 * only the standard C library and the seven functions in agent_hooks.h. */
#ifndef AGENT_ENABLE_STATS
#define AGENT_ENABLE_STATS          (0)
#endif
#ifndef AGENT_ENABLE_LOG
#define AGENT_ENABLE_LOG            (0)
#endif
#ifndef AGENT_ENABLE_IMAGE
#define AGENT_ENABLE_IMAGE          (0)
#endif
#ifndef AGENT_ENABLE_PARAM_FLASH
#define AGENT_ENABLE_PARAM_FLASH    (0)
#endif
#if defined(SMARTCAR_ENABLE_FLASH) && !SMARTCAR_ENABLE_FLASH
#undef AGENT_ENABLE_PARAM_FLASH
#define AGENT_ENABLE_PARAM_FLASH    (0)
#endif
#ifndef AGENT_ENABLE_TRIGGER
#define AGENT_ENABLE_TRIGGER        (0)
#endif

#define AGENT_PROTOCOL_VERSION      (2U)
#define AGENT_V2_MAX_PAYLOAD        (480U)
#define AGENT_GROUP_COUNT           (4U)
#define AGENT_GROUP_SLOTS           (32U) /* across all groups */
#define AGENT_HEADER_SIZE           (6U)
#define AGENT_SESSION_TIMEOUT_MS    (6000U)

/* Includes the COBS overhead and the terminating zero. */
#define AGENT_WIRE_SIZE(payload)    (AGENT_HEADER_SIZE + (payload) + \
                                    (AGENT_HEADER_SIZE + (payload)) / 254U + 2U)
#define AGENT_MAX_WIRE_FRAME        AGENT_WIRE_SIZE(AGENT_V2_MAX_PAYLOAD)
#define AGENT_SAMPLE_MAX_PAYLOAD    (17U + AGENT_GROUP_SLOTS * 4U)

#endif
