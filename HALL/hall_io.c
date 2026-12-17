/**
  ******************************************************************************
  * @file    hall_io.c
  * @brief   霍尔输入端只读自检实现 (MCU_IN1 = PF15)
  *
  * 采样方式: TIM7 5 kHz 更新中断里轮询 PF15 的 IDR 位。
  *  为什么不用 EXTI: EXTI line15 已被 PG15 = DRDY_AD7767_1 占用
  *  (.ioc 中 SH.GPXTI15.0=GPIO_EXTI15, gpio.c 配 GPIO_MODE_IT_FALLING),
  *  PF15 与 PG15 共用 line15, 给 PF15 开 EXTI 会直接抢掉 CH1 的 DRDY 中断。
  *  限位开关是毫秒~秒级动作, 200 µs 轮询的分辨率远超需求。
  *
  * 时间基准: 一律用 5 kHz tick 计数, 不用 DWT CYCCNT。
  *  原因: DWT 是 32 位、25.6 s 回绕, 而"窗口时长/静默时长"经常要跑几分钟;
  *  tick 32 位在 5 kHz 下可撑 9.9 天, 且时长换算直接是 ms, 无浮点。
  *  代价: tick 分辨率 0.2 ms; 且若 ISR 被长时间阻塞(NVIC pending 只记一位),
  *  个别 tick 会丢 —— 对秒级开关量的验证无影响, 但对 0.2 ms 级抖动只能定性。
  *
  * 本模块不含任何 MCU_OUT1/PG0 代码: 本轮只验证输入侧, 绝不驱动输出。
  ******************************************************************************
  */
#include "hall_io.h"
#include "main.h"
#include "tim.h"

/* -------------------------------------------------------------------------- */
/* 内部状态: ISR 只写, 命令侧只读                                            */
/* -------------------------------------------------------------------------- */
#define HALL_TICK_PER_MS    (HALL_IO_TICK_HZ / 1000u)          /* 5 */
#define HALL_BOUNCE_TICKS   (HALL_IO_BOUNCE_MS * HALL_TICK_PER_MS)
#define HALL_UNSET          0xFFFFFFFFu                        /* min 未赋值的哨兵 */

static volatile uint8_t  s_level;        /* 当前电平 (与 s_edge_tick 同一时刻) */
static volatile uint8_t  s_have_edge;    /* 是否有基准沿 */
static volatile uint8_t  s_last_rise;    /* 最近一沿方向 */
static volatile uint32_t s_rise;
static volatile uint32_t s_fall;
static volatile uint32_t s_bounce;
static volatile uint32_t s_tick;         /* 自 Start 起累计 tick */
static volatile uint32_t s_hi_cnt;       /* 高电平采样 tick 累计 (算占空比) */
static volatile uint32_t s_edge_tick;    /* 最近一沿的 tick */
static volatile uint32_t s_hi_dur;       /* 最近一次高电平持续 (tick) */
static volatile uint32_t s_lo_dur;
static volatile uint32_t s_hi_min, s_hi_max;
static volatile uint32_t s_lo_min, s_lo_max;
static volatile uint32_t s_gap_min, s_gap_max;
static volatile uint32_t s_win_tick;     /* 上次 reset 的 tick */
static volatile uint32_t s_win_hi_cnt;   /* 上次 reset 时的高电平累计 */

/* -------------------------------------------------------------------------- */
/* 内部工具                                                                   */
/* -------------------------------------------------------------------------- */
static inline uint8_t hall_pin_read(void)
{
    /* ISR 纪律: 只做 IDR 位测试, 不调 HAL_GPIO_ReadPin (多一层函数与参数检查) */
    return (uint8_t)((GPIOF->IDR & MCU_IN1_Pin) ? 1u : 0u);
}

static inline uint32_t hall_tick_to_ms(uint32_t tick)
{
    return tick / HALL_TICK_PER_MS;
}

/**
  * @brief 清空计数。arm_baseline=1 时把当前时刻/当前电平作为首个基准沿。
  * @note  在 Init 里 arm=0: 上电后的第一个真实沿只用来建立基准,
  *        不产生 hi/lo 时长 (那之前的电平历史长度无意义)。
  */
