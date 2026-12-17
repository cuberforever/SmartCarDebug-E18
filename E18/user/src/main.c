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
#include "app_dsp.h"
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
#define DSP_FFT_LENGTH              256U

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

        test_instance.x++;
        
    }
}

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
