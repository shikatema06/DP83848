#!/usr/bin/env python3
"""Re-compute every numeric claim in
AD7767三探头正弦波排查说明_2026-12-09.md straight from the CSV recordings.

Read-only: does not modify recordings or firmware. Writes nothing except stdout.
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import signal

FS = 1000.0
LSB_UV = 19.07
REC = Path(r"C:/Vscode_project/AD7767_three_probe_high_precision/host_app/recordings")
CHANS = ["ch1_lsb", "ch2_lsb", "ch3_lsb"]

FILES = [
    ("A  base3ch  162407", "ad7767_record_19bit_20261209_162407.csv"),
    ("A  base3ch  164918", "ad7767_record_19bit_20261209_164918.csv"),
    ("A? 165142", "ad7767_record_19bit_20261209_165142.csv"),
    ("B  singleclk 173500", "ad7767_record_19bit_20261209_173500.csv"),
    ("B  singleclk 173608", "ad7767_record_19bit_20261209_173608.csv"),
    ("C  unified  180500", "ad7767_record_19bit_unified_20261209_180500.csv"),
    ("D  singlech 181200", "ad7767_record_19bit_singlech_20261209_181200.csv"),
    ("E  singledev 182000", "ad7767_record_19bit_singledev_20261209_182000.csv"),
    ("F  2dev     182500", "ad7767_record_19bit_2dev_20261209_182500.csv"),
    ("?  185200", "ad7767_record_19bit_20261209_185200.csv"),
    ("?  185736", "ad7767_record_19bit_20261209_185736.csv"),
    ("?  190156", "ad7767_record_19bit_20261209_190156.csv"),
    ("?  190907", "ad7767_record_19bit_20261209_190907.csv"),
    ("?  191451", "ad7767_record_19bit_20261209_191451.csv"),
    ("?  191612", "ad7767_record_19bit_20261209_191612.csv"),
]


def bp(x, lo, hi, order=4):
    sos = signal.butter(order, [lo, hi], btype="band", fs=FS, output="sos")
    return signal.sosfiltfilt(sos, x - np.mean(x))


def peak_ls(y, f0, width=0.35):
    """LS fit of A*cos(2pi f t)+B*sin(...)+c0+c1 t with f optimised in [f0-w, f0+w]."""
    t = np.arange(len(y)) / FS
    tau = t - t.mean()

    def fit(f):
        X = np.column_stack([np.ones_like(tau), tau,
                             np.cos(2 * np.pi * f * tau), np.sin(2 * np.pi * f * tau)])
        coef, *_ = np.linalg.lstsq(X, y, rcond=None)
        res = y - X @ coef
        return float(res @ res), math.hypot(coef[2], coef[3])

    lo, hi = max(0.05, f0 - width), f0 + width
    grid = np.linspace(lo, hi, 4000)
    rss = np.array([fit(f)[0] for f in grid])
    f_best = float(grid[int(np.argmin(rss))])
    # golden-ish refine
    for _ in range(60):
        step = (hi - lo) / 4000.0
        cand = [max(lo, f_best - step), f_best, min(hi, f_best + step)]
        cost = [fit(f)[0] for f in cand]
        f_best = cand[int(np.argmin(cost))]
        lo, hi = max(lo, f_best - step * 2), min(hi, f_best + step * 2)
    _, amp = fit(f_best)
    return f_best, amp


def main():
    print(f"{'file':22s} {'n':>6s} {'dur_s':>6s} | per-channel: 0.1-3Hz RMS / 0.2-2Hz pp / main-tone f,amp / sigma")
    for label, name in FILES:
        p = REC / name
        if not p.exists():
            print(f"{label:22s} MISSING {name}")
            continue
        df = pd.read_csv(p)
        n = len(df)
        dur = n / FS
        seq = df["frame_seq"].to_numpy()
        dseq = np.diff(seq)
        gaps = int(np.sum(dseq != 0))
        print(f"{label:22s} {n:6d} {dur:6.2f} frames={seq[0]}..{seq[-1]} seq_jumps={gaps}")
        for ch in CHANS:
            y = df[ch].to_numpy(float)
            if np.all(y == 0):
                print(f"   {ch[:3]}: all-zero (powered down)")
                continue
            sigma = float(np.std(y))
            lo = bp(y, 0.1, 3.0)
            l2 = bp(y, 0.2, 2.0)
            band_rms = float(np.std(lo))
            band_pp = float(np.ptp(l2))
            # dominant tone in 0.1-3 Hz via zero-padded periodogram
            f, P = signal.periodogram(lo, fs=FS, window="hann", nfft=1 << 19, scaling="spectrum")
            a = np.sqrt(2 * np.maximum(P, 0))
            m = (f >= 0.10) & (f <= 3.0)
            fpk = float(f[m][int(np.argmax(a[m]))])
            f_ls, amp_ls = peak_ls(y, fpk, 0.35)
            print(f"   {ch[:3]}: sigma={sigma:8.2f}  bp0.1-3 RMS={band_rms:7.2f}  "
                  f"0.2-2Hz pp={band_pp:7.1f}  tone={f_ls:6.3f}Hz amp={amp_ls:7.2f}LSBpk "
                  f"(pp={2*amp_ls:7.1f})  ptp={float(np.ptp(y)):7.0f}")
        print()


if __name__ == "__main__":
    main()
