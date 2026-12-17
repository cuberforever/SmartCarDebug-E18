#ifndef SMARTCAR_BOARD_H
#define SMARTCAR_BOARD_H

#include "agent.h"

/* Single-threaded polling contract. No Agent API calls from interrupts. */
bool Board_Init(void);
uint32_t Board_Millis(void);
/* 1 = byte, 0 = empty, negative = lost link/overflow; discard stale RX/TX. */
int Board_ReadByte(uint8_t *byte);
/* Copy the entire frame before returning 0. Never retain the caller's pointer. */
int Board_Submit(agent_channel_t channel, const uint8_t *data, size_t size);
void Board_Identity(uint8_t build[16], uint64_t *boot, uint8_t *big_endian);
bool Board_Allowed(uint32_t address, uint8_t length, bool write);
void Board_Read(uint32_t address, uint8_t *data, uint8_t length);
void Board_Write(uint32_t address, const uint8_t *data, uint8_t length);

#endif
