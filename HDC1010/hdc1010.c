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
static uint8_t        s_addr = HDC1010_ADDR_7BIT;   /* 运行期实际地址, Init 里探测确定 */

/* 诊断快照: 现场排查"到底是 ACK 失败、读失败、还是配置没生效"用 */
static HDC1010_Diag_t s_diag;

/* 单次测量两阶段状态: 0=空闲(可触发), 1=已触发(等转换完成后读) */
static uint8_t        s_phase;
static uint32_t       s_trig_tick;   /* 触发时刻, 用来判转换是否够时间 */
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

    st = HAL_I2C_Mem_Write(&hi2c2, (uint16_t)(s_addr << 1),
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

    st = HAL_I2C_Mem_Read(&hi2c2, (uint16_t)(s_addr << 1),
                          (uint16_t)reg, I2C_MEMADD_SIZE_16BIT,
                          buf, len, HDC1010_TIMEOUT_MS);
    s_diag.rd_hal = (uint32_t)st;
    s_diag.rd_err = hi2c2.ErrorCode;
    return (st == HAL_OK) ? HDC1010_OK : HDC1010_ERR_IO;
}

/**
 * @brief 触发一次 T+RH 转换: 只发 16bit 指针 0x00, **不带数据字节**
 * @note  实测这颗片子对"指针+数据"组合写会 NACK, 只写指针能过。
 *        这也是老工程 Start_Hdc1010() 的做法。
 */
static HDC1010_Status_t hdc1010_trigger(void)
{
    uint8_t  cmd[2] = {0x00u, 0x00u};
    HAL_StatusTypeDef st;

    st = HAL_I2C_Master_Transmit(&hi2c2, (uint16_t)(s_addr << 1),
                                 cmd, 2u, HDC1010_TIMEOUT_MS);
    s_diag.wr_hal = (uint32_t)st;
    s_diag.wr_err = hi2c2.ErrorCode;
    return (st == HAL_OK) ? HDC1010_OK : HDC1010_ERR_IO;
}

/** @brief 读回 4 字节结果 (指针在触发时已设为 0x00, 自动递增到湿度) */
static HDC1010_Status_t hdc1010_read_result(uint8_t *buf)
{
    HAL_StatusTypeDef st;

    st = HAL_I2C_Master_Receive(&hi2c2, (uint16_t)(s_addr << 1),
                                buf, 4u, HDC1010_TIMEOUT_MS);
    s_diag.rd_hal = (uint32_t)st;
    s_diag.rd_err = hi2c2.ErrorCode;
    return (st == HAL_OK) ? HDC1010_OK : HDC1010_ERR_IO;
}

/**
 * @brief 地址探测: 只**读** CONFIG 寄存器, 读通即认为地址正确
 * @note  不写配置 —— 实测写 0x2000 会把器件带回无数据状态, 之后读全 NACK。
 *        IsDeviceReady 在这条总线上会假 ACK（0x40/0x41 都"通"), 不能单独用它判定。
 */
static HDC1010_Status_t hdc1010_probe_addr(void)
{
    uint8_t  rb[2];
    uint16_t cfg;

    /* 写一版安全配置再回读：CFG = 0x0000（不清复位位、单次模式、14bit+14bit、加热关）。
     * 实测器件里若残留 bit13=1 的旧值，触发与读结果都会 NACK；先把这一位清掉。 */
    if (hdc1010_write_reg16(HDC1010_REG_CFG, (uint16_t)HDC1010_CFG_VALUE) != HDC1010_OK)
        return HDC1010_ERR_NOT_FOUND;    /* 地址字节没人应答 */

    if (hdc1010_read_reg(HDC1010_REG_CFG, rb, 2u) != HDC1010_OK)
        return HDC1010_ERR_IO;

    cfg = (uint16_t)(((uint16_t)rb[0] << 8) | rb[1]);
    s_diag.cfg_rd = cfg;
    s_diag.addr   = s_addr;

    if ((cfg & 0x3800u) != ((uint16_t)HDC1010_CFG_VALUE & 0x3800u))
        return HDC1010_ERR_CONFIG;

    return HDC1010_OK;
}

#if HDC1010_BUS_RECOVER
/**
 * @brief 总线恢复: SWRST + 9 个 SCL 脉冲 + 重新 Init
 * @note  触发条件见 HDC1010_Read() 的 fail 分支: 只有"总线还挂在 BUSY 或外设没回到
 *        READY"这种真卡死才调用; 纯 NACK(没器件) 不恢复, 那是正常状态。
 *        做法是先把外设复位/反初始化释放 PF0/PF1, 再把 PF1 当开漏 GPIO 打 9 个
 *        时钟让从机松手, 最后 HAL_I2C_Init() 由 MspInit 恢复 AF4。
 *        PF0/PF1 只服务于 I2C2, 不碰别的外设。
 */
