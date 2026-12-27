/* Host-only regression. This file also builds with the two-file MCU package. */
#include "smartcar_port.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define CHECK(condition) do { if (!(condition)) { \
    fprintf(stderr, "check failed at line %d: %s\n", __LINE__, #condition); abort(); \
} } while (0)

static const uint8_t hello[] = {2,2,2,1,1,1,1,0};
static const uint8_t write_byte[] = {4,2,4,2,2,6,1,2,16,1,3,1,37,0};
static const uint8_t hello_ack[] = {4,2,5,1,2,2,1,1,1,0};
static const uint8_t write_ack[] = {4,2,5,2,2,2,2,4,1,0};
static const uint8_t no_session[] = {4,2,5,2,2,2,3,4,1,0};
static const uint8_t sample[] = {4,2,11,76,2,2,3,33,77,0};
static const uint8_t id[16] = {1,2,3};
static const agent_memory_range_t regions[] = {{0x1000,0x1004,true}, {0x1004,0x1008,false}};

static uint32_t now;
static uint8_t input[256], output[1024];
static size_t used, next, sent, limit, writes;
static bool lost;

static uint32_t clock_ms(void *p) { CHECK(p == input); return now; }
static int rx(void *p, uint8_t *out, size_t n)
{
    CHECK(p == input);
    if (lost)
        return -1;
    if (n > used - next)
        n = used - next;
    memcpy(out, input + next, n);
    next += n;
    return (int)n;
}

static int tx(void *p, const uint8_t *data, size_t n)
{
    CHECK(p == input);
    if (n > limit)
        n = limit;
    CHECK(n <= sizeof(output) - sent);
    memcpy(output + sent, data, n);
    sent += n;
    return (int)n;
}

static void read_value(void *p, uint32_t at, uint8_t *data, uint8_t n)
{
    CHECK(p == input && at >= 0x1000 && at + n <= 0x1008);
    memset(data, 0, n);
}

static void write_value(void *p, uint32_t at, const uint8_t *data, uint8_t n)
{
    CHECK(p == input && at == 0x1000 && n == 1 && data[0] == 37);
    ++writes;
}

static void push(const uint8_t *data, size_t n)
{
    CHECK(n <= sizeof(input) - used);
    memcpy(input + used, data, n);
    used += n;
}

static void check_cdc(void)
{
    unsigned i;
    now = UINT32_MAX - 10U;
    limit = 0;
    push(hello, 2);
    Agent_PortRunOnce();
    CHECK(!sent && !writes);
    push(hello + 2, sizeof(hello) - 2U);
    for (i = 0; i < 8; ++i)
        push(write_byte, sizeof(write_byte));
    for (i = 0; i < 12; ++i)
        SmartCar_Poll();
    CHECK(!sent && writes == 1U); /* two replies reserved before the next frame */
    limit = 3;
    for (i = 0; i < 100; ++i)
        SmartCar_Poll();
    CHECK(writes == 8 && sent == 52U + 8U * sizeof(write_ack));
    CHECK(!memcmp(output, hello_ack, sizeof(hello_ack)));
    CHECK(output[12] == AGENT_CMD_CAPS && output[51] == 0);
    for (i = 0; i < 8; ++i)
        CHECK(!memcmp(output + 52U + i * sizeof(write_ack), write_ack, sizeof(write_ack)));

    /* Partial telemetry cannot be preempted. Untouched frames yield to ACKs. */
    sent = 0;
    CHECK(!Agent_PortSubmit(AGENT_TELEMETRY, sample, sizeof(sample)));
    CHECK(!Agent_PortSubmit(AGENT_TELEMETRY, sample, sizeof(sample)));
    SmartCar_Poll();
    CHECK(sent == limit);
    push(write_byte, sizeof(write_byte));
    limit = sizeof(output);
    SmartCar_Poll();
    CHECK(sent == 30 && writes == 9);
    CHECK(!memcmp(output, sample, 10) && !memcmp(output + 10, write_ack, 10));
    CHECK(!memcmp(output + 20, sample, 10));
    sent = 0;
    now += AGENT_SESSION_TIMEOUT_MS;
    push(write_byte, sizeof(write_byte));
    SmartCar_Poll();
    CHECK(writes == 9 && sent == 10 && !memcmp(output, no_session, 10));

    sent = 0;
    push(hello, sizeof(hello));
    push(write_byte, 7);
    SmartCar_Poll();
    CHECK(sent == 52);
    lost = true;
    SmartCar_Poll();
    lost = false;
    push(write_byte + 7, sizeof(write_byte) - 7U);
    push(write_byte, sizeof(write_byte));
    SmartCar_Poll();
    CHECK(writes == 9 && sent == 62 && !memcmp(output + 52, no_session, 10));

    sent = 0;
    CHECK(!Agent_PortSubmit(AGENT_TELEMETRY, sample, sizeof(sample)));
    push(hello, sizeof(hello));
    SmartCar_Poll();
    CHECK(sent == 52); /* no previous-session sample after the new CAPS */
    sent = 0;
    limit = 3;
    CHECK(!Agent_PortSubmit(AGENT_TELEMETRY, sample, sizeof(sample)));
    SmartCar_Poll();
    CHECK(sent == 3);
    now += AGENT_SESSION_TIMEOUT_MS;
    limit = 0;
    push(hello, sizeof(hello));
    SmartCar_Poll();
    limit = sizeof(output);
    SmartCar_Poll();
    CHECK(sent == 56 && output[3] == 0 && !memcmp(output + 4, hello_ack, 10));
}

