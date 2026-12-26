#include "agent_log.h"

#if AGENT_ENABLE_LOG
#include "agent_codec.h"
#include <stdarg.h>
#include <stdio.h>

#define LOG_SET_HEADER 8U
#define LOG_RULE_SIZE 13U

typedef struct
{
    uint32_t file_key;
    uint32_t line;
    uint16_t id;
    uint16_t period_ms;
    bool alarm;
} log_rule_t;

static log_rule_t tables[2][AGENT_LOG_CAPACITY];
static volatile uint8_t active_count;
static uint8_t active_table;
static uint8_t staged_count;
static uint8_t staged_total;
static uint32_t staged_generation;
static uint32_t generation;
static uint32_t revision = 1U;
static uint32_t sequence;
static uint32_t last_ms[AGENT_LOG_CAPACITY];
static uint64_t touched;
static agent_log_stats_t stats;

static uint32_t basename_key(const char *file)
{
    const char *name = file;
    uint32_t hash = 2166136261U;
    for (; *file; ++file)
    {
        if (*file == '/' || *file == '\\')
        {
            name = file + 1;
        }
    }
    for (; *name; ++name)
    {
        uint8_t byte = (uint8_t)*name;
        if (byte >= 'A' && byte <= 'Z')
        {
            byte += 'a' - 'A';
        }
        hash = (hash ^ byte) * 16777619U;
    }
    return hash;
}

void Agent_LogReset(void)
{
    Agent_PortLock();
    active_count = 0U;
    generation = 0U;
    staged_generation = 0U;
    ++revision;
    Agent_PortUnlock();
}

agent_status_t Agent_LogSet(const uint8_t *data, size_t size)
{
    size_t rows;
    unsigned total;
    unsigned offset;
    unsigned i;
    unsigned j;
    uint32_t next;
    log_rule_t *candidate = tables[active_table ^ 1U];

    if (size < LOG_SET_HEADER || (size - LOG_SET_HEADER) % LOG_RULE_SIZE != 0U)
    {
        return AGENT_STATUS_PAYLOAD_LENGTH;
    }
    rows = (size - LOG_SET_HEADER) / LOG_RULE_SIZE;
    next = agent_read_u32_le(data);
    total = agent_read_u16_le(data + 4U);
    offset = agent_read_u16_le(data + 6U);
    if (total > AGENT_LOG_CAPACITY)
    {
        return AGENT_STATUS_SUB_FULL;
    }
    if (!next || next == generation || offset + rows > total || (total && !rows))
    {
        return AGENT_STATUS_LENGTH;
    }
    if (!offset)
    {
        staged_count = 0U;
        staged_total = (uint8_t)total;
        staged_generation = next;
    }
    if (staged_generation != next || total != staged_total || offset != staged_count)
    {
        return AGENT_STATUS_LENGTH;
    }
    for (i = offset; i < offset + rows; ++i)
    {
        const uint8_t *p = data + LOG_SET_HEADER + (i - offset) * LOG_RULE_SIZE;
        log_rule_t rule = {agent_read_u32_le(p), agent_read_u32_le(p + 4U),
                           agent_read_u16_le(p + 8U), agent_read_u16_le(p + 10U), p[12] != 0U};
        if (!rule.line || !rule.id || p[12] > 1U)
        {
            return AGENT_STATUS_LENGTH;
        }
        for (j = 0U; j < i; ++j)
        {
            const log_rule_t *prior = &candidate[j];
            if (prior->id == rule.id || (prior->file_key == rule.file_key && prior->line == rule.line))
            {
                return AGENT_STATUS_SUB_EXISTS;
            }
        }
        candidate[i] = rule;
    }
    staged_count = (uint8_t)(offset + rows);
    if (staged_count == staged_total)
    {
        Agent_PortLock();
        active_table ^= 1U;
        generation = next;
        ++revision;
        touched = 0U;
        active_count = staged_total;
        staged_generation = 0U;
        Agent_PortUnlock();
    }
    return AGENT_STATUS_OK;
}

#if AGENT_LOG_FROM_ISR
#define LOG_LOCK(ticket) uint32_t mask = Agent_LogPortLock((ticket)->from_isr)
#define LOG_UNLOCK(ticket) Agent_LogPortUnlock((ticket)->from_isr, mask)
#else
#define LOG_LOCK(ticket) Agent_PortLock()
#define LOG_UNLOCK(ticket) Agent_PortUnlock()
#endif

