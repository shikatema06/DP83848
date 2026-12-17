# STM32F407 三探头 AD7767 高精度采集工程代码架构解构文档

## 执行摘要

本工程是基于 STM32F407IGT6 的裸机（无 RTOS）高精度数据采集固件，采用 STM32Cube HAL 库 V1.28.3、CMake + Ninja 工具链，通过三片 AD7767 以 32 kSPS 连续转换，由各自 DRDY 下降沿触发 EXTI 中断读取数据，在主循环经 lwIP 以 738 字节帧、12.5 fps 发送到 PC 的 TCP 1030 端口。代码可清晰划分为启动层、HAL/CMSIS 硬件抽象层、AD7767 驱动层、lwIP 中间件层、应用通信层与 IAP 引导层六个层次；跨中断与主循环的数据交换只通过一条单生产者单消费者环形队列完成，是所有并发设计的交汇点。工程存在大量与当前代码不一致的历史文档（尤其是 Flash 布局与引脚拓扑），专业复核时须以 `.ioc`、`gpio.c`、`main.h` 及链接脚本为唯一权威。

## 一、工程现状确认与阅读心智模型

所有结论均来自实际代码。芯片型号取 `DP83848/DP83848.ioc:28` 的 `Mcu.CPN=STM32F407IGT6`、`:44-45` 的 `STM32F407I(E-G)Tx`/`LQFP176`；HAL 版本取自 `.ioc:341` 的 `STM32Cube FW_F4 V1.28.3`；工具链取自 `cmake/gcc-arm-none-eabi.cmake:9-32` 的 `arm-none-eabi-` 前缀与 `-mcpu=cortex-m4 -mfpu=fpv4-sp-d16 -mfloat-abi=hard`。

是否使用 RTOS 已确证为否：`.ioc:30-42` 的外设清单无 RTOS 条目，全部被编译的源文件（根 `CMakeLists.txt:115-123`、`cmake/stm32cubemx/CMakeLists.txt:38-165`、`Bootloader/CMakeLists.txt:76-89`）均无 FreeRTOS/ThreadX/CMSIS-RTOS；`LWIP/Target/lwipopts.h:58` 为 `WITH_RTOS 0`、`:66` 为 `NO_SYS 1`；`Core/Src/main.c:158-172` 是典型的超级循环。因此整个固件的并发只有两个来源：DRDY 外部中断与 TIM7 定时中断，lwIP 的全部回调都在主循环里串行执行。

给非硬件读者一个类比：把整块板子想成一家小工厂。三片 AD7767 是三台按自己节拍出产品的机器，DRDY 引脚是机器的"出货铃"，中断服务程序是听到铃就去取一件产品并暂存的搬运工，环形队列是三个中转货架，主循环是定期从货架取满 80 件装箱、贴上标签、交给物流（TCP/lwIP）发货的打包员。工厂没有操作系统调度员，只有一条不停转的装配线主循环，以及会打断它的搬运工铃铛。

## 二、工程总览：目录、分层与模块依赖

工程根目录为 `DP83848/`。核心目录与职责如下，第三方组件已单独标注来源。

`Core/` 是 CubeMX 生成的 MCU 配置与中断入口：`Src/main.c` 是系统总入口与时钟配置，`Src/stm32f4xx_it.c` 是中断向量对应的服务函数，`Src/gpio.c`/`spi.c`/`dma.c`/`tim.c`/`i2c.c`/`usart.c` 是外设初始化，`Src/net_config.c` 管理存于 Flash 的 IP 配置表；`Inc/main.h` 是引脚宏的事实来源之一。

`AD7767/` 是本项目最核心的自研驱动（`ad7767.c` 984 行）：器件初始化、寄存器直驱读取、32 点成块、坏值抑制、统计计数、同步诊断全部在此。它被单独提到 `-O2` 编译（`CMakeLists.txt:110-113`），因为三路合计约 96 k 次/秒中断，实测 `-O0` 下单次中断约 9.5 µs，占 31.25 µs 周期的 30%。

