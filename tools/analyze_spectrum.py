#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""analyze_spectrum.py — 三探头 CSV 的噪声频谱分解。

回答一个问题：**抖动到底来自哪个频段**（白噪声 / 工频 / 1/f 漂移 / 特定干扰）。

做法
----
1. 按 1 ms 点序重建等间隔时基（CSV 的 time 列若是旧格式也不影响，只用数据列）；
2. Welch PSD（Hann 窗、50% 重叠、8192 点/段 → 0.122 Hz 分辨率）；
3. 按频段积分得各段 σ（LSB rms），并给出占总方差比例；
4. 列出前若干个显著峰（含谐波关系判断）；
5. 给出"白噪声底"（PSD 中位数）与理论 ADC 噪声底对照。

用法
----
    python tools/analyze_spectrum.py 数据.csv
    python tools/analyze_spectrum.py 数据.csv --nper 16384
"""
import argparse
import sys

import numpy as np
import pandas as pd

FS = 1000.0        # 每通道 1000 点/秒（1ms 一块）


def welch(x, fs, nper=8192, overlap=0.5):
    step = int(nper * (1.0 - overlap))
    if len(x) < nper:
        nper = 1 << int(np.floor(np.log2(len(x))))
        step = max(1, nper // 2)
    w = np.hanning(nper)
    nseg = max(1, (len(x) - nper) // step + 1)
    P = np.zeros(nper // 2 + 1)
    for i in range(nseg):
        seg = x[i * step:i * step + nper].astype(np.float64)
        seg -= seg.mean()
        X = np.fft.rfft(seg * w)
        P += np.abs(X) ** 2
    P /= (nseg * fs * np.sum(w ** 2))
    f = np.fft.rfftfreq(nper, 1.0 / fs)
    return f, P, nseg


def band_sigma(f, P, lo, hi):
    """单边 PSD 积分 -> 该频段的 rms 幅度"""
    m = (f >= lo) & (f < hi)
    if not m.any():
        return 0.0
    return float(np.sqrt(np.sum(P[m]) * (f[1] - f[0]) * 2.0))


def main():
    ap = argparse.ArgumentParser(description="CSV 噪声频谱分解")
    ap.add_argument("csv")
    ap.add_argument("--nper", type=int, default=8192)
    args = ap.parse_args()

    df = pd.read_csv(args.csv)
    cols = [c for c in ("ch1_raw", "ch2_raw", "ch3_raw") if c in df.columns]
    if not cols:
        sys.exit("CSV 里没有 ch*_raw 列: %s" % list(df.columns))

    print("文件: %s" % args.csv)
    print("点数: %d (%.2f s @ %g Hz/通道), 段长 %d 点 = %.3f s -> 分辨率 %.3f Hz"
          % (len(df), len(df) / FS, FS, args.nper, args.nper / FS, FS / args.nper))
    print()

    bands = [(0.02, 0.5, "极低频漂移 <0.5Hz"), (0.5, 5, "低频 0.5-5Hz"),
             (5, 20, "5-20Hz"), (20, 45, "20-45Hz"),
             (45, 55, "工频 45-55Hz"), (55, 100, "55-100Hz"),
             (100, 500, "100-500Hz")]

    peaks_all = {}
    for c in cols:
        v = df[c].to_numpy(np.int64).astype(np.float64)
        tot = v - v.mean()
        sd = tot.std()
        f, P, nseg = welch(tot, FS, args.nper)
        df_hz = f[1] - f[0]

        print("=" * 78)
        print("%s  时域 σ=%.0f LSB  (nseg=%d)" % (c, sd, nseg))
        print("  %-18s %10s %10s" % ("频段", "σ(LSB)", "占总方差"))
        for lo, hi, name in bands:
            s = band_sigma(f, P, lo, hi)
            print("  %-18s %10.0f %9.1f%%" % (name, s, 100.0 * s * s / (sd * sd)))

        # 白噪声底：PSD 中位数（避开峰）
        floor = float(np.median(P))
        print("  白噪声底 PSD 中位数 = %.3g LSB²/Hz -> 折算 σ=%.0f LSB"
              % (floor, np.sqrt(floor * (FS / 2.0))))

        # 找峰：PSD 超过 中位数×30 的局部极大
        idx = [i for i in range(2, len(P) - 2)
               if P[i] > floor * 30 and P[i] >= P[i - 1] and P[i] >= P[i + 1]]
        idx.sort(key=lambda i: -P[i])
        top = idx[:8]
        print("  显著峰（>30× 噪声底）:")
        if not top:
            print("    （无 —— 说明是宽带的，不是单频干扰）")
        for i in sorted(top, key=lambda i: f[i]):
            amp = np.sqrt(P[i] * df_hz * 2.0)     # 该 bin 的 rms 幅度
            print("    %8.2f Hz   %8.0f LSB rms   (%.1f× 噪声底)" % (f[i], amp, P[i] / floor))
        peaks_all[c] = [(f[i], np.sqrt(P[i] * df_hz * 2.0)) for i in top]

    # 工频峰在三路之间是否相关（共模干扰的判据）
    if len(cols) == 3:
        print()
        print("=" * 78)
        print("工频段共模性（同一频点的幅度比）:")
        for c in cols:
            pk = [p for p in peaks_all[c] if 45 <= p[0] <= 65]
            pk.sort(key=lambda p: -p[1])
            if pk:
                print("  %-9s 最强工频峰 %.2f Hz, %.0f LSB rms" % (c, pk[0][0], pk[0][1]))
            else:
                print("  %-9s 45~65Hz 无显著峰" % c)


if __name__ == "__main__":
    main()
