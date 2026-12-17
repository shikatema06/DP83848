#!/usr/bin/env python3
"""Which metric reproduces the "主峰 .../NNN LSBpk" column of the 2026-12-09 doc?"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import signal

FS = 1000.0
REC = Path(r"C:/Vscode_project/AD7767_three_probe_high_precision/host_app/recordings")

# doc table: file -> (CH1 tone/amp, CH2 tone/amp) as claimed (0.1-3 Hz RMS in last col)
DOC = {
    "ad7767_record_19bit_20261209_164918.csv": dict(rms=29.4, claim="0.439/162"),
    "ad7767_record_19bit_unified_20261209_180500.csv": dict(rms=13.8, claim="0.727/110"),
    "ad7767_record_19bit_singlech_20261209_181200.csv": dict(rms=21.0, claim="0.410/173"),
    "ad7767_record_19bit_singledev_20261209_182000.csv": dict(rms=2.26, claim="0.635/9.1"),
    "ad7767_record_19bit_2dev_20261209_182500.csv": dict(rms=14.2, claim="0.498/171"),
}
TARGET_CH = {"20261209_181200": "ch2_lsb", "20261209_182000": "ch2_lsb",
             "20261209_182500": "ch2_lsb", "20261209_164918": "ch2_lsb",
             "20261209_180500": "ch2_lsb"}


def bp(x, lo, hi, order=4):
    sos = signal.butter(order, [lo, hi], btype="band", fs=FS, output="sos")
    return signal.sosfiltfilt(sos, x - np.mean(x))


def metrics(y):
    t = np.arange(len(y)) / FS
    tau = t - t.mean()
    out = {}
    for lo, hi in [(0.1, 3.0), (0.2, 2.0), (0.05, 3.0), (0.3, 1.2)]:
        b = bp(y, lo, hi)
        out[f"pp_{lo}-{hi}"] = float(np.ptp(b))
        out[f"rms_{lo}-{hi}"] = float(np.std(b))
    # single-tone LS amplitude at best f (searched over 0.2-0.7 and 0.75-1.1)
    def best(f0, w):
        bestr, bestf, besta = 1e30, f0, 0.0
        g = np.linspace(f0 - w, f0 + w, 2500)
        for f in g:
            X = np.column_stack([np.ones_like(tau), tau,
                                 np.cos(2 * np.pi * f * tau), np.sin(2 * np.pi * f * tau)])
            c, *_ = np.linalg.lstsq(X, y, rcond=None)
            r = y - X @ c
            rss = float(r @ r)
            if rss < bestr:
                bestr, bestf, besta = rss, float(f), float(math.hypot(c[2], c[3]))
        return bestf, besta
    f1, a1 = best(0.45, 0.30)
    f2, a2 = best(0.90, 0.20)
    out["tone_low"] = (round(f1, 3), round(a1, 2))
    out["tone_high"] = (round(f2, 3), round(a2, 2))
    out["ptp_raw"] = float(np.ptp(y))
    return out


print(f"{'file':16s} {'ch':4s} {'doc':>12s} | " + " ".join(
    f"{k:>12s}" for k in ["pp_.1-3", "rms_.1-3", "pp_.2-2", "pp_.05-3", "pp_.3-1.2",
                          "tone_low", "tone_high", "ptp_raw"]))
for name, d in DOC.items():
    p = REC / name
    df = pd.read_csv(p)
    key = name.split("_")[-1].replace(".csv", "")
    ch = TARGET_CH.get(key, "ch2_lsb")
    y = df[ch].to_numpy(float)
    m = metrics(y)
    print(f"{name[14:30]:16s} {ch:4s} {d['claim']:>12s} | "
          f"{m['pp_0.1-3.0']:12.1f} {m['rms_0.1-3.0']:12.2f} {m['pp_0.2-2.0']:12.1f} "
          f"{m['pp_0.05-3.0']:12.1f} {m['pp_0.3-1.2']:12.1f} "
          f"{str(m['tone_low']):>12s} {str(m['tone_high']):>12s} {m['ptp_raw']:12.0f}")

print("\n--- also CH1 of the 2-device file, claimed 0.498 / 112 LSBpk ---")
df = pd.read_csv(REC / "ad7767_record_19bit_2dev_20261209_182500.csv")
for ch in ["ch1_lsb", "ch2_lsb"]:
    m = metrics(df[ch].to_numpy(float))
    print(ch, {k: (round(v, 2) if isinstance(v, float) else v) for k, v in m.items()})
