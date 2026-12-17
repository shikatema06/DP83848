# 下位机数据传输：流程图与逐函数实现说明

范围：仅 MCU 固件（`DP83848/`），不含上位机。路径均相对 `DP83848/`。

![数据面流程图](firmware_dataflow_main.png)

![控制面流程图](firmware_dataflow_command.png)

## 0. 一句话链路

DRDY 下降沿（每个通道 32 kSPS）进 EXTI，ISR 里读一次 SPI 并累加；主路数满 32 次时三路同时收块，得到 1 ms 一个的块均值，写进 3 字节点队列；主循环发现三路各攒够 80 点，就拼成 738 字节帧用 `tcp_write` 交给 lwIP，经 ETH DMA 发到 PC 的 1030 端口。

整条链路跨两个上下文：ISR 只做"读一个点、写一个点"，主循环只做"取 80 个点、拼一帧、发一帧"。缓冲区是两者唯一的交界。

## 1. 图怎么读

图 1 上半区是中断上下文，每个节点都是 31.25 µs 触发一次的路径；节点 6 的 `trig_cnt == 32` 是唯一的循环判定，不满 32 就从左侧回到"等下一次触发"，这个循环 32 次正好 1 ms，所以出块节奏是 1 kHz。下半区是主循环，三个黄色节点是提前返回的分支：点数不够、发送窗口不够、`tcp_write` 失败，任何一条成立本轮就放弃，下轮再来。虚线横穿处是上下文切换，也就是说两个区域之间没有函数调用，只有共享内存。

图 2 是同一个 TCP 连接上的命令面。主链是"建连 → 收包 → 分派 → 应答"，右侧三条支路分别是文本命令、启停流、断链清理。

## 2. 逐函数讲解

### 2.1 中断与单点采样

**`EXTI15_10_IRQHandler()`** `Core/Src/stm32f4xx_it.c:235`

函数体只有三行，依次对 `DRDY_AD7767_1_Pin`、`_2_`、`_3_` 调 `HAL_GPIO_EXTI_IRQHandler()`。三路 DRDY 都落在 EXTI 的 10~15 号线上，共用一个中断向量，所以必须在这一个入口里逐位分派。三路中断优先级同为 1，Cortex-M 的规则是同优先级不嵌套，因此三个通道的 SPI 读取天然串行，不会重入。

**`HAL_GPIO_EXTI_IRQHandler()`** HAL 库

标准"读-清-回调"三步：检查 `EXTI->PR` 对应位是否置起，写 1 清掉，再调 `HAL_GPIO_EXTI_Callback()`。清除动作必须由它完成——回调里再写 `EXTI->PR` 会连"回调执行期间刚到达的下一个沿"一起清掉，直接表现为丢触发。

**`HAL_GPIO_EXTI_Callback()`** `AD7767/ad7767.c:749`

覆盖 HAL 的 `__weak` 空实现，做一次分流：若 `s_sync_running` 非 0（三路同步性诊断进行中），只处理 CH2 的沿并调 `sync_sample_isr()` 后立即返回，绝不进采集路径；否则交给 `AD7767_OnDrdyPin()`。为什么诊断和采集必须互斥：AD7767 一个 DRDY 窗口只允许读一次，第二次读会拿到 0x000000，诊断若插进来读 SPI，采集数据就被污染成零。

**`AD7767_OnDrdyPin(pin)`** `AD7767/ad7767.c:729`

三个 `if/else if` 按引脚掩码分派到 `handle_trigger(CH1/CH2/CH3)`。这里靠编译期 `_Static_assert` 保证三个掩码两两不同；若相同，某一路永远命中不到第一个分支，且编译器不会报错，所以用断言把这个隐患拦在编译期。

**`handle_trigger(ch)`** `AD7767/ad7767.c:665`

单次触发的完整处理，顺序固定为"取时刻 → 读 → 分类计数 → 记账"：

- 时间戳在**读之前**取（`AD7767_NowCycles()`）。块边界定义为触发瞬间，若放在读之后取，本次读花 4 µs 还是 0.4 µs 的抖动会直接渗进块时长，而"丢沿"判据的门限只有 3%，两者会混在一起。
- `AD7767_ReadRaw24Isr()` 返回四种状态，分别累加 `ok`、`err_ready`、`late`、`err_timeout`。`ERR_LATE` 表示读的 24 bit 跨过了输出寄存器更新点，拿到的是半新半旧的混合码，必须作废——宁少不错。
- 成功后 `AD7767_Sign24()` 符号扩展再累加，同时维护本块的 `smin`/`smax`，供后面剔极值用。
- 无论读成功与否都调 `account_trigger()`。这一点很关键：读失败只影响数据质量统计，不影响时间轴，所以某路 100% 读失败时表现为 `blk_drop` 增长而不是静默停帧。

