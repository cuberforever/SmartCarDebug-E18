#ifndef FLASH_STORE_PORT_H
#define FLASH_STORE_PORT_H

#include "flash_store.h"

/* Return the reserved region's capacity in bytes, or zero on failure. */
size_t FlashStore_PortInit(void);
/* Return a readable view of the entire region, or NULL on failure. */
const uint8_t *FlashStore_PortData(void);
/* Erase the region, then store header followed by payload. Refresh the read view. */
bool FlashStore_PortWrite(const void *header, size_t header_size, const void *data, size_t size);

#endif