`LWIP/` 与 `Middlewares/Third_Party/LwIP/` 是协议栈：`LWIP/App/lwip.c` 是协议栈初始化与主循环处理入口，`LWIP/Target/ethernetif.c` 是以太网网卡驱动与零拷贝接收池，`LWIP/Target/lwipopts.h` 是裁剪配置（无 RTOS、无 DHCP）。

`Core/Src/tcp_echoserver.c`（2221 行）是应用层枢纽：向上承接 lwIP 的 TCP 回调，向下注册 AD7767 的块回调，内部实现命令分派、738 B 组帧、环形队列消费与断流统计。`HDC1010/` 是 I2C2 温湿度传感器驱动，其读数被写入数据帧尾部；`HALL/` 是霍尔输入自检模块，使用 TIM7，与采集数据链完全无关。

`Bootloader/` 是 IAP 引导程序：独立编译、独立链接脚本、自身也带一份 lwIP 与 TFTP 服务器，实现 A/B 槽升级。`Drivers/` 下的 CMSIS、STM32F4xx_HAL_Driver 以及 `Drivers/BSP/Components/dp83848/` 是厂商与第三方代码，其中 dp83848 只是 PHY（MDIO/MII）驱动，不参与 pbuf 与协议栈。

模块依赖的主方向是：启动文件 → main →（HAL 外设初始化 + lwIP 初始化 + TCP 服务初始化）→ 驱动注册回调 → 中断产生数据 → 主循环消费并交给 lwIP。反向依赖只有一处，即 AD7767 驱动通过函数指针 `s_block_sink` 回调应用层（`ad7767.c:77-82`），这是一处刻意保留的"驱动不认识应用"的解耦点。

## 三、启动与初始化流程

上电复位后，Cortex-M4 从向量表首字取主堆栈、从复位向量进入启动文件。`startup_stm32f407xx.s:123-143` 定义 `.isr_vector` 段与 `g_pfnVectors`，第 0 字为 `_estack`（`:128`），第 1 字为 `Reset_Handler`（`:129`）。`Reset_Handler` 在 `:57-102`：设置栈指针（`:61`）→ 调用 `SystemInit`（`:64`）→ 将 `.data` 从 Flash 拷到 RAM（`:66-81`）→ 清零 `.bss`（`:83-95`）→ 调用 `__libc_init_array`（`:98`）→ 进入 `main`（`:100`）。

这里有一个容易误解的点：`SystemInit`（`Core/Src/system_stm32f4xx.c:167-182`）只做 FPU 使能和条件性的向量表重定位，并不配置 PLL。真正的时钟配置在 `main.c:180-219` 的 `SystemClock_Config()`：HSE 25 MHz 经 PLL（M=25、N=336、P=/2、Q=4，`main.c:197-200`）得到 SYSCLK 168 MHz，AHB 不分频、APB1 四分频（42 MHz）、APB2 二分频（84 MHz）、Flash 等待周期 5。HAL 的 1 ms 时基并非 SysTick，而是 TIM4（`Core/Src/stm32f4xx_hal_timebase_tim.c:41-112`，84 MHz 经 83+1 与 999+1 分频得到 1 kHz，`main.c:238-241` 在周期回调里调 `HAL_IncTick`）；`main.c:89-92` 关于基于 SysTick 的注释是过时的。

`main()`（`main.c:75-174`）在进入超级循环前的动作严格有序，依次为：重定位向量表到自身槽位（`:86-87`）→ 重新开全局中断（`:93`，因为 Bootloader 跳转前关了中断）→ `HAL_Init`（`:100`）→ `SystemClock_Config`（`:107`）→ GPIO、SPI1/2/3、USART1/2/3、lwIP、I2C2、TIM7 初始化（`:114-123`）→ HDC1010 初始化（`:128`）→ DWT 周期计数器初始化（`:130`）→ 霍尔自检初始化（`:135`，只降优先级不启动采样）→ TCP 服务初始化（`:137`）→ 关 DRDY 中断、执行 `AD7767_InitAll()` 唤醒器件、再开中断（`:144-146`）。最后一步的顺序至关重要：器件在 SYNC 复位期间若被 ISR 插入读 SPI，实测会让某些通道此后每次读都超时，因此必须先屏蔽再初始化。

