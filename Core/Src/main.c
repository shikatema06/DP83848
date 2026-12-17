/* USER CODE BEGIN Header */
/**
  ******************************************************************************
  * @file           : main.c
  * @brief          : Main program body
  ******************************************************************************
  * @attention
  *
  * Copyright (c) 2026 STMicroelectronics.
  * All rights reserved.
  *
  * This software is licensed under terms that can be found in the LICENSE file
  * in the root directory of this software component.
  * If no LICENSE file comes with this software, it is provided AS-IS.
  *
  ******************************************************************************
  */
/* USER CODE END Header */
/* Includes ------------------------------------------------------------------*/
#include "main.h"
#include "i2c.h"
#include "lwip.h"
#include "spi.h"
#include "tim.h"
#include "usart.h"
#include "gpio.h"

/* Private includes ----------------------------------------------------------*/
/* USER CODE BEGIN Includes */
#include "tcp_echoserver.h"
#include "net_config.h"
#include "ad7767.h"
#include "hdc1010.h"
#include "hall_io.h"

#include "i2c.h"
/* USER CODE END Includes */

/* Private typedef -----------------------------------------------------------*/
/* USER CODE BEGIN PTD */

/* USER CODE END PTD */

/* Private define ------------------------------------------------------------*/
/* USER CODE BEGIN PD */

/* USER CODE END PD */

/* Private macro -------------------------------------------------------------*/
/* USER CODE BEGIN PM */

/* USER CODE END PM */

/* Private variables ---------------------------------------------------------*/

/* USER CODE BEGIN PV */

/* USER CODE END PV */

/* Private function prototypes -----------------------------------------------*/
void SystemClock_Config(void);
/* USER CODE BEGIN PFP */

/* USER CODE END PFP */

/* Private user code ---------------------------------------------------------*/
/* USER CODE BEGIN 0 */

/* USER CODE END 0 */

/**
  * @brief  The application entry point.
  * @retval int
  */
int main(void)
{

  /* USER CODE BEGIN 1 */

  /*
   * App 链接到 Slot A (0x08010000) 或 Slot B (0x08060000)，
   * 必须在启动时将 VTOR 指向 App 自身的向量表。
   * 使用 GCC 启动文件导出的 g_pfnVectors 符号，
   * 这样编译到哪个槽，VTOR 就自动指向哪个槽。
   */
  extern uint32_t g_pfnVectors[];
  SCB->VTOR = (uint32_t)g_pfnVectors;

  /* Bootloader 在 jump_to_app() 里调用了 __disable_irq() 并停止 SysTick，
   * App 启动后 primask 仍是 1。HAL_Delay / lwIP 计时全部基于 SysTick，
   * 不重新开中断会导致 uwTick 永远是 0，整个 main() 卡死在某个 HAL 延时里。
   * 这里在 VTOR 重定位之后第一时间把全局中断重新打开。 */
  __enable_irq();

  /* USER CODE END 1 */

  /* MCU Configuration--------------------------------------------------------*/

  /* Reset of all peripherals, Initializes the Flash interface and the Systick. */
  HAL_Init();

  /* USER CODE BEGIN Init */

  /* USER CODE END Init */

  /* Configure the system clock */
  SystemClock_Config();

  /* USER CODE BEGIN SysInit */

  /* USER CODE END SysInit */

  /* Initialize all configured peripherals */
  MX_GPIO_Init();
  MX_SPI1_Init();
  MX_SPI2_Init();
  MX_SPI3_Init();
  MX_USART1_UART_Init();
  MX_USART2_UART_Init();
  MX_USART3_UART_Init();
  MX_LWIP_Init();
  MX_I2C2_Init();
  MX_TIM7_Init();
  /* USER CODE BEGIN 2 */
  /* HDC1010 温湿度: I2C2 已在上一行初始化好。这里只配好器件工作模式,
   * 失败(写不进去/回读不一致)不阻塞启动 —— 只把状态记进缓存, 由 HDC1010_Poll()
   * 用 1 s 退避自愈重试, 帧里先带"无效哨兵值"。 */
  (void)HDC1010_Init();

  AD7767_DwtInit();

  /* 霍尔输入端自检: 只把 TIM7 抢占优先级降到 2 并清状态, **不启动采样** ——
   * 采样要等 'hall' 命令首次调用才开, 生产路径零侵入。
   * 必须放在 MX_TIM7_Init() 之后: 那里 CubeMX 会把优先级设成 1, 我们覆盖它。 */
  HALL_IO_Init();

  tcp_echoserver_init();          /* 先注册块回调, 再唤醒器件, 免得开局的点被丢掉 */

  /* 开机即唤醒三片 AD7767 (SYNC/PD 复位 + 等 tSETTLING, 约 15ms 阻塞)。
   * 产品要求上电就连续采集: 上游只要发 0x05 就有数据, 不需要先发 adc 命令。
   * ⚠ Sync 期间必须先关 DRDY 的 EXTI: 否则 ISR 会在"器件正在被 SYNC 复位"的
   *   半途插进来读 SPI, 实测会让 CH2/CH3 的 SPI 从此每次读都超时 (缺陷待定位)。
   *   adc 命令一直走的是"先 pause 再 InitAll"的顺序, 所以从未踩到。 */
  AD7767_DrdyIrqSetEnable(0U);
  AD7767_InitAll();
  AD7767_DrdyIrqSetEnable(1U);

  /* 三路读全部由各自器件的 DRDY 下降沿触发 (2026-12-03 定案):
   *   CH1 = PG10 -> EXTI10  ┐
   *   CH2 = PH12 -> EXTI12  ├ 三路同在一个 EXTI15_10 向量,
   *   CH3 = PA15 -> EXTI15  ┘ 抢占优先级 1, 同级不嵌套 -> 串行处理, 不会重入 SPI。
   * 引脚模式(IT_FALLING + PULLUP)与 SYSCFG 映射全部由 CubeMX 生成的 gpio.c 负责,
   * 这里不需要任何额外操作。 */
  /* USER CODE END 2 */

  /* Infinite loop */
  /* USER CODE BEGIN WHILE */
  while (1)
  {
    /* USER CODE END WHILE */

    /* USER CODE BEGIN 3 */
    MX_LWIP_Process();

    /* 温湿度: 纯软件时钟节流 (HAL_GetTick 的 1 ms SysTick), 内部每 40 ms 读一次
     * 4 字节 I2C (约 0.45 ms), 失败自动退避到 1 s。放在组帧之前, 保证本帧拿到
     * 的是最新的一份快照。绝不进 ISR, 也不占用任何硬件定时器。 */
    HDC1010_Poll();

    tcp_echoserver_spi_stream_poll();
    net_config_poll();
  }
  /* USER CODE END 3 */
}

