#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""霍尔输入端 (MCU_IN1 = PF15) 验证工具 —— 只读，不驱动 MCU_OUT1/PG0。

原理图通路 (三探头高精度版本 Sheet 9)：
    J11 IN_FROM_Huoer -> R180 3.3k / R182 1k / C186 100nF
      -> U38 ACPL-217 (1=ANODE 2=CATHODE 4=COLLECTOR 3=EMITTER)
      -> R181 10K 上拉 +3V3 / R79 0Ω
      -> MCU_IN1 = PF15

三个子命令：
  static : 连续读 N 次 'hall'，看电平是否稳定、ISR 是否活着 (tick 在涨)
       python hall_verify.py static --ip 172.16.1.69 --count 5
  edges  : 'hall reset' -> 提示做一次动作 -> 等 N 秒 -> 读增量 -> 判 PASS/FAIL
       python hall_verify.py edges --ip 172.16.1.69 --wait 10
  wave   : 连续方波输入（信号源模拟霍尔）-> 反推频率/占空比/周期抖动/采样率
       python hall_verify.py wave --ip 172.16.1.69 --duration 10 --expect 1.0

判据 (edges)：
  edges +0                -> FAIL  输入侧无响应：24V 未接 / 光耦未导通 / 跳线断 / 上拉方向冲突
  edges +1                -> PASS  单方向动作（如触点闭合后保持），只记一次
  edges +2 (1 升 + 1 降)  -> PASS  靠近 + 离开，两个方向都跟上，且电平回到原值
  edges >= +3 或升降不配对 -> WARN  抖动或重复计数：查触点弹跳、干扰、地接错
  其余 (电平不动但 tick 在涨) 与 +0 同义，另外提示用 'hall pull' 排查。

