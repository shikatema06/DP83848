/**
  ******************************************************************************
  * @file    hall_io.h
  * @brief   霍尔输入端只读自检 (MCU_IN1 = PF15)
  *
  * 原理图通路 (三探头高精度版本 Sheet 9)：
  *   J11 IN_FROM_Huoer -> R180 3.3k / R182 1k / C186 100nF
  *     -> U38 ACPL-217 (1=ANODE 2=CATHODE 4=COLLECTOR 3=EMITTER)
  *     -> R181 10K 上拉 +3V3 / R79 0Ω
  *     -> MCU_IN1 = PF15
  *
  * 设计要点：
  *   1) 不做输出侧 (MCU_OUT1/PG0) 任何动作，本模块不包含 PG0 代码；
  *   2) 不用 EXTI —— EXTI line15 已被 PG15 (DRDY_AD7767_1) 占用；
  *   3) 采样节拍复用"已配置但从未启动"的 TIM7 (5 kHz / 200 µs)；
  *   4) 统计量全部是"原始、未做极性反转"的观测值，极性由实测判读。
  ******************************************************************************
  */
#ifndef HALL_IO_H
#define HALL_IO_H

#ifdef __cplusplus
extern "C" {
#endif

#include <stdint.h>

/* 采样节拍: TIM7 = 84MHz / (83+1) / (199+1) = 5 kHz -> 200 µs/tick */
#define HALL_IO_TICK_HZ        5000u
/* 相邻沿间隔小于此值 -> 记为一次抖动 (触点弹跳/干扰)，不计入正常动作 */
#define HALL_IO_BOUNCE_MS      20u

/* PF15 内部上下拉模式 (与 GPIO_PULLxxx 编码一致) */
#define HALL_PULL_NONE         0u
#define HALL_PULL_UP           1u
#define HALL_PULL_DOWN         2u

/**
  * @brief 统计数据快照。所有时间为毫秒 (基于 5 kHz tick, 分辨率 0.2 ms)。
  *        *_min / *_max 在没有出现过对应沿时为 0。
  * @note  字段由 HALL_IO_GetStats() 在关中断窗口内一次性拷出，前后自洽。
  */
typedef struct {
    uint8_t  running;       /* 采样是否在跑 (TIM7 状态) */
    uint8_t  level;         /* 当前原始电平 0/1 */
    uint8_t  have_edge;     /* 是否已有基准沿 (reset 或首个沿之后为 1) */
    uint8_t  last_rise;     /* 最近一个沿是否为上升沿 */
    uint32_t rise;          /* reset 以来上升沿数 */
    uint32_t fall;          /* reset 以来下降沿数 */
    uint32_t edges;         /* rise + fall */
    uint32_t hi_ms;         /* 最近一次高电平持续时间 */
    uint32_t lo_ms;         /* 最近一次低电平持续时间 */
    uint32_t hi_min_ms, hi_max_ms;   /* 高电平时长极值 */
    uint32_t lo_min_ms, lo_max_ms;   /* 低电平时长极值 */
    uint32_t gap_min_ms, gap_max_ms; /* 相邻沿间隔极值 */
    uint32_t bounce;        /* 间隔 < HALL_IO_BOUNCE_MS 的相邻沿次数 */
    uint32_t win_ms;        /* 距上次 reset 的窗口时长 */
    uint32_t steady_ms;     /* 距最近一个沿的静默时长 (无沿时 = win_ms) */
    uint32_t hi_permille;   /* 窗口内高电平占比 (千分比 0..1000) */
    uint32_t tick_cnt;      /* 自 Start 起的 5 kHz 采样累计 (证明 ISR 活着) */
} HALL_Stats_t;

/** @brief 初始化: TIM7 抢占优先级降为 2 (让 DRDY 可抢占), 状态清零。不启动采样。 */
void HALL_IO_Init(void);

/** @brief 启动 / 停止 5 kHz 采样 (停止保留计数)。 */
void HALL_IO_Start(void);
void HALL_IO_Stop(void);

/** @brief 清空全部计数, 并把"窗口起点/电平基准"重置为当前时刻。 */
void HALL_IO_Reset(void);

/** @brief 关中断拷贝一份自洽快照。 */
void HALL_IO_GetStats(HALL_Stats_t *out);

/**
  * @brief 临时切换 PF15 内部上下拉 (只改 PUPDR 的 bit30/31)。
  * @param mode HALL_PULL_NONE / HALL_PULL_UP / HALL_PULL_DOWN
  * @note  用于排查"光耦输出类型与上拉方向不匹配导致两态读到同一电平"。
  */
void HALL_IO_SetPull(uint8_t mode);

/** @brief TIM7 更新中断唯一入口 (由 HAL_TIM_PeriodElapsedCallback 转发)。 */
void HALL_IO_TickIsr(void);

#ifdef __cplusplus
}
#endif

#endif /* HALL_IO_H */
