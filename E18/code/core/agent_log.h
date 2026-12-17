#ifndef AGENT_LOG_H
#define AGENT_LOG_H

#include "agent.h"

#ifdef __cplusplus
extern "C" {
#endif

#if AGENT_ENABLE_LOG
#ifndef AGENT_LOG_FROM_ISR
#define AGENT_LOG_FROM_ISR 0
#endif
#define AGENT_LOG_CAPACITY 48U
#define AGENT_LOG_BODY 192U
#define AGENT_CMD_LOG_SET 19U
#define AGENT_CMD_LOG_EVENT 20U
#define AGENT_CMD_LOG_STATS 21U

typedef struct
{
    uint32_t file_key;
    uint32_t revision;
    uint8_t slot;
    bool keyed;
} agent_log_site_t;

typedef struct
{
    uint64_t micros;
    uint32_t generation;
    uint32_t revision;
    uint16_t id;
    bool alarm;
#if AGENT_LOG_FROM_ISR
    bool from_isr;
#endif
} agent_log_ticket_t;

typedef struct
{
    agent_log_ticket_t ticket;
    uint32_t sequence;
    uint8_t length;
    uint8_t truncated;
    char text[AGENT_LOG_BODY + 1U];
#if AGENT_LOG_FROM_ISR
    bool numeric;
#endif
} agent_log_record_t;

typedef struct
{
    uint32_t formatted;
    uint32_t sent;
    uint32_t queue_drops;
    uint32_t rate_limited;
    uint32_t truncated;
    uint32_t peak_depth;
} agent_log_stats_t;

#ifndef __cplusplus
#define AGENT_LOG_FIRST(first, ...) (first)
#define AGENT_LOG_NUMERIC(...) _Generic(AGENT_LOG_FIRST(__VA_ARGS__, 0), \
    char *: false, const char *: false, default: true)
#define AGENT_LOG_FINISH(...) _Generic(AGENT_LOG_FIRST(__VA_ARGS__, 0), \
    char *: Agent_LogFinish, const char *: Agent_LogFinish, default: Agent_LogFinishEvent)
#else
#define AGENT_LOG_NUMERIC(...) false
#define AGENT_LOG_FINISH(...) Agent_LogFinish
#endif

#if !AGENT_LOG_FROM_ISR
static inline void Agent_LogFinishEvent(const agent_log_ticket_t *ticket, ...) { (void)ticket; }
#endif

#define LOG(...) do {                                                     \
    static agent_log_site_t agent_log_site;                                \
    agent_log_ticket_t agent_log_ticket;                                    \
    if ((AGENT_LOG_FROM_ISR || !AGENT_LOG_NUMERIC(__VA_ARGS__)) &&           \
        Agent_LogBegin(&agent_log_site, __FILE__, __LINE__,                 \
                       AGENT_LOG_NUMERIC(__VA_ARGS__), &agent_log_ticket))  \
    {                                                                      \
        AGENT_LOG_FINISH(__VA_ARGS__)(&agent_log_ticket, __VA_ARGS__);       \
    }                                                                      \
} while (0)

bool Agent_LogBegin(agent_log_site_t *site, const char *file, uint32_t line, bool numeric,
                    agent_log_ticket_t *ticket);
#if AGENT_LOG_FROM_ISR
void Agent_LogFinishEvent(const agent_log_ticket_t *ticket, uint32_t event, uint32_t a, uint32_t b);
void Agent_LogRenderEvent(agent_log_record_t *record);
bool Agent_LogPortContext(bool *from_isr);
uint32_t Agent_LogPortLock(bool from_isr);
void Agent_LogPortUnlock(bool from_isr, uint32_t mask);
#endif
void Agent_LogFinish(const agent_log_ticket_t *ticket, const char *format, ...);
void Agent_LogReset(void);
agent_status_t Agent_LogSet(const uint8_t *data, size_t size);
size_t Agent_LogNext(uint8_t *output, size_t capacity, bool alarm);
void Agent_LogSent(unsigned count);
agent_log_stats_t Agent_LogStats(void);
uint64_t Agent_LogPortTimeUs(void); /* Called with the port lock held. */
bool Agent_LogPortPush(const agent_log_record_t *record, uint8_t *depth);
bool Agent_LogPortTake(agent_log_record_t *record, bool alarm);
bool Agent_LogRecordCurrent(const agent_log_record_t *record);
#else
#define LOG(...) ((void)0)
#endif

#ifdef __cplusplus
}
#endif
#endif
