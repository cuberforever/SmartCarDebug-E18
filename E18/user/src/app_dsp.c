#include "app_dsp.h"

/* Keep the board's FFT/FIR wrapper independent of unrelated DSP intrinsics. */
#include "dsp/complex_math_functions.h"
#include "dsp/filtering_functions.h"
#include "dsp/transform_functions.h"

#define APP_DSP_FFT_LENGTH 256U
#define APP_DSP_FFT_BINS   (APP_DSP_FFT_LENGTH / 2U)
#define APP_DSP_FIR_MAX_TAPS       64U
#define APP_DSP_FIR_MAX_BLOCK_SIZE 256U

static arm_rfft_fast_instance_f32 s_rfft;
static uint8_t s_rfft_ready;
static float32_t s_fft_input[APP_DSP_FFT_LENGTH];
static float32_t s_fft_buffer[APP_DSP_FFT_LENGTH];

static arm_fir_instance_f32 s_fir;
/* CMSIS-DSP requires numTaps + blockSize - 1 state elements. */
static float32_t s_fir_state[APP_DSP_FIR_MAX_TAPS + APP_DSP_FIR_MAX_BLOCK_SIZE];
static uint32_t s_fir_taps;
static uint32_t s_fir_block_size;

int app_dsp_fft256(const float32_t *input, float32_t *magnitude)
{
    if ((input == NULL) || (magnitude == NULL))
    {
        return -1;
    }

    if (s_rfft_ready == 0U)
    {
        arm_rfft_fast_init_256_f32(&s_rfft);
        s_rfft_ready = 1U;
    }

    for (uint32_t i = 0; i < APP_DSP_FFT_LENGTH; i++)
    {
        s_fft_input[i] = input[i];
    }
    arm_rfft_fast_f32(&s_rfft, s_fft_input, s_fft_buffer, 0U);
    arm_cmplx_mag_f32(s_fft_buffer, magnitude, APP_DSP_FFT_BINS);
    return 0;
}

float32_t app_dsp_fir_apply(const float32_t *input,
                            float32_t *output,
                            uint32_t length,
                            const float32_t *coefficients,
                            uint32_t taps)
{
    if ((input == NULL) || (output == NULL) || (coefficients == NULL) ||
        (length == 0U) || (length > APP_DSP_FIR_MAX_BLOCK_SIZE) ||
        (taps == 0U) || (taps > APP_DSP_FIR_MAX_TAPS))
    {
        return 0.0f;
    }

    if ((taps != s_fir_taps) || (length != s_fir_block_size))
    {
        arm_fir_init_f32(&s_fir, taps, (float32_t *)coefficients, s_fir_state, length);
        s_fir_taps = taps;
        s_fir_block_size = length;
    }

    arm_fir_f32(&s_fir, input, output, length);
    return output[length - 1U];
}
