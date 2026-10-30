#include "main.h"
#include "ad7767.h"
#include "spi.h"
#include "stm32f407xx.h"
#include <stdint.h>
#include <string.h>

/* ============================================================================
 *  AD7767 三通道驱动  (W1.2 ~ W1.6, "上午可演示"版本)
 *
 *  本版本取舍:
 *    - 读取用 HAL_SPI_TransmitReceive() 阻塞式: 只在主循环 / TCP 命令路径
 *      调用, 不进 ISR, 因此阻塞可接受。
 *    - 正式版 (W1.5) 将替换为 "寄存器直驱 + DWT 超时", 函数接口不变,
 *      上层调用代码无需改动。
 *    - AD7767_Sync() 内的 HAL_Delay() 属阻塞操作, 严禁在 ISR 中调用。
 * ========================================================================== */
#define AD7767_SPI_WAIT_CYC  1000u   /* 168MHz -> 约 6us；正常一个字节只需 ~128 拍 */
static const AD7767_Device_t s_dev[AD7767_CH_COUNT] =
{
    [AD7767_CH1] = { &hspi1, GPIOB, SPI1_NSS_Pin, GPIOG, DRDY_AD7767_1_Pin, GPIOB, SYNC_PD_AD7767_1_Pin },
    [AD7767_CH2] = { &hspi2, GPIOD, SPI2_NSS_Pin, GPIOH, DRDY_AD7767_2_Pin, GPIOD, SYNC_PD_AD7767_2_Pin },
    [AD7767_CH3] = { &hspi3, GPIOD, SPI3_NSS_Pin, GPIOE, DRDY_AD7767_3_Pin, GPIOD, SYNC_PD_AD7767_3_Pin },
};

/* 编译期校验: 实例表项数必须与通道数一致 (漏写元素会被零初始化成 NULL, 静默出错) */
_Static_assert(sizeof(s_dev) / sizeof(s_dev[0]) == AD7767_CH_COUNT,
               "s_dev[] size must match AD7767_CH_COUNT");

/* DRDY_AD7767_1/2/3_Pin 是"分发键": 任意两个宏相同就永远只命中一路,
 * 编译期直接拦住 (运行期表现为"某一路计数恒 0", 很难往这里想)。
 * 2026-10-21 起三路分别是 15(PG15) / 12(PH12) / 8(PE8), 必须两两不同。 */
_Static_assert(DRDY_AD7767_2_Pin != DRDY_AD7767_3_Pin,
               "DRDY pin masks must differ: AD7767_OnDrdyPin dispatches on them");
_Static_assert(DRDY_AD7767_1_Pin != DRDY_AD7767_3_Pin,
               "CH1(PG15) 与 CH3(PE8) 的引脚掩码必须不同");
_Static_assert(DRDY_AD7767_1_Pin != DRDY_AD7767_2_Pin,
               "CH1(PG15) 与 CH2(PH12) 的引脚掩码必须不同");


/* -------------------------------------------------------------------------- */
/*  W2 运行时状态                                                              */
/* -------------------------------------------------------------------------- */
/* 单写者原则: s_ch[] 只由中断路径(EXTI15_10 / EXTI9_5, 回退模式下是 TIM6)写,
 * 命令路径只读。两个 EXTI 向量的抢占优先级同为 1 -> 互相不能嵌套 -> 自增不会丢更新,
 * 所以这里不需要任何临界区。Step 5 起 acc/cnt/block 也在同一路径更新。 */
static AD7767_Ch_t s_ch[AD7767_CH_COUNT];

/* 器件是否已经"醒过来"(SYNC/PD 已拉高, 开始 32kSPS 转换)。
 * 为什么需要它: TIM7 负责 CH1 的读触发, 它从开机就一直在走, 而上电时器件处于
 * 掉电状态、DRDY 电平没有意义。若不加门控, 每个 tick 都会去打一次 SPI,
 * 在器件没醒时白烧 CPU (32k x 数微秒), 还会把 skip 计数污染成"掉电期间的空转",
 * 让 skip% 失去"DRDY 占空比实测"的含义。 */
static volatile uint8_t s_armed;

/* ---- 三路 DRDY 同步性诊断的状态 (见 ad7767.h 顶部说明) ----
 * s_sync 只由 PH12 的 EXTI 回调写、命令路径只读 -> 单写者, 不需要临界区。 */
static AD7767_SyncDiag_t  s_sync;
static volatile uint8_t   s_sync_running;
/* CH3 的 DRDY 硬件实际仍在 PA15 (PE8 未飞线), 所以这里不能复用
 * DRDY_AD7767_3_* 宏(那是 PE8)。飞线后调 AD7767_SyncSetCh3Pin() 即可。 */
static GPIO_TypeDef      *s_sync_ch3_port = GPIOA;
static uint16_t           s_sync_ch3_pin  = GPIO_PIN_15;

static void sync_sample_isr(void);

/* ---- 方案 C: CH3 由 CH1 的中断顺带读 (见 ad7767.h 的 AD7767_CH3_SHARED_TRIGGER) ----
 * s_drdy_ovr_* 把"DRDY 电平检查"改指到另一个引脚:
 * CH3 的硬件 DRDY 在 PA15, 而 s_dev[CH3] 里登记的是 PE8(LED 脚)。 */
static GPIO_TypeDef      *s_drdy_ovr_port[AD7767_CH_COUNT];
static uint16_t           s_drdy_ovr_pin[AD7767_CH_COUNT];
static uint8_t            s_ch3_shared;      /* 1 = CH3 已并入 CH1 的触发 */

const volatile AD7767_Ch_t *AD7767_GetCh(uint8_t ch)
{
    if (ch >= AD7767_CH_COUNT)
    {
        return NULL;   /* 调用者必须判空: 越界读比"读到脏数据"更难查 */
    }

    return &s_ch[ch];
}

/* 应用注册的"块到达"回调 (帧缓冲在应用侧, 驱动不碰它的内存) */
static AD7767_BlockSink_t s_block_sink;

void AD7767_SetBlockSink(AD7767_BlockSink_t sink)
{
    s_block_sink = sink;   /* 只在初始化阶段调用一次, 不做并发保护 */
}

void AD7767_ResetStats(void)
{
    uint8_t ch;

    for (ch = 0; ch < AD7767_CH_COUNT; ch++)
    {
        volatile AD7767_Ch_t *p = &s_ch[ch];

        /* 只清"统计"字段。acc/cnt/trig_cnt 属于正在累加的块, 清掉会让
         * 本块的平均值变成"少数几个样本的平均", 造出看不出异常的假点。 */
        p->ok          = 0U;
        p->late        = 0U;
        p->err_ready   = 0U;
        p->err_timeout = 0U;
        p->blk_drop    = 0U;
        p->trig_total  = 0U;
        p->skip        = 0U;
        p->blk_dur_cyc = 0U;
        p->blk_dur_min = 0U;
        p->blk_dur_max = 0U;
        p->err_outlier = 0U;
        p->hold_cnt    = 0U;        /* blk_ref/blk_cand 保留: 是"信号当前电平"的估计, 与统计无关 */
        p->cand_cnt    = 0U;
    }
}