`AD7767_InitAll()`（`ad7767.c:148-209`）的具体动作是：对被唤醒的通道直接置位 `SPI->CR1` 的 SPE 位（`:161-171`），对掉电通道执行 `HAL_SPI_DeInit` 关闭外设；然后三路全部拉低 SYNC/PD 掉电（`:181` → `PowerDownAll` `:115-126`），再逐路复位并延时约 4 ms 等待器件稳定（`:185-192`），置 `s_armed=1`（`:201`），最后清三路 EXTI 挂起位（`:208`，不改 IMR）。因为 HAL 的 `HAL_SPI_Init()` 结尾会关闭 SPE，而裸寄存器读从不碰 CR1，若不显式置位SPE，写 DR 后 TXE 永不复位、每次读都超时——这是本工程记录中代价最高的一个坑。

主循环（`main.c:158-172`）只有四个调用：`MX_LWIP_Process()`（收包、超时、链路检查）、`HDC1010_Poll()`（40 ms 节流读温湿度）、`tcp_echoserver_spi_stream_poll()`（组帧发送）、`net_config_poll()`（开机 30 s 窗口后应用 Flash 中的 IP 配置）。

## 四、中断与事件链路

三路 DRDY 全部映射到同一个中断向量 `EXTI15_10_IRQn`：CH1 为 PG10→EXTI10、CH2 为 PH12→EXTI12、CH3 为 PA15→EXTI15（`Core/Inc/main.h:74-76/83-85/92-94`，`AD7767/ad7767.h:16-19`，`main.c:148-153` 的注释也一致）。引脚模式为下降沿中断加上拉（`gpio.c:110-147`），NVIC 抢占优先级 1、子优先级 0（`gpio.c:164-165`）。同优先级不嵌套，因此三通道的 SPI 读取天然串行、不会重入——这是把三条线放在同一向量的设计理由。

需要特别指出一处文档冲突：交接说明 §5.29（`AD7767升级日记/AD7767交接说明_2026-10-19.md:373-382`）仍描述旧拓扑"CH1=PG15→EXTI15、CH3=PE8→EXTI8"，而当前源码 `main.h` 以及 2026-12 的排查文档均给出 PG10/PA15 的新接法。涉及引脚结论时以源码为准，§5.29 视为历史记录。

数据采集中断的完整链条是：`EXTI15_10_IRQHandler`（`stm32f4xx_it.c:235-246`，逐位调用 HAL 的三个引脚处理）→ HAL 的 `HAL_GPIO_EXTI_IRQHandler`（读状态寄存器、清挂起位、再调回调）→ `HAL_GPIO_EXTI_Callback`（`ad7767.c:764-782`，先判断同步诊断标志）→ `AD7767_OnDrdyPin`（`:750-761`，按引脚掩码分派，掩码唯一性由 `_Static_assert` 在编译期保证）→ `handle_trigger`（`:680-742`）→ `account_trigger`（`:631-672`）→ `close_block`（`:453-617`）→ `s_block_sink` 回调（`:573-576`）→ `w2_block_sink`（`tcp_echoserver.c:1641-1671`）。回调里绝不能再次写 EXTI 挂起位，否则会连回调执行期间刚到的下一个沿一起清掉，直接造成丢触发。

`handle_trigger` 的顺序固定为"先取时刻、再读数、分类计数、最后记账"：时间戳 `AD7767_NowCycles()` 在读之前取（`:697`），这样读操作耗时抖动不会渗进块时长判据；`AD7767_ReadRaw24Isr`（`:346`）返回五种状态——成功、`ERR_NOT_READY`（进来时已离开 DRDY 窗口）、`ERR_LATE`（读到一半器件更新输出寄存器，拿到混合码，作废）、`ERR_TIMEOUT`（TXE/RXNE 等待超时）、`ERR_PARAM`（通道或指针非法）。成功时先做 24 位符号扩展 `(int32_t)(raw<<8)>>8`（`AD7767_Sign24` `:947-952`）再累加，否则负值会被当作接近 2²⁴ 的大正数。无论读成功与否都调用 `account_trigger`，使读失败只影响数据质量统计、不影响时间轴。