static void check_uart(void)
{
    /* Independently encoded CCITT-FALSE vectors, including the initial HELLO. */
    static const uint8_t h[] = {2,2,2,1,1,1,3,228,243,0};
    static const uint8_t w[] = {4,2,4,2,2,6,1,2,16,1,5,1,37,185,206,0};
    static const uint8_t ack[] = {4,2,5,1,2,2,1,1,3,247,111,0};
    static const uint8_t written[] = {4,2,5,2,2,2,2,4,3,211,109,0};
    static const uint8_t value[] = {4,2,11,76,2,2,5,33,77,146,213,0};
    size_t before = writes;
    unsigned i;
    used = next = sent = 0;
    limit = 0;
    push(hello, sizeof(hello));
    push(h, 3);
    SmartCar_Poll();
    push(h + 3, sizeof(h) - 3U);
    push(write_byte, sizeof(write_byte)); /* raw CDC is never accepted */
    push(w, sizeof(w));
    input[used - 2U] ^= 2U;
    push(w, sizeof(w));
    SmartCar_Poll();
    CHECK(!sent && writes == before + 1U);
    limit = 1U;
    for (i = 0; i < 80; ++i)
        SmartCar_Poll();
    CHECK(sent == 68U && !memcmp(output, ack, sizeof(ack)));
    CHECK(!memcmp(output + 56U, written, sizeof(written)));
    CHECK(!Agent_PortSubmit(AGENT_TELEMETRY, sample, sizeof(sample)));
    limit = sizeof(output);
    SmartCar_Poll();
    CHECK(sent == 80U && !memcmp(output + 68U, value, sizeof(value)));
    push(w, 7);
    SmartCar_Poll();
    lost = true;
    SmartCar_Poll();
    lost = false;
    push(w + 7, sizeof(w) - 7U);
    push(h, sizeof(h));
    SmartCar_Poll();
    CHECK(sent == 136U && writes == before + 1U);
}

