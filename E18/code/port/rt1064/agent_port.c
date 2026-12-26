#include "agent_memory.h"
#include "agent_port_rt1064.h"
#include "app_usb.h"
#include "FreeRTOS.h"
#include "task.h"
#include "semphr.h"
#include "stream_buffer.h"
#include "MIMXRT1064.h"
#include "smartcar_build_id.h"
#include <string.h>
#include "agent_log.h"
#if AGENT_ENABLE_LOG
#include "queue.h"
#endif
#if AGENT_ENABLE_IMAGE
#include "agent_image.h"
#endif

#define AGENT_USB_SEND_MAX_LENGTH (511U)
#define LINK_HEADER (6U)
#define CHANNEL_COUNT (2U + AGENT_ENABLE_IMAGE)
/* One command can emit HELLO ACK + CAPS or one maximum-size control frame.
 * Reserve full records before consuming the next complete RX frame. */
#define CONTROL_RESERVE (AGENT_MAX_WIRE_FRAME + LINK_HEADER)
#if AGENT_RT1064_CONTROL_BYTES < CONTROL_RESERVE || \
    AGENT_RT1064_TELEMETRY_BYTES < AGENT_WIRE_SIZE(AGENT_SAMPLE_MAX_PAYLOAD) + LINK_HEADER || \
    (AGENT_ENABLE_IMAGE && AGENT_RT1064_IMAGE_BYTES < AGENT_MAX_WIRE_FRAME + LINK_HEADER)
#error "Each RT1064 channel must hold at least one maximum-size record"
#endif
#if AGENT_MAX_WIRE_FRAME > AGENT_USB_SEND_MAX_LENGTH
#error "A v2 frame must fit the RT1064 USB send buffer"
#endif
/* The reference port advertises a 1 ms minimum and treats ticks as ms. */
typedef char agent_requires_1khz_tick[(configTICK_RATE_HZ == 1000U) ? 1 : -1];

static uint8_t control_storage[AGENT_RT1064_CONTROL_BYTES + 1U];
static uint8_t telemetry_storage[AGENT_RT1064_TELEMETRY_BYTES + 1U];
#if AGENT_ENABLE_IMAGE
static uint8_t image_storage[AGENT_RT1064_IMAGE_BYTES + 1U];
#endif
static StaticStreamBuffer_t stream_storage[CHANNEL_COUNT];
static StreamBufferHandle_t stream[CHANNEL_COUNT];
static StaticSemaphore_t wake_storage;
static SemaphoreHandle_t wake_tx;
static volatile uint32_t epoch = 1U;
static uint32_t command_epoch = 1U;
static volatile agent_tx_stats_t stats;
const uint8_t smartcar_build_id[16] = {SMARTCAR_BUILD_ID_BYTES};

#if AGENT_ENABLE_LOG
static StaticQueue_t log_queue_storage[2];
static uint8_t log_ordinary[AGENT_RT1064_LOG_ORDINARY_SLOTS * sizeof(agent_log_record_t)];
static uint8_t log_alarm[AGENT_RT1064_LOG_ALARM_SLOTS * sizeof(agent_log_record_t)];
static QueueHandle_t log_queue[2];
static uint32_t clock_last;
static uint64_t clock_cycles;

#if AGENT_LOG_FROM_ISR
bool Agent_LogPortContext(bool *from_isr)
{
    uint32_t irq = __get_IPSR();
    *from_isr = irq != 0U;
    return irq == 0U || (irq >= 16U &&
           NVIC_GetPriority((IRQn_Type)(irq - 16U)) >= configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY);
}

uint32_t Agent_LogPortLock(bool from_isr)
{
    if (from_isr)
    {
        return taskENTER_CRITICAL_FROM_ISR();
    }
    Agent_PortLock();
    return 0U;
}

void Agent_LogPortUnlock(bool from_isr, uint32_t mask)
{
    if (from_isr)
    {
        taskEXIT_CRITICAL_FROM_ISR(mask);
    }
    else
    {
        Agent_PortUnlock();
    }
}
#endif

uint64_t Agent_LogPortTimeUs(void)
{
    uint32_t now = DWT->CYCCNT;
    clock_cycles += (uint32_t)(now - clock_last);
    clock_last = now;
    return clock_cycles / (configCPU_CLOCK_HZ / 1000000U);
}