/* -------------------------------------------------------------------------- */
/*  断电 / 同步                                                                */
/* -------------------------------------------------------------------------- */

void AD7767_PowerDownAll(void)
{
    uint8_t ch;

    for (ch = 0; ch < AD7767_CH_COUNT; ch++)
    {
        HAL_GPIO_WritePin(s_dev[ch].sync_port, s_dev[ch].sync_pin, GPIO_PIN_RESET);
    }

    /* 器件重新掉电 -> 关闭 CH1 的读触发门控 (见 s_armed 的说明) */
    s_armed = 0U;
}

void AD7767_Sync(uint8_t ch)
{
    const AD7767_Device_t *dev;

    if (ch >= AD7767_CH_COUNT)
    {
        return;
    }

    dev = &s_dev[ch];

    /* 手册 Figure 5: 负脉冲复位 -> 拉高退出掉电 -> 等滤波器建立 */
    HAL_GPIO_WritePin(dev->sync_port, dev->sync_pin, GPIO_PIN_RESET);
    /* 低电平只需被一个 MCLK 上升沿采到(周期约 1us), 1ms 余量极大 */
    HAL_Delay(1);
    HAL_GPIO_WritePin(dev->sync_port, dev->sync_pin, GPIO_PIN_SET);
    /* tSETTLING 从 SYNC/PD 上升沿之后起算: 74/ODR = 2.31ms @32kSPS, 取 4ms 留余量 */
    HAL_Delay(4);
}

void AD7767_InitAll(void)
{
    uint8_t ch;

    /* 寄存器直驱读要求 SPE=1, 而 HAL_SPI_Init() 结尾是关掉它的 -> 这里显式打开,
     * 免得第一次 ISR 读落在"还没被任何 HAL 收发碰过"的 SPI 上 (见 ReadRaw24Isr 注释) */
    for (ch = 0; ch < AD7767_CH_COUNT; ch++)
    {
        s_dev[ch].spi->Instance->CR1 |= SPI_CR1_SPE;
    }

    AD7767_PowerDownAll();                      /* 先按住三片, 上电静默 */
    for (ch = 0; ch < AD7767_CH_COUNT; ch++)
    {
        AD7767_Sync(ch);                        /* 逐片复位 + 等待建立 */
    }

    /* 三片都退出掉电并已等够 tSETTLING, 从现在起 DRDY 才有意义 */
    s_armed = 1U;

#if AD7767_SINGLE_TRIGGER_3CH
    /* ---- 方案 B: 单触发读三路 (2026-10-26) ----
     * ① CH3 的 DRDY 实际在 PA15(line15 已归 PG15), 电平门控必须覆盖过去,
     *    否则读 CH3 会去查 PE8(LED 脚) -> 永远 NOT_READY;
     * ② EXTI 只留 CH2(line12): 关掉 line15(PG15) 与 line8(PE8)。
     *    不关的话 PG15 仍会每秒打 32k 次中断, 同一路数据被读两遍
     *    (AD7767 一个窗口只能读一次, 第二次返回 0x000000);
     * ③ s_ch3_shared 必须为 0: 方案 C 那个"CH1 顺带读 CH3"的补丁在 B 模式下会造成重复读。
     * 必须放在 s_armed=1 之后: 之前三片掉电, DRDY 电平没有意义。 */
    AD7767_SyncInit();                                   /* PA15 配成输入上拉 */
    AD7767_SetDrdyPin(AD7767_CH3, GPIOA, GPIO_PIN_15);    /* 电平检查指向真实引脚 */
    EXTI->IMR &= ~((uint32_t)DRDY_AD7767_1_Pin | (uint32_t)DRDY_AD7767_3_Pin);
    EXTI->PR   = (uint32_t)(DRDY_AD7767_1_Pin | DRDY_AD7767_2_Pin | DRDY_AD7767_3_Pin);
    s_ch3_shared = 0U;
#elif AD7767_CH3_SHARED_TRIGGER
    /* 方案 C: CH3 的 DRDY 实际在 PA15, 而 line15 已归 PG15, 它自己的 EXTI 用不了。
     * 做两件事:
     *   ① 把 CH3 的 DRDY 电平检查改到 PA15 —— 否则两处门控都在查 PE8(LED 脚),
     *      读 CH3 会一直返回 NOT_READY;
     *   ② 关掉 CH3 的 EXTI(line8): PE8 无信号, 留着只会被 LED 噪声误触发。
     * 必须放在 s_armed=1 之后: 之前三片掉电, DRDY 电平没有意义。 */
    AD7767_SyncInit();                                   /* PA15 配成输入上拉 */
    AD7767_SetDrdyPin(AD7767_CH3, GPIOA, GPIO_PIN_15);    /* 电平检查指向真实引脚 */
    EXTI->IMR &= ~(uint32_t)DRDY_AD7767_3_Pin;            /* 关掉 line8 */
    s_ch3_shared = 1U;
#endif
}

/**
 * @brief 现场救急: 不重启整机, 重新走一遍完整初始化
 * @note  用于器件被掉电毛刺/外部干扰打乱状态、DRDY 不再翻转的情况(2026-10-29 遇到:
 *        断电重启后三路 DRDY 恒高、adc 三路 miss=8/8/8)。
 *        流程复用 InitAll: 先按住三片 -> 逐片 SYNC -> 等 tSETTLING -> 重新挂 EXTI。
 *        必须先摘中断: 半初始化状态下进 ISR 会读到脏码并污染 1 ms 块。
 */
void AD7767_Reinit(void)
{
    AD7767_DrdyIrqSetEnable(0u);
    AD7767_InitAll();
    AD7767_DrdyIrqSetEnable(1u);
}

/**
 * @brief 裸 SPI 读一个寄存器, **完全不看 DRDY**
 * @note  诊断用: 用来把"器件没活(没电/没接)"和"器件活着但 DRDY/MCLK 有问题"分开。
 *        AD7767 的 SPI 由 MCU 的 SCLK 驱动, 只要芯片有电就能读回状态寄存器,
 *        与它是否在转换(有没有 MCLK)无关。
 * @return bit31..24 = HAL 返回值, bit23..16 = SPI->SR, bit15..8 = 读回的字节,
 *         bit7..0 = 该通道 DRDY 引脚当前电平(1=高/空闲)
 */
