#ifndef SMARTCAR_RT1064_STREAM_H
#define SMARTCAR_RT1064_STREAM_H

#include "smartcar_port.h"
#include "fsl_lpuart.h"
#include "fsl_lpspi.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Select one dedicated peripheral after configuring the pins and clocks.
 * The adapter supplies mode and UART callbacks. The application supplies the
 * clock, firmware identity, boot ID, memory policy and optional mapping. */
bool RT1064_StreamUartStart(LPUART_Type *base, uint32_t root_hz, uint32_t baud,
                            const smartcar_port_t *port);
bool RT1064_StreamSpiStart(LPSPI_Type *base, lpspi_which_pcs_t pcs,
                           const smartcar_port_t *port);

/* Same foreground owner as SmartCar_Poll(). Arm before asserting READY.
 * The SDK callback only records byte-count completion. End exactly once after
 * the board observes CS high, including on a short/overlong transaction. */
bool RT1064_StreamSpiArm(void);
bool RT1064_StreamSpiDone(void);
bool RT1064_StreamSpiEnd(size_t clocked_bytes);

#ifdef __cplusplus
}
#endif
#endif