bool Agent_LogPortPush(const agent_log_record_t *record, uint8_t *depth)
{
    QueueHandle_t queue = log_queue[record->ticket.alarm];
#if AGENT_LOG_FROM_ISR
    if (record->ticket.from_isr)
    {
        BaseType_t wake = pdFALSE;
        if (xQueueSendFromISR(queue, record, &wake) != pdPASS)
        {
            return false;
        }
        *depth = (uint8_t)(uxQueueMessagesWaitingFromISR(log_queue[0]) +
                           uxQueueMessagesWaitingFromISR(log_queue[1]));
        (void)xSemaphoreGiveFromISR(wake_tx, &wake);
        portYIELD_FROM_ISR(wake);
        return true;
    }
#endif
    if (xQueueSend(queue, record, 0U) != pdPASS)
    {
        return false;
    }
    *depth = (uint8_t)(uxQueueMessagesWaiting(log_queue[0]) + uxQueueMessagesWaiting(log_queue[1]));
    (void)xSemaphoreGive(wake_tx);
    return true;
}

bool Agent_LogPortTake(agent_log_record_t *record, bool alarm)
{
    return xQueueReceive(log_queue[alarm], record, 0U) == pdPASS;
}
#endif

static void sample_task(void *unused)
{
    TickType_t deadline = xTaskGetTickCount();
    uint32_t previous = DWT->CYCCNT;
#if !AGENT_ENABLE_LOG
    uint64_t cycles = 0U;
#endif
    (void)unused;
    for (;;)
    {
        TickType_t now;
        uint32_t current;
        uint32_t elapsed_cycles;
        uint32_t interval_us;
        vTaskDelayUntil(&deadline, 1U);
        now = xTaskGetTickCount();
        if (now != deadline)
        {
            stats.missed_sample_ticks += (uint32_t)(now - deadline);
            deadline = now;
        }
        current = DWT->CYCCNT;
        elapsed_cycles = current - previous;
        interval_us = elapsed_cycles / (configCPU_CLOCK_HZ / 1000000U);
        if (interval_us > stats.max_interval_us)
        {
            stats.max_interval_us = interval_us;
        }
        previous = current;
#if AGENT_ENABLE_LOG
        uint64_t micros;
        Agent_PortLock();
        micros = Agent_LogPortTimeUs();
        Agent_PortUnlock();
        Agent_SampleV2(now, micros);
#else
        cycles += elapsed_cycles;
        Agent_SampleV2(now, cycles / (configCPU_CLOCK_HZ / 1000000U));
#endif
    }
}

#if AGENT_ENABLE_IMAGE
static void image_task(void *unused)
{
    (void)unused;
    for (;;)
    {
        unsigned budget;
        for (budget = 0U; budget < 8U && Agent_ImagePoll(); ++budget) {}
        vTaskDelay(1U);
    }
}
#endif

static const agent_memory_range_t s_memory_ranges[] =
{
    { 0x20000000U, 0x20070000U, true },
    { 0x20200000U, 0x20280000U, true }
};

static uint32_t get_epoch(const uint8_t *record)
{
    uint32_t result;
    memcpy(&result, record + 2U, sizeof(result));
    return result;
}

static size_t take_stream(unsigned channel, uint8_t *output, uint32_t *record_epoch)
{
    uint8_t header[LINK_HEADER];
    size_t length;
    if (xStreamBufferReceive(stream[channel], header, sizeof(header), 0) != sizeof(header))
    {
        return 0U;
    }
    length = (size_t)header[0] | ((size_t)header[1] << 8U);
    *record_epoch = get_epoch(header);
    if (!length || length > AGENT_MAX_WIRE_FRAME)
    {
        configASSERT(0);
        return 0U;
    }
    if (xStreamBufferReceive(stream[channel], output, length, 0) != length)
    {
        configASSERT(0);
        return 0U;
    }
    return length;
}

