/**
 * @file    hdc1010.c
 * @brief   TI HDC1010 温湿度驱动实现 (I2C2, 7bit 地址 0x40)
 *
 * 设计要点见 hdc1010.h 顶部注释。这里只重复三条最容易被改坏的地方:
 *   1. 所有 I2C 访问只在主循环上下文执行 —— 绝不能进 EXTI ISR
 *      (AD7767 的 ISR 单次约 5.3 us, 采样窗 31.25 us, 塞不进 0.45 ms 的 I2C)
 *   2. 任何失败都只更新计数/状态位, 绝不阻塞等待、绝不影响 0x05 流式路径
 *   3. 温度用 int16 存 (0.01 °C) —— 旧工程用 uint16, 负温会溢出
 */
#include "hdc1010.h"
#include "i2c.h"
#include "main.h"

#include <string.h>

#if !defined(HDC1010_DRIVER_H)
#error "hdc1010.h 未被包含"
#endif

/* -------------------------------------------------------------------------- */
/*  内部状态                                                                  */
/* -------------------------------------------------------------------------- */
static HDC1010_Data_t s_data;

/* 诊断快照: 只为看清失败发生在哪一步 */
static HDC1010_Diag_t s_diag;
static uint32_t       s_last_poll_tick;   /* 上次轮询时刻 (软时钟) */
static uint32_t       s_last_ok_tick;     /* 上次成功读到有效值的时刻 */
static uint8_t        s_init_done;
#if HDC1010_BUS_RECOVER
static uint8_t        s_busy_consec;      /* 连续 HAL_BUSY 次数 (才触发总线恢复) */
#endif

/* 滑动平均缓冲: 平均的是"已换算好的 0.01 单位", 不是原始码 ——
 * 原始码是 Q16.16, 直接平均再换算会多一次舍入, 且不利于将来换成别的刻度。 */
static int32_t  s_tbuf[HDC1010_SMOOTH_N];
static int32_t  s_hbuf[HDC1010_SMOOTH_N];
static uint8_t  s_bidx;
static uint8_t  s_bcnt;

/* -------------------------------------------------------------------------- */
/*  底层 I2C                                                                  */
/* -------------------------------------------------------------------------- */

/* 写 16bit 寄存器 (大端指针 + 大端数据) */
static HDC1010_Status_t hdc1010_write_reg16(uint8_t reg, uint16_t val)
{
    uint8_t  buf[2];
    HAL_StatusTypeDef st;

    buf[0] = (uint8_t)(val >> 8);
    buf[1] = (uint8_t)(val & 0xFFu);

    st = HAL_I2C_Mem_Write(&hi2c2, (uint16_t)(HDC1010_ADDR_7BIT << 1),
                           (uint16_t)reg, I2C_MEMADD_SIZE_16BIT,
                           buf, 2u, HDC1010_TIMEOUT_MS);
    s_diag.wr_hal = (uint32_t)st;
    s_diag.wr_err = hi2c2.ErrorCode;
    return (st == HAL_OK) ? HDC1010_OK : HDC1010_ERR_IO;
}

/* 读 reg 起始的 len 字节 (大端指针, 指针自动递增) */
static HDC1010_Status_t hdc1010_read_reg(uint8_t reg, uint8_t *buf, uint16_t len)
{
    HAL_StatusTypeDef st;

    st = HAL_I2C_Mem_Read(&hi2c2, (uint16_t)(HDC1010_ADDR_7BIT << 1),
                          (uint16_t)reg, I2C_MEMADD_SIZE_16BIT,
                          buf, len, HDC1010_TIMEOUT_MS);
    s_diag.rd_hal = (uint32_t)st;
    s_diag.rd_err = hi2c2.ErrorCode;
    return (st == HAL_OK) ? HDC1010_OK : HDC1010_ERR_IO;
}

#if HDC1010_BUS_RECOVER
/**
 * @brief 总线恢复: 9 个 SCL 脉冲 + 手工 STOP
 * @note  只有连续 HAL_BUSY (说明从机把 SDA 拉住不放) 才调用。
 *        NACK (没有器件) 不需要恢复, 那是正常状态。
 *        做法是临时把 PF1 当开漏 GPIO 打时钟, 之后重新 HAL_I2C_Init(),
 *        由 MspInit 把 PF0/PF1 恢复成 AF4。PF0/PF1 只服务于 I2C2, 不碰别的外设。
 */
