# DP83848 工程整理总结与后续修改指南

> **适用目录**：`D:\DP83848-WORK\DP83848-main`（原始备份包 `D:\DP83848-WORK\DP83848-main.zip` 保持未动）
> **配套详细审计报告**：[CODE_REVIEW_AUDIT.md](./CODE_REVIEW_AUDIT.md)
> **当前基线原则**：已完成目录清理、归档与实验宏收敛；**所有运行时逻辑 Bug 暂未改动**，均已在源码中以 `/* TODO(AUDIT-XX): ... */` 标注，方便你按本手册分批逐条修改和上板验证。

---

## 一、工程整理总览（当前基线状态）

### 1.1 整理后的核心目录结构

```text
DP83848-main/
├── AD7767/                  # 3×AD7767 驱动（收敛为三路全采集 + 24点平均 + 19-bit输出）
├── Bootloader/              # 双槽 IAP Bootloader + LwIP UDP + TFTP Server
├── Core/                    # 应用主控（main.c, tcp_echoserver.c, net_config.c, boot_request.h 等）
│   └── (保留 dma.c / dma.h)  # CMake/GCC 未使用，仅因 EWARM/DP83848.ewp 引用而保留
├── Drivers/                 # STM32F4 HAL + CMSIS + DP83848 BSP
├── EWARM/                   # IAR 工程文件（已保留，全部引用路径已校验）
├── HALL/                    # 霍尔输入自检（PF15，TIM7 5kHz 轮询）
├── HDC1010/                 # TI HDC1010 温湿度驱动（I2C2 @0x40）
├── LWIP/                    # App 侧 LwIP 移植层与 lwipopts.h
├── Middlewares/             # LwIP 2.1.2 协议栈源码
├── docs/
│   ├── CODE_REVIEW_AUDIT.md # 完整审计报告（16 项根因与建议）
│   ├── MODIFICATION_GUIDE.md# 本文档（后续动手修改速查手册）
│   └── archive/             # 归档的历史升级日记与专项分析脚本
├── releases/                # 发布说明清单（已清除旧版 bin/，仅保留 MANIFEST.md）
├── scripts/                 # 出厂烧录（factory_flash.py）与 OTA 升级工具（onekey_upgrade*.py）
├── tools/                   # 帧验证、长稳采集、CubeMX 修复脚本（restore_after_cubemx.ps1）
├── CMakeLists.txt           # 主构建脚本（DP83848, DP83848_BOOT, app_a, app_b）
└── CLAUDE.md                # 工程概览（已按 V3 实际分区与架构重写）
```

### 1.2 已完成的清理与收敛摘要

1. **已删除的临时/垃圾/旧方案内容**
   - 临时补丁与提取脚本：`_tmp_extract.py`、`fix_iap*.ps1`、`patches/`
   - AI/个人编辑器缓存：`.codebuddy/`、`.obsidian/`、`.trae/`、`.claude/`、`CLAUDE-AND-MEMORY-说明.md`
   - 无关/过时文档：`REPORT_SOEM_BUILD.md`、`README_USART_TEST.md`、`USART_*.md`、`week1-detailed-daily.md`、`代码Bug排查报告.md`
   - 大体积二进制与运行日志：`test_app*.bin`、`releases/2026-10-22_baseline_v2.0.0/bin/`、`tools/*.exe`、`tools/report_3ch_vs_legacy.html`、`tools/tcp_capture/capture.bin`、`tools/tcp_capture/logs/`、`tools/tcp_capture/monitor_*.log`
   - 废弃/死代码：`ADS8354/`、`TestApp/`、`Core/Src/usart_quick_test.c`、`Core/Inc/usart_quick_test.h`、`Core/Inc/usart_test.h`、`Core/Src/syscalls_iar.c`、`Core/Inc/tcp_echoserver.h` 中未实现的 `tcp_echoserver_tim7_isr()`
   - 旧 Sector 3 / `0x08010000` 过时烧录脚本：`STM32F407XX_SLOT_A.ld`、`.vscode/flash_app.cmd`、`.vscode/flash_both.cmd`、`.vscode/patch_hex.py`、`.vscode/tftp_client.py`、`scripts/ota_upgrade.py`、`tools/tftp_upgrade.py`、`tools/start_ocd.ps1`
