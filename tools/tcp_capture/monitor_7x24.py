#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DP83848 + AD7767 7x24 长期数据流监测守护脚本 (production-grade, 无第三方依赖)

用途: 长期跑, 只回答一个问题 —— **有没有丢帧 / 丢包 / 断线 / 重启**。

设计要点:
  1. 双连接:
     - 流连接 (port 1030): 发 START_STREAM, 持续收 738B 数据帧, 增量解析 (内存恒定)
     - 控制连接 (port 1030, 每条轮询新建): 发 "uptime" 文本命令。
       PC 侧无法区分"网络断线"与"板子重启", 必须靠 uptime 回退来检测重启
  2. 增量帧解析: 滚动缓冲 (cap ~2KB), 边收边切帧, 不缓存全天数据。
     帧头命中但帧尾不符 => 逐字节重找, 统计 resync (说明字节流失步)
  3. 丢帧判定: 帧内包序号 (大端 16bit, 偏移 731) 跳变 => 丢 frames
  4. 断线指数退避重连 (1/2/4/8/16/30s 封顶), 重连成功后复位退避;
     重连后不跨连接比对序号 (避免把重连缺口当丢帧)
  5. 每日日志轮转 (monitor_YYYYMMDD.log) + 每小时汇总块 + 每 N 秒心跳行
  6. stall 检测: > STALL_TIMEOUT 秒无新帧即告警 (兜底背压/链路异常)
  7. 优雅退出: SIGINT/SIGTERM -> 发 STOP_STREAM + 关连接 + flush
  8. 可选 --status-json: 周期写 JSON 快照, 供外部监控/dashboard 抓取

⚠ 客户端必须"持续快速读取":
  若本进程停顿 (例如人为 sleep/被调试器挂起), 板子的 TCP 发送缓冲会满,
  `tcp_sndbuf < 738` 会让主循环停止发包, FIFO 满后新数据点被丢弃 —— 表现为
  板子侧帧率下降。这是有序背压, 不是故障; 恢复读取后立即回到 12.5 fps。

帧结构 (与 Core/Src/tcp_echoserver.c 一致):
  0..6 帧头 | 7..726 数据(3ch x 80点 x 3B 大端24bit) | 727..730 0 |
  731..732 包序号 | 733 校验和 | 734..737 AD DA DD AA

用法:
  python3 monitor_7x24.py --ip 172.16.1.69 --hours 0
  python3 monitor_7x24.py --ip 172.16.1.69 --hours 12 --log-dir ./logs
  python3 monitor_7x24.py --ip 172.16.1.69 --hours 0 --status-json ./status.json
