/* Host model for the board adapter. No scheduler, device SDK or real RAM.
 * This implements only the nonblocking primitives used during RX and setup. */
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

typedef uint8_t uint8;
typedef int BaseType_t;
typedef uint32_t TickType_t;
typedef void *TaskHandle_t;
typedef unsigned StaticSemaphore_t;
typedef unsigned *SemaphoreHandle_t;
typedef struct {
    uint8_t *data;
    size_t capacity, used;
} StaticStreamBuffer_t, *StreamBufferHandle_t;

static struct { uint32_t DEMCR, CTRL, CYCCNT; } clock_regs;
static unsigned critical, task_count;
static uint32_t ticks;
uint8 usb_cdc_com_open_flag;
#define CoreDebug (&clock_regs)
#define DWT (&clock_regs)
#define CoreDebug_DEMCR_TRCENA_Msk 1U
#define DWT_CTRL_CYCCNTENA_Msk 1U
#define configCPU_CLOCK_HZ 600000000U
#define configTICK_RATE_HZ 1000U
#define configASSERT assert
#define pdPASS 1
#define pdTRUE 1
#define pdFALSE 0
#define portMAX_DELAY UINT32_MAX
#define pdMS_TO_TICKS(ms) (ms)
#define portYIELD_FROM_ISR(wake) ((void)(wake))
#define taskENTER_CRITICAL() do { assert(!critical); ++critical; } while (0)
#define taskEXIT_CRITICAL() do { assert(critical == 1U); --critical; } while (0)
#define xTaskGetTickCount() ticks
#define xTaskGetCurrentTaskHandle() (&ticks)
#define xTaskCreate(fn, name, depth, arg, priority, out) ((void)(fn), ++task_count, pdPASS)
#define vTaskDelayUntil(p, n) (*(p) += (n))
#define xSemaphoreCreateMutexStatic(p) (p)
#define xSemaphoreCreateBinaryStatic(p) (p)
#define xSemaphoreGive(p) ((void)(p))
#define xSemaphoreGiveFromISR(p, wake) ((void)(p), (void)(wake))
#define vTaskNotifyGiveFromISR(task, wake) ((void)(task), (void)(wake))
#define usb_cdc_init() ((void)0)
#define usb_cdc_check_busy() false
#define usb_cdc_write_buffer(data, length) ((void)(data), (void)(length))

static uint32_t ulTaskNotifyTake(BaseType_t all, TickType_t timeout)
{
    (void)all;
    return timeout;
}

static int xSemaphoreTake(SemaphoreHandle_t s, TickType_t timeout)
{
    (void)timeout;
    return s != NULL;
}

static StreamBufferHandle_t xStreamBufferCreateStatic(size_t bytes, size_t trigger,
                                                      uint8_t *data, StaticStreamBuffer_t *buffer)
{
    assert(trigger == 1U && bytes > 1U);
    *buffer = (StaticStreamBuffer_t){data, bytes - 1U, 0U};
    return buffer;
}

static size_t xStreamBufferSpacesAvailable(StreamBufferHandle_t s) { return s->capacity - s->used; }

static size_t xStreamBufferSend(StreamBufferHandle_t s, const void *src, size_t n, TickType_t wait)
{
    assert(!wait && n <= xStreamBufferSpacesAvailable(s));
    memcpy(s->data + s->used, src, n);
    s->used += n;
    return n;
}

static size_t xStreamBufferReceive(StreamBufferHandle_t s, void *dst, size_t n, TickType_t wait)
{
    assert(!wait);
    if (s->used < n) return 0U;
    memcpy(dst, s->data, n);
    s->used -= n;
    memmove(s->data, s->data + n, s->used);
    return n;
}

/* Use production ring, epoch and command code, including its private RX
 * chunk. The test build supplies empty SDK include files after these stubs. */
#include "../../E18/code/port/rt1064/app_usb.c"
#include "../../E18/code/port/rt1064/agent_port.c"
#include "agent_codec.h"

static void check_response(uint8_t command, uint16_t sequence, int status)
{
    uint8_t wire[AGENT_MAX_WIRE_FRAME], decoded[AGENT_MAX_FRAME];
    uint32_t record_epoch;
    size_t n, length = take_stream(AGENT_CONTROL, wire, &record_epoch);
    assert(length && record_epoch == epoch);
    assert(agent_cobs_decode(wire, length - 1U, decoded, sizeof(decoded), &n));
    assert(n >= AGENT_HEADER_SIZE && decoded[1] == command && agent_read_u16_le(decoded + 2U) == sequence);
    if (status >= 0) assert(n == 8U && decoded[7] == status);
}