**`AD7767_ReadRaw24Isr(ch, *raw)`** `AD7767/ad7767.c:346`

寄存器直驱的 3 字节读，全部细节都在这一个函数里：

- 先 `drdy_is_low_fast()` 确认在窗口内，不在就直接返回 `ERR_NOT_READY`。
- 检查 `SPI_CR1_SPE`，为 0 就自己置位。CubeMX 生成的 `HAL_SPI_Init()` 结尾会把 SPE 关掉，只有 HAL 收发函数才临时打开；纯寄存器读若不补这一位，写 DR 后 TXE 永不复位，此后每次读都超时。这是本工程踩过最贵的坑之一。
- 若 `SR` 里 `RXNE` 已置，先读一次 DR 丢弃残留字节，否则它会冒充本次的第 1 字节。
- CS 拉低后逐字节循环：等 TXE → 写 DR=0 → 等 RXNE → 读 DR。超时判据用 DWT 差值，且每 8 次循环才检查一次——正常一个字节约 170 拍就过，每次都读 DWT 等于给轮询加固定开销。
- 读完 CS 拉高，再复检一次 DRDY。若已变高，说明跨越了更新点，返回 `ERR_LATE`。失败路径也必须释放 CS，否则器件被永久选中。

**`drdy_is_low_fast(ch)`** `AD7767/ad7767.c:287`

直读 `port->IDR & pin`，比 `HAL_GPIO_ReadPin()` 少一层调用和参数检查。ISR 里每个点要调两次（读前、读后），这点开销值得省。

**`cs_write(ch, low)`** `AD7767/ad7767.c:301`

用 `BSRR` 单次写完成置位/复位：参数为 1 时写 `pin << 16`（高 16 位是复位通道）把 CS 拉低，为 0 时写 `pin`（低 16 位置位通道）把 CS 拉高。相比"读-改-写 ODR"不会被中断打断成半个操作。

**`AD7767_Sign24(raw)`** `AD7767/ad7767.c:932`

`(int32_t)(raw << 8) >> 8`，把 bit23 先顶到 bit31 再算术右移回来，完成符号扩展。直接 `(int32_t)raw` 会把 bit23 当数据位，负值全变正数——而且结果看起来像正常码值，极难排查。左移在无符号域完成，避免有符号左移的未定义行为。

**`AD7767_NowCycles()` / `AD7767_DwtInit()`** `AD7767/ad7767.c:954 / 961`

直接返回 `DWT->CYCCNT`，168 MHz 下 25.6 s 回绕，所有比较都用无符号差 `now - t0`。初始化用 `|=` 只置 `TRCENA` 和 `CYCCNTENA`，不能整字写，否则会把 DEMCR 里别的调试位清掉；顺序也不能反，`TRCENA` 是总开关。

### 2.2 出块与点队列

**`account_trigger(ch, trig_cyc)`** `AD7767/ad7767.c:624`

触发记账。每路都执行 `trig_total++`（触发率统计因此不受收块策略影响），但只有 `AD7767_TIMEBASE_MASTER_CH`（CH2）继续数 `trig_cnt`。主路满 32 次时，用一个 `for` 循环把三路 `trig_cnt` 清零并各调一次 `close_block()`，`trig_cyc` 用的是主路时刻。这样三路的块边界严格同刻，量的是同一个 1 ms 网格。非主路的 `trig_cnt` 全程保持 0，看到 0 不要当成故障。

**`close_block(ch, trig_cyc)`** `AD7767/ad7767.c:453`

把 32 个原始点收敛成一个块值，分四步：