static void hdc1010_bus_recover(void)
{
    GPIO_InitTypeDef g = {0};
    uint8_t i;

    /* 先硬复位外设: PE=0 -> SWRST 置位/清零 (RM0090 要求 PE=0 时才能置 SWRST)。
     * 不做这一步的话, BUSY 粘住时 HAL_I2C_DeInit/Init 都掰不回来 —— 实测卡死
     * 一小时后仍然是 SR2.BUSY=1 且两条线被外设拉低。 */
    I2C2->CR1 &= ~I2C_CR1_PE;
    I2C2->CR1 |= I2C_CR1_SWRST;
    I2C2->CR1 &= ~I2C_CR1_SWRST;

    HAL_I2C_DeInit(&hi2c2);              /* 之后 PF0/PF1 回到复位态(浮空输入) */

    g.Pin   = GPIO_PIN_1;                /* PF1 = I2C2_SCL */
    g.Mode  = GPIO_MODE_OUTPUT_OD;       /* 开漏: 板上 10k 拉高 */
    g.Pull  = GPIO_PULLUP;
    g.Speed = GPIO_SPEED_FREQ_LOW;
    HAL_GPIO_Init(GPIOF, &g);

    for (i = 0u; i < 9u; i++)            /* 9 个时钟, 让从机把 SDA 松手 */
    {
        HAL_GPIO_WritePin(GPIOF, GPIO_PIN_1, GPIO_PIN_RESET);
        for (volatile uint32_t d = 0u; d < 300u; d++) { __NOP(); }
        HAL_GPIO_WritePin(GPIOF, GPIO_PIN_1, GPIO_PIN_SET);
        for (volatile uint32_t d = 0u; d < 300u; d++) { __NOP(); }
    }

    /* 交回 HAL: MspInit 会把 PF0/PF1 重新配成 AF4 开漏 */
    (void)HAL_I2C_Init(&hi2c2);
    s_busy_consec = 0u;
}
#endif

/* -------------------------------------------------------------------------- */
/*  换算                                                                      */
/* -------------------------------------------------------------------------- */

/**
 * @brief 温度原始码 -> 0.01 °C
 * @note  HDC1010 温度是 Q16.16: raw/65536 = (T + 40) / 165
 *        => T*100 = raw*16500/65536 - 4000
 *        旧工程写法是 (raw*4125 - 65527808) >> 14, 与下式等价, 差别只在
 *        负数右移向 -inf 取整; 这里用显式四舍五入(对称), 结果差 <= 1 个
 *        0.01 °C 单位, 可忽略。
 *        溢出核对: raw 最大 65535 -> 65535*16500 = 1.08e9 < INT32_MAX, 安全。
 */
static int32_t hdc1010_conv_temp(uint16_t raw)
{
    int32_t n = (int32_t)raw * 16500 - 262144000;

    return (n >= 0) ? ((n + 32768) / 65536)
                    : (-(((-n) + 32768) / 65536));
}

/**
 * @brief 湿度原始码 -> 0.01 %RH
 * @note  Q16.16: raw/65536 = %RH / 100  => %RH*100 = raw*10000/65536
 *        溢出核对: 65535*10000 + 32768 = 6.55e8 < UINT32_MAX, 安全。
 */
static uint16_t hdc1010_conv_humi(uint16_t raw)
{
    return (uint16_t)((((uint32_t)raw * 10000u) + 32768u) >> 16);
}

/* 结果合理性: 超量程 / 全 0 / 全 1 都当"本次无效" (上电后第一帧就是全 0) */
static uint8_t hdc1010_value_ok(uint16_t raw_t, uint16_t raw_h, int32_t t01, uint16_t h01)
{
    if ((raw_t == 0x0000u) || (raw_t == 0xFFFFu) || (raw_h == 0xFFFFu))
        return 0u;
    if ((t01 < HDC1010_TEMP_MIN_C01) || (t01 > HDC1010_TEMP_MAX_C01))
        return 0u;
    if (h01 > HDC1010_HUMI_MAX_01)
        return 0u;
    return 1u;
}

/* 滑动平均 (只在成功读到有效值后压入) */
static void hdc1010_push_avg(int32_t t01, uint16_t h01, int16_t *t_out, uint16_t *h_out)
{
    int32_t st = 0;
    int32_t sh = 0;
    uint8_t i;

    s_tbuf[s_bidx] = t01;
    s_hbuf[s_bidx] = (int32_t)h01;
    s_bidx = (uint8_t)((s_bidx + 1u) % HDC1010_SMOOTH_N);
    if (s_bcnt < HDC1010_SMOOTH_N)
        s_bcnt++;

    for (i = 0u; i < s_bcnt; i++)
    {
        st += s_tbuf[i];
        sh += s_hbuf[i];
    }
    *t_out = (int16_t)(st / (int32_t)s_bcnt);
    *h_out = (uint16_t)(sh / (int32_t)s_bcnt);
}

