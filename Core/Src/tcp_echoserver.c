/**
 * Copyright (c) 2001-2004 Swedish Institute of Computer Science.
 * All rights reserved.
 *
 * This file is part of the lwIP TCP/IP stack.
 * Christiaan Simons rewrote this file to get a more stable echo application.
 */
 /* This file was modified by ST */


#include "lwip/debug.h"
#include "lwip/stats.h"
#include "lwip/tcp.h"
#include <stdint.h>
#include <string.h>
#include <stdio.h>
#include <ctype.h>
#include "main.h"
#include "pbuf.h"
#include "spi.h"
#include "tim.h"
#include "net_config.h"
#include "boot_request.h"
#include "ad7767.h"
#include "hdc1010.h"
#include "hall_io.h"

#if LWIP_TCP

/* -------------------------------------------------------------------------- */
/* 协议常量                                                                   */
/* -------------------------------------------------------------------------- */
#define TCP_ECHO_PORT             1030

/* 二进制帧标记 */
#define FRAME_SOF                 0x02    /* Start of Frame */
#define FRAME_EOF1                0xDD    /* End of Frame byte 1 */
#define FRAME_EOF2                0xAA    /* End of Frame byte 2 */
#define FRAME_LEN                 8       /* 命令帧固定 8 字节 */

/* 命令码 */
#define CMD_START_STREAM          0x05    /* 开始发送 738B 数据帧 */
#define CMD_STOP_STREAM           0x06    /* 停止发送数据帧 */
#define CMD_READ_VERSION          0x07    /* 读版本号 */
#define CMD_HEALTH_CHECK          0x08    /* 健康监测 (温湿度 + 老 ADC 字段) */
#define CMD_LIST_IP               0x09    /* 读 IP 列表 */
#define CMD_SELECT_IP             0x0A    /* 选择列表项并切换本机 IP */
#define CMD_RESTORE_DEFAULT_IP    0x0B    /* 恢复列表第 0 项为当前 IP */
#define CMD_ENTER_BOOTLOADER      0x0C    /* 进入 IAP Bootloader */
#define CMD_W2_STATS              0x1A    /* W2 采集统计 (0x08 已被健康检测占用) */

/* 0x1A 响应帧布局 (共 141 字节, 多字节字段一律大端):
 *   [0]      0x02
 *   [1]      0x01
 *   [2]      0x1A              命令回显
 *   [3]      序号 (每帧 +1)
 *   [4..7]   已发送帧数
 *   [8..11]  丢帧数 (tcp_write 失败)
 *   [12]     断流标志 0/1
 *   [13..15] 保留 0
 *   [16..]   3 个通道记录, 每通道 44 字节 = 11 个 uint32:
 *            trig_total, ok, late, err_ready, err_timeout,
 *            blk_drop, skip, blk_dur_cyc, blk_dur_min, blk_dur_max, err_outlier
 *   [148]    校验和 = sum([0..147]) & 0xFF
 *   [149..152] AD DA DD AA
 * 请求: 02 01 1A P3 00 00 DD AA, P3=0x01 表示"先清零统计再返回"。
 *
 * 版本兼容: 2026-10-19 起每通道由 40B 扩到 44B(新增 err_outlier), 整帧
 * 141B -> 153B。上位机按帧长区分: 141 = 旧固件(无 err_outlier), 153 = 新固件。 */
#define W2_STATS_HDR_LEN          16u
#define W2_STATS_CH_LEN           44u
#define W2_STATS_BODY_LEN         (W2_STATS_HDR_LEN + W2_STATS_CH_LEN * 3u)  /* 148 */
#define W2_STATS_FRAME_LEN        (W2_STATS_BODY_LEN + 1u + 4u)              /* 153 */

/* 版本号 — 允许不同 slot 构建用 -D 覆盖以区分 A/B/C */
#ifndef FW_VERSION_MAJOR
#define FW_VERSION_MAJOR          1
#endif
#ifndef FW_VERSION_MINOR
#define FW_VERSION_MINOR          0
#endif
#ifndef FW_VERSION_PATCH
#define FW_VERSION_PATCH          0
#endif

/* 健康监测参数 */
#define HEALTH_RESP_LEN           26

/* -------------------------------------------------------------------------- */
/*  W2 采集管道 -> 738 字节帧 (W3.1)                                           */
/* -------------------------------------------------------------------------- */
#define SPI_SAMPLE_NUM           80    /* 每帧每通道 80 点 (1 ms/点) */
#define SPI_CHAN_NUM             3     /* 3 路 AD7767 */

#define PKT_HDR_LEN              7     /* 帧头: 0x02 0x01 0x25 0x41 0x42 0x43 0x44 ("ABCD") */
#define PKT_CH_BYTES             (SPI_SAMPLE_NUM * 3)                /* 每通道 240 B: 24bit 大端 */
#define PKT_DATA_LEN             (PKT_CH_BYTES * SPI_CHAN_NUM)       /* 720 B */
#define PKT_FRAME_LEN            (PKT_HDR_LEN + PKT_DATA_LEN + 11)   /* 7+720+2+2+2+1+4 = 738 */
#define PKT_TAIL_OFS             (PKT_HDR_LEN + PKT_DATA_LEN)        /* 帧尾起点 727 */
#define PKT_CRC_OFS              (PKT_TAIL_OFS + 6)                  /* CRC 偏移 733 */

/* 断流判据: 任一路连续 100 ms 没有新点 -> stream_stalled, 不发半帧 */
#define W2_STALL_CYC             (AD7767_CYC_PER_US * 100000u)

/* 每通道 FIFO 深度 = 4 帧 (320 ms)。为什么需要它(而不是"帧内 idx 满 80 就等主循环"):
 * 主循环从"三路都满"到真正来取会晚几毫秒, 若此时新点直接丢弃, 每帧就要多等这几毫秒
 * -> 实测帧间隔 85ms、帧率 11.7fps 且丢 6% 的点 (2 帧深度时仍有 ~2.5% 的点丢在
 *    TCP 发送缓冲背压期间)。4 帧深度可吸收windows 端延迟 ACK 造成的数百 ms 停顿。 */
#define CH_FIFO_PTS              320u

/* 单缓冲即可: tcp_write() 带 TCP_WRITE_FLAG_COPY, 拷进 pbuf 后原缓冲立刻可复用 */
static uint8_t           stream_frame[PKT_FRAME_LEN];
static volatile uint8_t  stream_enabled;
static volatile uint32_t stream_drop_cnt;      /* 累计丢帧数 */
static volatile uint32_t stream_drop_consec;   /* 连续丢帧数 */
static volatile uint8_t  stream_stalled;       /* 断流标志 */
static volatile uint32_t w2_frame_cnt;         /* 累计成功发送的帧数 (0x1A 上报) */
/* CH3 缺数据时仍发出的帧数 (2026-10-23 降级模式)。
 * 用来区分"三路齐全"与"CH3 全 0"两种情况, 否则上位机看到 CH3 一条直线
 * 无法判断是信号真的为 0 还是根本没采到。 */
static volatile uint32_t stream_ch3_miss;

/* 每通道点队列: ISR 推入 3 字节样本, 主循环取走 80 个组帧。
 * ch_wr/ch_rd 是单调递增的计数, 用 (wr - rd) 的 uint16 无符号差表示"在queue里的点数",
 * 这样满/空不会混淆。 */
static uint8_t           ch_fifo[SPI_CHAN_NUM][CH_FIFO_PTS][3];
static volatile uint16_t ch_wr[SPI_CHAN_NUM];
static volatile uint16_t ch_rd[SPI_CHAN_NUM];
static volatile uint32_t w2_point_cnt;         /* 累计写入点数, 仅用于断流探测 */
static uint32_t          w2_last_cnt;
static uint32_t          w2_last_cyc;

/* ---- 单槽块值锁存 (2026-12-14) ----
 * 中断里 24 点平均算完就把块值写进本通道的锁存位(新值覆盖旧值), 不再直接推 FIFO。
 * TIM6 以固定 1ms 周期把锁存位搬进 ch_fifo —— 搬运节拍与 ADC 出块周期(0.75ms)解耦。
 * 24 点@32kSPS=0.75ms < 1ms, 故约 25% 的平均结果会被下一个覆盖, 这是"锁存覆盖"口径的
 * 预期代价(领导方案要求的可接受行为)。移位在写入本锁存位之前完成, 保持唯一出口。 */
static volatile int32_t block_latch[SPI_CHAN_NUM];
static volatile uint8_t w2_due;                /* TIM6 置 1, 主循环清 0 */

static uint16_t spi_pkg_index;                  /* 包序号 (递增) */
static uint8_t  health_check_index;             /* 健康监测序号 (递增) */ 

/* TIM7 句柄由 CubeMX 在 tim.c 中定义并初始化 (MX_TIM7_Init)，此处通过 tim.h 引入全局 htim7 */

/* -------------------------------------------------------------------------- */
/* 数据结构                                                                   */
/* -------------------------------------------------------------------------- */

static struct tcp_pcb *tcp_echoserver_pcb;

/* ECHO protocol states */
enum tcp_echoserver_states
{
  ES_NONE = 0,
  ES_ACCEPTED,
  ES_RECEIVED,
  ES_CLOSING
};

/* structure for maintaining connection infos */
struct tcp_echoserver_struct
{
  u8_t state;             /* current connection state */
  u8_t retries;
  struct tcp_pcb *pcb;    /* pointer on the current tcp_pcb */
  struct pbuf *p;         /* pointer on the received/to be transmitted pbuf */
  uint8_t streaming;      /* 1 = 此连接正在流式发送 SPI 数据 */
  uint8_t pending_ip_switch;  /* ACK 发完后要切换的 IP index (0xFF=无, 否则是 idx) */
};

/* 全局指针: 指向当前正在流式发送的连接 */
static struct tcp_echoserver_struct *tcp_echoserver_stream_es;

/* -------------------------------------------------------------------------- */
/* 函数声明                                                                   */
/* -------------------------------------------------------------------------- */
static err_t tcp_echoserver_accept(void *arg, struct tcp_pcb *newpcb, err_t err);
static err_t tcp_echoserver_recv(void *arg, struct tcp_pcb *tpcb, struct pbuf *p, err_t err);
static void tcp_echoserver_error(void *arg, err_t err);
static err_t tcp_echoserver_poll(void *arg, struct tcp_pcb *tpcb);
static err_t tcp_echoserver_sent(void *arg, struct tcp_pcb *tpcb, u16_t len);
static void tcp_echoserver_send(struct tcp_pcb *tpcb, struct tcp_echoserver_struct *es);
static void tcp_echoserver_connection_close(struct tcp_pcb *tpcb, struct tcp_echoserver_struct *es);
static struct pbuf *tcp_echoserver_process_command(struct pbuf *rx_pbuf, struct tcp_echoserver_struct *es);

/* 二进制帧处理 */
static int  tcp_echoserver_parse_binary_frame(const uint8_t *data, uint16_t len);
static struct pbuf *tcp_echoserver_handle_binary_cmd(uint8_t cmd, struct tcp_echoserver_struct *es,
                                                     const uint8_t *frame);

/* 文本命令处理 */
static struct pbuf *tcp_echoserver_handle_text_cmd(const char *data, uint16_t len);

/* 帧校验 / 序列化工具 */
static uint8_t  iap_data_check(uint8_t *data, uint16_t len);
static void     put_be32(uint8_t *p, uint32_t v);
/* W2 数据点入口: 由驱动每出一个块(当前 24 点)时回调 (中断上下文) */
static void     w2_block_sink(uint8_t ch, int32_t point);


/* ========================================================================== */
/*  二进制帧解析                                                              */
/* ========================================================================== */

/**
  * @brief  解析二进制命令帧，校验帧格式
  * @param  data: 接收数据指针
  * @param  len:  数据长度
  * @retval 命令码 (0x05/0x06/0x07)，-1 表示非二进制帧
  */
static int tcp_echoserver_parse_binary_frame(const uint8_t *data, uint16_t len)
{
  if (len != FRAME_LEN)
    return -1;

  if (data[0] != FRAME_SOF)
    return -1;

  if (!((data[6] == FRAME_EOF1 && data[7] == FRAME_EOF2) ||
        (data[6] == 0x0D && data[7] == 0x0A)))
    return -1;

  /* 返回命令码 */
  return (int)data[2];
}


/* ========================================================================== */
/*  二进制命令处理: 返回响应 pbuf (调用者负责释放 rx_pbuf)                      */
/* ========================================================================== */

/**
  * @brief  根据命令码生成响应帧
  * @param  cmd: 命令码
  * @param  es:  当前连接状态结构体
  * @retval 响应 pbuf，失败返回 NULL
  */
static char tcp_echoserver_active_slot(void)
{
  uint32_t w = *(volatile uint32_t *)BOOT_SLOT_ADDR;
  if ((w & 0xFFFF0000U) != BOOT_SLOT_MAGIC)
    return '?';
  return (BOOT_SLOT_DECODE(w) == 1U) ? 'B' : 'A';  /* 槽 id: 0=A, 1=B */
}