static void check_spi(void)
{
    static const uint8_t h[512] = {83,80,1,1,0,0,1,0,8,0,187,217,2,2,2,1,1,1,1,0};
    static const uint8_t w[512] = {83,80,1,1,0,0,2,0,14,0,80,19,4,2,4,2,2,6,1,2,16,1,3,1,37,0};
    static const uint8_t empty[512] = {83,80,1,1,0,0,3,0,0,0,51,222};
    uint8_t slot[SMARTCAR_SPI_SLOT_SIZE];
    uint8_t large[153] = {6,2,11,1,1,145,146};
    unsigned i;
    size_t before = writes;

    CHECK(!SmartCar_SpiComplete(h, 512));
    CHECK(!SmartCar_SpiPrepare(NULL));
    CHECK(SmartCar_SpiPrepare(slot) && !SmartCar_SpiPrepare(slot));
    CHECK(slot[8] == 0 && SmartCar_SpiComplete(h, 512));
    CHECK(SmartCar_SpiPrepare(slot) && slot[8] == 52);
    CHECK(!memcmp(slot + 12, hello_ack, 10) && slot[24] == AGENT_CMD_CAPS);
    CHECK(!SmartCar_SpiComplete(w, 511) && writes == before);
    CHECK(SmartCar_SpiPrepare(slot) && slot[8] == 0); /* no automatic retransmit */
    CHECK(SmartCar_SpiComplete(w, 512) && writes == before + 1U);
    CHECK(!SmartCar_SpiComplete(w, 512));
    CHECK(SmartCar_SpiPrepare(slot) && slot[8] == 10);
    CHECK(!SmartCar_SpiComplete(w, 512) && writes == before + 1U);
    CHECK(SmartCar_SpiPrepare(slot) && slot[8] == 0);
    now += AGENT_SESSION_TIMEOUT_MS - 1U;
    CHECK(SmartCar_SpiComplete(empty, 512));
    CHECK(SmartCar_SpiPrepare(slot));
    ++now; /* Empty polls must not refresh the session. */
    CHECK(SmartCar_SpiComplete(w, 512) && writes == before + 1U);
    CHECK(SmartCar_SpiPrepare(slot) && !memcmp(slot + 12, no_session, 10));
    CHECK(!SmartCar_SpiComplete(h, 513));
    CHECK(SmartCar_SpiPrepare(slot));
    SmartCar_Reset();
    CHECK(!SmartCar_SpiComplete(w, 512) && writes == before + 1U);
    CHECK(SmartCar_SpiPrepare(slot) && SmartCar_SpiComplete(h, 512));
    CHECK(SmartCar_SpiPrepare(slot) && !SmartCar_SpiComplete(h, 512));
    CHECK(SmartCar_SpiPrepare(slot) && slot[8] == 0);
    CHECK(!SmartCar_SpiComplete(NULL, 0));

    /* Four maximum-size group frames cannot share a slot. Control first,
     * then three intact frames, then the untouched fourth in the next CS. */
    memset(large + 7, 0x22, 145U);
    for (i = 0; i < 4U; ++i)
        CHECK(!Agent_PortSubmit(AGENT_TELEMETRY, large, sizeof(large)));
    CHECK(Agent_PortSubmit(AGENT_TELEMETRY, sample, sizeof(sample)) == -1);
    CHECK(!Agent_PortSubmit(AGENT_CONTROL, write_ack, sizeof(write_ack)));
    CHECK(SmartCar_SpiPrepare(slot) && slot[8] == 213 && slot[9] == 1);
    CHECK(!memcmp(slot + 12, write_ack, sizeof(write_ack)));
    for (i = 0; i < 3U; ++i)
        CHECK(!memcmp(slot + 22U + i * sizeof(large), large, sizeof(large)));
    CHECK(SmartCar_SpiComplete(empty, 512));
    CHECK(SmartCar_SpiPrepare(slot) && slot[8] == 153 && !slot[9]);
    CHECK(!memcmp(slot + 12, large, sizeof(large)));
    CHECK(!SmartCar_SpiComplete(empty, 512));
#if AGENT_ENABLE_STATS
    {
        agent_tx_stats_t stats;
        Agent_PortStats(&stats);
        CHECK(stats.dropped[AGENT_TELEMETRY] == 1 && stats.peak_bytes[AGENT_TELEMETRY] == 612);
        CHECK(stats.timeouts == 1 && stats.link_resets == 1);
    }
#endif
}

int main(void)
{
    static const uint8_t zero[16] = {0};
    static const agent_memory_range_t invalid[] = {{4,10,true},{8,16,false}};
    smartcar_port_t p = {0};
    CHECK(!SmartCar_Start(NULL) && !Agent_PortStart());
    p.mode = SMARTCAR_CDC;
    p.context = input;
    p.millis = clock_ms;
    p.uart_read = rx;
    p.uart_write = tx;
    p.build_id = id;
    p.read = read_value;
    p.write = write_value;
    CHECK(!SmartCar_Start(&p));
    p.boot_id = 17;
    p.build_id = zero;
    CHECK(!SmartCar_Start(&p));
    p.build_id = id;
    CHECK(SmartCar_Start(&p) && !Agent_PortMemoryAllowed(0x1000, 1, false));
    p.ranges = invalid;
    p.range_count = 2;
    CHECK(!SmartCar_Start(&p));
    p.ranges = regions;
    p.write = NULL;
    CHECK(!SmartCar_Start(&p));
    p.write = write_value;
    CHECK(SmartCar_Start(&p));
    CHECK(Agent_PortMemoryAllowed(0x1000, 4, true));
    CHECK(Agent_PortMemoryAllowed(0x1004, 4, false));
    CHECK(!Agent_PortMemoryAllowed(0x1004, 4, true));
    CHECK(!Agent_PortMemoryAllowed(0x1002, 4, true));
    CHECK(!Agent_PortMemoryAllowed(0x1008, 1, false));
    CHECK(!Agent_PortMemoryAllowed(UINT32_MAX - 3U, 4, false));
    CHECK(!Agent_PortMemoryAllowed(0x1000, 3, true));
    Agent_PortWrite(0x1004, write_byte, 1);
    CHECK(!writes);
    check_cdc();
    p.mode = SMARTCAR_UART;
    CHECK(SmartCar_Start(&p));
    check_uart();
    p.mode = SMARTCAR_SPI;
    p.uart_read = NULL;
    p.uart_write = NULL;
    CHECK(SmartCar_Start(&p));
    check_spi();
    return 0;
}