"""

import argparse
import json
import signal
import socket
import struct
import sys
import time
from collections import deque
from datetime import datetime
from pathlib import Path

# ===================== 帧结构常量 (与板子 tcp_echoserver.c 一致) =====================
# 2026-10-19 W3.1: 498B(16bit,480B数据) -> 738B(24bit,720B数据)
FRAME_HDR = bytes.fromhex("02012541424344")   # 帧头 7 字节 (v2: 41 42 43 44 = "ABCD")
# 未烧新固件的板子仍发 v1 帧头 31 32 33 34, 一并接受, 过渡期不会误报丢帧。
FRAME_HDRS = (FRAME_HDR, bytes.fromhex("02012531323334"))
FRAME_TAIL = bytes.fromhex("ADDADDAA")         # 帧尾 4 字节
FRAME_LEN = 738                                # 总长 7+720+11
HDR_LEN = 7
DATA_LEN = 720                                 # 3 通道 x 80 点 x 3 字节
TAIL_SEQ_OFF = 731                             # 包序号 (2B, 大端) 偏移
TAIL_CKSUM_OFF = 733                           # 校验和 (1B) 偏移
CKSUM_LEN = 733                                # 校验和覆盖前 733 字节
SEQ_BYTES = 2

# 命令 (与板子协议一致)
CMD_START = bytes.fromhex("020105000000DDAA")
CMD_STOP = bytes.fromhex("020106000000DDAA")

# 控制连接文本命令
TXT_UPTIME = b"uptime\r\n"

# ===================== 配置默认值 =====================
NOMINAL_FPS = 12.5               # 标称帧率, 用于偏离告警
DEFAULT_STALL_TIMEOUT = 5.0      # 秒: 无新帧超过此值视为 stall
DEFAULT_CTRL_INTERVAL = 60.0     # 秒: 控制连接轮询周期
DEFAULT_BACKOFF_CAP = 30.0       # 秒: 重连退避上限
DEFAULT_STATUS_INTERVAL = 60.0   # 秒: JSON 状态快照周期
DEFAULT_REPORT_INTERVAL = 60.0   # 秒: 心跳行周期
ROLL_BUF_CAP = 2048              # 滚动缓冲上限, 超出未解出帧则判定失步并重置
ITV_WINDOW = 600                 # 帧间隔统计窗口 (最近 N 帧)


# ===================== 增量帧解析器 (内存恒定) =====================
class FrameParser:
    """维护一个小滚动缓冲, 边收边切完整帧. 解析出的帧回调 on_frame(seq, cksum_ok)."""

    def __init__(self, on_frame):
        self.buf = bytearray()
        self.on_frame = on_frame
        self._search = 0
        self.resync = 0          # 帧头前出现垃圾字节的次数
        self._ack_skipped = False

    def feed(self, chunk):
        self.buf.extend(chunk)
        # ⚠ 必须先 drain 再判断容量: 一次 recv 可能进来 8192 字节 (= 11 帧),
        # 若在 drain 之前按 2KB 截断, 会直接丢掉大部分帧, 并把它误报成"丢帧"。
        if not self._ack_skipped and len(self.buf) >= 8:
            # 0x05 的 8 字节 ACK 不属于帧流, 跳过 (否则会污染 resync 计数)
            self.buf = self.buf[8:]
            self._ack_skipped = True
        self._drain()
        if len(self.buf) > ROLL_BUF_CAP:
            # drain 之后还剩这么多, 说明长时间找不到帧头 => 真失步, 只保留尾部
            del self.buf[:len(self.buf) - (HDR_LEN - 1)]
            self._search = 0
            self.resync += 1

    def _drain(self):
        n = len(self.buf)
        while True:
            pos = -1
            for h in FRAME_HDRS:                  # 取两种帧头里最靠前的那个
                p = self.buf.find(h, self._search)
                if p >= 0 and (pos < 0 or p < pos):
                    pos = p
            if pos < 0:
                keep = max(0, n - (HDR_LEN - 1))
                del self.buf[:keep]
                self._search = 0
                return
            end = pos + FRAME_LEN
            if end > len(self.buf):
                # 帧头在, 但整帧未到齐, 等更多数据
                if pos > 0:
                    del self.buf[:pos]
                self._search = 0
                return
            if self.buf[end - len(FRAME_TAIL):end] == FRAME_TAIL:
                if pos > 0:
                    self.resync += 1      # 帧头前面有垃圾数据
                seq = struct.unpack(">H", bytes(self.buf[pos + TAIL_SEQ_OFF:
                                                       pos + TAIL_SEQ_OFF + SEQ_BYTES]))[0]
                cksum_in = self.buf[pos + TAIL_CKSUM_OFF]
                cksum_calc = sum(self.buf[pos:pos + CKSUM_LEN]) & 0xFF
                self.on_frame(seq, cksum_in == cksum_calc)
                del self.buf[:end]
                self._search = 0
            else:
                # 帧头命中但帧尾不符: 候选无效, 跳 1 字节重新找
                self._search = pos + 1


# ===================== 控制连接探针 (检测重启) =====================
class ControlProbe:
    """每个轮询周期新建一条短连接, 发 uptime 命令, 解析返回值.
    用 uptime 回退 (处理 49.7 天环绕) 检测板子重启/掉电."""

    def __init__(self, ip, port, timeout=3.0):
        self.ip = ip
        self.port = port
        self.timeout = timeout

    def query_uptime_ms(self):
        """返回 (ok, uptime_ms) ; ok=False 表示连接/读超时或解析失败."""
        data = b""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(self.timeout)
            s.connect((self.ip, self.port))
            s.sendall(TXT_UPTIME)
            deadline = time.monotonic() + self.timeout
            while time.monotonic() < deadline:
                try:
                    chunk = s.recv(256)
                except socket.timeout:
                    break
                if not chunk:
                    break
                data += chunk
                if b"\r\n" in data and b"Uptime:" in data:
                    break
            s.close()
        except OSError:
            return (False, 0)
        txt = data.decode("latin-1", "ignore")
        idx = txt.find("Uptime:")
        if idx < 0:
            return (False, 0)
        sp = txt.find("ms", idx)
        if sp < 0:
            return (False, 0)
        num = txt[idx + len("Uptime:"):sp].strip()
        try:
            return (True, int(num))
        except ValueError:
            return (False, 0)


# ===================== 指标统计 =====================
class Metrics:
    def __init__(self):
        self.itv = deque(maxlen=ITV_WINDOW)   # 最近 N 个帧间隔(秒)
        self._last_ts = None
        self.reset_cumulative()
        self.reset_window()

    def reset_cumulative(self):
        self.bytes_recv = 0
        self.frames_total = 0
        self.cksum_bad = 0
        self.dropped = 0        # 序号缺口累计丢帧
        self.dups = 0
        self.reboots = 0
        self.stream_disconnects = 0
        self.control_failures = 0
        self.stall_episodes = 0
        self.last_seq = None

    def reset_window(self):
        self.w_bytes = 0
        self.w_frames = 0
        self.w_cksum_bad = 0
        self.w_dropped = 0
        self.w_dups = 0
        self.w_reboots = 0
        self.w_disconnects = 0
        self.w_ctrl_fail = 0
        self.w_stall = 0
        self.w_t0 = time.monotonic()

    def on_frame(self, seq, cksum_ok):
        now = time.monotonic()
        if self._last_ts is not None:
            d = now - self._last_ts
            if 0 < d < 10.0:
                self.itv.append(d)
        self._last_ts = now

        self.frames_total += 1
        self.w_frames += 1
        if not cksum_ok:
            self.cksum_bad += 1
            self.w_cksum_bad += 1
            return
        if self.last_seq is None:
            self.last_seq = seq
            return
        diff = (seq - self.last_seq) & 0xFFFF
        if diff == 0:
            self.dups += 1
            self.w_dups += 1
        elif diff > 1:
            self.dropped += diff - 1
            self.w_dropped += diff - 1
        self.last_seq = seq

    # ---- 派生指标 ----
    def window_rate(self):
        el = max(1e-6, time.monotonic() - self.w_t0)
        return self.w_frames / el

    def window_loss_pct(self):
        tot = self.w_frames + self.w_dropped
        return (100.0 * self.w_dropped / tot) if tot else 0.0

    def itv_stats(self):
        if not self.itv:
            return (0.0, 0.0, 0.0, 0.0)
        a = sorted(self.itv)
        n = len(a)
        mean = sum(a) / n * 1000.0
        p50 = a[n // 2] * 1000.0
        p99 = a[min(n - 1, int(n * 0.99))] * 1000.0
        return (mean, p50, p99, a[-1] * 1000.0)


# ===================== 日志 =====================
class DailyLogger:
    def __init__(self, log_dir, tag="monitor"):
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.tag = tag
        self.fh = None
        self.cur_date = None

    def _ensure(self):
        d = datetime.now().strftime("%Y%m%d")
        if d != self.cur_date:
            if self.fh:
                self.fh.close()
            self.cur_date = d
            self.fh = open(self.log_dir / f"{self.tag}_{d}.log", "a", encoding="utf-8", buffering=1)

    def log(self, msg):
        self._ensure()
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {msg}"
        print(line, flush=True)
        if self.fh:
            self.fh.write(line + "\n")

    def close(self):
        if self.fh:
            self.fh.close()
            self.fh = None


# ===================== 主监测器 =====================
class Monitor:
    def __init__(self, args):
        self.ip = args.ip
        self.port = args.port
        self.max_hours = args.hours
        self.stall_timeout = args.stall_timeout
        self.ctrl_interval = args.ctrl_interval
        self.backoff_cap = args.backoff_cap
        self.status_json = args.status_json
        self.status_interval = args.status_interval
        self.report_interval = args.report_interval

        self.logger = DailyLogger(args.log_dir, tag="monitor")
        self.metrics = Metrics()
        self.parser = FrameParser(self._on_frame)
        self.probe = ControlProbe(self.ip, self.port, timeout=3.0)

        self.running = True
        self.sock = None
        self.last_frame_ts = time.monotonic()
        self.last_ctrl_ts = 0.0
        self.last_status_ts = 0.0
        self.last_report_ts = 0.0
        self.last_uptime = None
        self.in_stall = False
        self.cur_hour = datetime.now().hour
        self.start_ts = time.monotonic()
        self.backoff = 1.0

    def _install_signals(self):
        def _h(signum, frame):
            self.logger.log(f"SIGNAL {signum} received, shutting down gracefully...")
            self.running = False
        signal.signal(signal.SIGINT, _h)
        signal.signal(signal.SIGTERM, _h)

    def _connect_stream(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.settimeout(1.0)
        self.sock.connect((self.ip, self.port))
        self.sock.sendall(CMD_START)
        self.last_frame_ts = time.monotonic()
        self.metrics.last_seq = None    # 重连后不跨连接比对序号
        self.metrics._last_ts = None
        # 窗口计时从"连上并启流"开始, 否则建链那 1 秒会摊薄窗口速率
        self.metrics.w_t0 = time.monotonic()
        self.logger.log(f"[connect] stream connected to {self.ip}:{self.port}, "
                        f"START_STREAM sent (expect {FRAME_LEN}B @ {NOMINAL_FPS} fps)")

    def _close_stream(self, reason=""):
        if self.sock is not None:
            try:
                self.sock.sendall(CMD_STOP)
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        if reason:
            self.logger.log(f"[stream] closed ({reason})")

    def _on_frame(self, seq, cksum_ok):
        self.metrics.on_frame(seq, cksum_ok)
        self.last_frame_ts = time.monotonic()
        if self.in_stall:
            self.in_stall = False
            self.logger.log(f"[stall] RECOVERED, seq={seq}")

    def _do_ctrl_poll(self):
        ok, uptime = self.probe.query_uptime_ms()
        if not ok:
            self.metrics.control_failures += 1
            self.metrics.w_ctrl_fail += 1
            self.logger.log("[ctrl] probe FAILED (connection/timeout/parse)")
            return
        if self.last_uptime is not None:
            delta = (uptime - self.last_uptime) & 0xFFFFFFFF
            if delta > 0x80000000:      # 大幅回退 => 重启 (而非 49.7 天环绕)
                self.metrics.reboots += 1
                self.metrics.w_reboots += 1
                self.logger.log(f"[REBOOT] detected! uptime {self.last_uptime}ms -> {uptime}ms")
        elif self.metrics.stream_disconnects > 0 and uptime < 60000:
            self.metrics.reboots += 1
            self.metrics.w_reboots += 1
            self.logger.log(f"[REBOOT] suspected after disconnect (uptime={uptime}ms)")
        self.last_uptime = uptime
        self.logger.log(f"[ctrl] uptime={uptime}ms, frames_total={self.metrics.frames_total}, "
                        f"dropped={self.metrics.dropped}")

    def _heartbeat(self):
        """每 report_interval 打一行: 速率 / 丢包率 / 间隔统计 —— 长期跑就看这一行.

        判据以 p50 间隔为准 (目标 80.00 ms): 平均值会被断线/启动/背压摊薄,
        p50 只反映"正常相邻两帧"的节拍, 最适合判"帧率是否漂了".
        """
        m = self.metrics
        fps = m.window_rate()
        mean, p50, p99, mx = m.itv_stats()
        nominal_itv = 1000.0 / NOMINAL_FPS if NOMINAL_FPS else 0.0
        dev = ((p50 / nominal_itv - 1.0) * 100.0) if p50 and nominal_itv else 0.0
        flag = ""
        if abs(dev) > 2.0:
            flag = "  <-- P50 INTERVAL OFF (>2%%)"
        self.logger.log(
            "[hb] fps=%.2f loss=%.4f%% cksum_bad=%d dups=%d resync=%d "
            "itv mean=%.2f p50=%.2f(%+.1f%%) p99=%.2f max=%.2f ms%s"
            % (fps, m.window_loss_pct(), m.w_cksum_bad, m.w_dups, self.parser.resync,
               mean, p50, dev, p99, mx, flag))

    def _hourly_summary(self):
        m = self.metrics
        h = datetime.now().strftime("%Y-%m-%d %H:00")
        mean, p50, p99, mx = m.itv_stats()
        block = (
            f"\n===== HOURLY SUMMARY {h} =====\n"
            f"  frames        : {m.w_frames} (~{m.window_rate():.2f}/s, nominal {NOMINAL_FPS})\n"
            f"  frame loss    : {m.w_dropped} ({m.window_loss_pct():.4f}%)\n"
            f"  cksum errors  : {m.w_cksum_bad}\n"
            f"  dups          : {m.w_dups}\n"
            f"  resync        : {self.parser.resync}\n"
            f"  interval ms   : mean={mean:.2f} p50={p50:.2f} p99={p99:.2f} max={mx:.2f}\n"
            f"  reboots       : {m.w_reboots}\n"
            f"  stream disc.  : {m.w_disconnects}\n"
            f"  ctrl failures : {m.w_ctrl_fail}\n"
            f"  stalls        : {m.w_stall}\n"
            f"  --- cumulative ---\n"
            f"  frames        : {m.frames_total}\n"
            f"  dropped total : {m.dropped}\n"
            f"  reboots total : {m.reboots}\n"
            f"==============================\n"
        )
        self.logger.log(block)
        m.itv.clear()
        m.reset_window()

    def _write_status_json(self):
        if not self.status_json:
            return
        m = self.metrics
        mean, p50, p99, mx = m.itv_stats()
        snap = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "ip": self.ip,
            "uptime_s": (time.monotonic() - self.start_ts),
            "stream_connected": self.sock is not None,
            "last_uptime_ms": self.last_uptime,
            "frames_total": m.frames_total,
            "frames_window": m.w_frames,
            "fps_window": round(m.window_rate(), 3),
            "loss_pct_window": round(m.window_loss_pct(), 5),
            "itv_mean_ms": round(mean, 3),
            "itv_p99_ms": round(p99, 3),
            "itv_max_ms": round(mx, 3),
            "cksum_bad": m.cksum_bad,
            "dropped": m.dropped,
            "dups": m.dups,
            "resync": self.parser.resync,
            "reboots": m.reboots,
            "stream_disconnects": m.stream_disconnects,
            "control_failures": m.control_failures,
            "stall_episodes": m.stall_episodes,
            "in_stall": self.in_stall,
            "backoff_s": self.backoff,
        }
        try:
            Path(self.status_json).write_text(json.dumps(snap, indent=2), encoding="utf-8")
        except OSError as e:
            self.logger.log(f"[status] write json failed: {e}")

    def run(self):
        self._install_signals()
        self.logger.log(f"===== 7x24 monitor start: target {self.ip}:{self.port}, "
                        f"max_hours={self.max_hours}, frame={FRAME_LEN}B =====")
        while self.running:
            if self.max_hours > 0 and (time.monotonic() - self.start_ts) > self.max_hours * 3600:
                self.logger.log("[exit] reached max_hours, stopping")
                break

            if self.sock is None:
                try:
                    self._connect_stream()
                    self.backoff = 1.0
                except OSError as e:
                    self.metrics.stream_disconnects += 1
                    self.metrics.w_disconnects += 1
                    self.logger.log(f"[stream] connect FAILED: {e}, retry in {self.backoff:.0f}s")
                    time.sleep(self.backoff)
                    self.backoff = min(self.backoff * 2, self.backoff_cap)
                    continue

            try:
                chunk = self.sock.recv(8192)
            except socket.timeout:
                chunk = b""
            except OSError as e:
                self.logger.log(f"[stream] recv error: {e}")
                self._close_stream("recv error")
                self.metrics.stream_disconnects += 1
                self.metrics.w_disconnects += 1
                time.sleep(self.backoff)
                self.backoff = min(self.backoff * 2, self.backoff_cap)
                continue

            if chunk == b"":
                self.logger.log("[stream] peer closed")
                self._close_stream("peer closed")
                self.metrics.stream_disconnects += 1
                self.metrics.w_disconnects += 1
                time.sleep(self.backoff)
                self.backoff = min(self.backoff * 2, self.backoff_cap)
                continue

            self.metrics.bytes_recv += len(chunk)
            self.metrics.w_bytes += len(chunk)
            self.parser.feed(chunk)

            now = time.monotonic()

            if (now - self.last_frame_ts) > self.stall_timeout:
                if not self.in_stall:
                    self.in_stall = True
                    self.metrics.stall_episodes += 1
                    self.metrics.w_stall += 1
                    self.logger.log(f"[stall] NO FRAME for >{self.stall_timeout:.0f}s "
                                    f"(possible backpressure/link issue)")

            if (now - self.last_ctrl_ts) >= self.ctrl_interval:
                self.last_ctrl_ts = now
                self._do_ctrl_poll()

            if (now - self.last_report_ts) >= self.report_interval:
                self.last_report_ts = now
                self._heartbeat()

            if datetime.now().hour != self.cur_hour:
                self.cur_hour = datetime.now().hour
                self._hourly_summary()

            if self.status_json and (now - self.last_status_ts) >= self.status_interval:
                self.last_status_ts = now
                self._write_status_json()

        self._close_stream("shutdown")
        self._hourly_summary()
        self._write_status_json()
        self.logger.log("===== 7x24 monitor stopped =====")
        self.logger.close()


# ===================== 入口 =====================
def main():
    p = argparse.ArgumentParser(description="DP83848 + AD7767 738B 数据流长期丢包监测")
    p.add_argument("--ip", default="172.16.1.69")
    p.add_argument("--port", type=int, default=1030)
    p.add_argument("--hours", type=float, default=0.0,
                   help="最大运行小时数, 0=无限 (直到被信号终止)")
    p.add_argument("--log-dir", default="./logs")
    p.add_argument("--stall-timeout", type=float, default=DEFAULT_STALL_TIMEOUT)
    p.add_argument("--ctrl-interval", type=float, default=DEFAULT_CTRL_INTERVAL)
    p.add_argument("--report-interval", type=float, default=DEFAULT_REPORT_INTERVAL,
                   help="心跳行周期(秒), 长期跑主要看这一行")
    p.add_argument("--backoff-cap", type=float, default=DEFAULT_BACKOFF_CAP,
                   help="断线重连退避上限(秒)")
    p.add_argument("--status-json", default=None,
                   help="可选: 周期写 JSON 状态快照的路径, 供外部监控抓取")
    p.add_argument("--status-interval", type=float, default=DEFAULT_STATUS_INTERVAL,
                   help="JSON 状态快照写入周期(秒)")
    args = p.parse_args()

    Monitor(args).run()


if __name__ == "__main__":
    main()