2. **已移除的源码级中间实验方案**
   - 在 `AD7767/ad7767.h`、`AD7767/ad7767.c`、`Core/Src/tcp_echoserver.c` 中移除了 `AD7767_COLLECT_CH_MASK`（原默认 `4` 导致只采集 CH1）、`AD7767_POWERED_CH_MASK`、`AD7767_UNIFIED_TIMEBASE`、`AD7767_CH_POWERED`、`AD7767_CH_COLLECT`、`AD7767_TIMEBASE_MASTER_CH` 及无用变量 `s_armed`。
   - **保留的正式采集口径**：三路全采集 + 24 点平均（`AD7767_BLK_TRIG = 24u`）+ `TIM6` 1 ms 锁存搬运（`block_latch`）+ 19-bit 输出（`AD7767_STREAM_BITS = 19`）。
   - `0x07` 与 `ver` 命令保留了 `Active slot:` 与 `Output:` 字段，确保 `scripts/onekey_upgrade.py`、`scripts/flash_new_board.py` 与 `scripts/onekey_upgrade_gui.py` 解析兼容。
3. **已同步的配置与注释**
   - `CMakeLists.txt` 移除了 `TestApp` 与 `app_c`；`.vscode/tasks.json` 改用 `scripts/factory_flash.py`；修正了 `STM32F407XX_APP.ld`、`STM32F407XX_SLOT_B.ld`、`Bootloader/STM32F407XX_BOOT.ld`、`Bootloader/flash_if.h`、`Core/Src/main.c` 中的旧地址注释，并将 `Core/Inc/boot_request.h` 末尾的两个宏移回 `#endif` 保护内。

---

## 二、硬件资源、Flash 分区与中断优先级速查表

### 2.1 V3 Flash 分区（STM32F407IGT6, 1 MB）

| Sector | 地址范围 | 大小 | 用途 |
|---|---|---|---|
| **0–4** | `0x08000000 – 0x0801FFFF` | 128 KB | Bootloader（`DP83848_BOOT`） |
| **5–6** | `0x08020000 – 0x0805FFFF` | 256 KB | Application Slot A（`app_a` / `DP83848`） |
| **7–9** | `0x08060000 – 0x080BFFFF` | 384 KB | Application Slot B（`app_b`） |
| **10** | `0x080C0000 – 0x080DFFFF` | 128 KB | 标志/元数据扇区（末尾 48B：`0x080DFFD0` Slot A meta、`0x080DFFE0` Slot B meta、`0x080DFFF8` `boot_request`、`0x080DFFFC` `boot_slot`） |
| **11** | `0x080E0000 – 0x080FFFFF` | 128 KB | `net_config` IP 表（CRC32 保护，Bootloader 禁止擦除） |

### 2.2 核心外设与中断优先级

| 模块 | 硬件引脚 / 外设 | 触发方式 / 周期 | 抢占优先级 | 说明 |
|---|---|---|---|---|
| **AD7767 CH1/2/3** | `PG10`(EXTI10) / `PH12`(EXTI12) / `PA15`(EXTI15) + SPI1/2/3 | DRDY 下降沿（32 kSPS/路） | **1** | 寄存器直驱 SPI 读 24-bit，24 点平均写 `block_latch` |
| **数据搬运节拍** | `TIM6`（`TIM6_DAC_IRQn`，84 MHz / 84 / 1000） | 1 ms 固定周期 | **2** | `w2_timer_tick()` 将 `block_latch[0..2]` 搬入 `ch_fifo` |
| **霍尔输入自检** | `PF15`（`MCU_IN1`）+ `TIM7`（84 MHz / 84 / 200） | 5 kHz（200 µs/tick） | **2** | CubeMX 原为 1，由 `HALL_IO_Init()` 降为 2；`hall` 命令按需开启 |
| **HAL 时基** | `TIM4`（1 kHz） | 1 ms | `TICK_INT_PRIORITY` | 提供 `HAL_GetTick()` / `HAL_Delay()` |
| **HDC1010 温湿度** | `I2C2`（`PF0=SDA`, `PF1=SCL`, 100 kHz, `@0x40`） | 主循环轮询 | 无中断 | **当前存在 `AUDIT-01` 60 ms 阻塞缺陷** |
| **以太网 PHY** | DP83848 MII + 复位脚 `PF12` | 主循环 `MX_LWIP_Process()` | 无中断（轮询） | 上电前 30 s 用 `172.16.1.69`，随后切 Sector 11 active IP |

