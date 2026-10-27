/**
 * @file    hdc1010.h
 * @brief   TI HDC1010 / HDC1080 温湿度传感器驱动 (I2C2, PF0=SDA / PF1=SCL)
 *
 * 硬件事实 (按《三探头高精度版本_2026.8.17》原理图第 6 页走线级核实):
 *   - U21 = HDC1010YPAT, 挂在 I2C2 上, 与 MCU 同 +3V3 供电
 *   - I2C_SCL / I2C_SDA 各有 10k 上拉到 +3V3 (R80 / R231)
 *   - ADR0 与 ADR1 短接后接 GND  ->  7bit 从机地址 = 0x40
 *   - DRDYN (数据就绪输出) 接网络 MCU_HDC -> MCU PF2; 该网络板上无外部上拉
 *
 * 【为什么 I2C 只能跑 100 kHz】
 * 板上上拉是 10k, 总线电容按 50~100 pF 估, 上升时间
 * tr ≈ 0.8473 * Rp * Cb ≈ 0.42~0.85 us, 已超过 I2C fast-mode(400 kHz) 允许的
 * 300 ns, 但远小于 standard-mode(100 kHz) 的 1000 ns。所以 400 kHz 在本板不合规,
 * 100 kHz 是唯一正确选择 (i2c.c 生成的也正是 100 kHz)。
 *
 * 【本期是"软件时钟"方案】
 * 不占用任何硬件定时器, 也不依赖 DRDYN: 器件工作在连续转换模式自行按 11.25 Hz
 * 转换, 固件只在主循环里用 HAL_GetTick() 这个 1 ms 软时钟做节流, 每 40 ms
 * 读一次 4 字节结果。好处是主循环零长阻塞 (读 4 字节约 0.45 ms),
 * 且温湿度与 AD7767 采集链路完全解耦。
 * 代价是读数最多滞后约 1 帧 (器件 88.9 ms vs 帧 80 ms) —— 对"供上位机参考
 * 环境温湿度"这个定位完全可接受。
 */
#ifndef HDC1010_DRIVER_H
#define HDC1010_DRIVER_H

#include <stdint.h>

/* -------------------------------------------------------------------------- */
/*  配置                                                                      */
/* -------------------------------------------------------------------------- */

/* 7bit 从机地址 = 0x40 + (ADR1 << 1) + ADR0
 *
 * 原理图上 U21 的 ADR0/ADR1 短接后接 GND -> 0x40。
 * 2026-10-27 上板实测确认：**0x40 才是能读写的真地址**（`hdcreg` 在该地址能读到
 * CONFIG=0x2000）。期间 0x41 曾回过一次假 ACK（IsDeviceReady 在这条总线上不可靠）。
 *
 * Init() 仍会按候选表逐个试（写配置+回读校验），换板/改板后不用改代码。 */
#define HDC1010_ADDR_7BIT        0x40u
#define HDC1010_ADDR_FIRST       0x40u      /* 扫描范围 0x40..0x44 */
#define HDC1010_ADDR_LAST        0x44u

/* 寄存器指针 (16bit, 大端传输) */
#define HDC1010_REG_TEMP         0x00u      /* 温度结果; 写该地址=触发一次测量 */
#define HDC1010_REG_HUMI         0x01u      /* 湿度结果; 写该地址=触发一次测量 */
#define HDC1010_REG_CFG          0x02u      /* 配置寄存器 (R/W) */
#define HDC1010_REG_STATUS       0x03u      /* 状态寄存器 (只读) */

/* 配置寄存器位定义 (HDC1010/HDC1080 家族的口径, 上板时由回读校验兜底) :
 *   bit15 RST   软件复位 (0=正常)
 *   bit14 HEAT  片上加热器 (0=关)
 *   bit13 MODE  0=单次测量, 1=连续转换
 *   bit12 TRES  0=14bit 温度, 1=11bit 温度
 *   bit11 HRES  0=14bit 湿度, 1=11bit 湿度
 * 连续模式 + 14bit 温度 + 14bit 湿度 + 加热器关 = 0x2000
 * 单次模式同分辨率 = 0x0000 (写温度寄存器才触发) */