`account_trigger` 在统一时基模式（`AD7767_UNIFIED_TIMEBASE=1`）下只让主路（默认 CH2）计数触发事件，满 32 次时一次性为所有被唤醒通道收块（`ad7767.c:640-671`），块边界因此严格对齐；非主路的 `trig_cnt` 恒为 0，看到 0 不是故障。`close_block` 把 32 个原始点收敛成一个 1 ms 块值：剔极值（不少于 8 点时减掉最大最小再除以 n-2）→ 自适应离群门（门限为 8×已接受块步长 EMA，钳制在 20000~1000000 LSB，预热 32 块内用上限）→ 候选确认（连续 100 块或 4 s 兜底才认作真跳变，否则沿用上一块并累计 `err_outlier`）→ 投递并记录"边界到边界"的块时长。当前编译默认 `AD7767_BLOCK_PROCESS=0`（`ad7767.h:74-76`），剔极值与离群门被整段编译掉，块值退化为纯算术平均，此时 `err_outlier` 恒为 0 属预期。

除采集外还有两个中断源：TIM4 提供 HAL 时基；TIM7 由 `hall` 命令惰性启动，5 kHz 更新中断里只做一次 GPIOF→IDR 位测试与计数（`HALL/hall_io.c:233-314`），抢占优先级已在 `HALL_IO_Init` 降到 2，不会拖慢优先级 1 的 DRDY。以太网则不使用 ETH 中断：工程没有 `ETH_IRQHandler` 也没有 `HAL_NVIC_EnableIRQ(ETH_IRQn)`，收发完全由主循环轮询 `MX_LWIP_Process()` 驱动。

## 五、数据流：从传感器到 TCP 帧

数据面跨两个上下文，唯一交界是环形队列。ISR 侧，`w2_block_sink` 做四件事：停流则直接返回；队列满则丢点而不覆盖（覆盖会让上位机看到"数据连续但内容是旧的"，更难发现）；把块值经 `AD7767_ApplyStreamBits` 右移 5 位（`AD7767_STREAM_BITS=19`）后按 24 位大端拆三字节写入 `ch_fifo[ch][w%320]`；递增写指针与累计点数。队列为每通道 320 点、约 4 帧/320 ms（`tcp_echoserver.c:109/126`），深度是为吸收 PC 端延迟 ACK 造成的数百毫秒停顿；早期 2 帧深度实测在 TCP 背压期间丢约 2.5% 的点。

主循环侧，`tcp_echoserver_spi_stream_poll()`（`tcp_echoserver.c:1682-1866`）是唯一的发送入口。它先做断流检测（任一路 100 ms 无新点则置 `stream_stalled`），再判断三通道是否各攒够 80 点——CH1/CH2 是必须通道，CH3 在默认掉电档位下是可选通道——然后在 `tcp_sndbuf` 足够时组装 738 字节帧并 `tcp_write` + `tcp_output`。任何条件不满足都提前返回，不发送半帧；只有 `tcp_write` 失败会递增 `stream_drop_cnt`。

738 字节帧的结构（`tcp_echoserver.c:92-100`）为：7 字节帧头 `02 01 25 41 42 43 44`（"ABCD"，启动流时写入一次）→ 720 字节数据区（3 通道 × 80 点 × 3 字节大端）→ 温度与湿度各 2 字节（无效时填哨兵 0x7FFF/0xFFFF，由 HDC1010 提供）→ 2 字节包序号 → 1 字节校验和（8 位累加，覆盖前 733 字节）→ 4 字节尾 `AD DA DD AA`。帧率 12.5 fps 对应每 80 ms 一帧。

必须澄清一个易被误解的事实：帧结构确实为 3 路各保留 80 个槽位，但当前默认编译档位 `AD7767_POWERED_CH_MASK=2`（`ad7767.h:130-132`）只唤醒 CH1 与 CH2，CH3 掉电且 SPI3 被关闭，其数据区整段写 0，并累计 `stream_ch3_miss`。因此"每帧都有 3 路真实采样"在当前默认配置下并不成立，这是有意保留的对照实验档位，而非故障。