/* -------------------------------------------------------------------------- */
/*  对外接口                                                                  */
/* -------------------------------------------------------------------------- */

HDC1010_Status_t HDC1010_Init(void)
{
    HDC1010_Status_t st;
    uint8_t  rb[2];
    uint16_t cfg;

    memset(&s_data, 0, sizeof(s_data));
    s_data.addr = HDC1010_ADDR_7BIT;
    s_data.online = 0u;
    s_data.valid = 0u;
    s_bidx = 0u;
    s_bcnt = 0u;
    s_last_ok_tick = HAL_GetTick();
#if HDC1010_BUS_RECOVER
    s_busy_consec = 0u;
#endif

    /* ---- 硬复位 I2C2 外设 ----
     * F4 的 I2C 一旦在传输中途被打断, SR2.BUSY 会永久粘住, 而且外设会一直把
     * SCL/SDA 拉在低电平。实测判据(2026-10-29): 把 PF0/PF1 临时切成纯输入后读
     * GPIOF->IDR = 1/1 —— 说明总线上拉完好、没有外部钳位, 是外设自己在拉低。
     * 这种状态任何传输都只会 TIMEOUT, 必须软件复位整块外设:
     *   RM0090 要求 SWRST 只能在 PE=0 时置位(否则写不进去), 所以先关 PE,
     *   再置位/清零 SWRST, 最后 HAL_I2C_Init() 把 PE/CCR/TRISE 配回去。 */
    {
        I2C2->CR1 &= ~I2C_CR1_PE;
        I2C2->CR1 |= I2C_CR1_SWRST;
        I2C2->CR1 &= ~I2C_CR1_SWRST;
        hi2c2.State = HAL_I2C_STATE_RESET;   /* 让 HAL_I2C_Init 重新走 MspInit(引脚 AF4) */
        (void)HAL_I2C_Init(&hi2c2);
    }

    /* 配 CONFIG 并回读校验: 位定义如果和手册不符, 这里会立刻暴露成 ERR_CONFIG,
     * 而不是等到读数莫名其妙时才查。回读不一致不影响继续跑 (器件可能已经在转换)。 */
    st = hdc1010_write_reg16(HDC1010_REG_CFG, (uint16_t)HDC1010_CFG_VALUE);
    if (st != HDC1010_OK)
    {
        s_data.err_cnt++;
        s_init_done = 1u;                /* 允许 Poll 后续自愈重试 */
        return HDC1010_ERR_NOT_FOUND;    /* 写不进去基本就是没器件/地址不对 */
    }

    st = hdc1010_read_reg(HDC1010_REG_CFG, rb, 2u);
    if (st != HDC1010_OK)
    {
        s_data.err_cnt++;
        s_init_done = 1u;
        return HDC1010_ERR_IO;
    }

    cfg = (uint16_t)(((uint16_t)rb[0] << 8) | rb[1]);
    s_diag.cfg_rd = cfg;
    s_diag.addr = HDC1010_ADDR_7BIT;
    /* 只比对"我们写下去的那些位": RST/SW 复位位读回恒 0, 其余保留位可能非 0 */
    if ((cfg & 0x3800u) != ((uint16_t)HDC1010_CFG_VALUE & 0x3800u))
    {
        s_data.err_cnt++;
        s_init_done = 1u;
        return HDC1010_ERR_CONFIG;
    }

    s_data.online = 1u;
    s_init_done = 1u;
    s_last_poll_tick = HAL_GetTick();
    return HDC1010_OK;
}