#define HDC1010_CFG_CONTINUOUS   0x2000u
#define HDC1010_CFG_SINGLE       0x0000u

/* 编译开关: 1 = 单次模式 (每帧触发一次并等待转换), 0 = 连续模式
 *
 * **2026-10-27 上板实测后固定为单次模式 (1)**：这颗片子在本板上写 0x2000(bit13=1)
 * 之后所有"触发/读结果"全部 NACK，只有读 CONFIG 还能通（回读到 0x2000）。
 * 把 bit13 清 0 写回去才恢复正常 —— 所以 bit13 在本器件上应视为"复位/停止"而非
 * 数据手册里的连续模式位。CFG 一律用 0x0000: 不复位、单次、14bit T + 14bit RH、加热关。 */
#ifndef HDC1010_MODE_SINGLE
#define HDC1010_MODE_SINGLE      1
#endif

/* 编译开关: 1 = 启用 DRDYN(PF2) 边沿检测来对齐读数时刻, 0 = 不依赖 DRDY (默认)
 * 本期不做: 连续模式 + 软时钟轮询已经够用, 引 EXTI 只会增加复杂度。
 * 注意 PF2 在固件里必须配成 GPIO_Input + 内部上拉 (原理图上它是器件的输出脚)。 */
#ifndef HDC1010_USE_DRDY
#define HDC1010_USE_DRDY         0
#endif

/* 编译开关: 1 = 连续 3 次 HAL_BUSY 后做一次总线恢复 (9 个 SCL 脉冲 + STOP) */
#ifndef HDC1010_BUS_RECOVER
#define HDC1010_BUS_RECOVER      1
#endif

#define HDC1010_CFG_VALUE        (HDC1010_MODE_SINGLE ? HDC1010_CFG_SINGLE : HDC1010_CFG_CONTINUOUS)

#define HDC1010_POLL_MS          40u        /* 软时钟轮询周期 (触发→读两阶段共用) */
#define HDC1010_CONV_MS          25u        /* 单次转换等待: 14bit+14bit 典型 15.9 ms, 留 1.5 倍余量 */
#define HDC1010_RETRY_MS         1000u      /* 连续失败后的重试周期, 避免超时拖累主循环 */
#define HDC1010_TIMEOUT_MS       10u        /* 单次 I2C 超时 (读 4 字节实际约 0.45 ms) */
#define HDC1010_SMOOTH_N         4u         /* 滑动平均点数 (沿用旧工程 SMOOTH_TEMP_NUMBER) */
#define HDC1010_STALE_MS         5000u      /* 超过这个时间没读到新值就认为数据过期 */
#define HDC1010_FAIL_BACKOFF     3u         /* 连续失败多少次后进入 1 s 退避 */

/* 帧内"无效"哨兵: 故意取超量程值, 上位机按超量程即可判定, 不必新增标志位
 *   温度 0x7FFF = +327.67 °C  (HDC1010 物理量程只有 -40~+125 °C)
 *   湿度 0xFFFF = 655.35 %RH  (物理量程只有 0~100 %RH) */
#define HDC1010_TEMP_INVALID     ((int16_t)0x7FFF)
#define HDC1010_HUMI_INVALID     ((uint16_t)0xFFFF)

/* 物理量程 (0.01 单位), 用于结果合理性判断 */
#define HDC1010_TEMP_MIN_C01     (-4000)
#define HDC1010_TEMP_MAX_C01     (12500)
#define HDC1010_HUMI_MAX_01      (10000u)

/* -------------------------------------------------------------------------- */
/*  类型                                                                      */
/* -------------------------------------------------------------------------- */

typedef enum {
    HDC1010_OK = 0,
    HDC1010_ERR_NOT_FOUND,   /* 地址无应答 (器件不在 / 地址不对) */
    HDC1010_ERR_IO,          /* I2C 读写失败或超时 */
    HDC1010_ERR_CONFIG,      /* CONFIG 写入后回读不一致 */
    HDC1010_ERR_PARAM,       /* 参数越界 */
} HDC1010_Status_t;