/* ---- W2 采集管道(三路 DRDY EXTI)的总开关 ------------------------------------
 * 命令路径(adc / 旧 0x05 流)要用同一组 SPI+CS, 必须先暂停 W2 管道, 否则同一次
 * DRDY 窗口会被读两遍 —— AD7767 一个窗口只能读一次, 第二次返回 0x000000。
 * 关中断再操作: 否则可能正好切在 ISR 中途, 关 NVIC 停不住已经在跑的 ISR。 */
static void w2_pipeline_pause(void)
{
  __disable_irq();
  AD7767_DrdyIrqSetEnable(0U);      /* 三路 DRDY 的 EXTI 一起摘掉 */
  __enable_irq();
}

static void w2_pipeline_resume(void)
{
  __disable_irq();
  AD7767_DrdyIrqSetEnable(1U);
  __enable_irq();
}

static struct pbuf *tcp_echoserver_handle_binary_cmd(uint8_t cmd, struct tcp_echoserver_struct *es,
                                                     const uint8_t *frame)
{
  struct pbuf *tx_pbuf;
  uint8_t *payload;

  switch (cmd)
  {
  case CMD_START_STREAM:   /* 0x05 — 开始发送 738B 数据帧 */
    /* 命令语义/ACK 与上位机约定不变; 变化只在载荷: 数据源换成 W2 管道,
     * 帧长 498 -> 738 (W3.1)。这里不需要暂停任何采集 —— W2 管道本身就是生产者。 */
    es->streaming = 1;
    tcp_echoserver_stream_es = es;

    /* 清空三路点队列与包序号: 必须关中断, 否则 ISR 可能正往里写 */
    __disable_irq();
    ch_wr[0] = 0U; ch_rd[0] = 0U;
    ch_wr[1] = 0U; ch_rd[1] = 0U;
    ch_wr[2] = 0U; ch_rd[2] = 0U;
    /* 锁存位与节拍标志一并清零: 否则启流第一帧会取到停流前的旧块值 */
    block_latch[0] = 0; block_latch[1] = 0; block_latch[2] = 0;
    w2_due = 0U;
    __enable_irq();

    w2_point_cnt = 0U;
    w2_last_cnt = 0U;
    w2_last_cyc = AD7767_NowCycles();
    spi_pkg_index = 0U;
    stream_drop_cnt = 0U;
    stream_drop_consec = 0U;
    stream_stalled = 0U;
    w2_frame_cnt = 0U;
  stream_ch3_miss = 0U;

    /* 帧头是常量, 只填一次。
     * 2026-12-02 协议升版: 后 4 字节由 "1234"(0x31..0x34) 改为 "ABCD"(0x41..0x44)。
     * 目的: 与旧 16bit / 498B 帧彻底区分, 上位机粘包重同步时可据此判定协议版本,
     *       不必先靠帧长猜。前 3 字节 02 01 25 保持不变。 */
    stream_frame[0] = 0x02;
    stream_frame[1] = 0x01;
    stream_frame[2] = 0x25;
    stream_frame[3] = 0x41;
    stream_frame[4] = 0x42;
    stream_frame[5] = 0x43;
    stream_frame[6] = 0x44;

    stream_enabled = 1;

    /* 回复 ACK */
    tx_pbuf = pbuf_alloc(PBUF_TRANSPORT, FRAME_LEN, PBUF_RAM);
    if (tx_pbuf == NULL) return NULL;
    payload = (uint8_t *)tx_pbuf->payload;
    payload[0] = FRAME_SOF;
    payload[1] = 0x01;
    payload[2] = CMD_START_STREAM;
    payload[3] = 0x00;
    payload[4] = 0x00;
    payload[5] = 0x00;
    payload[6] = FRAME_EOF1;
    payload[7] = FRAME_EOF2;
    return tx_pbuf;

  case CMD_STOP_STREAM:    /* 0x06 — 停止发送数据帧 */
    es->streaming = 0;
    stream_enabled = 0;
    tcp_echoserver_stream_es = NULL;
    /* 不停止 W2 管道: 采集本身还要继续 (trig/adc 都用它), 只是不再组帧发送 */

    /* 回复 ACK */
    tx_pbuf = pbuf_alloc(PBUF_TRANSPORT, FRAME_LEN, PBUF_RAM);
    if (tx_pbuf == NULL) return NULL;
    payload = (uint8_t *)tx_pbuf->payload;
    payload[0] = FRAME_SOF;
    payload[1] = 0x01;
    payload[2] = CMD_STOP_STREAM;
    payload[3] = 0x00;
    payload[4] = 0x00;
    payload[5] = 0x00;
    payload[6] = FRAME_EOF1;
    payload[7] = FRAME_EOF2;
    return tx_pbuf;

  case CMD_READ_VERSION:   /* 0x07 — 读版本号 */
    {
      int resp_len;
      char resp[256];      /* 96->192 是为 Output 位宽行; 192->256 是为 HDC1010 那行 */
      char ip_str[20];
      HDC1010_Data_t hd;
      HDC1010_GetLatest(&hd);
      net_config_format_active_ip(ip_str, sizeof(ip_str));
      resp_len = snprintf(resp, sizeof(resp),
        "Version %d.%d.%d, STM32F407 + DP83848 + AD7767\r\n"
      "Output: %dbit (24bit >> %d)\r\n"
      "Timebase: %s / %s\r\n"
      "Collect: %s\r\n"
      "Active IP: %s (idx %u)\r\n"
      "Active slot: %c\r\n"
      "HDC1010: %s @0x%02X\r\n",
      FW_VERSION_MAJOR, FW_VERSION_MINOR, FW_VERSION_PATCH,
      AD7767_STREAM_BITS, AD7767_STREAM_SHIFT,
      (AD7767_POWERED_CH_MASK == 1U) ? "1-DEV (CH2 only, SPI1/3 off)" :
        (AD7767_POWERED_CH_MASK == 2U) ? "2-DEV (CH1+CH2, CH3 PD, SPI3 off)" :
        (AD7767_POWERED_CH_MASK == 3U) ? "2-DEV (CH2+CH3, CH1 PD, SPI1 off)" :
        (AD7767_POWERED_CH_MASK == 4U) ? "1-DEV (CH1 only, SPI2/3 off)" :
        (AD7767_POWERED_CH_MASK == 5U) ? "1-DEV (CH3 only, SPI1/2 off)" :
        "3-DEV (all powered)",
      (AD7767_UNIFIED_TIMEBASE != 0U) ? "UNIFIED (CH2 master)" : "PER-CH (legacy)",
      (AD7767_COLLECT_CH_MASK == 1U) ? "1-CH (CH2 only)" :
        (AD7767_COLLECT_CH_MASK == 2U) ? "2-CH (CH1+CH2)" :
        (AD7767_COLLECT_CH_MASK == 3U) ? "2-CH (CH2+CH3)" :
        (AD7767_COLLECT_CH_MASK == 4U) ? "1-CH (CH1 only, CH2/3 converted but discarded)" :
        (AD7767_COLLECT_CH_MASK == 5U) ? "1-CH (CH3 only)" :
        "3-CH (all collected)",
      ip_str, (unsigned)net_config_get_active_index(),
        tcp_echoserver_active_slot(),
        (hd.online != 0U) ? "online" : "OFFLINE",
        (unsigned)hd.addr);

      tx_pbuf = pbuf_alloc(PBUF_TRANSPORT, resp_len, PBUF_RAM);
      if (tx_pbuf == NULL) return NULL;
      memcpy(tx_pbuf->payload, resp, resp_len);
      return tx_pbuf;
    }


  case CMD_HEALTH_CHECK:    /* 0x08 0D 0A— 健康监测 */
    {
      uint8_t resp[HEALTH_RESP_LEN];

      resp[0] = 0x02;
      resp[1] = 0x01;
      resp[2] = 0x25;

      resp[3] = FW_VERSION_MAJOR;
      resp[4] = FW_VERSION_MINOR;
      resp[5] = FW_VERSION_PATCH;
      resp[7] = health_check_index++;

      /* [8..9] 温度 0.01 °C (int16), [10..11] 湿度 0.01 %RH (uint16)。
       *
       * 【2026-10-27 协议变更】原来这里是"整数 °C / 整数 %RH"(沿用旧占位
       * 0x0019=25 / 0x0032=50 的语义), 现改为 **0.01 单位, 与 738B 帧尾
       * [727:731] 完全同刻度** —— 这样三处(帧尾 / 0x08 / hdc)读到的数是同一个,
       * 上位机统一 /100 即得物理量, 不必再区分两套单位。
       * **兼容性**: 老的解析器若按整数读, 会得到 100 倍的数值(如 3497 而非 35),
       * 必须同步改; 仓库内唯一解析 0x08 的地方 tools/tcp_capture/tcp_capture.py
       * 的 cmd_health() 已同步。
       * 无效时写与帧内相同的哨兵 0x7FFF / 0xFFFF。
       * [6] 原来是恒 0 的保留字节, 现在复用成 HDC 状态:
       *     0 = 正常, 1 = 从没读到过(离线/无器件), 2 = 读到过但已过期(>5s)。 */
      {
        HDC1010_Data_t hd;
        HDC1010_GetLatest(&hd);

        if (hd.valid == 0U)
          resp[6] = 1U;
        else if ((hd.online == 0U) || (hd.age_ms > HDC1010_STALE_MS))
          resp[6] = 2U;
        else
          resp[6] = 0U;

        if (resp[6] == 0U)
        {
          /* 直接取缓存的 0.01 单位原值, 不取整 —— 与帧尾 [727:731] 逐位同源 */
          uint16_t tv = (uint16_t)(int16_t)hd.temp_c01;   /* 0.01 °C, int16 */
          uint16_t hp = hd.rh01;                          /* 0.01 %RH, uint16 */

          resp[8]  = (uint8_t)(tv >> 8);
          resp[9]  = (uint8_t)(tv & 0xFFU);
          resp[10] = (uint8_t)(hp >> 8);
          resp[11] = (uint8_t)(hp & 0xFFU);
        }
        else
        {
          resp[8]  = (uint8_t)((uint16_t)HDC1010_TEMP_INVALID >> 8);
          resp[9]  = (uint8_t)((uint16_t)HDC1010_TEMP_INVALID & 0xFFU);
          resp[10] = (uint8_t)(HDC1010_HUMI_INVALID >> 8);
          resp[11] = (uint8_t)(HDC1010_HUMI_INVALID & 0xFFU);
        }
      }

      /* [12..20] 三路 "当前值": 直接取 W2 管道最新 1 ms 块(24bit 平均)的高 16 位。
       * 老实现是 ADS8354 的 16bit 单次读(rx[2]<<8|rx[3] 对 AD7767 是无效字节),
       * W3.3 已清掉; 现在这里不碰 SPI, 也就不需要暂停采集管道。
       * 注意: 要完整 24bit 与错误计数请用 0x1A。
       * 19bit 模式下同样先缩到输出刻度再取高 16 位, 保证和流出去的码值同源。 */
      {
        uint8_t c;
        for (c = 0U; c < 3U; c++)
        {
          const volatile AD7767_Ch_t *p = AD7767_GetCh(c);
          int32_t  ov = (p != NULL) ? AD7767_ApplyStreamBits((int32_t)p->block) : 0;
          uint16_t v  = (uint16_t)((uint32_t)ov >> 8);

          resp[(uint8_t)(12U + c * 3U)]      = 0x00;
          resp[(uint8_t)(13U + c * 3U)]      = (uint8_t)(v >> 8);
          resp[(uint8_t)(14U + c * 3U)]      = (uint8_t)(v & 0xFF);
        }
      }

      resp[21]= iap_data_check(resp, 21);
      
      resp[22]= 0xAD;
      resp[23]= 0xDA;
      resp[24]= 0xDD;
      resp[25]= 0xAA;
    
      tx_pbuf = pbuf_alloc(PBUF_TRANSPORT, HEALTH_RESP_LEN, PBUF_RAM);
      if (tx_pbuf == NULL)
        return NULL;
      memcpy(tx_pbuf->payload, resp, HEALTH_RESP_LEN);
      return tx_pbuf;



    }



  case CMD_LIST_IP:        /* 0x09 — 返回 Flash 中的 IP 列表 */
    {
      uint8_t list_buf[NET_CONFIG_LIST_RESP_LEN];
      uint16_t resp_len;

      resp_len = net_config_build_list_response(list_buf, sizeof(list_buf));
      if (resp_len == 0)
        return NULL;

      tx_pbuf = pbuf_alloc(PBUF_TRANSPORT, resp_len, PBUF_RAM);
      if (tx_pbuf == NULL)
        return NULL;
      memcpy(tx_pbuf->payload, list_buf, resp_len);
      return tx_pbuf;
    }

  case CMD_RESTORE_DEFAULT_IP: /* 0x0B — 恢复 index 0 (172.16.1.69) */
    {
      if (es->streaming)
      {
        es->streaming = 0;
        stream_enabled = 0;
        tcp_echoserver_stream_es = NULL;
        /* 2026-11-02: 这里原来调 HAL_TIM_Base_Stop_IT(&htim7) —— 那是已废弃的
         * 200 µs 采集路径的残留。TIM7 现被霍尔输入自检(hall_io)复用, 停它会让
         * 'hall' 计数静默停摆(症状: 停过流/切过 IP 之后 hall 计数永不增加),
         * 故删除。停数据流只需清 stream_enabled + 摘掉 es。 */
      }

      /* 真正的 restore(写Flash+切IP) 延后到 ACK 发完后执行,
         否则 ACK 用新 IP 发不出去 */
      es->pending_ip_switch = NET_CONFIG_ENTRY_IDX;   /* 标记: ACK 发完后切到 idx 0 */

      tx_pbuf = pbuf_alloc(PBUF_TRANSPORT, FRAME_LEN, PBUF_RAM);
      if (tx_pbuf == NULL)
      {
        es->pending_ip_switch = 0xFFU;
        return NULL;
      }
      payload = (uint8_t *)tx_pbuf->payload;
      payload[0] = FRAME_SOF;
      payload[1] = 0x01;
      payload[2] = CMD_RESTORE_DEFAULT_IP;
      payload[3] = NET_CONFIG_ENTRY_IDX;
      payload[4] = 0x00;
      payload[5] = 0x00;
      payload[6] = FRAME_EOF1;
      payload[7] = FRAME_EOF2;
      return tx_pbuf;
    }

  case CMD_SELECT_IP:      /* 0x0A — 选择 index，写 Flash，切换 netif */
    {
      uint8_t index;

      if (frame == NULL)
        return NULL;

      /* 切换 IP 前停止数据流 */
      if (es->streaming)
      {
        es->streaming = 0;
        stream_enabled = 0;
        tcp_echoserver_stream_es = NULL;
        /* 见 CMD_RESTORE_DEFAULT_IP 分支: TIM7 已交给霍尔自检, 不能再停 */
      }

      index = frame[3];
      /* 先校验 idx 是否有效; 真正的 select(写Flash+切IP) 延后到 ACK 发完后
         (tcp_echoserver_sent 回调里执行), 否则 ACK 用新 IP 发不出去 */
      if (index >= net_config_get_count())
        return NULL;
      {
        uint8_t dummy_ip[4];
        if (net_config_get_slot_ip(index, dummy_ip) != 0)   /* slot 是否 valid */
          return NULL;
      }
      es->pending_ip_switch = index;   /* 标记: ACK 发完后切到这个 idx */

      tx_pbuf = pbuf_alloc(PBUF_TRANSPORT, FRAME_LEN, PBUF_RAM);
      if (tx_pbuf == NULL)
      {
        es->pending_ip_switch = 0xFFU;
        return NULL;
      }
      payload = (uint8_t *)tx_pbuf->payload;
      payload[0] = FRAME_SOF;
      payload[1] = 0x01;
      payload[2] = CMD_SELECT_IP;
      payload[3] = index;
      payload[4] = 0x00;
      payload[5] = 0x00;
      payload[6] = FRAME_EOF1;
      payload[7] = FRAME_EOF2;
      return tx_pbuf;
    }

  case CMD_ENTER_BOOTLOADER:   /* 0x0C — 请求升级，复位后 Bootloader 进入 IAP/TFTP */
    {
      if (es->streaming)
      {
        es->streaming = 0;
        stream_enabled = 0;
        tcp_echoserver_stream_es = NULL;
        /* 见 CMD_RESTORE_DEFAULT_IP 分支: TIM7 已交给霍尔自检, 不能再停 */
      }

      /* 写 BOOT_REQUEST_UPGRADE 到 BOOT_REQUEST_ADDR (sector 3 末尾).
       * 关中断 → 写 Flash → 开中断，防止 Flash 编程期间被 DMA/ETH 中断打断。 */
      {
        __disable_irq();
        HAL_FLASH_Unlock();
        HAL_FLASH_Program(FLASH_TYPEPROGRAM_WORD,
                          BOOT_REQUEST_ADDR,
                          BOOT_REQUEST_UPGRADE);
        HAL_FLASH_Lock();
        __enable_irq();
      }

      tx_pbuf = pbuf_alloc(PBUF_TRANSPORT, FRAME_LEN, PBUF_RAM);
      if (tx_pbuf != NULL) {
        uint32_t br = *(volatile uint32_t *)BOOT_REQUEST_ADDR;
        payload = (uint8_t *)tx_pbuf->payload;
        payload[0] = FRAME_SOF;
        payload[1] = 0x01;
        payload[2] = CMD_ENTER_BOOTLOADER;
        payload[3] = (uint8_t)(br);
        payload[4] = (uint8_t)(br >> 8);
        payload[5] = (uint8_t)(br >> 16);
        payload[6] = (uint8_t)(br >> 24);
        payload[7] = FRAME_EOF2;
      }

      /* Give time for pending packets + PHY to settle */
      HAL_Delay(500);

      NVIC_SystemReset();
      return tx_pbuf;
    }

  case CMD_W2_STATS:       /* 0x1A — W2 采集统计 (Step 8; 0x08 留给健康检测) */
    {
      uint8_t  resp[W2_STATS_FRAME_LEN];
      uint8_t  c;
      uint16_t o;
      static uint8_t stats_seq = 0U;

      /* P3=0x01: 先清零统计再返回(便于"复位后重新计数"的验证流程) */
      if ((frame != NULL) && (frame[3] == 0x01U))
      {
        AD7767_ResetStats();
        w2_frame_cnt    = 0U;
        stream_drop_cnt = 0U;
      }

      resp[0]  = FRAME_SOF;
      resp[1]  = 0x01;
      resp[2]  = CMD_W2_STATS;
      resp[3]  = stats_seq++;
      put_be32(&resp[4],  w2_frame_cnt);
      put_be32(&resp[8],  stream_drop_cnt);
      resp[12] = stream_stalled;
      resp[13] = 0U;
      resp[14] = 0U;
      resp[15] = 0U;

      o = W2_STATS_HDR_LEN;
      for (c = 0; c < SPI_CHAN_NUM; c++)
      {
        const volatile AD7767_Ch_t *p = AD7767_GetCh(c);

        if (p == NULL)
        {
          uint8_t k;
          for (k = 0U; k < W2_STATS_CH_LEN; k++)
          {
            resp[(uint16_t)(o + k)] = 0U;
          }
        }
        else
        {
          /* 同一通道的 10 个字段分别读取: 它们不是同一瞬间的快照, 但都是
           * 单调计数, 差值口径足够 (要严格一致请先停流再读)。 */
          put_be32(&resp[(uint16_t)(o +  0U)], p->trig_total);
          put_be32(&resp[(uint16_t)(o +  4U)], p->ok);
          put_be32(&resp[(uint16_t)(o +  8U)], p->late);
          put_be32(&resp[(uint16_t)(o + 12U)], p->err_ready);
          put_be32(&resp[(uint16_t)(o + 16U)], p->err_timeout);
          put_be32(&resp[(uint16_t)(o + 20U)], p->blk_drop);
          put_be32(&resp[(uint16_t)(o + 24U)], p->skip);
          put_be32(&resp[(uint16_t)(o + 28U)], p->blk_dur_cyc);
          put_be32(&resp[(uint16_t)(o + 32U)], p->blk_dur_min);
          put_be32(&resp[(uint16_t)(o + 36U)], p->blk_dur_max);
          /* 2026-10-19 新增: 被"跨块离群门"否决的块数(坏值抑制生效的直接证据) */
          put_be32(&resp[(uint16_t)(o + 40U)], p->err_outlier);
        }
        o = (uint16_t)(o + W2_STATS_CH_LEN);
      }

      resp[W2_STATS_BODY_LEN]        = iap_data_check(resp, W2_STATS_BODY_LEN);
      resp[W2_STATS_BODY_LEN + 1U]   = 0xAD;
      resp[W2_STATS_BODY_LEN + 2U]   = 0xDA;
      resp[W2_STATS_BODY_LEN + 3U]   = 0xDD;
      resp[W2_STATS_BODY_LEN + 4U]   = 0xAA;

      tx_pbuf = pbuf_alloc(PBUF_TRANSPORT, W2_STATS_FRAME_LEN, PBUF_RAM);
      if (tx_pbuf == NULL) return NULL;
      memcpy(tx_pbuf->payload, resp, W2_STATS_FRAME_LEN);
      return tx_pbuf;
    }

  default:
    return NULL;
  }
}