static void tx_task(void *unused)
{
    static uint8_t pending[AGENT_MAX_WIRE_FRAME];
    static uint8_t packet[AGENT_USB_SEND_MAX_LENGTH];
    size_t pending_length = 0U;
    uint32_t pending_epoch = 0U;
#if AGENT_ENABLE_LOG
    bool pending_log = false;
#if AGENT_ENABLE_IMAGE
    bool prefer_image = false;
#endif
#endif
    (void)unused;
    for (;;)
    {
        size_t used = 0U;
#if AGENT_ENABLE_LOG
        unsigned sent_logs = 0U;
#endif
        uint32_t active_epoch = epoch;
        while (used < sizeof(packet))
        {
            if (pending_length == 0U)
            {
                pending_length = take_stream(AGENT_CONTROL, pending, &pending_epoch);
                if (!pending_length)
                {
                    pending_length = take_stream(AGENT_TELEMETRY, pending, &pending_epoch);
                }
#if AGENT_ENABLE_LOG
                pending_log = false;
                if (!pending_length)
                {
                    pending_length = Agent_LogNext(pending, sizeof(pending), true);
                    pending_log = pending_length != 0U;
                }
#if AGENT_ENABLE_IMAGE
                if (!pending_length && prefer_image)
                {
                    pending_length = take_stream(AGENT_IMAGE, pending, &pending_epoch);
                    prefer_image = false;
                }
#endif
                if (!pending_length)
                {
                    pending_length = Agent_LogNext(pending, sizeof(pending), false);
                    pending_log = pending_length != 0U;
#if AGENT_ENABLE_IMAGE
                    prefer_image = pending_log;
#endif
                }
                if (pending_log)
                {
                    pending_epoch = active_epoch;
                }
#endif
#if AGENT_ENABLE_IMAGE
                if (!pending_length)
                {
                    pending_length = take_stream(AGENT_IMAGE, pending, &pending_epoch);
                }
#endif
                if (pending_length == 0U)
                {
                    break;
                }
            }
            if (pending_epoch != active_epoch)
            {
                pending_length = 0U;
                continue;
            }
            if (pending_length > sizeof(packet) - used)
            {
                break;
            }
            memcpy(packet + used, pending, pending_length);
            used += pending_length;
#if AGENT_ENABLE_LOG
            sent_logs += pending_log;
#endif
            pending_length = 0U;
        }
        if (used == 0U)
        {
            (void)xSemaphoreTake(wake_tx, portMAX_DELAY);
        }
        else if (active_epoch == epoch)
        {
            if (app_usb_send_timeout(packet, (uint32_t)used, AGENT_RT1064_TX_TIMEOUT_MS) != 0)
            {
                ++stats.timeouts;
                taskENTER_CRITICAL();
                if (active_epoch == epoch)
                {
                    ++epoch;
                }
                taskEXIT_CRITICAL();
            }
#if AGENT_ENABLE_LOG
            else if (sent_logs)
            {
                Agent_LogSent(sent_logs);
            }
#endif
        }
    }
}

/* RX can be preempted by the sample task. Drain USB in short chunks, checking
 * control queue headroom once per frame. Preserve a partially consumed chunk
 * under backpressure, and discard it on link reset or RX overflow. */
typedef struct
{
    uint8_t bytes[64];
    size_t offset, count;
} agent_rx_chunk_t;

static void receive_commands(agent_rx_chunk_t *chunk)
{
    bool reset = !Agent_RT1064_CheckLink();
    if (app_usb_recover_rx(reset))
    {
        Agent_RT1064_RxOverflow();
        reset = true;
    }
    if (reset)
    {
        chunk->offset = chunk->count = 0U;
        Agent_Init();
    }
    Agent_Process(xTaskGetTickCount());
    while (Agent_RT1064_CanReceive())
    {
        const uint8_t *start, *end;
        size_t part;
        if (chunk->offset == chunk->count)
        {
            chunk->offset = 0U;
            chunk->count = app_usb_read(chunk->bytes, sizeof(chunk->bytes));
            if (!chunk->count)
            {
                break;
            }
        }
        start = chunk->bytes + chunk->offset;
        part = chunk->count - chunk->offset;
        end = memchr(start, 0, part);
        if (end)
        {
            part = (size_t)(end - start) + 1U;
        }
        Agent_RxBytes(start, part);
        chunk->offset += part;
    }
}

static void command_task(void *unused)
{
    agent_rx_chunk_t chunk = {0};
    (void)unused;
    app_usb_set_rx_task(xTaskGetCurrentTaskHandle());
    for (;;)
    {
        app_usb_wait_event(1U);
        receive_commands(&chunk);
    }
}

bool Agent_RT1064_Start(void)
{
    Agent_Init();
#if AGENT_ENABLE_PARAM_FLASH
    Agent_RestoreParameters();
#endif
    return app_usb_init() == 0 && Agent_RT1064_Init() &&
           xTaskCreate(command_task, "usb", AGENT_RT1064_RX_STACK_WORDS, NULL, 4U, NULL) == pdPASS;
}

bool Agent_PortStart(void)
{
    return Agent_RT1064_Start();
}

void Agent_PortRunOnce(void)
{
    /* FreeRTOS owns the RX, TX and sampling tasks. */
}