### 2.3 当前正式运行流程

```text
上电复位 (0x08000000)
  ├─ 0x080DFFF8 == 0x55AA55AA ──▶ LwIP(172.16.1.69) + UDP:69 TFTP ──▶ 写 spare 槽 → CRC32 → commit → Reset
  └─ 否则 ──────────────────────▶ iap_slot_init() → 校验 active 槽 → jump_to_app(Slot A/B)
                                      │
                                      ▼
App main(): VTOR → __enable_irq() → HAL/外设初始化 → HDC1010_Init → HALL_IO_Init → tcp_echoserver_init(TIM6+TCP:1030) → AD7767_InitAll
  ├─ [EXTI15_10 优先级 1] 三路各自 DRDY 读 SPI → 24 点平均 → w2_block_sink() 写入 block_latch[0..2]
  ├─ [TIM6      优先级 2] 每 1ms w2_timer_tick() 把 block_latch[0..2] 推入 ch_fifo, 置 w2_due=1
  └─ [主循环 while(1)]    MX_LWIP_Process() → HDC1010_Poll() → tcp_echoserver_spi_stream_poll(凑满80点发738B) → net_config_poll()
```

---

## 三、后续修改路线图（按优先级分批实施）

> 💡 **快速定位技巧**：在 VS Code / IDE 中全局搜索 **`TODO(AUDIT-`**，即可直接跳转到下面所有 16 项的源码位置（共 25 处标记）。

### 3.1 P0 高优先级：主循环阻塞、OTA 防变砖、LwIP 窗口（建议优先改）

- [ ] **AUDIT-01：改造 HDC1010 为非阻塞状态机 + 修正寄存器位宽/配置说明**
  - **源码定位**：`HDC1010/hdc1010.h:45`、`HDC1010/hdc1010.c:254`、`HDC1010/hdc1010.c:394`
  - **修改要点**：
    1. 将 `HDC1010_Read()` 中的 2 次 `HAL_Delay(30u)` 拆成非阻塞状态机（状态：`IDLE` → 写 `0x00` 记时间戳 → 等 ≥20 ms 读温 → 写 `0x01` 记时间戳 → 等 ≥20 ms 读湿），消除主循环 60 ms 阻塞。
    2. 在 `HDC1010_Poll()` 中确保状态机按真实周期节流，不再出现“执行完即超时、每圈阻塞”的问题。
    3. 将 `hdc1010_write_reg16()` / `hdc1010_read_reg()` 的 `I2C_MEMADD_SIZE_16BIT` 修正为 `I2C_MEMADD_SIZE_8BIT`（对应注释中的 8 位指针），并将 `hdc1010.h` 中 `0x2000` 注释纠正为 `HEAT` 位而非“连续模式”。
  - **改后验证**：连接 TCP 1030 发送 `0x05` 启流并运行 `python tools/verify_frame_v2.py --frames 120`，确认帧率稳定 12.5 fps、无丢包；发送 `hdc` / 运行 `python scripts/check_hdc_tail.py` 确认温湿度数值有效且无额外耗时抖动。

- [ ] **AUDIT-02：修复 TFTP 升级 CRC 失败时无法回滚旧 App 的死循环**
  - **源码定位**：`Bootloader/tftp_server.c:134`（`finish_transfer_and_reset`）
  - **修改要点**：
    - 当 `img_size <= 4` 或 `expected_crc != calc_crc` 时，不能直接跳回 `NVIC_SystemReset()`，因为 `BOOT_REQUEST_UPGRADE (0x55AA55AA)` 仍留在 Sector 10。
    - 失败路径应保留原 `active` 槽（或把 spare 槽标记 `SLOT_IMG_INVALID`）并调用 `meta_commit()` 重写 Sector 10（整扇区擦除会顺带将 `0x080DFFF8` 恢复为 `0xFFFFFFFF`），然后再复位，确保真正回滚到旧版本 App。
  - **改后验证**：通过 `onekey_upgrade.py` 故意传一个篡改 1 字节的错误固件（或短包），观察设备复位后是否自动回到旧 Slot App（TCP 1030 `ver` 仍为原槽与原版本）。