/**
  * @brief System Clock Configuration
  * @retval None
  */
void SystemClock_Config(void)
{
  RCC_OscInitTypeDef RCC_OscInitStruct = {0};
  RCC_ClkInitTypeDef RCC_ClkInitStruct = {0};

  /** Configure the main internal regulator output voltage
  */
  __HAL_RCC_PWR_CLK_ENABLE();
  __HAL_PWR_VOLTAGESCALING_CONFIG(PWR_REGULATOR_VOLTAGE_SCALE1);

  /** Initializes the RCC Oscillators according to the specified parameters
  * in the RCC_OscInitTypeDef structure.
  */
  RCC_OscInitStruct.OscillatorType = RCC_OSCILLATORTYPE_HSE;
  RCC_OscInitStruct.HSEState = RCC_HSE_ON;
  RCC_OscInitStruct.PLL.PLLState = RCC_PLL_ON;
  RCC_OscInitStruct.PLL.PLLSource = RCC_PLLSOURCE_HSE;
  RCC_OscInitStruct.PLL.PLLM = 25;
  RCC_OscInitStruct.PLL.PLLN = 336;
  RCC_OscInitStruct.PLL.PLLP = RCC_PLLP_DIV2;
  RCC_OscInitStruct.PLL.PLLQ = 4;
  if (HAL_RCC_OscConfig(&RCC_OscInitStruct) != HAL_OK)
  {
    Error_Handler();
  }

  /** Initializes the CPU, AHB and APB buses clocks
  */
  RCC_ClkInitStruct.ClockType = RCC_CLOCKTYPE_HCLK|RCC_CLOCKTYPE_SYSCLK
                              |RCC_CLOCKTYPE_PCLK1|RCC_CLOCKTYPE_PCLK2;
  RCC_ClkInitStruct.SYSCLKSource = RCC_SYSCLKSOURCE_PLLCLK;
  RCC_ClkInitStruct.AHBCLKDivider = RCC_SYSCLK_DIV1;
  RCC_ClkInitStruct.APB1CLKDivider = RCC_HCLK_DIV4;
  RCC_ClkInitStruct.APB2CLKDivider = RCC_HCLK_DIV2;

  if (HAL_RCC_ClockConfig(&RCC_ClkInitStruct, FLASH_LATENCY_5) != HAL_OK)
  {
    Error_Handler();
  }
}

/* USER CODE BEGIN 4 */

/* USER CODE END 4 */

/**
  * @brief  Period elapsed callback in non blocking mode
  * @note   This function is called  when TIM4 interrupt took place, inside
  * HAL_TIM_IRQHandler(). It makes a direct call to HAL_IncTick() to increment
  * a global variable "uwTick" used as application time base.
  * @param  htim : TIM handle
  * @retval None
  */
void HAL_TIM_PeriodElapsedCallback(TIM_HandleTypeDef *htim)
{
  /* USER CODE BEGIN Callback 0 */

  /* USER CODE END Callback 0 */
  if (htim->Instance == TIM4)
  {
    HAL_IncTick();
  }
  /* USER CODE BEGIN Callback 1 */
  /* TIM7 的旧 200us 采集已被 W2 管道取代 (Step 7), 不再从这里取数;
   * 但 2026-11-02 起 TIM7 (5 kHz) 被霍尔输入端自检复用: 由 'hall' 命令
   * 惰性启动, 每次更新中断只做一次 GPIOF->IDR 位测试 + 计数 (约 1~2 µs)。
   * TIM7 抢占优先级在 HALL_IO_Init() 里降到 2, 不会拖慢优先级 1 的 DRDY 中断。 */
  if (htim->Instance == TIM7)
  {
    HALL_IO_TickIsr();
  }
  /* USER CODE END Callback 1 */
}

/**
  * @brief  This function is executed in case of error occurrence.
  * @retval None
  */
void Error_Handler(void)
{
  /* USER CODE BEGIN Error_Handler_Debug */
  /* User can add his own implementation to report the HAL error return state */
  __disable_irq();
  while (1)
  {
  }
  /* USER CODE END Error_Handler_Debug */
}
#ifdef USE_FULL_ASSERT
/**
  * @brief  Reports the name of the source file and the source line number
  *         where the assert_param error has occurred.
  * @param  file: pointer to the source file name
  * @param  line: assert_param error line source number
  * @retval None
  */
void assert_failed(uint8_t *file, uint32_t line)
{
  /* USER CODE BEGIN 6 */
  /* User can add his own implementation to report the file name and line number,
     ex: printf("Wrong parameters value: file %s on line %d\r\n", file, line) */
  /* USER CODE END 6 */
}
#endif /* USE_FULL_ASSERT */