bool Agent_RT1064_Init(void)
{
    stream[0] = xStreamBufferCreateStatic(sizeof(control_storage), 1, control_storage, &stream_storage[0]);
    stream[1] = xStreamBufferCreateStatic(sizeof(telemetry_storage), 1, telemetry_storage, &stream_storage[1]);
#if AGENT_ENABLE_IMAGE
    stream[2] = xStreamBufferCreateStatic(sizeof(image_storage), 1, image_storage, &stream_storage[2]);
#endif
    wake_tx = xSemaphoreCreateBinaryStatic(&wake_storage);
    CoreDebug->DEMCR |= CoreDebug_DEMCR_TRCENA_Msk;
    DWT->CTRL |= DWT_CTRL_CYCCNTENA_Msk;
#if AGENT_ENABLE_LOG
    clock_last = DWT->CYCCNT;
    log_queue[0] = xQueueCreateStatic(AGENT_RT1064_LOG_ORDINARY_SLOTS, sizeof(agent_log_record_t),
                                      log_ordinary, &log_queue_storage[0]);
    log_queue[1] = xQueueCreateStatic(AGENT_RT1064_LOG_ALARM_SLOTS, sizeof(agent_log_record_t),
                                      log_alarm, &log_queue_storage[1]);
    if (!log_queue[0] || !log_queue[1])
    {
        return false;
    }
#endif
    return stream[0] && stream[1] && wake_tx &&
#if AGENT_ENABLE_IMAGE
           stream[2] &&
#endif
           xTaskCreate(tx_task, "agent_tx", 512U, NULL, 3U, NULL) == pdPASS &&
           xTaskCreate(sample_task, "agent_sample", 1024U, NULL, 5U, NULL) == pdPASS
#if AGENT_ENABLE_IMAGE
           && xTaskCreate(image_task, "agent_image", 1024U, NULL, 2U, NULL) == pdPASS
#endif
           ;
}

void Agent_PortIdentity(uint8_t build[16], uint64_t *boot, uint8_t *big_endian)
{
    static uint64_t boot_token;
    if (!boot_token)
    {
        boot_token = ((uint64_t)xTaskGetTickCount() << 32U) | DWT->CYCCNT | 1U;
    }
    memcpy(build, smartcar_build_id, 16U);
    *boot = boot_token;
    *big_endian = 0U;
}

void Agent_PortLock(void)
{
    taskENTER_CRITICAL();
}

void Agent_PortUnlock(void)
{
    taskEXIT_CRITICAL();
}

bool Agent_RT1064_CanReceive(void)
{
    return xStreamBufferSpacesAvailable(stream[AGENT_CONTROL]) >= CONTROL_RESERVE;
}

bool Agent_RT1064_CheckLink(void)
{
    uint32_t active_epoch = epoch;
    if (active_epoch == command_epoch)
    {
        return true;
    }
    command_epoch = active_epoch;
    ++stats.link_resets;
    return false;
}

void Agent_RT1064_RxOverflow(void)
{
    taskENTER_CRITICAL();
    command_epoch = ++epoch;
    ++stats.rx_overflows;
    taskEXIT_CRITICAL();
}

agent_tx_stats_t Agent_RT1064_TxStats(void)
{
    agent_tx_stats_t snapshot;
    taskENTER_CRITICAL();
    snapshot = stats;
    taskEXIT_CRITICAL();
    return snapshot;
}

#if AGENT_ENABLE_STATS
void Agent_PortStats(agent_tx_stats_t *result)
{
    *result = Agent_RT1064_TxStats();
}
#endif

int Agent_PortSubmit(agent_channel_t channel, const uint8_t *data, size_t length)
{
    uint8_t record[AGENT_MAX_WIRE_FRAME + LINK_HEADER];
    size_t available;
    size_t size = length + LINK_HEADER;
    size_t used;
    uint32_t active_epoch = epoch;
    static const size_t capacity[] = {AGENT_RT1064_CONTROL_BYTES, AGENT_RT1064_TELEMETRY_BYTES,
                                      AGENT_RT1064_IMAGE_BYTES};
    if ((unsigned)channel >= CHANNEL_COUNT || !data || !length || length > AGENT_MAX_WIRE_FRAME)
    {
        return -1;
    }
    available = xStreamBufferSpacesAvailable(stream[channel]);
    if (available < size)
    {
        ++stats.dropped[channel];
        return -1;
    }
    record[0] = (uint8_t)length;
    record[1] = (uint8_t)(length >> 8U);
    memcpy(record + 2U, &active_epoch, sizeof(active_epoch));
    memcpy(record + LINK_HEADER, data, length);
    /* With a sole writer, the reader can only increase the available space. */
    if (xStreamBufferSend(stream[channel], record, size, 0) != size)
    {
        configASSERT(0);
        return -1;
    }
    used = capacity[channel] - available + size;
    if (used > stats.peak_bytes[channel])
    {
        stats.peak_bytes[channel] = (uint32_t)used;
    }
    (void)xSemaphoreGive(wake_tx);
    return 0;
}

bool Agent_PortMemoryAllowed(uint32_t address, uint8_t length, bool write)
{
    return Agent_MemoryAllowed(s_memory_ranges, sizeof(s_memory_ranges) / sizeof(s_memory_ranges[0]),
                               address, length, write);
}

void Agent_PortRead(uint32_t address, uint8_t *data, uint8_t length)
{
    Agent_MemoryRead(address, data, length);
}

void Agent_PortWrite(uint32_t address, const uint8_t *data, uint8_t length)
{
    Agent_MemoryWrite(address, data, length);
}
