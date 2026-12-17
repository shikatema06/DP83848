#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""信号稳定性长时间测试（默认 12 小时）

连续采集三通道数据, **每 60 秒只记一行**统计值到 summary.csv。
12 小时 = 720 行, 不产生任何原始波形文件, 磁盘占用可忽略(~200 KB)。

每行包含(每通道): 均值 / 标准差 / 最小值 / 最大值
加上: 该分钟的点数、seq 缺口、温度、湿度、重连次数
以及实时 LSB/电压换算(按固件上报的位宽自动确定)。

用法:
    python stability_12h.py                     # 12 小时, 每分钟一行
    python stability_12h.py --hours 0.5         # 半小时(先试跑)
    python stability_12h.py --chunk-sec 10      # 每 10 秒一行
    python stability_12h.py --csv-only          # 只存原始码值(不额外存 mV 列)

产物: stability_<时间戳>/
    summary.csv   每分钟一行, 可直接丢 Excel / pandas 画趋势
    meta.txt      运行参数 + 固件版本 + 位宽 + LSB
    run.log       控制台日志副本

中途掉线(网线松/板子复位)会自动重连并重新开流, 不会中断测试。
Ctrl-C 可随时停止, 已采集的数据不会丢。
"""

import argparse
import csv
import datetime
import math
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


class Log:
    def __init__(self, path):
        # utf-8-sig: 带 BOM, 中文 Windows 记事本/Excel 打开不会乱码
        self.fp = open(path, "a", encoding="utf-8-sig")

    def __call__(self, msg):
        line = "[%s] %s" % (datetime.datetime.now().strftime("%m-%d %H:%M:%S"), msg)
        print(line, flush=True)
        self.fp.write(line + "\n")
        self.fp.flush()

    def raw(self, msg):
        """只写文件, 不刷屏。"""
        self.fp.write(msg + "\n")
        self.fp.flush()

    def close(self):
        try:
            self.fp.close()
        except Exception:
            pass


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


def probe_ver(ip, port):
    """读 ver -> (全文, 位宽)。读不到按 24bit, 只影响换算不影响采集。"""
    try:
        txt = ask_text(ip, port, "ver\r\n")
    except OSError:
        return None, 24
    bits = 24
    for line in txt.splitlines():
        if "Output:" not in line:
            continue
        # "Output: 19bit (24bit >> 5)" —— 冒号后有一个空格, 必须先 lstrip,
        # 否则第一个字符不是数字就直接 break, 位宽永远解析失败(会退回 24bit,
        # 换算差 32 倍)。这是实测踩到的坑。
        tail = line.split("Output:", 1)[1].lstrip()
        digits = ""
        for ch in tail:
            if ch.isdigit():
                digits += ch
            else:
                break
        if digits and int(digits) in (16, 19, 24):
            bits = int(digits)
    return txt.strip(), bits


def decode_frame(f):
    """738B -> (三通道各 80 点, seq, 温度 0.01℃, 湿度 0.01%RH)"""
    seq = (f[731] << 8) | f[732]
    temp = int.from_bytes(f[727:729], "big", signed=True)
    humi = int.from_bytes(f[729:731], "big", signed=False)
    chs = []
    for c in range(CH_NUM):
        base = 7 + c * 240
        pts = []
        for i in range(PTS_PER_CH):
            o = base + i * 3
            v = (f[o] << 16) | (f[o + 1] << 8) | f[o + 2]
            if v & 0x800000:
                v -= 0x1000000
            pts.append(v)
        chs.append(pts)
    return chs, seq, temp, humi


class Segment:
    """一段(默认 60 秒)的累积与统计。"""

    def __init__(self, index, seconds):
        self.index = index
        # 点数按帧对齐(每帧每通道 80 点), 否则 60 秒的 60000 点不是 80 的整数倍
        need = seconds * 1000
        self.target = ((need + PTS_PER_CH - 1) // PTS_PER_CH) * PTS_PER_CH
        self.t_start = datetime.datetime.now()
        self.t_mono = time.monotonic()
        self.ch = [[], [], []]
        self.seq_first = None
        self.seq_last = None
        self.seq_gap = 0
        self.temp = None
        self.humi = None
        self.reconnects = 0

    def add(self, chs, seq):
        for c in range(CH_NUM):
            self.ch[c].extend(chs[c])
        if self.seq_first is None:
            self.seq_first = seq
        elif self.seq_last is not None:
            d = (seq - self.seq_last) & 0xFFFF
            # 重连后序号会从头开始, 这种大跨度回退不算丢帧
            if 1 < d < 30000:
                self.seq_gap += d - 1
        self.seq_last = seq

    @property
    def count(self):
        return len(self.ch[0])


def build_row(seg, bits):
    """统计一段 -> 一行 dict。"""
    n = seg.count
    lsb_uv = 5.0 / (1 << (bits - 1)) * 1e6
    row = {
        "time": seg.t_start.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_s": round(time.monotonic() - seg.t_mono, 1),
        "points": n,
        "sec": round(n / 1000.0, 2),
        "seq_gap": seg.seq_gap,
        "temp_c": round(seg.temp / 100.0, 2) if seg.temp is not None else "",
        "humi_pct": round(seg.humi / 100.0, 2) if seg.humi is not None else "",
        "reconnects": seg.reconnects,
    }
    for c in range(CH_NUM):
        k = "ch%d" % (c + 1)
        v = seg.ch[c]
        if not v:
            row[k + "_mean"] = row[k + "_std"] = ""
            row[k + "_min"] = row[k + "_max"] = ""
            row[k + "_mv"] = ""
            continue
        s = sum(v)
        mean = s / len(v)
        # 单遍算方差: E[x^2] - E[x]^2
        ss = sum(x * x for x in v)
        var = ss / len(v) - mean * mean
        row[k + "_mean"] = round(mean, 2)
        row[k + "_std"] = round(math.sqrt(var) if var > 0 else 0.0, 2)
        row[k + "_min"] = min(v)
        row[k + "_max"] = max(v)
        row[k + "_mv"] = round(mean * lsb_uv / 1000.0, 4)
    return row


COLUMNS = ["time", "elapsed_s", "points", "sec", "seq_gap",
           "temp_c", "humi_pct", "reconnects"]
for _c in range(1, CH_NUM + 1):
    COLUMNS += ["ch%d_mean" % _c, "ch%d_std" % _c, "ch%d_min" % _c, "ch%d_max" % _c,
                "ch%d_mv" % _c]


def main():
    ap = argparse.ArgumentParser(description="信号稳定性长时间测试(每分钟一行)")
    ap.add_argument("--ip", default="172.16.1.69")
    ap.add_argument("--port", type=int, default=1030)
    ap.add_argument("--hours", type=float, default=12.0, help="总时长, 小时(默认 12)")
    ap.add_argument("--chunk-sec", type=int, default=60, help="多少秒记一行(默认 60)")
    ap.add_argument("--outdir", default=None)
    ap.add_argument("--csv-only", action="store_true",
                    help="不在控制台打印 mV 换算(CSV 里保留)")
    args = ap.parse_args()

    duration = args.hours * 3600.0
    n_rows = max(1, int(round(duration / args.chunk_sec)))
    outdir = args.outdir or ("stability_" + datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
    os.makedirs(outdir, exist_ok=True)

    log = Log(os.path.join(outdir, "run.log"))
    log("输出: %s" % os.path.abspath(outdir))
    log("计划 %.2f 小时, 每 %d 秒一行 -> 约 %d 行" % (args.hours, args.chunk_sec, n_rows))

    ver_txt, bits = probe_ver(args.ip, args.port)
    lsb_uv = 5.0 / (1 << (bits - 1)) * 1e6
    log("固件 %dbit -> 1 LSB = %.3f uV" % (bits, lsb_uv))

    with open(os.path.join(outdir, "meta.txt"), "w", encoding="utf-8-sig") as fp:
        fp.write("stability test\n")
        fp.write("start   : %s\n" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        fp.write("device  : %s:%d\n" % (args.ip, args.port))
        fp.write("hours   : %.3f   chunk_sec: %d\n" % (args.hours, args.chunk_sec))
        fp.write("bits    : %d   LSB_uV: %.4f\n" % (bits, lsb_uv))
        fp.write("frame   : 738B, header 02 01 25 41 42 43 44, 80pts/ch, 1ms/pt\n")
        fp.write("mv列    : mean * LSB_uV / 1000  (仅换算, 未做前端标定)\n")
        fp.write("\n--- ver ---\n%s\n" % (ver_txt or "(读取失败)"))

    csv_path = os.path.join(outdir, "summary.csv")
    fp_sum = open(csv_path, "w", newline="", encoding="utf-8")
    w = csv.DictWriter(fp_sum, fieldnames=COLUMNS)
    w.writeheader()
    fp_sum.flush()

    t_end = time.monotonic() + duration
    sock = None
    buf = bytearray()
    seg = Segment(1, args.chunk_sec)
    total_rows = 0
    reconnects = 0
    last_rx = time.monotonic()
    all_means = [[] for _ in range(CH_NUM)]

    def close_sock():
        nonlocal sock
        if sock is not None:
            try:
                sock.sendall(CMD_STOP)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
            sock = None

    def flush(seg):
        nonlocal total_rows
        if seg.count == 0:
            return
        row = build_row(seg, bits)
        w.writerow(row)
        fp_sum.flush()
        total_rows += 1
        for c in range(CH_NUM):
            if row["ch%d_mean" % (c + 1)] != "":
                all_means[c].append(row["ch%d_mean" % (c + 1)])
        if args.csv_only:
            log.raw("  -> row %d: %s pts=%d gap=%d"
                    % (total_rows, row["time"], row["points"], row["seq_gap"]))
        else:
            log("row %3d  %s  pts=%d gap=%d  |  %s / %s / %s (mV)"
                % (total_rows, row["time"], row["points"], row["seq_gap"],
                   row["ch1_mv"], row["ch2_mv"], row["ch3_mv"]))

    try:
        while total_rows < n_rows and time.monotonic() < t_end:
            if sock is None:
                try:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    sock.settimeout(2.0)
                    sock.connect((args.ip, args.port))
                    sock.sendall(CMD_START)
                    buf.clear()
                    last_rx = time.monotonic()
                    if reconnects:
                        log("重连成功(第 %d 次), 已重新开流" % reconnects)
                        seg.reconnects = reconnects
                except OSError as e:
                    log("连接失败(%s), 5 秒后重试" % e)
                    time.sleep(5.0)
                    continue

            # ---- 收够一行所需的点数 ----
            while seg.count < seg.target and time.monotonic() < t_end:
                try:
                    c = sock.recv(16384)
                except socket.timeout:
                    if time.monotonic() - last_rx > 15.0:
                        log("[!] 15 秒无数据, 判定断流 -> 重连")
                        close_sock()
                        reconnects += 1
                        break
                    continue
                except OSError as e:
                    log("[!] 收包异常(%s) -> 重连" % e)
                    close_sock()
                    reconnects += 1
                    break
                if not c:
                    log("[!] 对端关闭 -> 重连")
                    close_sock()
                    reconnects += 1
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
                    chs, seq, temp, humi = decode_frame(f)
                    seg.add(chs, seq)
                    seg.temp = temp
                    seg.humi = humi
                    if seg.count >= seg.target:
                        # 凑够本段的点数就立刻收手, 剩下的帧留在 buf 里给下一段,
                        # 这样每行严格是 target 个点, 不会被 recv 的批量吞并撑大。
                        break

            if sock is None:
                continue          # 刚断开: 保留已收的数据, 下一轮重连后继续

            flush(seg)
            seg = Segment(seg.index + 1, args.chunk_sec)

    except KeyboardInterrupt:
        log("收到 Ctrl-C, 停止")
    finally:
        flush(seg)
        close_sock()
        fp_sum.close()
        log("结束: 共 %d 行, 重连 %d 次" % (total_rows, reconnects))
        log("结果: %s" % os.path.abspath(csv_path))
        # 总体漂移概览
        for c in range(CH_NUM):
            v = all_means[c]
            if len(v) >= 2:
                log("CH%d 均值: 首 %.2f  末 %.2f  漂移 %.2f  极差 %.2f  (码值)"
                    % (c + 1, v[0], v[-1], v[-1] - v[0], max(v) - min(v)))
        log.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
