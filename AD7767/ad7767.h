#ifndef AD7767_DRIVER_H
#define AD7767_DRIVER_H

#include "stm32f4xx_hal.h"
#include <stdint.h>

#define AD7767_CH_COUNT   3
#define AD7767_CH1        0
#define AD7767_CH2        1
#define AD7767_CH3        2
/* ---------- W2 采集管道（口径③：每个块由 AD7767_BLK_TRIG 个触发事件平均） ----------
 * 2026-12-14: 32 -> 24。24 点 @32kSPS = 0.75ms; 送 FIFO 的节奏由 TIM6 以
 * 1ms 固定周期搬运, 与出块周期解耦 (见 tcp_echoserver.c 的 block_latch). */
#define AD7767_BLK_TRIG    24u   /* 每块的触发事件数 (24 点 = 0.75ms @32kSPS) */
#define AD7767_FRAME_PTS   80u   /* 每帧点数 */
#define AD7767_CYC_PER_US  168u  /* SYSCLK 168 MHz -> 1 µs = 168 拍（仅用于显示换算） */

/* ---- 触发架构 (2026-12-03 定案, 已固化为"三路各自 EXTI") ----
 * 硬件: CH1=PG10(EXTI10) / CH2=PH12(EXTI12) / CH3=PA15(EXTI15),
 *       三条互不冲突的中断线, 均配成 GPIO_MODE_IT_FALLING + PULLUP
 *       (由 CubeMX 生成, 见 Core/Src/gpio.c, 以 .ioc 为唯一权威源)。
 * 做法: 每个通道在自己的 DRDY 下降沿进中断, 只读自己那一路的 SPI。
 *
 * 【为什么不沿用历史方案】旧板 PG15 与 PA15 抢同一条 line15, 曾先后用过
 *   "CH1 中断里顺带读 CH3"(方案 C) 与 "只留 CH2 一条中断串行读三路"(方案 B)。
 *   新板三线分开后前提消失; 更关键的是实测本板三路 DRDY **并非同源锁相**
 *   (sync 诊断: LL=88.09%, 跨窗口 drift=0.45%), 而单触发方案依赖"三路同时到达"。
 *   实测后果: CH1 ready+late 3.4%、CH3 2.7%(CH2 作为触发源为 0),
 *   并出现 7.6 秒连续坏值段(7762 点漏进数据流)。改为各自触发后全部归零。
 *   历史实现保留在 baseline_v2.0.0-sync/ 快照中, 供将来"真正单时钟锁相"时参考。 */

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

/* ---- 块值处理开关 (2026-12-11 新增) ----
 * 1 = 剔极值 + 自适应离群门 (原逻辑)
 * 0 = 不做任何处理: 块值 = 本块所有成功读数的算术平均
 *
 * 【为什么加这个开关】2026-12-10 三份 60 s 数据实测: 相邻块最大跳变只有 9 LSB,
 *   远低于离群门下限 20000 LSB -> 门一次都没触发; 块值 sigma(4~12 LSB) 乘 sqrt(30)
 *   正好等于 ADC 单点本底(20~67 LSB), 说明 32 点平均只是在做 sqrt(30) 降噪。
 *   置 0 后输出即"纯平均", 用来做对照: 若低频成分在 0/1 两种配置下幅度一致,
 *   就证明它来自采集侧而不是本函数的处理。
 *
 * 【置 0 时的可观测差异】blk_ref / ema_step / cand_cnt / hold_cnt / err_outlier
 *   全部不再更新, 所以 0x1A 统计里 err_outlier 恒为 0 属预期, 不是故障。
 *
 * 【注意】本开关只关"块内剔极值"与"跨块离群门", 不动 32 点平均本身 ——
 *   每 1 ms 只出 1 个值是由帧结构(每帧每通道 80 点、12.5 fps)决定的,
 *   真要保留每个原始码需要改帧格式与带宽, 不在本开关范围内。 */
#ifndef AD7767_BLOCK_PROCESS
#define AD7767_BLOCK_PROCESS     0
#endif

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

