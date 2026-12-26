/*********************************************************************************************************************
 * RT1064DVL6A OpenSource Library
 * SeekFree V3.11.2 + FreeRTOS V11.2.0 example
 *
 * Original SeekFree examples are not modified. This example adds a
 * FreeRTOS task around the existing bare-metal USB CDC driver.
 *********************************************************************************************************************/

#include "zf_common_headfile.h"
#include "FreeRTOS.h"
#include "task.h"
#include "app_rtos.h"
/* Select the simulated attitude stream or the original FFT/FIR example. */
#ifndef E18_DEMO_IMU
#define E18_DEMO_IMU 1
#endif
#if E18_DEMO_IMU
#include "dsp/quaternion_math_functions.h"
#else
#include "app_dsp.h"
#endif
#include "agent.h"
#include "agent_log.h"
#include "agent_port.h"
#include "zf_common_typedef.h"
#include "zf_driver_gpio.h"

#include <math.h>

#define LED_TASK_STACK_SIZE         (512U * sizeof(StackType_t))
#define DSP_TASK_STACK_SIZE         (8192U * sizeof(StackType_t))
#define LED_TASK_PRIORITY           3
#define DSP_TASK_PRIORITY           2
#if E18_DEMO_IMU
#define IMU_PERIOD_MS               10U
#define IMU_STEPS_PER_SECOND        (1000U / IMU_PERIOD_MS)
#define DEG_TO_RAD_F32              (3.14159265f / 180.0f)

volatile float32_t imu_gyro_dps[3];
volatile float32_t imu_q[4] = {1.0f, 0.0f, 0.0f, 0.0f};
volatile float32_t imu_roll_deg, imu_pitch_deg, imu_yaw_deg;
#else
#define DSP_FFT_LENGTH              256U
#endif

volatile uint8 test = 0;
//比如我们现在想看这个变量a的值
volatile uint32_t a = 1;

//我们添加一个新变量
volatile uint8 nihao = 0;

volatile bool neucarnb = false;

typedef struct a {
    int x;
    int y;
} test_struct;

test_struct test_instance = {1, 2};


static void led_task(void *param)
{
    (void)param;
    for (;;)
    {
        gpio_toggle_level(B9);
        app_delay_ms(500);
        /* Keep the Agent test symbol linked without changing its value. */
        (void)test;
        a++;
        LOG("E18 counter=%lu", (unsigned long)a);
        LOG("system start");

        test_instance.x++;

    }
}

#if E18_DEMO_IMU
static void integrate_gyro(float32_t q[4], const float32_t gyro_dps[3], float32_t dt)
{
    const float32_t omega[4] = {0.0f, gyro_dps[0] * DEG_TO_RAD_F32,
                               gyro_dps[1] * DEG_TO_RAD_F32, gyro_dps[2] * DEG_TO_RAD_F32};
    float32_t product[4];
    // 机体系角速度：q_dot = 0.5 * q ⊗ [0, wx, wy, wz]，q 按 w,x,y,z 排列。
    arm_quaternion_product_single_f32(q, omega, product);
    for (uint32_t i = 0; i < 4U; i++)
    {
        product[i] = q[i] + 0.5f * dt * product[i];
    }
    arm_quaternion_normalize_f32(product, q, 1U);
}

static void publish_attitude(const float32_t q[4])
{
    const float32_t w = q[0], x = q[1], y = q[2], z = q[3];
    const float32_t sin_pitch = 2.0f * (w*y - z*x);
    for (uint32_t i = 0; i < 4U; i++)
    {
        imu_q[i] = q[i];
    }
    // ZYX 欧拉角，限制舍入误差以免 asinf 超出定义域。
    imu_roll_deg = atan2f(2.0f * (w*x + y*z), 1.0f - 2.0f * (x*x + y*y)) / DEG_TO_RAD_F32;
    imu_pitch_deg = asinf(fmaxf(-1.0f, fminf(1.0f, sin_pitch))) / DEG_TO_RAD_F32;
    imu_yaw_deg = atan2f(2.0f * (w*z + x*y), 1.0f - 2.0f * (y*y + z*z)) / DEG_TO_RAD_F32;
}