- [ ] **AUDIT-03：修复 TFTP 512 字节整数倍包、槽上界保护与传输校验**
  - **源码定位**：`Bootloader/tftp_server.c:146`（`on_data`）
  - **修改要点**：
    1. **512B 整数倍处理**：`payload_len == 0` 时直接 ACK 并结束，**不要把 `words` 强设为 `1` 写入未初始化的 `data_buffer[]`**；对 `payload_len % 4 != 0` 的末包，在拷贝前先 `memset(data_buffer, 0xFF, sizeof(data_buffer))`，同时注意 `expected_crc` 必须按 `iap_slot_start_addr(s_slot_id) + s_total_bytes - 4U` 读取，避免尾对齐填充偏移。
    2. **槽上界保护**：写入前检查 `s_flash_addr + (words * 4U) <= iap_slot_end_addr(s_slot_id)`，防止向 256 KB Slot A 传大镜像时写穿到 Slot B。
    3. **健壮性补全**：校验 `opcode == TFTP_DATA`、对端 IP/Port（TID）、`FLASH_If_Erase_Sector` / `FLASH_If_Write` 返回值；末包 `send_ack()` 后加短延时确保最后一个 ACK 经以太网 DMA 发出再 `NVIC_SystemReset()`。
  - **改后验证**：专门构造一个大小恰好为 `512 * N - 4` 字节的测试固件（加上 4B CRC 后恰好为 512B 整数倍）走完整 `onekey_upgrade.py` 升级流程，确认 CRC 校验通过并成功切换槽位。

- [ ] **AUDIT-04：修复 `tcp_recved()` 窗口核算与分片/链式 pbuf 处理**
  - **源码定位**：`Core/Src/tcp_echoserver.c:1974`（`tcp_echoserver_recv`）、`Core/Src/tcp_echoserver.c:2211`（`tcp_echoserver_send`）
  - **修改要点**：
    1. 删除 `tcp_echoserver_send()` 中的 `tcp_recved(tpcb, plen)`。
    2. 在 `tcp_echoserver_recv()` 中收到并消费 `p` 时，按接收长度调用 `tcp_recved(tpcb, p->tot_len)`。
    3. 解析命令前若 `p->next != NULL`，用 `pbuf_copy_partial()` 拷贝至连续缓冲再解析；明确 `es->p != NULL` 时的入队策略（不要直接 `pbuf_chain` 跳过命令解析当回显）。
  - **改后验证**：连续高频率发送 `help`、`ver`、`0x1A`、`0x08` 等大小不一的指令（≥500 次），确认 TCP 连接不会卡死、窗口不归零。

- [ ] **AUDIT-05：修复 `CMD_ENTER_BOOTLOADER (0x0C)` 的 ACK 未发送及 Flash 校验问题**
  - **源码定位**：`Core/Src/tcp_echoserver.c:582`
  - **修改要点**：
    1. 检查 `HAL_FLASH_Program` 返回值，失败则返回错误响应且不复位。
    2. 修正 `payload[6] = FRAME_EOF1`（当前误写为 `br >> 24`）。
    3. 参照 `CMD_SELECT_IP (0x0A)`：先将 `tx_pbuf` 返回发送，在 `tcp_echoserver_sent()` 回调确认 ACK 发出并短延时后，再执行 `NVIC_SystemReset()`。
  - **改后验证**：用 `scripts/onekey_upgrade.py` 升级时观察发送 `0x0C` 后上位机能够正常收到完整 8 字节 ACK 帧，随后板子平滑复位进入 Bootloader。

---

### 3.2 P1 中优先级：采集稳定性、边界隐患与 Bootloader 细节

- [ ] **AUDIT-06：修复 `stream_stalled` 断流检测失效**
  - **源码定位**：`Core/Src/tcp_echoserver.c:1681`（`w2_timer_tick`）
  - **修改要点**：`w2_point_cnt++` 不应放在 `TIM6` 无条件执行，应改在 `w2_block_sink()`（真正收到 ADC 块）中累加真实采集点数，或按各通道最后出块时间判定断流。
  - **验证**：拔掉/掉电某路 AD7767 或停掉时钟后，`0x1A` / `drop` 命令应能如实上报 `stall=1`。