## 六、控制面：命令协议与配置参数

TCP 监听端口 1030（`tcp_echoserver.c:33`）。accept 回调注册 recv/error/poll 回调；收包时首包直接尝试命令匹配，后续包若上一条响应未发完则用 `pbuf_chain` 挂起，不匹配的一律回显。代码没有按长度前缀重组被 TCP 分段的 8 字节二进制命令——解析要求整个 pbuf 链 `tot_len` 恰好为 8 字节（`tcp_echoserver.c:204-218`），这是协议层面一个需要留意的边界。

二进制命令固定 8 字节 `02 01 CMD P3 00 00 DD AA`，共九个：`0x05` 启动流、`0x06` 停止流、`0x07` 读版本、`0x08` 健康监测（26 字节响应，含温湿度与三路当前块值高 16 位）、`0x09` 读 IP 列表、`0x0A` 选 IP、`0x0B` 恢复默认 IP、`0x0C` 进入 Bootloader（写 `0x55AA55AA` 到 `0x080DFFF8` 后软复位）、`0x1A` 读采集统计（153 字节，P3=0x01 时先清零）。其中 `0x0A`/`0x0B`/`0x0C` 都会先停流，`0x0A`/`0x0B` 的实际 Flash 写入与 netif 切换延后到 `tcp_echoserver_sent` 回调中进行，以免在 ACK 未发出时改变本机 IP。

文本命令在 `tcp_echoserver_handle_text_cmd()`（`tcp_echoserver.c:801-1555`）中实现，字符串先转小写再逐一匹配：`help`/`?`、`hello`、`status`、`ver`/`version`、`hdc`、`hdcscan`、`hall`（带 `on/off/reset/pull up|down|none` 子命令）、`spiprobe`、`reinit`、`uptime`、`drop`、`adc`、`dwt`、`trig`、`sync`、`syncend`。这里要纠正一个常见误解：`adc`/`trig`/`drop`/`dwt`/`ver`/`sync` 并不在 `ad7767.c` 中，而是在通信层。历史上器件上电后处于掉电态、必须先发一次 `adc` 才会转换；当前 `main.c:144-146` 改为开机即执行 `InitAll()`，上游上电后直接发 `0x05` 就有数据，但 `adc` 命令仍保留首次执行时调用 `InitAll` 的兼容逻辑（`tcp_echoserver.c:1171-1175`）。

关键编译期开关的默认值均可从 `ad7767.h` 单独确定：`AD7767_STREAM_BITS=19`（`:95-97`）、`AD7767_STREAM_SHIFT=5`（`:98`）、`AD7767_BLOCK_PROCESS=0`（`:74-76`）、`AD7767_UNIFIED_TIMEBASE=1`（`:111-113`）、`AD7767_POWERED_CH_MASK=2`（`:130-132`）、`AD7767_TIMEBASE_MASTER_CH=CH2`（`:157-163`）、`AD7767_BLK_TRIG=32`/`AD7767_FRAME_PTS=80`/`AD7767_CYC_PER_US=168`（`:12-14`）。`AD7767_CH_POWERED(ch)` 是唯一允许用于判断通道是否上电的宏（`:138-150`）——该档位是枚举语义而非位掩码，曾因按位掩码解释误关 SPI2 导致 CH2 100% 超时。

## 七、核心函数与核心变量

以下函数构成本工程可复述的实现主线，括号内为主要调用关系。

`AD7767_InitAll`（`ad7767.c:148-209`）：上电/复位后唤醒器件；被 `main`、`adc`、`sync` 调用；调用 `PowerDownAll`、`Sync`、`HAL_SPI_DeInit`。副作用是改变三路 SYNC/PD 电平、SPI 外设状态与 `s_armed`。

`AD7767_ReadRaw24Isr`（`ad7767.c:346`）：从指定通道读一次 24 位码；输入通道号、输出码值指针，返回五态枚举；只被 `handle_trigger` 调用；直接读写 SPI 寄存器、BSRR 与 DWT，失败路径也释放片选。