uint32_t AD7767_ProbeSpi(uint8_t ch, uint8_t addr, uint8_t *out)
{
    const AD7767_Device_t *dev;
    uint8_t tx[2];
    uint8_t rx[2];
    HAL_StatusTypeDef st;
    uint32_t sr;

    if ((ch >= AD7767_CH_COUNT) || (s_dev[ch].spi == NULL))
        return 0xFFFFFFFFu;

    dev = &s_dev[ch];
    tx[0] = addr;
    tx[1] = 0x00u;
    rx[0] = 0x00u;
    rx[1] = 0x00u;

    HAL_GPIO_WritePin(dev->cs_port, dev->cs_pin, GPIO_PIN_RESET);
    st = HAL_SPI_TransmitReceive(dev->spi, tx, rx, 2u, 5u);
    HAL_GPIO_WritePin(dev->cs_port, dev->cs_pin, GPIO_PIN_SET);

    sr = (uint32_t)dev->spi->Instance->SR;

    if (out != NULL)
        *out = rx[1];

    return ((uint32_t)st << 24) | ((sr & 0xFFu) << 16) |
           ((uint32_t)rx[1] << 8) |
           ((AD7767_DrdyIsLow(ch) != 0u) ? 0u : 1u);
}


/* -------------------------------------------------------------------------- */
/*  读取                                                                       */
/* -------------------------------------------------------------------------- */

uint8_t AD7767_DrdyIsLow(uint8_t ch)
{
    if (ch >= AD7767_CH_COUNT)
    {
        return 0U;
    }

    /* 1 = DRDY 为低 = 数据已就绪; 0 = 未就绪 -> 上层跳过本次。
     * 有覆盖时查覆盖引脚: 共享触发模式下 CH3 必须查 PA15 而不是 PE8。 */
    if (s_drdy_ovr_port[ch] != NULL)
    {
        return ((s_drdy_ovr_port[ch]->IDR & s_drdy_ovr_pin[ch]) != 0U) ? 0U : 1U;
    }

    return (HAL_GPIO_ReadPin(s_dev[ch].drdy_port, s_dev[ch].drdy_pin) == GPIO_PIN_RESET) ? 1U : 0U;
}

static uint8_t drdy_is_low_fast(uint8_t ch)
{
    const AD7767_Device_t *dev;

    if (ch >= AD7767_CH_COUNT)
    {
        return 0U;
    }

    if (s_drdy_ovr_port[ch] != NULL)
    {
        return ((s_drdy_ovr_port[ch]->IDR & s_drdy_ovr_pin[ch]) != 0U) ? 0U : 1U;
    }

    dev = &s_dev[ch];
    /* 直读 IDR，比 HAL_GPIO_ReadPin 快，ISR 里用 */
    return ((dev->drdy_port->IDR & dev->drdy_pin) != 0U) ? 0U : 1U;
}

void AD7767_SetDrdyPin(uint8_t ch, GPIO_TypeDef *port, uint16_t pin)
{
    if (ch >= AD7767_CH_COUNT)
    {
        return;
    }

    s_drdy_ovr_port[ch] = port;
    s_drdy_ovr_pin[ch]  = pin;
}

static void cs_write(uint8_t ch, uint8_t low)
{
    if (low) { s_dev[ch].cs_port->BSRR = (uint32_t)s_dev[ch].cs_pin << 16U; } /* 写高 16 位 = 复位 */
    else     { s_dev[ch].cs_port->BSRR = (uint32_t)s_dev[ch].cs_pin;       } /* 写低 16 位 = 置位 */
}

AD7767_Status_t AD7767_ReadRaw24(uint8_t ch, uint32_t *raw)
{
    const AD7767_Device_t *dev;
    HAL_StatusTypeDef st;
    uint8_t tx[3] = { 0, 0, 0 };
    uint8_t rx[3] = { 0, 0, 0 };

    if (raw == NULL || ch >= AD7767_CH_COUNT)
    {
        return AD7767_ERR_PARAM;
    }

    dev = &s_dev[ch];

    /* "宁少不错" (D-05): DRDY 未就绪直接跳过, 不自旋等待。
     * 需要"等到下一个数据点"的调用者, 自行在外部轮询 AD7767_DrdyIsLow()。 */
    if (AD7767_DrdyIsLow(ch) == 0U)
    {
        return AD7767_ERR_NOT_READY;
    }

    /* CS 拉低(MSB 即刻出现在 SDO) -> 时钟 24bit, MSB first -> CS 拉高 */
    HAL_GPIO_WritePin(dev->cs_port, dev->cs_pin, GPIO_PIN_RESET);

    /* AD7767 的 SDI 仅用于菊花链, 单读模式下发送内容无关, 填 0 即可 */
    st = HAL_SPI_TransmitReceive(dev->spi, tx, rx, 3, 10);

    HAL_GPIO_WritePin(dev->cs_port, dev->cs_pin, GPIO_PIN_SET);

    if (st != HAL_OK)
    {
        return AD7767_ERR_TIMEOUT;
    }

    *raw = ((uint32_t)rx[0] << 16) | ((uint32_t)rx[1] << 8) | (uint32_t)rx[2];

    return AD7767_OK;
}

