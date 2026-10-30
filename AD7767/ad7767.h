#ifndef AD7767_DRIVER_H
#define AD7767_DRIVER_H

#include "stm32f4xx_hal.h"
#include <stdint.h>

#define AD7767_CH_COUNT   3
#define AD7767_CH1        0
#define AD7767_CH2        1
#define AD7767_CH3        2
/* ---------- W2 采集管道（口径③：32 个触发事件 = 1 ms 窗口） ---------- */
#define AD7767_BLK_TRIG    32u   /* 每块的触发事件数 */
#define AD7767_FRAME_PTS   80u   /* 每帧点数 */
#define AD7767_CYC_PER_US  168u  /* SYSCLK 168 MHz -> 1 µs = 168 拍（仅用于显示换算） */

/* ---- CH1 触发源选择 (2026-10-21) ----
 * 1 = PG15/EXTI15 硬件下降沿触发（当前方案）:
 *       硬件前提: PG15 接 EXTI15; CH3 的 DRDY 改接 PE8(EXTI8) 以腾出 line15。
 *       三路全部"由各自器件的 DRDY 边沿触发", 相位与器件锁死, 不会再出现
 *       TIM6 与 TCXO 的 22.6ppm 拍频导致的 24bit 比特窗口错位。
 * 0 = TIM6 每 31.25us 轮询 + PG15 电平门控（旧方案, 仅作回退）:
 *       注意: 该方案下 CH3 必须回到 PA15/EXTI15 —— 硬件已改线时不要用这种方式。
 * 改动只影响"谁来触发读", 不改帧格式/口径③/点数。 */
#ifndef AD7767_CH1_USE_EXTI
#define AD7767_CH1_USE_EXTI  1
#endif

/* ---- CH3 与 CH1 共用一条 EXTI 的读法 (2026-10-23, 方案 C) ----
 * 背景: 三路时钟已同源(实测 DRDY 同步, LL=100%, skew p99=0);
 *       但 PG15(CH1) 与 PA15(CH3) 都只能映射到 EXTI line15,
 *       EXTI->EXTICR 一次只能选一个端口, 而 CH3 真正的 EXTI 脚 PE8 还没飞线。
 * 做法: line15 保持给 PG15, 在 CH1 的下降沿中断里**顺带读一次 CH3 的 SPI3**。
 *       CH3 自己的 EXTI(line8) 常关 —— PE8 上是 LED, 留着只会被噪声误触发。
 * 判据: 进入 CH1 中断时 CH3 的 DRDY 早已为低(实测 skew=0), 数据一定就绪。
 * 代价: CH1 的中断从读 1 路变成读 2 路, 约 8~11us; 可读窗口 30.76us, 余量约 2.8 倍。
 * 回退: 置 0 即回到"三路各自 EXTI"的行为(此时 CH3 必须先把 PE8 飞线做出来)。 */
#ifndef AD7767_CH3_SHARED_TRIGGER
#define AD7767_CH3_SHARED_TRIGGER  1
#endif

/* ---- 单触发读三路 (2026-10-26, 方案 B, 分支 one_sync_clk) ----
 * 背景: 三路 DRDY 已被硬件单源时钟锁死 —— sync 诊断实测 67 s 内
 *       LL=100.00%(2142207/2142207)、窗口漂移 0.00%、CH3 缺信号 0%。
 *       既然三路同时到达, 就没必要给两路各配一条中断。
 * 做法: 只保留 CH2/PH12 这一条 EXTI(line12, 三个引脚里最干净的),
 *       一次中断里按 CH2 -> CH1 -> CH3 顺序串行读三路 SPI3 字节。
 *       顺序理由: CH2 是本次触发的源, 窗口最新鲜; 另两路与它锁相, 仍在可读窗口内。
 * 收益: 中断 64k -> 32k 次/秒, CPU ≈52% -> ≈18%, 不依赖 PE8 飞线,
 *       三路在同一次中断内读取 -> 天然对齐。
 * 代价: 单次 ISR 从 8~11us 变到 ≈16us(窗口 30.76us, 余量 1.9 倍),
 *       且某一路 SPI 异常会拖累另两路; 切换后必须用 dwt 实测 + 长跑看 late/ready/timeout。
 * 配套: 置 1 时 InitAll() 会把 EXTI->IMR 只留 bit12(PH12), 关掉 bit15(PG15) 与 bit8(PE8),
 *       并把 CH3 的 DRDY 电平检查覆盖到 PA15(真实 DRDY 脚, 不是 LED 脚 PE8)。
 * 回退: 置 0 即回到方案 C(AD7767_CH3_SHARED_TRIGGER 生效)。 */