`handle_trigger`（`ad7767.c:680-742`）：单次触发的总控；被 `AD7767_OnDrdyPin` 调用；调用读数、符号扩展与记账；更新 `s_ch[ch]` 全部块状态字段。

`close_block`（`ad7767.c:453-617`）：把 32 点收敛为 1 ms 块值并投递；被 `account_trigger` 调用；调用 `s_block_sink`；更新块参考值、EMA、统计计数与块时长。

`w2_block_sink`（`tcp_echoserver.c:1641-1671`）：ISR 与应用的唯一写入点；由驱动回调触发；写 `ch_fifo`/`ch_wr`/`w2_point_cnt`，不碰帧头尾，这是"永不发出半帧"的结构性保证。

`tcp_echoserver_spi_stream_poll`（`tcp_echoserver.c:1682-1866`）：主循环组装并发送 738 B 帧；读环形队列、写 `stream_frame`、调用 `tcp_write`/`tcp_output`，更新帧计数与丢帧统计。

`tcp_echoserver_handle_binary_cmd` / `tcp_echoserver_handle_text_cmd`（`tcp_echoserver.c:263-679` / `:801-1555`）：命令分派；前者控制流状态与帧头、进入 Bootloader、清零统计；后者提供诊断与实验入口。

核心共享变量及其并发属性：`s_ch[3]`（`ad7767.c:47`，块状态与统计，字段均为 `volatile`，唯一写者是 ISR，主循环经 `AD7767_GetCh` 只读）；`s_sync_running`（`ad7767.c:59`，`volatile`，同步诊断与采集互斥）；`s_block_sink`（`ad7767.c:77`，初始化期赋值一次、运行期不改，无锁）；`stream_enabled`/`stream_drop_cnt`/`stream_drop_consec`/`stream_stalled`/`w2_frame_cnt`/`stream_ch3_miss`（`tcp_echoserver.c:113-121`，`volatile`）；`ch_fifo`/`ch_wr`/`ch_rd`（`tcp_echoserver.c:126-128`，单生产者单消费者环形队列，索引用无符号差 `(uint16_t)(wr-rd)` 表示占用量，清零与读指针推进用 `__disable_irq`/`__enable_irq` 保护）。Cortex-M4 上对齐的 32/16 位访问本身原子，但主循环读取多个统计字段并非原子快照；`trig` 命令刻意先读 `ok` 再读 `trig_total` 并以后者作分母（`tcp_echoserver.c:1378-1386`），就是一种有意的口径选择。需要专业复核的是 `AD7767_ResetStats()`（`ad7767.c:84-108`）在主循环清零统计时 ISR 可能并发自增，代码无临界区，可能造成计数丢失或回涨。

## 八、构建、存储布局与启动引导

构建系统为 CMake 3.22 + Ninja（`CMakePresets.json:7-37`），C11、ASM 启用，Debug 为 `-O0 -g3`。目标包括主应用 `DP83848`（链接 `STM32F407XX_APP.ld`）、Bootloader `DP83848_BOOT`（`-Os`，链接 `BOOT.ld`，生成 elf 与 bin）、三个槽位应用 `app_a`/`app_b`/`app_c`（版本号 1.0.0/2.0.0/3.0.0，A 用 `APP.ld`，B/C 用 `SLOT_B.ld`）以及两个跳转测试应用。全局 `-T` 已被取消（`cmake/gcc-arm-none-eabi.cmake:39-43`），改为每个目标各自 `target_link_options(-T...)`，因为全局 `-T` 曾导致 APP.ld 与 BOOT.ld 被拼接、`.data`/`.bss` 符号错乱。另一个必须知道的约束是：CubeMX 每次 GENERATE CODE 会删掉 `cmake/stm32cubemx/CMakeLists.txt` 末尾三条 `PARENT_SCOPE` 导出，根 `CMakeLists.txt:34-92` 内置自愈脚本恢复之；但若 CubeMX 仍开着会锁住该文件导致自愈失败，因此正确顺序是"GENERATE → 关闭 CubeMX → 再 build"。此外改过链接脚本后 Ninja 不会自动重链，必须删除目标 elf 或 `--clean-first` 强制重链。

