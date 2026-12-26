/* No actuators. A received event increments a read-only counter on the next tick. */
#define _POSIX_C_SOURCE 200809L
#include "smartcar_linux.h"
#include "demo_build.h"
#include <signal.h>
#include <stdio.h>
#include <time.h>

static volatile sig_atomic_t running = 1;
static uint32_t ticks, starts;
static float gain = 1.25f;
static int16_t trim;
static bool pending;

static const sc_field_t fields[] = {
    SC_READ_ONLY(1, SC_U32, ticks),
    SC_READ_WRITE(2, SC_F32, gain),
    SC_READ_WRITE(3, SC_I16, trim),
    SC_READ_ONLY(4, SC_U32, starts),
};

static bool receive_event(uint8_t action, uint32_t request, void *context)
{
    (void)request;
    (void)context;
    /* A real application must check its own interlocks and queue capacity. */
    if (action != AGENT_TRIGGER_START || pending) return false;
    pending = true;
    return true;
}

static void stop(int sig)
{
    (void)sig;
    running = 0;
}

int main(int argc, char **argv)
{
    const struct timespec period = {0, 1000000L};
    const uint8_t build_id[16] = DEMO_BUILD_ID;
    if (argc != 2) {
        fprintf(stderr, "usage: %s /absolute/private/directory/agent.sock\n", argv[0]);
        return 2;
    }
    signal(SIGINT, stop);
    signal(SIGTERM, stop);
    if (SmartcarLinux_Open(argv[1], build_id, fields, sizeof(fields) / sizeof(fields[0]))) {
        perror("SmartcarLinux_Open");
        return 1;
    }
    Agent_SetTriggerHandler(receive_event, NULL);
    while (running) {
        ++ticks;
        if (pending) {
            pending = false;
            ++starts;
            printf("demo event accepted, starts=%u\n", (unsigned)starts);
            fflush(stdout);
        }
        SmartcarLinux_Poll();
        nanosleep(&period, NULL);
    }
    SmartcarLinux_Close();
    return 0;
}