/* ========================================================================== */
/*  文本命令处理                                                              */
/* ========================================================================== */

/* 大端写 32 位: 0x1A 统计帧统一用大端, 与 738B 帧里的 24bit 保持一致 */
static void put_be32(uint8_t *p, uint32_t v)
{
  p[0] = (uint8_t)(v >> 24);
  p[1] = (uint8_t)(v >> 16);
  p[2] = (uint8_t)(v >> 8);
  p[3] = (uint8_t)(v);
}

/* snprintf 返回值是"本应写入的长度", 截断时会大于剩余空间。
 * 直接拿它做下一次的偏移会越过 response[] 尾部 (size_t 相减还会下溢成天文数字),
 * 所以每写完一段都夹紧一次。 */
static int clamp_len(int n, int cap)
{
  if (n < 0)
    return 0;
  if (n >= cap)
    return cap - 1;
  return n;
}

/**
 * @brief 直方图分位数: 返回第 pct 百分位落在哪一档
 * @note  只为把 16 档 skew 直方图压成一个可打印的数, 不追求统计严谨。
 */
static uint8_t hist_pct(const uint32_t *h, uint8_t n, uint32_t total, uint32_t pct)
{
  uint32_t acc = 0U;
  uint32_t thr;
  uint8_t  i;

  if (total == 0U)
    return 0U;

  thr = (uint32_t)(((uint64_t)total * pct) / 100ULL);

  for (i = 0U; i < n; i++)
  {
    acc += h[i];
    if (acc >= thr)
      return i;
  }

  return (uint8_t)(n - 1U);
}

static struct pbuf *tcp_echoserver_handle_text_cmd(const char *data, uint16_t len)
{
  char cmd[32];
  char arg[16];       /* 第二 token (hall on / hall pull up ...) */
  char arg2[8];       /* 第三 token (hall pull up|down|none) */
  /* 1536: 加了 hdc / hdcscan 两条命令后 help 已 ~690 字节, 再加 hall 两行后
   * gcc 的最坏情况估算会超过 1280 -> -Wformat-truncation, 而且真的会截断帮助文本
   * (历史上 512 / 768 都踩过同样的坑)。
   * 栈上多 256 字节: _estack 在 RAM 顶端, 余量充足 (_Min_Stack_Size 只是下限校验)。 */
  char response[1536];
  int resp_len;
  uint16_t i, j;

  if (len == 0)
    return NULL;

  /* 提取第一个单词 (到空格/回车/换行截止) */
  memset(cmd, 0, sizeof(cmd));
  for (i = 0, j = 0; i < len && j < sizeof(cmd) - 1; i++)
  {
    char c = data[i];
    if (c == '\0' || c == '\r' || c == '\n' || c == ' ')
      break;
    cmd[j++] = c;
  }

  /* 转小写 */
  for (i = 0; cmd[i]; i++)
    cmd[i] = (char)tolower((unsigned char)cmd[i]);

  /* --- 第二 / 第三 token (可选参数, 供 hall 这类带子命令的命令使用) ---
   * data 不保证以 NUL 结尾, 所以全程用 len 做边界;
   * 也不做原地 strtok (data 是调用方的 pbuf 内容, 不该被改写)。
   * 解析失败时 arg/arg2 为空串, 由各命令自行给出用法提示。 */
  memset(arg, 0, sizeof(arg));
  memset(arg2, 0, sizeof(arg2));
  {
    uint16_t p = 0;

    /* 跳过第一个 token */
    while (p < len && data[p] != '\0' && data[p] != '\r' && data[p] != '\n' && data[p] != ' ')
      p++;

    for (uint8_t pass = 0; pass < 2; pass++)
    {
      char    *dst = (pass == 0) ? arg : arg2;
      uint16_t cap = (pass == 0) ? (uint16_t)sizeof(arg) : (uint16_t)sizeof(arg2);
      uint16_t n   = 0;

      while (p < len && (data[p] == ' ' || data[p] == '\t'))
        p++;

      while (p < len && n < (uint16_t)(cap - 1u))
      {
        char c = data[p];
        if (c == '\0' || c == '\r' || c == '\n' || c == ' ' || c == '\t')
          break;
        dst[n++] = (char)tolower((unsigned char)c);
        p++;
      }
      dst[n] = '\0';

      if (n == 0 && pass == 0)
        break;      /* 没有第二 token, 第三也就不必解析 */
    }
  }

