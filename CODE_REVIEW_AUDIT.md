# DP83848 工程整理与代码审计报告

> 整理基准：`DP83848-main.zip`（原始压缩包保留于工作区根目录作为备份）
> 目标目录：`D:\DP83848-WORK\DP83848-main`
> 说明：本次整理遵循**“清理目录与中间实验方案、同步注释与构建配置、暂不改动既有运行时逻辑 Bug”**原则。所有审计发现已在对应源码位置标出 `/* TODO(AUDIT-XX): ... */`，待逐条确认后再实施修复。

---

## 1. 目录与方案整理摘要

### 1.1 已删除的临时文件、垃圾目录与过时方案

| 类别 | 已删除内容 | 原因 |
|---|---|---|
| 临时脚本与补丁 | `_tmp_extract.py`、`fix_iap*.ps1`、`patches/` | 历史一次性脚本/未合入补丁 |
| AI/个人编辑器缓存 | `.codebuddy/`、`.obsidian/`、`.trae/`、`.claude/`、`CLAUDE-AND-MEMORY-说明.md` | 非工程源码、个人工作态残留 |
| 无关/过时文档 | `REPORT_SOEM_BUILD.md`、`README_USART_TEST.md`、`USART_*.md`、`week1-detailed-daily.md`、`代码Bug排查报告.md` | 无关实验记录或已被当前代码淘汰的早期记录 |
| 大体积产物与日志 | `test_app*.bin`、`releases/2026-10-22_baseline_v2.0.0/bin/`、`tools/DP83848_Upgrade.exe`、`tools/三探头测试软件.exe`、`tools/report_3ch_vs_legacy.html`、`tools/tcp_capture/capture.bin`、`tools/tcp_capture/logs/`、`tools/tcp_capture/monitor_*.log` | 构建产物/运行日志，不应入库 |
| 废弃模块与死代码 | `ADS8354/`、`TestApp/`、`Core/Src/usart_quick_test.c`、`Core/Inc/usart_quick_test.h`、`Core/Inc/usart_test.h`、`Core/Src/syscalls_iar.c`、`Core/Inc/tcp_echoserver.h` 中未实现的 `tcp_echoserver_tim7_isr()` | 未参与编译的早期 ADC/测试残留 |
| 旧地址/旧烧录脚本 | `STM32F407XX_SLOT_A.ld`、`.vscode/flash_app.cmd`、`.vscode/flash_both.cmd`、`.vscode/patch_hex.py`、`.vscode/tftp_client.py`、`scripts/ota_upgrade.py`、`tools/tftp_upgrade.py`、`tools/start_ocd.ps1` | 仍指向旧 Sector 3 (`0x0800FFD0`) 或旧 `0x08010000` 地址，误用会破坏当前 Bootloader |
| 冗余 CMake 目标 | `CMakeLists.txt` 中的 `TestApp` 与 `app_c` | Milestone 1 验证目标与临时 TFTP 验证副本 |

### 1.2 已归档文件（移入 `docs/archive/`）

- `docs/archive/AD7767升级日记/`（历史开发与排查日记）
- `docs/archive/IAP升级日记/`（历史 IAP 调试日记）
- `docs/archive/analysis_scripts/`（`tools/ad7767_sine_analysis/` 及 `analyze_3ch_noise.py`、`analyze_spectrum.py`、`coherence_3ch.py`、`compare_legacy.py`、`fix_csv_time.py`、`noise_test_30s.py`、`plot_3ch_vs_legacy.py`）

### 1.3 重点保留文件

- `tools/restore_after_cubemx.ps1`：根 `CMakeLists.txt` 在 CubeMX 重新生成代码后自动调用，**必须保留**。
- `Core/Src/dma.c`、`Core/Inc/dma.h`：CMake/GCC 未编译，但 `EWARM/DP83848.ewp` 仍引用 `Core/Src/dma.c`，为保证 IAR 工程不断链而保留。
- `EWARM/`、`scripts/`（`factory_flash.py`、`flash_new_board.py`、`onekey_upgrade.py`、`onekey_upgrade_gui.py` 等）、`tools/verify_frame_v2.py`、`tools/hall_verify.py`、`tools/tcp_capture/capture_csv.py`、`tools/tcp_capture/monitor_7x24.py`、`tools/stability_12h.py`、`tools/logger_longterm.py`。