- 剔极值：`n >= 8` 时从和里减掉 `smin` 和 `smax` 再除以 `n-2`。单点坏值（错位读、SPI 毛刺）最多影响 1/31，直接消失，代价是噪声约 +0.4 dB。
- 离群门：与上一块 `blk_ref` 比较，门限 `thr = ema_step × 8`，夹在 20000~1000000 LSB 之间；预热 32 块内放宽到上限，先学噪声水平。|Δ| ≤ thr 就跟随并把这个 |Δ| 以 1/8 权重喂进 `ema_step`，实现阈值自学习。
- 超门限不立即接受，而是进入候选：与 `blk_cand` 差在 ±50000 以内则 `cand_cnt++`，否则重置候选。连续 100 块（100 ms）确认，或 `hold_cnt` 到 4000 块（4 s）兜底，才认作真跳变；否则沿用 `blk_ref` 并 `err_outlier++`。真正的保护是"持续时间"——坏值台阶只持续几块到几十块，真跳变是永久的。
- 记录块时长：`blk_dur_cyc = now - blk_start_cyc`，必须量"块边界到块边界"，那是 32 个采样周期 = 1.000 ms；若量"块内首沿到末沿"只有 31 个周期（969 µs），会被误判成丢沿。

最后把 `acc/cnt/trig_cnt` 清零。整块一个点都没读到时走 else 分支，只 `blk_drop++`，不沿用上一块——造假点比丢一块更危险。

2026-12-11 增加了编译期开关 `AD7767_BLOCK_PROCESS`（`AD7767/ad7767.h:58`）：置 0 时上面第 ① ② 步整段编译掉，块值退化为 `blk = acc / cnt` 的算术平均，不含剔极值与离群门。当前默认 0。置 0 时 `blk_ref` / `ema_step` / `err_outlier` 不再更新，0x1A 统计里 `err_outlier` 恒为 0 属预期，不是故障。

**`s_block_sink` 回调与 `AD7767_SetBlockSink()`** `AD7767/ad7767.c:77/79`

驱动只保存一个函数指针，出块时判空后调用。注册发生在 `tcp_echoserver_init()`，早于 `AD7767_InitAll()`，避免开机头几个块因为回调没挂上而丢掉。指针只在初始化阶段赋值一次，运行期不再改，所以不做并发保护。

**`AD7767_ApplyStreamBits(v)`** `AD7767/ad7767.h:127`

`(int32_t)((uint32_t)v >> AD7767_STREAM_SHIFT)`，`SHIFT = 24 - AD7767_STREAM_BITS`。19 bit 模式下右移 5 位，用无符号移位实现，负数也走逻辑右移，行为完全由标准定义。这是整条链路唯一的位宽出口，改一处全局生效。

**`w2_block_sink(ch, point)`** `Core/Src/tcp_echoserver.c:1635`

中断上下文的入口，刻意做得极短：

- `stream_enabled == 0` 直接返回。停流时 ISR 仍然在跑，只是不往队列里堆。
- 队列满判定用 `(uint16_t)(ch_wr[ch] - ch_rd[ch]) >= CH_FIFO_PTS`。两个单调递增的 16 位计数器做无符号差，满/空不会混淆，也不必处理回绕。
- 队列满就丢点，绝不覆盖未发数据。覆盖会让上位机看到"数据连续但内容是旧的"，比丢点更难发现。
- `AD7767_ApplyStreamBits()` 之后按 24 bit 大端拆 3 字节，写 `ch_fifo[ch][w % 320]`，`ch_wr++`，`w2_point_cnt++`（后者只用于断流探测）。
- 只写数据区，不碰帧头/帧尾/校验和。这是"永远不会发出半帧"的结构性保证。

队列深度 320 点 = 4 帧 = 320 ms。这个深度是为吸收 PC 端延迟 ACK 造成的数百毫秒停顿；2 帧深度时实测丢点约 2.5%，4 帧后降到可接受。

### 2.3 组帧与发送

**`tcp_echoserver_spi_stream_poll()`** `Core/Src/tcp_echoserver.c:1676`

主循环里唯一的数据发送入口，每轮 `while(1)` 调一次：