  /* --- 命令匹配 --- */
  if (strcmp(cmd, "help") == 0 || strcmp(cmd, "?") == 0)
  {
    resp_len = snprintf(response, sizeof(response),
      "Commands:\r\n"
      "  hello    - Greeting\r\n"
      "  status   - System status\r\n"
      "  ver      - Firmware version\r\n"
      "  uptime   - System uptime\r\n"
      "  drop     - Drop statistics\r\n"
      "  adc      - Read 3x AD7767, 8 samples/ch, raw 24-bit\r\n"
      "  trig     - DRDY edge rate (W2 Step4: expect 32k/s on CH2/CH3)\r\n"
      "  sync     - 3x DRDY skew diag: 1st call starts, 2nd (>=10s) reports\r\n"
      "  syncend  - abort sync diag and resume acquisition\r\n"
      "  dwt      - DWT cycle counter self-test (W2 debug)\r\n"
      "  hdc      - HDC1010 temp/humidity (I2C2 @0x40)\r\n"
      "  hdcscan  - I2C scan 0x40..0x44 (wiring check)\r\n"
      "  hall     - Hall input(PF15) check: level/edges/duty, read-only\r\n"
      "  hall on|off|reset|pull up|down|none - hall sampling control\r\n"
      "  reinit   - re-SYNC AD7767 + re-init HDC1010 (recover)\r\n"
      "  help/?   - This help\r\n"
      "  <other>  - Echo back\r\n"
      "Binary frames (8 bytes): 0x02 0x01 <CMD> P3 00 00 0xDD 0xAA\r\n"
      "  0x05 start stream (738B) | 0x06 stop | 0x07 version\r\n"
      "  0x08 health | 0x09 list IP | 0x0A select IP | 0x0B default IP\r\n"
      "  0x1A W2 stats (P3=01 -> reset counters first)\r\n");
  }
  else if (strcmp(cmd, "hello") == 0)
  {
    resp_len = snprintf(response, sizeof(response),
      "Hello from STM32F407 + DP83848!\r\n");
  }
  else if (strcmp(cmd, "status") == 0)
  {
    char ip_str[20];
    net_config_format_active_ip(ip_str, sizeof(ip_str));
    resp_len = snprintf(response, sizeof(response),
      "System Status: Running\r\n"
      "IP: %s (idx %u)\r\n"
      "Entry IP: 172.16.1.69 (idx0, first 5min after boot)\r\n"
      "Port: %d\r\n"
      "Streaming: %s\r\n",
      ip_str,
      (unsigned)net_config_get_active_index(),
      TCP_ECHO_PORT,
      (tcp_echoserver_stream_es != NULL) ? "ON" : "OFF");
  }
  else if (strcmp(cmd, "ver") == 0 || strcmp(cmd, "version") == 0)
  {
    HDC1010_Data_t hd;
    HDC1010_GetLatest(&hd);
    resp_len = snprintf(response, sizeof(response),
      "TCP Echo Server v%d.%d.%d\r\n"
      "STM32F407 + DP83848 + LwIP + AD7767x3, stream 738B\r\n"
      "Output: %dbit (24bit >> %d)\r\n"
      "Timebase: %s / %s\r\n"
      "Collect: %s\r\n"
      "Hall: MCU_IN1=PF15 in only (U38 <- J11 IN_FROM_Huoer)\r\n"
      "Active slot: %c\r\n"
      "HDC1010: %s @0x%02X (age %lums, err %lu)\r\n",
      FW_VERSION_MAJOR, FW_VERSION_MINOR, FW_VERSION_PATCH,
      AD7767_STREAM_BITS, AD7767_STREAM_SHIFT,
      (AD7767_POWERED_CH_MASK == 1U) ? "1-DEV (CH2 only, SPI1/3 off)" :
        (AD7767_POWERED_CH_MASK == 2U) ? "2-DEV (CH1+CH2, CH3 PD, SPI3 off)" :
        (AD7767_POWERED_CH_MASK == 3U) ? "2-DEV (CH2+CH3, CH1 PD, SPI1 off)" :
        (AD7767_POWERED_CH_MASK == 4U) ? "1-DEV (CH1 only, SPI2/3 off)" :
        (AD7767_POWERED_CH_MASK == 5U) ? "1-DEV (CH3 only, SPI1/2 off)" :
        "3-DEV (all powered)",
      (AD7767_UNIFIED_TIMEBASE != 0U) ? "UNIFIED (CH2 master)" : "PER-CH (legacy)",
      (AD7767_COLLECT_CH_MASK == 1U) ? "1-CH (CH2 only)" :
        (AD7767_COLLECT_CH_MASK == 2U) ? "2-CH (CH1+CH2)" :
        (AD7767_COLLECT_CH_MASK == 3U) ? "2-CH (CH2+CH3)" :
        (AD7767_COLLECT_CH_MASK == 4U) ? "1-CH (CH1 only, CH2/3 converted but discarded)" :
        (AD7767_COLLECT_CH_MASK == 5U) ? "1-CH (CH3 only)" :
        "3-CH (all collected)",
      tcp_echoserver_active_slot(),
      (hd.online != 0U) ? "online" : "OFFLINE",
      (unsigned)hd.addr, (unsigned long)hd.age_ms, (unsigned long)hd.err_cnt);
  }
  else if (strcmp(cmd, "hdc") == 0)
  {
    /* 现场查温湿度: 数值 / 原始码 / 在线状态 / 错误计数 / 数据新鲜度。
     * 只读缓存, 不发 I2C —— 命令跑在 lwIP 回调里, 不能阻塞。 */
    HDC1010_Data_t hd;
    HDC1010_Diag_t dg;
    uint32_t ta, ra;
    const char *sign;

    HDC1010_GetLatest(&hd);
    HDC1010_GetDiag(&dg);
    sign = (hd.temp_c01 < 0) ? "-" : "";
    ta = (uint32_t)((hd.temp_c01 < 0) ? -(int32_t)hd.temp_c01 : hd.temp_c01);
    ra = (uint32_t)hd.rh01;

    resp_len = snprintf(response, sizeof(response),
      "HDC1010 @0x%02X  %s\r\n"
      "  temp : %s%lu.%02lu C    (raw 0x%04X)\r\n"
      "  rh   : %lu.%02lu %%RH  (raw 0x%04X)\r\n"
      "  valid=%u online=%u age=%lums fail=%u\r\n"
      "  ok=%lu err=%lu\r\n"
      "  cfg  : 0x%04X (readback)\r\n"
      "  last : wr hal=%lu ec=0x%lX | rd hal=%lu ec=0x%lX  rx=%02X %02X %02X %02X\r\n"
      "  I2C2 : SR1=%08lX SR2=%08lX  SDA=%u SCL=%u\r\n",
      (unsigned)hd.addr,
      (hd.online != 0U) ? "online" : "OFFLINE",
      sign, (unsigned long)(ta / 100UL), (unsigned long)(ta % 100UL),
      (unsigned)((uint16_t)hd.temp_raw),
      (unsigned long)(ra / 100UL), (unsigned long)(ra % 100UL),
      (unsigned)((uint16_t)hd.rh_raw),
      (unsigned)hd.valid, (unsigned)hd.online, (unsigned long)hd.age_ms,
      (unsigned)hd.fail_consec,
      (unsigned long)hd.ok_cnt, (unsigned long)hd.err_cnt,
      (unsigned)dg.cfg_rd,
      (unsigned long)dg.wr_hal, (unsigned long)dg.wr_err,
      (unsigned long)dg.rd_hal, (unsigned long)dg.rd_err,
      dg.rx[0], dg.rx[1], dg.rx[2], dg.rx[3],
      (unsigned long)I2C2->SR1, (unsigned long)I2C2->SR2,
      (unsigned)((GPIOF->IDR & GPIO_PIN_0) ? 1u : 0u),
      (unsigned)((GPIOF->IDR & GPIO_PIN_1) ? 1u : 0u));
  }
  else if (strcmp(cmd, "hdcscan") == 0)
  {
    /* 地址扫描: 原理图已定 0x40(ADR0/ADR1 接地), 这条只用于现场确认
     * "器件在不在 / I2C 通不通"。每次扫描最多 5 个地址 × 10 ms 超时。 */
    uint8_t found[8];
    uint8_t n = HDC1010_Scan(found, (uint8_t)sizeof(found));
    uint8_t i;
    int off;

    off = clamp_len(snprintf(response, sizeof(response),
                             "I2C2 scan 0x40..0x44: found %u\r\n", (unsigned)n),
                    (int)sizeof(response));

    for (i = 0U; i < n; i++)
    {
      if (off >= (int)sizeof(response) - 24)
        break;
      off += snprintf(response + off, sizeof(response) - (size_t)off,
                      "  ACK 0x%02X%s\r\n", (unsigned)found[i],
                      (found[i] == HDC1010_ADDR_7BIT) ? "  <- HDC1010" : "");
    }
    if (n == 0U)
    {
      off += snprintf(response + off, sizeof(response) - (size_t)off,
                      "  (no ACK: not fitted, or SDA/SCL not wired)\r\n");
    }
    resp_len = clamp_len(off, (int)sizeof(response));
  }
  else if (strcmp(cmd, "hall") == 0)
  {
    /* ---- 霍尔输入端 (MCU_IN1 = PF15) 只读自检 (2026-11-02) ----
     * 只读: 本命令不驱动 MCU_OUT1/PG0 —— 输出侧本轮不验证, 不能误动现场设备。
     * 采样: TIM7 5 kHz 轮询 (EXTI15 已被 PG15=DRDY_AD7767_1 占用, 不能开 EXTI)。
     * 第一次调用自动启动采样 (幂等) -> 生产路径零侵入。
     *
     * 用法:
     *   hall                    报告电平/沿计数/脉宽/抖动/静默时长
     *   hall on|off             启停采样 (off 保留计数)
     *   hall reset              清计数并把窗口起点重置为当前时刻
     *   hall pull up|down|none  临时改 PF15 内部上下拉 (排查光耦输出类型冲突)
     */
    if (strcmp(arg, "on") == 0)
    {
      HALL_IO_Start();
      resp_len = clamp_len(snprintf(response, sizeof(response),
        "hall: sampling ON (TIM7 5kHz, 200us/tick)\r\n"), (int)sizeof(response));
    }
    else if (strcmp(arg, "off") == 0)
    {
      HALL_IO_Stop();
      resp_len = clamp_len(snprintf(response, sizeof(response),
        "hall: sampling OFF (counters kept; use 'hall reset' to clear)\r\n"),
        (int)sizeof(response));
    }
    else if (strcmp(arg, "reset") == 0)
    {
      HALL_IO_Reset();
      resp_len = clamp_len(snprintf(response, sizeof(response),
        "hall: counters cleared, window restarted\r\n"
        "  now do ONE action on the hall sensor, then send 'hall' again\r\n"),
        (int)sizeof(response));
    }
    else if (strcmp(arg, "pull") == 0)
    {
      uint8_t     mode = HALL_PULL_NONE;
      const char *name = NULL;

      if (strcmp(arg2, "up") == 0)
      {
        mode = HALL_PULL_UP;
        name = "PULLUP";
      }
      else if (strcmp(arg2, "down") == 0)
      {
        mode = HALL_PULL_DOWN;
        name = "PULLDOWN";
      }
      else if (strcmp(arg2, "none") == 0)
      {
        mode = HALL_PULL_NONE;
        name = "NONE";
      }
      else
      {
        name = NULL;
      }

      if (name == NULL)
      {
        resp_len = clamp_len(snprintf(response, sizeof(response),
          "usage: hall pull up|down|none\r\n"), (int)sizeof(response));
      }
      else
      {
        HALL_IO_SetPull(mode);
        resp_len = clamp_len(snprintf(response, sizeof(response),
          "hall: PF15 internal pull = %s (level now %u)\r\n"
          "  note: internal pull is ~40k, it cannot override an actively driven node\r\n",
          name, (unsigned)((GPIOF->IDR & MCU_IN1_Pin) ? 1u : 0u)),
          (int)sizeof(response));
      }
    }
    else if (arg[0] != '\0')
    {
      resp_len = clamp_len(snprintf(response, sizeof(response),
        "usage: hall [on|off|reset|pull up|down|none]\r\n"), (int)sizeof(response));
    }
    else
    {
      HALL_Stats_t st;
      const char  *verdict;
      uint32_t     duty_i;
      uint32_t     duty_f;

      HALL_IO_Start();          /* 幂等: 首次读就自动开启采样 */
      HALL_IO_GetStats(&st);

      duty_i = st.hi_permille / 10u;
      duty_f = st.hi_permille % 10u;

      /* 判读措辞: 只描述观测到的事实, 不替用户下"极性对不对"的结论 ——
       * U38 是高有效还是低有效必须由现场实测判定 (图纸文本提取不可靠)。 */
      if (st.edges == 0u)
      {
        verdict = "  verdict : NO EDGE yet (level static). Do ONE action, then read again\r\n";
      }
      else if (st.bounce != 0u)
      {
        verdict = "  verdict : NOISY (adjacent edges <20ms). Check wiring / add RC filter\r\n";
      }
      else if (st.steady_ms > 1000u)
      {
        verdict = "  verdict : STEADY after last edge (normal for a limit switch)\r\n";
      }
      else
      {
        verdict = "  verdict : ACTIVE (edge within 1s)\r\n";
      }

      resp_len = clamp_len(snprintf(response, sizeof(response),
        "Hall input  MCU_IN1=PF15  <- U38(ACPL-217) <- J11 IN_FROM_Huoer\r\n"
        "  sampling: %s   tick=%lu (5kHz)   win=%lums   steady=%lums\r\n"
        "  level   : %u   last edge: %s\r\n"
        "  edges   : %lu  (rise %lu / fall %lu)   bounce(<20ms)=%lu\r\n"
        "  hi / lo : %lums / %lums   (min %lu / %lu   max %lu / %lu)\r\n"
        "  gap     : min %lums   max %lums   duty %lu.%lu%%\r\n"
        "%s",
        (st.running != 0u) ? "RUN" : "STOP",
        (unsigned long)st.tick_cnt,
        (unsigned long)st.win_ms, (unsigned long)st.steady_ms,
        (unsigned)st.level,
        (st.have_edge == 0u) ? "(none yet)"
                             : ((st.last_rise != 0u) ? "RISE" : "FALL"),
        (unsigned long)st.edges,
        (unsigned long)st.rise, (unsigned long)st.fall,
        (unsigned long)st.bounce,
        (unsigned long)st.hi_ms, (unsigned long)st.lo_ms,
        (unsigned long)st.hi_min_ms, (unsigned long)st.lo_min_ms,
        (unsigned long)st.hi_max_ms, (unsigned long)st.lo_max_ms,
        (unsigned long)st.gap_min_ms, (unsigned long)st.gap_max_ms,
        (unsigned long)duty_i, (unsigned long)duty_f,
        verdict),
        (int)sizeof(response));
    }
  }
  else if (strcmp(cmd, "spiprobe") == 0)
  {
    /* 裸 SPI 读状态寄存器(0x00), 完全不看 DRDY —— 用来把
     * "芯片没活(没电/没接)" 与 "芯片活着但 DRDY/MCLK 有问题" 分开:
     *   读回 0xFF/0x00 且恒不变  -> MISO 没被驱动, 芯片没电或没接
     *   读回有意义的值            -> 芯片有电, 问题在 MCLK 或 DRDY 网络 */
    uint8_t  ch;
    int      off = 0;

    off += snprintf(response + off, sizeof(response) - (size_t)off,
                    "raw spi (ignore DRDY)  status reg 0x00\r\n");
    for (ch = 0u; ch < 3u; ch++)
    {
      uint8_t  data = 0u;
      uint32_t r    = AD7767_ProbeSpi(ch, 0x00u, &data);

      if (r == 0xFFFFFFFFu)
      {
        off += snprintf(response + off, sizeof(response) - (size_t)off,
                        "  CH%u : n/a\r\n", (unsigned)(ch + 1u));
        continue;
      }
      off += snprintf(response + off, sizeof(response) - (size_t)off,
                      "  CH%u : hal=%lu spi_sr=0x%02lX data=0x%02X drdy=%lu\r\n",
                      (unsigned)(ch + 1u),
                      (unsigned long)((r >> 24) & 0xFFu),
                      (unsigned long)((r >> 16) & 0xFFu),
                      (unsigned)((r >> 8) & 0xFFu),
                      (unsigned long)(r & 1u));
      if (off >= (int)sizeof(response) - 64)
        break;
    }
    resp_len = clamp_len(off, (int)sizeof(response));
  }
  else if (strcmp(cmd, "reinit") == 0)
  {
    /* 现场救急: 重新同步 AD7767(重打 SYNC) + 重配 HDC1010(I2C2 软复位)。
     * 用于器件状态被掉电毛刺/外部干扰打乱、DRDY 不再翻转或 I2C 卡死的情况。
     * 不重启整机, 也不影响正在跑的 TCP 连接。 */
    AD7767_Reinit();
    (void)HDC1010_Init();
    resp_len = clamp_len(snprintf(response, sizeof(response),
                                  "reinit: AD7767 SYNC re-issued, HDC1010 + I2C2 re-inited\r\n"
                                  "  (then try: adc / trig / hdcscan)\r\n"),
                         (int)sizeof(response));
  }
  else if (strcmp(cmd, "uptime") == 0)
  {
    uint32_t ms = HAL_GetTick();
    uint32_t s  = ms / 1000;
    uint32_t m  = s / 60;
    uint32_t h  = m / 60;
    resp_len = snprintf(response, sizeof(response),
      "Uptime: %lums = %luh %lum %lus\r\n",
      ms, h, m % 60, s % 60);
  }
  else if (strcmp(cmd, "drop") == 0)
  {
    resp_len = snprintf(response, sizeof(response),
      "Drop: total=%lu consec=%lu stall=%u ch3miss=%lu\r\n",
      (unsigned long)stream_drop_cnt,
      (unsigned long)stream_drop_consec,
      (unsigned)stream_stalled,
      (unsigned long)stream_ch3_miss);
  }
  else if (strcmp(cmd, "adc") == 0)
  {
    /* 三片 AD7767 直读 (W1.2~W1.6 调试通道) + Step 3 驱动对拍。
     * 首次执行先做 SYNC/PD 复位 + 等滤波器建立; 之后每通道取 8 个新数据点。
     * 对拍方式: 每次都"等一个新鲜窗口"再读; 第 0/2/4/6 次用 HAL 版,
     * 第 1/3/5/7 次用直驱版, 两侧各自统计 last/min/max/pkpk。
     * 输入稳定时, 两侧应当同量级、同范围 (这是"直驱位序/时序正确"的判据)。
     * ⚠️ 2026-10-16 实测结论: AD7767 在一个 DRDY 窗口内**只能读一次**,
     *    第二次读返回 0x000000 (移位寄存器已读空) —— 所以"同窗口双读对拍"
     *    这个验证方法是无效的 (代码没错, 是方法错了)。
     * 注意: 本命令在主循环/lwIP 上下文执行, AD7767_Sync() 内的 HAL_Delay
     * 只在此路径出现, 不会进入任何 ISR。 */
    static uint8_t adc_synced = 0U;
    /* [ch][0] = HAL 版, [ch][1] = 直驱版 */
    uint32_t last[3][2]   = { { 0U, 0U }, { 0U, 0U }, { 0U, 0U } };
    int32_t  vmin[3][2];
    int32_t  vmax[3][2];
    uint8_t  ok_cnt[3][2] = { { 0U, 0U }, { 0U, 0U }, { 0U, 0U } };
    uint8_t  cnt_ready[3] = { 0U, 0U, 0U };   /* 进函数时已不在窗口 */
    uint8_t  cnt_late[3]  = { 0U, 0U, 0U };   /* 读途中跨出窗口 */
    uint8_t  cnt_to[3]    = { 0U, 0U, 0U };   /* SPI 超时 */
    uint8_t  cnt_miss[3]  = { 0U, 0U, 0U };   /* 等窗口超时(DRDY 电平卡住) */
    uint8_t  c, n, m;

    /* 本命令要自己独占同一组 SPI/CS: 先暂停 W2 采集管道 (EXTI + TIM6),
     * 否则同一次转换会被 ISR 与本命令各读一遍, 而第二次读必得 0x000000。 */
    w2_pipeline_pause();

    if (adc_synced == 0U)
    {
      AD7767_InitAll();          /* 约 3 x (1ms + 4ms) = 15ms */
      adc_synced = 1U;
    }

    for (c = 0; c < 3U; c++)
    {
      for (m = 0; m < 2U; m++)
      {
        vmin[c][m] =  0x7FFFFFFF;
        vmax[c][m] = -0x7FFFFFFF;
      }
    }

    for (n = 0; n < 8U; n++)
    {
      for (c = 0; c < 3U; c++)
      {
        uint32_t raw   = 0U;
        uint32_t guard = 0U;
        AD7767_Status_t st;

        m = (uint8_t)(n & 1U);        /* 偶数次 HAL, 奇数次 直驱 */

        /* 等一个"新鲜"的窗口起点: 先等 DRDY 变高(本周期结束/寄存器更新),
         * 再等它变低(= 新数据就绪 = 窗口起点)。
         * 只等"低"不行: 低电平占 98.4%, 会立刻返回, 读的起点落在窗口中部,
         * 于是"这一读属于哪次转换"不确定, 两侧统计就不可比了。 */
        while (AD7767_DrdyIsLow(c) == 1U && guard < 100000U) { guard++; }
        if (guard >= 100000U) { cnt_miss[c]++; continue; }     /* 卡在低电平 */
        guard = 0U;
        while (AD7767_DrdyIsLow(c) == 0U && guard < 100000U) { guard++; }
        if (guard >= 100000U) { cnt_miss[c]++; continue; }     /* 卡在高电平 */

        st = (m == 0U) ? AD7767_ReadRaw24(c, &raw)
                       : AD7767_ReadRaw24Isr(c, &raw);

        if (st == AD7767_OK)
        {
          int32_t s = AD7767_Sign24(raw);

          last[c][m] = raw;
          if (s < vmin[c][m]) { vmin[c][m] = s; }
          if (s > vmax[c][m]) { vmax[c][m] = s; }
          ok_cnt[c][m]++;
        }
        else if (st == AD7767_ERR_NOT_READY) { cnt_ready[c]++; }
        else if (st == AD7767_ERR_LATE)      { cnt_late[c]++;  }
        else                                 { cnt_to[c]++;    }
      }
    }

    /* 命令路径结束, 把 SPI/CS 交还给采集管道 */
    w2_pipeline_resume();

    for (c = 0; c < 3U; c++)
    {
      for (m = 0; m < 2U; m++)
      {
        if (ok_cnt[c][m] == 0U)  /* 该方式一个点都没读到: 不显示无意义的极值 */
        {
          vmin[c][m] = 0;
          vmax[c][m] = 0;
        }
      }
    }

    /* 三路全线失败 -> 清掉同步标志, 下条命令自动重做 SYNC/PD 复位。
     * 否则一旦首次同步时器件尚未就绪, 就会永远卡在"未同步"状态。 */
    if ((ok_cnt[0][0] + ok_cnt[0][1] + ok_cnt[1][0] + ok_cnt[1][1]
         + ok_cnt[2][0] + ok_cnt[2][1]) == 0U)
    {
      adc_synced = 0U;
    }

    resp_len = snprintf(response, sizeof(response),
      "AD7767 24-bit | 8 samples/ch, alternate windows (even=HAL, odd=direct)\r\n"
      "CH1 HAL ok=%u last=0x%06lX pkpk=%ld | DIR ok=%u last=0x%06lX pkpk=%ld\r\n"
      "CH2 HAL ok=%u last=0x%06lX pkpk=%ld | DIR ok=%u last=0x%06lX pkpk=%ld\r\n"
      "CH3 HAL ok=%u last=0x%06lX pkpk=%ld | DIR ok=%u last=0x%06lX pkpk=%ld\r\n"
      "err late=%u/%u/%u ready=%u/%u/%u to=%u/%u/%u miss=%u/%u/%u\r\n",
      (unsigned)ok_cnt[0][0], (unsigned long)last[0][0], (long)(vmax[0][0] - vmin[0][0]),
      (unsigned)ok_cnt[0][1], (unsigned long)last[0][1], (long)(vmax[0][1] - vmin[0][1]),
      (unsigned)ok_cnt[1][0], (unsigned long)last[1][0], (long)(vmax[1][0] - vmin[1][0]),
      (unsigned)ok_cnt[1][1], (unsigned long)last[1][1], (long)(vmax[1][1] - vmin[1][1]),
      (unsigned)ok_cnt[2][0], (unsigned long)last[2][0], (long)(vmax[2][0] - vmin[2][0]),
      (unsigned)ok_cnt[2][1], (unsigned long)last[2][1], (long)(vmax[2][1] - vmin[2][1]),
      (unsigned)cnt_late[0], (unsigned)cnt_late[1], (unsigned)cnt_late[2],
      (unsigned)cnt_ready[0], (unsigned)cnt_ready[1], (unsigned)cnt_ready[2],
      (unsigned)cnt_to[0], (unsigned)cnt_to[1], (unsigned)cnt_to[2],
      (unsigned)cnt_miss[0], (unsigned)cnt_miss[1], (unsigned)cnt_miss[2]);
  }
  else if (strcmp(cmd, "dwt") == 0)
  {
    /* 临时自检命令 (Step 2): 以 HAL_Delay 为基准校验 DWT->CYCCNT 走时。
     * 本 HAL 版本 HAL_Delay(n) 内部 wait = n + uwTickFreq, 判据是
     * (uwTick - tickstart) < wait, 所以 HAL_Delay(10) 实际等
     * (10, 11] ms (起点距上一个 1ms tick 越近, 等得越久)
     * → 期望 1.680e6 ~ 1.848e6 拍, 且三次测量彼此相差应在 ~168000 拍内。 */
    uint32_t c0, c1, c2, c3;
    uint32_t d1, d2, d3;

    c0 = AD7767_NowCycles();  HAL_Delay(10);
    c1 = AD7767_NowCycles();  HAL_Delay(10);
    c2 = AD7767_NowCycles();  HAL_Delay(10);
    c3 = AD7767_NowCycles();

    d1 = c1 - c0;
    d2 = c2 - c1;
    d3 = c3 - c2;

    if ((d1 == 0u) && (d2 == 0u) && (d3 == 0u))
    {
      resp_len = snprintf(response, sizeof(response),
        "DWT: CYCCNT 未计数 -> 查 TRCENA / CYCCNTENA / DwtInit() 是否被调用\r\n");
    }
    else
    {
      resp_len = snprintf(response, sizeof(response),
        "DWT @168MHz (168000 cyc = 1000us)\r\n"
        "HAL_Delay(10): %lu / %lu / %lu cyc\r\n"
        "             = %lu / %lu / %lu us\r\n"
        "expect 1680000~1848000 cyc (10~11ms)\r\n",
        (unsigned long)d1, (unsigned long)d2, (unsigned long)d3,
        (unsigned long)(d1 / AD7767_CYC_PER_US),
        (unsigned long)(d2 / AD7767_CYC_PER_US),
        (unsigned long)(d3 / AD7767_CYC_PER_US));
    }
  }
  else if (strcmp(cmd, "trig") == 0)
  {
    /* Step 4 验收命令: DRDY 沿计数 + 用 DWT 差值反算秒频率。
     * 为什么不用 "HAL_Delay(1000) 前后各读一次":
     *   本函数跑在 lwIP 收包上下文 (tcp_recv 回调链), 阻塞 1s 会拖死
     *   TCP 状态机 (ACK/窗口更新停摆), 客户端甚至可能超时断开。
     * 所以用"两枪法": 首次只记基准; 之后每次用差值算速率, 并把本次当新基准,
     * 于是连续发 'trig' 每两次就能得到一个测量值。 */
    static uint32_t base_cyc = 0U;
    static uint32_t base_trig[AD7767_CH_COUNT];
    static uint8_t  have_base = 0U;
    uint32_t now_cyc = AD7767_NowCycles();
    const volatile AD7767_Ch_t *p[AD7767_CH_COUNT];
    uint32_t cur_trig[AD7767_CH_COUNT];
    uint32_t rate[AD7767_CH_COUNT];
    uint8_t  c;
    int      used;

    for (c = 0; c < AD7767_CH_COUNT; c++)
    {
      p[c] = AD7767_GetCh(c);
      cur_trig[c] = (p[c] != NULL) ? p[c]->trig_total : 0U;
      rate[c]     = 0U;
    }

    if (have_base == 0U)
    {
      base_cyc = now_cyc;
      for (c = 0; c < AD7767_CH_COUNT; c++)
      {
        base_trig[c] = cur_trig[c];
      }
      have_base = 1U;
      resp_len = snprintf(response, sizeof(response),
        "trig: baseline taken (cyc=%lu), send 'trig' again after >=0.5s\r\n",
        (unsigned long)base_cyc);
    }
    else
    {
      /* 无符号差: CYCCNT 32 位 25.6s 回绕, 直接相减依然正确 */
      uint32_t dcyc = (uint32_t)(now_cyc - base_cyc);

      /* 门槛取 0.5s (84e6 拍): 再短的话 ±1 个沿就能把结果拉开好几个百分点,
       * 而 0.5s 已能给到 ±6 次/32000 的分辨率, 够判 ±1% 门禁。 */
      if (dcyc < (uint32_t)(AD7767_CYC_PER_US * 500000u))
      {
        resp_len = snprintf(response, sizeof(response),
          "trig: only %lu us since baseline, wait >=0.5s (baseline kept)\r\n",
          (unsigned long)(dcyc / AD7767_CYC_PER_US));
      }
      else
      {
        for (c = 0; c < AD7767_CH_COUNT; c++)
        {
          /* 32 位乘法会溢出: 32000 沿 x 1.68e8 = 5.4e12 -> 必须 64 位中间量 */
          rate[c] = (uint32_t)(((uint64_t)(cur_trig[c] - base_trig[c])
                                * ((uint64_t)AD7767_CYC_PER_US * 1000000ULL)) / dcyc);
          base_trig[c] = cur_trig[c];
        }
        base_cyc = now_cyc;

        used = snprintf(response, sizeof(response),
          "DRDY edges over %lu us\r\n",
          (unsigned long)(dcyc / AD7767_CYC_PER_US));
        used = clamp_len(used, (int)sizeof(response));

        /* 逐通道一行 (分两次 snprintf 拼接, 避免一个 20+ 参数的超长格式串)
         * ok 百分比用"千分比取整"打印, 不用浮点。 */
        for (c = 0; c < AD7767_CH_COUNT; c++)
        {
          uint32_t okpm    = 0U;
          uint32_t trig_now;

          if (p[c] == NULL)
          {
            continue;
          }
          /* 先读 ok 再读 trig_total: ISR 里也是先 trig_total++ 再 ok++,
           * 按这个顺序读能保证 ok <= trig (反过来会看到 ok 比 trig 多几个,
           * 那是读取间隔里新到的沿, 纯显示问题, 但会让人误以为计数错)。
           * 分母必须用 trig_now (后读的那个), 不能用函数开头取的快照,
           * 否则会算出 100.1% 这种"超过 100"的百分比。 */
          trig_now = p[c]->trig_total;
          if (trig_now != 0U)
          {
            okpm = (uint32_t)(((uint64_t)p[c]->ok * 1000ULL) / trig_now);
          }

          used += snprintf(response + used, sizeof(response) - (size_t)used,
            "CH%u trig=%lu rate=%lu/s ok=%lu(%lu.%lu%%) blk=%ld\r\n"
            "     dur=%lu min=%lu max=%lu drop=%lu skip=%lu\r\n",
            (unsigned)(c + 1U),
            (unsigned long)trig_now, (unsigned long)rate[c],
            (unsigned long)p[c]->ok,
            (unsigned long)(okpm / 10U), (unsigned long)(okpm % 10U),
            (long)p[c]->block,
            (unsigned long)p[c]->blk_dur_cyc,
            (unsigned long)p[c]->blk_dur_min,
            (unsigned long)p[c]->blk_dur_max,
            (unsigned long)p[c]->blk_drop,
            (unsigned long)p[c]->skip);
          used = clamp_len(used, (int)sizeof(response));
        }

        {
          int n = snprintf(response + used, sizeof(response) - (size_t)used,
            "late=%lu/%lu/%lu ready=%lu/%lu/%lu to=%lu/%lu/%lu\r\n"
            "expect dur=126000cyc(0.75ms, 24pt); CH1 skip~1.6%% late~7%%\r\n",
            (unsigned long)p[0]->late, (unsigned long)p[1]->late, (unsigned long)p[2]->late,
            (unsigned long)p[0]->err_ready, (unsigned long)p[1]->err_ready, (unsigned long)p[2]->err_ready,
            (unsigned long)p[0]->err_timeout, (unsigned long)p[1]->err_timeout, (unsigned long)p[2]->err_timeout);

          used += clamp_len(n, (int)(sizeof(response) - (size_t)used));
        }

        resp_len = used;
      }
    }
  }
  else if (strcmp(cmd, "sync") == 0)
  {
    /* 三路 DRDY 同步性诊断 (2026-10-22)。
     * 两枪法: 本函数跑在 lwIP 收包上下文, 阻塞 10s 会拖死 TCP 状态机。
     *
     * 第 1 枪: 停采集 -> 唤醒器件 -> 启动诊断(只留 PH12 触发)
     * 第 2 枪(>=10s): 出统计 -> 停诊断 -> 恢复采集
     *
     * 主判据是"跨窗口漂移"而非单次时差: 不同源在某一瞬间也可能刚好重合,
     * 但频差会让相位持续滑动, 必然在窗口之间体现为全低占比变化。 */
    if (AD7767_SyncIsRunning() == 0U)
    {
      w2_pipeline_pause();        /* 关 EXTI/TIM6: 采集与诊断不能同时跑 */
      AD7767_InitAll();           /* 三片默认 PowerDown, 不唤醒就没有 DRDY */
      AD7767_SyncStart();         /* 内部重开 EXTI15_10, 但只留 PH12 */
      resp_len = snprintf(response, sizeof(response),
        "sync: started, acquisition PAUSED.\r\n"
        "send 'sync' again after >=10s ('syncend' to abort)\r\n");
    }
    else
    {
      const AD7767_SyncDiag_t *d = AD7767_SyncGet();
      /* 时长用"触发数"换算: 32 个边沿 = 1ms, 永不回绕。
       * 不能用 DWT 差值 —— CYCCNT 是 32 位, 168MHz 下 25.6s 回绕,
       * 实测跑 68s 会被算成 17s(60s 窗口统计因此对不上)。 */
      uint32_t ems = d->total_edges / 32U;

      if (d->total_edges < 320000U)     /* < 10 s */
      {
        resp_len = snprintf(response, sizeof(response),
          "sync: only %lu ms, need >=10s (still sampling)\r\n",
          (unsigned long)ems);
      }
      else if (d->total_edges == 0U)    /* 理论上走不到, 保险 */
      {
        AD7767_SyncStop();
        w2_pipeline_resume();
        resp_len = snprintf(response, sizeof(response),
          "sync: NO-DATA, 0 edges.\r\n"
          "check: 'adc' ran? PH12 wired? device powered?\r\n");
      }
      else
      {
        uint32_t e    = d->total_edges;
        uint32_t ll   = d->combo[3];
        uint32_t c2   = d->combo[2];
        uint32_t cmax = ll;
        uint32_t llpm, c2pm, otherpm, cmaxpm;
        uint32_t s1n  = e - d->no_ch1;
        uint32_t s3n  = e - d->no_ch3;
        uint32_t wmin = 0xFFFFFFFFUL, wmax = 0U, wdrift = 0U;
        uint8_t  p1, p3, i;
        const char *verdict;

        if (d->combo[2] > cmax) { cmax = d->combo[2]; }
        if (d->combo[1] > cmax) { cmax = d->combo[1]; }
        if (d->combo[0] > cmax) { cmax = d->combo[0]; }

        llpm   = (uint32_t)(((uint64_t)ll   * 100000ULL) / e);
        c2pm   = (uint32_t)(((uint64_t)c2   * 100000ULL) / e);
        cmaxpm = (uint32_t)(((uint64_t)cmax * 100000ULL) / e);
        otherpm = 100000UL - llpm - c2pm;      /* c1 + c0 合并显示 */
        p1 = hist_pct(d->skew1, AD7767_SYNC_SKEW_MAX, s1n, 99U);
        p3 = hist_pct(d->skew3, AD7767_SYNC_SKEW_MAX, s3n, 99U);

        for (i = 0U; i < d->win_cnt; i++)
        {
          uint32_t r = (uint32_t)(((uint64_t)d->win_ll[i] * 100000ULL) / AD7767_SYNC_WIN_EDGES);
          if (r < wmin) { wmin = r; }
          if (r > wmax) { wmax = r; }
        }
        if (d->win_cnt > 0U)
        {
          wdrift = (uint32_t)((wmax - wmin) / 100U);   /* 单位 0.01% */
        }

        /* 先排"CH3 根本没信号", 否则会被误读成固定偏移(这是最危险的误判)。 */
        if ((uint64_t)d->no_ch3 * 100ULL >= (uint64_t)e * 95ULL)
        {
          verdict = "NO-EDGE (CH3 never low)";
        }
        else if ((llpm >= 99500U) && (p1 <= 2U) && (p3 <= 2U) && (wdrift <= 100U))
        {
          verdict = "LOCKED (same clock)";
        }
        else if ((cmaxpm >= 99000U) && (wdrift <= 100U))
        {
          verdict = "FIXED-SKEW (constant offset)";
        }
        else
        {
          verdict = "DRIFTING (not same source)";
        }

        AD7767_SyncStop();

        resp_len = snprintf(response, sizeof(response),
          "sync: %lu ms edges=%lu\r\n"
          " combo: LL=%lu.%02lu%% c2=%lu.%02lu%% other=%lu.%02lu%%\r\n"
          " skew1: p99=%u(%uns) n=%lu  skew3: p99=%u(%uns) n=%lu\r\n"
          " win=%u drift=%lu.%02lu%%\r\n"
          " verdict: %s\r\n",
          (unsigned long)ems, (unsigned long)e,
          (unsigned long)(llpm / 1000UL), (unsigned long)((llpm % 1000UL) / 10UL),
          (unsigned long)(c2pm / 1000UL), (unsigned long)((c2pm % 1000UL) / 10UL),
          (unsigned long)(otherpm / 1000UL), (unsigned long)((otherpm % 1000UL) / 10UL),
          (unsigned)p1, (unsigned)(p1 * AD7767_SYNC_TICK_NS), (unsigned long)s1n,
          (unsigned)p3, (unsigned)(p3 * AD7767_SYNC_TICK_NS), (unsigned long)s3n,
          (unsigned)d->win_cnt,
          (unsigned long)(wdrift / 100UL), (unsigned long)(wdrift % 100UL),
          verdict);

        w2_pipeline_resume();
      }
    }
  }
  else if (strcmp(cmd, "syncend") == 0)
  {
    /* 兜底退出: 防止忘记发第二枪导致采集一直停着。 */
    if (AD7767_SyncIsRunning() != 0U)
    {
      AD7767_SyncStop();
      w2_pipeline_resume();
      resp_len = snprintf(response, sizeof(response),
        "sync: aborted, acquisition resumed\r\n");
    }
    else
    {
      resp_len = snprintf(response, sizeof(response),
        "sync: not running\r\n");
    }
  }
  else
  {
    return NULL;  /* 不匹配 → echo 原数据 */
  }