### 1.4 已移除的源码级中间实验方案

在 `AD7767/ad7767.h`、`AD7767/ad7767.c`、`Core/Src/tcp_echoserver.c` 中收敛为**三路全采集 + 24 点平均 + TIM6 1ms 锁存搬运 + 19-bit 输出**正式口径，移除了以下实验宏及分支：
- `AD7767_COLLECT_CH_MASK` / `AD7767_CH_COLLECT`（原默认值 `4` 导致仅传输 CH1、CH2/CH3 全部填 0 的对照实验配置）
- `AD7767_POWERED_CH_MASK` / `AD7767_CH_POWERED`（部分通道掉电 + 关闭 SPI 外设对照实验）
- `AD7767_UNIFIED_TIMEBASE` / `AD7767_TIMEBASE_MASTER_CH`（CH2 主路统一收块对照实验）
- `s_armed`（仅赋值、从未读取的历史冗余变量）

---

## 2. 当前工程架构与运行流程

### 2.1 Flash 分区（1 MB，STM32F407IGT6）

| Sector | 地址范围 | 大小 | 用途 |
|---|---|---|---|
| 0–4 | `0x08000000–0x0801FFFF` | 128 KB | Bootloader（`DP83848_BOOT`） |
| 5–6 | `0x08020000–0x0805FFFF` | 256 KB | Slot A（`app_a` / `DP83848`） |
| 7–9 | `0x08060000–0x080BFFFF` | 384 KB | Slot B（`app_b`） |
| 10 | `0x080C0000–0x080DFFFF` | 128 KB | 标志区（末尾 48B：`0x080DFFD0` Slot A meta、`0x080DFFE0` Slot B meta、`0x080DFFF8` `boot_request`、`0x080DFFFC` `boot_slot`） |
| 11 | `0x080E0000–0x080FFFFF` | 128 KB | `net_config` IP 配置表（CRC32 保护，禁止 Bootloader 擦除） |

### 2.2 启动与数据流主干

```
[Bootloader 0x08000000]
  ├─ BOOT_REQUEST_ADDR == 0x55AA55AA ─▶ LwIP (Entry IP 172.16.1.69) + TFTP (UDP 69)
  │                                      └─ 收块 → 懒擦 spare 槽 → 尾 4B CRC32 校验 → commit → 复位
  └─ 否则 ─▶ iap_slot_init() ─▶ 校验 active 槽 CRC32 ─▶ jump_to_app(Slot A/B) (失败则打印 NO APP)
                                    │
                                    ▼
[Application main()]
  SCB->VTOR = g_pfnVectors → __enable_irq() → HAL_Init (TIM4 时基) → 168 MHz
  → 外设初始化 (GPIO / SPI1-3 / USART1-3 / LwIP / I2C2 / TIM7)
  → HDC1010_Init() → AD7767_DwtInit() → HALL_IO_Init() (TIM7 优先级降为 2, 不启动)
  → tcp_echoserver_init() (注册 w2_block_sink + 裸配 TIM6 1ms 优先级 2 + 监听 TCP 1030)
  → 关 DRDY EXTI → AD7767_InitAll() → 开 DRDY EXTI (PG10/PH12/PA15, EXTI15_10 优先级 1)
  │
  ├─ [EXTI15_10_IRQHandler, 优先级 1] 三路独立触发 → 寄存器直驱读 24bit → 24 点平均 → block_latch[0..2]
  ├─ [TIM6_DAC_IRQHandler,  优先级 2] 每 1ms 调 w2_timer_tick() 把 block_latch[0..2] 搬入 ch_fifo, 置 w2_due=1
  ├─ [TIM7_IRQHandler,      优先级 2] 'hall' 命令启用后 5 kHz 轮询 PF15 统计脉冲/边沿
  └─ [主循环 while(1)]
       MX_LWIP_Process() → HDC1010_Poll() → tcp_echoserver_spi_stream_poll() (满 80 点发 738B TCP 帧) → net_config_poll() (30s 后切 active IP)
```