#ifndef AD7767_SINGLE_TRIGGER_3CH
#define AD7767_SINGLE_TRIGGER_3CH  1
#endif

/* ---- 坏值抑制参数 (2026-10-19 起, 2026-10-21 阈值改自适应) ----
 * 现象: CH1 读相位滑到 DRDY 更新边界时, 读出的 24bit 是"正确码的 1/2/8 位
 *       循环移位", 块值会跳到 ±8M LSB(台阶状), 而 late/ready 抓不到。
 *
 * AD7767_TRIM_MIN_CNT: 少于这么多样本就不剔极值。
 *
 * 【门限自适应】2026-10-21 实测教训: 固定 20k 在"安静的 10-19 数据"上正确
 * (干净段 |Δ| p99.9 只有 2.2k), 但把探头接到另一个源后真实 1ms 步进变大,
 * 于是几乎每块都被否决 -> 保持 100ms 才重锁 -> 输出变成"每 100ms 一跳"的
 * 台阶(实测 flat-frames 42/60、|Δ| p50=0)。所以改成按"实测步进"自动定标:
 *     thr = clamp(AD7767_OUTLIER_GAIN × EMA(|Δ| 已接受块), BASE, MAX)
 * 输入安静 -> 回落到 BASE(严, 和原来一样); 输入噪声大 -> 自动放大, 但封顶
 * MAX=1M —— 仍低于最小的人工伪影(k=8 字节旋转那档约 1.4M)。
 * AD7767_OUTLIER_WARMUP: 预热块数, 期间用 MAX 当门限先把噪声水平学出来
 *   (预热期仍然挡住 >MAX 的伪影, 所以不会把 EMA 教坏)。
 * AD7767_OUTLIER_AGREE / CONFIRM: 真正的保护在这里 —— 坏值是"台阶",
 *   实测只持续 6~66 块, 达不到 CONFIRM(100 块=100ms), 所以不会被误锁;
 *   真实跳变最迟 100ms 后跟上去。
 * AD7767_HOLD_FORCE: 兜底, 卡住超过 4s 强制重锁(防死锁)。 */
#define AD7767_TRIM_MIN_CNT      8u
#define AD7767_OUTLIER_LSB_BASE  20000
#define AD7767_OUTLIER_LSB_MAX   1000000
#define AD7767_OUTLIER_GAIN      8
#define AD7767_OUTLIER_WARMUP    32u
#define AD7767_OUTLIER_AGREE     50000
#define AD7767_OUTLIER_CONFIRM   100u
#define AD7767_HOLD_FORCE        4000u

