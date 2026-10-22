# 基线归档：时钟同源改造前（2026-10-22）

> **用途**：验证"三路 AD7767 共用 CH3 时钟"之前，把当前可用版本冻结。
> 需要回到这一版时，按 §6 的任一方式操作即可。

## 1. 版本身份

| 项 | 值 |
|---|---|
| git tag | `v2.0.0-sync-baseline` |
| commit | `39803d2`（feat(baseline): 时钟同源改造前的最后可用版本） |
| 分支 | `feat/clock-sync-diag`（从该 tag 拉出，用于本次验证开发） |
| 基线工作区 | `AD7767_three_probe_high_precision/baseline_v2.0.0-sync/`（git worktree，detached HEAD） |
| 归档日期 | 2026-10-22 |
| 远端状态 | **未 push**，origin/main 仍停在 `eda483f`（2026-10-14） |

## 2. 固件自报版本（`0x07` 命令的实际返回）

```
1.0.0   （app_a 构建：FW_VERSION_MAJOR=1 / MINOR=0 / PATCH=0）
```

> 注意：不要把 CMakeLists 里的 `Slot A v1.0.0`、`app_b v2.0.0`、`app_c v3.0.0` 当成"当前版本号"——
> 那三个后缀是给三个槽位镜像区分用的，烧的是哪个 bin 就报哪个号。
> 本归档主用 `app_a.bin` → 报 **1.0.0**。

## 3. 关键编译期宏（决定数据口径，改一个数就变）

| 宏 | 值 | 含义 |
|---|---|---|
| `AD7767_CH1_USE_EXTI` | **1** | 三路全由各自 DRDY 的 EXTI 下降沿触发；TIM6 退场（仅保留回退路径） |
| `AD7767_STREAM_BITS` | **19** | 出口右移 5 位，与旧单探头系统 CSV 同刻度（不是 24bit） |
| `AD7767_STREAM_SHIFT` | 5 | 由上一项推导 |
| `AD7767_BLK_TRIG` | 32 | 每 32 个触发事件 = 1 ms 块 |
| `AD7767_FRAME_PTS` | 80 | 每帧 80 点 |
| `AD7767_CYC_PER_US` | 168 | 168 MHz → 1 µs = 168 拍 |

引脚（代码定义）：CH1=`PG15`/EXTI15、CH2=`PH12`/EXTI12、CH3=`PE8`/EXTI8；SYNC/PD：PB7 / PD9 / PD1。

## 4. 产物与校验

| 文件 | 字节 | CRC32 |
|---|---|---|
| `bin/app_a.bin` | 101640 | `4280A529` |
| `bin/app_b.bin` | 101640 | `D531BA69` |
| `bin/app_c.bin` | 101640 | `83CC3B04` |
| `bin/DP83848_BOOT.elf` | 1688720 | `49B35436` |

体积：FLASH 约 100.9 KB（38.5%）、RAM 50.2 KB（38.3%）。

**为什么 boot 的 elf 也要归档**：`factory_flash.py` 默认从 `build/Debug/` 取 boot 与 app，
而 `build/` 被 `.gitignore` 排除、随时可能被清理。归档后烧写命令必须显式传 `--boot`。

## 5. 构建信息

```powershell
cd c:\Vscode_project\AD7767_three_probe_high_precision\DP83848
cmake --preset Debug
cmake --build --preset Debug -j 8
```

| 项 | 版本 |
|---|---|
| arm-none-eabi-gcc | 13.3.1 20240614（GNU Tools for STM32 13.3.rel1） |
| cmake | 3.28.1 |
| 生成器 | Ninja，`build/Debug` |
| 优化 | 全工程 `-O0 -g3`，**仅 `AD7767/ad7767.c` 单独 `-O2`** |

**重建差异（已实测，不是问题）**：同一份源码在 `baseline_v2.0.0-sync/` 目录重新编译，
得到 `101852 B / CRC 79C6DFBC`，比归档镜像多 **212 字节**（text 段差异）。
原因是二进制中嵌入了编译时的源文件路径（`__FILE__`），两个目录路径长度不同。
**功能等价**。核对版本时请以 §4 的 CRC 为准（那是实际验证过的镜像）。