static void dsp_task(void *param)
{
    (void)param;
    static const float32_t rates[3] = {30.0f, 20.0f, 90.0f};
    static const float32_t direction[4] = {1.0f, 0.0f, -1.0f, 0.0f};
    float32_t q[4] = {1.0f, 0.0f, 0.0f, 0.0f};
    TickType_t wake = xTaskGetTickCount();
    uint32_t step = 0U;

    for (;;)
    {
        // 依次绕 X、Y、Z 轴：正转、保持、反转、静止，各 1 秒。
        const uint32_t second = step / IMU_STEPS_PER_SECOND;
        const uint32_t axis = second / 4U;
        float32_t gyro[3] = {0};
        gyro[axis] = rates[axis] * direction[second % 4U];
        for (uint32_t i = 0; i < 3U; i++)
        {
            imu_gyro_dps[i] = gyro[i];
        }
        xTaskDelayUntil(&wake, pdMS_TO_TICKS(IMU_PERIOD_MS));
        integrate_gyro(q, gyro, IMU_PERIOD_MS * 0.001f);
        publish_attitude(q);
        step = (step + 1U) % (12U * IMU_STEPS_PER_SECOND);
    }
}
#else
static void dsp_task(void *param)
{
    float32_t input[DSP_FFT_LENGTH];
    float32_t magnitude[DSP_FFT_LENGTH / 2U];
    float32_t fir_output[DSP_FFT_LENGTH];
    const float32_t fir_coefficients[5] = {0.2f, 0.2f, 0.2f, 0.2f, 0.2f};
    uint32_t i;
    (void)param;

    for (;;)
    {
        for (i = 0; i < DSP_FFT_LENGTH; i++)
        {
            input[i] = sinf(2.0f * 3.14159265f * 16.0f * (float32_t)i / (float32_t)DSP_FFT_LENGTH);
        }

        app_dsp_fft256(input, magnitude);
        uint32_t peak_bin = 0;
        for (i = 1; i < DSP_FFT_LENGTH / 2U; i++)
        {
            if (magnitude[i] > magnitude[peak_bin])
            {
                peak_bin = i;
            }
        }
        (void)peak_bin;

        app_dsp_fir_apply(input, fir_output, DSP_FFT_LENGTH, fir_coefficients, 5);
        app_delay_ms(2000);
    }
}
#endif

static void fatal_blink(void)
{
    taskDISABLE_INTERRUPTS();
    for (;;)
    {
        gpio_toggle_level(B11);
        system_delay_us(100000);
    }
}

void vApplicationStackOverflowHook(TaskHandle_t task, char *name)
{
    (void)task;
    (void)name;
    fatal_blink();
}

void vApplicationMallocFailedHook(void)
{
    fatal_blink();
}
int main(void)
{
    uint32_t i;
    nihao = 1;//引用一下不然会被编译器优化
    neucarnb = true;
    clock_init(SYSTEM_CLOCK_600M);
    debug_init();
    gpio_init(B9, GPO, 0, GPO_PUSH_PULL);
    gpio_init(B11, GPO, 0, GPO_PUSH_PULL);

    for (i = 0; i < 5U; i++)
    {
        gpio_toggle_level(B9);
        system_delay_ms(100);
    }

    if (!Agent_PortStart())
    {
        fatal_blink();
    }

    if (app_task_create(led_task, "led", LED_TASK_STACK_SIZE, LED_TASK_PRIORITY, NULL, NULL) != 0)
    {
        while (1)
        {
        }
    }

    if (app_task_create(dsp_task, "dsp", DSP_TASK_STACK_SIZE, DSP_TASK_PRIORITY, NULL, NULL) != 0)
    {
        while (1)
        {
        }
    }

    vTaskStartScheduler();
    for (;;)
    {
    }
}
