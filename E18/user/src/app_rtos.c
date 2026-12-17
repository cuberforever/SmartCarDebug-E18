#include "app_rtos.h"

#include "FreeRTOS.h"
#include "task.h"
#include "queue.h"
#include "semphr.h"

int app_task_create(app_task_fn_t fn,
                    const char *name,
                    uint32_t stack_size_bytes,
                    uint8_t priority,
                    void *arg,
                    app_task_handle_t *handle)
{
    uint32_t stack_words;
    TaskHandle_t task_handle = NULL;
    if ((fn == NULL) || (name == NULL) || (stack_size_bytes == 0U))
    {
        return -1;
    }

    stack_words = (stack_size_bytes + sizeof(StackType_t) - 1U) / sizeof(StackType_t);
    if (xTaskCreate(fn, name, stack_words, arg, priority, &task_handle) != pdPASS)
    {
        return -1;
    }

    if (handle != NULL)
    {
        *handle = (app_task_handle_t)task_handle;
    }
    return 0;
}

void app_delay_ms(uint32_t ms)
{
    vTaskDelay(pdMS_TO_TICKS(ms));
}

app_mutex_t app_mutex_create(void)
{
    return (app_mutex_t)xSemaphoreCreateMutex();
}

int app_mutex_lock(app_mutex_t mutex, uint32_t timeout_ms)
{
    if (mutex == NULL)
    {
        return -1;
    }
    return (xSemaphoreTake((SemaphoreHandle_t)mutex, pdMS_TO_TICKS(timeout_ms)) == pdTRUE) ? 0 : -1;
}

int app_mutex_unlock(app_mutex_t mutex)
{
    if (mutex == NULL)
    {
        return -1;
    }
    return (xSemaphoreGive((SemaphoreHandle_t)mutex) == pdTRUE) ? 0 : -1;
}

app_queue_t app_queue_create(uint32_t item_size, uint32_t length)
{
    if ((item_size == 0U) || (length == 0U))
    {
        return NULL;
    }
    return (app_queue_t)xQueueCreate(length, item_size);
}

int app_queue_send(app_queue_t queue, const void *item, uint32_t timeout_ms)
{
    if ((queue == NULL) || (item == NULL))
    {
        return -1;
    }
    return (xQueueSend((QueueHandle_t)queue, item, pdMS_TO_TICKS(timeout_ms)) == pdTRUE) ? 0 : -1;
}

int app_queue_receive(app_queue_t queue, void *item, uint32_t timeout_ms)
{
    if ((queue == NULL) || (item == NULL))
    {
        return -1;
    }
    return (xQueueReceive((QueueHandle_t)queue, item, pdMS_TO_TICKS(timeout_ms)) == pdTRUE) ? 0 : -1;
}