- 断流检测：`w2_point_cnt` 与上轮不同就刷新 `w2_last_cyc` 并清 `stream_stalled`；超过 100 ms 没变化就置 `stream_stalled`。它只是可观测标志，不阻止发帧。
- 组帧条件：CH1、CH2 必须各 ≥ 80 点；CH3 单独判断，不足时 `ch3_ok = 0`、不参与阻塞、整段填 0，并累加 `stream_ch3_miss`。`AD7767_POWERED_CH_MASK != 0` 时，未唤醒的通道直接跳过，不参与 `all_full`。
- 任一路不够就 `return`，等下一轮。
- `tcp_sndbuf(pcb) < 738` 也 `return`。发送队列只有 2 帧深度，等几毫秒不会丢点，队列里的 320 点能兜住。
- 铺数据：三路各取 80 点，按 `7 + c*240 + i*3` 的偏移写进 `stream_frame`，每点 3 字节大端。CH3 缺数据写 0，不沿用上一帧旧值。
- 帧尾：先取 `HDC1010_GetLatest()`，有效且未过期就写 0.01 单位原值，否则写超量程哨兵 `0x7FFF`/`0xFFFF`。必须在算校验和之前写，否则校验覆盖不到这两个字段。
- 包序号 `spi_pkg_index` 自增，`iap_data_check()` 算 8 位累加和放 733，再写 `AD DA DD AA`。
- `tcp_write(..., TCP_WRITE_FLAG_COPY)`。带 COPY 意味着数据拷进 pbuf 后 `stream_frame` 立刻可复用，全链路只需要这一块 738 B 缓冲；失败则 `stream_drop_cnt++`、`stream_drop_consec++` 并返回，队列不动。
- 只有写成功才推进 `ch_rd += 80`，且用 `__disable_irq()` 包住，保证与 ISR 的 `ch_wr` 比较是原子的。CH3 本帧没被消费时读指针不动，它攒下的点一个不丢。
- 最后 `tcp_output()` 立刻把 pbuf 推出去，`w2_frame_cnt++`，清连续丢帧计数。

**`iap_data_check(data, len)`** `Core/Src/tcp_echoserver.c:1615`

8 位累加和：`sum += data[i]`，返回低 8 位。名字沿用老协议的 `IAP_DataCheck`，不是 CRC32（`net_config.c` 里另有一套真 CRC32 用于 Flash 里的 IP 表）。上位机必须用同一算法，否则历史记录不兼容。

### 2.4 命令通道

**`tcp_echoserver_init()`** `Core/Src/tcp_echoserver.c:1862`

两件事：先 `AD7767_SetBlockSink(w2_block_sink)` 挂上生产者的出口，再 `tcp_new()` → `tcp_bind(IP_ADDR_ANY, 1030)` → `tcp_listen()` → `tcp_accept()`。`tcp_listen` 会换一个新的 pcb，所以必须用返回值覆盖原指针。bind 失败时 `memp_free(MEMP_TCP_PCB, ...)` 回收，否则 pcb 池泄漏。

**`tcp_echoserver_accept()`** `Core/Src/tcp_echoserver.c:1894`

`tcp_setprio(TCP_PRIO_MIN)` 把连接降到最低优先级，避免命令处理抢占数据路径。然后 `mem_malloc` 一个 `tcp_echoserver_struct` 保存连接态（`state`、`pcb`、待发 pbuf、`streaming`、`pending_ip_switch`），用 `tcp_arg` 把它挂到 pcb 上，再注册 `recv`/`err`/`poll` 三个回调。分配失败时同样走 `connection_close(newpcb, NULL)` 并返回 `ERR_MEM`——该函数对 `es == NULL` 有判空，所以这条路径是安全的，只是连接建不起来。

**`tcp_echoserver_recv()`** `Core/Src/tcp_echoserver.c:1934`

lwIP 收包回调，按连接状态分派：

- `p == NULL` 表示对端关闭。若还有待发数据就先发完再关；否则清 `stream_es` 并 `connection_close()`。
- `err != ERR_OK` 直接释放 pbuf。
- `ES_ACCEPTED`（第一包）：转 `ES_RECEIVED`，调 `process_command()`，返回 pbuf 就用它作应答、原包释放；返回 NULL 就把原包 echo 回去。
- `ES_RECEIVED`（后续包）：当前没有待发数据就同样走命令分派；已有待发数据就用 `pbuf_chain()` 挂到链尾排队。
- `ES_CLOSING`：`tcp_recved` 后直接丢弃。

**`tcp_echoserver_process_command()`** `Core/Src/tcp_echoserver.c:1571`

优先级明确：长度非 0 时先按二进制帧解析，命令码 ≥ 0 就交给 `handle_binary_cmd`；不匹配再按 C 字符串交给 `handle_text_cmd`；两者都不认返回 NULL，调用者把原始数据 echo 回去。这样同一个端口既能收发二进制协议，也能用串口终端敲 `adc`、`trig`。

**`tcp_echoserver_parse_binary_frame()`** `Core/Src/tcp_echoserver.c:204`

