#include "app_usb.h"

#include <stdarg.h>
#include <stdio.h>
#include <string.h>

#include "FreeRTOS.h"
#include "semphr.h"
#include "task.h"
#include "zf_driver_usb_cdc.h"

/* zf_driver_usb_cdc.c 里的全局发送开关（该文件第 138 行，非 static）。
 * 原厂逻辑要求主机把 RTS 拉低两次才会把它置 1，否则 usb_cdc_write_buffer()
 * 会直接丢弃所有发送。标准串口工具（pyserial、VOFA+ 等）打开端口时 RTS=1，
 * 会把它清 0 且不再恢复，于是 MCU 收到命令却不回任何数据。
 * 这里在 Agent 的发送出口上强制打开，让任何串口工具都能直接收到数据。 */
extern uint8 usb_cdc_com_open_flag;

#define APP_USB_RX_BUFFER_SIZE   (1024U)
#define APP_USB_SEND_MAX_LENGTH  (511U)
#if !APP_USB_RX_BUFFER_SIZE || (APP_USB_RX_BUFFER_SIZE & (APP_USB_RX_BUFFER_SIZE - 1U))
#error "CDC RX ring size must be a power of two"
#endif

static StaticSemaphore_t s_usb_mutex_buffer;
static SemaphoreHandle_t s_usb_mutex;
static StaticSemaphore_t s_usb_tx_done_buffer;
static SemaphoreHandle_t s_usb_tx_done;
static uint8_t s_usb_rx_buffer[APP_USB_RX_BUFFER_SIZE];
static uint8_t s_usb_tx_buffer[APP_USB_SEND_MAX_LENGTH];
static volatile uint32_t s_usb_rx_head;
static volatile uint32_t s_usb_rx_tail;
static volatile uint8_t s_usb_rx_overflow;
static TaskHandle_t s_usb_rx_task;

static int app_usb_send_locked(const uint8_t *data, uint32_t length)
{
    /* 覆盖厂商驱动的“串口是否打开”判断，所有发送出口（超时发送、日志）都经过这里。 */
    usb_cdc_com_open_flag = 1;
    usb_cdc_write_buffer((uint8 *)data, length);
    return 0;
}

void usb_cdc_receive_bytes_from_isr(const uint8_t *data, uint32_t length)
{
    uint32_t head = s_usb_rx_head;
    uint32_t free_bytes = APP_USB_RX_BUFFER_SIZE - (head - s_usb_rx_tail);
    uint32_t index = head & (APP_USB_RX_BUFFER_SIZE - 1U);
    uint32_t first = APP_USB_RX_BUFFER_SIZE - index;
    BaseType_t higher_priority_task_woken = pdFALSE;

    if (!data || !length || s_usb_rx_overflow)
    {
        return;
    }

    if (length > free_bytes)
    {
        /* A partial transfer cannot be decoded. The task drops the old
         * prefix and resets the session before this ring is reused. */
        s_usb_rx_overflow = 1U;
    }
    else
    {
        if (first > length)
        {
            first = length;
        }
        memcpy(s_usb_rx_buffer + index, data, first);
        if (length > first)
        {
            memcpy(s_usb_rx_buffer, data + first, length - first);
        }
        s_usb_rx_head = head + length;
    }

    if (s_usb_rx_task != NULL)
    {
        vTaskNotifyGiveFromISR(s_usb_rx_task, &higher_priority_task_woken);
    }
    portYIELD_FROM_ISR(higher_priority_task_woken);
}

void usb_cdc_send_complete_from_isr(void)
{
    BaseType_t higher_priority_task_woken = pdFALSE;

    if (s_usb_tx_done != NULL)
    {
        xSemaphoreGiveFromISR(s_usb_tx_done, &higher_priority_task_woken);
    }
    portYIELD_FROM_ISR(higher_priority_task_woken);
}

int app_usb_init(void)
{
    if (s_usb_mutex == NULL)
    {
        s_usb_mutex = xSemaphoreCreateMutexStatic(&s_usb_mutex_buffer);
    }
    if (s_usb_tx_done == NULL)
    {
        s_usb_tx_done = xSemaphoreCreateBinaryStatic(&s_usb_tx_done_buffer);
    }
    if ((s_usb_mutex == NULL) || (s_usb_tx_done == NULL))
    {
        return -1;
    }

    s_usb_rx_head = 0U;
    s_usb_rx_tail = 0U;
    s_usb_rx_overflow = 0U;
    s_usb_rx_task = NULL;
    (void)xSemaphoreTake(s_usb_tx_done, 0);

    usb_cdc_init();
    return 0;
}

int app_usb_send(const uint8_t *data, uint32_t length)
{
    int result = -1;

    if ((data == NULL) || (length == 0U) || (s_usb_mutex == NULL))
    {
        return -1;
    }

    if (xSemaphoreTake(s_usb_mutex, portMAX_DELAY) == pdTRUE)
    {
        result = app_usb_send_locked(data, length);
        xSemaphoreGive(s_usb_mutex);
    }
    return result;
}

