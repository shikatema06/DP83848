#!/usr/bin/env python3
"""Consistent re-measurement of every 2026-12-09 recording.

Metric (fixed, documented):
  * window = 10 s (5 s for records shorter than 20 s)
  * in each window: single-sinusoid LS fit, frequency searched in [0.20, 1.20] Hz
  * f / A_pk = median of per-window values, plus min..max of f
  * band RMS = std of 0.1-3 Hz 4th-order Butterworth (zero-phase) over whole record
  * ptp = raw peak-to-peak of whole record (hard ceiling for any "pp" claim)
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from scipy import signal

FS = 1000.0
REC = r"C:/Vscode_project/AD7767_three_probe_high_precision/host_app/recordings/"
FILES = [
    ("A  base3ch  ", "ad7767_record_19bit_20261209_162407.csv"),
    ("A  base3ch  ", "ad7767_record_19bit_20261209_164918.csv"),
    ("A' 3ch 165142", "ad7767_record_19bit_20261209_165142.csv"),
    ("B  singleclk", "ad7767_record_19bit_20261209_173500.csv"),
    ("B  singleclk", "ad7767_record_19bit_20261209_173608.csv"),
    ("C  unified  ", "ad7767_record_19bit_unified_20261209_180500.csv"),
    ("D  singlech ", "ad7767_record_19bit_singlech_20261209_181200.csv"),
    ("E  singledev", "ad7767_record_19bit_singledev_20261209_182000.csv"),
    ("F  2dev     ", "ad7767_record_19bit_2dev_20261209_182500.csv"),
    ("? 3ch 185200", "ad7767_record_19bit_20261209_185200.csv"),
]


def band_rms(y, lo=0.1, hi=3.0, order=4):
    sos = signal.butter(order, [lo, hi], btype="band", fs=FS, output="sos")
    return float(np.std(signal.sosfiltfilt(sos, y - y.mean())))


def window_tone(y, win_s):
    w = int(win_s * FS)
    fs_ = []
    amps = []
    for k in range(len(y) // w):
        seg = y[k * w:(k + 1) * w]
        if np.all(seg == 0):
            continue
        t = np.arange(len(seg)) / FS
        tau = t - t.mean()
        x = signal.detrend(seg)
        best = (0.0, 0.0)
        for f in np.arange(0.20, 1.20, 5e-4):
            X = np.column_stack([np.ones_like(tau), tau,
                                 np.cos(2 * np.pi * f * tau), np.sin(2 * np.pi * f * tau)])
            c, *_ = np.linalg.lstsq(X, x, rcond=None)
            res = x - X @ c
            rss = float(res @ res)
            a = float(np.hypot(c[2], c[3]))
            if best == (0.0, 0.0) or rss < best[0]:
                best = (rss, f, a)
        fs_.append(best[1])
        amps.append(best[2])
    if not amps:
        return None
    return float(np.median(fs_)), float(np.min(fs_)), float(np.max(fs_)), float(np.median(amps))


rows = []
for label, name in FILES:
    df = pd.read_csv(REC + name)
    dur = len(df) / FS
    win = 10.0 if dur >= 20 else 5.0
    for ch in ["ch1_lsb", "ch2_lsb", "ch3_lsb"]:
        y = df[ch].to_numpy(float)
        if np.all(y == 0):
            rows.append((label, name[-24:-4], dur, ch, None))
            continue
        r = window_tone(y, win)
        rows.append((label, name[-24:-4], dur, ch,
                     (r, band_rms(y), float(np.std(y)), float(np.ptp(y)), float(np.mean(y)))))

print(f"{'exp':13s} {'file':22s} {'dur':>6s} {'ch':4s} {'f_med':>6s} {'f_min':>6s} {'f_max':>6s} "
      f"{'A_pk':>7s} {'rms.1-3':>8s} {'sigma':>7s} {'ptp':>6s} {'DC':>8s}")
for label, name, dur, ch, v in rows:
    if v is None:
        print(f"{label:13s} {name:22s} {dur:6.2f} {ch:4s}  (powered down / all zero)")
        continue
    (fm, fmin, fmax, a), br, sg, pt, dc = v
    print(f"{label:13s} {name:22s} {dur:6.2f} {ch:4s} {fm:6.3f} {fmin:6.3f} {fmax:6.3f} "
          f"{a:7.2f} {br:8.2f} {sg:7.2f} {pt:6.0f} {dc:8.1f}")
