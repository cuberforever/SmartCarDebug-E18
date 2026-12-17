#ifndef APP_RTOS_H
#define APP_RTOS_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef void (*app_task_fn_t)(void *arg);
typedef void *app_task_handle_t;
typedef void *app_mutex_t;
typedef void *app_queue_t;

int app_task_create(app_task_fn_t fn,
                    const char *name,
                    uint32_t stack_size_bytes,
                    uint8_t priority,
                    void *arg,
                    app_task_handle_t *handle);

void app_delay_ms(uint32_t ms);

app_mutex_t app_mutex_create(void);
int app_mutex_lock(app_mutex_t mutex, uint32_t timeout_ms);
int app_mutex_unlock(app_mutex_t mutex);

app_queue_t app_queue_create(uint32_t item_size, uint32_t length);
int app_queue_send(app_queue_t queue, const void *item, uint32_t timeout_ms);
int app_queue_receive(app_queue_t queue, void *item, uint32_t timeout_ms);

#ifdef __cplusplus
}
#endif

#endif /* APP_RTOS_H */
