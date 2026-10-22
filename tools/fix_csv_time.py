#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fix_csv_time.py — 把 raw CSV 的 time 列重算成"设备时基"。

背景
----
2026-10-21 之前的 GUI 把**主机收到帧的时刻**写进 time 列，于是：
  - 同一帧的 80 行时间戳完全相同（一帧只取一次 datetime.now()）；
  - 帧间隔在主机侧实测是 0 / 42 / 80 / 160 ms 乱跳（TCP 聚合 + 调度），
    平均才是 80 ms，单个间隔完全不能当时间轴用。
器件侧其实是严格 **80.000 ms 一帧、帧内 1 ms 一点**。

本脚本用包号 pkg 重建等间隔时基：
    t(row) = 帧起始时刻 + 帧内点序(0..79) × 1ms
    帧起始时刻按 pkg 差分累加 × 80ms 推进
  - 累计帧号由 pkg 差分得到，能正确跨 uint16 回绕；
  - 丢帧时 pkg 跳 2，时间轴跟着跳 160 ms（真实情况，不掩盖）；
  - 检测到 pkg 大幅回退（多段录制拼在一个文件里）自动按新会话重新起算。
除 time 列外**不改任何数据**。

用法
----
    python tools/fix_csv_time.py 输入.csv                   # 输出 输入_fixtime.csv
    python tools/fix_csv_time.py 输入.csv -o 输出.csv
    python tools/fix_csv_time.py 输入.csv --inplace         # 原地覆盖（自动 .bak）
"""
import argparse
import csv
import os
import sys

FRAME_MS = 80           # 每帧 80 点 × 1ms
SESSION_JUMP = 1000     # pkg 帧号跳变超过它 -> 认为是新的一段录制


def t2ms(t):
    """'HH:MM:SS:mmm' / 'HH:MM:SS.mmm' / 'HH:MM:SS' -> 当天毫秒数"""
    t = str(t).strip().replace(".", ":")
    p = t.split(":")
    if len(p) == 4:
        h, m, s, ms = p
    elif len(p) == 3:
        h, m, s = p
        ms = 0
    else:
        raise ValueError("无法解析时间: %r" % t)
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + int(ms)


def ms2t(ms):
    ms %= 86400000                      # 跨零点回绕
    return "%02d:%02d:%02d:%03d" % (ms // 3600000, (ms // 60000) % 60,
                                    (ms // 1000) % 60, ms % 1000)


def main():
    ap = argparse.ArgumentParser(description="用 pkg 重建 raw CSV 的设备时基")
    ap.add_argument("csv_in")
    ap.add_argument("-o", "--out", default=None)
    ap.add_argument("--inplace", action="store_true", help="原地覆盖（先写 .bak）")
    args = ap.parse_args()

    src = args.csv_in
    if args.inplace:
        dst = src
        bak = src + ".bak"
        if not os.path.exists(bak):
            with open(src, "rb") as a, open(bak, "wb") as b:
                b.write(a.read())
            print("[*] 已备份 -> %s" % bak)
    else:
        dst = args.out or (os.path.splitext(src)[0] + "_fixtime.csv")

    with open(src, "r", encoding="utf-8", errors="replace", newline="") as f:
        rd = csv.reader(f)
        header = next(rd)
        try:
            i_pkg = header.index("pkg")
            i_time = header.index("time")
        except ValueError:
            sys.exit("[FAIL] 表头里没有 pkg / time 列: %s" % header)

        rows = []
        prev_pkg = None
        frame_no = 0
        frame_start_ms = 0
        within = 0
        sessions = 1

        for r in rd:
            if len(r) <= max(i_pkg, i_time):
                continue
            pkg = int(r[i_pkg])
            if prev_pkg is None:                    # 第一行
                frame_no = 0
                frame_start_ms = t2ms(r[i_time])
            elif pkg != prev_pkg:                   # 换帧
                delta = (pkg - prev_pkg) & 0xFFFF
                if delta > SESSION_JUMP:            # 新的一段录制
                    sessions += 1
                    frame_no = 0
                    frame_start_ms = t2ms(r[i_time])
                else:
                    frame_no += delta
                    frame_start_ms += delta * FRAME_MS
                within = 0
            r[i_time] = ms2t(frame_start_ms + within)
            within += 1
            prev_pkg = pkg
            rows.append(r)

    with open(dst, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)

    # 校验 + 统计
    step = {}
    prev = None
    for r in rows:
        cur = t2ms(r[i_time])
        if prev is not None:
            d = cur - prev
            step[d] = step.get(d, 0) + 1
        prev = cur
    frames = len({r[i_pkg] for r in rows})
    print("[OK] %d 行 / %d 帧 / %d 段录制 -> %s" % (len(rows), frames, sessions, dst))
    print("     相邻行间隔(ms): %s" % dict(sorted(step.items())))
    print("     时长 %.3f s（按 1ms/行）；按帧数×80ms = %.3f s"
          % ((len(rows) - 1) / 1000.0, (frames - 1) * FRAME_MS / 1000.0))


if __name__ == "__main__":
    main()