---

## 3. 代码审计与疑问点核对清单（`AUDIT-01` ~ `AUDIT-16`）

### 🔴 严重缺陷（影响实时性、OTA 可靠性、协议栈稳定性）

- [ ] **AUDIT-01**：`HDC1010_Poll()` 造成主循环 ~98% 时间被阻塞，且配置位与地址位宽定义冲突
  - **位置**：`HDC1010/hdc1010.h`、`HDC1010/hdc1010.c`（`HDC1010_Read`、`HDC1010_Poll`）
  - **现象/根因**：
    1. `HDC1010_MODE_SINGLE == 1` 时，`HDC1010_Read()` 内有 2 次 `HAL_Delay(30u)`（阻塞 60 ms）；而 `HDC1010_Poll()` 周期 `HDC1010_POLL_MS = 40u`，且在调用 `HDC1010_Read()` **之前**刷新 `s_last_poll_tick = now`。读完已过去 ~61 ms > 40 ms，导致**下一圈 `while(1)` 立刻再次阻塞 60 ms**，严重拖慢 `MX_LWIP_Process()` 与 80 ms TCP 发帧。
    2. `hdc1010_write_reg16()` / `hdc1010_read_reg()` 使用 `I2C_MEMADD_SIZE_16BIT`，但同文件注释明确写寄存器指针为 8 位。
    3. `hdc1010.h` 将 `0x2000`（bit13）注释为“连续转换模式”，而 TI HDC1010/1080 数据手册中 bit13 为片上加热器 `HEAT`、bit12 才是 `MODE`（0=单次 T/RH，1=顺序读取 T+RH），芯片并无自动连续转换模式。
  - **建议修复**：将 `HDC1010_Read()` 改为非阻塞状态机（触发 0x00 后记录时间戳，≥20 ms 后再读结果），消除主循环 `HAL_Delay`；将 `I2C_MEMADD_SIZE_16BIT` 修正为 `I2C_MEMADD_SIZE_8BIT` 并核对 `0x1000`/`0x0000` 配置字。

- [ ] **AUDIT-02**：TFTP 升级失败（CRC 校验不通过或空文件）时无法回滚旧 App，陷入 `BOOT IAP` 死循环
  - **位置**：`Bootloader/tftp_server.c`（`finish_transfer_and_reset`）
  - **现象/根因**：CRC 匹配时通过 `iap_slot_mark_new` → `meta_commit` 整扇区擦除 Sector 10 顺带清除了 `BOOT_REQUEST_UPGRADE (0x55AA55AA)`；但 CRC 不匹配或 `img_size <= 4` 时跳过 `meta_commit` 直接 `NVIC_SystemReset()`，`0x080DFFF8` 仍为 `0x55AA55AA`，复位后必然再次进入 `BOOT IAP`，无法回滚到旧槽。
  - **建议修复**：在 CRC 失败路径也重新提交 Sector 10（或调用标记失效 + `meta_commit` 保留旧 `active` 槽并把 `boot_request` 恢复为 `0xFFFFFFFF`）后再复位。

- [ ] **AUDIT-03**：TFTP 接收在 512 字节整数倍固件时必定校验失败，且缺少槽上界与包合法性检查
  - **位置**：`Bootloader/tftp_server.c`（`on_data`）
  - **现象/根因**：
    1. 当 `(固件 + 4B CRC)` 恰好为 512 B 整数倍时，末包 `payload_len == 0`，代码将 `words` 强制设为 `1`，把未初始化栈数组 `data_buffer[0]` 写入 Flash 并将 `s_flash_addr += 4`，导致 `expected_crc = *(s_flash_addr - 4)` 读到随机栈垃圾。非 4 字节对齐包也未将 `data_buffer` 尾字节填充为 `0xFF`。
    2. 写入前未检查 `s_flash_addr + payload_len <= iap_slot_end_addr(s_slot_id)`：若当前 active=Slot B，向 256 KB 的 Slot A 上传超过 256 KB 的镜像会直接擦除并破坏 Slot B。
    3. 未校验 `opcode == TFTP_DATA`、未校验对端 IP/Port（TID）、收到重传/乱序短包也会触发 `finish_transfer_and_reset()`、忽略 `FLASH_If_Erase_Sector` / `FLASH_If_Write` 返回值、末包 `send_ack()` 后未等 ETH DMA 发送完成即复位。
  - **建议修复**：`payload_len == 0` 时不写 Flash；仅在 `s_flash_addr + words*4 <= iap_slot_end_addr(s_slot_id)` 内写入并先 `memset(data_buffer, 0xFF, ...)`；严格校验 `opcode == TFTP_DATA` 与对端地址/TID；检查 Flash 操作返回值并在复位前短延时/轮询确保 ACK 发出。

