#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""新板开箱烧写脚本（一条命令从零到可通信）

适用场景: 拿到一张新板 / 换了一块 MCU / 刚从别人手里接过来, 需要把固件下载进去并确认能用。

做的事情(按顺序, 任一步失败就停并给出原因):
  1. 检查 ST-LINK 是否在线
  2. 检查构建产物是否比源码新(过旧则提示或自动重编译)
  3. **全量擦除**烧写: Bootloader + App(Slot A) + 标志区, 逐项回读校验
  4. 等网络: 轮询 ping, 最多 40 秒
  5. ping 不通 -> 自动 SWD 复位(已知的"ST-LINK 挂住内核"现象) 再等 30 秒
  6. TCP 1030 读 ver: 校验 Active slot = A, 解析 Output 位宽
  7. 抓几帧校验: 帧头 / 帧尾 / 8 位校验和 / 三路是否都有数据
  8. 打印结果表与后续建议

用法:
    python scripts/flash_new_board.py                  # 新板标准流程(全量擦除)
    python scripts/flash_new_board.py --build          # 先编译再烧
    python scripts/flash_new_board.py --ip 172.16.1.70
    python scripts/flash_new_board.py --no-erase       # 保留 net_config(改板重烧时用)
    python scripts/flash_new_board.py --skip-verify    # 只烧不验(批量刷板时快)

注意: 全量擦除会清空 sector11 的 IP 配置表, 对**新板**无影响; 若板子里已有你配好的
      IP, 请加 --no-erase, 否则会恢复成默认 172.16.1.69。