static void check_ring(void)
{
    uint8_t source[1024], dest[1024];
    size_t i;
    for (i = 0; i < sizeof(source); ++i) source[i] = (uint8_t)(i * 31U);
    /* Cross physical and monotonic uint32 cursor wrap in the same transfer. */
    s_usb_rx_head = s_usb_rx_tail = UINT32_MAX - 19U;
    usb_cdc_receive_bytes_from_isr(source, 512U);
    usb_cdc_receive_bytes_from_isr(source + 512U, 512U);
    assert(app_usb_available() == 1024U);
    assert(app_usb_read(dest, 40U) == 40U);
    assert(app_usb_read(dest + 40U, 984U) == 984U);
    assert(!memcmp(source, dest, sizeof(source)));
    assert(app_usb_read(dest, 1U) == 0U && !critical);
    usb_cdc_receive_bytes_from_isr(source, 1024U);
    usb_cdc_receive_bytes_from_isr(source, 1U);
    assert(!app_usb_read(dest, 1U) && app_usb_recover_rx(false));
    assert(!app_usb_available() && !app_usb_recover_rx(false));
}

static void fill_to_backpressure(void)
{
    uint8_t record[AGENT_MAX_WIRE_FRAME] = {0};
    size_t excess = xStreamBufferSpacesAvailable(stream[AGENT_CONTROL]) - CONTROL_RESERVE;
    while (excess)
    {
        size_t part = excess > sizeof(record) + LINK_HEADER ? sizeof(record) : excess - LINK_HEADER;
        assert(part && !Agent_PortSubmit(AGENT_CONTROL, record, part));
        excess -= part + LINK_HEADER;
    }
    assert(Agent_RT1064_CanReceive());
}

int main(void)
{
    uint8_t data[1120], discard[AGENT_MAX_WIRE_FRAME];
    agent_rx_chunk_t chunk = {0};
    size_t n, ping;
    uint32_t old;
    assert(Agent_PortStart() && task_count == 3U);
    Agent_PortRunOnce();
    check_ring();
    n = encode_payload(AGENT_CMD_HELLO, 1U, NULL, 0U, data, sizeof(data));
    usb_cdc_receive_bytes_from_isr(data, (uint32_t)n);
    receive_commands(&chunk);
    check_response(AGENT_CMD_ACK, 1U, AGENT_STATUS_OK);
    check_response(AGENT_CMD_CAPS, 1U, -1);

    fill_to_backpressure();
    ping = encode_payload(AGENT_CMD_PING, 2U, NULL, 0U, data, sizeof(data));
    n = ping + encode_payload(AGENT_CMD_PING, 3U, NULL, 0U, data + ping, sizeof(data) - ping);
    usb_cdc_receive_bytes_from_isr(data, (uint32_t)n);
    receive_commands(&chunk);
    assert(chunk.offset == ping && chunk.count == n && !app_usb_available());
    while (!stream[AGENT_CONTROL]->data[LINK_HEADER])
    {
        assert(take_stream(AGENT_CONTROL, discard, &old));
    }
    check_response(AGENT_CMD_ACK, 2U, AGENT_STATUS_OK);
    receive_commands(&chunk);
    check_response(AGENT_CMD_ACK, 3U, AGENT_STATUS_OK);

    /* A TX timeout invalidates the partially drained chunk and queued data. */
    fill_to_backpressure();
    usb_cdc_receive_bytes_from_isr(data, (uint32_t)n);
    receive_commands(&chunk);
    assert(chunk.offset < chunk.count);
    ++epoch;
    receive_commands(&chunk);
    assert(chunk.count == 0U && Agent_RT1064_TxStats().link_resets == 1U);
    while (take_stream(AGENT_CONTROL, discard, &old)) assert(old != epoch);
    usb_cdc_receive_bytes_from_isr(data, (uint32_t)ping);
    receive_commands(&chunk);
    check_response(AGENT_CMD_ACK, 2U, AGENT_STATUS_VERSION);

    n = encode_payload(AGENT_CMD_HELLO, 4U, NULL, 0U, data, sizeof(data));
    usb_cdc_receive_bytes_from_isr(data, (uint32_t)n - 1U);
    receive_commands(&chunk);
    usb_cdc_receive_bytes_from_isr(data, sizeof(data));
    receive_commands(&chunk);
    assert(Agent_RT1064_TxStats().rx_overflows == 1U);
    usb_cdc_receive_bytes_from_isr(data + n - 1U, 1U);
    receive_commands(&chunk);
    assert(!stream[AGENT_CONTROL]->used);
    usb_cdc_receive_bytes_from_isr(data, (uint32_t)n);
    receive_commands(&chunk);
    check_response(AGENT_CMD_ACK, 4U, AGENT_STATUS_OK);
    check_response(AGENT_CMD_CAPS, 4U, -1);
    assert(!critical && !Agent_RT1064_TxStats().dropped[AGENT_CONTROL]);
    return 0;
}
