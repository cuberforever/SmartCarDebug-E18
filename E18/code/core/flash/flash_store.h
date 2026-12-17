#ifndef FLASH_STORE_H
#define FLASH_STORE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Call from one task or the main loop. Buffers must be in RAM. */
bool FlashStore_Init(void);
bool FlashStore_Load(uint32_t schema, void *data, size_t size);
bool FlashStore_Save(uint32_t schema, const void *data, size_t size);

#ifdef __cplusplus
}
#endif
#endif