- [ ] **AUDIT-04**：`tcp_recved()` 按发送响应长度调用而非接收长度，破坏 LwIP 接收窗口
  - **位置**：`Core/Src/tcp_echoserver.c`（`tcp_echoserver_recv`、`tcp_echoserver_send`）
  - **现象/根因**：收到命令并 `pbuf_free(p)` 时未调用 `tcp_recved(tpcb, rx_len)`，反而在 `tcp_echoserver_send()` 中按响应长度 `plen` 调用 `tcp_recved(tpcb, plen)`（如 `help` ~700B vs 请求 5B，或 `0x05` 8B vs ACK 8B）。此外，`es->p != NULL` 时直接 `pbuf_chain(ptr, p)` 会把后续命令当成原始数据 echo；`rx_pbuf->payload` 也未处理分片 pbuf（`tot_len != len`）。
  - **建议修复**：在 `tcp_echoserver_recv()` 中按实际消费的 `p->tot_len` 调用一次 `tcp_recved(tpcb, p->tot_len)`，删除 `tcp_echoserver_send()` 中的 `tcp_recved()`；使用 `pbuf_copy_partial()` 拷贝命令帧。

- [ ] **AUDIT-05**：`CMD_ENTER_BOOTLOADER (0x0C)` 的 ACK 永远发不出去，且 Flash 编程返回值未校验
  - **位置**：`Core/Src/tcp_echoserver.c`（`case CMD_ENTER_BOOTLOADER`）
  - **现象/根因**：构造了 `tx_pbuf` 但未返回给 `tcp_echoserver_recv()` 就执行了 `HAL_Delay(500); NVIC_SystemReset();`，ACK 从未进入 `tcp_write`（且 `payload[6]` 写成了 `br >> 24` 而非 `FRAME_EOF1`，若 `HAL_FLASH_Program` 失败也未拦阻）。
  - **建议修复**：检查 `HAL_FLASH_Program` 返回值，参照 `0x0A/0x0B` 设标志位并在 `tcp_echoserver_sent()` 确认 ACK 发出后再复位（或直接 `tcp_write` + `tcp_output` 后延时复位）。

---

### 🟠 中等缺陷（隐患、边界越界、状态不一致）

- [ ] **AUDIT-06**：断流检测 `stream_stalled` 在引入 TIM6 1ms 搬运后已永久失效
  - **位置**：`Core/Src/tcp_echoserver.c`（`w2_timer_tick`、`tcp_echoserver_spi_stream_poll`）
  - **现象/根因**：`w2_point_cnt++` 位于 `TIM6` 中断 `w2_timer_tick()` 内，即使 3 片 AD7767 全部掉电无任何 DRDY 中断，`w2_point_cnt` 仍以 3000/s 递增，导致 `stream_stalled` 永远为 `0`，上位机只会持续收到重复旧锁存值。
  - **建议修复**：改在 `w2_block_sink()`（真实块到达时）累加有效采样计数，或记录各通道最近一块到达的 `DWT->CYCCNT` 用于断流判定。

