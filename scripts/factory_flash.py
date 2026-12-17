#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
factory_flash.py — DP83848 单板首次烧写（出厂烧录）工具

用途
----
把"全新/空片"单板一次烧成可自启动状态：
  Bootloader + App(Slot A) + Slot A meta + Active 槽字
（首次直烧不写 slot meta 是"NO APP 死循环"的根因，本工具自动补上。）

两种方法
--------
1. --method direct（默认，纯 SWD 直烧，离线可用）
   全片擦除 → 烧 Bootloader → 烧 App 到 Slot A → 烧 48B 出厂标志区
   （0x080DFFD0..0x080DFFFF，含 meta + active 槽字，单文件原子写入）
   → 读回校验 → 复位。上电即跳 App，无需网络。

2. --method tftp（SWD 引导 + 首次 TFTP 升级，走板内在线升级通道）
   全片擦除 → 烧 Bootloader → 写 boot_request=UPGRADE（0x080DFFF8）
   → 复位进 IAP → 再执行 onekey_upgrade.py 上传固件。
   meta 由板内 tftp_server 校验 CRC 后自动写入（最接近量产升级路径）。

用法
----
    python scripts/factory_flash.py                       # direct 直烧（默认路径）
    python scripts/factory_flash.py --method tftp         # 引导进 TFTP 升级
    python scripts/factory_flash.py --dry-run             # 只打印将要执行的命令
    python scripts/factory_flash.py --boot xxx.elf --app xxx.bin   # 自定义文件

说明
----
- 默认文件路径相对本工程根目录解析：
    Bootloader: build/Debug/Bootloader/DP83848_BOOT.elf
    App       : build/Debug/app_a.bin   （必须链接到 Slot A 0x08020000）
- direct 模式自动计算 App 的 CRC32（与板内 crc32_calc 同算法，
  即 binascii.crc32/zlib.crc32），生成 48 字节 flags.bin 一次烧到 0x080DFFD0。

  ★ 为什么必须单文件一次写入（踩坑记录）：
  STM32CubeProgrammer 的 -w 按"整个扇区"擦除。若分两次写
  （先 meta @0x080DFFD0，再 boot_slot @0x080DFFFC），第二次写会先擦掉
  整个 sector 10，把第一次写的 meta 一起擦掉 → 上电 NO APP。
  48B 单文件只触发一次扇区擦除，标志一次到位，且 -v 校验覆盖全部字节。

  flags.bin 布局（48B，小端，烧于 0x080DFFD0，sector10 内）：
    [0:16]  Slot A meta   0x080DFFD0  magic=0x49415053 "IAPS"
                                    img_len=App 字节数
                                    img_crc32=App 的 CRC32
                                    img_state=0x01 (VALID)
                                    commit_state=0x03 (DONE)
                                    reserved=0x0000
    [16:32] Slot B meta   0x080DFFE0  保持擦除态 0xFF（空槽）
    [32:40] 保留          0x080DFFF0  0xFF
    [40:44] boot_request  0x080DFFF8  0xFFFFFFFF = NORMAL（正常启动，不进 IAP）
    [44:48] boot_slot     0x080DFFFC  0x55AA0000 = active Slot A
- 全片擦除会同时清掉 net_config（sector 11）的 IP 配置表，首次烧录无影响；
  若板子已有 IP 配置请加 --no-erase。
