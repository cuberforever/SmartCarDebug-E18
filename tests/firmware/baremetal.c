/* Link the complete polling example without a vendor SDK. The test exercises
 * RAM policy but never dereferences a target address on the host machine. */
#include "agent_direct.h"
#include "agent_codec.h"
#include <assert.h>

static bool clear_to_send;
static unsigned sent;

bool Agent_Board_TrySend(const uint8_t *bytes, size_t count)
{
    uint8_t frame[AGENT_MAX_FRAME];
    size_t length;
    if (!clear_to_send) return false;
    assert(bytes[count - 1U] == 0U);
    assert(agent_cobs_decode(bytes, count - 1U, frame, sizeof(frame), &length));
    assert(length >= AGENT_HEADER_SIZE && agent_read_u16_le(frame + 2U) == 17U);
    assert(frame[1] == (sent ? AGENT_CMD_CAPS : AGENT_CMD_ACK));
    ++sent;
    return true;
}

int main(void)
{
    const agent_memory_range_t windows[] = {{4,16,false}, {16,64,true}};
    const agent_memory_range_t bad[] = {{4,32,false}, {16,64,true}};
    const uint8_t build[16] = {42};
    uint8_t hello[AGENT_MAX_WIRE_FRAME];
    size_t size, i;
    assert(!Agent_DirectStart(NULL, 0U, build, 1U));
    assert(!Agent_DirectStart(bad, 2U, build, 1U));
    assert(Agent_DirectStart(windows, 2U, build, 1U));
    assert(Agent_PortMemoryAllowed(4U, 4U, false));
    assert(!Agent_PortMemoryAllowed(4U, 4U, true));
    assert(!Agent_PortMemoryAllowed(15U, 2U, false));
    assert(Agent_PortMemoryAllowed(60U, 4U, true));
    assert(!Agent_PortMemoryAllowed(61U, 4U, false));
    assert(!Agent_PortMemoryAllowed(UINT32_MAX, 2U, false));
    size = encode_payload(AGENT_CMD_HELLO, 17U, NULL, 0U, hello, sizeof(hello));
    for (i = 0U; i < size; ++i) assert(Agent_Loop_RxByte(hello[i]));
    Agent_Loop_Poll(10U);
    assert(!sent && !Agent_Loop_RxByte(hello[0]));
    clear_to_send = true;
    Agent_Loop_Poll(11U);
    assert(sent == 1 && Agent_Loop_RxByte(hello[0]));
    Agent_Loop_Poll(12U);
    assert(sent == 2);
    return 0;
}