"""

import argparse
import os
import socket
import subprocess
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
BUILD_DIR = os.path.join(REPO_ROOT, "build", "Debug")
APP_BIN = os.path.join(BUILD_DIR, "app_a.bin")
BOOT_ELF = os.path.join(BUILD_DIR, "Bootloader", "DP83848_BOOT.elf")

CLI_CANDIDATES = [
    "STM32_Programmer_CLI",
    r"C:\ST\STM32CubeCLT_1.18.0\STM32CubeProgrammer\bin\STM32_Programmer_CLI.exe",
    r"C:\Program Files\STMicroelectronics\STM32Cube\STM32CubeProgrammer\bin\STM32_Programmer_CLI.exe",
]

HDR = bytes.fromhex("02012541424344")
HDR_LEGACY = bytes.fromhex("02012531323334")
FRAME_LEN = 738
CMD_START = bytes.fromhex("020105000000DDAA")
CMD_STOP = bytes.fromhex("020106000000DDAA")


def find_cli() -> str:
    for c in CLI_CANDIDATES:
        if os.sep in c:
            if os.path.exists(c):
                return c
        else:
            try:
                p = subprocess.run([c, "-l"], capture_output=True, text=True, timeout=25)
                if "ST-LINK" in (p.stdout or "") or "ST-Link" in (p.stdout or ""):
                    return c
            except Exception:
                pass
    return ""


def run(cmd, timeout=180):
    print("  $ " + " ".join(cmd), flush=True)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return -1, "", "timeout"
    return p.returncode, p.stdout or "", p.stderr or ""


def step(n, title):
    print("\n" + "=" * 70)
    print("[%d] %s" % (n, title))
    print("=" * 70, flush=True)


def ok(msg):
    print("  [OK] " + msg, flush=True)


def fail(msg, hint=""):
    print("  [FAIL] " + msg, flush=True)
    if hint:
        print("\n  >>> " + hint.replace("\n", "\n  >>> "), flush=True)
    sys.exit(1)


# ---------------------------------------------------------------- 1. ST-LINK
def check_probe(cli):
    step(1, "检查 ST-LINK")
    rc, out, err = run([cli, "-l"], timeout=40)
    if rc == -1:
        fail("STM32_Programmer_CLI 超时无响应",
             "拔插 ST-LINK 后再试; 若 CubeProgrammer 正开着, 先关掉(它会独占探针)")
    if "ST-LINK SN" not in out and "ST-Link Probe" not in out:
        fail("没有枚举到 ST-LINK",
             "1) 检查 USB 线是否插好、指示灯是否亮\n"
             "2) 关掉 STM32CubeProgrammer / STM32CubeIDE(会独占探针)\n"
             "3) 检查驱动(设备管理器里应看到 STMicroelectronics STLink dongle)")
    for line in out.splitlines():
        if "ST-LINK SN" in line or "ST-LINK FW" in line:
            ok(line.strip())


# ------------------------------------------------------------ 2. 构建产物
def newest_source_mtime():
    newest = 0.0
    for sub in ("Core/Src", "Core/Inc", "AD7767", "HALL"):
        d = os.path.join(REPO_ROOT, sub)
        if not os.path.isdir(d):
            continue
        for fn in os.listdir(d):
            if fn.endswith((".c", ".h")):
                m = os.path.getmtime(os.path.join(d, fn))
                if m > newest:
                    newest = m
    return newest


def check_artifacts(do_build):
    step(2, "检查构建产物")
    if do_build:
        if not os.path.isdir(BUILD_DIR):
            fail("构建目录不存在: %s" % BUILD_DIR,
                 "先配置一次工程:\n"
                 "  cmake -B build/Debug -G Ninja -DCMAKE_BUILD_TYPE=Debug\n"
                 "  (或用 VSCode 的 CMake 插件生成一次)")
        print("  正在编译 ...", flush=True)
        rc, out, err = run(["cmake", "--build", BUILD_DIR], timeout=600)
        if rc != 0:
            tail = "\n".join((out + err).strip().splitlines()[-15:])
            fail("编译失败", tail)
        ok("编译完成")
    else:
        for p in (APP_BIN, BOOT_ELF):
            if not os.path.exists(p):
                fail("缺少产物: %s" % p,
                     "先编译(加 --build 参数可让本脚本自动编译):\n"
                     "  cmake --build %s" % BUILD_DIR)

    if not os.path.exists(APP_BIN):
        fail("缺少 app_a.bin")

    src_t = newest_source_mtime()
    bin_t = os.path.getmtime(APP_BIN)
    print("  源码最新修改 : %s" % time.strftime("%m-%d %H:%M:%S", time.localtime(src_t)))
    print("  app_a.bin    : %s  (%.1f KB)"
          % (time.strftime("%m-%d %H:%M:%S", time.localtime(bin_t)),
             os.path.getsize(APP_BIN) / 1024.0))
    if src_t > bin_t + 1:
        fail("产物比源码旧, 当前 BIN 不含最新改动",
             "加 --build 重新编译, 或手动:\n  cmake --build %s" % BUILD_DIR)
    ok("产物是最新的")


# ---------------------------------------------------------------- 3. 烧写
def do_flash(cli, erase):
    step(3, "烧写 (Bootloader + App Slot A + 标志区)%s" % ("" if erase else "  [保留 net_config]"))
    cmd = [sys.executable, os.path.join(SCRIPT_DIR, "factory_flash.py"), "--cli", cli]
    if not erase:
        cmd.append("--no-erase")
    rc, out, err = run(cmd, timeout=600)
    # 逐行转发关键信息
    for line in (out + err).splitlines():
        s = line.strip()
        if not s:
            continue
        if any(k in s for k in ("[OK]", "[FAIL]", "[*]", "[+]", "verified",
                                "Slot", "CRC32", "boot_slot", "地址", "标志")):
            print("    " + s, flush=True)
    if rc != 0:
        fail("烧写失败 (exit=%d)" % rc,
             "常见原因:\n"
             "1) 探针被 CubeProgrammer 占用 -> 关掉它\n"
             "2) SWD 接线/供电问题 -> 检查 3.3V/GND/SWDIO/SWCLK\n"
             "3) 芯片被读保护 -> 用 CubeProgrammer 解除 RDP")
    ok("烧写并按回读校验通过")


# ---------------------------------------------------------------- 4/5. 网络
def ping_once(ip, timeout_ms=1000):
    try:
        p = subprocess.run(["ping", "-n", "1", "-w", str(timeout_ms), ip],
                           capture_output=True, text=True, timeout=timeout_ms / 1000.0 + 6)
        return p.returncode == 0
    except Exception:
        return False


def wait_ping(ip, seconds, label):
    t_end = time.monotonic() + seconds
    n = 0
    while time.monotonic() < t_end:
        n += 1
        if ping_once(ip):
            ok("%s: ping 通 (第 %d 次, 约 %.0f 秒)"
               % (label, n, seconds - max(0.0, t_end - time.monotonic())))
            return True
        time.sleep(2.0)
    return False


def check_network(cli, ip):
    step(4, "等待网络 (%s)" % ip)
    if wait_ping(ip, 40, "首轮"):
        return ip

    step(5, "ping 不通 -> SWD 复位后重试")
    print("  说明: ST-LINK 连接会把内核 halt 在复位态, 这是已知现象, 复位即可", flush=True)
    rc, out, err = run([cli, "-c", "port=SWD", "-rst"], timeout=60)
    if rc != 0:
        print("  SWD 复位命令失败, 仍尝试继续", flush=True)
    if wait_ping(ip, 30, "复位后"):
        return ip

    fail("仍然 ping 不通",
         "1) 网线是否插在板子的以太网口(不是调试口), 对端交换机/PC 是否 100M 协商\n"
         "2) PC 网段是否 172.16.1.x/24 (ipconfig 看)\n"
         "3) 板子是否上电(看电源灯 + PHY 灯)\n"
         "4) 若板子之前配过别的 IP, 本脚本默认全量擦除会恢复 172.16.1.69;\n"
         "   用了 --no-erase 的话可能还是旧 IP\n"
         "5) 串口 USART1 发 'BOOT' 应回 'BOOT OK', 可确认 Bootloader 存活")


# ---------------------------------------------------------------- 6. 版本
def ask_text(ip, port, cmd, wait=1.5, timeout=3.0):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect((ip, port))
        s.sendall(cmd.encode())
        buf = b""
        t_end = time.monotonic() + wait
        while time.monotonic() < t_end:
            try:
                c = s.recv(4096)
            except socket.timeout:
                break
            if not c:
                break
            buf += c
            if buf.endswith(b"\r\n"):
                break
        return buf.decode("utf-8", "replace")
    finally:
        s.close()


def check_version(ip, port):
    step(6, "读取固件版本 (TCP %d)" % port)
    try:
        txt = ask_text(ip, port, "ver\r\n")
    except OSError as e:
        fail("连不上 TCP %d: %s" % (port, e),
             "ping 通但端口不通, 可能是固件没跑起来或 LwIP 未初始化")
    if not txt.strip():
        fail("ver 命令无应答", "固件可能没跑到主循环")
    for line in txt.strip().splitlines():
        print("    " + line)
    low = txt.lower()
    if "active slot" not in low:
        fail("ver 应答里没有 Active slot, 固件可能不是本工程")
    if ": a" not in low and "slot: a" not in low:
        fail("当前运行的不是 Slot A",
             "烧写后应自动激活 Slot A; 若仍不是, 检查标志区是否被 --no-erase 保留成了旧值")
    ok("固件在跑, Slot A")
    bits = None
    for line in txt.splitlines():
        if "Output:" in line:
            d = ""
            for ch in line.split("Output:", 1)[1].lstrip():
                if ch.isdigit():
                    d += ch
                else:
                    break
            if d:
                bits = int(d)
    return bits


# ---------------------------------------------------------------- 7. 抓帧
def check_frames(ip, port, want=8):
    step(7, "抓 %d 帧校验数据链路" % want)
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(2.0)
        s.connect((ip, port))
        s.sendall(CMD_START)
    except OSError as e:
        fail("开流失败: %s" % e)

    buf = bytearray()
    frames = []
    ack = None
    t_end = time.monotonic() + 12.0
    try:
        while len(frames) < want and time.monotonic() < t_end:
            try:
                c = s.recv(8192)
            except socket.timeout:
                continue
            if not c:
                break
            buf.extend(c)
            if ack is None and len(buf) >= 8:
                ack = bytes(buf[:8])
                del buf[:8]
            while len(buf) >= FRAME_LEN and len(frames) < want:
                pos = buf.find(HDR)
                if pos < 0:
                    pos = buf.find(HDR_LEGACY)
                if pos < 0:
                    del buf[:max(0, len(buf) - (len(HDR) - 1))]
                    break
                del buf[:pos]
                if len(buf) < FRAME_LEN:
                    break
                frames.append(bytes(buf[:FRAME_LEN]))
                del buf[:FRAME_LEN]
    finally:
        try:
            s.sendall(CMD_STOP)
        except OSError:
            pass
        time.sleep(0.05)
        try:
            s.close()
        except OSError:
            pass

    if ack:
        ok("0x05 应答: " + ack.hex(" ").upper())
    if len(frames) < want:
        fail("只收到 %d/%d 帧" % (len(frames), want),
             "数据流不稳定: 检查网络质量, 或看 drop 命令的计数")

    crc_bad = 0
    tail_bad = 0
    zero_ch = [0, 0, 0]
    seqs = []
    for f in frames:
        if f[734:738] != bytes.fromhex("ADDADDAA"):
            tail_bad += 1
        if (sum(f[:733]) & 0xFF) != f[733]:
            crc_bad += 1
        seqs.append((f[731] << 8) | f[732])
        for k in range(3):
            b = 7 + k * 240
            if not any(f[b:b + 240]):
                zero_ch[k] += 1

    print("    帧头     : %s" % frames[0][:7].hex(" ").upper())
    print("    帧尾错误 : %d" % tail_bad)
    print("    校验和错 : %d" % crc_bad)
    print("    序号     : %s" % ",".join(str(x) for x in seqs))
    print("    空通道帧 : CH1=%d CH2=%d CH3=%d" % tuple(zero_ch))

    if tail_bad or crc_bad:
        fail("帧校验不通过")
    for k in range(3):
        if zero_ch[k] == len(frames):
            fail("CH%d 全部帧都是 0 (该路没有数据)" % (k + 1),
                 "检查该路 AD7767 的 SPI/MCLK/DRDY 连线与 SYNC 信号")
    ok("%d 帧全部校验通过, 三路均有数据" % len(frames))


def main():
    ap = argparse.ArgumentParser(description="新板开箱烧写 + 自检")
    ap.add_argument("--ip", default="172.16.1.69")
    ap.add_argument("--port", type=int, default=1030)
    ap.add_argument("--build", action="store_true", help="烧写前先编译")
    ap.add_argument("--no-erase", action="store_true", help="跳过全片擦除(保留 net_config)")
    ap.add_argument("--skip-verify", action="store_true", help="只烧写, 不做网络与数据校验")
    ap.add_argument("--cli", default="", help="STM32_Programmer_CLI 路径(默认自动查找)")
    args = ap.parse_args()

    print("=" * 70)
    print("AD7767 新板烧写  |  仓库 %s" % REPO_ROOT)
    print("=" * 70, flush=True)

    cli = args.cli or find_cli()
    if not cli:
        fail("找不到 STM32_Programmer_CLI",
             "装 STM32CubeProgrammer, 或把它的 bin 目录加入 PATH,\n"
             "或用 --cli 指定完整路径")
    ok("STM32_Programmer_CLI: %s" % cli)

    check_probe(cli)
    check_artifacts(args.build)
    do_flash(cli, erase=not args.no_erase)

    if args.skip_verify:
        print("\n[完成] 已烧写, 按 --skip-verify 未做校验")
        return 0

    check_network(cli, args.ip)
    bits = check_version(args.ip, args.port)
    check_frames(args.ip, args.port)

    print("\n" + "=" * 70)
    print("全部通过")
    print("=" * 70)
    print("  板子地址 : %s:%d" % (args.ip, args.port))
    if bits:
        print("  输出位宽 : %d bit" % bits)
    print("\n接下来可以:")
    print("  python tools\\verify_frame_v2.py --frames 120      # 完整帧验证")
    print("  python tools\\noise_test_30s.py                    # 30 秒噪声/PP/σ")
    print("  python tools\\logger_longterm.py                   # 长期记录(每分钟一行)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n用户中断")
        sys.exit(130)