/* ---- 收块口径 (2026-12-09 引入统一时基, 2026-12-14 切回逐路收块做对照) ----
 * 0 = 逐路收块: 每路各数自己的 AD7767_BLK_TRIG 个触发事件收块 (当前生效)
 * 1 = 统一时基: 只让主路(CH2)的触发事件计数, 满 AD7767_BLK_TRIG 次时一次性为三路收块。
 *
 * 为什么要做: 三片 AD7767 各用自己的晶振, ODR 相差约 14 ppm -> 每 2.23 s
 * 相对滑过一个采样点, 表现为 0.44 Hz 基频 + 0.87 Hz 二次谐波的差模锯齿。
 * 旧行为下三路各自按自己的 ODR 收块, 块边界相对滑动; 统一时基后三路块边界
 * 严格对齐, 差分伪影应当消失 (单时钟采集的实验已证伪"外部机械扰动"归因)。
 *
 * 回退: 改成 1 重编译即恢复 2026-12-09 的统一时基逻辑。
 * 备份: DP83848/_backup_20261209/ 与 git branch backup/unified_timebase_20261209 */
#ifndef AD7767_UNIFIED_TIMEBASE
#define AD7767_UNIFIED_TIMEBASE  0
#endif
/* 统一时基的主路定义在下面 AD7767_POWERED_CH_MASK 之后: 主路必须是"被唤醒"的
 * 通道, 依赖档位宏。主路掉电时 account_trigger 会为所有通道提前返回 -> 1ms 块
 * 永不产生, 一帧都发不出去 (2026-12-11)。 */


/* ---- 掉电器件实验 (2026-12-09): 只唤醒部分 AD7767 ----
 * 0 = 三片全开 (原始行为)
 * 1 = 只唤醒 CH2, CH1/CH3 的 SYNC/PD 保持低 -> 掉电不转换
 *     (2026-12-10 起: 未唤醒通道的 SPI 外设也彻底关闭 —— InitAll 里
 *      HAL_SPI_DeInit 关时钟, SCK/MISO/MOSI 引脚回复位态, 见 ad7767.c)
 * 2 = 只唤醒 CH1 + CH2, CH3 掉电 (2026-12-10 第二轮: 加路阶梯第 2 步, SPI3 外设彻底关闭)
 * 3 = 只唤醒 CH2 + CH3, CH1 掉电 (2026-12-10 晚: SPI1 外设彻底关闭)
 * 4 = 只唤醒 CH1, CH2/CH3 掉电 (2026-12-11 新增, SPI2/SPI3 关闭)
 * 5 = 只唤醒 CH3, CH1/CH2 掉电 (2026-12-11 新增, SPI1/SPI2 关闭)
 * 未唤醒的器件: EXTI line 屏蔽, SPI 时钟关闭, 上位机数据区填 0, 帧格式/帧率不变。
 * 回退: 改成 0 重编译即可。 */
#ifndef AD7767_POWERED_CH_MASK
#define AD7767_POWERED_CH_MASK  0   /* 2026-12-15: 三路全上电转换; 只传输 CH1 由 COLLECT_CH_MASK=4 决定 */
#endif

/* 通道是否被唤醒: 统一用这个宏判断, 不要自己写 (MASK >> ch) —— MASK 是"档位
 * 枚举"语义 (1=只CH2, 2=CH1+CH2), 不是位掩码, 两种解释会互串 (2026-12-10 实测:
 * 按位掩码解释把 SPI2 关了, CH2 100% err_timeout, 0 帧输出)。
 * InitAll / IMR / 组帧 / ProbeSpi 的所有判断都必须走本宏。 */
#if (AD7767_POWERED_CH_MASK == 1U)
#define AD7767_CH_POWERED(ch)   ((ch) == AD7767_CH2)
#elif (AD7767_POWERED_CH_MASK == 2U)
#define AD7767_CH_POWERED(ch)   ((ch) == AD7767_CH1 || (ch) == AD7767_CH2)
#elif (AD7767_POWERED_CH_MASK == 3U)
#define AD7767_CH_POWERED(ch)   ((ch) == AD7767_CH2 || (ch) == AD7767_CH3)
#elif (AD7767_POWERED_CH_MASK == 4U)
#define AD7767_CH_POWERED(ch)   ((ch) == AD7767_CH1)
#elif (AD7767_POWERED_CH_MASK == 5U)
#define AD7767_CH_POWERED(ch)   ((ch) == AD7767_CH3)
#else
#define AD7767_CH_POWERED(ch)   1
#endif

