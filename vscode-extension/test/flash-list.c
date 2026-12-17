/* Host-only protocol test. No board, serial device or hardware driver. */
#include <assert.h>
#include <stdio.h>
#include "../../E18/code/core/agent.c"
#include "flash_store_port.h"

const uint8_t smartcar_build_id[16] = {42};
static uint8_t ram[256], disk[1024], reply[512];
static bool fail;
static unsigned writes;
size_t FlashStore_PortInit(void) { return sizeof(disk); }
const uint8_t *FlashStore_PortData(void) { return disk; }
bool FlashStore_PortWrite(const void *h, size_t n, const void *d, size_t m)
{
    ++writes;
    if (fail) return false;
    memcpy(disk, h, n);
    memcpy(disk + n, d, m);
    return true;
}
void Agent_PortLock(void) {}
void Agent_PortUnlock(void) {}
void Agent_PortIdentity(uint8_t build[16], uint64_t *boot, uint8_t *be)
{
    memcpy(build, smartcar_build_id, 16);
    *boot = 1;
    *be = 0;
}
bool Agent_PortMemoryAllowed(uint32_t a, uint8_t n, bool write)
{
    (void)write;
    return a >= 4 && a <= sizeof(ram) - n;
}
void Agent_PortRead(uint32_t a, uint8_t *v, uint8_t n) { memcpy(v, ram + a, n); }
void Agent_PortWrite(uint32_t a, const uint8_t *v, uint8_t n) { memcpy(ram + a, v, n); }
int Agent_PortSubmit(agent_channel_t c, const uint8_t *b, size_t n)
{
    size_t len;
    assert(c == AGENT_CONTROL && b[n - 1] == 0);
    assert(agent_cobs_decode(b, n - 1, reply, sizeof(reply), &len));
    assert(len == 6U + agent_read_u16_le(reply + 4));
    return 0;
}
static void send_cmd(uint8_t cmd, const uint8_t *data, size_t n)
{
    uint8_t frame[512];
    size_t size = encode_payload(cmd, 123, data, n, frame, sizeof(frame));
    reply[1] = 255;
    Agent_RxBytes(frame, size);
    assert(reply[1] != 255 && agent_read_u16_le(reply + 2) == 123);
}
static void count(unsigned n)
{
    send_cmd(23, NULL, 0);
    assert(reply[1] == 23 && !memcmp(reply + 6, smartcar_build_id, 16) && reply[22] == n);
}
static void persist(uint8_t address, uint8_t value)
{
    uint8_t data[] = {address,0,0,0,4,value,0,0,0};
    ram[address] = value;
    send_cmd(22, data, sizeof(data));
    assert(reply[1] == 5 && reply[7] == 0);
}
int main(void)
{
    Agent_Init();
    Agent_RestoreParameters();
    send_cmd(0, NULL, 0);
    send_cmd(29, NULL, 0);
    assert(reply[1] == 29 && (reply[6] & 12) == 12);
    count(0);
    assert(!writes);
    persist(4, 9);
    persist(8, 7);
    count(2);
    uint8_t req[25] = {0};
    memcpy(req, reply + 6, 16);
    memcpy(req + 16, reply + 23, 9);
    send_cmd(24, req, 24);
    assert(reply[7] == AGENT_STATUS_PAYLOAD_LENGTH);
    req[0]++;
    send_cmd(24, req, 25);
    assert(reply[7] == AGENT_STATUS_VALUE_CHANGED);
    req[0]--;
    req[21]++;
    send_cmd(24, req, 25);
    assert(reply[7] == AGENT_STATUS_VALUE_CHANGED && writes == 2);
    req[21]--;
    send_cmd(24, req, 25);
    assert(reply[7] == 0 && ram[4] == 9);
    send_cmd(24, req, 25);
    assert(reply[7] == AGENT_STATUS_SUB_UNKNOWN);
    persist(8, 11);
    count(1);
    memset(ram, 0, sizeof(ram));
    Agent_RestoreParameters();
    assert(!ram[4] && ram[8] == 11);
    for (int a = 12; a <= 132; a += 4) persist((uint8_t)a, 1);
    count(32);
    assert(agent_read_u16_le(reply + 4) == 305);
    assert(Agent_SaveParameter(136, ram + 136, 4) == AGENT_STATUS_SUB_FULL);
    assert(Agent_SaveParameter(10, ram + 10, 2) == AGENT_STATUS_ADDRESS_RANGE);
    uint8_t old[400];
    assert(FlashStore_Load(0x50415201U, old, sizeof(old)));
    old[0]++;
    assert(FlashStore_Save(0x50415201U, old, sizeof(old)));
    memset(ram, 0, sizeof(ram));
    Agent_RestoreParameters();
    count(0);
    assert(!ram[8] && FlashStore_Load(0x50415201U, old, sizeof(old)));
    assert(old[0] == 42);
    for (size_t i = 16; i < sizeof(old); ++i) assert(!old[i]);
    persist(4, 9);
    fail = true;
    send_cmd(24, req, 25);
    assert(reply[7] == AGENT_STATUS_FLASH);
    send_cmd(23, NULL, 0);
    assert(reply[1] == 5 && reply[7] == AGENT_STATUS_FLASH);
    fail = false;
    Agent_RestoreParameters();
    count(1);
    puts("Flash protocol and boot table OK");
    return 0;
}
