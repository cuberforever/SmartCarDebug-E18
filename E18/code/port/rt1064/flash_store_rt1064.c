#include "flash_store_port.h"

#if !defined(SMARTCAR_ENABLE_FLASH) || SMARTCAR_ENABLE_FLASH
#include "flash_store_rt1064_layout.h"
#include "zf_driver_romapi.h"

#define FLASH_INSTANCE 1U
#define PROGRAM_PAGE   256U
#define STORE_ADDRESS  (E18_FLASH_BASE + E18_FLASH_STORE_OFFSET)

extern const flexspi_nor_config_t qspiflash_config;
static flexspi_nor_config_t nor_config;

size_t FlashStore_PortInit(void)
{
    nor_config = qspiflash_config;
    if (nor_config.pageSize != PROGRAM_PAGE || nor_config.sectorSize != E18_FLASH_STORE_SIZE ||
        nor_config.memConfig.sflashA1Size != E18_FLASH_STORE_OFFSET + E18_FLASH_STORE_SIZE)
    {
        return 0U;
    }
    rom_api_init();
    return E18_FLASH_STORE_SIZE;
}

const uint8_t *FlashStore_PortData(void)
{
    SCB_InvalidateDCache_by_Addr((void *)STORE_ADDRESS, E18_FLASH_STORE_SIZE);
    return (const uint8_t *)STORE_ADDRESS;
}

bool FlashStore_PortWrite(const void *header, size_t header_size, const void *data, size_t size)
{
    if (header_size >= PROGRAM_PAGE || size > E18_FLASH_STORE_SIZE - header_size)
    {
        return false;
    }
    const uint8_t *source = data;
    uint32_t page[PROGRAM_PAGE / sizeof(uint32_t)];
    uint32_t irq_mask = __get_PRIMASK();
    __disable_irq();
    status_t status = rom_api_flexspi_nor_flash_erase(FLASH_INSTANCE, &nor_config,
                                                    E18_FLASH_STORE_OFFSET, E18_FLASH_STORE_SIZE);
    __set_PRIMASK(irq_mask);

    for (size_t offset = 0U; status == kStatus_Success && size; offset += PROGRAM_PAGE)
    {
        size_t prefix = offset == 0U ? header_size : 0U;
        size_t count = size < PROGRAM_PAGE - prefix ? size : PROGRAM_PAGE - prefix;
        memset(page, 0xFF, sizeof(page));
        if (prefix)
        {
            memcpy(page, header, prefix);
        }
        memcpy((uint8_t *)page + prefix, source, count);
        irq_mask = __get_PRIMASK();
        __disable_irq();
        status = rom_api_flexspi_nor_flash_page_program(FLASH_INSTANCE, &nor_config,
                                                        E18_FLASH_STORE_OFFSET + offset, page);
        __set_PRIMASK(irq_mask);
        source += count;
        size -= count;
    }
    irq_mask = __get_PRIMASK();
    __disable_irq();
    rom_api_flexspi_clear_cache(FLASH_INSTANCE);
    __set_PRIMASK(irq_mask);
    return status == kStatus_Success;
}
#endif