以代码为准的 Flash 布局（`Bootloader/flash_if.h:17-49`、`Core/Inc/boot_request.h:16`、`STM32F407XX_*.ld`）是：Bootloader 占 `0x08000000` 起 128 KB（sector 0–4），Slot A 占 `0x08020000` 起 256 KB，`Slot B` 占 `0x08060000` 起 384 KB，sector 10 为标志区（`SLOT_A_META_ADDR=0x080DFFD0`、`SLOT_B_META_ADDR=0x080DFFE0`、`BOOT_REQUEST_ADDR=0x080DFFF8`、`BOOT_SLOT_ADDR=0x080DFFFC`），sector 11 的 `0x080E0000` 起为禁止擦除的 IP 配置区。`IAP_Flash_Layout.md` 声称的 Bootloader 48 KB、Slot A `0x08010000`/320 KB、标志区在 `0x0800FFF8` 全部已过时；多个源文件头注释也仍写旧地址，均不可作为依据。

Bootloader 的 `main`（`Bootloader/bootloader_main.c:95-149`）在初始化后读升级标志：若为 `BOOT_REQUEST_UPGRADE` 则启动 lwIP 与 UDP 69 端口的 TFTP 服务器并常驻，不再超时跳 App；否则用 `iap_slot_get_active()` 与 `iap_slot_validate()` 判断有效槽，有效则 `jump_to_app`（`:45-84`：校验初始 SP 落在 RAM 范围 → 关中断 → 清 NVIC 使能与挂起 → 停 SysTick → 设 `SCB->VTOR` → 设 MSP → 直接调用复位向量）；无有效槽则每 300 ms 打印 `NO APP`。TFTP 升级不检查文件名，逐 512 B 写入备用槽，末 4 字节为 CRC32，校验通过才 commit 并翻转 active，然后无条件软复位。日常烧写统一走 `scripts/factory_flash.py`（首次全量，迭代加 `--no-erase` 保留 IP 配置）。

## 九、专业复核要点

实现逻辑主线可归纳为一句话：三路独立 DRDY 中断各读各的 SPI，每 32 个触发事件出一个 1 ms 块值，块值经 19 位右移写入环形队列，主循环从队列取 3×80 点组装 738 B 帧交给 lwIP 发送，命令面通过同一 TCP 连接控制流状态并上报统计。复核时建议沿这条主线逐点对照文件与行号，重点验证四类边界条件。

第一类是上下文边界：ISR 只做单点读与写队列，主循环只做取点与组帧，两者之间没有函数调用、只有共享内存；任何把耗时处理（例如 4 ms 的 `HAL_Delay`）或第二个 SPI 读放进 DRDY 窗口的改动都会破坏数据完整性。第二类是互斥：一个 DRDY 窗口只读一次，第二次读必得 `0x000000`；`sync` 诊断通过收窄 EXTI 的 IMR 并置 `s_sync_running` 与采集互斥，且诊断本身不碰 SPI。第三类是量纲：驱动内部的块平均、剔极值与离群门全部保持 24 bit 量纲，19 bit 移位只发生在发送出口（`ad7767.h:165-172` 的 `AD7767_ApplyStreamBits`）；若把移位挪进驱动，门限相对信号会变严 32 倍，输出退化为"每 100 ms 一跳"的台阶。第四类是并发口径：`AD7767_ResetStats` 无临界区、`ch_fifo` 队列满丢弃不计数、TCP 分段的 8 字节命令不重组，这三处是统计数字与现场现象对不上时最可能的来源。

需要明确标注的待确认项包括：板载 HSE 晶振是否确为 25 MHz（代码与 `.ioc` 均按 25 MHz 配置，硬件实测无法从代码确认）；当前工作树是否已完成 PG10/PA15 新拓扑的最终硬件定版（源码与 2026-12 文档一致，但交接说明 §5.29 仍描述旧线）；`flags.bin`/`flags_b.bin` 是否对应在板固件；`boot_request.h:27-29` 把若干宏写在 include guard 之外是否会在多包含时产生重定义告警；以及 `AD7767_ResetStats` 与 ISR 并发的实际影响。此外 `IAP_Flash_Layout.md`、`CLAUDE.md`、部分 `.ld` 文件头注释以及 `main.c:81` 的槽位地址注释均与代码不符，复核时应忽略这些文字。

