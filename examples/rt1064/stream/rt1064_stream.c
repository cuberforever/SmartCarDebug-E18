/* Optional example for a separate RT1064 project. No pin mux or task creation. */
#include "rt1064_stream.h"

static LPUART_Type *uart;
static LPSPI_Type *spi;

static int uart_rx(void *context, uint8_t *dst, size_t capacity)
{
    size_t n = 0;
    const uint32_t errors = kLPUART_RxOverrunFlag | kLPUART_NoiseErrorFlag |
                            kLPUART_FramingErrorFlag | kLPUART_ParityErrorFlag;
    (void)context;
    while (n < capacity)
    {
        uint32_t flags = LPUART_GetStatusFlags(uart);
        if (flags & errors)
        {
            /* Do not pass a possibly truncated frame to the command parser. */
            uart->FIFO |= LPUART_FIFO_TXFLUSH_MASK | LPUART_FIFO_RXFLUSH_MASK;
            (void)LPUART_ClearStatusFlags(uart, flags & errors);
            return -1;
        }
        if (!(flags & kLPUART_RxDataRegFullFlag))
            break;
        dst[n++] = LPUART_ReadByte(uart);
    }
    return (int)n;
}

static int uart_tx(void *context, const uint8_t *src, size_t length)
{
    size_t n = 0;
    (void)context;
    while (n < length && LPUART_GetTxFifoCount(uart) < FSL_FEATURE_LPUART_FIFO_SIZEn(uart))
        LPUART_WriteByte(uart, src[n++]);
    return (int)n;
}

bool RT1064_StreamUartStart(LPUART_Type *base, uint32_t root_hz, uint32_t baud,
                            const smartcar_port_t *port)
{
    lpuart_config_t hw;
    smartcar_port_t cfg;
    if (!base || !root_hz || !baud || !port || uart || spi)
        return false;
    LPUART_GetDefaultConfig(&hw); /* 8N1, RX watermark 0, no flow control */
    hw.baudRate_Bps = baud;
    hw.enableTx = hw.enableRx = true;
    if (LPUART_Init(base, &hw, root_hz) != kStatus_Success)
        return false;
    cfg = *port;
    cfg.mode = SMARTCAR_UART; /* Physical 8N1 link requires CRC, including HELLO. */
    cfg.uart_read = uart_rx;
    cfg.uart_write = uart_tx;
    if (!SmartCar_Start(&cfg))
    {
        LPUART_Deinit(base);
        return false;
    }
    uart = base;
    return true;
}

static lpspi_slave_config_t slave;
static lpspi_slave_handle_t handle;
static uint8_t tx_slot[SMARTCAR_SPI_SLOT_SIZE], rx_slot[SMARTCAR_SPI_SLOT_SIZE];
static volatile int completion;
static bool armed;

static void spi_callback(LPSPI_Type *base, lpspi_slave_handle_t *h,
                         status_t status, void *context)
{
    (void)base;
    (void)h;
    (void)context;
    /* IRQ context. The foreground owns both buffers and all Agent calls. */
    __DMB();
    completion = status == kStatus_Success ? 1 : -1;
}

static void spi_configure(void)
{
    LPSPI_SlaveInit(spi, &slave);
    LPSPI_SlaveTransferCreateHandle(spi, &handle, spi_callback, NULL);
}

bool RT1064_StreamSpiStart(LPSPI_Type *base, lpspi_which_pcs_t pcs,
                           const smartcar_port_t *port)
{
    smartcar_port_t cfg;
    /* Set SPI_RETRY_TIMES for BOTH this file and fsl_lpspi.c. Zero makes
     * the SDK wait indefinitely for the TX FIFO during nonblocking setup. */
    if (SPI_RETRY_TIMES < 2U || !base || !port || uart || spi || (unsigned)pcs > (unsigned)kLPSPI_Pcs3)
        return false;
    cfg = *port;
    cfg.mode = SMARTCAR_SPI;
    if (!SmartCar_Start(&cfg))
        return false;
    spi = base;
    LPSPI_SlaveGetDefaultConfig(&slave); /* 8 bits, CPOL=0, CPHA=0, MSB first */
    slave.whichPcs = pcs;
    slave.pcsActiveHighOrLow = kLPSPI_PcsActiveLow;
    slave.dataOutConfig = kLpspiDataOutTristate;
    spi_configure();
    return true;
}

bool RT1064_StreamSpiArm(void)
{
    lpspi_transfer_t transfer = {0};
    if (!spi || armed || !SmartCar_SpiPrepare(tx_slot))
        return false;
    transfer.txData = tx_slot;
    transfer.rxData = rx_slot;
    transfer.dataSize = sizeof(rx_slot);
    transfer.configFlags = (uint32_t)slave.whichPcs << LPSPI_SLAVE_PCS_SHIFT;
    completion = 0;
    armed = true;
    if (LPSPI_SlaveTransferNonBlocking(spi, &handle, &transfer) != kStatus_Success)
    {
        (void)RT1064_StreamSpiEnd(0);
        return false;
    }
    return true;
}

bool RT1064_StreamSpiDone(void)
{
    return armed && completion != 0;
}

bool RT1064_StreamSpiEnd(size_t clocked_bytes)
{
    static const IRQn_Type irqs[] = LPSPI_IRQS;
    uint32_t mask;
    bool valid;
    if (!armed)
        return false;
    /* CS must stay high until Arm succeeds again. On a short slot the SDK
     * can be waiting for more bytes, so serialize abort with the FIFO ISR. */
    mask = DisableGlobalIRQ();
    valid = clocked_bytes == sizeof(rx_slot) && completion == 1 &&
            !(LPSPI_GetStatusFlags(spi) & (kLPSPI_TransmitErrorFlag |
              kLPSPI_ReceiveErrorFlag | kLPSPI_ModuleBusyFlag)) &&
            LPSPI_GetRxFifoCount(spi) == 0U;
    if (!valid)
    {
        LPSPI_SlaveTransferAbort(spi, &handle);
        NVIC_ClearPendingIRQ(irqs[LPSPI_GetInstance(spi)]);
    }
    armed = false;
    EnableGlobalIRQ(mask);
    if (!valid)
    {
        (void)SmartCar_SpiComplete(NULL, 0U);
        spi_configure(); /* Abort resets registers, including the frame width. */
        return false;
    }
    return SmartCar_SpiComplete(rx_slot, sizeof(rx_slot));
}