AD7767_Status_t AD7767_ReadRaw24Isr(uint8_t ch, uint32_t *raw)
{
    const AD7767_Device_t *dev;
    SPI_TypeDef *spi;
    uint32_t t0;
    uint8_t  rx[3];

    if (raw == NULL || ch >= AD7767_CH_COUNT)
    {
        return AD7767_ERR_PARAM;
    }

    if (drdy_is_low_fast(ch) == 0U)
    {
        return AD7767_ERR_NOT_READY;
    }

    dev = &s_dev[ch];
    spi = dev->spi->Instance;

    /* SPE 必须为 1 才会产生 SCLK。CubeMX 生成的 HAL_SPI_Init() 结尾是把 SPE 关掉的,
     * 只有 HAL 的收发函数会临时打开 —— 纯寄存器直驱的读必须自己保证这一点。
     * 2026-10-19 教训: 开机自动唤醒后, CH2/CH3 在第一次 HAL 收发之前就被 ISR 读,
     * SPE=0 -> 写 DR 后 TXE 永不复位 -> 此后每次读都超时 (表现为 to=100%、ok=0),
     * 而 CH1 因为之前跑过 adc(HAL 读) 打开了 SPI1 的 SPE 所以正常。 */
    if ((spi->CR1 & SPI_CR1_SPE) == 0U)
    {
        spi->CR1 |= SPI_CR1_SPE;
    }

    /* 顺手清掉可能残留的接收字节(上一次异常/OVR), 别让它冒充本次的第 1 字节 */
    if ((spi->SR & SPI_SR_RXNE) != 0U)
    {
        (void)*(__IO uint8_t *)&spi->DR;
    }

    cs_write(ch, 1U); //CS拉低，告诉仪器我开始记录了

    /* 每字节两个等待(先 TXE 再 RXNE)。两处优化 (Step 9):
     *  1) 直接读 DWT->CYCCNT 而不是调 AD7767_NowCycles(): 省一次函数调用;
     *  2) 超时检查每 8 次迭代才做一次 —— 正常一个字节约 170 拍就过了,
     *     每次都读 DWT 相当于给轮询循环加固定开销。 */
    for (uint8_t i = 0U; i < 3U; i++)
    {
        uint32_t guard = 0U;

        t0 = DWT->CYCCNT;
        while ((spi->SR & SPI_SR_TXE) == 0U)
        {
            if (((++guard) & 0x07U) == 0U)
            {
                if ((uint32_t)(DWT->CYCCNT - t0) > AD7767_SPI_WAIT_CYC) { goto fail; }
            }
        }

        *(__IO uint8_t *)&spi->DR = 0x00U;               /* 字节写：先等 TXE 再写 */

        guard = 0U;
        t0 = DWT->CYCCNT;
        while ((spi->SR & SPI_SR_RXNE) == 0U)
        {
            if (((++guard) & 0x07U) == 0U)
            {
                if ((uint32_t)(DWT->CYCCNT - t0) > AD7767_SPI_WAIT_CYC) { goto fail; }
            }
        }

         rx[i] = *(__IO uint8_t *)&spi->DR;               /* 字节读：写完之后再等 RXNE */
    }

    cs_write(ch, 0U);                                   /* CS HIGH */

    /* 读后窗口检查 (说明文档 §2.2 的 DANGER 区):
     * 若此时 DRDY 已变高, 说明这 24bit 跨过了输出寄存器更新点,
     * 拿到的是"半新半旧"的混合码 -> 作废 (D-05 宁少不错)。 */
    if (drdy_is_low_fast(ch) == 0U)
    {
        goto late;
    }

    *raw = ((uint32_t)rx[0] << 16) | ((uint32_t)rx[1] << 8) | (uint32_t)rx[2];
    return AD7767_OK;

late:
    return AD7767_ERR_LATE;      /* CS 已在上面拉高 */

fail:
    cs_write(ch, 0U);            /* 失败路径也必须释放 CS，否则器件被永久选中 */
    return AD7767_ERR_TIMEOUT;
}


/* -------------------------------------------------------------------------- */
/*  DRDY 触发 + 口径③ 块累加 (W2.1 / W2.2)                                     */
/* -------------------------------------------------------------------------- */

/* 累加器上界: 一个块最多 32 次成功读, 每次 |码值| <= 2^23,
 * 故 |acc| <= 32 x 2^23 = 2.68e8 < 2^31-1, 用 int32_t 累加是安全的。
 * 将来若把 AD7767_BLK_TRIG 调大, 这条断言会先拦住 (否则静默溢出, 平均值跑飞)。 */
_Static_assert((AD7767_BLK_TRIG * 8388608u) <= 0x7FFFFFFFu,
               "acc overflow: AD7767_BLK_TRIG * 2^23 must fit in int32");

/**
 * @brief 触发事件记账 + 满 32 次收块 (不读数据)
 * @param ch       0..2
 * @param trig_cyc 本次触发瞬间的 DWT 拍数
 * @note  口径③: 1ms 块由 32 个**触发事件**划定。CH1 的每个 TIM6 tick 都是
 *        一次触发事件 —— 即使它落在 DRDY 高电平(t5)里没能读成功, 也必须记账。
 *        否则 32 次要等 32.6 个 tick(≈1.02ms), 80 点变成 81.5ms,
 *        帧间隔实测 82.35ms、帧率掉到 12.14fps (目标 80.000~80.031ms / 12.5fps)。
 */
