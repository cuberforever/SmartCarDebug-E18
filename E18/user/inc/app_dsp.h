#ifndef APP_DSP_H
#define APP_DSP_H

#include <stdint.h>
#include "arm_math_types.h"

#ifdef __cplusplus
extern "C" {
#endif

int app_dsp_fft256(const float32_t *input, float32_t *magnitude);
float32_t app_dsp_fir_apply(const float32_t *input,
                            float32_t *output,
                            uint32_t length,
                            const float32_t *coefficients,
                            uint32_t taps);

#ifdef __cplusplus
}
#endif

#endif /* APP_DSP_H */