int app_usb_send_timeout(const uint8_t *data, uint32_t length, uint32_t timeout_ms)
{
    TickType_t timeout_ticks;
    TickType_t start_ticks;
    int result = -1;

    if ((data == NULL) || (length == 0U) || (length > APP_USB_SEND_MAX_LENGTH) ||
        (s_usb_mutex == NULL) || (s_usb_tx_done == NULL))
    {
        return -1;
    }

    timeout_ticks = pdMS_TO_TICKS(timeout_ms);
    start_ticks = xTaskGetTickCount();
    if (xSemaphoreTake(s_usb_mutex, timeout_ticks) != pdTRUE)
    {
        return -1;
    }

    (void)xSemaphoreTake(s_usb_tx_done, 0);
    while (usb_cdc_check_busy())
    {
        TickType_t elapsed = xTaskGetTickCount() - start_ticks;

        if (elapsed >= timeout_ticks)
        {
            xSemaphoreGive(s_usb_mutex);
            return -1;
        }
        if (xSemaphoreTake(s_usb_tx_done, timeout_ticks - elapsed) != pdTRUE)
        {
            xSemaphoreGive(s_usb_mutex);
            return -1;
        }
    }

    memcpy(s_usb_tx_buffer, data, length);
    result = app_usb_send_locked(s_usb_tx_buffer, length);
    if (result == 0)
    {
        TickType_t elapsed = xTaskGetTickCount() - start_ticks;
        TickType_t remaining = elapsed < timeout_ticks ? timeout_ticks - elapsed : 0U;
        if (xSemaphoreTake(s_usb_tx_done, remaining) != pdTRUE)
        {
            /* The next call checks driver ownership before touching this buffer. */
            result = -1;
        }
    }
    xSemaphoreGive(s_usb_mutex);
    return result;
}

int app_usb_send_string(const char *str)
{
    if (str == NULL)
    {
        return -1;
    }
    return app_usb_send((const uint8_t *)str, (uint32_t)strlen(str));
}

int app_usb_printf(const char *format, ...)
{
    static char buffer[160];
    int length;
    int result = -1;
    va_list args;

    if ((format == NULL) || (s_usb_mutex == NULL))
    {
        return -1;
    }

    if (xSemaphoreTake(s_usb_mutex, portMAX_DELAY) != pdTRUE)
    {
        return -1;
    }

    va_start(args, format);
    length = vsnprintf(buffer, sizeof(buffer), format, args);
    va_end(args);

    if (length > 0)
    {
        if ((uint32_t)length >= sizeof(buffer))
        {
            length = (int)sizeof(buffer) - 1;
        }
        result = app_usb_send_locked((const uint8_t *)buffer, (uint32_t)length);
    }

    xSemaphoreGive(s_usb_mutex);
    return result;
}

void app_usb_set_rx_task(TaskHandle_t task)
{
    s_usb_rx_task = task;
    if (task != NULL)
    {
        (void)ulTaskNotifyTake(pdTRUE, 0);
    }
}

uint32_t app_usb_wait_event(uint32_t timeout_ms)
{
    if (s_usb_rx_task == NULL)
    {
        return 0U;
    }
    return ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(timeout_ms));
}

uint32_t app_usb_available(void)
{
    return s_usb_rx_head - s_usb_rx_tail;
}

bool app_usb_recover_rx(bool discard_pending)
{
    bool overflow;
    taskENTER_CRITICAL();
    overflow = s_usb_rx_overflow != 0U;
    if (discard_pending || overflow)
    {
        s_usb_rx_tail = s_usb_rx_head;
        s_usb_rx_overflow = 0U;
    }
    taskEXIT_CRITICAL();
    return overflow;
}

uint32_t app_usb_read(uint8_t *data, uint32_t max_length)
{
    uint32_t read_length;
    uint32_t tail, index, first;

    if ((data == NULL) || (max_length == 0U))
    {
        return 0U;
    }

    taskENTER_CRITICAL();
    if (s_usb_rx_overflow != 0U)
    {
        /* Bytes on opposite sides of a lost chunk cannot share a frame. */
        taskEXIT_CRITICAL();
        return 0U;
    }
    tail = s_usb_rx_tail;
    read_length = s_usb_rx_head - tail;
    if (read_length > max_length)
    {
        read_length = max_length;
    }
    index = tail & (APP_USB_RX_BUFFER_SIZE - 1U);
    first = APP_USB_RX_BUFFER_SIZE - index;
    if (first > read_length)
    {
        first = read_length;
    }
    memcpy(data, s_usb_rx_buffer + index, first);
    if (read_length > first)
    {
        memcpy(data + first, s_usb_rx_buffer, read_length - first);
    }
    s_usb_rx_tail = tail + read_length;
    taskEXIT_CRITICAL();

    return read_length;
}