static void account_trigger(uint8_t ch, uint32_t trig_cyc)
{
    AD7767_Ch_t *st_ch = &s_ch[ch];

    st_ch->trig_total++;
    st_ch->trig_cnt++;
    if (st_ch->trig_cnt < AD7767_BLK_TRIG)
    {
        return;
    }

    /* ---------------- 一个 1ms 块结束: 剔极值 + 离群门 + 记录时长 ---------------- */
    if (st_ch->cnt > 0U)
    {
        int32_t  sum = st_ch->acc;
        uint16_t n   = st_ch->cnt;
        int32_t  blk;

        /* ① 块内剔极值: 丢掉最大/最小各一个再平均。
         *    单点坏值(错位读/SPI 毛刺)最多只影响 1/31 -> 直接消失;
         *    噪声代价约 +0.4dB, 可接受。样本太少(剔完没剩几个)时不剔。 */
        if (n >= AD7767_TRIM_MIN_CNT)
        {
            sum -= (st_ch->smin + st_ch->smax);
            n    = (uint16_t)(n - 2U);
        }
        blk = sum / (int32_t)n;

        /* ② 跨块离群门（"新电平需连续确认" + 自适应门限）。
         *    真正的保护是"持续时间": 坏值台阶只持续 6~66 块, 真跳变是永久的。
         *    幅度判据只负责定标 —— 阈值随本通道实测的 |Δ| 自动放大/收紧, 避免
         *    "换了个输入源就把数据按成台阶"(2026-10-21 实测踩过: 固定 20k 时
         *    70% 的帧整帧不动)。被否决时沿用 blk_ref: 保住帧率与时间轴, 并计
         *    err_outlier; 每个被接受的块把 |Δ| 喂进 EMA, 作为下次定标的依据。 */
        {
            int32_t dref  = blk - st_ch->blk_ref;
            int32_t adref = (dref >= 0) ? dref : -dref;
            int32_t thr   = (int32_t)(st_ch->ema_step * (uint32_t)AD7767_OUTLIER_GAIN);
            int32_t dcand;

            if (thr < (int32_t)AD7767_OUTLIER_LSB_BASE)
            {
                thr = (int32_t)AD7767_OUTLIER_LSB_BASE;
            }
            if (thr > (int32_t)AD7767_OUTLIER_LSB_MAX)
            {
                thr = (int32_t)AD7767_OUTLIER_LSB_MAX;
            }
            if (st_ch->ema_cnt < AD7767_OUTLIER_WARMUP)
            {
                /* 预热: 先按最宽松(但仍挡住 >MAX 的伪影)的门限学习噪声水平 */
                thr = (int32_t)AD7767_OUTLIER_LSB_MAX;
            }

            if (st_ch->blk_ref_valid == 0U)
            {
                st_ch->blk_ref       = blk;
                st_ch->blk_cand      = blk;
                st_ch->cand_cnt      = 0U;
                st_ch->hold_cnt      = 0U;
                st_ch->blk_ref_valid = 1U;
            }
            else if (adref <= thr)
            {
                /* 正常: 直接跟随, 同时把本次 |Δ| 喂进 EMA (阈值自学习的数据源)。
                 * 用"比较再加减"避免对负数做右移(实现定义)。 */
                if (adref > (int32_t)st_ch->ema_step)
                {
                    st_ch->ema_step += (uint32_t)((adref - (int32_t)st_ch->ema_step) >> 3);
                }
                else if (adref < (int32_t)st_ch->ema_step)
                {
                    st_ch->ema_step -= (uint32_t)(((int32_t)st_ch->ema_step - adref) >> 3);
                }
                if (st_ch->ema_cnt < AD7767_OUTLIER_WARMUP)
                {
                    st_ch->ema_cnt++;
                }

                st_ch->blk_ref  = blk;
                st_ch->blk_cand = blk;
                st_ch->cand_cnt = 0U;
                st_ch->hold_cnt = 0U;
            }
            else
            {
                dcand = blk - st_ch->blk_cand;

                if ((dcand <= AD7767_OUTLIER_AGREE) && (dcand >= -AD7767_OUTLIER_AGREE))
                {
                    if (st_ch->cand_cnt < 0xFFFFU) { st_ch->cand_cnt++; }
                }
                else
                {
                    st_ch->blk_cand = blk;
                    st_ch->cand_cnt = 1U;
                }

                if ((st_ch->cand_cnt >= AD7767_OUTLIER_CONFIRM) ||
                    (st_ch->hold_cnt >= AD7767_HOLD_FORCE))
                {
                    /* 新电平连续确认(100ms) / 兜底超时(4s) -> 认作真跳变 */
                    st_ch->blk_ref  = blk;
                    st_ch->blk_cand = blk;
                    st_ch->cand_cnt = 0U;
                    st_ch->hold_cnt = 0U;
                }
                else
                {
                    st_ch->err_outlier++;
                    if (st_ch->hold_cnt < 0xFFFFU) { st_ch->hold_cnt++; }
                    blk = st_ch->blk_ref;       /* 沿用当前电平 */
                }
            }
        }

        st_ch->block     = blk;
        st_ch->block_rdy = 1U;

        /* 交给应用写进帧缓冲。空块不投递 —— 宁可少一个点让上层发现"没涨",
         * 也不投一个假值进来。 */
        if (s_block_sink != NULL)
        {
            s_block_sink(ch, st_ch->block);
        }
    }
    else
    {
        /* 整块一个都没读到 -> 本块作废。不沿用上一块: 那会造出假数据点,
         * 比直接丢一块更危险 (下游无法察觉)。 */
        st_ch->blk_drop++;
    }

    /* 块时长必须量"块边界 → 块边界": 那是 32 个采样周期 = 1.000ms。
     * 若量"块内首沿 → 块内末沿", 只有 31 个周期(969us), 会被误判成丢沿。 */
    {
        uint32_t now = trig_cyc;

        if (st_ch->blk_start_cyc == 0U)
        {
            st_ch->blk_start_cyc = now;      /* 首块只打时间戳, 不出时长 */
        }
        else
        {
            uint32_t dur = now - st_ch->blk_start_cyc;   /* 无符号差, 防 25.6s 回绕 */

            st_ch->blk_start_cyc = now;
            st_ch->blk_dur_cyc   = dur;

            if (st_ch->blk_dur_max == 0U)    /* 用 0 当"尚未采样"哨兵, 免得初值 0 污染 min */
            {
                st_ch->blk_dur_min = dur;
                st_ch->blk_dur_max = dur;
            }
            else
            {
                if (dur < st_ch->blk_dur_min) { st_ch->blk_dur_min = dur; }
                if (dur > st_ch->blk_dur_max) { st_ch->blk_dur_max = dur; }
            }
        }
    }

    st_ch->acc      = 0;
    st_ch->cnt      = 0U;
    st_ch->trig_cnt = 0U;
}

/**
 * @brief 处理一个 DRDY 事件: 读一次 → 累加 → 记账
 * @param ch 0..2
 * @note  只在中断上下文调用 (EXTI15_10 / TIM6), 所以是 static、不进头文件。
 *        "先读后记账"的顺序不可换: 可读窗口只有约 30.76us。
 */
static void handle_trigger(uint8_t ch)
{
    AD7767_Ch_t    *st_ch;
    AD7767_Status_t st;
    uint32_t        raw = 0U;
    uint32_t        trig_cyc;

    if (ch >= AD7767_CH_COUNT)
    {
        return;
    }

    st_ch = &s_ch[ch];

    /* 在"读"之前取时间戳: 块边界是"触发瞬间", 必须与本次读花了 4us 还是 0.4us 无关。
     * 若放在读完之后取, 读耗时抖动会直接渗进 blk_dur (CH1 曾因此出现 -2% 的假波动,
     * 而"丢沿"的判据是 +3%, 两者太容易混淆)。 */
    trig_cyc = AD7767_NowCycles();

    st = AD7767_ReadRaw24Isr(ch, &raw);
    switch (st)
    {
        case AD7767_OK:
            /* 必须先符号扩展再累加: 直接累加 24bit 原码会把负值当成接近
             * 2^24 的大正数, 平均值彻底跑飞, 而且结果"看起来像正常码"。 */
            {
                int32_t x = AD7767_Sign24(raw);

                st_ch->acc += x;

                /* 同时记下本块的最小/最大, 供"剔极值"用 (两次比较, 开销可忽略) */
                if (st_ch->cnt == 0U)
                {
                    st_ch->smin = x;
                    st_ch->smax = x;
                }
                else
                {
                    if (x < st_ch->smin) { st_ch->smin = x; }
                    if (x > st_ch->smax) { st_ch->smax = x; }
                }
            }
            st_ch->cnt++;
            st_ch->ok++;
            break;

        case AD7767_ERR_NOT_READY:
            st_ch->err_ready++;     /* 进来时已不在窗口: ISR 被更高优先级拖太久 */
            break;

        case AD7767_ERR_LATE:
            st_ch->late++;          /* 读途中窗口关了 -> 半新半旧的混合码, 作废 */
            break;

        default:
            st_ch->err_timeout++;   /* SPI 等 TXE/RXNE 超时 */
            break;
    }

    /* 记账与"是否读成功"无关, 统一交给 account_trigger (它同时负责收块)。
     * 注意 trig_cyc 用的是"读之前"的时间戳, 见上面的说明。 */
    account_trigger(ch, trig_cyc);
}