HDC1010_Status_t HDC1010_Read(HDC1010_Data_t *out)
{
    uint8_t  buf[4];
    uint16_t raw_t;
    uint16_t raw_h;
    int32_t  t01;
    uint16_t h01;
    HDC1010_Status_t st;

#if HDC1010_MODE_SINGLE
    /* 单次模式: 触发一次 T+RH 测量, 等转换完成再按寄存器逐个读回。
     *
     * 【2026-10-27 逐步实测定型的协议口径，改之前务必看完】
     *  · 寄存器指针是 **8 位**（写 `{02,20,00}`=指针 0x02 + 2 数据字节能过；
     *    写 `{00,00}`=指针 0x00 + 1 数据字节必 NACK，因为 0x00/0x01 是只读的触发寄存器）。
     *  · 触发 = **只写 1 字节指针 0x00**，不能带数据字节。
     *  · **不支持"指针 + 重复起始"**：`HAL_I2C_Mem_Read(..., I2C_MEMADD_SIZE_8BIT, ...)` 必 NACK。
     *    必须"写指针（STOP）→ 单独读（START）"两笔事务。
     *  · **读不自动递增**：一次读只返回该寄存器的 2 字节，多读的字节是 0xFF（总线放开）。
     *    所以温度(0x00)与湿度(0x01)要各读一次。
     * 转换时间 14bit+14bit 典型 15.9 ms，这里等 30 ms。 */
    {
        uint8_t ptr;
        const uint16_t dev = (uint16_t)(HDC1010_ADDR_7BIT << 1);

        /* ① 温度：写指针 0x00（=触发一次测量）→ 等转换 → 读 2 字节
         * 【第 10 步】写指针本身就是触发，所以不能在等待后再写一次指针，
         * 否则等于重新触发，紧接着的读必然 NACK。 */
        ptr = HDC1010_REG_TEMP;
        if (HAL_I2C_Master_Transmit(&hi2c2, dev, &ptr, 1u, HDC1010_TIMEOUT_MS) != HAL_OK)
        {
            s_diag.wr_hal = (uint32_t)HAL_ERROR;
            s_diag.wr_err = hi2c2.ErrorCode;
            st = HDC1010_ERR_IO;
            goto fail;
        }
        HAL_Delay(30u);
        if (HAL_I2C_Master_Receive(&hi2c2, dev, &buf[0], 2u, HDC1010_TIMEOUT_MS) != HAL_OK)
        {
            s_diag.rd_hal = (uint32_t)HAL_ERROR;
            s_diag.rd_err = hi2c2.ErrorCode;
            st = HDC1010_ERR_IO;
            goto fail;
        }

        /* ② 湿度：写指针 0x01（再次触发并选中湿度寄存器）→ 等转换 → 读 2 字节 */
        ptr = HDC1010_REG_HUMI;
        if (HAL_I2C_Master_Transmit(&hi2c2, dev, &ptr, 1u, HDC1010_TIMEOUT_MS) != HAL_OK)
        {
            s_diag.wr_hal = (uint32_t)HAL_ERROR;
            s_diag.wr_err = hi2c2.ErrorCode;
            st = HDC1010_ERR_IO;
            goto fail;
        }
        HAL_Delay(30u);
        if (HAL_I2C_Master_Receive(&hi2c2, dev, &buf[2], 2u, HDC1010_TIMEOUT_MS) != HAL_OK)
        {
            s_diag.rd_hal = (uint32_t)HAL_ERROR;
            s_diag.rd_err = hi2c2.ErrorCode;
            st = HDC1010_ERR_IO;
            goto fail;
        }

        s_diag.wr_hal = 0u;
        s_diag.wr_err = hi2c2.ErrorCode;
        s_diag.rd_hal = 0u;
        s_diag.rd_err = hi2c2.ErrorCode;
    }
#else
    /* 连续模式: 器件自己按 11.25 Hz 转换, 这里只把指针指到温度寄存器再连读 4 字节
     * (指针自动递增: T_MSB T_LSB H_MSB H_LSB)。 */
    st = hdc1010_read_reg(HDC1010_REG_TEMP, buf, 4u);
    if (st != HDC1010_OK)
        goto fail;
#endif

    s_diag.rx[0] = buf[0]; s_diag.rx[1] = buf[1];
    s_diag.rx[2] = buf[2]; s_diag.rx[3] = buf[3];

    raw_t = (uint16_t)(((uint16_t)buf[0] << 8) | buf[1]);
    raw_h = (uint16_t)(((uint16_t)buf[2] << 8) | buf[3]);

    t01 = hdc1010_conv_temp(raw_t);
    h01 = hdc1010_conv_humi(raw_h);

    if (!hdc1010_value_ok(raw_t, raw_h, t01, h01))
    {
        /* 上电后第一次连续转换还没完成时就是这种情况, 不该算作硬件故障:
         * 计入连续失败但不立刻判离线 (要连续 FAIL_BACKOFF 次才 offline)。 */
        st = HDC1010_ERR_IO;
        goto fail;
    }

    s_data.temp_raw = (int16_t)raw_t;
    s_data.rh_raw   = raw_h;
    hdc1010_push_avg(t01, h01, &s_data.temp_c01, &s_data.rh01);
    s_data.valid  = 1u;
    s_data.online = 1u;
    s_data.fail_consec = 0u;
    s_data.ok_cnt++;
    s_last_ok_tick = HAL_GetTick();
#if HDC1010_BUS_RECOVER
    s_busy_consec = 0u;
#endif

    if (out != NULL)
        *out = s_data;
    return HDC1010_OK;

fail:
    s_data.err_cnt++;
    if (s_data.fail_consec < 0xFFu)
        s_data.fail_consec++;
    if (s_data.fail_consec >= HDC1010_FAIL_BACKOFF)
        s_data.online = 0u;              /* 连续失败才判离线, 单次抖动不算 */

#if HDC1010_BUS_RECOVER
    /* 只有 HAL_BUSY 才值得做总线恢复 (从机把 SDA 拉住); NACK 属于"没器件" */
    if (hi2c2.ErrorCode == HAL_I2C_ERROR_TIMEOUT)
    {
        s_busy_consec++;
        if (s_busy_consec >= 3u)
            hdc1010_bus_recover();
    }
#endif

    if (out != NULL)
        *out = s_data;
    return st;
}