bool Agent_LogBegin(agent_log_site_t *site, const char *file, uint32_t line, bool numeric,
                    agent_log_ticket_t *ticket)
{
    const log_rule_t *rule;
    uint64_t bit;
    uint32_t now;

    if (!active_count)
    {
        return false;
    }
#if AGENT_LOG_FROM_ISR
    if (!Agent_LogPortContext(&ticket->from_isr) || (ticket->from_isr && !numeric))
    {
        return false;
    }
#else
    (void)numeric;
#endif
    LOG_LOCK(ticket);
    if (site->revision != revision)
    {
        unsigned i;
        if (!site->keyed)
        {
            site->file_key = basename_key(file);
            site->keyed = true;
        }
        for (i = 0U; i < active_count; ++i)
        {
            rule = &tables[active_table][i];
            if (rule->file_key == site->file_key && rule->line == line)
            {
                break;
            }
        }
        site->slot = (uint8_t)i;
        site->revision = revision;
    }
    if (site->slot >= active_count)
    {
        LOG_UNLOCK(ticket);
        return false;
    }
    rule = &tables[active_table][site->slot];
    ticket->micros = Agent_LogPortTimeUs();
    now = (uint32_t)(ticket->micros / 1000U);
    bit = (uint64_t)1U << site->slot;
    if ((touched & bit) && now - last_ms[site->slot] < rule->period_ms)
    {
        ++stats.rate_limited;
        LOG_UNLOCK(ticket);
        return false;
    }
    touched |= bit;
    last_ms[site->slot] = now;
    ticket->id = rule->id;
    ticket->alarm = rule->alarm;
    ticket->generation = generation;
    ticket->revision = revision;
    LOG_UNLOCK(ticket);
    return true;
}

static void log_submit(const agent_log_ticket_t *ticket, agent_log_record_t *record)
{
    uint8_t depth = 0U;
    record->ticket = *ticket;
    LOG_LOCK(ticket);
    if (ticket->revision == revision)
    {
        record->sequence = ++sequence;
        ++stats.formatted;
        stats.truncated += record->truncated;
        if (!Agent_LogPortPush(record, &depth))
        {
            ++stats.queue_drops;
        }
        if (depth > stats.peak_depth)
        {
            stats.peak_depth = depth;
        }
    }
    LOG_UNLOCK(ticket);
}

void Agent_LogFinish(const agent_log_ticket_t *ticket, const char *format, ...)
{
    agent_log_record_t record;
    int length;
    va_list args;
    va_start(args, format);
    length = vsnprintf(record.text, sizeof(record.text), format, args);
    va_end(args);
    if (length < 0)
    {
        return;
    }
#if AGENT_LOG_FROM_ISR
    record.numeric = false;
#endif
    record.truncated = (unsigned)length > AGENT_LOG_BODY;
    record.length = record.truncated ? AGENT_LOG_BODY : (uint8_t)length;
    log_submit(ticket, &record);
}

#if AGENT_LOG_FROM_ISR
void Agent_LogFinishEvent(const agent_log_ticket_t *ticket, uint32_t event, uint32_t a, uint32_t b)
{
    agent_log_record_t record;
    const uint32_t fields[] = {event, a, b};
    memcpy(record.text, fields, sizeof(fields));
    record.numeric = true;
    record.truncated = 0U;
    record.length = 0U;
    log_submit(ticket, &record);
}

void Agent_LogRenderEvent(agent_log_record_t *record)
{
    if (record->numeric)
    {
        uint32_t fields[3];
        int length;
        memcpy(fields, record->text, sizeof(fields));
        length = snprintf(record->text, sizeof(record->text), "event=%lu a=%lu b=%lu",
                          (unsigned long)fields[0], (unsigned long)fields[1], (unsigned long)fields[2]);
        record->length = length > 0 ? (uint8_t)length : 0U;
    }
}
#endif

bool Agent_LogRecordCurrent(const agent_log_record_t *record)
{
    bool current;
    Agent_PortLock();
    current = record->ticket.revision == revision && active_count != 0U;
    Agent_PortUnlock();
    return current;
}

size_t Agent_LogNext(uint8_t *output, size_t capacity, bool alarm)
{
    unsigned budget;
    agent_log_record_t record;
    for (budget = 0U; budget < 16U && Agent_LogPortTake(&record, alarm); ++budget)
    {
        uint8_t data[19U + AGENT_LOG_BODY];
        if (!Agent_LogRecordCurrent(&record))
        {
            continue;
        }
        agent_write_u32_le(data, record.ticket.generation);
        agent_write_u32_le(data + 4U, record.sequence);
        agent_write_u64_le(data + 8U, record.ticket.micros);
        agent_write_u16_le(data + 16U, record.ticket.id);
        data[18] = record.truncated;
#if AGENT_LOG_FROM_ISR
        Agent_LogRenderEvent(&record);
#endif
        memcpy(data + 19U, record.text, record.length);
        return encode_payload(AGENT_CMD_LOG_EVENT, (uint16_t)record.sequence, data,
                              19U + record.length, output, capacity);
    }
    return 0U;
}

void Agent_LogSent(unsigned count)
{
    Agent_PortLock();
    stats.sent += count;
    Agent_PortUnlock();
}

agent_log_stats_t Agent_LogStats(void)
{
    agent_log_stats_t snapshot;
    Agent_PortLock();
    snapshot = stats;
    Agent_PortUnlock();
    return snapshot;
}
#endif