void AD7767_OnDrdyPin(uint16_t gpio_pin)
{
#if AD7767_SINGLE_TRIGGER_3CH
    /* ---- 方案 B: 单触发读三路 (2026-10-26) ----
     * 只有 CH2/PH12 这一条 EXTI 在工作(InitAll 里已把 line15/line8 屏蔽),
     * 一次中断里串行读三路。三路 DRDY 已由硬件单源时钟锁死(实测 LL=100%,
     * drift=0.00%/67s), 所以"一次边沿代表三路都就绪"是成立的。
     *
     * 顺序 CH2 -> CH1 -> CH3:
     *   CH2 是本次触发的源, 它的可读窗口最新鲜, 先读;
     *   CH1/CH3 与它锁相, 再花 2×5.4us 仍在 30.76us 窗口内。
     * 每路内部照旧做 DRDY 电平门控与 late 检查(handle_trigger -> ReadRaw24Isr),
     * 所以哪怕将来时钟重新出现漂移, 也只会体现为 ready/late 计数, 不会读出脏码。 */
    if (gpio_pin == DRDY_AD7767_2_Pin)
    {
        handle_trigger(AD7767_CH2);
        handle_trigger(AD7767_CH1);
        handle_trigger(AD7767_CH3);
    }
#else
    /* 引脚掩码 -> 通道 (2026-10-21 起的拓扑):
     *   CH1 = PG15/pin15 ┐ 同在 EXTI15_10 向量, 串行处理
     *   CH2 = PH12/pin12 ┘
     *   CH3 = PE8 /pin8   在 EXTI9_5 向量, 与上面同级 -> 不嵌套
     * 三个掩码必须两两不同(编译期断言保证), 否则会有一路永远命中不到。 */
    if (gpio_pin == DRDY_AD7767_2_Pin)
    {
        handle_trigger(AD7767_CH2);
    }
    else if (gpio_pin == DRDY_AD7767_1_Pin)
    {
        handle_trigger(AD7767_CH1);

#if AD7767_CH3_SHARED_TRIGGER
        /* 三路时钟同源 -> CH3 的 DRDY 与 CH1 同时到达(实测 LL=100%, skew p99=0),
         * 所以顺带把 CH3 也读走: 它不需要自己的 EXTI, 也就不需要 PE8 飞线。
         * 顺序不能反: CH1 的边沿是本次中断的起点, 先读它。 */
        if (s_ch3_shared != 0U)
        {
            handle_trigger(AD7767_CH3);
        }
#endif
    }
    else if (gpio_pin == DRDY_AD7767_3_Pin)
    {
        /* 共享触发模式下 CH3 已经由 CH1 的中断读走, 这里必须跳过:
         * 同一个 DRDY 窗口读两次, 第二次必返回 0x000000。 */
        if (s_ch3_shared == 0U)
        {
            handle_trigger(AD7767_CH3);
        }
    }
#endif /* AD7767_SINGLE_TRIGGER_3CH */
}

void AD7767_Ch1TickIsr(void)
{
    /* 【回退路径专用】 AD7767_CH1_USE_EXTI=1 时不会有人调用本函数:
     * TIM6 不启动, 而且 Ch1TickStart() 还会主动把它关掉。
     * 下一句只在回退模式(AD7767_CH1_USE_EXTI=0)下有意义。 */
    /* 由 TIM6_DAC_IRQHandler() 调用 (31.25us 一次) */
    /* CH1 的 PG15 没有对应的 EXTI 通道(F407 只有 EXTI0~15, line15 已被 PA15 占),
     * 所以只能让 TIM6 每 31.25us 来"敲一次门"。但定时器和器件各用自己的时钟,
     * 名义都是 32kSPS、实际会缓慢漂移, 于是 tick 偶尔正好落在 DRDY 高电平的
     * t5 = 492ns(输出寄存器更新中, 禁止读)里。
     * 这时必须跳过: 用 PG15 电平当门控, 记一次 skip 而不是去读。
     * 理论 skip 占比 = t5 / T = 0.492us / 31.25us ≈ 1.57%,
     * 所以 skip 计数本身就是"DRDY 占空比"的固件侧实测。 */
    if (s_armed == 0U)
    {
        return;     /* 器件还在掉电(未执行过 AD7767_InitAll), DRDY 无意义, 不读也不计数 */
    }

    if (drdy_is_low_fast(AD7767_CH1) == 0U)
    {
        /* 落在 DRDY 高电平(t5)里: 本次不能读, 但它**仍然是一次触发事件**,
         * 必须记账, 否则 1ms 块会被拉长到 32.6 个 tick (见 account_trigger 注释)。 */
        s_ch[AD7767_CH1].skip++;
        account_trigger(AD7767_CH1, AD7767_NowCycles());
        return;
    }

    handle_trigger(AD7767_CH1);
}

void HAL_GPIO_EXTI_Callback(uint16_t GPIO_Pin)
{
    /* 覆盖 HAL 的 __weak 空实现。PR 已由 stm32f4xx_it.c 里的
     * HAL_GPIO_EXTI_IRQHandler() "读-清-回调" 清掉;
     * 这里绝对不能再写 EXTI->PR: 会顺手清掉"回调执行期间刚到达的沿"(丢触发)。 */

    if (s_sync_running != 0U)
    {
        /* 诊断期间只处理 PH12 的沿, 且**绝不进采集路径**:
         * 一个 DRDY 窗口只能读一次, 诊断去读 SPI 会把采集数据污染成 0x000000。 */
        if (GPIO_Pin == DRDY_AD7767_2_Pin)
        {
            sync_sample_isr();
        }
        return;
    }

    AD7767_OnDrdyPin(GPIO_Pin);
}

void AD7767_DrdyIrqSetEnable(uint8_t enable)
{
    if (enable != 0U)
    {
        /* 先丢弃"关闭期间"积压的沿, 否则一开门就补一次假触发
         * (表现为某一块的 blk_dur 短暂异常)。 */
        EXTI->PR = (uint32_t)(DRDY_AD7767_2_Pin | DRDY_AD7767_1_Pin|DRDY_AD7767_3_Pin);
        HAL_NVIC_ClearPendingIRQ(EXTI15_10_IRQn);
        HAL_NVIC_ClearPendingIRQ(EXTI9_5_IRQn);
        HAL_NVIC_EnableIRQ(EXTI15_10_IRQn);
        HAL_NVIC_EnableIRQ(EXTI9_5_IRQn);
    }
    else
    {
        HAL_NVIC_DisableIRQ(EXTI15_10_IRQn);
        HAL_NVIC_DisableIRQ(EXTI9_5_IRQn);
    }
}


/* -------------------------------------------------------------------------- */
/*  三路 DRDY 同步性诊断 (2026-10-22)                                          */
/* -------------------------------------------------------------------------- */
/*  判读逻辑在 tcp_echoserver.c 的 sync 命令里; 这里只负责"采样 + 记账"。 */