typedef struct {
    int16_t  temp_c01;   /* 温度, 0.01 °C, 有效 -4000..12500 */
    uint16_t rh01;       /* 湿度, 0.01 %RH, 有效 0..10000 */
    int16_t  temp_raw;   /* 温度原始码 (调试用) */
    uint16_t rh_raw;     /* 湿度原始码 (调试用) */
    uint8_t  valid;      /* 1 = 至少成功读到过一次有效值 */
    uint8_t  online;     /* 1 = 最近一次读成功 */
    uint8_t  addr;       /* 实际使用的 7bit 地址 */
    uint8_t  fail_consec;/* 连续失败次数 */
    uint32_t age_ms;     /* 距上次成功读的时间 (ms) */
    uint32_t err_cnt;    /* 累计 I2C 失败次数 */
    uint32_t ok_cnt;     /* 累计成功次数 */
} HDC1010_Data_t;

/* 诊断快照: 现场排查"到底是 ACK 失败、读失败、还是配置没生效"用 */
typedef struct {
    uint32_t wr_hal;     /* 最近一次寄存器写的 HAL 返回值 (0=HAL_OK) */
    uint32_t wr_err;     /* 该次调用后的 hi2c2.ErrorCode */
    uint32_t rd_hal;     /* 最近一次寄存器读的 HAL 返回值 */
    uint32_t rd_err;     /* 该次调用后的 hi2c2.ErrorCode */
    uint16_t cfg_rd;     /* CONFIG 回读值 */
    uint8_t  addr;       /* 实际使用的地址 */
} HDC1010_Diag_t;

/* -------------------------------------------------------------------------- */
/*  接口                                                                      */
/* -------------------------------------------------------------------------- */

/** 初始化: 配 CONFIG 并回读校验。失败不会阻塞, 只把状态记进缓存 (离线可自愈) */
HDC1010_Status_t HDC1010_Init(void);

/** 立即读一次 (单次模式下内部会等转换)。成功则更新缓存并做滑动平均 */
HDC1010_Status_t HDC1010_Read(HDC1010_Data_t *out);

/** 软时钟轮询: 由主循环每圈调用, 内部按 HDC1010_POLL_MS 节流 + 失败退避 */
void HDC1010_Poll(void);

/** 取缓存快照 (只读, 不产生 I2C 流量) */
void HDC1010_GetLatest(HDC1010_Data_t *out);

/** 取诊断快照 (最近一次读写返回码 + CONFIG 回读值), 不产生 I2C 流量 */
void HDC1010_GetDiag(HDC1010_Diag_t *out);

/* 原始时序探针: 用来区分"寄存器指针宽度不对"还是"这压根不是 I2C 器件"。
 * 每步记录 HAL 返回值与 ErrorCode, 由 hdcreg 命令打印。
 * 步骤: 0=IsDeviceReady 1=写{02,20,00} 2=写{02} 3=写{02,20}
 *       4=写{00,00} 5=读4B 6=写{00} 7=读4B */
#define HDC1010_RAW_STEPS  8u
typedef struct {
    uint32_t st[HDC1010_RAW_STEPS];   /* HAL 返回值 */
    uint32_t ec[HDC1010_RAW_STEPS];   /* ErrorCode */
    uint8_t  buf[4];                  /* 最后一次读到的数据 */
    uint8_t  n;                       /* 最后一次读到的字节数 */
} HDC1010_Raw_t;

void HDC1010_RawProbe(uint8_t addr7, HDC1010_Raw_t *out);

/** 扫描 0x40..0x44, 返回找到的个数, 并把有应答的地址写进 found[] */
uint8_t HDC1010_Scan(uint8_t *found, uint8_t max);

/** 扫描任意网段 [first, last] (现场排查用: 全 0x08..0x77 看总线上到底有谁) */
uint8_t HDC1010_ScanRange(uint8_t first, uint8_t last, uint8_t *found, uint8_t max);

/** 自检: 重新读 CONFIG 并与期望值比对 (不触发测量, 不更新温湿度缓存) */
HDC1010_Status_t HDC1010_SelfTest(void);

/** 软件复位器件 (写 CONFIG 的 RST 位) 并重新配置 */
HDC1010_Status_t HDC1010_Reset(void);

#endif /* HDC1010_DRIVER_H */