- [ ] **AUDIT-07：将 `CH_FIFO_PTS` 改为 2 的幂（解决 65.5s 回绕隐患）**
  - **源码定位**：`Core/Src/tcp_echoserver.c:109`
  - **修改要点**：将 `#define CH_FIFO_PTS 320u` 改为 `256u` 或 `512u`（推荐 `512u`，余量更大且与 `uint16_t` 整除）。
  - **验证**：开启流式采集持续运行超过 2 分钟（覆盖 `65.536s` 回绕点），`verify_frame_v2.py` / `monitor_7x24.py` 无任何异常阶跃。

- [ ] **AUDIT-08：修正 `AD7767_ApplyStreamBits()` 负数逻辑右移**
  - **源码定位**：`AD7767/ad7767.h:75`
  - **修改要点**：将 `(int32_t)((uint32_t)v >> AD7767_STREAM_SHIFT)` 改为显式保留符号位的实现（如 `v >> AD7767_STREAM_SHIFT` 并在注释/测试确认 GCC 下算术右移，或 `v >= 0 ? (v >> s) : -((int32_t)((uint32_t)(-v) >> s))` 避免负值变大正数）。
  - **验证**：给输入端加负偏置电压，确认 `0x08`、`trig` 与 738B 数据帧均保持正确的负数符号。

- [ ] **AUDIT-09：消除 `AD7767_SyncStart()` / `AD7767_SyncStop()` 中断竞态**
  - **源码定位**：`AD7767/ad7767.c:788`
  - **修改要点**：`SyncStart()` 先置 `s_sync_running = 1U` 再开 `EXTI15_10_IRQn`；`SyncStop()` 先禁 `EXTI15_10_IRQn`，再清 `s_sync_running = 0U` 并恢复 `EXTI->IMR`。
  - **验证**：连续执行多次 `sync` → 等待 10s → `sync` 或 `syncend`，确认采集统计无异常掉点或死锁。

- [ ] **AUDIT-10：`CMD_READ_VERSION (0x07)` 长度夹紧 & 断线自动停流**
  - **源码定位**：`Core/Src/tcp_echoserver.c:357`、`Core/Src/tcp_echoserver.c:1974`、`Core/Src/tcp_echoserver.c:2236`
  - **修改要点**：`0x07` 的 `resp_len` 用 `clamp_len(resp_len, sizeof(resp))` 夹紧；在 `tcp_echoserver_recv(p==NULL)`、`tcp_echoserver_error()`、`tcp_echoserver_connection_close()` 清理 `tcp_echoserver_stream_es == es` 时同步置 `stream_enabled = 0U`。
  - **验证**：`0x05` 启流后直接强行杀掉上位机进程，确认连接清理后可通过 `0x1A` 或新连接重新正常启流。

- [ ] **AUDIT-11：完善 Bootloader 状态与跳转检查**
  - **源码定位**：`Bootloader/iap_slot.c:170`、`Bootloader/bootloader_main.c:50,122,144`
  - **修改要点**：
    1. `iap_slot_commit()` 校验失败分支在标记 `SLOT_IMG_INVALID` 后返回 `IAP_SLOT_ERR`（而不是 `meta_commit` 的 `0`）。
    2. `jump_to_app()` 将主 SRAM 上界 `0x20030000U` 修正为 `0x20020000U`，并在跳转前调用 `HAL_FLASH_Lock()`。
    3. `BOOT IAP\r\n` 发送前补上 `HAL_GPIO_WritePin(USART1_RE_GPIO_Port, USART1_RE_Pin, GPIO_PIN_SET)`。
    4. 评估在 `NO APP` 分支同时初始化 LwIP+TFTP，使双槽均空/损坏时无需拆壳用 SWD 即可网口救砖。

- [ ] **AUDIT-12：修正 `Bootloader/flash_if.c` 擦除保护边界与死分支**
  - **源码定位**：`Bootloader/flash_if.c:75`
  - **修改要点**：删除 `FLASH_If_Erase_Sector()` 中不可达的 `FLAG_SECTOR` 内层 `if`；将 `FLASH_If_Erase_Range()` 上界校验从 `NET_CONFIG_START_ADDR` 收紧为 `RESERVED_START_ADDR (0x080C0000U)`，防止范围擦除波及 Sector 10 标志区。