void AD7767_SyncSetCh3Pin(GPIO_TypeDef *port, uint16_t pin)
{
    if ((port != NULL) && (pin != 0U))
    {
        s_sync_ch3_port = port;
        s_sync_ch3_pin  = pin;
    }
}

void AD7767_SyncInit(void)
{
    GPIO_InitTypeDef gi;

    /* PA15 复位后是 JTDI(上拉输入), 但"依赖复位默认值"不可靠: 显式配成输入+上拉。
     * 不写进 .ioc(否则 CubeMX 重生成会改回去), 也不影响 SWD(只用 PA13/PA14)。
     * GPIOE 时钟一并打开, 将来把 DRDY 飞到 PE8 时同一份代码不用改。 */
    __HAL_RCC_GPIOA_CLK_ENABLE();
    __HAL_RCC_GPIOE_CLK_ENABLE();

    gi.Pin       = s_sync_ch3_pin;
    gi.Mode      = GPIO_MODE_INPUT;
    gi.Pull      = GPIO_PULLUP;
    gi.Speed     = GPIO_SPEED_FREQ_LOW;
    gi.Alternate = 0U;
    HAL_GPIO_Init(s_sync_ch3_port, &gi);
}

/**
 * @brief 一次 PH12 下降沿里的采样: 看另两路"到了没、晚几档"
 * @note  只在诊断中断里调用。全程只读 IDR, 不碰 SPI/CS,
 *        所以既不会打断采集, 也不会有"同窗口读两次"的问题。
 *        每轮约 4~6 个周期 -> 一档约 60ns, 16 档覆盖约 1us。
 */
static void sync_sample_isr(void)
{
    uint8_t  n1 = 0xFFu;      /* CH1(PG15) 首次变低的轮次 */
    uint8_t  n3 = 0xFFu;      /* CH3(PA15) 首次变低的轮次 */
    uint8_t  i;
    uint32_t combo = 0U;

    /* 进入瞬间的组合: 距边沿约 1~2us(HAL 回调链开销)。
     * 若三路真同步, 另两路早已为低 -> combo 恒为 3。 */
    if ((GPIOG->IDR & DRDY_AD7767_1_Pin) == 0U)        { combo |= 2U; }
    if ((s_sync_ch3_port->IDR & s_sync_ch3_pin) == 0U) { combo |= 1U; }

    s_sync.combo[combo]++;
    s_sync.total_edges++;

    for (i = 0U; i < AD7767_SYNC_SKEW_MAX; i++)
    {
        if ((n1 == 0xFFu) && ((GPIOG->IDR & DRDY_AD7767_1_Pin) == 0U))
        {
            n1 = i;
        }
        if ((n3 == 0xFFu) && ((s_sync_ch3_port->IDR & s_sync_ch3_pin) == 0U))
        {
            n3 = i;
        }
        if ((n1 != 0xFFu) && (n3 != 0xFFu))
        {
            break;      /* 两路都到了, 后面不用再采 */
        }
    }

    if (n1 == 0xFFu) { s_sync.no_ch1++; } else { s_sync.skew1[n1]++; }
    if (n3 == 0xFFu) { s_sync.no_ch3++; } else { s_sync.skew3[n3]++; }

    /* 分窗累计: 每 WIN_EDGES 个触发切一格, 用于观察"相位是否随时间滑动"。
     * 窗口满了就不再记(总 combo 仍然在累计), 避免越界。 */
    if (s_sync.win_cnt < AD7767_SYNC_WIN_MAX)
    {
        if (combo == 3U)
        {
            s_sync.win_ll[s_sync.win_cnt]++;
        }

        s_sync.win_edges++;
        if (s_sync.win_edges >= AD7767_SYNC_WIN_EDGES)
        {
            s_sync.win_edges = 0U;
            s_sync.win_cnt++;
        }
    }
}

void AD7767_SyncStart(void)
{
    memset(&s_sync, 0, sizeof(s_sync));

    AD7767_SyncInit();

    /* 只留 PH12(EXTI12) 触发: 屏蔽 PG15(line15) 与 PE8(line8)。
     * 否则 PG15 每秒仍打 32k 次空中断, 既浪费又会打乱统计。
     * 注意 IMR 的位号 = 引脚号, 所以可直接用引脚宏当掩码。 */
    EXTI->IMR &= ~((uint32_t)DRDY_AD7767_1_Pin | (uint32_t)DRDY_AD7767_3_Pin);
    EXTI->PR   = (uint32_t)(DRDY_AD7767_1_Pin | DRDY_AD7767_2_Pin | DRDY_AD7767_3_Pin);

    HAL_NVIC_ClearPendingIRQ(EXTI15_10_IRQn);
    HAL_NVIC_ClearPendingIRQ(EXTI9_5_IRQn);
    HAL_NVIC_EnableIRQ(EXTI15_10_IRQn);    /* PH12 在这个向量里, 必须开 */
    HAL_NVIC_DisableIRQ(EXTI9_5_IRQn);     /* PE8 无信号, 关掉省干扰 */

    s_sync_running = 1U;
}

void AD7767_SyncStop(void)
{
    s_sync_running = 0U;

    /* 恢复 PG15 的触发能力, 并清掉屏蔽期间积压的沿,
     * 否则恢复采集的瞬间会补进一串假触发。
     * PE8 只在"非共享触发"模式下恢复 —— 共享模式下它一直是关的(见 InitAll)。 */
#if AD7767_SINGLE_TRIGGER_3CH
    /* 方案 B: 只该有 line12 在工作。若恢复 PG15, CH1 会被读两遍
     * (一次来自它自己的沿, 一次来自 CH2 中断里的串行读) -> 第二个读回 0x000000。 */
    EXTI->IMR &= ~((uint32_t)DRDY_AD7767_1_Pin | (uint32_t)DRDY_AD7767_3_Pin);
#else
    EXTI->IMR |= (uint32_t)DRDY_AD7767_1_Pin;
    if (s_ch3_shared == 0U)
    {
        EXTI->IMR |= (uint32_t)DRDY_AD7767_3_Pin;
    }
#endif
    EXTI->PR   = (uint32_t)(DRDY_AD7767_1_Pin | DRDY_AD7767_2_Pin | DRDY_AD7767_3_Pin);

    HAL_NVIC_ClearPendingIRQ(EXTI15_10_IRQn);
    HAL_NVIC_ClearPendingIRQ(EXTI9_5_IRQn);

    /* NVIC 不在这里打开: 采集恢复由调用方的 w2_pipeline_resume() 负责。 */
}

uint8_t AD7767_SyncIsRunning(void)
{
    return s_sync_running;
}

const AD7767_SyncDiag_t *AD7767_SyncGet(void)
{
    return &s_sync;
}