  /* snprintf 的返回值是"本应写入的长度"(不含 '\0'), 可能大于缓冲区实际容量。
   * 必须先夹紧, 否则下面的 memcpy 会越过 response[] 尾部读栈上数据。 */
  if (resp_len < 0)
    resp_len = 0;
  if (resp_len > (int)sizeof(response) - 1)
    resp_len = (int)sizeof(response) - 1;

  {
    struct pbuf *tx_pbuf = pbuf_alloc(PBUF_TRANSPORT, resp_len, PBUF_RAM);
    if (tx_pbuf != NULL)
      memcpy(tx_pbuf->payload, response, resp_len);
    return tx_pbuf;
  }
}


/* ========================================================================== */
/*  命令处理入口: 先尝试二进制帧，再尝试文本命令，都不匹配则 echo               */
/* ========================================================================== */

static struct pbuf *tcp_echoserver_process_command(struct pbuf *rx_pbuf, struct tcp_echoserver_struct *es)
{
  uint8_t *data;
  uint16_t len;
  int binary_cmd;
  struct pbuf *resp;

  len = rx_pbuf->tot_len;
  if (len == 0)
    return NULL;

  data = (uint8_t *)rx_pbuf->payload;

  /* 1. 尝试二进制帧解析 */
  binary_cmd = tcp_echoserver_parse_binary_frame(data, len);
  if (binary_cmd >= 0)
  {
    resp = tcp_echoserver_handle_binary_cmd((uint8_t)binary_cmd, es, data);
    if (resp != NULL)
      return resp;
    /* 二进制命令处理失败, 回退到 echo */
  }

