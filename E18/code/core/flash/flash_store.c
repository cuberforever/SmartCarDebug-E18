#include "flash_store_port.h"

#if !defined(SMARTCAR_ENABLE_FLASH) || SMARTCAR_ENABLE_FLASH
#include <string.h>

#define FLASH_STORE_MAGIC 0x31534353U

typedef struct
{
    uint32_t magic;
    uint32_t schema;
    uint32_t size;
    uint32_t crc;
} flash_store_header_t;

static size_t capacity;

static uint32_t payload_crc(const uint8_t *data, size_t size)
{
    uint32_t crc = UINT32_MAX;
    while (size--)
    {
        crc ^= *data++;
        for (unsigned bit = 0U; bit < 8U; ++bit)
        {
            crc = (crc >> 1U) ^ ((crc & 1U) ? 0xEDB88320U : 0U);
        }
    }
    return ~crc;
}

bool FlashStore_Init(void)
{
    capacity = FlashStore_PortInit();
    return capacity > sizeof(flash_store_header_t);
}

static bool valid_buffer(const void *data, size_t size)
{
    return data && size && size <= UINT32_MAX && capacity > sizeof(flash_store_header_t) &&
           size <= capacity - sizeof(flash_store_header_t);
}

bool FlashStore_Load(uint32_t schema, void *data, size_t size)
{
    flash_store_header_t header;
    if (!valid_buffer(data, size))
    {
        return false;
    }
    const uint8_t *stored = FlashStore_PortData();
    if (!stored)
    {
        return false;
    }
    memcpy(&header, stored, sizeof(header));
    const uint8_t *payload = stored + sizeof(header);
    if (header.magic != FLASH_STORE_MAGIC || header.schema != schema || header.size != size ||
        header.crc != payload_crc(payload, size))
    {
        return false;
    }
    memcpy(data, payload, size);
    return true;
}

static bool matches(const uint8_t *stored, const flash_store_header_t *header, const void *data)
{
    return stored && !memcmp(stored, header, sizeof(*header)) &&
           !memcmp(stored + sizeof(*header), data, header->size);
}

bool FlashStore_Save(uint32_t schema, const void *data, size_t size)
{
    if (!valid_buffer(data, size))
    {
        return false;
    }
    const flash_store_header_t header = {FLASH_STORE_MAGIC, schema, (uint32_t)size, payload_crc(data, size)};
    const uint8_t *stored = FlashStore_PortData();
    if (!stored)
    {
        return false;
    }
    if (matches(stored, &header, data))
    {
        return true;
    }
    return FlashStore_PortWrite(&header, sizeof(header), data, size) &&
           matches(FlashStore_PortData(), &header, data);
}
#endif
