#include "agent_image.h"
#if AGENT_ENABLE_IMAGE
#include <string.h>

#define HEADER_SIZE (28U)
#define CHUNK_SIZE (AGENT_V2_MAX_PAYLOAD - HEADER_SIZE)
#define IMAGE_LIMIT (256U * 1024U)

static agent_image_t active;
static uint32_t offset;
static uint64_t next_capture;
static bool occupied;
static uint8_t target_rate;
static uint16_t sequence;

static void pack(uint8_t *bytes, uint64_t value, unsigned size)
{
    unsigned i;
    for (i = 0U; i < size; ++i)
    {
        bytes[i] = (uint8_t)(value >> (8U * i));
    }
}

void Agent_ImageRate(uint8_t fps)
{
    Agent_PortLock();
    target_rate = fps;
    next_capture = 0U;
    Agent_PortUnlock();
}

bool Agent_ImagePublish(const agent_image_t *image)
{
    uint16_t minimum;
    if (!image || !image->data || !image->release || !image->width || !image->height ||
        (image->format != AGENT_GRAY8 && image->format != AGENT_BINARY_MSB))
    {
        return false;
    }
    minimum = image->format == AGENT_GRAY8 ? image->width : (uint16_t)((image->width + 7U) / 8U);
    if (image->stride < minimum || (uint32_t)image->stride * image->height > IMAGE_LIMIT)
    {
        return false;
    }
    Agent_PortLock();
    if (!target_rate || occupied || image->capture_us < next_capture)
    {
        Agent_PortUnlock();
        return false;
    }
    active = *image;
    next_capture = image->capture_us + 1000000U / target_rate;
    offset = 0U;
    occupied = true;
    Agent_PortUnlock();
    return true;
}

bool Agent_ImagePoll(void)
{
    uint8_t payload[AGENT_V2_MAX_PAYLOAD];
    uint32_t total;
    uint32_t count;
    uint8_t rate;
    agent_image_t work;

    Agent_PortLock();
    if (!occupied)
    {
        Agent_PortUnlock();
        return false;
    }
    work = active;
    rate = target_rate;
    Agent_PortUnlock();
    total = (uint32_t)work.stride * work.height;
    count = total - offset;
    if (count > CHUNK_SIZE)
    {
        count = CHUNK_SIZE;
    }
    if (rate)
    {
        payload[0] = work.stream;
        pack(payload + 1U, work.frame, 4U);
        pack(payload + 5U, work.capture_us, 8U);
        pack(payload + 13U, work.width, 2U);
        pack(payload + 15U, work.height, 2U);
        pack(payload + 17U, work.stride, 2U);
        payload[19] = (uint8_t)work.format;
        pack(payload + 20U, total, 4U);
        pack(payload + 24U, offset, 4U);
        memcpy(payload + HEADER_SIZE, work.data + offset, count);
        if (Agent_SendImageChunk(sequence++, payload, count + HEADER_SIZE) == 0)
        {
            offset += count;
            if (offset < total)
            {
                return true;
            }
        }
    }
    Agent_PortLock();
    occupied = false;
    Agent_PortUnlock();
    work.release(work.data, work.context);
    return false;
}

#endif
