# DP83848 单板首次烧写流程（出厂烧录）

> 适用范围：全新/空片单板首次烧写，或救砖后重新烧录。
> 配套工具：`scripts/factory_flash.py`（本流程的自动化版，推荐直接用它）；
> 本文档同时给出等价的手动命令，便于理解每一步做了什么。

---

## 1. 为什么首次烧写不能只烧 bootloader + app？

Bootloader 跳转 App 前会检查两个东西（都在 **sector 10 末尾**）：

| 地址 | 内容 | 说明 |
|---|---|---|
| `0x080DFFF8` | boot_request | `0x55AA55AA`=进 IAP；`0xFFFFFFFF`=正常启动 |
| `0x080DFFFC` | boot_slot（active 槽字） | 高 16 位须为 `0x55AA`，低字节 0=Slot A / 1=Slot B |
| `0x080DFFD0` | Slot A meta（16B） | magic `0x49415053` + 长度 + CRC32 + 状态 |
| `0x080DFFE0` | Slot B meta（16B） | 同上 |

**直接用 STM32CubeProgrammer 烧 app.bin 只写了 `0x08020000` 起的镜像，从不写上述标志**，
因此上电后 `iap_slot_get_active()` 读到 `0xFFFFFFFF` → 返回 `SLOT_ID_NONE` →
Bootloader 打印 `NO APP` 死循环（你遇到的现象）。

全工程只有两条路径会写入 meta + active 槽字：

1. **在线升级通道**：`tftp_server.c` 上传完成后 `iap_slot_mark_new()` + `iap_slot_commit()`
   （commit 内部擦除整个 sector 10 重建标志，顺带把 boot_request 清回 NORMAL）；
2. **Bootloader 自修复**：`iap_slot_init()` 发现 active 无效但某槽 meta 有效时，会自动提交该槽——
   前提是 meta 本身已被写对。

所以首次烧写必须二选一：**走一次在线升级（方法二）**，或**把 meta 一起烧进去（方法一）**。

---

## 2. 所需烧写文件

| 文件 | 链接地址 | 作用 | 构建命令 |
|---|---|---|---|
| `build/Debug/Bootloader/DP83848_BOOT.elf` | `0x08000000`（sector 0-4，128KB） | IAP Bootloader（TFTP + A/B 槽管理） | `cmake --build build/Debug --target DP83848_BOOT -j 8` |
| `build/Debug/app_a.bin` | `0x08020000`（Slot A，256KB） | 应用固件 v1.0.0（须链接 Slot A） | `cmake --build build/Debug -j 8`（生成 `app_a.bin`） |
| `flags.bin`（48B，脚本自动生成） | `0x080DFFD0` | 出厂标志区：Slot A meta + active 槽字 + boot_request，**单文件一次写入**（原因见 §3） | 无需构建，`factory_flash.py` 自动生成 |

> ⚠️ 首次烧写 **必须用链接到 Slot A（Reset_Handler ≈ 0x0802xxxx）的固件**。
> 当前 `app_a.bin` 即 Slot A 版；Slot B 版（`0x08060000`）是后续升级用的，首次不用。

---

## 3. 方法一：纯 SWD 直烧（推荐，离线可用）— 一键

```powershell
# 一键完成：全片擦除 → Bootloader → App(Slot A) → meta+active → 复位
python scripts/factory_flash.py

# 只想看会执行什么（不实际烧写）：
python scripts/factory_flash.py --dry-run

# 自定义文件 / 跳过全片擦除：
python scripts/factory_flash.py --boot build/Debug/Bootloader/DP83848_BOOT.elf --app build/Debug/app_a.bin
python scripts/factory_flash.py --no-erase      # 保留 net_config 已有 IP 配置
```

脚本自动完成（等价手动命令）：

```powershell
# 1. 全片擦除（清掉所有旧数据，含 net_config）
STM32_Programmer_CLI -c port=SWD -e all

# 2. 烧 Bootloader（sector 0-4）
STM32_Programmer_CLI -c port=SWD -w build/Debug/Bootloader/DP83848_BOOT.elf -v

# 3. 烧 App 到 Slot A
STM32_Programmer_CLI -c port=SWD -w build/Debug/app_a.bin 0x08020000 -v

# 4. 写出厂标志区（48B，脚本自动生成 flags.bin）— 必须单文件一次写入！
#    ★ 若分两次写 meta 和 boot_slot，第二次 -w 会先擦整个 sector 10，
#      把第一次写的 meta 擦掉 → 上电 NO APP（实测踩坑，v2 已修复）
STM32_Programmer_CLI -c port=SWD -w flags.bin 0x080DFFD0 -v

# 5.（可选）读回校验标志区，确认 48B 与期望一致
STM32_Programmer_CLI -c port=SWD -u 0x080DFFD0 48 flags_readback.bin   # 注意：参数顺序为 地址 大小 文件路径

# 6. 复位
STM32_Programmer_CLI -c port=SWD -rst
```

`flags.bin` 内容（小端，48 字节，烧于 `0x080DFFD0`，sector10 内）：