/* ---- 输出位宽 (2026-10-22 新增) ----
 * 24 = AD7767 原生 24bit (默认, 之前的全部行为)
 * 19 = 旧单探头系统兼容模式: 把 1ms 块的 24bit 码值算术右移 5 位再送出去,
 *      与旧系统 CSV 的 raw 列完全同刻度 (旧文件本身就是 24bit>>5 的结果)。
 *
 * 【为什么移位只能放在"出口"而不能放在驱动内部】
 * 上面那组离群门门限 (LSB_BASE/MAX/AGREE) 是 24bit 量纲的, 是 2026-10-21
 * 反复踩坑调出来的 (固定 20k 会把 70% 的帧按成台阶)。如果把移位放进驱动,
 * 块值和门限一起缩小 32 倍 -> 门限相对信号变成 32 倍过严 -> 数据被按成
 * "每 100ms 一跳"的台阶, 这是实打实的坑。
 * 所以: 驱动内部(块平均/剔极值/离群门)全部保持 24bit, 只在"送出去"这一步
 * 缩一次。数据本身不受影响, 只是输出的码值刻度变了。
 *
 * 【代价, 必须知道】
 * 19bit 模式下 1 LSB = 32 * 0.596 uV = 19.07 uV, 量化分辨率差 32 倍;
 * 而且右移是"向下取整"(负数也向 -inf), 会引入一个 1 LSB 量级的截断台阶。
 * 这正是旧系统本底比新系统高的原因 —— 本测试就是为了复现这个行为。 */
#ifndef AD7767_STREAM_BITS
#define AD7767_STREAM_BITS  19
#endif
#define AD7767_STREAM_SHIFT  (24 - AD7767_STREAM_BITS)   /* 0(原生) 或 5(旧系统兼容) */

/* 移位用无符号右移实现: 负数的补码高位全是 1, 逻辑右移 = 算术右移(floor),
 * 但行为完全由标准定义, 不依赖"负数右移是算术的"这一实现定义行为。 */
static inline int32_t AD7767_ApplyStreamBits(int32_t v)
{
    return (AD7767_STREAM_SHIFT > 0)
         ? (int32_t)((uint32_t)v >> AD7767_STREAM_SHIFT)
         : v;
}

typedef enum {
    AD7767_OK = 0,
    AD7767_ERR_NOT_READY,   /* DRDY 未就绪 → 本次跳过（"宁少不错"，D-05） */
    AD7767_ERR_LATE,        /*读取数据过程中DRDY变高*/
    AD7767_ERR_TIMEOUT,     /* SPI 等待超时（DWT 计数） */
    AD7767_ERR_PARAM,       /* ch 越界 */
} AD7767_Status_t;


typedef struct {
    SPI_HandleTypeDef *spi;        /* &hspi1 / &hspi2 / &hspi3 */
    GPIO_TypeDef      *cs_port;    /* CS  = SPIx_NSS 引脚 */
    uint16_t           cs_pin;
    GPIO_TypeDef      *drdy_port;  /* PG15 / PH12 / PA15 */
    uint16_t           drdy_pin;
    GPIO_TypeDef      *sync_port;  /* PB7 / PD9 / PD1 */
    uint16_t           sync_pin;
} AD7767_Device_t;

typedef struct{
    volatile int32_t acc;   /**/
    volatile uint16_t cnt;
    volatile uint16_t trig_cnt;
    volatile int32_t block;
    volatile uint8_t block_rdy;
    volatile uint16_t idx;
    volatile uint32_t ok;
    volatile uint32_t err_ready;
    volatile uint32_t late;
    volatile uint32_t err_timeout;
    volatile uint32_t blk_drop;
    volatile uint32_t trig_total;
    volatile uint32_t skip;         /* CH1 专用: tick 落在 DRDY 高电平(t5)里 -> 本次不读 */
    volatile uint32_t blk_start_cyc;
    volatile uint32_t blk_dur_cyc;
    volatile uint32_t blk_dur_min;
    volatile uint32_t blk_dur_max;

    /* ---- 坏值抑制 (2026-10-19) ----
     * 背景: CH1 的读起点靠 TIM6 自由跑, 相位滑动到 DRDY 更新边界时,
     * 读出的 24bit 是"正确码的 1/2/8 位循环移位"(实测 ±8M LSB 的台阶),
     * 但读动作本身在窗口内完成 -> late/ready 都抓不到, 直接污染块平均。
     * 对策: ① 块内剔最大/最小各一个再平均(挡单点坏值);
     *       ② 块值跨块离群门(挡整块坏值) + err_outlier 计数。 */
    volatile int32_t  smin;         /* 本块样本最小值 (剔极值用) */
    volatile int32_t  smax;         /* 本块样本最大值 */
    volatile int32_t  blk_ref;      /* 当前认定的信号电平 */
    volatile int32_t  blk_cand;     /* 新电平候选 */
    volatile uint16_t cand_cnt;     /* 候选连续一致的块数 */
    volatile uint16_t hold_cnt;     /* 已连续否决的块数 (兜底 force 用) */
    volatile uint8_t  blk_ref_valid;/* blk_ref 是否已建立 */
    volatile uint32_t err_outlier;  /* 被离群门否决的块数 (块级, 非样本级) */
    volatile uint32_t ema_step;     /* 相邻块 |Δ| 的指数均值(只由已接受块更新) */
    volatile uint16_t ema_cnt;      /* 参与学习的块数, 用于预热判断 */

}AD7767_Ch_t;

