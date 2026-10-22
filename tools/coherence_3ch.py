# -*- coding: utf-8 -*-
"""互谱/相干分析: 判断三通道低频是否来自同一扰动源, 以及相位关系(是否极性反接)"""
import sys
import numpy as np
import pandas as pd
from scipy.signal import csd, coherence

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
FS = 1000.0
NEW = r"C:\Users\hhqk\AppData\Local\Temp\codebuddy-dropped-files\634d289c-3f45-4f13-88d0-dfe1d4bfb066\19bit_test__20261022_091807.csv"
OLD = r"D:\BCU_10_21.csv"

df = pd.read_csv(NEW)
ch = {c: df[f"{c}_raw"].to_numpy(np.float64) for c in ("ch1", "ch2", "ch3")}
rows = []
with open(OLD, encoding="utf-8", errors="replace") as f:
    for line in f:
        p = line.strip().split(",")
        if len(p) >= 5 and p[0].isdigit():
            try:
                rows.append([float(v) for v in p[:4]])
            except ValueError:
                pass
old = np.array(rows)

nper = 8192
f, coh12 = coherence(ch["ch1"], ch["ch2"], fs=FS, nperseg=nper)
_, coh13 = coherence(ch["ch1"], ch["ch3"], fs=FS, nperseg=nper)
_, coh23 = coherence(ch["ch2"], ch["ch3"], fs=FS, nperseg=nper)
_, Pxy12 = csd(ch["ch1"], ch["ch2"], fs=FS, nperseg=nper)
_, Pxy13 = csd(ch["ch1"], ch["ch3"], fs=FS, nperseg=nper)
_, Pxy23 = csd(ch["ch2"], ch["ch3"], fs=FS, nperseg=nper)

print("== 低频带 (0.5-5 Hz) 相干性 ==")
m = (f >= 0.5) & (f <= 5)
for nm, c in (("ch1-ch2", coh12), ("ch1-ch3", coh13), ("ch2-ch3", coh23)):
    print(f"  {nm}: 平均={c[m].mean():.3f}  中位={np.median(c[m]):.3f}  "
          f"最小={c[m].min():.3f}")
print("  (接近 1 => 两通道在同一频点被同一确定性扰动驱动)")

print()
print("== 互谱相位 (度) 在关键频点 ==")
print(f"  {'频率':<10}{'ch1-ch2':>12}{'ch1-ch3':>12}{'ch2-ch3':>12}")
for f0 in (0.6, 0.8, 1.0, 1.11, 1.2, 1.4, 1.6, 1.8, 2.0, 2.27, 2.5, 3.0, 4.0, 5.0):
    k = int(np.argmin(np.abs(f - f0)))
    print(f"  {f[k]:<10.3f}"
          f"{np.degrees(np.angle(Pxy12[k])):12.1f}"
          f"{np.degrees(np.angle(Pxy13[k])):12.1f}"
          f"{np.degrees(np.angle(Pxy23[k])):12.1f}")

print()
print("== 逐 10 s 段的低频主峰频率 (看频率是否漂移) ==")
seg = 10000
ns = len(ch["ch1"]) // seg
for k in ("ch1", "ch2", "ch3"):
    fr = []
    for i in range(ns):
        x = ch[k][i * seg:(i + 1) * seg]
        w = np.hanning(len(x))
        X = np.abs(np.fft.rfft((x - x.mean()) * w)) ** 2
        ff = np.fft.rfftfreq(len(x), 1 / FS)
        mm = (ff >= 0.6) & (ff <= 4.0)
        idx = np.where(mm)[0]
        fr.append(ff[idx[np.argmax(X[idx])]])
    print(f"  {k}: " + " ".join(f"{v:.3f}" for v in fr))
    print(f"       主峰频率范围 {min(fr):.3f} ~ {max(fr):.3f} Hz")

print()
print("== 超低频 (<0.5 Hz) 漂移: DC 变化 ==")
for k in ("ch1", "ch2", "ch3"):
    x = ch[k]
    w = np.hanning(len(x))
    X = np.abs(np.fft.rfft((x - x.mean()) * w)) ** 2
    ff = np.fft.rfftfreq(len(x), 1 / FS)
    mm = (ff > 0.0) & (ff < 0.5)
    idx = np.where(mm)[0]
    tot = X[idx].sum()
    print(f"  {k}: 首 10 s 均值={x[:10000].mean():10.1f}  末 10 s 均值={x[-10000:].mean():10.1f}  "
          f"漂移={x[-10000:].mean() - x[:10000].mean():+9.1f} LSB  "
          f"<0.5Hz 能量占比={tot / X.sum() * 100:5.1f}%")
print(f"  旧ch1: 首 10 s={old[:10000, 0].mean():.1f} 末 10 s={old[-10000:, 0].mean():.1f}  "
      f"漂移={old[-10000:, 0].mean() - old[:10000, 0].mean():+.1f} LSB")