  /* 2. 尝试文本命令 */
  resp = tcp_echoserver_handle_text_cmd((const char *)data, len);
  if (resp != NULL)
    return resp;

  /* 3. 都不匹配 → NULL, 调用者将原数据 echo 回去 */
  return NULL;
}


/* ========================================================================== */
/*  帧校验工具                                                                 */
/* ========================================================================== */

/**
  * @brief  简单求和校验 (8 位累加和)
  * @param  data: 数据指针
  * @param  len:  数据长度
  * @retval 低 8 位校验和
  * @note   算法沿用老协议的 IAP_DataCheck, 上位机不要改, 否则与历史记录不兼容
  */
static uint8_t iap_data_check(uint8_t *data, uint16_t len)
{
  uint8_t sum = 0;
  uint16_t i;
  for (i = 0; i < len; i++)
  {
    sum += data[i];
  }
  return sum;
}

/**
  * @brief  W2 块值入口: 驱动每出一个块(当前 24 点)就调一次 (中断上下文!)
  * @param  ch    0..2
  * @param  point 该块的平均码值 (已符号扩展的 24bit, 范围 ±2^23)
  * @note   2026-12-14 改造: 本函数不再直接推 FIFO, 只把移位后的块值写进该通道
  *         的单槽锁存位(新值覆盖旧值)。真正入队由 TIM6 的 w2_timer_tick() 以
  *         固定 1ms 周期完成 —— 组包节拍由 MCU 定时器控制, 与出块时刻解耦。
  *         2026-12-15: 非收集通道(AD7767_COLLECT_CH_MASK)在这里被挡掉 —— 该路
  *         DRDY/SPI/平均照常跑, 只是结果不进锁定链路, 帧内填 0。
  */