static void hdc1010_bus_recover(void)
{
    GPIO_InitTypeDef g = {0};
    uint8_t i;

    I2C2->CR1 |= I2C_CR1_SWRST;          /* 先软复位状态机(可能正拉着 SCL 低) */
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

    memset(&s_data, 0, sizeof(s_data));
    s_data.addr = HDC1010_ADDR_7BIT;
    s_data.online = 0u;
    s_data.valid = 0u;
    s_bidx = 0u;
    s_bcnt = 0u;
    s_phase = 0u;
    s_trig_tick = HAL_GetTick();
    s_last_ok_tick = HAL_GetTick();
#if HDC1010_BUS_RECOVER
    s_busy_consec = 0u;
#endif

    /* ---- 上电先清一次总线 ----
     * F4 的 I2C 状态机一旦在传输中途被打断(上电毛刺、第一次 START 时 SDA 已经低),
     * SR2.BUSY 会永久粘住: 之后所有请求直接返回 BUSY, 而且外设会一直把 SCL/SDA
     * 拉在低电平 —— 实测见过 GPIOF->IDR=0(两条线都是 0) 且 SR2=0x07。
     * 这种状态下谁去读都不可能有 ACK, 必须先 SWRST 把状态机掰回空闲,
     * 再重新 HAL_I2C_Init() 把 CR1/CCR/TRISE 配回去。
     * 判据只取 BUSY 位: 总线本来空闲时不做任何动作, 不影响正常上电。 */
    if ((I2C2->SR2 & I2C_SR2_BUSY) != 0U)
    {
        I2C2->CR1 |= I2C_CR1_SWRST;
        I2C2->CR1 &= ~I2C_CR1_SWRST;
        (void)HAL_I2C_Init(&hi2c2);
    }

    /* ---- 地址探测: 用"写 CONFIG + 回读比对"判定, 不靠 IsDeviceReady ----
     * 原理图推断 0x40, 实测 0x41 才是能读写的那颗; 而 IsDeviceReady 在这条总线上
     * 对 0x40 也会回假 ACK。所以逐个候选地址做一次完整配置往返, 第一个对得上的才是真地址。 */
    {
        static const uint8_t cand[] = {
            HDC1010_ADDR_7BIT, 0x40u, 0x42u, 0x43u, 0x44u
        };
        uint8_t k;

        st = HDC1010_ERR_NOT_FOUND;
        for (k = 0u; k < (uint8_t)(sizeof(cand) / sizeof(cand[0])); k++)
        {
            s_addr = cand[k];
            st = hdc1010_probe_addr();
            if (st == HDC1010_OK)
                break;
        }

        s_data.addr = s_addr;
        if (st != HDC1010_OK)
        {
            s_addr = HDC1010_ADDR_7BIT;      /* 兜底, 交给 Poll 后面的重试 */
            s_data.addr = s_addr;
            s_data.err_cnt++;
            s_init_done = 1u;                /* 允许 Poll 后续自愈重试 */
            return st;
        }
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

    /* ---- 两阶段单次测量 (2026-10-27 按实测行为定型) ----
     * 实测结论: 这颗片子在本板上是**单次模式**——
     *   · 写 CONFIG=0x2000(连续模式位) 之后所有读全部 NACK;
     *   · 写 `启动+数据` 组合会被拒; 只写指针能过。
     * 所以按经典 HDC 单次流程走, 但不阻塞主循环:
     *   阶段 A(本 tick): 只发 2 字节指针 {0x00,0x00} = 触发一次 T+RH 转换;
     *   阶段 B(下一个 tick, 间隔由 HDC1010_Poll 的 40ms 保证): 直接读 4 字节。
     * 转换时间 14bit+14bit 典型 15.9ms, 40ms 的轮询间隔留了 2.5 倍余量。 */
    if (s_phase == 0u)
    {
        if (hdc1010_trigger() != HDC1010_OK)
        {
            st = HDC1010_ERR_IO;
            goto fail;
        }
        s_phase = 1u;
        s_trig_tick = HAL_GetTick();
        if (out != NULL)
            *out = s_data;
        return HDC1010_OK;      /* 触发本身不算一次成功读数, 也不计失败 */
    }

    /* 阶段 B: 转换还没到时间就先不读 (外部若高频调用 Read 也不会读到旧值) */
    if ((uint32_t)(HAL_GetTick() - s_trig_tick) < HDC1010_CONV_MS)
    {
        if (out != NULL)
            *out = s_data;
        return HDC1010_OK;
    }

    s_phase = 0u;               /* 无论成败都允许下一次重新触发 */
    st = hdc1010_read_result(buf);
    if (st != HDC1010_OK)
        goto fail;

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
    /* 判据用"总线/外设是否真的卡住", 不能只看 ErrorCode == TIMEOUT:
     * F4 在 BUSY 粘住时经常返回 HAL_BUSY 而 ErrorCode 仍是 NONE,
     * 老判据永远不成立 -> 卡死后再也恢复不了(2026-10-26 上板就是这样)。
     * 反过来, 纯 NACK(没器件/地址错) 时 BUSY 已经清零、State 回到 READY,
     * 走 else 分支计数归零, 不会做无用的恢复动作。 */
    if (((I2C2->SR2 & I2C_SR2_BUSY) != 0U) || (hi2c2.State != HAL_I2C_STATE_READY))
    {
        if (s_busy_consec < 0xFFu)
            s_busy_consec++;
        if (s_busy_consec >= 3u)
            hdc1010_bus_recover();
    }
    else
    {
        s_busy_consec = 0u;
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
    out->addr = s_addr;
}

uint8_t HDC1010_Scan(uint8_t *found, uint8_t max)
{
    return HDC1010_ScanRange(HDC1010_ADDR_FIRST, HDC1010_ADDR_LAST, found, max);
}

uint8_t HDC1010_ScanRange(uint8_t first, uint8_t last, uint8_t *found, uint8_t max)
{
    uint8_t addr;
    uint8_t n = 0u;

    if (last < first)
        return 0u;

    for (addr = first; addr <= last; addr++)
    {
        /* trials=2: 这条总线上 IsDeviceReady 单次会假报, 再问一次压掉毛刺 */
        if (HAL_I2C_IsDeviceReady(&hi2c2, (uint16_t)(addr << 1), 2u,
                                  HDC1010_TIMEOUT_MS) == HAL_OK)
        {
            if ((found != NULL) && (n < max))
                found[n] = addr;
            n++;
        }
        if (addr == 0xFFu)
            break;
    }
    return n;
}

void HDC1010_RawProbe(uint8_t addr7, HDC1010_Raw_t *out)
{
    static const uint8_t seq[HDC1010_RAW_STEPS][3] = {
        {0u, 0u, 0u},          /* 0: 直接读 2 字节 (CONFIG), 开机第一笔 */
        {0u, 0u, 0u},          /* 1: 不用 (IsDeviceReady) */
        {0x00u, 0x00u, 0u},    /* 2: 16bit 指针指向 0x00 (触发) */
        {0u, 0u, 0u},          /* 3: 读 4 字节 */
        {0u, 0u, 0u},          /* 4: 空等后读 4 字节 (由上层 sleep) */
        {0u, 0u, 0u},          /* 5: 读 2 字节 @0x00 */
        {0x02u, 0u, 0u},       /* 6: 写 1 字节 0x02 */
        {0u, 0u, 0u},          /* 7: 读 2 字节 */
    };
    static const uint8_t len[HDC1010_RAW_STEPS] = {0u, 0u, 2u, 0u, 0u, 0u, 1u, 0u};
    static const uint8_t rdlen[HDC1010_RAW_STEPS] = {2u, 0u, 0u, 4u, 4u, 2u, 0u, 2u};
    uint16_t dev = (uint16_t)(addr7 << 1);
    HAL_StatusTypeDef st;
    uint8_t k;

    if (out == NULL)
        return;
    memset(out, 0, sizeof(*out));

    for (k = 0u; k < HDC1010_RAW_STEPS; k++)
    {
        if (k == 1u)
        {
            st = HAL_I2C_IsDeviceReady(&hi2c2, dev, 1u, HDC1010_TIMEOUT_MS);
        }
        else if (rdlen[k] != 0u)
        {
            uint8_t n = rdlen[k];
            memset(out->buf, 0, sizeof(out->buf));
            st = HAL_I2C_Master_Receive(&hi2c2, dev, out->buf, n, HDC1010_TIMEOUT_MS);
            out->n = (st == HAL_OK) ? n : 0u;
        }
        else
        {
            st = HAL_I2C_Master_Transmit(&hi2c2, dev, (uint8_t *)seq[k],
                                         len[k], HDC1010_TIMEOUT_MS);
        }
        out->st[k] = (uint32_t)st;
        out->ec[k] = hi2c2.ErrorCode;
    }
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


