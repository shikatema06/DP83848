#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AD7767 长期数据监测（默认不限时，每分钟记录一行）

设计目标: 在**没有安装 Python 的电脑**上长期无人值守运行。
打包成单文件 exe 后双击即可（不需要任何参数），默认在 exe 同目录下建 data\\ 存放结果。

数据行为:
  每 60 秒把该分钟的三路统计写一行到 summary.csv
    - ch*_mean / ch*_std / ch*_min / ch*_max  原始码值(整数, 无小数点)
    - temp_x100 / humi_x100  温湿度*100 的整数(如 3569 = 35.69C)
    - points 该分钟实际点数(60000 表示完整)
    - lost_pts 该分钟丢掉的点数(= chunk_sec*1000 - points)
    - seq_gap 该分钟丢帧数(按帧序号; 重连损失不计入)
    - degen 某通道全 0 的退化帧数
    - reconnects 累计重连次数
  两周约 20160 行, 磁盘占用约 3 MB。

  另有 link_events.log: 每次断流/收包异常/对端关闭/重连各一行,
  记录时间、事件类型、断开持续秒数, 用于事后定位"哪段时间链路出过问题"。

为长期运行做的防护:
  * 掉线/断流自动重连, 重连后自动重发 0x05 重新开流
  * summary.csv 以**追加**方式写, 重启不会覆盖历史(靠 session 列区分)
  * 丢弃"某通道 80 点全 0"的退化帧(固件降级模式会填 0, 会污染统计)
  * 日志按天切分, 不会长出巨无霸文件
  * heartbeat.txt 每行刷新一次, 时间停住就说明进程挂了
  * 任何异常都记日志后继续, 不退出
  * 内存不随运行时长增长(每行写完即释放)

用法(打包后):
    AD7767_Logger.exe                          # 默认: 172.16.1.69:1030, 每 60 秒一行, 无限期
    AD7767_Logger.exe --ip 172.16.1.70
    AD7767_Logger.exe --chunk-sec 30
    AD7767_Logger.exe --days 14                # 只跑 14 天
    AD7767_Logger.exe --outdir D:\\data_2026
