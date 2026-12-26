/* Native fake port for test_firmware_agent.py. Only this process's byte array
 * is addressable. stdout contains real v2 frames, never fixture metadata. */
#include "agent.h"
#include "agent_codec.h"
#include "agent_image.h"
#include "agent_log.h"
#include <assert.h>
#include <stdio.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif

#define BASE 0x20000000U
static uint8_t ram[256];
static bool locked, drop_reply;

void Agent_PortLock(void) { assert(!locked); locked = true; }
void Agent_PortUnlock(void) { assert(locked); locked = false; }

void Agent_PortIdentity(uint8_t build[16], uint64_t *boot, uint8_t *be)
{
    memset(build, 42, 16U);
    *boot = UINT64_C(0x123456789ABCDEF0);
    *be = 0U;
}

bool Agent_PortMemoryAllowed(uint32_t address, uint8_t width, bool write)
{
    assert(!locked);
    return address >= BASE && address - BASE <= (write ? 128U : sizeof(ram)) - width;
}

void Agent_PortRead(uint32_t address, uint8_t *data, uint8_t width)
{
    assert(Agent_PortMemoryAllowed(address, width, false));
    memcpy(data, ram + (address - BASE), width);
}

void Agent_PortWrite(uint32_t address, const uint8_t *data, uint8_t width)
{
    assert(Agent_PortMemoryAllowed(address, width, true));
    memcpy(ram + (address - BASE), data, width);
}

int Agent_PortSubmit(agent_channel_t channel, const uint8_t *bytes, size_t count)
{
    assert(!locked && channel <= AGENT_IMAGE && count && count <= AGENT_MAX_WIRE_FRAME);
    assert(!bytes[count - 1U] && !memchr(bytes, 0, count - 1U));
    if (drop_reply)
    {
        drop_reply = false;
        return -1;
    }
    return fwrite(bytes, 1U, count, stdout) == count ? 0 : -1;
}

#if AGENT_ENABLE_TRIGGER
static bool on_trigger(uint8_t action, uint32_t request, void *context)
{
    assert(!locked && context == ram && action && request);
    ++ram[0];
    agent_write_u32_le(ram + 4U, request);
    return action == AGENT_TRIGGER_START;
}
#endif

#if AGENT_ENABLE_STATS
void Agent_PortStats(agent_tx_stats_t *stats)
{
    const agent_tx_stats_t values = {{1,2,3}, {4,5,6}, 7,8,9,10,11};
    *stats = values;
}
#endif

#if AGENT_ENABLE_LOG
static agent_log_record_t queued;
static bool pending;
uint64_t Agent_LogPortTimeUs(void) { assert(locked); return UINT64_C(123456); }

bool Agent_LogPortPush(const agent_log_record_t *record, uint8_t *depth)
{
    assert(locked && !pending);
    queued = *record;
    *depth = 1U;
    pending = true;
    return true;
}

bool Agent_LogPortTake(agent_log_record_t *record, bool alarm)
{
    if (!pending || queued.ticket.alarm != alarm) return false;
    *record = queued;
    pending = false;
    return true;
}

static void log_event(void)
{
    static agent_log_site_t site;
    agent_log_ticket_t ticket;
    uint8_t wire[AGENT_MAX_WIRE_FRAME];
    size_t count;
    if (Agent_LogBegin(&site, "src/Fake.c", 42, false, &ticket))
    {
        Agent_LogFinish(&ticket, "rpm=%d", 1024);
    }
    count = Agent_LogNext(wire, sizeof(wire), false);
    if (count && !Agent_PortSubmit(AGENT_TELEMETRY, wire, count))
    {
        Agent_LogSent(1U);
    }
}
#endif

#if AGENT_ENABLE_IMAGE
static void released(const uint8_t *data, void *context)
{
    assert(!locked && data == context);
    ++ram[1];
}

static void publish(void)
{
    static uint8_t pixels[512];
    agent_image_t image = {3, 19, 987654, 32, 16, 32, AGENT_GRAY8, pixels, released, pixels};
    memset(pixels, 0xAE, sizeof(pixels));
    (void)Agent_ImagePublish(&image);
    while (Agent_ImagePoll()) {}
}
#endif

int main(void)
{
    /* Fixture commands have a byte opcode and a little-endian u32 argument.
     * R passes exactly that many bytes to the portable decoder in one call. */
    uint8_t op[5], bytes[4096];
#ifdef _WIN32
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
#endif
    Agent_Init();
    while (fread(op, 1U, sizeof(op), stdin) == sizeof(op))
    {
        uint32_t n = agent_read_u32_le(op + 1U);
        switch (op[0])
        {
            case 'R':
                if (n > sizeof(bytes) || fread(bytes, 1U, n, stdin) != n) return 2;
                Agent_RxBytes(bytes, n);
                break;
            case 'P': Agent_Process(n); break;
            case 'S': Agent_SampleV2(n, (uint64_t)n * 1000U); break;
            case 'I': Agent_Init(); break;
            case 'D': drop_reply = true; break;
#if AGENT_ENABLE_TRIGGER
            case 'T': Agent_SetTriggerHandler(n ? on_trigger : NULL, ram); break;
#endif
#if AGENT_ENABLE_IMAGE
            case 'V': publish(); break;
#endif
#if AGENT_ENABLE_LOG
            case 'L': log_event(); break;
#endif
            default: return 3;
        }
        assert(!locked);
    }
    return ferror(stdin) || ferror(stdout);
}