/* ---- 数据收集档位 (2026-12-15): 与"是否上电转换"解耦 ----
 * 器件全部照常转换(POWERED_CH_MASK=0), 但只有被"收集"的通道把块值送进锁定/组包链路。
 * 目的: 对照实验"三片都转换 vs 只收一路数据", 判断 0.47Hz 是数据域还是模拟域引入。
 * 档位枚举语义同 POWERED_CH_MASK (不是位掩码!): 1=只CH2, 2=CH1+CH2, 3=CH2+CH3,
 *   4=只CH1, 5=只CH3, 0=全收。非收集通道的 DRDY/SPI 读/24点平均照常执行,
 *   只是 close_block 的结果不投递给应用(帧内该通道填 0)。
 * 回退: 改成 0 即恢复三路全收。 */
#ifndef AD7767_COLLECT_CH_MASK
#define AD7767_COLLECT_CH_MASK  4   /* 2026-12-15: 只收 CH1; CH2/3 是否转换由 POWERED_CH_MASK 决定 */
#endif
#if (AD7767_COLLECT_CH_MASK == 1U)
#define AD7767_CH_COLLECT(ch)   ((ch) == AD7767_CH2)
#elif (AD7767_COLLECT_CH_MASK == 2U)
#define AD7767_CH_COLLECT(ch)   ((ch) == AD7767_CH1 || (ch) == AD7767_CH2)
#elif (AD7767_COLLECT_CH_MASK == 3U)
#define AD7767_CH_COLLECT(ch)   ((ch) == AD7767_CH2 || (ch) == AD7767_CH3)
#elif (AD7767_COLLECT_CH_MASK == 4U)
#define AD7767_CH_COLLECT(ch)   ((ch) == AD7767_CH1)
#elif (AD7767_COLLECT_CH_MASK == 5U)
#define AD7767_CH_COLLECT(ch)   ((ch) == AD7767_CH3)
#else
#define AD7767_CH_COLLECT(ch)   1
#endif

/* 统一时基的主路: 必须是"被唤醒"的通道。0/1/2/3 四档都含 CH2, 沿用 CH2
 * (PH12/EXTI12, 新板上 late=0 最干净); 单通道档位下主路跟着该通道走。
 * 若主路落在掉电通道上, account_trigger 会对每路提前 return -> 没有任何通道
 * 计数 -> 1ms 块永不产生 -> w2_point_cnt 不涨 -> 100ms 后 stream_stalled,
 * 表现为"一帧都没有"(2026-12-11)。 */
#if (AD7767_POWERED_CH_MASK == 4U)
#define AD7767_TIMEBASE_MASTER_CH  AD7767_CH1
#elif (AD7767_POWERED_CH_MASK == 5U)
#define AD7767_TIMEBASE_MASTER_CH  AD7767_CH3
#else
#define AD7767_TIMEBASE_MASTER_CH  AD7767_CH2
#endif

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
    volatile uint32_t skip;         /* 恒为 0。保留仅为 0x1A 统计帧的协议兼容
                                     * (旧 TIM6 轮询路径才会累加; 三路 EXTI 下永不发生) */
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

/* 诊断初始化: 只使能 GPIOA/GPIOE 时钟, **不重配引脚模式**
 * (三路 DRDY 的输入/上拉/EXTI 全部由 CubeMX 生成的 gpio.c 负责)。
 * CH3 的诊断引脚固定 PA15, 由 s_sync_ch3_port/pin 的静态初值给出。 */
void AD7767_SyncInit(void);

/* 开始/停止诊断。Start 会清统计并把 EXTI->IMR 收窄到只留 PH12;
 * Stop 恢复 CH1/CH3 的 IMR 位并清 PR 残留。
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

void AD7767_DwtInit(void);
uint32_t AD7767_NowCycles(void);
AD7767_Status_t AD7767_ReadRaw24Isr(uint8_t ch, uint32_t *raw);
void AD7767_OnDrdyPin(uint16_t gpio_pin);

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