## 6. 怎么烧回这一版

> ⚠️ **2026-10-22 实测的坑（务必先看）**
> 在本板上用 `--no-erase` 烧写后，出现过 **flags 全部正确但 bootloader 不跳转 app** 的情况：
> `SCB->VTOR` 仍为 `0`、`uwTick` 恒 `0`、`ETH MACCR` 为 `0`、ping 100% 丢包，且 **SWD 复位无法恢复**。
> 改用**不带 `--no-erase` 的全片擦除**重烧后立即正常（`VTOR=0x08020000`、ping 0% 丢包）。
> 代价：会清掉 IP 配置表，回到默认 `172.16.1.69`。
> 所以：**烧完不通就先做一次全片擦除烧写，再怀疑固件。**

**方式 A（推荐，最简单）——直接烧归档镜像**

```powershell
cd c:\Vscode_project\AD7767_three_probe_high_precision\DP83848
python scripts\factory_flash.py --no-erase `
  --app  releases\2026-10-22_baseline_v2.0.0\bin\app_a.bin `
  --boot releases\2026-10-22_baseline_v2.0.0\bin\DP83848_BOOT.elf
```

`--no-erase` 会保留已配置的 IP（net_config）。若要恢复出厂网络配置，去掉它。

**方式 B——从 worktree 重新编译后烧**

```powershell
cd c:\Vscode_project\AD7767_three_probe_high_precision\baseline_v2.0.0-sync
cmake --preset Debug; cmake --build --preset Debug -j 8
python ..\DP83848\scripts\factory_flash.py --no-erase `
  --app build\Debug\app_a.bin --boot build\Debug\Bootloader\DP83848_BOOT.elf
```

**方式 C——切回 tag**

```powershell
cd DP83848
git switch --detach v2.0.0-sync-baseline
cmake --build build/Debug -j 8
# 烧完再切回开发分支
git switch feat/clock-sync-diag
```

> 方式 C 会改变主目录工作区文件，且 build 缓存需要重建；日常回退建议用 A 或 B。

## 7. 当前硬件状态（换人接手必读）

| 项 | 状态 |
|---|---|
| 三路时钟 | **已改为 CH3 的外部时钟单源驱动三路**（本次待验证的改动） |
| CH2 DRDY | `PH12` 正常，可作时间基准 |
| CH1 DRDY | `PG15` → EXTI15 |
| CH3 DRDY | 硬件仍在 **`PA15`**；`PE8` 未飞线（LED 未拆）→ 与 PG15 争 EXTI15 |
| 后果 | `EXTI->EXTICR` 只能把 line15 映射到 GPIOG，PA15 的边沿进不了中断 |
| 因此 | **当前固件 CH3 不出点，属预期而非故障**。若用旧固件（TIM6 方案）则 CH3 走 PA15 仍可工作 |

## 8. 已知现象与判据

- `adc` 命令：三路应读到有效 24bit 原码；CH3 无点时先确认是否如上所述。
- `trig`：CH2 应 ≈31999/s、ok=100%；CH1 视触发方式；CH3 为 0 属预期。
- `0x05` 启流：738 B 帧、12.5 fps、CRC@733、包号连续。
- 上电三片处于 PowerDown，**必须先执行一次 `adc`**（内部 `AD7767_InitAll()`）才有 DRDY。
- 同一个 DRDY 窗口只能读一次，第二次必返回 `0x000000`。

## 9. 恢复清单（按顺序核对）

1. `git tag -l` 能看到 `v2.0.0-sync-baseline`
2. `git worktree list` 能看到 `baseline_v2.0.0-sync`
3. `releases/2026-10-22_baseline_v2.0.0/bin/` 四个文件齐全，CRC 与 §4 一致
4. 烧写后 `0x07` 返回 `1.0.0`、`Active slot: A`
5. `0x05` 启流能看到 738 B 帧、CRC 全过

五项齐 = 已完全恢复到 2026-10-22 的状态。