- [ ] **AUDIT-07**：环形队列深度 `CH_FIFO_PTS = 320` 非 2 的幂，连续运行 ~65.5s 存在回绕覆盖隐患
  - **位置**：`Core/Src/tcp_echoserver.c`（`CH_FIFO_PTS`）
  - **现象/根因**：`uint16_t` 溢出周期 `65536 % 320 = 256 != 0`。当 `ch_wr` 跨过 `65535 -> 0` 时，若队列内当时积压 ≥64 点，`(w % 320)` 会跳变覆盖未读槽位。
  - **建议修复**：将 `CH_FIFO_PTS` 改为 `256u` 或 `512u`（2 的幂，改用 `& (CH_FIFO_PTS - 1U)`）。

- [ ] **AUDIT-08**：`AD7767_ApplyStreamBits()` 对负数做无符号右移
  - **位置**：`AD7767/ad7767.h`（`AD7767_ApplyStreamBits`）
  - **现象/根因**：`(int32_t)((uint32_t)v >> 5)` 是逻辑右移而非算术右移（例如 `-32` 变成 `0x07FFFFFF = +134217727`）。目前仅因 `SHIFT=5 <= 8` 且下游 `uint32_t` 只截取低 24 位（bit23 恰好仍为 1）才未暴露；若打印或用于大小比较则数值错误。
  - **建议修复**：改为有符号算术右移（或 `v < 0 ? -((-v) >> shift) : (v >> shift)` 等明确语义）。

- [ ] **AUDIT-09**：`AD7767_SyncStart()` / `AD7767_SyncStop()` 存在中断竞态
  - **位置**：`AD7767/ad7767.c`（`AD7767_SyncStart`、`AD7767_SyncStop`）
  - **现象/根因**：`SyncStart()` 先 `HAL_NVIC_EnableIRQ(EXTI15_10_IRQn)` 后置 `s_sync_running = 1U`，首条边沿可能误入采集；`SyncStop()` 未先禁 NVIC 就清 `s_sync_running = 0U` 并恢复 `EXTI->IMR`，使 CH1/CH3 在调用 `w2_pipeline_resume()` 前就已开始进采集中断。
  - **建议修复**：`SyncStart()` 先置 `s_sync_running = 1U` 再开 NVIC；`SyncStop()` 先关 NVIC 再清标志和恢复 IMR。

- [ ] **AUDIT-10**：`CMD_READ_VERSION (0x07)` 缺少 `clamp_len`，且连接断开未停流
  - **位置**：`Core/Src/tcp_echoserver.c`（`CMD_READ_VERSION`、`tcp_echoserver_recv`、`tcp_echoserver_error`、`tcp_echoserver_connection_close`）
  - **现象/根因**：`0x07` 中 `resp[256]` 的 `snprintf` 未做 `clamp_len`，超长截断后 `pbuf_alloc/memcpy` 会越界读栈；TCP 连接断开或出错时只清 `tcp_echoserver_stream_es = NULL`，未清 `stream_enabled = 0`，`TIM6` 仍持续向 `ch_fifo` 写入。
  - **建议修复**：对 `0x07` 返回值做 `clamp_len`；在断开/错误清理中同步清 `stream_enabled = 0`。

- [ ] **AUDIT-11**：Bootloader 多处状态与启动细节缺陷
  - **位置**：`Bootloader/iap_slot.c`（`iap_slot_commit`）、`Bootloader/bootloader_main.c`（`jump_to_app`、`main`）
  - **现象/根因**：
    1. `iap_slot_commit()` 在校验失败路径将槽标记为 `SLOT_IMG_INVALID` 后直接 `return meta_commit(...)`，返回值为 `IAP_SLOT_OK (0)` 而非 `IAP_SLOT_ERR (-1)`。
    2. `jump_to_app()` 检查 `app_sp <= 0x20030000U`，但 STM32F407 主 SRAM 上界为 `0x20020000U`（128 KB，另 64 KB 在 CCMRAM `0x10000000U`）；且 `main()` 调用 `FLASH_If_Init()` 解锁后跳转前未 `HAL_FLASH_Lock()`。
    3. `main()` 打印 `"BOOT IAP\r\n"` 前忘了先拉高 `USART1_RE_Pin`（RS485 发送丢失）。
    4. `NO APP` 分支仅死循环打印，未启动 LwIP+TFTP，空片/损坏时无法通过网口救砖。
  - **建议修复**：修正返回值与 SRAM 上界检查；跳转前上锁 Flash；补全 `USART1_RE_Pin` 拉高；评估在 `NO APP` 时同时启动 TFTP 服务。

