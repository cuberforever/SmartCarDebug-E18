#ifndef SMARTCAR_STREAM_PORT_H
#define SMARTCAR_STREAM_PORT_H

#include "agent_port.h"
#include "agent_memory.h"

#ifdef __cplusplus
extern "C" {
#endif

#define SMARTCAR_SPI_SLOT_SIZE 512U

/* UART protects every v2 frame with CRC16. USB CDC keeps the original
 * unwrapped v2 stream. Both use uart_read and uart_write. */
typedef enum { SMARTCAR_UART = 1, SMARTCAR_SPI = 2, SMARTCAR_CDC = 3 } smartcar_link_t;

typedef struct
{
    smartcar_link_t mode;
    void *context;
    uint32_t (*millis)(void *context);

    /* UART/CDC only. Return bytes copied, 0 for busy or < 0 on link loss
     * or overflow. Never wait or retain the supplied buffers for DMA. */
    int (*uart_read)(void *context, uint8_t *bytes, size_t capacity);
    int (*uart_write)(void *context, const uint8_t *bytes, size_t length);

    const uint8_t *build_id; /* 16 bytes from the ELF's smartcar_build_id */
    uint64_t boot_id;        /* nonzero and fixed across reconnects */
    const agent_memory_range_t *ranges; /* [start, end), disjoint */
    size_t range_count;      /* zero gives a handshake-only port */

    /* Optional pair for mapped or simulated RAM. Both NULL selects aligned,
     * volatile MCU accesses. The range policy always runs before either hook. */
    void (*read)(void *context, uint32_t address, uint8_t *bytes, uint8_t width);
    void (*write)(void *context, uint32_t address, const uint8_t *bytes, uint8_t width);
} smartcar_port_t;

/* One foreground owner. Configure hardware first. The config is copied,
 * but its referenced objects must remain alive and immutable. */
bool SmartCar_Start(const smartcar_port_t *config);
void SmartCar_Poll(void);
/* On link loss stop DMA, flush hardware FIFOs, then reset in the foreground.
 * A fresh HELLO is required. Application trigger registration survives reset. */
void SmartCar_Reset(void);

/* SPI slave, mode 0, MSB first, one full-duplex slot per CS. Prepare once
 * before arming DMA. After CS rises, hand off the actual RX count to Complete
 * in the foreground. Never call either function from an ISR. Even a failed
 * transfer consumes the prepared slot. Never clock a previous buffer twice. */
bool SmartCar_SpiPrepare(uint8_t tx[SMARTCAR_SPI_SLOT_SIZE]);
bool SmartCar_SpiComplete(const uint8_t *rx, size_t length);

#ifdef __cplusplus
}
#endif
#endif