static void hall_clear(uint8_t arm_baseline)
{
    uint32_t pm = __get_PRIMASK();

    __disable_irq();

    s_rise     = 0u;
    s_fall     = 0u;
    s_bounce   = 0u;
    s_hi_cnt   = 0u;
    s_hi_dur   = 0u;
    s_lo_dur   = 0u;
    s_hi_min   = HALL_UNSET;
    s_hi_max   = 0u;
    s_lo_min   = HALL_UNSET;
    s_lo_max   = 0u;
    s_gap_min  = HALL_UNSET;
    s_gap_max  = 0u;
    s_last_rise = 0u;
    s_win_tick = s_tick;
    s_win_hi_cnt = 0u;
    s_level    = hall_pin_read();

    if (arm_baseline != 0u)
    {
        s_edge_tick  = s_tick;
        s_have_edge  = 1u;
    }
    else
    {
        s_edge_tick  = s_tick;
        s_have_edge  = 0u;
    }

    __set_PRIMASK(pm);
}

/* -------------------------------------------------------------------------- */
/* 对外接口                                                                   */
/* -------------------------------------------------------------------------- */
void HALL_IO_Init(void)
{
    /* DRDY 的 EXTI (EXTI9_5 / EXTI15_10) 抢占优先级是 1, CubeMX 给 TIM7 的也是 1。
     * 同级不能互相抢占 -> 霍尔采样最多会把某个 DRDY 中断推后几个 µs, 虽然可接受,
     * 但把 TIM7 降到 2 是零成本的保险: 采集中断始终优先, 霍尔只是"看电平"。
     * 放在这里而不是 tim.c, 避免 CubeMX 重新 GENERATE 时被覆盖。 */
    HAL_NVIC_SetPriority(TIM7_IRQn, 2u, 0u);

    s_tick = 0u;
    hall_clear(0u);
}

void HALL_IO_Start(void)
{
    if (htim7.State == HAL_TIM_STATE_BUSY)
    {
        return;
    }
    /* 未 reset 过时, 让第一个真实沿建立基准(见 hall_clear 注释)；
     * 若刚 reset 过, 基准保持不变, 首个沿的时长 = 自 reset 以来的电平持续。 */
    (void)HAL_TIM_Base_Start_IT(&htim7);
}

void HALL_IO_Stop(void)
{
    /* 只在确实跑着时才停: 未启动过时 htim7.State 是 RESET,
     * 也去调 Stop_IT 虽然无害, 但会让 State 语义变模糊。 */
    if (htim7.State == HAL_TIM_STATE_BUSY)
    {
        (void)HAL_TIM_Base_Stop_IT(&htim7);
    }
}

void HALL_IO_Reset(void)
{
    hall_clear(1u);
}

void HALL_IO_GetStats(HALL_Stats_t *out)
{
    uint32_t pm;
    uint32_t tick, edge_tick, win_tick;
    uint32_t rise, fall, bounce, hi_cnt, win_hi_cnt;
    uint32_t hi_dur, lo_dur, hi_min, hi_max, lo_min, lo_max, gap_min, gap_max;

    if (out == NULL)
    {
        return;
    }

    /* 关中断一次性拷出: 否则 "rise 已加、fall 未加" 这类中间态会被上层读到,
     * 表现为 edges != rise + fall 的假异常。拷贝只需几十个周期。 */
    pm = __get_PRIMASK();
    __disable_irq();

    out->running    = (htim7.State == HAL_TIM_STATE_BUSY) ? 1u : 0u;
    out->level      = s_level;
    out->have_edge  = s_have_edge;
    out->last_rise  = s_last_rise;
    rise            = s_rise;
    fall            = s_fall;
    bounce          = s_bounce;
    hi_cnt          = s_hi_cnt;
    win_hi_cnt      = s_win_hi_cnt;
    tick            = s_tick;
    edge_tick       = s_edge_tick;
    win_tick        = s_win_tick;
    hi_dur          = s_hi_dur;
    lo_dur          = s_lo_dur;
    hi_min          = s_hi_min;
    hi_max          = s_hi_max;
    lo_min          = s_lo_min;
    lo_max          = s_lo_max;
    gap_min         = s_gap_min;
    gap_max         = s_gap_max;

    __set_PRIMASK(pm);

    out->rise       = rise;
    out->fall       = fall;
    out->edges      = rise + fall;
    out->bounce     = bounce;
    out->tick_cnt   = tick;

    out->hi_ms      = hall_tick_to_ms(hi_dur);
    out->lo_ms      = hall_tick_to_ms(lo_dur);
    out->hi_min_ms  = (hi_min == HALL_UNSET) ? 0u : hall_tick_to_ms(hi_min);
    out->hi_max_ms  = hall_tick_to_ms(hi_max);
    out->lo_min_ms  = (lo_min == HALL_UNSET) ? 0u : hall_tick_to_ms(lo_min);
    out->lo_max_ms  = hall_tick_to_ms(lo_max);
    out->gap_min_ms = (gap_min == HALL_UNSET) ? 0u : hall_tick_to_ms(gap_min);
    out->gap_max_ms = hall_tick_to_ms(gap_max);

    out->win_ms     = hall_tick_to_ms((uint32_t)(tick - win_tick));
    /* 无沿时 "静默时长" 就等于整个窗口, 否则从最近一沿算起 */
    out->steady_ms  = (s_have_edge != 0u) ? hall_tick_to_ms((uint32_t)(tick - edge_tick))
                                          : out->win_ms;

    if (tick != win_tick)
    {
        /* 64 位中间量: hi_cnt(≤2^32) x 1000 会溢出 32 位 */
        out->hi_permille = (uint32_t)(((uint64_t)(uint32_t)(hi_cnt - win_hi_cnt) * 1000ULL)
                                      / (uint64_t)(uint32_t)(tick - win_tick));
    }
    else
    {
        out->hi_permille = 0u;
    }
}