/* ---- 三路 DRDY 同步性诊断 (2026-10-22) ------------------------------------
 * 目的: 验证"三路共用 CH3 时钟"之后, 三路 DRDY 是否真正同时到达。
 *
 * 【为什么只能读电平, 不能给三路各配中断】
 *   CH1(PG15) 与 CH3(硬件实际仍在 PA15) 只能映射到同一条 EXTI line15,
 *   EXTI->EXTICR 一次只能选一个端口; PE8 飞线未完成(LED 未拆)。
 *   故以 CH2(PH12/EXTI12) 的下降沿为唯一时间零点, 在中断里直接读另外两路 IDR。
 *   不改硬件、不改 .ioc、不动 CubeMX 生成文件。
 *
 * 【为什么必须分窗口统计】
 *   单次时差小不代表同源 —— 不同源在某一瞬间也可能恰好重合。
 *   22.6ppm 的频差会让相位每秒滑约 0.72 个完整周期(此前 TIM6 与 TCXO 的拍频
 *   就是这样, 约 1.4s 滑过 31.25us), 必然在"窗口之间"体现为全低占比变化。
 *   所以主证据是跨窗口漂移, 时差直方图只是辅助。 */
#define AD7767_SYNC_WIN_MAX     12u      /* 最多 12 个窗口 */
#define AD7767_SYNC_WIN_EDGES   160000u  /* 每窗口触发数 = 32k * 5s */
#define AD7767_SYNC_SKEW_MAX    16u      /* 时差直方图 16 档, 每档约 60ns */

typedef struct {
    uint32_t total_edges;                        /* 自启动以来触发总数 */
    uint32_t combo[4];                           /* bit1=CH1(PG15)已低, bit0=CH3(PA15)已低 */
    uint32_t skew1[AD7767_SYNC_SKEW_MAX];        /* CH1 首次变低的轮次 */
    uint32_t skew3[AD7767_SYNC_SKEW_MAX];        /* CH3 首次变低的轮次 */
    uint32_t no_ch1;                             /* 16 轮内 CH1 从未变低 */
    uint32_t no_ch3;                             /* 16 轮内 CH3 从未变低 -> 没接/没输出 */
    uint32_t win_ll[AD7767_SYNC_WIN_MAX];        /* 每窗口"两路都低"计数 */
    uint32_t win_edges;                          /* 当前窗口已累计触发数 */
    uint8_t  win_cnt;                            /* 已完成窗口数 */
} AD7767_SyncDiag_t;

/* 把 CH3 的 DRDY 脚配成输入上拉。默认 GPIOA/PIN15(硬件现状);
 * 以后把 DRDY 飞到 PE8 后, 只需在启动阶段调一次 SyncSetCh3Pin(GPIOE, GPIO_PIN_8)。 */
void AD7767_SyncInit(void);
void AD7767_SyncSetCh3Pin(GPIO_TypeDef *port, uint16_t pin);