"""

import argparse
import csv
import datetime
import os
import socket
import sys
import time
import traceback

FRAME_LEN = 738
HDR = bytes.fromhex("02012541424344")
HDR_LEGACY = bytes.fromhex("02012531323334")
PTS_PER_CH = 80
CH_NUM = 3
CMD_START = bytes.fromhex("020105000000DDAA")
CMD_STOP = bytes.fromhex("020106000000DDAA")

STALL_S = 10.0          # 这么久没有新帧才算真断流
RETRY_S = 5.0           # 连接失败后的重试间隔
HEARTBEAT_S = 60.0      # 心跳文件刷新间隔


def now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Logger:
    """按天切分的日志。"""

    def __init__(self, outdir):
        self.dir = outdir
        self.day = None
        self.fp = None

    def _roll(self):
        d = datetime.date.today().isoformat()
        if d != self.day:
            if self.fp:
                self.fp.close()
            self.day = d
            self.fp = open(os.path.join(self.dir, "run_%s.log" % d), "a", encoding="utf-8-sig")

    def __call__(self, msg):
        try:
            self._roll()
            line = "[%s] %s" % (now_str(), msg)
            print(line, flush=True)
            self.fp.write(line + "\n")
            self.fp.flush()
        except Exception:
            pass        # 日志失败绝不能影响采集

    def close(self):
        try:
            if self.fp:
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


def probe_bits(ip, port):
    """从 ver 读位宽。冒号后有空格, 必须 lstrip。读不到按 24bit。"""
    try:
        txt = ask_text(ip, port, "ver\r\n")
    except OSError:
        return 24, None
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
    return bits, txt.strip()


def stats(v):
    n = len(v)
    s = sum(v)
    ss = sum(x * x for x in v)
    mean = s / n
    var = ss / n - mean * mean
    return mean, (var ** 0.5 if var > 0 else 0.0), min(v), max(v)


COLUMNS = ["session", "row", "time", "points", "lost_pts", "seq_gap", "degen",
           "reconnects", "temp_x100", "humi_x100"]
for _c in range(1, CH_NUM + 1):
    COLUMNS += ["ch%d_mean" % _c, "ch%d_std" % _c, "ch%d_min" % _c, "ch%d_max" % _c]


def ensure_csv(path):
    """不存在就建表头; 存在就沿用。返回是否需要写表头。"""
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return False
    return True


def main():
    ap = argparse.ArgumentParser(description="AD7767 长期数据监测 (每分钟一行)")
    ap.add_argument("--ip", default="172.16.1.69")
    ap.add_argument("--port", type=int, default=1030)
    ap.add_argument("--chunk-sec", type=int, default=60)
    ap.add_argument("--days", type=float, default=0.0, help="0 或不填 = 不限时")
    ap.add_argument("--outdir", default=None, help="默认在程序同目录下建 data")
    args = ap.parse_args()

    # exe 双击运行时的默认目录: 程序所在目录\data
    base = os.path.dirname(os.path.abspath(sys.argv[0] if getattr(sys, "frozen", False) else __file__))
    outdir = args.outdir or os.path.join(base, "data")
    try:
        os.makedirs(outdir, exist_ok=True)
    except OSError as e:
        print("无法创建输出目录 %s: %s" % (outdir, e))
        return 2

    log = Logger(outdir)
    session = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path = os.path.join(outdir, "summary.csv")
    hb_path = os.path.join(outdir, "heartbeat.txt")

    log("=" * 62)
    log("AD7767 长期监测启动  session=%s" % session)
    log("目标 %s:%d   每 %d 秒一行   时长 %s"
        % (args.ip, args.port, args.chunk_sec,
           ("%.1f 天" % args.days) if args.days > 0 else "不限"))
    log("输出 %s" % os.path.abspath(outdir))

    bits, ver = probe_bits(args.ip, args.port)
    log("固件 %dbit (数据为原始码值整数, 不做电压换算)" % bits)

    need_header = ensure_csv(csv_path)
    fp_sum = open(csv_path, "a", newline="", encoding="utf-8-sig")
    w = csv.DictWriter(fp_sum, fieldnames=COLUMNS)
    if need_header:
        w.writeheader()
        fp_sum.flush()

    # 链路事件日志: 断流 / 收包异常 / 对端关闭 / 重连, 带时间戳与持续时长
    link_path = os.path.join(outdir, "link_events.log")
    link_need_hdr = ensure_csv(link_path)
    fp_link = open(link_path, "a", newline="", encoding="utf-8-sig")
    link_w = csv.writer(fp_link)
    if link_need_hdr:
        link_w.writerow(["time", "event", "duration_s", "session", "detail"])
        fp_link.flush()

    # 元信息
    meta = os.path.join(outdir, "meta.txt")
    if not os.path.exists(meta):
        with open(meta, "w", encoding="utf-8-sig") as fp:
            fp.write("AD7767 long-term monitor\n")
            fp.write("frame  : 738B, header 02 01 25 41 42 43 44, 80pts/ch, 1ms/pt\n")
            fp.write("bits   : %d  (仅供参考; 全部数据为原始码值整数, 未做电压换算)\n" % bits)
            fp.write("columns: ch*_mean/std/min/max 均为整数码值\n")
            fp.write("        temp_x100 = 温度*100 (例 3569 = 35.69C), humi_x100 同理\n")
            fp.write("note   : points=chunk_sec*1000 表示该分钟完整\n")
            fp.write("\n链路监测列:\n")
            fp.write("  lost_pts  : 该分钟丢掉的点数 = chunk_sec*1000 - points\n")
            fp.write("  seq_gap   : 该分钟按帧序号算出的丢帧数(1 帧 = 80 点);\n")
            fp.write("              断线重连造成的损失不计入此列, 只体现在 lost_pts\n")
            fp.write("  degen     : 某通道 80 点全 0 的退化帧数(该路当时没数据), 整帧已丢弃\n")
            fp.write("  reconnects: 本 session 累计重连次数\n")
            fp.write("断流/重连的**时间与持续时长**见同目录 link_events.log\n")
            fp.write("\n--- ver ---\n%s\n" % (ver or "(读取失败)"))

    target = args.chunk_sec * 1000
    t_end = (time.monotonic() + args.days * 86400.0) if args.days > 0 else None

    sock = None
    buf = bytearray()
    total_rows = 0
    session_reconnects = 0
    last_hb = 0.0
    disconn_t = None        # 本次断链起始时刻, 用于算断开持续时长

    # 当前这一分钟的累积
    ch = [[], [], []]
    seg_start = now_str()
    seg_t0 = time.monotonic()
    seg_gap = 0
    seg_degen = 0
    seg_temp = None
    seg_humi = None
    prev_seq = None

    def heartbeat(extra=""):
        nonlocal last_hb
        t = time.monotonic()
        if t - last_hb < HEARTBEAT_S:
            return
        last_hb = t
        try:
            with open(hb_path, "w", encoding="utf-8-sig") as fp:
                fp.write("last_alive : %s\n" % now_str())
                fp.write("session    : %s\n" % session)
                fp.write("rows       : %d\n" % total_rows)
                fp.write("reconnects : %d\n" % session_reconnects)
                fp.write("pending_pts: %d / %d\n" % (len(ch[0]), target))
                fp.write("%s\n" % extra)
        except Exception:
            pass

    def link_event(kind, detail="", dur=None):
        """记一条链路事件。任何异常都不影响采集。"""
        try:
            link_w.writerow([now_str(), kind,
                             ("%.1f" % dur) if dur is not None else "",
                             session, detail])
            fp_link.flush()
        except Exception:
            pass

    def reset_seg():
        nonlocal ch, seg_start, seg_t0, seg_gap, seg_degen, seg_temp, seg_humi, prev_seq
        ch = [[], [], []]
        seg_start = now_str()
        seg_t0 = time.monotonic()
        seg_gap = 0
        seg_degen = 0
        seg_temp = None
        seg_humi = None
        prev_seq = None

    def flush_seg():
        """把当前这段写成一行。点数不足也写(用 points 列标明)。"""
        nonlocal total_rows
        n = len(ch[0])
        if n == 0:
            reset_seg()
            return
        row = {
            "session": session,
            "row": total_rows + 1,
            "time": seg_start,
            "points": n,
            # 该分钟丢掉的点数(名义点数 - 实收点数), 比 seq_gap 更直观
            "lost_pts": max(0, target - n),
            "seq_gap": seg_gap,
            # 某通道 80 点全 0 的退化帧数(该路当时没数据)
            "degen": seg_degen,
            "reconnects": session_reconnects,
            # 温湿度按协议原样输出(0.01 单位), 保持纯整数不丢精度
            "temp_x100": seg_temp if seg_temp is not None else "",
            "humi_x100": seg_humi if seg_humi is not None else "",
        }
        for k in range(CH_NUM):
            m, sd, mn, mx = stats(ch[k])
            row["ch%d_mean" % (k + 1)] = int(round(m))
            row["ch%d_std" % (k + 1)] = int(round(sd))
            row["ch%d_min" % (k + 1)] = mn
            row["ch%d_max" % (k + 1)] = mx
        try:
            w.writerow(row)
            fp_sum.flush()
            total_rows += 1
            flag = "" if n >= target else "  <-- 点数不足"
            log("row %d  %s  pts=%d gap=%d degen=%d%s"
                % (total_rows, row["time"], n, seg_gap, seg_degen, flag))
        except Exception:
            log("[!] 写 CSV 失败:\n" + traceback.format_exc())
        reset_seg()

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

    log("开始采集 (Ctrl-C 停止)")
    heartbeat("state      : started")
    try:
        while True:
            if t_end is not None and time.monotonic() >= t_end:
                log("到达设定时长, 正常结束")
                break

            # ---- 连接 ----
            if sock is None:
                try:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    sock.settimeout(1.0)
                    sock.connect((args.ip, args.port))
                    sock.sendall(CMD_START)
                    buf.clear()
                    log("已连接并开流")
                    if disconn_t is not None:
                        link_event("reconnect_ok", "stream restarted",
                                   time.monotonic() - disconn_t)
                        disconn_t = None
                except OSError as e:
                    if sock is not None:
                        try:
                            sock.close()
                        except OSError:
                            pass
                        sock = None
                    log("连接失败(%s), %.0f 秒后重试" % (e, RETRY_S))
                    # 一次断链只记一条, 否则板子一直不在会刷满日志
                    if disconn_t is None:
                        disconn_t = time.monotonic()
                        link_event("connect_fail", str(e))
                    heartbeat("state      : connecting")
                    time.sleep(RETRY_S)
                    continue

            # ---- 收这一分钟 ----
            last_rx = time.monotonic()
            try:
                while len(ch[0]) < target:
                    if t_end is not None and time.monotonic() >= t_end:
                        break
                    try:
                        c = sock.recv(16384)
                    except socket.timeout:
                        if (time.monotonic() - last_rx) > STALL_S:
                            dur = time.monotonic() - last_rx
                            log("[!] %.0f 秒无数据 -> 重连" % dur)
                            if disconn_t is None:
                                disconn_t = time.monotonic()
                            link_event("stall", "no frame for %.1fs" % dur, dur)
                            close_sock()
                            session_reconnects += 1
                            break
                        heartbeat()
                        continue
                    except OSError as e:
                        log("[!] 收包异常(%s) -> 重连" % e)
                        if disconn_t is None:
                            disconn_t = time.monotonic()
                        link_event("recv_error", str(e))
                        close_sock()
                        session_reconnects += 1
                        break
                    if not c:
                        log("[!] 对端关闭 -> 重连")
                        if disconn_t is None:
                            disconn_t = time.monotonic()
                        link_event("peer_closed", "FIN received")
                        close_sock()
                        session_reconnects += 1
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

                        # 某通道 80 点全 0 = 该路当时没数据, 整帧丢弃
                        degen = False
                        for k in range(CH_NUM):
                            b = 7 + k * 240
                            if not any(f[b:b + 240]):
                                degen = True
                                break
                        if degen:
                            seg_degen += 1
                            continue

                        seq = (f[731] << 8) | f[732]
                        if prev_seq is not None:
                            d = (seq - prev_seq) & 0xFFFF
                            if 1 < d < 30000:
                                seg_gap += d - 1
                        prev_seq = seq

                        seg_temp = int.from_bytes(f[727:729], "big", signed=True)
                        seg_humi = int.from_bytes(f[729:731], "big", signed=False)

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
            except Exception:
                log("[!] 采集循环异常:\n" + traceback.format_exc())
                close_sock()
                time.sleep(1.0)

            if sock is None:
                continue        # 刚断开: 保留已收点数, 重连后继续凑这一分钟

            flush_seg()

    except KeyboardInterrupt:
        log("收到 Ctrl-C")
    finally:
        flush_seg()
        close_sock()
        try:
            fp_sum.close()
        except Exception:
            pass
        try:
            fp_link.close()
        except Exception:
            pass
        log("结束: session=%s 共 %d 行, 重连 %d 次" % (session, total_rows, session_reconnects))
        log("结果 %s" % os.path.abspath(csv_path))
        log.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        # exe 模式下不要让窗口一闪而过, 把异常留在日志里
        try:
            print(traceback.format_exc())
            input("按回车退出...")
        except Exception:
            pass
        sys.exit(1)