四道校验：长度必须正好 8、首字节 `0x02`、末两字节是 `0xDD 0xAA`（或 `CR LF`）、通过后返回 `data[2]` 作为命令码。长度严格相等而不是"至少"，避免粘包时把数据帧误判成命令帧。

**`tcp_echoserver_handle_binary_cmd()`** `Core/Src/tcp_echoserver.c:257`

按命令码 switch，每条分支自己构造应答 pbuf：

- `0x05` 启流：置 `es->streaming = 1` 和全局 `tcp_echoserver_stream_es = es`；关中断把三路 `ch_wr/ch_rd` 清零（否则 ISR 可能正写到一半）；重置 `w2_point_cnt`、`w2_last_cnt/cyc`、包序号、各类丢帧计数、`stream_ch3_miss`；写 7 字节帧头 `02 01 25 41 42 43 44`（后 4 字节 "ABCD" 用于和旧 498 B 协议区分，上位机粘包重同步时可据此判版本）；最后 `stream_enabled = 1`。
- `0x06` 停流：`es->streaming = 0`、`stream_enabled = 0`、`stream_es = NULL`。**不碰采集管道**，因为 `trig`、`adc` 等命令还依赖它。
- `0x07` 版本：拼文本版本串返回，含 `Output: NNbit` 行，上位机据此切换 LSB→mV 换算。
- `0x08` 健康：26 字节定长应答，含温湿度状态与三路"当前值"（取 `AD7767_GetCh(c)->block` 经 `ApplyStreamBits` 后的高 16 位，不碰 SPI，所以不用暂停采集）。
- `0x09/0x0A/0x0B` IP 表：列列表、选条目、恢复默认。切 IP 不立刻做，而是记进 `pending_ip_switch`，等应答 ACK 发完再执行。
- `0x0C` 进 Bootloader、`0x1A` W2 统计（153 字节，每通道 11 个 uint32，`P3=0x01` 表示清零后返回）。

**`tcp_echoserver_handle_text_cmd()`** `Core/Src/tcp_echoserver.c:730`

一长串 `strcmp` 链：`help`、`status`、`ver`、`hdc`、`hall`、`spiprobe`、`reinit`、`uptime`、`drop`、`adc`、`dwt`、`trig`、`sync`、`syncend`。返回值同样是 pbuf。`adc` 和 `sync` 会先 `w2_pipeline_pause()` 摘掉三路 EXTI，做完再 `resume()`；`spiprobe`（裸读状态寄存器、不看 DRDY）和 `reinit`（重打 SYNC）属于现场救急，不暂停管道，所以正流过数据时执行会扰动采集，只在停流状态下使用。

**`tcp_echoserver_send()`** `Core/Src/tcp_echoserver.c:2144`

把 `es->p` 这条 pbuf 链尽量写进发送队列：循环条件同时要求"还有数据"和"队首 pbuf 长度 ≤ `tcp_sndbuf`"；`tcp_write(..., 1)`（1 即 `TCP_WRITE_FLAG_COPY`）成功后取 `plen`、`es->p` 前移、对下一个 pbuf `pbuf_ref`、`pbuf_free` 直到真正释放、`tcp_recved(plen)` 通知协议栈已消费。遇到 `ERR_MEM` 就把 `es->p` 还原，等 `sent` 或 `poll` 回调再来。

**`tcp_echoserver_sent()`** `Core/Src/tcp_echoserver.c:2097`

协议栈告知"已发出若干字节"，在这里把 `retries` 清零；还有待发数据就继续 `send()`；发完了就处理 `pending_ip_switch`——先写 Flash、再 `netif_set_ipaddr` 切网卡、最后关闭这条以旧 IP 建立的连接。顺序不能反，切 IP 后旧 pcb 已经无效。

**`tcp_echoserver_poll()`** `Core/Src/tcp_echoserver.c:2060`

每 500 ms 的兜底：有待发数据就重发；处于 `ES_CLOSING` 且已发完就真正关闭；`arg` 为空说明连接态已丢，直接 `tcp_abort`。

**`tcp_echoserver_error()`** `Core/Src/tcp_echoserver.c:2038`

出错时 pcb 已由协议栈释放，这里只能清 `stream_es` 引用并 `mem_free(es)`。不能调 `tcp_close`。

**`tcp_echoserver_connection_close()`** `Core/Src/tcp_echoserver.c:2189`