/* -------------------------------------------------------------------------- */
/*  CH1 的读节拍: 两条路, 由 AD7767_CH1_USE_EXTI 选择 (纯用户代码, 不进 CubeMX)  */
/* -------------------------------------------------------------------------- */
/*  1) EXTI 方案 (AD7767_CH1_USE_EXTI=1, 2026-10-21 起):
 *     CH1 由 PG15/EXTI15 的下降沿直接触发, TIM6 彻底退场 —— 下面那个配置函数
 *     不参与编译, Start/Stop 变成"确保定时器是停的", 因此不再有 31.25us 的
 *     周期中断。三路读全部由各自器件的 DRDY 边沿驱动, 相位与器件锁死。
 *  0) TIM6 方案 (回退用):
 *     TIM6 每 31.25us 敲一次门 + PG15 电平门控。硬件已改线时不要用这一档
 *     (CH3 的 DRDY 已不在 PA15/EXTI15 上)。
 *
 * 为什么不用 CubeMX 配 TIM6: 在 .ioc 里手工加 TIM6.* 键 CubeMX 不认(它不把这个
 * 外设标成 activated), 一 GENERATE 就会把相关代码删掉。TIM6 是"只计数、无引脚"
 * 的基本定时器, 裸寄存器配置只有十几行, 放在驱动里永远不会被重生成覆盖。
 * 另外这里绕开了 HAL_TIM_IRQHandler: 每秒要进 32000 次, 每次省几十拍很值。 */
#define AD7767_CH1_TICK_PSC   0u
#define AD7767_CH1_TICK_ARR   2624u   /* 84MHz / (0+1) / (2624+1) = 32000Hz = 31.25us */

#if !AD7767_CH1_USE_EXTI
static void ch1_tick_timer_config(void)
{
    __HAL_RCC_TIM6_CLK_ENABLE();

    TIM6->CR1  = TIM_CR1_URS;      /* 只有溢出才置 UIF; 同时保持计数器停止 */
    TIM6->PSC  = AD7767_CH1_TICK_PSC;
    TIM6->ARR  = AD7767_CH1_TICK_ARR;
    TIM6->EGR  = TIM_EGR_UG;       /* 立即把 PSC/ARR 装进影子寄存器 */
    TIM6->SR   = 0u;               /* UG 会顺手置 UIF, 不清的话开中断就白进一次 */
    TIM6->DIER = TIM_DIER_UIE;

    HAL_NVIC_SetPriority(TIM6_DAC_IRQn, 1, 0);   /* 与 EXTI15_10 同级 -> 互不抢占 */
    HAL_NVIC_ClearPendingIRQ(TIM6_DAC_IRQn);
    HAL_NVIC_EnableIRQ(TIM6_DAC_IRQn);
}
#endif /* !AD7767_CH1_USE_EXTI */

void AD7767_Ch1TickStart(void)
{
#if AD7767_CH1_USE_EXTI
    /* CH1 已改由 PG15/EXTI15 硬件触发: **绝不能再启动 TIM6**。
     * 器件一个 DRDY 窗口只允许读一次, 双触发会让第二次读返回 0x000000。
     * 这里主动把定时器关掉, 保证任何调用路径(含 w2_pipeline_resume)都不会
     * 把轮询重新打开。TIM6 时钟未使能时这些写操作无副作用。 */
    TIM6->CR1  &= ~TIM_CR1_CEN;
    TIM6->DIER  = 0u;
    TIM6->SR    = 0u;
#else
    ch1_tick_timer_config();       /* 幂等; 每次重装同时把相位归零, 行为可复现 */
    TIM6->CNT = 0u;
    TIM6->CR1 |= TIM_CR1_CEN;
#endif
}

void AD7767_Ch1TickStop(void)
{
    TIM6->CR1  &= ~TIM_CR1_CEN;
    TIM6->DIER  = 0u;
    TIM6->SR    = 0u;              /* 丢弃积压的 UIF, 恢复时不会补一次假 tick */
}

void TIM6_DAC_IRQHandler(void)
{
    /* 向量名是 TIM6_DAC_IRQHandler (TIM6 与 DAC 共用一条, 本项目没用 DAC)。
     * 不走 HAL_TIM_IRQHandler: 只清 UIF 再干活。 */
    if ((TIM6->SR & TIM_SR_UIF) != 0U)
    {
        TIM6->SR = (uint32_t)~TIM_SR_UIF;   /* SR 是 rc_w0: 写 0 清标志 */
        AD7767_Ch1TickIsr();
    }
}


/* -------------------------------------------------------------------------- */
/*  换算                                                                       */
/* -------------------------------------------------------------------------- */

int32_t AD7767_Sign24(uint32_t raw)
{
    /* 24bit 补码 -> int32_t: 先把符号位(bit23)左移到 bit31, 再算术右移回来,
     * 即完成符号扩展。直接 (int32_t)raw 会把 bit23 当数据位, 负值全变正。 */
    return (int32_t)(raw << 8) >> 8;
}

int32_t AD7767_ToMicroVolt(uint32_t raw)
{
    /* Vdiff = code * VREF / 2^23, 以 uV 为单位 => VREF 取 5000000 uV
     * 中间量必须用 int64: 8388608 * 5000000 = 4.19e13, 远超 int32 范围。
     * 且不能用 >>23 替代除法 —— 右移对负数向 -inf 取整, 小信号偏差明显。
     *
     * NOTE: 满量程按 +-VREF 计(手册 Table 2 Differential Input Voltage),
     *       单板前端 ADA4941-1 的增益尚待按原理图核实 (任务清单 W1.6)。 */
    return (int32_t)(((int64_t)AD7767_Sign24(raw) * 5000000LL) / 8388608LL);
}

/* -------------------------------------------------------------------------- */
/*  时间基准 (DWT 周期计数器)                                                  */
/* -------------------------------------------------------------------------- */

uint32_t AD7767_NowCycles(void)
{
    /* 单行、无副作用: 任何地方(含 ISR)都可调用。
     * 32 位, 168MHz 下 25.6s 回绕 -> 比较必须用无符号差 (now - t0)。 */
    return DWT->CYCCNT;
}

void AD7767_DwtInit(void)
{
    /* 必须用 |= : DEMCR/CTRL 里还有别的位(调试监视、NOPRFCNT 等), 用 = 会顺手清掉。
     * M4 的 DWT 不需要 LAR 解锁(那是 M7 的规矩)。
     * 顺序不能换: TRCENA 是总开关, 不开的话 CYCCNTENA 写进去也不计数。 */
    CoreDebug->DEMCR |= CoreDebug_DEMCR_TRCENA_Msk;
    DWT->CYCCNT = 0u;
    DWT->CTRL |= DWT_CTRL_CYCCNTENA_Msk;
}
