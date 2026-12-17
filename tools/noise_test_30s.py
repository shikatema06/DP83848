#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""瞬时噪声测试（默认采集 30 秒连续数据）

输出每通道:
    均值 / 标准差 σ / 最小值 / 最大值 / 峰峰值 PP(=极差)
并额外给出**去线性趋势后**的 σ 与 PP —— 原始 σ 会被慢漂移主导,
去趋势后的那一组才反映真实的瞬时噪声本底。

关键处理(实测定下来的):
  1. 位宽从固件 `ver` 读取(冒号后有空格, 必须 lstrip), 否则换算差 32 倍;
  2. **丢弃整帧退化的数据**: 某一通道 80 点全为 0 说明该路当时没有数据,
     固件在降级模式下会填 0 —— 这种帧必须整帧丢掉(0 会把 PP/σ 拉爆,
     实测 80 个 0 就能让 σ 从 33 变 3597);
  3. 默认要求**时间连续**: 中途断流就丢弃重来, 避免把带断点的数据当连续信号
     去做统计/频谱。用 --allow-gap 可放宽。

用法:
    python noise_test_30s.py                 # 30 秒连续, 保存 CSV
    python noise_test_30s.py --seconds 60
    python noise_test_30s.py --no-save       # 只打印不落盘
    python noise_test_30s.py --allow-gap     # 断流时接受带断点的数据