static void w2_block_sink(uint8_t ch, int32_t point)
{
  if ((stream_enabled == 0U) || (ch >= SPI_CHAN_NUM))
    return;

  /* 收集档位过滤: 三片都转换, 但只把"被收集"通道的块值送到下游。
   * 放在移位之前 —— 非收集通道连锁存位都不更新(保持 0), 组帧时自然填 0。 */
  if (!AD7767_CH_COLLECT(ch))
    return;

  /* 输出位宽: 19bit 模式把 24bit 块值右移 5 位 (旧系统兼容刻度)。
   * 仍是整条采样链路唯一的移位出口 —— 从入队前移到入锁存位前, 语义不变:
   * 所有点都经过这里, 后面的打包逻辑一行都不用动。 */
  block_latch[ch] = AD7767_ApplyStreamBits(point);
}

/**
  * @brief  TIM6 1ms 中断调用: 把三路锁存位搬进 ch_fifo 并置发送标志
  * @note   只做内存搬运, 不碰 SPI、不调 lwIP (NO_SYS=1, tcp_write 必须留主循环)。
  *         搬运节拍固定 1ms, 与 ADC 出块周期(0.75ms)不同源也不需要对齐 —— 取的是
  *         RAM 里已算好的块值。队列满则丢该点, 不覆盖未发数据。
  */
void w2_timer_tick(void)
{
  uint8_t  c;
  uint16_t w;
  uint32_t u;
  uint8_t *slot;

  if (stream_enabled == 0U)
    return;

  for (c = 0; c < SPI_CHAN_NUM; c++)
  {
#if (AD7767_POWERED_CH_MASK != 0)
    if (!AD7767_CH_POWERED(c))     /* 掉电通道没有新块, 不搬运(组帧时照样填 0) */
      continue;
#endif
    w = ch_wr[c];
    if ((uint16_t)(w - ch_rd[c]) >= CH_FIFO_PTS)
      continue;                    /* 队列满: 丢该点, 不覆盖未发数据 */

    /* 24bit 大端: int32 补码低 3 字节。移位已在 sink 里做过, 这里只搬运。 */
    u    = (uint32_t)block_latch[c];
    slot = ch_fifo[c][(uint16_t)(w % CH_FIFO_PTS)];
    slot[0] = (uint8_t)(u >> 16);
    slot[1] = (uint8_t)(u >> 8);
    slot[2] = (uint8_t)(u);

    ch_wr[c] = (uint16_t)(w + 1U);
    w2_point_cnt++;
  }
  w2_due = 1U;                     /* 通知主循环: 本轮有新点, 可以尝试组帧 */
}


/* ========================================================================== */
/*  流式 SPI 数据推送 (在主循环中调用)                                          */
/* ========================================================================== */

/**
  * @brief  主循环调用: 三路都满 80 点 → 填帧尾 + 发送 + 清下标
  * @note   帧头/帧尾/CRC 只在这里填, ISR 只写数据区 -> 不会发出半帧。
  */
void tcp_echoserver_spi_stream_poll(void)
{
  struct tcp_echoserver_struct *es;
  uint8_t *tx;
  uint16_t tail;
  uint32_t now;
  err_t err;
  uint8_t c;
  uint8_t all_full = 1U;
  uint8_t ch3_ok = 0U;      /* CH3 是否够 80 点 (0 = 本帧降级填 0) */

  if (stream_enabled == 0U)
    return;

  /* ---- TIM6 节拍门控 (2026-12-14) ----
   * 只有 TIM6 搬过一次锁存位(w2_due=1)才尝试组帧。这样组包节奏由 MCU 定时器
   * 统一控制, 与 ADC 出块时刻解耦。无 due 时本轮直接返回, 不对 ch_fifo 做任何操作。 */
  if (w2_due == 0U)
    return;
  w2_due = 0U;

  /* ---- 断流保护: 任一路 100 ms 没新点 -> 告警, 且不发半帧 ---- */
  now = AD7767_NowCycles();
  if (w2_point_cnt != w2_last_cnt)
  {
    w2_last_cnt = w2_point_cnt;
    w2_last_cyc = now;
    stream_stalled = 0U;
    stream_drop_consec = 0U;
  }
  else if ((uint32_t)(now - w2_last_cyc) > W2_STALL_CYC)
  {
    stream_stalled = 1U;
  }

  /* ---- 组帧条件 (2026-10-23 起为降级模式) ----
   * 原口径: 三路都攒够 80 点才发帧。
   * 问题: CH3 的 DRDY 硬件仍在 PA15(PE8 未飞线), 采集侧永远 0 点 ->
   *       实测 0x05 后 frames=0 / drop=0, 一帧都发不出来。
   * 现在: CH1/CH2 必须各 80 点; CH3 不足则数据区填 0 并累加 stream_ch3_miss,
   *       同时**不推进** CH3 的读指针(它已有的点一个都不丢, 飞线后自动恢复)。
   * 要回到"三路必须齐全"的严格口径, 把 ch3_ok 的判断改成参与 all_full 即可。 */
  for (c = 0; c < SPI_CHAN_NUM; c++)
  {
    uint16_t avail = (uint16_t)(ch_wr[c] - ch_rd[c]);

    if ((c == 2U) && (AD7767_POWERED_CH_MASK != 5U))
    {
      ch3_ok = (avail >= SPI_SAMPLE_NUM) ? 1U : 0U;   /* 可选通道, 不阻塞发帧 */
      continue;
    }
    /* mask=5 (只 CH3): CH3 是唯一数据源, 不再走"可选"分支, 落到下面按
     * 必须通道检查; 齐不齐由 all_full 决定, 不齐就整帧不发。 */
#if (AD7767_POWERED_CH_MASK != 0)
    /* 掉电器件实验: 未唤醒的器件没有数据, 不参与 all_full。
     * 统一走 AD7767_CH_POWERED 宏, 各档位 (mask=1/2/3) 自动适配。 */
    if (!AD7767_CH_POWERED(c))
    {
      continue;
    }
#endif

    if (avail < SPI_SAMPLE_NUM)
    {
      all_full = 0U;
      break;
    }
  }
  if (all_full == 0U)
    return;

#if (AD7767_POWERED_CH_MASK == 5U)
  /* 只 CH3: 上面已通过 all_full 检查, CH3 不是可选通道, 要按"有数据"处理;
   * 否则下面的填充分支会把它整段写成 0, 读指针也不会推进。 */
  ch3_ok = 1U;
#endif

  if ((ch3_ok == 0U) && AD7767_CH_POWERED(AD7767_CH3))
  {
    stream_ch3_miss++;      /* 可观测: 有多少帧是在 CH3 缺数据的情况下发出的 */
  }

  es = tcp_echoserver_stream_es;
  if (es == NULL || es->pcb == NULL)
    return;

  /* 发送队列不够就等下一轮主循环。队列有 2 帧深度, 这几毫秒不会丢点。 */
  if (tcp_sndbuf(es->pcb) < PKT_FRAME_LEN)
    return;

  tx   = stream_frame;
  tail = PKT_TAIL_OFS;

  /* ---- 从三路队列里各取 80 点, 按 24bit 大端铺进数据区 ----
   * CH3 不足 80 点时整段填 0: 让上位机明确看到"这一路没有数据"。
   * 不沿用上一帧旧值 —— 那会造出看起来正常、实际是历史值的假数据点。 */
  for (c = 0; c < SPI_CHAN_NUM; c++)
  {
    uint16_t r = ch_rd[c];
    uint16_t i;

    for (i = 0; i < SPI_SAMPLE_NUM; i++)
    {
      uint16_t o = (uint16_t)(PKT_HDR_LEN + (uint16_t)c * PKT_CH_BYTES + i * 3U);

      /* 掉电器件实验(mask!=0): 未唤醒通道整段填 0。CH3 唤醒但不足 80 点也填 0
       * (不沿用上一帧旧值, 那会造出看似正常实为历史值的假数据点)。
       * 统一走 AD7767_CH_POWERED 判断, mask=0 时宏恒真, 只剩 ch3_ok 逻辑。 */
      if (!AD7767_CH_POWERED(c) || ((c == 2U) && (ch3_ok == 0U)))
      {
        tx[o + 0U] = 0x00U;
        tx[o + 1U] = 0x00U;
        tx[o + 2U] = 0x00U;
      }
      else
      {
        const uint8_t *s = ch_fifo[c][(uint16_t)((r + i) % CH_FIFO_PTS)];

        tx[o + 0U] = s[0];
        tx[o + 1U] = s[1];
        tx[o + 2U] = s[2];
      }
    }
  }

  /* 帧头是常量, 0x05 时已填过; 这里保持 tail 之外的字节不动 */

  /* ---- 温湿度快照 (HDC1010, 2026-10-26) ----
   * 塞进旧协议 CoilTemp(727)/CoilHumi(729) 的位置与单位:
   *   温度 int16 大端 0.01°C, 湿度 uint16 大端 0.01%RH。
   * 帧长与字段位置不变, PC 端解析不受影响。
   * 读不到/过期就写超量程哨兵 (0x7FFF / 0xFFFF) —— 上位机按"超出物理量程"
   * 判定无效即可, 不需要额外标志位, 也不用改帧格式。
   * 必须在 iap_data_check() 之前写: 校验和要覆盖这两个字段。 */
  {
    HDC1010_Data_t hd;
    int16_t        t01;
    uint16_t       h01;

    HDC1010_GetLatest(&hd);
    if ((hd.valid != 0U) && (hd.online != 0U) && (hd.age_ms <= HDC1010_STALE_MS))
    {
      t01 = hd.temp_c01;
      h01 = hd.rh01;
    }
    else
    {
      t01 = HDC1010_TEMP_INVALID;
      h01 = HDC1010_HUMI_INVALID;
    }

    tx[tail + 0] = (uint8_t)((uint16_t)t01 >> 8);
    tx[tail + 1] = (uint8_t)((uint16_t)t01 & 0xFFU);
    tx[tail + 2] = (uint8_t)(h01 >> 8);
    tx[tail + 3] = (uint8_t)(h01 & 0xFFU);
  }
  tx[tail + 4] = (uint8_t)(spi_pkg_index >> 8);
  tx[tail + 5] = (uint8_t)(spi_pkg_index & 0xFF);
  spi_pkg_index++;

  tx[PKT_CRC_OFS] = iap_data_check(tx, PKT_CRC_OFS);
  tx[tail + 7]  = 0xAD;
  tx[tail + 8]  = 0xDA;
  tx[tail + 9]  = 0xDD;
  tx[tail + 10] = 0xAA;

  err = tcp_write(es->pcb, tx, PKT_FRAME_LEN, TCP_WRITE_FLAG_COPY);
  if (err != ERR_OK)
  {
    stream_drop_cnt++;
    stream_drop_consec++;
    return;
  }

  /* 已经在 tcp_write 里 COPY 走了, 现在把这 80 个点从队列里正式"消费"掉。
   * 关中断: 保证 rd 的推进与 ISR 的 wr 比较是原子的。 */
  __disable_irq();
  ch_rd[0] = (uint16_t)(ch_rd[0] + SPI_SAMPLE_NUM);
  ch_rd[1] = (uint16_t)(ch_rd[1] + SPI_SAMPLE_NUM);
  if (ch3_ok != 0U)
  {
    /* CH3 本帧没被消费, 读指针不动: 它攒下的点一个都不丢 */
    ch_rd[2] = (uint16_t)(ch_rd[2] + SPI_SAMPLE_NUM);
  }
  __enable_irq();
    

  tcp_output(es->pcb);
  w2_frame_cnt++;
  stream_drop_consec = 0;
  stream_stalled = 0;
}