正常关闭路径：把所有回调置 NULL（`tcp_arg`/`sent`/`recv`/`err`/`poll`），清 `stream_es`，`mem_free(es)`，最后 `tcp_close(pcb)`。先解挂回调再关，避免关闭过程中协议栈又回调进已释放的 `es`。

**`w2_pipeline_pause()` / `w2_pipeline_resume()`** `Core/Src/tcp_echoserver.c:243 / 250`

暂停/恢复三路 DRDY 中断，用 `__disable_irq()` 包住 `AD7767_DrdyIrqSetEnable()`。关中断是必须的：只关 NVIC 停不住已经在执行的 ISR，可能正好切在读 SPI 的中途。

**`AD7767_DrdyIrqSetEnable(enable)`** `AD7767/ad7767.c:769`

开的时候先写 `EXTI->PR` 丢弃关闭期间积压的沿、清 NVIC pending，否则一开门就补一次假触发，某一块的 `blk_dur` 会突然异常。`AD7767_POWERED_CH_MASK != 0` 时通过 `EXTI->IMR` 只保留被唤醒通道的 line——三条线共用一个向量，只能靠 IMR 逐线屏蔽，不能关 NVIC。关的时候直接 `HAL_NVIC_DisableIRQ(EXTI15_10_IRQn)`。

### 2.5 协议栈与网卡

**`MX_LWIP_Init()`** `LWIP/App/lwip.c:60`

顺序有讲究：先 `net_config_init()` 从 Flash 读 IP 表并取第 0 项，再 `lwip_init()`，然后 `netif_add(&gnetif, ..., ethernetif_init, ethernet_input)`、`netif_set_default`、`netif_set_up`、`netif_set_link_callback`。IP 必须在 `netif_add` 之前定下来，否则要额外走一次 `netif_set_ipaddr` 并处理已建立的连接。

**`MX_LWIP_Process()`** `LWIP/App/lwip.c:159`

裸机 lwIP 的轮询入口：`ethernetif_input()` 抽干接收队列、`sys_check_timeouts()` 驱动 TCP 定时器（重传、延迟 ACK、FIN 等待）、`Ethernet_Link_Periodic_Handle()` 检查链路状态。主循环每轮都调，所以 lwIP 的"时间推进"实际由主循环频率决定。

**`ethernetif_input(netif)`** `LWIP/Target/ethernetif.c:330`

`do { p = low_level_input(); if (p) netif->input(p, netif); } while (p != NULL)`。用 do-while 一次抽干所有待处理帧；`netif->input` 是 `ethernet_input`，返回非 OK 说明协议栈不认这帧，就地 `pbuf_free`。

**`low_level_input(netif)`** `LWIP/Target/ethernetif.c:309`

只在 `RxAllocStatus == RX_ALLOC_OK` 时调 `HAL_ETH_ReadData(&heth, &p)`。这个标志由 `HAL_ETH_RxAllocateCallback` 维护——pbuf 池耗尽的帧直接丢弃，不再尝试。

**`low_level_output(netif, p)`** `LWIP/Target/ethernetif.c:262`

把 pbuf 链转成 `ETH_BufferTypeDef` 数组（上限 `ETH_TX_DESC_CNT`），逐段填 `buffer/len` 并用 `next` 串起来，`TxConfig.Length = p->tot_len`、`TxConfig.pData = p`（DMA 回绕时把这个指针原样还给 `HAL_ETH_TxFreeCallback`），最后 `HAL_ETH_Transmit(&heth, &TxConfig, ETH_DMA_TRANSMIT_TIMEOUT)`。整个调用是同步阻塞的，超时就返回，不会重试。

**`HAL_ETH_RxAllocateCallback()`** `LWIP/Target/ethernetif.c:733`

从 `RX_POOL` 分配一个 `pbuf_custom`，`custom_free_function` 指向 `pbuf_free_custom`，用 `pbuf_alloced_custom(PBUF_RAW, 0, PBUF_REF, ...)` 让 lwIP 认这个外部缓冲；失败则置 `RxAllocStatus = RX_ALLOC_ERROR` 并返回 NULL。这样接收路径零拷贝，DMA 直接写进 pbuf 的 payload。

**`HAL_ETH_RxLinkCallback()`** `LWIP/Target/ethernetif.c:755`

由 buff 地址反推出 pbuf 结构体（`buff - offsetof(RxBuff_t, buff)`），设置 `len`，把多段缓冲串成链，并重算整条链上每个 pbuf 的 `tot_len`。这是零拷贝接收能正确分段的前提。