极性说明：本工具不假设 U38 高有效还是低有效，只报告 last edge 方向与电平。
真正判定"动作时读到 0 还是 1"要靠现场对照（磁铁靠近/离开）记一次。
"""

import argparse
import csv
import re
import socket
import sys
import time
from pathlib import Path

DEFAULT_IP = "172.16.1.69"
DEFAULT_PORT = 1030


# --------------------------------------------------------------------------
# TCP 文本命令
# --------------------------------------------------------------------------
class HallClient:
    def __init__(self, ip, port=DEFAULT_PORT, idle=0.4):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.settimeout(5.0)
        self.sock.connect((ip, port))
        self.idle = idle
        self.last_send = 0.0

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def cmd(self, text):
        """发一条文本命令，收集回应（直到 idle 超时无新数据）。

        last_send 记录"命令发出"的时刻。测 tick 速率必须用它做分母，
        不能用 cmd() 返回时刻 —— cmd 内部还要等 idle 超时(0.4s)，
        那段等待会把速率算低 20%（实测 5000Hz 会被算成 6048 或 4100）。
        """
        self.last_send = time.monotonic()
        self.sock.sendall((text + "\r\n").encode("ascii"))
        self.sock.settimeout(self.idle)
        buf = bytearray()
        while True:
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > 16384:        # 防御：固件不该回这么多
                break
        return buf.decode("ascii", "replace")


# --------------------------------------------------------------------------
# 解析固件 hall 响应
# --------------------------------------------------------------------------
RE_SAMPLING = re.compile(r"(RUN|STOP)\s+tick=(\d+)\s+\(5kHz\)\s+win=(\d+)ms\s+steady=(\d+)ms")
RE_LEVEL = re.compile(r"level\s*:\s*(\d)\s+last edge:\s*(.+)$")
RE_EDGES = re.compile(r"edges\s*:\s*(\d+)\s+\(rise\s+(\d+)\s*/\s*fall\s+(\d+)\)\s+bounce\(<20ms\)=(\d+)")
RE_HILO = re.compile(r"hi\s*/\s*lo\s*:\s*(\d+)ms\s*/\s*(\d+)ms\s+\(min\s+(\d+)\s*/\s*(\d+)\s+max\s+(\d+)\s*/\s*(\d+)\)")
RE_GAP = re.compile(r"gap\s*:\s*min\s+(\d+)ms\s+max\s+(\d+)ms\s+duty\s+(\d+\.\d)%")


def parse_hall(text):
    """把 hall 响应解析成 dict；缺字段的项为 None（版本不匹配时能看出来）。"""
    out = {
        "running": None, "tick": None, "win_ms": None, "steady_ms": None,
        "level": None, "last_edge": None,
        "edges": None, "rise": None, "fall": None, "bounce": None,
        "hi_ms": None, "lo_ms": None,
        "hi_min": None, "lo_min": None, "hi_max": None, "lo_max": None,
        "gap_min": None, "gap_max": None, "duty": None,
        "verdict": None,
    }

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue

        m = RE_SAMPLING.search(line)
        if m:
            out["running"] = (m.group(1) == "RUN")
            out["tick"] = int(m.group(2))
            out["win_ms"] = int(m.group(3))
            out["steady_ms"] = int(m.group(4))
            continue

        m = RE_LEVEL.search(line)
        if m:
            out["level"] = int(m.group(1))
            out["last_edge"] = m.group(2).strip()
            continue

        m = RE_EDGES.search(line)
        if m:
            out["edges"] = int(m.group(1))
            out["rise"] = int(m.group(2))
            out["fall"] = int(m.group(3))
            out["bounce"] = int(m.group(4))
            continue

        m = RE_HILO.search(line)
        if m:
            out["hi_ms"] = int(m.group(1))
            out["lo_ms"] = int(m.group(2))
            out["hi_min"] = int(m.group(3))
            out["lo_min"] = int(m.group(4))
            out["hi_max"] = int(m.group(5))
            out["lo_max"] = int(m.group(6))
            continue

        m = RE_GAP.search(line)
        if m:
            out["gap_min"] = int(m.group(1))
            out["gap_max"] = int(m.group(2))
            out["duty"] = float(m.group(3))
            continue

        if line.startswith("verdict"):
            out["verdict"] = line.split(":", 1)[-1].strip()

    return out


# --------------------------------------------------------------------------
# 子命令
# --------------------------------------------------------------------------
def cmd_static(args):
    cli = HallClient(args.ip, args.port)
    print("[static] connected to {}:{}, reading 'hall' x{} every {:.1f}s".format(
        args.ip, args.port, args.count, args.interval))

    rows = []
    try:
        for i in range(args.count):
            st = parse_hall(cli.cmd("hall"))
            if st["level"] is None:
                print("[static] unexpected reply (no 'level' line):")
                print(cli.cmd("hall"))
                return 1
            rows.append(st)
            print("  [{}/{}] level={} edges={} tick={} steady={}ms  {}".format(
                i + 1, args.count, st["level"], st["edges"], st["tick"],
                st["steady_ms"], st["verdict"]))
            if i + 1 < args.count:
                time.sleep(args.interval)
    finally:
        cli.close()

    levels = {r["level"] for r in rows}
    t0, t1 = rows[0]["tick"], rows[-1]["tick"]
    print("\n[static] result")
    print("  level set      : {}  ({})".format(
        sorted(levels), "STABLE" if len(levels) == 1 else "CHANGING"))
    print("  tick delta     : {} ({} ms of 5 kHz sampling)".format(
        t1 - t0, (t1 - t0) // 5))
    print("  edges delta    : {}".format(rows[-1]["edges"] - rows[0]["edges"]))
    if len(levels) > 1:
        print("  note           : level moved during the window - either the sensor"
              " was operated, or the input is floating/noisy.")
    if t1 == t0:
        print("  !! tick did NOT advance -> sampling is not running"
              " (check 'hall on', and that the firmware has hall support)")
    return 0


def cmd_edges(args):
    cli = HallClient(args.ip, args.port)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    out_path = Path(args.out) if args.out else Path("hall_edges_{}.csv".format(stamp))

    print("[edges] connected to {}:{}".format(args.ip, args.port))
    try:
        # 先确保采样在跑（幂等），再清零
        cli.cmd("hall on")
        cli.cmd("hall reset")
        base = parse_hall(cli.cmd("hall"))
        if base["edges"] is None:
            print("[edges] unexpected reply to 'hall' - firmware may lack hall support:")
            print(cli.cmd("hall"))
            return 1

        print("  baseline: level={} edges=0 (counters cleared)".format(base["level"]))
        print("  >>> now do ONE action on the hall sensor (magnet close/open, or")
        print("      inject 24V/GND through R180 3.3k) <<<")
        for left in range(int(args.wait), 0, -1):
            print("  waiting... {}s ".format(left), end="\r", flush=True)
            time.sleep(1.0)
        print("  " + " " * 30, end="\r")

        st = parse_hall(cli.cmd("hall"))
    finally:
        cli.close()

    d_edge = (st["edges"] or 0) - (base["edges"] or 0)
    d_rise = (st["rise"] or 0) - (base["rise"] or 0)
    d_fall = (st["fall"] or 0) - (base["fall"] or 0)

    print("[edges] after action")
    print("  level          : {}   last edge: {}".format(st["level"], st["last_edge"]))
    print("  edges delta    : {}   (rise +{} / fall +{})".format(d_edge, d_rise, d_fall))
    print("  bounce         : {}".format(st["bounce"]))
    print("  hi / lo        : {}ms / {}ms".format(st["hi_ms"], st["lo_ms"]))
    print("  window         : {}ms, steady {}ms".format(st["win_ms"], st["steady_ms"]))

    # "一次动作"有两种合理解释，判据必须都接受，否则会把正常结果误判成抖动：
    #   单方向动作（触点闭合后保持）      -> 1 个沿
    #   靠近 + 离开（磁铁来回）           -> 2 个沿，且 rise/fall 各 +1
    # 只有"3 个以上"或"rise/fall 明显不配对"才是真抖动/干扰。
    balanced = (d_edge == 2) and (abs(d_rise - d_fall) <= 1)

    if d_edge == 0:
        print("\n  RESULT: FAIL - no edge detected")
        print("    check order:")
        print("      1) 24V present on J11 VCC_24V_IN/OUT (no 24V -> U38 never conducts)")
        print("      2) IN_FROM_Huoer really toggles 24V/0V (must go through R180 3.3k)")
        print("      3) U38 pin1/2 (LED) has ~1.2V drop while active")
        print("      4) U38 pin4 (collector) toggles vs MCU GND")
        print("      5) try 'hall pull up|down|none' - the pull direction may fight U38")
        print("      6) R79 / PF15 solder joint")
        rc = 2
    elif d_edge == 1:
        print("\n  RESULT: PASS - one edge (single-direction action)")
        print("    record the polarity: action made level == {}".format(st["level"]))
        rc = 0
    elif balanced:
        print("\n  RESULT: PASS - 2 edges / 1 rise + 1 fall (approach + release)")
        print("    final level back to {} -> the channel followed both directions".format(
            st["level"]))
        rc = 0
    elif d_edge >= 4 and abs(d_rise - d_fall) <= 1 and (st["bounce"] or 0) == 0:
        # 信号一直在跑（比如信号发生器打方波）：不是"一次动作"，别按抖动判。
        print("\n  RESULT: PASS - continuous signal ({} edges, rise/fall balanced, no bounce)"
              .format(d_edge))
        print("    这更像持续方波而不是单次动作。定量分析（频率/占空比/周期抖动）请用:")
        print("      python tools\\hall_verify.py wave --ip {} --duration 10".format(args.ip))
        rc = 0
    else:
        print("\n  RESULT: WARN - {} edges, rise +{} / fall +{} (bounce={})".format(
            d_edge, d_rise, d_fall, st["bounce"]))
        print("    expected: 1 edge (single action) or 2 balanced edges (approach+release).")
        print("    check contact bounce / interference / common ground; "
              "consider a longer debounce window or an RC filter")
        rc = 3

    with out_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["ts", "phase", "level", "edges", "rise", "fall", "bounce",
                    "hi_ms", "lo_ms", "gap_min_ms", "gap_max_ms", "duty",
                    "win_ms", "steady_ms", "tick", "verdict"])
        for phase, stx in (("baseline", base), ("after_action", st)):
            w.writerow([stamp, phase, stx["level"], stx["edges"], stx["rise"],
                        stx["fall"], stx["bounce"], stx["hi_ms"], stx["lo_ms"],
                        stx["gap_min"], stx["gap_max"], stx["duty"],
                        stx["win_ms"], stx["steady_ms"], stx["tick"], stx["verdict"]])
    print("  csv written: {}".format(out_path.resolve()))
    return rc


def cmd_wave(args):
    """连续方波输入分析（用信号源模拟霍尔时的正确用法）。

    与 edges 的区别：edges 是"做一次动作看增量"，本命令是"信号一直在跑"，
    所以要用窗口内的周期统计（hi+lo / gap 极值）反推频率、占空比、周期抖动。
    """
    cli = HallClient(args.ip, args.port)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    out_path = Path(args.out) if args.out else Path("hall_wave_{}.csv".format(stamp))

    print("[wave] connected to {}:{}".format(args.ip, args.port))
    try:
        cli.cmd("hall on")
        cli.cmd("hall reset")
        base = parse_hall(cli.cmd("hall"))
        if base["edges"] is None:
            print("[wave] unexpected reply to 'hall' - firmware may lack hall support:")
            print(cli.cmd("hall"))
            return 1
        print("  sampling {}s of continuous square wave ...".format(args.duration))
        t0 = cli.last_send             # 紧接着 baseline 那次 'hall' 的发出时刻
        time.sleep(float(args.duration))
        st = parse_hall(cli.cmd("hall"))
        t_wall = cli.last_send - t0    # cmd() 内部的 idle 等待不能算进来
    finally:
        cli.close()

    d_edge = (st["edges"] or 0) - (base["edges"] or 0)
    d_rise = (st["rise"] or 0) - (base["rise"] or 0)
    d_fall = (st["fall"] or 0) - (base["fall"] or 0)
    d_tick = (st["tick"] or 0) - (base["tick"] or 0)

    win_ms = st["win_ms"] or 0
    hi_ms, lo_ms = st["hi_ms"] or 0, st["lo_ms"] or 0
    gap_min, gap_max = st["gap_min"] or 0, st["gap_max"] or 0

    print("\n[wave] result")
    print("  window         : {}ms (wall {:.3f}s), tick +{}".format(
        win_ms, t_wall, d_tick))
    print("  edges          : {}  (rise +{} / fall +{}), bounce={}".format(
        d_edge, d_rise, d_fall, st["bounce"]))

    if hi_ms + lo_ms == 0 or d_rise == 0:
        print("\n  RESULT: FAIL - no complete period captured (no edges?)")
        print("    check amplitude: a 10Vpp square cannot always drive the LED hard")
        print("    enough after R180 3.3k; try 24Vpp, or check J11 wiring")
        print("  csv written: {}".format(out_path.resolve()))
        return 2

    period_ms = hi_ms + lo_ms                 # 最近一个完整周期（最准的单周期测量）
    freq_hz = 1000.0 / period_ms if period_ms else 0.0
    duty = hi_ms / float(period_ms)
    # 窗口平均必须用"窗口时长 / 周期"取整，不能用 min(rise,fall) ——
    # 窗口两端各可能缺半个周期，min() 会稳定低估一个周期（实测 11 个周期会算成 10 个）。
    periods_est = int(round(win_ms / float(period_ms))) if period_ms else 0
    freq_avg = (periods_est * 1000.0 / win_ms) if win_ms else 0.0
    jitter = (gap_max - gap_min) if gap_min else 0
    # 采样率必须用 PC 墙钟做分母：用固件自己报的 win_ms 做分母会恒等于 5000（自证），
    # 只有和墙钟对比才能发现"丢 tick"。
    tick_rate = (d_tick / t_wall) if t_wall else 0.0

    print("  last period    : {}ms  -> {:.3f} Hz".format(period_ms, freq_hz))
    print("  hi / lo        : {}ms / {}ms  -> duty {:.1f}%".format(
        hi_ms, lo_ms, duty * 100.0))
    print("  window average : {:.3f} Hz  ({} periods over {}ms)".format(
        freq_avg, periods_est, win_ms))
    print("  period jitter  : gap {}..{}ms (spread {}ms)".format(
        gap_min, gap_max, jitter))
    print("  sample rate    : {:.0f} Hz (expect 5000, measured against wall clock)".format(
        tick_rate))

    ok = True
    if args.expect:
        err = abs(freq_hz - args.expect) / args.expect
        print("  vs expected    : {:.3f} Hz -> error {:.2f}%".format(args.expect, err * 100))
        if err > 0.05:
            ok = False
            print("    !! frequency off by more than 5%")
    if abs(duty - 0.5) > args.duty_tol:
        ok = False
        print("    !! duty {:.1f}% deviates from 50% by more than {:.0f}%".format(
            duty * 100, args.duty_tol * 100))
    if period_ms and jitter > period_ms * 0.1:
        ok = False
        print("    !! period jitter {}ms > 10% of period".format(jitter))
    if (st["bounce"] or 0) > 0:
        ok = False
        print("    !! bounce={} -> contact bounce / interference".format(st["bounce"]))
    if win_ms and abs(tick_rate - 5000.0) > 100.0:
        ok = False
        print("    !! sample rate {:.0f} Hz != 5000 -> TIM7 sampling was disturbed".format(
            tick_rate))

    print("\n  RESULT: {}".format("PASS - input channel follows the waveform" if ok
                                  else "FAIL - see items marked !!"))
    print("    expected edges for {:.2f} Hz over {}ms: about {} (got {})".format(
        freq_hz, win_ms, 2 * periods_est, d_edge))

    with out_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["ts", "phase", "level", "edges", "rise", "fall", "bounce",
                    "hi_ms", "lo_ms", "gap_min_ms", "gap_max_ms", "duty",
                    "win_ms", "steady_ms", "tick", "verdict"])
        for phase, stx in (("baseline", base), ("after_window", st)):
            w.writerow([stamp, phase, stx["level"], stx["edges"], stx["rise"],
                        stx["fall"], stx["bounce"], stx["hi_ms"], stx["lo_ms"],
                        stx["gap_min"], stx["gap_max"], stx["duty"],
                        stx["win_ms"], stx["steady_ms"], stx["tick"], stx["verdict"]])
    print("  csv written: {}".format(out_path.resolve()))
    return 0 if ok else 3


def cmd_check(args):
    """零侵入回归：确认霍尔功能的加入没有破坏三路 AD7767 采集。

    三项判据：
      1) ver 里有 'Hall:' 行 —— 板上固件确实是这一版
      2) hall 的 tick 增速 ≈ 5000 Hz —— TIM7 采样正常、没被误停
      3) trig 三路 DRDY ≈ 32000/s 且 ok% ≈ 100 —— DRDY 中断优先级 / 时序没被拖坏
    """
    cli = HallClient(args.ip, args.port)
    ok = True
    try:
        print("[check] 1/3 firmware identity")
        ver = cli.cmd("ver")
        for line in ver.splitlines():
            if line.strip():
                print("    " + line.strip())
        if "Hall:" not in ver:
            ok = False
            print("    !! no 'Hall:' line -> board is running old firmware")

        print("[check] 2/3 hall sampling rate (expect 5000 Hz)")
        cli.cmd("hall on")
        cli.cmd("hall reset")
        st0 = parse_hall(cli.cmd("hall"))
        t0 = cli.last_send
        time.sleep(float(args.seconds))
        st1 = parse_hall(cli.cmd("hall"))
        t1 = cli.last_send
        d_tick = (st1.get("tick") or 0) - (st0.get("tick") or 0)
        dt = (t1 - t0) if t1 > t0 else float(args.seconds)
        rate = d_tick / dt
        print("    tick +{} over {:.3f}s -> {:.0f} Hz".format(d_tick, dt, rate))
        # 门限 ±5%: 分母来自 PC 墙钟, Windows 的 time.sleep 本身有几十~几百 ms 抖动,
        # 收紧到 ±2% 会把"PC 计时不准"误报成"固件采样率错"。
        if abs(rate - 5000.0) > 250.0:
            ok = False
            print("    !! hall sampling rate off (expect 5000 Hz +/-5%)")

        print("[check] 3/3 DRDY rate via trig (two-shot)")
        cli.cmd("trig")                 # 第一枪: 只取基准
        time.sleep(float(args.seconds))
        trig = cli.cmd("trig")          # 第二枪: 出速率
        seen_ch = 0
        for line in trig.splitlines():
            s = line.strip()
            if not s.startswith("CH"):
                continue
            seen_ch += 1
            print("    " + s)
            m = re.search(r"rate=(\d+)/s", s)
            if m and abs(int(m.group(1)) - 32000) > 640:      # ±2%
                ok = False
                print("    !! DRDY rate off by more than 2%")
            m = re.search(r"ok=\d+\((\d+)\.(\d)%\)", s)
            if m and (int(m.group(1)) < 99):
                ok = False
                print("    !! ok% below 99")
        if seen_ch == 0:
            ok = False
            print("    !! unexpected trig reply:")
            for line in trig.splitlines()[:6]:
                print("    " + line.strip())
    finally:
        cli.close()

    print("\n  RESULT: {}".format("PASS - hall works and acquisition is untouched"
                                  if ok else "FAIL - see items marked !!"))
    return 0 if ok else 3


# --------------------------------------------------------------------------
def build_parser():
    # --ip / --port 在子命令前后都要能用：argparse 默认只认子命令**之前**的全局选项，
    # 而现场最自然的写法是 `hall_verify.py edges --ip 172.16.1.69`。
    # 做法是给每个子命令挂一份同名参数，并用 SUPPRESS 作默认值 ——
    # 只有显式写了才写进 namespace，否则保留顶层解析出来的值，不会被默认值覆盖。
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--ip", default=argparse.SUPPRESS,
                        help="board IP (default {})".format(DEFAULT_IP))
    common.add_argument("--port", type=int, default=argparse.SUPPRESS,
                        help="TCP text command port (default {})".format(DEFAULT_PORT))

    p = argparse.ArgumentParser(
        description="Hall input (PF15) verification - read-only, never drives PG0")
    p.add_argument("--ip", default=DEFAULT_IP, help="board IP (default %(default)s)")
    p.add_argument("--port", type=int, default=DEFAULT_PORT,
                   help="TCP text command port (default %(default)s)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s1 = sub.add_parser("static", parents=[common],
                        help="read 'hall' N times, check level stability")
    s1.add_argument("--count", type=int, default=5)
    s1.add_argument("--interval", type=float, default=1.0)
    s1.set_defaults(func=cmd_static)

    s2 = sub.add_parser("edges", parents=[common],
                        help="reset, guide one action, judge edge delta")
    s2.add_argument("--wait", type=int, default=10,
                    help="seconds to wait for the action (default %(default)s)")
    s2.add_argument("--out", default=None, help="csv path (default hall_edges_<ts>.csv)")
    s2.set_defaults(func=cmd_edges)

    s3 = sub.add_parser("wave", parents=[common],
                        help="analyse a continuous square wave: freq / duty / jitter")
    s3.add_argument("--duration", type=float, default=10.0,
                    help="measurement window in seconds (default %(default)s)")
    s3.add_argument("--expect", type=float, default=1.0,
                    help="expected frequency in Hz, 0 = skip the check (default %(default)s)")
    s3.add_argument("--duty-tol", type=float, default=0.05,
                    help="allowed duty deviation from 50%% (default %(default)s)")
    s3.add_argument("--out", default=None, help="csv path (default hall_wave_<ts>.csv)")
    s3.set_defaults(func=cmd_wave)

    s4 = sub.add_parser("check", parents=[common],
                        help="regression: hall works AND AD7767 acquisition is untouched")
    s4.add_argument("--seconds", type=float, default=2.0,
                    help="measurement window per item (default %(default)s)")
    s4.set_defaults(func=cmd_check)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except OSError as exc:
        print("[error] network: {} (board online? ping {} first)".format(exc, args.ip))
        return 1


if __name__ == "__main__":
    sys.exit(main())
