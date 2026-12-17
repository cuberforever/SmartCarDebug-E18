/* Host-only fake board. Tests exercise the actual core, never physical RAM. */
#include "agent_port.h"
#include "board.h"
#include <stdlib.h>
#include <string.h>

#define CHECK(expr) do { if (!(expr)) abort(); } while (0)
static const uint8_t *rx;
static size_t remaining;
static uint32_t now;
static unsigned replies;
static bool disconnected;
static uint8_t frame[512], value;

bool Board_Init(void) { return true; }
uint32_t Board_Millis(void) { return now; }
int Board_ReadByte(uint8_t *byte)
{
    if (disconnected) { disconnected = false; return -1; }
    if (!remaining) return 0;
    *byte = *rx++;
    --remaining;
    return 1;
}

int Board_Submit(agent_channel_t ch, const uint8_t *data, size_t n)
{
    CHECK(ch == AGENT_CONTROL && n >= 2 && data[n-1] == 0);
    size_t used = 0;
    for (size_t i = 0; i < n-1; )
    {
        unsigned code = data[i++];
        CHECK(code && code-1 <= n-1-i && used+code <= sizeof(frame));
        memcpy(frame+used, data+i, code-1);
        i += code-1;
        used += code-1;
        if (code != 255 && i < n-1) frame[used++] = 0;
    }
    CHECK(used >= 6 && frame[0] == 2 && frame[2] == 1 && frame[3] == 0);
    CHECK(used == 6U + frame[4] + 256U*frame[5]);
    if (!replies) CHECK(frame[1] == AGENT_CMD_ACK && frame[7] == AGENT_STATUS_OK);
    ++replies;
    return 0;
}

void Board_Identity(uint8_t build[16], uint64_t *boot, uint8_t *big_endian)
{
    memset(build, 0x42, 16);
    *boot = 17;
    *big_endian = 0;
}

bool Board_Allowed(uint32_t addr, uint8_t len, bool write)
{
    (void)write;
    return addr == 0x1000 && len == 1;
}
void Board_Read(uint32_t addr, uint8_t *data, uint8_t len)
{
    CHECK(Board_Allowed(addr, len, false));
    *data = value;
}
void Board_Write(uint32_t addr, const uint8_t *data, uint8_t len)
{
    CHECK(Board_Allowed(addr, len, true));
    value = *data;
}

static void feed(const uint8_t *bytes, size_t size)
{
    rx = bytes;
    remaining = size;
    Agent_PortRunOnce();
    CHECK(!remaining);
}

int main(void)
{
    const uint8_t hello[] = {2,2,2,1,1,1,1,0};
    uint8_t write[] = {4,2,4,1,2,6,1,2,0x10,1,3,1,37,0};
    CHECK(Agent_PortStart());
    feed(hello, 3);
    CHECK(!replies);
    feed(hello+3, sizeof(hello)-3);
    CHECK(replies == 2 && frame[1] == 8 && frame[4] == 34);
    CHECK(frame[16] == 0x42 && frame[32] == 17);
    feed(write, sizeof(write));
    CHECK(replies == 3 && value == 37 && frame[7] == AGENT_STATUS_OK);
    write[8] = 0x20;
    write[12] = 99;
    feed(write, sizeof(write));
    CHECK(replies == 4 && value == 37 && frame[7] == AGENT_STATUS_ADDRESS_RANGE);
    write[8] = 0x10;
    now = 6001;
    feed(write, sizeof(write));
    CHECK(value == 37 && frame[7] == AGENT_STATUS_VERSION);
    feed(hello, sizeof(hello));
    disconnected = true;
    Agent_PortRunOnce();
    feed(write, sizeof(write));
    CHECK(replies == 8 && value == 37 && frame[7] == AGENT_STATUS_VERSION);
    return 0;
}
