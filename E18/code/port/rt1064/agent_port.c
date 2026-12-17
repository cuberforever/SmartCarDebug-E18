#include "agent_port.h"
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

#define AGENT_USB_SEND_TIMEOUT_MS (10U)
#define AGENT_USB_SEND_MAX_LENGTH (511U)
#define CONTROL_BYTES (2048U)
#define TELEMETRY_BYTES (6144U)
#define IMAGE_BYTES (16384U)
#define LINK_HEADER (6U)
#define CHANNEL_COUNT (2U + AGENT_ENABLE_IMAGE)

static uint8_t control_storage[CONTROL_BYTES + 1U];
static uint8_t telemetry_storage[TELEMETRY_BYTES + 1U];
#if AGENT_ENABLE_IMAGE
static uint8_t image_storage[IMAGE_BYTES + 1U];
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
#define LOG_ALARM_SLOTS 4U
#define LOG_ORDINARY_SLOTS 12U
static StaticQueue_t log_queue_storage[2];
static uint8_t log_ordinary[LOG_ORDINARY_SLOTS * sizeof(agent_log_record_t)];
static uint8_t log_alarm[LOG_ALARM_SLOTS * sizeof(agent_log_record_t)];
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

typedef struct
{
    uint32_t start;
    uint32_t end;
} agent_memory_range_t;

static const agent_memory_range_t s_memory_ranges[] =
{
    { 0x20000000U, 0x20070000U },
    { 0x20200000U, 0x20280000U }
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
    configASSERT(length > 0U && length <= AGENT_USB_SEND_MAX_LENGTH);
    if (xStreamBufferReceive(stream[channel], output, length, 0) != length)
    {
        configASSERT(0);
        return 0U;
    }
    return length;
}

static void tx_task(void *unused)
{
    static uint8_t pending[AGENT_USB_SEND_MAX_LENGTH];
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
            if (app_usb_send_timeout(packet, (uint32_t)used, AGENT_USB_SEND_TIMEOUT_MS) != 0)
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

static bool start_workers(void)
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
    log_queue[0] = xQueueCreateStatic(LOG_ORDINARY_SLOTS, sizeof(agent_log_record_t), log_ordinary, &log_queue_storage[0]);
    log_queue[1] = xQueueCreateStatic(LOG_ALARM_SLOTS, sizeof(agent_log_record_t), log_alarm, &log_queue_storage[1]);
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

static bool can_receive(void)
{
    return xStreamBufferSpacesAvailable(stream[AGENT_CONTROL]) >= AGENT_USB_SEND_MAX_LENGTH + 2U * LINK_HEADER + 16U;
}

static bool check_link(void)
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

static void rx_overflow(void)
{
    taskENTER_CRITICAL();
    command_epoch = ++epoch;
    ++stats.rx_overflows;
    taskEXIT_CRITICAL();
}

#if AGENT_ENABLE_STATS
void Agent_PortStats(agent_tx_stats_t *result)
{
    taskENTER_CRITICAL();
    *result = stats;
    taskEXIT_CRITICAL();
}
#endif

int Agent_PortSubmit(agent_channel_t channel, const uint8_t *data, size_t length)
{
    uint8_t record[AGENT_USB_SEND_MAX_LENGTH + LINK_HEADER];
    size_t available;
    size_t size = length + LINK_HEADER;
    size_t used;
    uint32_t active_epoch = epoch;
    static const size_t capacity[] = {CONTROL_BYTES, TELEMETRY_BYTES, IMAGE_BYTES};
    if ((unsigned)channel >= CHANNEL_COUNT || !data || !length || length > AGENT_USB_SEND_MAX_LENGTH)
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
    size_t index;

    (void)write;
    if (length == 0U)
    {
        return false;
    }

    for (index = 0U; index < (sizeof(s_memory_ranges) / sizeof(s_memory_ranges[0])); ++index)
    {
        if ((address >= s_memory_ranges[index].start) &&
            (address < s_memory_ranges[index].end) &&
            ((uint32_t)length <= (s_memory_ranges[index].end - address)))
        {
            return true;
        }
    }
    return false;
}

void Agent_PortRead(uint32_t address, uint8_t *data, uint8_t length)
{
    switch (length)
    {
        case 1U:
            data[0] = *(volatile const uint8_t *)(uintptr_t)address;
            break;
        case 2U:
        {
            uint16_t value = *(volatile const uint16_t *)(uintptr_t)address;
            memcpy(data, &value, sizeof(value));
            break;
        }
        case 4U:
        {
            uint32_t value = *(volatile const uint32_t *)(uintptr_t)address;
            memcpy(data, &value, sizeof(value));
            break;
        }
        default:
            break;
    }
}

void Agent_PortWrite(uint32_t address, const uint8_t *data, uint8_t length)
{
    switch (length)
    {
        case 1U:
            *(volatile uint8_t *)(uintptr_t)address = data[0];
            break;
        case 2U:
        {
            uint16_t value;
            memcpy(&value, data, sizeof(value));
            *(volatile uint16_t *)(uintptr_t)address = value;
            break;
        }
        case 4U:
        {
            uint32_t value;
            memcpy(&value, data, sizeof(value));
            *(volatile uint32_t *)(uintptr_t)address = value;
            break;
        }
        default:
            break;
    }
}


static void usb_task(void *param)
{
    uint8_t byte;
    (void)param;

    app_usb_set_rx_task(xTaskGetCurrentTaskHandle());
    for (;;)
    {
        bool reset;
        app_usb_wait_event(1U);
        reset = !check_link();
        if (app_usb_recover_rx(reset))
        {
            rx_overflow();
            reset = true;
        }
        if (reset)
        {
            Agent_Init();
        }
        Agent_Process(xTaskGetTickCount());
        while (can_receive() && app_usb_read(&byte, 1U) == 1U)
        {
            Agent_RxBytes(&byte, 1U);
        }
    }
}

bool Agent_PortStart(void)
{
    Agent_Init();
#if AGENT_ENABLE_PARAM_FLASH
    Agent_RestoreParameters();
#endif
    return app_usb_init() == 0 && start_workers() &&
           xTaskCreate(usb_task, "usb", 4096U, NULL, 4U, NULL) == pdPASS;
}

void Agent_PortRunOnce(void)
{
    /* RX, TX and sampling are scheduled by FreeRTOS. */
}