void HDC1010_Poll(void)
{
    uint32_t now;
    uint32_t period;

    if (!s_init_done)
        return;

    /* 软件时钟节流: 正常 40 ms 一次; 连续失败后退避到 1 s, 免得每次都吃满 10 ms 超时 */
    period = (s_data.fail_consec >= HDC1010_FAIL_BACKOFF) ? HDC1010_RETRY_MS : HDC1010_POLL_MS;

    now = HAL_GetTick();
    if ((uint32_t)(now - s_last_poll_tick) < period)
        return;
    s_last_poll_tick = now;

    (void)HDC1010_Read(NULL);
}

void HDC1010_GetLatest(HDC1010_Data_t *out)
{
    if (out == NULL)
        return;

    *out = s_data;
    out->age_ms = (uint32_t)(HAL_GetTick() - s_last_ok_tick);

    /* 长时间没成功读到 -> 数据过期。valid 保留 1, 让上位机能区分
     * "从来没读到过"(valid=0) 和 "读到过但已经过期"(valid=1 + age 很大)。 */
    if (s_data.valid != 0u && (out->age_ms > HDC1010_STALE_MS))
        out->online = 0u;
}

void HDC1010_GetDiag(HDC1010_Diag_t *out)
{
    if (out == NULL)
        return;

    *out = s_diag;
}

uint8_t HDC1010_Scan(uint8_t *found, uint8_t max)
{
    uint8_t  addr;
    uint8_t  n = 0u;

    for (addr = HDC1010_ADDR_FIRST; addr <= HDC1010_ADDR_LAST; addr++)
    {
        if (HAL_I2C_IsDeviceReady(&hi2c2, (uint16_t)(addr << 1), 1u,
                                  HDC1010_TIMEOUT_MS) == HAL_OK)
        {
            if ((found != NULL) && (n < max))
                found[n] = addr;
            n++;
        }
    }
    return n;
}

HDC1010_Status_t HDC1010_SelfTest(void)
{
    uint8_t  rb[2];
    uint16_t cfg;

    if (hdc1010_read_reg(HDC1010_REG_CFG, rb, 2u) != HDC1010_OK)
        return HDC1010_ERR_IO;

    cfg = (uint16_t)(((uint16_t)rb[0] << 8) | rb[1]);
    if ((cfg & 0x3800u) != ((uint16_t)HDC1010_CFG_VALUE & 0x3800u))
        return HDC1010_ERR_CONFIG;

    return HDC1010_OK;
}

HDC1010_Status_t HDC1010_Reset(void)
{
    HDC1010_Status_t st;

    /* 写 RST 位 (bit15) 触发软件复位, 等 15 ms 再按目标配置写回 */
    st = hdc1010_write_reg16(HDC1010_REG_CFG, (uint16_t)(0x8000u));
    if (st != HDC1010_OK)
    {
        s_data.err_cnt++;
        return st;
    }

    HAL_Delay(15u);

    st = hdc1010_write_reg16(HDC1010_REG_CFG, (uint16_t)HDC1010_CFG_VALUE);
    if (st != HDC1010_OK)
    {
        s_data.err_cnt++;
        return st;
    }

    s_data.online = 1u;
    s_data.fail_consec = 0u;
    s_bcnt = 0u;                         /* 复位后旧的平均值没有意义了 */
    s_bidx = 0u;
    return HDC1010_OK;
}