**`HAL_ETH_TxFreeCallback(buff)`** `LWIP/Target/ethernetif.c:792`

发送完成回调，`pbuf_free((struct pbuf *)buff)`。因为 `low_level_output` 把 `pData` 设成了 pbuf 指针，DMA 归还时能直接减引用计数。

**`net_config_poll()` / `net_config_apply_to_netif()`** `Core/Src/net_config.c:209 / 276`

`net_config_poll` 每 1 s 才真正检查一次（`HAL_GetTick` 节流），配置窗口过期且 `active_idx` 不是默认项时才调 `apply_to_netif`，把 IP 代价摊到 1 s 粒度、不干扰 80 ms 的发送节奏。`apply_to_netif` 取当前 active 条目的 IP/掩码，确认 `netif_is_up` 后调 `netif_set_ipaddr`/`netif_set_netmask`。

## 3. 三个设计要点

第一，上下文之间只有内存，没有调用。ISR 写 `ch_fifo` 和 `ch_wr`，主循环读 `ch_fifo` 和 `ch_rd`，两侧都不改对方的变量，所以不需要互斥锁，只需在推进 `ch_rd` 时短暂关中断。

第二，帧的完整性靠"分工"而不是"加锁"。帧头、帧尾、校验和只在主循环写，ISR 只写 720 B 数据区，结构上不可能发出半新半旧的帧。

第三，所有"失败"都有可观测计数：`err_ready`/`late`/`err_timeout`/`blk_drop`/`err_outlier` 在 0x1A 统计帧里，`stream_drop_cnt`/`stream_ch3_miss`/`stream_stalled` 在固件内部并可通过 0x1A 与帧序号间接观察。宁可丢数据也不造假数据是整条链路的默认取舍：空块不投、读跨窗口作废、CH3 缺数据填 0、`tcp_write` 失败不动读指针。

## 4. 帧格式（738 B，12.5 fps，约 9.2 KB/s）

| 偏移 | 长度 | 内容 |
| --- | --- | --- |
| 0..6 | 7 | `02 01 25 41 42 43 44` |
| 7..726 | 720 | CH1 240 B + CH2 240 B + CH3 240 B，每点 int24 大端 |
| 727..728 | 2 | 温度 int16 大端，0.01 °C |
| 729..730 | 2 | 湿度 uint16 大端，0.01 %RH |
| 731..732 | 2 | 包序号 |
| 733 | 1 | 8 位累加和（覆盖 0..732） |
| 734..737 | 4 | `AD DA DD AA` |

## 5. Mermaid 源码（可自行渲染）

```mermaid
flowchart TD
  A[DRDY 下降沿] --> B[EXTI15_10_IRQHandler]
  B --> C[HAL_GPIO_EXTI_Callback]
  C --> D[AD7767_OnDrdyPin]
  D --> E[handle_trigger 取 DWT 时刻]
  E --> F[AD7767_ReadRaw24Isr]
  F --> G[AD7767_Sign24 累加]
  G --> H{trig_cnt == 32}
  H -- 否 --> A
  H -- 是 --> I[close_block x3]
  I --> J[w2_block_sink 写 ch_fifo]
  J -.-> K[tcp_echoserver_spi_stream_poll]
  K --> L{三路各 80 点}
  L -- 否 --> K
  L -- 是 --> M{tcp_sndbuf >= 738}
  M -- 否 --> K
  M -- 是 --> N[铺数据区与帧尾]
  N --> O[tcp_write COPY]
  O --> P[ch_rd += 80]
  P --> Q[tcp_output]
  Q --> R[low_level_output]
  R --> S[HAL_ETH_Transmit]
```

```mermaid
flowchart TD
  A[PC 连接 1030] --> B[accept 分配 es]
  B --> C[recv 收到 pbuf]
  C --> D[process_command]
  D --> E{8 字节二进制帧}
  E -- 是 --> F[parse_binary_frame]
  F --> G[handle_binary_cmd]
  G -- 0x05 --> H[stream_enabled=1 清队列写帧头]
  G -- 0x06 --> I[stream_enabled=0 采集不停]
  E -- 否 --> J[handle_text_cmd]
  C -- 对端关闭/出错 --> K[connection_close 清 stream_es]
  H --> L[send -> tcp_write]
  I --> L
  J --> L
```

生成这两张图的脚本是同目录下的 `plot_firmware_dataflow.py`，改布局后重跑即可覆盖 PNG。
