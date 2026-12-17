# 在线升级包（2026-12-09）

## 1. 用途与包内容

供 `scripts/onekey_upgrade.py` / `scripts/onekey_upgrade_gui.py` 通过 TCP 1030 + UDP TFTP 69 在线升级使用。包内两个镜像来自同一份源码，仅链接槽地址和自报版本宏不同；**必须按当前活动槽的反面选用**，不能混用旧归档镜像。

| 文件 | 字节 | CRC32 | 链接槽 | Reset_Handler | 自报版本 |
|---|---|---|---|---|---|
| `bin/app_a.bin` | 121244 | `C5BA9E05` | Slot A `0x08020000`（256KB） | `0x080324CD` | `v1.0.0` |
| `bin/app_b.bin` | 121244 | `45807B04` | Slot B `0x08060000`（384KB） | `0x080724CD` | `v2.0.0` |

两个 bin 都是**裸固件**，CRC trailer 由 `onekey_upgrade.py` 在上传时自动追加，不要手工改文件。

## 2. 来源与一致性

- 源码：`DP83848` 工作区，git HEAD `c755004`（2026-10-30），含未提交的 Hall / 时钟同源 / 采集相关改动。
- 构建时间：2026-12-03 19:17；本次复核执行 `cmake --build build/Debug -j 8` 返回 `ninja: no work to do.`，产物与源码一致。
- 关键宏：`AD7767_STREAM_BITS=19`（`AD7767/ad7767.h:75-78`），升级后 `ver` 应显示 `Output: 19bit (24bit >> 5)`。
- 与 `releases/2026-10-22_baseline_v2.0.0` 的 101640 B 镜像**不是同一版本**，本包含 Hall / HDC1010 等新增内容，禁止交叉比对 CRC。
- 同一源码换目录重编会因 `__FILE__` 路径差异产生字节数偏差，属预期；核对时只认上表 CRC。

## 3. 升级前置条件

1. 单板已运行支持 `CMD_ENTER_BOOTLOADER (0x0C)` 与 A/B 双槽的 App，TCP `172.16.1.69:1030` 可连。若仍是旧 sector-3 布局的 Bootloader，先按 `scripts/FACTORY_FLASH.md` 用 SWD 重烧当前 Bootloader 与 Slot A 镜像。
2. PC 有线网卡配置为 `172.16.1.x/24` 静态地址、**不设默认网关**，物理链路已建立；UDP 69 与 TCP 1030 未被防火墙拦截。
3. 现场先在 1 台板上演练：`IAP升级日记/TFTP在线升级验证步骤规划_2026-08-10.md:236-246` 的验收清单尚未勾选，`烧写与网络联调记录_2026-10-12.md:217` 的在线升级回归仍是 TODO。

## 4. 操作流程

1. 读活动槽：`0x07` 二进制帧或文本 `ver`，记录 `Active slot: A|B`。
2. 选镜像：active 为 A → 用 `bin/app_b.bin`；active 为 B → 用 `bin/app_a.bin`。工具会再次用 `detect_slot()` 校验固件链接槽必须等于 spare 槽。
3. 本地校验包完整性（见第 6 节命令），CRC 与上表一致再继续。
4. 执行一键升级（见第 6 节命令）。工具内部依次完成：`detect_slot` → `read_active_slot` → 发 `0x0C` → App 写 `BOOT_REQUEST_UPGRADE (0x55AA55AA)` 到 `0x080DFFF8` 并复位 → Bootloader 进入 IAP，LwIP 在 UDP 69 收 TFTP WRQ → 512 B 分块上传"固件 + 4 B CRC32" → 板内校验并将新镜像写入 spare 槽 → `iap_slot_mark_new` + `iap_slot_commit` → 自动复位跳转新槽。上位机不需要单独发重启命令。
5. 等待约 10~20 s，重新连 TCP 1030 执行 `ver` / `0x07`：确认 `Active slot` 已翻转、版本为 `v2.0.0`（刷 B）或 `v1.0.0`（刷 A）、`Output: 19bit (24bit >> 5)`。
6. 再发 `0x05` 启流，确认 738 B 帧、12.5 fps、包号连续；采集数据正常后才算升级完成。

## 5. 失败处理与回滚

- CRC 校验不通过时板内**不 commit**，复位后仍运行旧槽固件，这是自动回滚。
- TFTP 中途断开时 Bootloader **没有超时退出机制**，设备会永久停在 `BOOT IAP`；重新执行一键升级（此时 App 不在线，需显式加 `--slot A` 或 `--slot B` 指定 spare 槽）或用 SWD 恢复。
- 新固件启动异常时走 SWD 恢复：`python scripts/factory_flash.py --no-erase --app <本机已验证 bin> --boot build/Debug/Bootloader/DP83848_BOOT.elf`。注意 2026-10-22 曾出现 `--no-erase` 后 Bootloader 不跳转的情况，必要时改全片擦除重烧（代价是 IP 表回默认 `172.16.1.69`）。

## 6. 命令速查（在 `DP83848` 目录下执行）

```powershell
# 校验镜像（把 filename 换成实际文件）
python -c "import binascii,sys;d=open(sys.argv[1],'rb').read();print(len(d),'%08X'%(binascii.crc32(d)&0xffffffff))" releases\2026-12-09_online_ota\bin\app_b.bin

# 当前 active=Slot A → 升级到 Slot B
python scripts\onekey_upgrade.py --firmware releases\2026-12-09_online_ota\bin\app_b.bin --ip 172.16.1.69 --slot auto

# 当前 active=Slot B → 升级到 Slot A
python scripts\onekey_upgrade.py --firmware releases\2026-12-09_online_ota\bin\app_a.bin --ip 172.16.1.69 --slot auto

# 板子已停在 BOOT IAP（App 不在线）时，显式指定 spare 槽
python scripts\onekey_upgrade.py --firmware releases\2026-12-09_online_ota\bin\app_b.bin --ip 172.16.1.69 --slot B

# 升级后确认
# TCP 1030 发送文本 "ver"，或运行图形工具读版本按钮
python scripts\onekey_upgrade_gui.py
```
