#ifndef AGENT_IMAGE_H
#define AGENT_IMAGE_H

#include "agent.h"

#ifdef __cplusplus
extern "C" {
#endif

#if AGENT_ENABLE_IMAGE

typedef enum {AGENT_GRAY8 = 1, AGENT_BINARY_MSB = 2} agent_image_format_t;

typedef struct
{
    uint8_t stream;
    uint32_t frame;
    uint64_t capture_us;
    uint16_t width;
    uint16_t height;
    uint16_t stride;
    agent_image_format_t format;
    const uint8_t *data;
    void (*release)(const uint8_t *data, void *context);
    void *context;
} agent_image_t;

/* One application producer. true transfers buffer ownership until release in TX-side task context. */
bool Agent_ImagePublish(const agent_image_t *image);
void Agent_ImageRate(uint8_t fps);
bool Agent_ImagePoll(void);

#endif
#ifdef __cplusplus
}
#endif
#endif
