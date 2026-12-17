#!/usr/bin/env python3
"""命令行原始数据采集：连板子 1030 端口，发 0x05 收 738B 帧流，存 CSV。

CSV 列与 onekey_upgrade_gui raw 模式完全一致：
    ch1_raw, ch2_raw, ch3_raw, temp_c, rh, pkg, time
时间列与上位机同口径：首帧墙钟(当天毫秒) + 累计帧号*80ms + 帧内点序(1ms)。

用法:
    python capture_csv.py [--ip 172.16.1.69] [--seconds 60] [--out xxx.csv]

流程: 开流前 0x1A 清零统计 -> 收流 seconds 秒 -> 发 0x06 停流 -> 0x1A 读回
本次窗口的 W2 健康计数 (ok/late/err_ready/skip/blk_drop/err_outlier 等)。

掉电器件实验(mask=1)下 ch1_raw/ch3_raw 恒为 0 属预期：未唤醒器件数据区填 0。
"""
import argparse
import socket
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from onekey_upgrade import (parse_stream_frame, parse_hdc_tail, read_w2_stats,
                            sniff_frame_len, STREAM_FRAME_LENS, STREAM_HDR_LEN,
                            STREAM_HEADER_MAGIC)

CMD_START = bytes([0x02, 0x01, 0x05, 0x00, 0x00, 0x00, 0xDD, 0xAA])
CMD_STOP = bytes([0x02, 0x01, 0x06, 0x00, 0x00, 0x00, 0xDD, 0xAA])


def fmt_ms(ms_of_day):
    """毫秒数(当天) -> HH:MM:SS:mmm，跨零点回绕（与上位机 _fmt_ms 一致）。"""
    ms_of_day %= 86400000
    return "%02d:%02d:%02d:%03d" % (ms_of_day // 3600000,
                                    (ms_of_day // 60000) % 60,
                                    (ms_of_day // 1000) % 60,
                                    ms_of_day % 1000)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ip", default="172.16.1.69")
    ap.add_argument("--seconds", type=float, default=60.0)
    ap.add_argument("--out", default=None, help="CSV 路径(默认 capture_<时间戳>.csv)")
    args = ap.parse_args()

    out = args.out or f"capture_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"

    # 1) 开流前清零 W2 统计，让结束时的读数只覆盖本次采集窗口
    try:
        read_w2_stats(args.ip, clear=True)
        print(f"[*] W2 统计已清零")
    except OSError as e:
        print(f"[!] 0x1A 清零失败({e})，继续采集")

    sock = socket.create_connection((args.ip, 1030), timeout=5)
    sock.settimeout(1.0)
    sock.sendall(CMD_START)
    ack = sock.recv(8)
    if len(ack) != 8 or ack[2] != 0x05:
        print(f"[FAIL] 开始采集 ACK 异常: {ack.hex()}")
        return 1
    print(f"[*] 采集已开始: {out}  (计划 {args.seconds:.0f} s)")

    n_frames = n_bad = n_lost = 0
    last_pkg = None
    frame_no = 0
    t0_ms = None
    buf = b""
    max_len = max(STREAM_FRAME_LENS)
    t_start = time.monotonic()

    with open(out, "w", newline="", encoding="utf-8") as f:
        f.write("ch1_raw,ch2_raw,ch3_raw,temp_c,rh,pkg,time\r\n")
        stop = False
        while not stop:
            if time.monotonic() - t_start >= args.seconds:
                stop = True
            try:
                data = sock.recv(8192)
            except socket.timeout:
                continue
            if not data:
                break
            buf += data
            while len(buf) >= max_len:
                flen = sniff_frame_len(buf)
                if flen is None:
                    # 帧头对不上 -> 跳到下一个候选帧头（与上位机同策略）
                    pos = buf.find(STREAM_HEADER_MAGIC, 1)
                    if pos < 0:
                        buf = buf[-(STREAM_HDR_LEN - 1):]
                    else:
                        buf = buf[pos:]
                    continue
                r = parse_stream_frame(buf, flen)
                if r is None:
                    buf = buf[1:]
                    n_bad += 1
                    continue
                pkg, c1, c2, c3 = r
                hdc_t, hdc_h = parse_hdc_tail(buf, flen)
                buf = buf[flen:]

                if last_pkg is not None:
                    diff = (pkg - last_pkg - 1) & 0xFFFF
                    if diff:
                        n_lost += diff
                        frame_no += diff
                last_pkg = pkg

                # 设备时基: 首帧墙钟 + 累计帧号*80ms + 帧内点序(1ms)
                if t0_ms is None:
                    now = datetime.now()
                    t0_ms = ((now.hour * 60 + now.minute) * 60
                             + now.second) * 1000 + now.microsecond // 1000
                dev_ms = t0_ms + frame_no * 80
                frame_no += 1

                t_txt = "" if hdc_t is None else f"{hdc_t:.2f}"
                h_txt = "" if hdc_h is None else f"{hdc_h:.2f}"
                rows = []
                for i in range(80):
                    rows.append(f"{c1[i]},{c2[i]},{c3[i]},"
                                f"{t_txt},{h_txt},{pkg},{fmt_ms(dev_ms + i)}\r\n")
                f.write("".join(rows))

                n_frames += 1
                if n_frames % 125 == 0:      # 约 10 s 一条进度
                    el = time.monotonic() - t_start
                    print(f"    {n_frames} 帧  {el:.1f}s  丢帧 {n_lost}  坏帧 {n_bad}")
    sock.close()

    try:
        sock2 = socket.create_connection((args.ip, 1030), timeout=5)
        sock2.sendall(CMD_STOP)
        sock2.close()
        print("[*] 已发 0x06 停流")
    except OSError as e:
        print(f"[!] 停流失败({e})")

    el = time.monotonic() - t_start
    fps = n_frames / el if el > 0 else 0.0
    print(f"[OK] {out}: {n_frames} 帧 / {el:.1f}s = {fps:.2f} fps, 丢帧 {n_lost}, 坏帧 {n_bad}")

    # 3) 读回本次窗口的 W2 健康计数
    try:
        st = read_w2_stats(args.ip, clear=False)
        print(f"[*] W2 统计: frames={st['frames']} drops={st['drops']} "
              f"stalled={st['stalled']} (seq={st['seq']})")
        for i, ch in enumerate(st["ch"]):
            print(f"    CH{i + 1}: {ch}")
    except OSError as e:
        print(f"[!] 0x1A 读回失败: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