/* ========================================================================== */
/*  服务器初始化                                                               */
/* ========================================================================== */

/**
  * @brief  Initializes the tcp echo server
  */
void tcp_echoserver_init(void)
{
  /* W2 管道 -> 帧缓冲: 注册"块到达"回调 (由 AD7767 驱动在出块时调用) */
  AD7767_SetBlockSink(w2_block_sink);

  /* ---- TIM6: 1ms 搬运节拍 (2026-12-14) ----
   * 全裸寄存器配置, 不进 .ioc (交接说明 §5.21: CubeMX 不认手加的 TIM6 键,
   * GENERATE 会删掉用户代码)。APB1 定时器时钟 84MHz:
   *   PSC=83, ARR=999 -> 84MHz/84/1000 = 1kHz = 1ms。
   * 初始化顺序按 §5.22: CR1=URS(保持停止) -> PSC/ARR -> EGR=UG -> SR=0 -> DIER=UIE
   *   -> NVIC(优先级 2, 低于 DRDY 的 1) -> CEN 启动。SR=0 必须在开中断前, 否则
   *   一开中断就白进一次。 */
  __HAL_RCC_TIM6_CLK_ENABLE();
  TIM6->CR1  = TIM_CR1_URS;        /* 保持停止, 只由更新事件置标志 */
  TIM6->PSC  = 83U;
  TIM6->ARR  = 999U;
  TIM6->EGR  = TIM_EGR_UG;         /* 装载 PSC/ARR */
  TIM6->SR   = 0U;                 /* 清挂起, 防止开中断瞬间白进一次 */
  TIM6->DIER = TIM_DIER_UIE;
  HAL_NVIC_SetPriority(TIM6_DAC_IRQn, 2U, 0U);
  HAL_NVIC_EnableIRQ(TIM6_DAC_IRQn);
  TIM6->CR1 |= TIM_CR1_CEN;        /* 启动 */

  tcp_echoserver_pcb = tcp_new();

  if (tcp_echoserver_pcb != NULL)
  {
    err_t err;

    err = tcp_bind(tcp_echoserver_pcb, IP_ADDR_ANY, TCP_ECHO_PORT);

    if (err == ERR_OK)
    {
      tcp_echoserver_pcb = tcp_listen(tcp_echoserver_pcb);
      tcp_accept(tcp_echoserver_pcb, tcp_echoserver_accept);
    }
    else
    {
      memp_free(MEMP_TCP_PCB, tcp_echoserver_pcb);
    }
  }

  /* TIM7 的 200us 旧采集路径已被 W2 管道取代 (Step 7), 这里不再启动它。 */
}


/* ========================================================================== */
/*  LwIP 回调: accept                                                          */
/* ========================================================================== */

static err_t tcp_echoserver_accept(void *arg, struct tcp_pcb *newpcb, err_t err)
{
  err_t ret_err;
  struct tcp_echoserver_struct *es;

  LWIP_UNUSED_ARG(arg);
  LWIP_UNUSED_ARG(err);

  tcp_setprio(newpcb, TCP_PRIO_MIN);

  es = (struct tcp_echoserver_struct *)mem_malloc(sizeof(struct tcp_echoserver_struct));
  if (es != NULL)
  {
    es->state     = ES_ACCEPTED;
    es->pcb       = newpcb;
    es->retries   = 0;
    es->p         = NULL;
    es->streaming = 0;
    es->pending_ip_switch = 0xFFU;   /* 初始无待切换 IP */

    tcp_arg(newpcb, es);
    tcp_recv(newpcb, tcp_echoserver_recv);
    tcp_err(newpcb, tcp_echoserver_error);
    tcp_poll(newpcb, tcp_echoserver_poll, 0);

    ret_err = ERR_OK;
  }
  else
  {
    tcp_echoserver_connection_close(newpcb, es);
    ret_err = ERR_MEM;
  }
  return ret_err;
}


/* ========================================================================== */
/*  LwIP 回调: recv                                                            */
/* ========================================================================== */

static err_t tcp_echoserver_recv(void *arg, struct tcp_pcb *tpcb, struct pbuf *p, err_t err)
{
  struct tcp_echoserver_struct *es;
  err_t ret_err;

  LWIP_ASSERT("arg != NULL", arg != NULL);
  es = (struct tcp_echoserver_struct *)arg;

  /* 客户端关闭连接 */
  if (p == NULL)
  {
    es->state = ES_CLOSING;
    if (es->p == NULL)
    {
      /* 清理流式发送状态 */
      if (tcp_echoserver_stream_es == es)
        tcp_echoserver_stream_es = NULL;
      tcp_echoserver_connection_close(tpcb, es);
    }
    else
    {
      tcp_sent(tpcb, tcp_echoserver_sent);
      tcp_echoserver_send(tpcb, es);
    }
    ret_err = ERR_OK;
  }
  else if (err != ERR_OK)
  {
    if (p != NULL)
    {
      es->p = NULL;
      pbuf_free(p);
    }
    ret_err = err;
  }
  else if (es->state == ES_ACCEPTED)
  {
    /* 第一包数据: 尝试命令匹配 */
    es->state = ES_RECEIVED;

    {
      struct pbuf *resp = tcp_echoserver_process_command(p, es);
      if (resp != NULL)
      {
        pbuf_free(p);
        es->p = resp;
      }
      else
      {
        es->p = p;  /* echo 原数据 */
      }
    }

    tcp_sent(tpcb, tcp_echoserver_sent);
    tcp_echoserver_send(tpcb, es);
    ret_err = ERR_OK;
  }
  else if (es->state == ES_RECEIVED)
  {
    if (es->p == NULL)
    {
      {
        struct pbuf *resp = tcp_echoserver_process_command(p, es);
        if (resp != NULL)
        {
          pbuf_free(p);
          es->p = resp;
        }
        else
        {
          es->p = p;
        }
      }
      tcp_echoserver_send(tpcb, es);
    }
    else
    {
      struct pbuf *ptr = es->p;
      pbuf_chain(ptr, p);
    }
    ret_err = ERR_OK;
  }
  else if (es->state == ES_CLOSING)
  {
    tcp_recved(tpcb, p->tot_len);
    es->p = NULL;
    pbuf_free(p);
    ret_err = ERR_OK;
  }
  else
  {
    tcp_recved(tpcb, p->tot_len);
    es->p = NULL;
    pbuf_free(p);
    ret_err = ERR_OK;
  }
  return ret_err;
}


/* ========================================================================== */
/*  LwIP 回调: error                                                           */
/* ========================================================================== */

static void tcp_echoserver_error(void *arg, err_t err)
{
  struct tcp_echoserver_struct *es;

  LWIP_UNUSED_ARG(err);

  es = (struct tcp_echoserver_struct *)arg;
  if (es != NULL)
  {
    /* 清理流式发送状态 */
    if (tcp_echoserver_stream_es == es)
      tcp_echoserver_stream_es = NULL;

    mem_free(es);
  }
}


/* ========================================================================== */
/*  LwIP 回调: poll                                                            */
/* ========================================================================== */

static err_t tcp_echoserver_poll(void *arg, struct tcp_pcb *tpcb)
{
  err_t ret_err;
  struct tcp_echoserver_struct *es;

  es = (struct tcp_echoserver_struct *)arg;
  if (es != NULL)
  {
    if (es->p != NULL)
    {
      tcp_sent(tpcb, tcp_echoserver_sent);
      tcp_echoserver_send(tpcb, es);
    }
    else
    {
      if (es->state == ES_CLOSING)
      {
        if (tcp_echoserver_stream_es == es)
          tcp_echoserver_stream_es = NULL;
        tcp_echoserver_connection_close(tpcb, es);
      }
    }
    ret_err = ERR_OK;
  }
  else
  {
    tcp_abort(tpcb);
    ret_err = ERR_ABRT;
  }
  return ret_err;
}


/* ========================================================================== */
/*  LwIP 回调: sent                                                            */
/* ========================================================================== */

static err_t tcp_echoserver_sent(void *arg, struct tcp_pcb *tpcb, u16_t len)
{
  struct tcp_echoserver_struct *es;

  LWIP_UNUSED_ARG(len);

  es = (struct tcp_echoserver_struct *)arg;
  es->retries = 0;

  if (es->p != NULL)
  {
    tcp_sent(tpcb, tcp_echoserver_sent);
    tcp_echoserver_send(tpcb, es);
  }
  else
  {
    /* ACK 已发完: 若有待切换 IP, 现在写 Flash + 切 netif, 然后关闭旧连接.
       必须在切换后关闭连接, 因为切 IP 后这条以旧 IP 建立的 pcb 已无效 */
    if (es->pending_ip_switch != 0xFFU)
    {
      uint8_t idx = es->pending_ip_switch;
      es->pending_ip_switch = 0xFFU;

      if (idx == NET_CONFIG_ENTRY_IDX)
        (void)net_config_restore_default();   /* 0x0B: 切回 idx 0 */
      else
        (void)net_config_select(idx);          /* 0x0A: 切到指定 idx */

      if (tcp_echoserver_stream_es == es)
        tcp_echoserver_stream_es = NULL;
      tcp_echoserver_connection_close(tpcb, es);
    }
    else if (es->state == ES_CLOSING)
    {
      if (tcp_echoserver_stream_es == es)
        tcp_echoserver_stream_es = NULL;
      tcp_echoserver_connection_close(tpcb, es);
    }
  }
  return ERR_OK;
}


/* ========================================================================== */
/*  数据发送                                                                   */
/* ========================================================================== */

static void tcp_echoserver_send(struct tcp_pcb *tpcb, struct tcp_echoserver_struct *es)
{
  struct pbuf *ptr;
  err_t wr_err = ERR_OK;

  while ((wr_err == ERR_OK) &&
         (es->p != NULL) &&
         (es->p->len <= tcp_sndbuf(tpcb)))
  {
    ptr = es->p;
    wr_err = tcp_write(tpcb, ptr->payload, ptr->len, 1);

    if (wr_err == ERR_OK)
    {
      u16_t plen;
      u8_t freed;

      plen = ptr->len;
      es->p = ptr->next;

      if (es->p != NULL)
      {
        pbuf_ref(es->p);
      }

      do
      {
        freed = pbuf_free(ptr);
      }
      while (freed == 0);

      tcp_recved(tpcb, plen);
    }
    else if (wr_err == ERR_MEM)
    {
      es->p = ptr;
    }
  }
}


/* ========================================================================== */
/*  连接关闭                                                                   */
/* ========================================================================== */

static void tcp_echoserver_connection_close(struct tcp_pcb *tpcb, struct tcp_echoserver_struct *es)
{
  tcp_arg(tpcb, NULL);
  tcp_sent(tpcb, NULL);
  tcp_recv(tpcb, NULL);
  tcp_err(tpcb, NULL);
  tcp_poll(tpcb, NULL, 0);

  if (es != NULL)
  {
    if (tcp_echoserver_stream_es == es)
      tcp_echoserver_stream_es = NULL;
    mem_free(es);
  }

  tcp_close(tpcb);
}

#endif /* LWIP_TCP */