/* 开始/停止诊断。Start 会清统计并把 EXTI->IMR 收窄到只留 PH12;
 * Stop 恢复 PG15/PE8 的 IMR 位并清 PR 残留。
 * 调用方(tcp_echoserver)必须先 w2_pipeline_pause(), 否则采集与诊断互相干扰。 */
void AD7767_SyncStart(void);
void AD7767_SyncStop(void);
uint8_t AD7767_SyncIsRunning(void);
const AD7767_SyncDiag_t *AD7767_SyncGet(void);

/* 完成一个 60ns 档 - 由时差直方图的下标换算成纳秒 (仅用于显示) */
#define AD7767_SYNC_TICK_NS     60u

void AD7767_InitAll(void);

/** 重新初始化(摘中断 -> InitAll -> 挂中断)，用于器件状态被打乱后现场恢复 */
void AD7767_Reinit(void);

/** 裸 SPI 读一个寄存器(不看 DRDY)。诊断用: 区分"芯片没活"与"只是 DRDY/MCLK 有问题"。
 *  返回 bit31..24=HAL返回, bit23..16=SPI->SR, bit15..8=读回字节, bit7..0=DRDY电平 */
uint32_t AD7767_ProbeSpi(uint8_t ch, uint8_t addr, uint8_t *out);
void AD7767_PowerDownAll(void);
void AD7767_Sync(uint8_t ch);
AD7767_Status_t AD7767_ReadRaw24(uint8_t ch, uint32_t *raw);
int32_t AD7767_Sign24(uint32_t raw);
int32_t AD7767_ToMicroVolt(uint32_t raw);
uint8_t AD7767_DrdyIsLow(uint8_t ch);

/* 覆盖某一路的"DRDY 电平检查"引脚(只影响电平判断, 不改它的 EXTI 配置)。
 * 用途: CH3 的 DRDY 硬件接在 PA15, 但 s_dev[CH3] 里登记的是 PE8;
 *       共享触发模式下必须让两处电平门控指向 PA15, 否则会被判成 NOT_READY。 */
void AD7767_SetDrdyPin(uint8_t ch, GPIO_TypeDef *port, uint16_t pin);

void AD7767_DwtInit(void);
uint32_t AD7767_NowCycles(void);
AD7767_Status_t AD7767_ReadRaw24Isr(uint8_t ch, uint32_t *raw);
void AD7767_OnDrdyPin(uint16_t gpio_pin);
void AD7767_Ch1TickIsr(void);
/* CH1 的读节拍源 TIM6 (31.25us): 裸寄存器配置, 不依赖 CubeMX 生成代码。
 * 命令路径要独占 SPI 时用 Stop/Start 成对关开。 */
void AD7767_Ch1TickStart(void);
void AD7767_Ch1TickStop(void);

/* 块到达回调: 每路每 1ms 出块时调用一次 (中断上下文, 必须短小)。
 * 上层(应用)用它把 24bit 数据点搬进自己的帧缓冲, 驱动不直接操作应用内存。 */
typedef void (*AD7767_BlockSink_t)(uint8_t ch, int32_t point);
void AD7767_SetBlockSink(AD7767_BlockSink_t sink);   /* 非 ISR 上下文配置一次 */

/* 清零统计计数 (ok/late/ready/timeout/blk_drop/trig_total/skip/块时长)。
 * 不动 acc/cnt/trig_cnt —— 那是正在累加的块, 清了会造出假数据点。 */
void AD7767_ResetStats(void);
const volatile AD7767_Ch_t *AD7767_GetCh(uint8_t ch);
/* 关/开 DRDY 的 EXTI 中断: 命令路径要独占 SPI 时用 (Step 5 起必要,
 * 否则命令读与 ISR 读会抢同一个窗口 -> 第二次读必得 0x000000)。 */
void AD7767_DrdyIrqSetEnable(uint8_t enable);

#endif