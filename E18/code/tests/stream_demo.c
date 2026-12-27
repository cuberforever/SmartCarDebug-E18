/* Host-only transport example. Run with a pipe or PTY, never a real vehicle.
 * stream_demo uart|cdc|spi [32-hex-digit-build-id [base-address]] */
#ifndef _WIN32
#define _POSIX_C_SOURCE 200809L
#endif
#include "smartcar_port.h"
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#include <windows.h>
#else
#include <fcntl.h>
#include <time.h>
#include <unistd.h>
#endif

static uint32_t base = 0x20000000U;
static uint32_t ram[32] = {1234U};
static uint8_t identity[16] = {0x00,0x11,0x22,0x33,0x44,0x55,0x66,0x77,
                               0x88,0x99,0xaa,0xbb,0xcc,0xdd,0xee,0xff};
static bool done;

static uint32_t millis(void *context)
{
    (void)context;
#ifdef _WIN32
    return (uint32_t)GetTickCount();
#else
    struct timespec now;
    (void)clock_gettime(CLOCK_MONOTONIC, &now);
    return (uint32_t)now.tv_sec * 1000U + (uint32_t)now.tv_nsec / 1000000U;
#endif
}

static void idle(void)
{
#ifdef _WIN32
    Sleep(1U);
#else
    const struct timespec delay = {0, 1000000};
    (void)nanosleep(&delay, NULL);
#endif
}

static int receive(void *context, uint8_t *dst, size_t count)
{
    int n;
    (void)context;
#ifdef _WIN32
    DWORD ready;
    if (!PeekNamedPipe(GetStdHandle(STD_INPUT_HANDLE), NULL, 0, NULL, &ready, NULL))
    {
        done = true;
        return -1;
    }
    if (!ready)
        return 0;
    n = _read(0, dst, (unsigned)count);
#else
    n = (int)read(STDIN_FILENO, dst, count);
#endif
    if (n < 0 && (errno == EAGAIN || errno == EINTR))
        return 0;
    if (n <= 0)
        done = true;
    return n > 0 ? n : -1;
}

static int transmit(void *context, const uint8_t *src, size_t count)
{
    int n;
    (void)context;
#ifdef _WIN32
    n = _write(1, src, (unsigned)count);
#else
    n = (int)write(STDOUT_FILENO, src, count);
#endif
    if (n < 0 && (errno == EAGAIN || errno == EINTR))
        return 0;
    if (n < 0)
        done = true;
    return n;
}

static void read_ram(void *context, uint32_t address, uint8_t *dst, uint8_t n)
{
    ram[17] = millis(context);
    memcpy(dst, (const uint8_t *)ram + (address - base), n);
}

static void write_ram(void *context, uint32_t address, const uint8_t *src, uint8_t n)
{
    (void)context;
    memcpy((uint8_t *)ram + (address - base), src, n);
    ++ram[16];
}

/* Model a real slave: a transfer clocks out the slot prepared BEFORE its MOSI
 * bytes arrived. Clocking pauses do not stop the application or its sampler. */
static int run_spi(void)
{
    uint8_t tx[SMARTCAR_SPI_SLOT_SIZE], rx[SMARTCAR_SPI_SLOT_SIZE];
    while (!done)
    {
        size_t used = 0U;
        SmartCar_Poll();
        if (!SmartCar_SpiPrepare(tx))
            return 1;
        while (used < sizeof(rx))
        {
            int n = receive(NULL, rx + used, sizeof(rx) - used);
            if (n < 0)
                return used ? 1 : 0;
            if (!n)
            {
                SmartCar_Poll();
                idle();
            }
            used += (size_t)n;
        }
        (void)SmartCar_SpiComplete(rx, used);
        used = 0U;
        while (used < sizeof(tx))
        {
            int n = transmit(NULL, tx + used, sizeof(tx) - used);
            if (n < 0)
                return 1;
            if (!n)
                idle();
            used += (size_t)n;
        }
    }
    return 0;
}

int main(int argc, char **argv)
{
    agent_memory_range_t ranges[2];
    smartcar_port_t config = {0};
    if (argc < 2 || argc > 4 ||
        (strcmp(argv[1], "uart") && strcmp(argv[1], "cdc") && strcmp(argv[1], "spi")))
    {
        fprintf(stderr, "usage: stream_demo uart|cdc|spi [build-id [ram-base]]\n");
        return 2;
    }
    if (argc >= 3)
    {
        size_t i;
        if (strlen(argv[2]) != 32U || strspn(argv[2], "0123456789abcdefABCDEF") != 32U)
            return 2;
        for (i = 0U; i < 16U; ++i)
        {
            char pair[3] = {argv[2][2U * i], argv[2][2U * i + 1U], 0};
            identity[i] = (uint8_t)strtoul(pair, NULL, 16);
        }
    }
    if (argc == 4)
    {
        char *end;
        unsigned long x = strtoul(argv[3], &end, 0);
        if (*end || !x || x > UINT32_MAX - sizeof(ram) || x % 4U)
            return 2;
        base = (uint32_t)x;
    }
#ifdef _WIN32
    _setmode(0, _O_BINARY);
    _setmode(1, _O_BINARY);
#else
    if (fcntl(STDIN_FILENO, F_SETFL, O_NONBLOCK) < 0 ||
        fcntl(STDOUT_FILENO, F_SETFL, O_NONBLOCK) < 0)
        return 1;
#endif
    ranges[0] = (agent_memory_range_t){base, base + 64U, true};
    ranges[1] = (agent_memory_range_t){base + 64U, base + 128U, false};
    config.mode = !strcmp(argv[1], "spi") ? SMARTCAR_SPI :
                  !strcmp(argv[1], "uart") ? SMARTCAR_UART : SMARTCAR_CDC;
    config.millis = millis;
    config.uart_read = receive;
    config.uart_write = transmit;
    config.build_id = identity;
    config.boot_id = (uint64_t)millis(NULL) + 1U;
    config.ranges = ranges;
    config.range_count = 2U;
    config.read = read_ram;
    config.write = write_ram;
    if (!SmartCar_Start(&config))
        return 2;
    if (config.mode == SMARTCAR_SPI)
        return run_spi();
    while (!done)
    {
        SmartCar_Poll();
        idle();
    }
    return 0;
}
