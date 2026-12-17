#ifndef APP_USB_H
#define APP_USB_H

#include <stdbool.h>
#include <stdint.h>

#include "FreeRTOS.h"
#include "task.h"

#ifdef __cplusplus
extern "C" {
#endif

int app_usb_init(void);
int app_usb_send(const uint8_t *data, uint32_t length);
int app_usb_send_timeout(const uint8_t *data, uint32_t length, uint32_t timeout_ms);
int app_usb_send_string(const char *str);
int app_usb_printf(const char *format, ...);
void app_usb_set_rx_task(TaskHandle_t task);
uint32_t app_usb_wait_event(uint32_t timeout_ms);
uint32_t app_usb_available(void);
uint32_t app_usb_read(uint8_t *data, uint32_t max_length);
bool app_usb_recover_rx(bool discard_pending);

#ifdef __cplusplus
}
#endif

#endif /* APP_USB_H */