## 十、结论

该工程是一套层次清晰、边界明确的裸机采集固件：启动层与 HAL 层由 CubeMX 管理，自研 AD7767 驱动专注采样与成块，lwIP 负责网络，通信层承担命令与组帧，Bootloader 负责 A/B 升级，三者通过回调与环形队列松耦合。理解它的关键是抓住"中断生产者—队列—主循环消费者"这条单一数据主干，以及"所有量纲处理留在 24 bit、只在出口移位"这条不变量。给出任何修改建议前，应先按本文的可追溯引用确认当前源码，而不是依赖工程内大量过时的说明文档。

## 十一、局限性

本文只分析 `DP83848/` 下与固件相关的源码、`.ioc`、链接脚本和项目文档，不包含上位机程序、硬件原理图实测与示波器验证。所有关于"当前默认配置"的结论基于编译期宏在源码中的默认值，若实际构建通过外部 `-D` 覆盖则可能不同（仓库内未发现此类覆盖）。对硬件行为（晶振实际频率、探头接线、PHY 链路稳定性）不作确定性断言。

## 参考来源

1. [main.c — 系统入口、初始化序列与超级循环](DP83848/Core/Src/main.c)
2. [main.h — 引脚宏事实来源](DP83848/Core/Inc/main.h)
3. [ad7767.h — 驱动导出、编译期开关与宏默认值](DP83848/AD7767/ad7767.h)
4. [ad7767.c — 采集驱动、中断路径与块处理](DP83848/AD7767/ad7767.c)
5. [tcp_echoserver.c — 命令分派、组帧与发送](DP83848/Core/Src/tcp_echoserver.c)
6. [stm32f4xx_it.c — 中断服务入口](DP83848/Core/Src/stm32f4xx_it.c)
7. [system_stm32f4xx.c — SystemInit 与时钟变量](DP83848/Core/Src/system_stm32f4xx.c)
8. [stm32f4xx_hal_timebase_tim.c — TIM4 时基](DP83848/Core/Src/stm32f4xx_hal_timebase_tim.c)
9. [lwip.c — 协议栈初始化与主循环处理](DP83848/LWIP/App/lwip.c)
10. [ethernetif.c — 网卡驱动与 PHY 链路](DP83848/LWIP/Target/ethernetif.c)
11. [lwipopts.h — 无 RTOS/无 DHCP 裁剪配置](DP83848/LWIP/Target/lwipopts.h)
12. [hdc1010.c — 温湿度传感器驱动](DP83848/HDC1010/hdc1010.c)
13. [hall_io.c — 霍尔自检模块](DP83848/HALL/hall_io.c)
14. [bootloader_main.c — 启动决策与跳转](DP83848/Bootloader/bootloader_main.c)
15. [flash_if.h — A/B 槽与标志区地址常量](DP83848/Bootloader/flash_if.h)
16. [iap_slot.c — 槽状态机与提交/回滚](DP83848/Bootloader/iap_slot.c)
17. [tftp_server.c — TFTP 升级流程](DP83848/Bootloader/tftp_server.c)
18. [STM32F407XX_APP.ld — 应用链接脚本](DP83848/STM32F407XX_APP.ld)
19. [CMakeLists.txt — 构建目标与自愈机制](DP83848/CMakeLists.txt)
20. [gcc-arm-none-eabi.cmake — 工具链与编译选项](DP83848/cmake/gcc-arm-none-eabi.cmake)
21. [AD7767交接说明_2026-10-19.md — 历史踩坑记录（部分已过时）](DP83848/AD7767升级日记/AD7767交接说明_2026-10-19.md)
22. [research_report_firmware_data_path.md — 既有数据路径分析](research_report_firmware_data_path.md)