- [ ] **AUDIT-12**：`FLASH_If_Erase_Sector()` 存在死分支且 `FLASH_If_Erase_Range()` 未保护 Sector 10
  - **位置**：`Bootloader/flash_if.c`
  - **现象/根因**：`FLAG_SECTOR_START_ADDR (0x080C0000) >= USER_FLASH_FIRST_PAGE_ADDR (0x08020000)`，导致 `EraseStartAddress < USER_FLASH_FIRST_PAGE_ADDR` 内的 `FLAG_SECTOR` 判断永远走不到；同时 `FLASH_If_Erase_Range()` 上界是 `NET_CONFIG_START_ADDR (0x080E0000)` 而非 `RESERVED_START_ADDR (0x080C0000)`，范围擦除会误擦 Sector 10。
  - **建议修复**：清理死分支并将范围擦除上界收紧为 `RESERVED_START_ADDR`。

- [ ] **AUDIT-13**：VTOR 屏障与 `HALL_IO_GetStats()` 临界区外读共享状态
  - **位置**：`Core/Src/main.c`（`SCB->VTOR`）、`HALL/hall_io.c`（`HALL_IO_GetStats`）
  - **现象/根因**：`main.c` 设置 `SCB->VTOR` 后未执行 `__DSB(); __ISB();`；`HALL_IO_GetStats()` 在 `__set_PRIMASK(pm)` 之后又直接读取 `s_have_edge` 而非已拷贝的 `out->have_edge`。
  - **建议修复**：补充屏障指令，并将 `s_have_edge` 改为 `out->have_edge`。

---

### 🟡 待确认业务/硬件疑问点

- [ ] **AUDIT-14**：`AD7767_ProbeSpi()` / `spiprobe` 命令的硬件前提疑问
  - **位置**：`AD7767/ad7767.c`（`AD7767_ProbeSpi`）
  - **疑问**：AD7767 为引脚配置型 Σ-Δ ADC（无 SPI 寄存器表，SDI 仅用于菊花链），发 `0x00` 读回的只是转换移位寄存器数据而非状态寄存器。需确认删除 `spiprobe` 或将其改为读取 24-bit 转换采样值。

- [ ] **AUDIT-15**：SPI `/CS` 上电初始电平 & Bootloader `PE7` 引脚用途
  - **位置**：`Core/Src/gpio.c` / `AD7767/ad7767.c`（`AD7767_InitAll`）、`Bootloader/bootloader_main.c`（`PE7`）
  - **疑问**：
    1. `gpio.c` 初始化时将 `SPI1/2/3_NSS`（`/CS`）全部输出低电平（即上电默认片选有效，直到首次读取后才拉高），建议确认是否在 `.ioc` 与 `AD7767_InitAll()` 开头改为默认拉高。
    2. V3 板 PHY 复位已迁至 `PF12`，`Bootloader/bootloader_main.c` 仍在翻转 `PE7`；确认 V3 硬件 `PE7` 是否还连接 LED 指示灯。

- [ ] **AUDIT-16**：CH3 降级发帧策略与块滤波开关 `AD7767_BLOCK_PROCESS` 的最终取舍
  - **位置**：`Core/Src/tcp_echoserver.c`（`tcp_echoserver_spi_stream_poll`）、`AD7767/ad7767.h`（`AD7767_BLOCK_PROCESS`）
  - **疑问**：
    1. `tcp_echoserver_spi_stream_poll()` 仍保留了旧板 PA15/PG15 冲突时期的 `ch3_ok` 降级分支（CH3 不足 80 点时直接填 0 继续发帧），V3 板三路均独立触发，确认是否改为三路都满 80 点才组帧。
    2. 当前 `AD7767_BLOCK_PROCESS = 0`（纯 24 点算术平均，关闭了块内剔极值与跨块离群门），确认正式版是保持 `0` 还是启用 `1`。