- [ ] **AUDIT-13：补充 `VTOR` 屏障与修正 `HALL_IO_GetStats()` 读共享变量**
  - **源码定位**：`Core/Src/main.c:84`、`HALL/hall_io.c:202`
  - **修改要点**：`Core/Src/main.c` 写 `SCB->VTOR` 后补 `__DSB(); __ISB();`；`HALL/hall_io.c` 第 203 行将 `s_have_edge != 0u` 改为 `out->have_edge != 0u`。

---

### 3.3 P2 硬件/业务确认后处理（先拍板再动手）

- [ ] **AUDIT-14：`AD7767_ProbeSpi()` / `spiprobe` 命令去留**
  - **源码定位**：`AD7767/ad7767.c:183`
  - **待确认**：AD7767 无 SPI 寄存器表，发 `0x00` 读回的是转换移位输出。确认是删除 `spiprobe` 命令，还是改为裸读 3 字节采样数据并检查固定电平。

- [ ] **AUDIT-15：SPI `/CS` 上电初始电平 & Bootloader `PE7` 用途**
  - **源码定位**：`AD7767/ad7767.c:139`、`Bootloader/bootloader_main.c:112`
  - **待确认**：
    1. `Core/Src/gpio.c` 初始化时将 `SPI1/2/3_NSS` 设为低电平（片选有效），建议确认是否在 CubeMX `.ioc` 及 `AD7767_InitAll()` 开头统一拉高 `/CS`。
    2. V3 板 PHY 复位已迁至 `PF12`，确认 `PE7` 是否仍接 LED（如无连接可删除 Bootloader 中的 `PE7` 翻转）。

- [ ] **AUDIT-16：CH3 降级发帧策略与块滤波开关 `AD7767_BLOCK_PROCESS`**
  - **源码定位**：`Core/Src/tcp_echoserver.c:1734`、`AD7767/ad7767.h:60-66`
  - **待确认**：
    1. V3 板三路均独立触发，是否取消旧板时期的 `ch3_ok` 降级填 0 逻辑，改为三路都满 80 点才组帧。
    2. `AD7767_BLOCK_PROCESS` 当前为 `0`（纯算术平均），正式版本是保持 `0` 还是启用 `1`（块内剔极值 + 跨块离群门）。

---

## 四、编译、烧录与回归验收速查流程

### 4.1 CMake 编译（在你的 STM32CubeCLT / CubeIDE 环境执行）

```powershell
# 1. 配置（若刚用 CubeMX 重新生成代码，CMake 会自动调用 tools/restore_after_cubemx.ps1 修复导出）
cmake -B build/Debug -G Ninja -DCMAKE_TOOLCHAIN_FILE=cmake/gcc-arm-none-eabi.cmake -DCMAKE_BUILD_TYPE=Debug

# 2. 编译全目标：DP83848.elf, DP83848_BOOT.elf/.bin, app_a.bin, app_b.bin
cmake --build build/Debug -j 8
```

### 4.2 烧录与 OTA 升级

```powershell
# 首次出厂全片擦除烧录（Bootloader + app_a + Sector 10 标志区）
python scripts/factory_flash.py

# 日常改 App 仅重烧（保留 Sector 11 net_config IP 配置）
python scripts/factory_flash.py --no-erase

# 网口 OTA 升级（自动识别当前 Active slot 并刷入反面槽）
python scripts/onekey_upgrade.py --firmware build/Debug/app_b.bin --ip 172.16.1.69 --slot auto
```

### 4.3 修改后的上板回归验收命令

```powershell
# 1. 检查版本、Active slot、Output 位宽与 HDC1010 在线状态
python -c "import socket; s=socket.create_connection(('172.16.1.69',1030),3); s.sendall(b'ver\r\n'); print(s.recv(1024).decode())"

# 2. 738B 数据流校验（校验帧头、帧尾、校验和、序号连续、三路数据解码）
python tools/verify_frame_v2.py --frames 120

# 3. 帧尾温湿度校验
python scripts/check_hdc_tail.py -n 20

# 4. 7x24 长稳丢帧/断连监测（可验证 65.5s 回绕及断线重连）
python tools/tcp_capture/monitor_7x24.py --ip 172.16.1.69

# 5. 霍尔输入端验证
python tools/hall_verify.py
```