| 偏移 | 地址 | 字段 | 值 |
|---|---|---|---|
| 0 | `0x080DFFD0` | Slot A meta: magic | `0x49415053`（"IAPS"） |
| 4 | `0x080DFFD4` | img_len | app_a.bin 字节数 |
| 8 | `0x080DFFD8` | img_crc32 | app_a.bin 的 CRC32（与板内 `crc32_calc` 同算法，即 `binascii.crc32`） |
| 12 | `0x080DFFDC` | img_state / commit_state / reserved | `0x01`（VALID）/ `0x03`（DONE）/ `0x0000` |
| 16 | `0x080DFFE0` | Slot B meta | 保持擦除态 `0xFF`（空槽） |
| 32 | `0x080DFFF0` | 保留 | `0xFF` × 8 |
| 40 | `0x080DFFF8` | boot_request | `0xFFFFFFFF`（NORMAL，正常启动，不进 IAP） |
| 44 | `0x080DFFFC` | boot_slot（active 槽字） | `0x55AA0000` = Slot A（低字节 0；Slot B 版为 `0x55AA0001`） |

> ⚠️ **为什么不能拆成两次写？** STM32CubeProgrammer 的 `-w` 按**整个扇区**擦除：
> 先写 meta（`0x080DFFD0`）再写 boot_slot（`0x080DFFFC`），第二次写会先擦掉整个 sector 10，
> 把刚写好的 meta 一起擦掉 → 上电就是 `NO APP`。
> 本工具 v1 因此实测失败，v2 已改为 48B 单文件原子写入，并在烧写后自动读回校验 48B 内容。

> 注意：烧第 4 步会**擦除整个 sector 10**（含 boot_request），属预期行为；
> 擦除后 boot_request 回到 `0xFFFFFFFF` = 正常启动，不会误进 IAP。

---

## 4. 方法二：SWD 引导 + 首次 TFTP 在线升级

适合想验证"量产升级链路"的场景。meta 由板内 TFTP 通道校验 CRC 后写入，不依赖外部算 CRC。

```powershell
# 1. 引导：全片擦除 → Bootloader → 写 boot_request=UPGRADE → 复位进 IAP
python scripts/factory_flash.py --method tftp

# 2. 上电后板子停在 IAP（串口 BOOT IAP，TFTP 监听 172.16.1.69:69），执行：
python scripts/onekey_upgrade.py --firmware build/Debug/app_a.bin --slot A --ip 172.16.1.69
```

流程细节：首次 `active=NONE` → `iap_slot_get_spare()` 返回 **Slot A** →
TFTP 写入 Slot A → CRC 通过 → `iap_slot_commit` 写 meta + active →
复位后 `boot_request` 已被 sector 10 擦除重置为 NORMAL → 跳转 App。

---

## 5. 烧写后验证

| 检查项 | 预期结果 |
|---|---|
| 串口 USART1（115200-8-N-1） | `BOOT` → `BOOT OK`（App 已跑）；**不应出现 `NO APP`** |
| 诊断灯 PE7 | Bootloader 翻转一次，App 启动后再翻转一次 |
| TCP 1030（telnet 172.16.1.69 1030） | `ver` 返回含 `Active slot: A` 和版本 v1.0.0 |
| 再次上电 | 每次都应直接跳 App，不再停在 Bootloader |

---

## 6. 常见问题

| 现象 | 原因 / 处理 |
|---|---|
| 循环打印 `NO APP` | meta/active 未写入或 CRC 不对。重跑 `factory_flash.py`（方法一，v2 单文件原子写入 + 读回校验，已修复"分两次写被扇区擦除互相覆盖"的问题） |
| 串口停在 `BOOT IAP` | boot_request 残留 `0x55AA55AA`（上次升级未完成）。重新上传固件，或擦 sector 10 使 `0x080DFFF8` 恢复 `0xFFFFFFFF` |
| 烧完 `NO APP` 但 `0x080DFFFC` 已写对 | 检查 Slot A meta 的 CRC32 是否与板内算法一致（用 Python `binascii.crc32` 计算） |
| 误烧了链接 `0x08000000` 的旧固件 | Bootloader 被覆盖。SWD 全片擦除后按本文档重烧 |
| App 能跳但网络不通 | net_config（sector 11）被全片擦除，需重新配置 IP（`net_config` 启动后 30 秒窗口 / `scripts/net_ip_config.py`） |

---

## 7. 之后的日常升级（不再是首次）

首次烧写完成后，后续升级走 App 内触发，无需再开盖连 SWD：

1. 运行 `python scripts/onekey_upgrade.py --firmware app_b.bin --slot B --ip 172.16.1.69`
   （此时 active=A → spare=B，需用链接到 `0x08060000` 的 Slot B 版固件）；
2. 工具自动发 `ENTER_BOOTLOADER(0x0C)` → 复位进 IAP → TFTP 上传 → 校验/提交 → 复位跳新槽。

> 升级工具详见 `scripts/onekey_upgrade.py` 与 `HTTP升级记录/OTA软件使用说明书.md`。
