#!/usr/bin/env python3
"""CM/DM decomposition at the artifact frequency + inter-channel phase, and
frequency stability of the artifact inside the long 60 s records."""
from __future__ import annotations

import numpy as np
import pandas as pd
from scipy import signal

FS = 1000.0
REC = r"C:/Vscode_project/AD7767_three_probe_high_precision/host_app/recordings/"


def amp_phase(y, f):
    n = len(y)
    t = np.arange(n) / FS
    x = signal.detrend(y)
    z = 2.0 * np.sum(x * np.exp(-2j * np.pi * f * t)) / n
    return abs(z), np.degrees(np.angle(z))


def best_f(y, lo, hi, step=2e-4):
    n = len(y)
    t = np.arange(n) / FS
    x = signal.detrend(y)
    grid = np.arange(lo, hi, step)
    best = (-1, None)
    for f in grid:
        z = abs(2.0 * np.sum(x * np.exp(-2j * np.pi * f * t)) / n)
        if z > best[0]:
            best = (z, f)
    return best[1], best[0]


def report(name, chans, flow, fhigh):
    df = pd.read_csv(REC + name)
    ys = {c: df[c].to_numpy(float) for c in chans}
    if len(chans) < 3 or any(np.all(v == 0) for v in ys.values()):
        print(f"\n== {name}  n={len(df)} ==  (not a 3-channel record, per-channel only)")
        for f0, tag in [(flow, "low"), (fhigh, "high")]:
            print(f"  {tag} tone ~{f0:.3f} Hz")
            for c in chans:
                a, p = amp_phase(ys[c], f0)
                print(f"    {c}: {a:7.2f} LSBpk  phi={p:+7.1f} deg")
        if len(chans) == 2:
            d = ys[chans[0]] - ys[chans[1]]
            for f0, tag in [(flow, "low"), (fhigh, "high")]:
                a, p = amp_phase(d, f0)
                print(f"    D12 : {a:7.2f} LSBpk  phi={p:+7.1f} deg  ({tag})")
        return
    cm = (ys[chans[0]] + ys[chans[1]] + ys[chans[2]]) / 3.0
    d12 = ys[chans[0]] - ys[chans[1]]
    d13 = ys[chans[0]] - ys[chans[2]]
    d23 = ys[chans[1]] - ys[chans[2]]
    print(f"\n== {name}  n={len(df)} ==")
    for f0, tag in [(flow, "low"), (fhigh, "high")]:
        print(f"  {tag} tone ~{f0:.3f} Hz")
        for c in chans:
            a, p = amp_phase(ys[c], f0)
            print(f"    {c}: {a:7.2f} LSBpk  phi={p:+7.1f} deg")
        for nm, v in [("CM", cm), ("D12", d12), ("D13", d13), ("D23", d23)]:
            a, p = amp_phase(v, f0)
            print(f"    {nm:4s}: {a:7.2f} LSBpk  phi={p:+7.1f} deg")


report("ad7767_record_19bit_20261209_164918.csv", ["ch1_lsb", "ch2_lsb", "ch3_lsb"], 0.4379, 0.8740)
report("ad7767_record_19bit_2dev_20261209_182500.csv", ["ch1_lsb", "ch2_lsb"], 0.494, 0.879)
report("ad7767_record_19bit_unified_20261209_180500.csv", ["ch1_lsb", "ch2_lsb", "ch3_lsb"], 0.727, 1.062)

print("\n== frequency stability inside 60 s records (10 s windows) ==")
for name, ch in [("ad7767_record_19bit_2dev_20261209_182500.csv", "ch2_lsb"),
                 ("ad7767_record_19bit_singlech_20261209_181200.csv", "ch2_lsb"),
                 ("ad7767_record_19bit_unified_20261209_180500.csv", "ch2_lsb"),
                 ("ad7767_record_19bit_singledev_20261209_182000.csv", "ch2_lsb")]:
    y = pd.read_csv(REC + name)[ch].to_numpy(float)
    print(f"\n  {name} {ch}")
    for k in range(6):
        seg = y[k * 10000:(k + 1) * 10000]
        if np.all(seg == 0):
            continue
        f, a = best_f(seg, 0.2, 1.2)
        print(f"   {k*10:2d}-{(k+1)*10:2d}s  peak {f:.3f} Hz  amp {a:6.2f} LSBpk")