"""

import argparse
import binascii
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

# ---------------- 地址常量（与 Bootloader/flash_if.h、Core/Inc/boot_request.h、Bootloader/iap_slot.h 一致） ----------------
# 新布局（2026-08-17 改造）：Boot=sector0-4（128KB，0x08000000-0x0801FFFF）
#                          Slot A=sector5-6（0x08020000）、Slot B=sector7-9
#                          flag 区=sector10（0x080C0000-0x080E0000）
#                          net_config=sector11（0x080E0000，禁擦）
SLOT_A_START_ADDR       = 0x08020000
SLOT_A_END_ADDR         = 0x08060000
SLOT_A_SIZE_MAX         = SLOT_A_END_ADDR - SLOT_A_START_ADDR   # 256KB
BOOTLOADER_MAX_SIZE     = 128 * 1024                             # sector 0-4

FLAGS_BASE_ADDR         = 0x080DFFD0    # 标志区起始（Slot A meta，sector10 内）
SLOT_A_META_ADDR        = 0x080DFFD0
BOOT_REQUEST_ADDR       = 0x080DFFF8
BOOT_SLOT_ADDR          = 0x080DFFFC
FLAGS_SIZE              = 48             # 0x080DFFD0 .. 0x080DFFFF，一个扇区擦除覆盖（sector10 本身即 flag 区，无害）

SLOT_META_MAGIC         = 0x49415053
SLOT_IMG_VALID          = 0x01
COMMIT_DONE             = 0x03
BOOT_SLOT_ENCODE_A      = 0x55AA0000
BOOT_REQUEST_NORMAL     = 0xFFFFFFFF
BOOT_REQUEST_UPGRADE    = 0x55AA55AA

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT  = SCRIPT_DIR.parent

DEFAULT_BOOT = REPO_ROOT / "build" / "Debug" / "Bootloader" / "DP83848_BOOT.elf"
DEFAULT_APP  = REPO_ROOT / "build" / "Debug" / "app_a.bin"
DEFAULT_CLI  = "STM32_Programmer_CLI"


# ---------------- 工具函数 ----------------
def run_cli(cli: str, args: list, dry_run: bool) -> None:
    """执行一条 STM32_Programmer_CLI 命令；失败即退出。"""
    cmd = [cli, "-c", "port=SWD"] + args
    print(f"[CMD] {' '.join(cmd)}")
    if dry_run:
        return
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300,
                              encoding="utf-8", errors="replace")
    except FileNotFoundError:
        sys.exit(f"[FAIL] 找不到 {cli}，请安装 STM32CubeProgrammer 并加入 PATH，或用 --cli 指定路径")
    except subprocess.TimeoutExpired:
        sys.exit(f"[FAIL] 命令超时: {' '.join(cmd)}")
    if proc.returncode != 0:
        print(proc.stdout)
        print(proc.stderr)
        sys.exit(f"[FAIL] 命令失败 (exit={proc.returncode}): {' '.join(cmd)}")
    # 只回显关键行，避免刷屏
    for line in proc.stdout.splitlines():
        if any(k in line for k in ("Download", "Verification", "Run", "Error", "error", "Warning", "warning", "Address", "File")):
            print(f"       {line.strip()}")


def check_cli(cli: str) -> None:
    """确认 STM32_Programmer_CLI 可用。"""
    try:
        proc = subprocess.run([cli, "--version"], capture_output=True, text=True, timeout=30,
                              encoding="utf-8", errors="replace")
        if proc.returncode != 0 and "STM32_Programmer_CLI" not in (proc.stdout + proc.stderr):
            sys.exit(f"[FAIL] {cli} 执行异常（exit={proc.returncode}）")
    except FileNotFoundError:
        sys.exit(f"[FAIL] 找不到 {cli}，请安装 STM32CubeProgrammer 并加入 PATH，或用 --cli 指定路径")


def detect_slot(bin_path: Path):
    """从向量表 Reset_Handler 判断固件链接槽，返回 (slot 'A'|None, reset_addr)。"""
    fw = bin_path.read_bytes()
    if len(fw) < 8:
        return None, 0
    _sp, reset = struct.unpack("<II", fw[:8])
    if SLOT_A_START_ADDR <= reset < SLOT_A_END_ADDR:
        return "A", reset
    return None, reset


def build_flags(app_bin: bytes) -> tuple:
    """生成 48 字节出厂标志区（单文件原子写入 0x080DFFD0）。

    ★ 不能拆成 meta / boot_slot 两次写：第二次 -w 会先擦整个 sector 10，
    把第一次写的 meta 擦掉（实测 NO APP 的根因）。"""
    img_len = len(app_bin)
    img_crc = binascii.crc32(app_bin) & 0xFFFFFFFF

    flags = bytearray(FLAGS_SIZE)
    for i in range(FLAGS_SIZE):
        flags[i] = 0xFF                                   # 默认擦除态
    struct.pack_into("<IIII", flags, 0,                   # Slot A meta @ 0x080DFFD0
                     SLOT_META_MAGIC, img_len, img_crc,
                     (COMMIT_DONE << 8) | SLOT_IMG_VALID) # [12]=img_state, [13]=commit_state, [14:16]=reserved
    struct.pack_into("<I", flags, 40, BOOT_REQUEST_NORMAL)   # @ 0x080DFFF8 = NORMAL
    struct.pack_into("<I", flags, 44, BOOT_SLOT_ENCODE_A)    # @ 0x080DFFFC = active Slot A
    return bytes(flags), img_len, img_crc


# ---------------- 两种烧写流程 ----------------
def flash_direct(cli: str, boot: Path, app: Path, erase: bool, reset: bool, dry_run: bool) -> None:
    print("=" * 64)
    print("方法: direct — 纯 SWD 直烧（Bootloader + App + 出厂标志区 一次性就位）")
    print("=" * 64)

    # 1. 校验输入文件
    if not boot.is_file():
        sys.exit(f"[FAIL] Bootloader 文件不存在: {boot}\n       请先构建: cmake --build build/Debug --target DP83848_BOOT -j 8")
    if not app.is_file():
        sys.exit(f"[FAIL] App 文件不存在: {app}\n       请先构建: cmake --build build/Debug -j 8")

    # 2. 校验 App 链接槽（必须 Slot A，meta 写的就是 Slot A）
    slot, reset = detect_slot(app)
    if slot != "A":
        sys.exit(f"[FAIL] App Reset_Handler=0x{reset:08X} 不在 Slot A 范围 "
                 f"(0x{SLOT_A_START_ADDR:08X}-0x{SLOT_A_END_ADDR:08X})\n"
                 f"       首次烧写 meta 指向 Slot A，请使用链接到 0x08020000 的固件（默认 app_a.bin）")

    app_len = app.stat().st_size
    if app_len > SLOT_A_SIZE_MAX:
        sys.exit(f"[FAIL] App 大小 {app_len} B 超过 Slot A 容量 {SLOT_A_SIZE_MAX} B")

    # Bootloader 体积粗查（若旁边有 .bin 可比对）
    boot_bin = boot.with_suffix(".bin")
    if boot_bin.is_file() and boot_bin.stat().st_size > BOOTLOADER_MAX_SIZE:
        sys.exit(f"[FAIL] Bootloader 镜像 {boot_bin.stat().st_size} B 超过 128KB，会覆盖 Slot A 标志区（sector10）！")

    # 3. 生成 48B 出厂标志区
    flags, img_len, img_crc = build_flags(app.read_bytes())
    print(f"[*] App      : {app}  ({img_len} B)")
    print(f"[*] 链接槽   : Slot A (Reset_Handler=0x{reset:08X})")
    print(f"[*] CRC32    : 0x{img_crc:08X}")
    print(f"[*] 标志区   : 0x{FLAGS_BASE_ADDR:08X}..0x{FLAGS_BASE_ADDR + FLAGS_SIZE - 1:08X} "
          f"({FLAGS_SIZE}B, 单文件原子写, meta+active 一次到位)")
    print(f"[*] boot_slot: 0x{BOOT_SLOT_ADDR:08X} <- 0x{BOOT_SLOT_ENCODE_A:08X} (active=Slot A)")

    with tempfile.TemporaryDirectory(prefix="factory_flash_") as tmp:
        flags_path    = Path(tmp) / "flags.bin"
        readback_path = Path(tmp) / "flags_readback.bin"
        flags_path.write_bytes(flags)

        # 4. 执行烧写序列
        if erase:
            print("\n[1/4] 全片擦除 ...")
            run_cli(cli, ["-e", "all"], dry_run)
        else:
            print("\n[1/4] 跳过全片擦除（--no-erase）")

        print("[2/4] 烧写 Bootloader (sector 0-4) ...")
        run_cli(cli, ["-w", str(boot), "-v"], dry_run)

        print(f"[3/4] 烧写 App -> Slot A (0x{SLOT_A_START_ADDR:08X}) ...")
        run_cli(cli, ["-w", str(app), f"0x{SLOT_A_START_ADDR:08X}", "-v"], dry_run)

        print(f"[4/4] 烧写出厂标志区 ({FLAGS_SIZE}B) -> 0x{FLAGS_BASE_ADDR:08X} ...")
        run_cli(cli, ["-w", str(flags_path), f"0x{FLAGS_BASE_ADDR:08X}", "-v"], dry_run)

        # 5. 读回校验标志区（防"扇区擦除互相覆盖"类问题）
        if not dry_run:
            print("[*] 读回校验标志区 ...")
            # 注意：本版 CLI 的 -u/--upload 参数顺序为 <address> <size> <file_path>（文件在最后）
            run_cli(cli, ["-u", f"0x{FLAGS_BASE_ADDR:08X}", "0x30", str(readback_path)], dry_run)
            got = readback_path.read_bytes()
            if got != flags:
                sys.exit(f"[FAIL] 标志区读回不一致！\n"
                         f"       期望: {flags.hex()}\n"
                         f"       读回: {got.hex()}\n"
                         f"       请检查 SWD 连接后重试。")
            print("[OK] 标志区读回校验通过。")

        if reset:
            print("[+] 复位芯片 ...")
            run_cli(cli, ["-rst"], dry_run)

            # ---- 关键：确保内核真的开始执行 ----
            # 现象（2026-10-27 反复踩到）：烧完 flash 内容/flags/CRC 三方全对，但板子
            # ping 不通、SWD 读 VTOR=0，看起来像"bootloader 不跳转"。
            # 根因：本板 ST-Link 未接 nRST，CLI 的 -rst 只能做「软件复位」
            #      （连接时日志固定打印 "Reset mode : Software reset"，从未出现 Hardware reset）；
            #      而每次 `-c port=SWD` 连接都会把内核 halt 住，配合调试器默认的
            #      halt-after-reset，软复位后内核可能一直停在复位向量上不执行。
            # 处置：再补一条 -g，强制从 Bootloader 入口(0x08000000)起跑。它走的是
            #      正常启动路径（iap_slot 判据 -> HAL_Delay(500) -> jump_to_app），
            #      一旦通了同时也证明启动链完好。实测可稳定恢复。
            # 手工兜底命令同样是这一条。
            print("[+] 强制从 Bootloader 入口起跑 (-g 0x08000000) ...")
            run_cli(cli, ["-g", "0x08000000"], dry_run)

    print("\n" + "=" * 64)
    if dry_run:
        print("DRY-RUN 完成（未执行任何烧写）。去掉 --dry-run 实际烧录。")
    else:
        print("首次烧写完成！上电后应看到:")
        print("  串口 USART1: 'BOOT' -> 'BOOT OK'")
        print("  TCP 1030   : ver 命令返回 'Active slot: A'")
        print("  若串口循环打印 'NO APP'，说明标志区未生效，请重烧或检查 SWD 连接。")
        print("  若 ping 不通（flash/flags 已校验通过）: 内核可能被调试器停在复位向量，敲")
        print("      STM32_Programmer_CLI -c port=SWD -g 0x08000000")
    print("=" * 64)


def flash_tftp(cli: str, boot: Path, app: Path, erase: bool, reset: bool, dry_run: bool) -> None:
    print("=" * 64)
    print("方法: tftp — SWD 引导 + 首次 TFTP 在线升级（meta 由板内写入）")
    print("=" * 64)

    if not boot.is_file():
        sys.exit(f"[FAIL] Bootloader 文件不存在: {boot}")
    if not app.is_file():
        sys.exit(f"[FAIL] App 文件不存在: {app}")

    slot, reset_addr = detect_slot(app)
    if slot != "A":
        sys.exit(f"[FAIL] App Reset_Handler=0x{reset_addr:08X} 不在 Slot A 范围。\n"
                 f"       首次升级 active=NONE → spare=Slot A，必须用链接到 0x08020000 的固件（默认 app_a.bin）")

    boot_bin = boot.with_suffix(".bin")
    if boot_bin.is_file() and boot_bin.stat().st_size > BOOTLOADER_MAX_SIZE:
        sys.exit(f"[FAIL] Bootloader 镜像 {boot_bin.stat().st_size} B 超过 128KB")

    flag = struct.pack("<I", BOOT_REQUEST_UPGRADE)

    with tempfile.TemporaryDirectory(prefix="factory_flash_") as tmp:
        flag_path = Path(tmp) / "boot_request.bin"
        flag_path.write_bytes(flag)

        if erase:
            print("\n[1/4] 全片擦除 ...")
            run_cli(cli, ["-e", "all"], dry_run)
        else:
            print("\n[1/4] 跳过全片擦除（--no-erase）")

        print("[2/4] 烧写 Bootloader (sector 0-4) ...")
        run_cli(cli, ["-w", str(boot), "-v"], dry_run)

        print(f"[3/4] 写 boot_request=UPGRADE -> 0x{BOOT_REQUEST_ADDR:08X} ...")
        run_cli(cli, ["-w", str(flag_path), f"0x{BOOT_REQUEST_ADDR:08X}", "-v"], dry_run)

        if reset:
            print("[4/4] 复位进 IAP（等待 TFTP） ...")
            run_cli(cli, ["-rst"], dry_run)

    print("\n" + "=" * 64)
    print("引导完成！板子已停在 IAP 模式（串口打印 'BOOT IAP'，TFTP 监听 172.16.1.69:69）。")
    print("下一步执行一键升级（固件须链接到 Slot A）:")
    print(f"    python scripts/onekey_upgrade.py --firmware {app} --slot A --ip 172.16.1.69")
    print("上传成功后板内校验 CRC → 写 meta + active → 复位 → 自动跳 App。")
    if dry_run:
        print("（DRY-RUN 完成，未执行任何烧写）")
    print("=" * 64)


# ---------------- 主入口 ----------------
def main():
    ap = argparse.ArgumentParser(
        description="DP83848 单板首次烧写工具（出厂烧录）。详见 scripts/FACTORY_FLASH.md",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    ap.add_argument("--method", choices=["direct", "tftp"], default="direct",
                    help="direct=纯SWD直烧(含meta，默认)；tftp=引导进TFTP在线升级")
    ap.add_argument("--boot", type=Path, default=DEFAULT_BOOT,
                    help=f"Bootloader ELF 路径（默认 {DEFAULT_BOOT.relative_to(REPO_ROOT)}）")
    ap.add_argument("--app", type=Path, default=DEFAULT_APP,
                    help=f"App BIN 路径，须链接 Slot A（默认 {DEFAULT_APP.relative_to(REPO_ROOT)}）")
    ap.add_argument("--cli", default=DEFAULT_CLI, help="STM32_Programmer_CLI 可执行文件（默认取 PATH）")
    ap.add_argument("--no-erase", action="store_true", help="跳过全片擦除（保留 net_config 等已有数据）")
    ap.add_argument("--no-reset", action="store_true", help="烧写后不复位")
    ap.add_argument("--dry-run", action="store_true", help="只打印命令不实际烧写")
    args = ap.parse_args()

    if args.method == "direct":
        flash_direct(args.cli, args.boot, args.app, erase=not args.no_erase,
                     reset=not args.no_reset, dry_run=args.dry_run)
    else:
        flash_tftp(args.cli, args.boot, args.app, erase=not args.no_erase,
                   reset=not args.no_reset, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