"""

import argparse
import datetime
import os
import socket
import sys
import time

FRAME_LEN = 738
HDR = bytes.fromhex("02012541424344")
HDR_LEGACY = bytes.fromhex("02012531323334")
PTS_PER_CH = 80
CH_NUM = 3
CMD_START = bytes.fromhex("020105000000DDAA")
CMD_STOP = bytes.fromhex("020106000000DDAA")
STALL_S = 10.0          # 这么长时间没有新帧才算真断流(Windows 延迟 ACK 会造成秒级停顿)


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


def probe_bits(ip, port):
    try:
        txt = ask_text(ip, port, "ver\r\n")
    except OSError:
        return 24
    bits = 24
    for line in txt.splitlines():
        if "Output:" not in line:
            continue
        tail = line.split("Output:", 1)[1].lstrip()
        d = ""
        for ch in tail:
            if ch.isdigit():
                d += ch
            else:
                break
        if d and int(d) in (16, 19, 24):
            bits = int(d)
    return bits


def stats(v):
    n = len(v)
    s = sum(v)
    ss = sum(x * x for x in v)
    mean = s / n
    var = max(0.0, ss / n - mean * mean)
    return mean, var ** 0.5, min(v), max(v)


def detrend_stats(v):
    """去线性趋势后的 σ 与 PP。"""
    n = len(v)
    if n < 2:
        return 0.0, 0
    sx = n * (n - 1) / 2.0
    sxx = (n - 1) * n * (2 * n - 1) / 6.0
    sy = float(sum(v))
    sxy = 0.0
    for i, y in enumerate(v):
        sxy += i * y
    den = n * sxx - sx * sx
    k = (n * sxy - sx * sy) / den if den else 0.0
    b = (sy - k * sx) / n
    res = [v[i] - (k * i + b) for i in range(n)]
    _, sd, mn, mx = stats(res)
    return sd, mx - mn


def one_pass(ip, port, target):
    """连续收一次。返回 (ch, 点数, 退化帧数, seq首, seq尾, 是否正常收够)"""
    ch = [[], [], []]
    zeros = 0
    seq_first = seq_last = None
    buf = bytearray()

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(1.0)
        s.connect((ip, port))
        s.sendall(CMD_START)
    except OSError:
        return ch, zeros, None, None, False

    ok = False
    last_rx = time.monotonic()
    try:
        while len(ch[0]) < target:
            try:
                c = s.recv(16384)
            except socket.timeout:
                if (time.monotonic() - last_rx) > STALL_S:
                    break
                continue
            if not c:
                break
            last_rx = time.monotonic()
            buf.extend(c)

            while len(buf) >= FRAME_LEN:
                pos = buf.find(HDR)
                if pos < 0:
                    pos = buf.find(HDR_LEGACY)
                if pos < 0:
                    del buf[:max(0, len(buf) - (len(HDR) - 1))]
                    break
                if pos > 0:
                    del buf[:pos]
                if len(buf) < FRAME_LEN:
                    break
                f = bytes(buf[:FRAME_LEN])
                del buf[:FRAME_LEN]

                # 先判退化: 任一通道 80 点全 0 -> 整帧丢弃
                degen = False
                for k in range(CH_NUM):
                    base = 7 + k * 240
                    if not any(f[base:base + 240]):
                        degen = True
                        break
                if degen:
                    zeros += 1
                    continue

                seq = (f[731] << 8) | f[732]
                if seq_first is None:
                    seq_first = seq
                seq_last = seq

                for k in range(CH_NUM):
                    base = 7 + k * 240
                    for i in range(PTS_PER_CH):
                        o = base + i * 3
                        v = (f[o] << 16) | (f[o + 1] << 8) | f[o + 2]
                        if v & 0x800000:
                            v -= 0x1000000
                        ch[k].append(v)
                if len(ch[0]) >= target:
                    break
        ok = len(ch[0]) >= target
    finally:
        try:
            s.sendall(CMD_STOP)
        except OSError:
            pass
        try:
            s.close()
        except OSError:
            pass

    return ch, zeros, seq_first, seq_last, ok


def main():
    ap = argparse.ArgumentParser(description="瞬时噪声测试")
    ap.add_argument("--ip", default="172.16.1.69")
    ap.add_argument("--port", type=int, default=1030)
    ap.add_argument("--seconds", type=float, default=30.0)
    ap.add_argument("--no-save", action="store_true")
    ap.add_argument("--outdir", default=".")
    ap.add_argument("--allow-gap", action="store_true",
                    help="断流时接受带断点的数据(默认是丢弃重来, 保证时间连续)")
    args = ap.parse_args()

    bits = probe_bits(args.ip, args.port)
    target = int(args.seconds * 1000)

    print("=" * 80)
    print("瞬时噪声测试  |  %s:%d  |  %dbit  |  目标 %.0f 秒连续   (原始码值, 不做电压换算)"
          % (args.ip, args.port, bits, args.seconds))
    print("=" * 80)

    t0 = time.monotonic()
    ch = [[], [], []]
    zeros_total = 0
    restarts = 0
    contiguous = True
    seq_first = seq_last = None

    for attempt in range(1, 6):
        got, zeros, s1, s2, ok = one_pass(args.ip, args.port, target)
        zeros_total += zeros
        if ok:
            ch, seq_first, seq_last = got, s1, s2
            break
        if args.allow_gap and len(got[0]) > 0:
            ch, seq_first, seq_last = got, s1, s2
            contiguous = False
            print("[!] 第 %d 次只收到 %d 点(目标 %d), 按 --allow-gap 接受"
                  % (attempt, len(got[0]), target))
            break
        restarts += 1
        print("[!] 第 %d 次采集未凑够连续数据(收到 %d 点), 重来"
              % (attempt, len(got[0])))
        time.sleep(0.5)
    else:
        print("FAIL: 连续 5 次都没采集到完整数据, 检查网线/单板")
        return 1

    wall = time.monotonic() - t0
    n = len(ch[0])
    if n == 0:
        print("FAIL: 没有收到数据")
        return 1

    print("采样 %d 点 / 通道   数据时长 %.2f s   实际耗时 %.1f s" % (n, n / 1000.0, wall))
    if seq_first is not None and seq_last is not None:
        span = ((seq_last - seq_first) & 0xFFFF) + 1
        print("帧序号 %d → %d, 应为 %d 帧, 实收 %d 帧 (差 %d)"
              % (seq_first, seq_last, span, n // PTS_PER_CH,
                 span - n // PTS_PER_CH))
    if zeros_total:
        print("退化帧(某路全 0)已丢弃: %d 帧" % zeros_total)
    if restarts:
        print("采集重来 %d 次" % restarts)
    if not contiguous:
        print("  ※ 数据存在时间断点, 频谱分析会受影响")
    print()

    print("【原始数据】(正则码值, 全部为整数)")
    print("%-5s %12s %10s %12s %12s %12s" %
          ("通道", "均值", "标准差σ", "最小", "最大", "峰峰值PP"))
    print("-" * 80)
    for k in range(CH_NUM):
        m, sd, mn, mx = stats(ch[k])
        print("%-5s %12d %10d %12d %12d %12d"
              % ("CH%d" % (k + 1), int(round(m)), int(round(sd)), mn, mx, mx - mn))
    print("  ※ 峰峰值 PP 与极差是同一个量 (max - min)")
    print()

    print("【去线性趋势后】—— 剔除慢漂移, 反映真实瞬时噪声本底")
    print("%-5s %12s %14s" % ("通道", "残余σ", "残余PP"))
    print("-" * 80)
    for k in range(CH_NUM):
        sd, pp = detrend_stats(ch[k])
        print("%-5s %12d %14d" % ("CH%d" % (k + 1), int(round(sd)), pp))

    if not args.no_save:
        import csv as _csv
        fn = os.path.join(args.outdir,
                          "noise_%gs_%s.csv" % (args.seconds,
                                                datetime.datetime.now().strftime("%Y%m%d_%H%M%S")))
        with open(fn, "w", newline="", encoding="utf-8-sig") as fp:
            w = _csv.writer(fp)
            w.writerow(["# noise test  bits=%d  fs=1000Hz  n=%d  zeros_dropped=%d  contiguous=%d"
                        % (bits, n, zeros_total, 1 if contiguous else 0)])
            w.writerow(["# 1 point = 1 ms, index_ms 即毫秒数; 所有数值为原始码值整数"])
            w.writerow(["index_ms", "ch1", "ch2", "ch3"])
            for i in range(n):
                w.writerow([i, ch[0][i], ch[1][i], ch[2][i]])
        print("\n已保存: %s" % os.path.abspath(fn))

    return 0


if __name__ == "__main__":
    sys.exit(main())
