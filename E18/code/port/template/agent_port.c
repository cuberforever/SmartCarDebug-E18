#include "agent_port.h"
#include "board.h"

#if AGENT_ENABLE_PARAM_FLASH || AGENT_ENABLE_LOG || AGENT_ENABLE_STATS || AGENT_ENABLE_IMAGE
#error "Implement the optional hooks before enabling features in the polling port"
#endif

bool Agent_PortStart(void)
{
    if (!Board_Init())
        return false;
    Agent_Init();
    return true;
}

void Agent_PortRunOnce(void)
{
    /* Bound RX work so a busy link cannot monopolize the main loop. */
    Agent_Poll(Board_Millis());
    for (unsigned i = 0; i < 128U; ++i)
    {
        uint8_t byte;
        int result = Board_ReadByte(&byte);
        if (result < 0)
            Agent_Init();
        if (result <= 0)
            break;
        Agent_RxBytes(&byte, 1U);
    }
}

void Agent_PortLock(void) {}
void Agent_PortUnlock(void) {}

int Agent_PortSubmit(agent_channel_t channel, const uint8_t *data, size_t length)
{
    return Board_Submit(channel, data, length);
}

void Agent_PortIdentity(uint8_t build[16], uint64_t *boot, uint8_t *big_endian)
{
    Board_Identity(build, boot, big_endian);
}

bool Agent_PortMemoryAllowed(uint32_t address, uint8_t length, bool write)
{
    return Board_Allowed(address, length, write);
}

void Agent_PortRead(uint32_t address, uint8_t *data, uint8_t length)
{
    Board_Read(address, data, length);
}

void Agent_PortWrite(uint32_t address, const uint8_t *data, uint8_t length)
{
    Board_Write(address, data, length);
}