void HALL_IO_SetPull(uint8_t mode)
{
    uint32_t pupd;
    uint32_t bits = (mode == HALL_PULL_UP)   ? 1u
                  : (mode == HALL_PULL_DOWN) ? 2u
                                             : 0u;

    /* 只改 PF15 的两位 (bit30/31)。PF0/PF1 是 I2C2, PF2/PF3 是 MCU_HDC/MII_INT,
     * PF12 是 RESET_PHY —— 整端口覆写会把这些一起改掉, 必须读-改-写。 */
    pupd  = GPIOF->PUPDR;
    pupd &= ~(3UL << (15u * 2u));
    pupd |= (bits << (15u * 2u));
    GPIOF->PUPDR = pupd;
}

void HALL_IO_TickIsr(void)
{
    uint8_t  lv = hall_pin_read();
    uint32_t t  = s_tick + 1u;

    s_tick = t;
    if (lv != 0u)
    {
        s_hi_cnt++;
    }

    if (lv == s_level)
    {
        return;             /* 绝大多数 tick 走这里: 只有位测试与一个比较 */
    }

    /* ---- 电平变化 = 一个沿 ---- */
    if (lv != 0u)
    {
        s_rise++;
    }
    else
    {
        s_fall++;
    }
    s_last_rise = lv;
    s_level     = lv;

    if (s_have_edge == 0u)
    {
        /* 首个沿只建立基准, 不产生时长统计 (之前的电平历史长度无意义) */
        s_have_edge = 1u;
        s_edge_tick = t;
        return;
    }

    {
        uint32_t dur = (uint32_t)(t - s_edge_tick);

        s_edge_tick = t;

        if (dur < HALL_BOUNCE_TICKS)
        {
            s_bounce++;     /* 触点抖动/干扰: 正常限位动作不会在 20 ms 内反向 */
        }

        if (s_gap_min == HALL_UNSET || dur < s_gap_min)
        {
            s_gap_min = dur;
        }
        if (dur > s_gap_max)
        {
            s_gap_max = dur;
        }

        /* 刚刚结束的是"上一段电平": 上升沿结束的是低电平段, 反之亦然 */
        if (s_last_rise != 0u)
        {
            s_lo_dur = dur;
            if (s_lo_min == HALL_UNSET || dur < s_lo_min)
            {
                s_lo_min = dur;
            }
            if (dur > s_lo_max)
            {
                s_lo_max = dur;
            }
        }
        else
        {
            s_hi_dur = dur;
            if (s_hi_min == HALL_UNSET || dur < s_hi_min)
            {
                s_hi_min = dur;
            }
            if (dur > s_hi_max)
            {
                s_hi_max = dur;
            }
        }
    }
}
