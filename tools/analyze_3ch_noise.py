# -*- coding: utf-8 -*-
"""
三探头板 vs 旧单探头板：噪声来源定位分析

回答的问题: 同款 AD7767, 为什么三探头板的"波动"比旧单探头板大很多?
本脚本做的是"归因"而不是"对比数字":
  1) 逐通道基本量 + 逐段(时间)稳定性
  2) 频谱: 找主导成分, 并按"共模/差模"分解
  3) 共模 (三路平均) 与 差模 (两两相减) 的谱对比 -> 判断扰动是板级还是通道级
  4) 与旧板同口径对比 (宽带本底 / 关键谱线)
  5) 采集链路自检 (丢帧 / 时间戳连续性 / 量化台阶)

用法:
    python tools/analyze_3ch_noise.py <新CSV> [--old D:\\BCU_10_21.csv]
"""
import argparse
import os
import sys

import numpy as np
import pandas as pd

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

FS = 1000.0                 # 点率 Hz (1 ms 一行)
UV_PER_LSB_19 = 5000000.0 / 8388608.0 * 32.0   # 19bit 1 LSB = 19.07 uV (VREF=5V, 24bit>>5)


# ------------------------------------------------------------------ 基础工具
def psd(x, fs=FS):
    n = len(x)
    w = np.hanning(n)
    X = np.fft.rfft((x - x.mean()) * w)
    f = np.fft.rfftfreq(n, 1.0 / fs)
    P = 2.0 * np.abs(X) ** 2 / (fs * np.sum(w ** 2))
    return f, P, f[1] - f[0]


def band_rms(x, lo, hi, fs=FS):
    f, P, df = psd(x, fs)
    m = (f >= lo) & (f < hi)
    return float(np.sqrt(np.sum(P[m]) * df))


def demod(x, f0, fs=FS):
    """复数解调 -> (幅度 rms, 相位 deg)。用于精确取单根谱线的幅度和相位"""
    t = np.arange(len(x)) / fs
    z = np.sum((x - x.mean()) * np.exp(-2j * np.pi * f0 * t))
    a = 2.0 * abs(z) / len(x)
    ph = np.degrees(np.angle(z))
    return a, ph


def top_peaks(x, fs=FS, n=12, fmin=0.02, fmax=400.0):
    f, P, df = psd(x, fs)
    m = (f >= fmin) & (f <= fmax)
    idx = np.where(m)[0]
    order = idx[np.argsort(P[idx])[::-1]][:n]
    out = []
    for k in order:
        a, b, c = P[max(k - 1, 0)], P[k], P[min(k + 1, len(P) - 1)]
        den = (a - 2 * b + c)
        d = 0.5 * (a - c) / den if den != 0 else 0.0
        amp = float(np.sqrt(max(b + 0.25 * (a - c) * d, 0.0) * df))
        out.append((float(f[k]), amp))
    return out


def load_new(path):
    df = pd.read_csv(path)
    ch = {}
    for c in ("ch1_raw", "ch2_raw", "ch3_raw"):
        if c in df.columns:
            ch[c[:3]] = df[c].to_numpy(np.float64)
    return df, ch


def load_old(path):
    rows = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            p = line.rstrip("\n").split(",")
            if len(p) < 4 or not p[0].isdigit():
                continue
            num = []
            for v in p[:5]:
                try:
                    num.append(float(v))
                except ValueError:
                    num.append(np.nan)      # 旧文件第 5 列偶尔被写成时间戳
            rows.append(num)
    a = np.array(rows)
    return a


def hr(title):
    print()
    print("=" * 78)
    print(title)
    print("=" * 78)


# ------------------------------------------------------------------ 主流程
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv")
    ap.add_argument("--old", default=r"D:\BCU_10_21.csv")
    args = ap.parse_args()

    df, ch = load_new(args.csv)
    n = len(df)
    old = load_old(args.old) if os.path.exists(args.old) else None

    hr("【0】数据体检")
    print(f"新文件 {args.csv}")
    print(f"  行数={n}  时长={n / FS:.1f}s   列={list(df.columns)}")
    # 时间戳连续性
    if "time" in df.columns:
        ts = df["time"].astype(str).str.split(":").apply(
            lambda p: (int(p[0]) * 3600 + int(p[1]) * 60 + int(p[2])) * 1000 + int(p[3]))
        dt = np.diff(ts.to_numpy())
        print(f"  时间戳: 首={df['time'].iloc[0]} 末={df['time'].iloc[-1]}  "
              f"Δt: 中位={np.median(dt):.0f}ms  最大={dt.max()}ms  "
              f"非1ms间隔数={int((dt != 1).sum())}")
        if (dt != 1).sum():
            print(f"    -> 有 {int((dt != 1).sum())} 处时间跳变(丢行/断流), "
                  f"缺口合计 {int((dt[dt != 1] - 1).sum())} ms")
    for k, v in ch.items():
        print(f"  {k}: 均值={v.mean():.1f}  σ={v.std():.3f}  "
              f"峰峰={v.max() - v.min():.0f}  "
              f"≈{v.std() * UV_PER_LSB_19:.1f} uV rms")

    if old is not None:
        hr("【0b】旧文件体检 (D:\\BCU_10_21.csv)")
        print(f"  行数={len(old)}  时长={len(old) / FS:.1f}s")
        for i, nm in enumerate(["raw", "c1(mV?)", "c2(mV?)", "c3(count?)", "c4(const)"]):
            c = old[:, i]
            print(f"  col{i} {nm:<10} min={c.min():.3f} max={c.max():.3f} "
                  f"mean={c.mean():.3f} σ={c.std():.4f} uniq={len(np.unique(c))}")
        r0, r1 = old[:, 0], old[:, 1]
        cc = np.corrcoef(r0, r1)[0, 1]
        print(f"  corr(raw, col1) = {cc:.4f}  -> " +
              ("高度相关, col1 是 raw 的换算" if abs(cc) > 0.9 else
               "几乎不相关, col1 是另一个独立信号"))

    # ---------------- 1. 新数据逐通道频谱主导成分
    hr("【1】新数据: 逐通道主导谱线 (Top 8, 0.02~400 Hz)")
    for k, v in ch.items():
        print(f"  --- {k} ---")
        for f0, amp in top_peaks(v, n=8):
            print(f"      {f0:9.3f} Hz   {amp:9.4f} LSB rms  "
                  f"({amp * UV_PER_LSB_19:9.1f} uV)")

    # ---------------- 2. 共模 / 差模分解
    if len(ch) == 3:
        hr("【2】共模 vs 差模 分解  (判断扰动是板级还是通道级)")
        cm = (ch["ch1"] + ch["ch2"] + ch["ch3"]) / 3.0
        d12 = ch["ch1"] - ch["ch2"]
        d13 = ch["ch1"] - ch["ch3"]
        d23 = ch["ch2"] - ch["ch3"]
        for nm, x in (("共模 (ch1+ch2+ch3)/3", cm),
                      ("差模 ch1-ch2", d12),
                      ("差模 ch1-ch3", d13),
                      ("差模 ch2-ch3", d23)):
            print(f"  {nm:<26} σ={x.std():8.3f} LSB "
                  f"({x.std() * UV_PER_LSB_19:8.1f} uV)  "
                  f"5-500Hz本底={band_rms(x, 5, 500):7.3f} LSB")
        print()
        print("  关键频率在'单通道 / 共模 / 差模'上的幅度 (LSB rms):")
        print(f"  {'频率':<12}{'ch1':>10}{'ch2':>10}{'ch3':>10}"
              f"{'共模':>10}{'ch1-ch2':>10}{'ch1-ch3':>10}{'ch2-ch3':>10}")
        for f0 in (1.11, 2.27, 3.4, 12.5, 50.0, 140.77, 141.5):
            amps = [demod(ch[k], f0)[0] for k in ("ch1", "ch2", "ch3")]
            a_cm = demod(cm, f0)[0]
            a12 = demod(d12, f0)[0]
            a13 = demod(d13, f0)[0]
            a23 = demod(d23, f0)[0]
            print(f"  {f0:<12.2f}" + "".join(f"{a:10.4f}" for a in amps) +
                  f"{a_cm:10.4f}{a12:10.4f}{a13:10.4f}{a23:10.4f}")
        print()
        print("  相位 (deg) —— 若三通道同相 => 板级/环境扰动; 任意相位 => 通道级:")
        for f0 in (1.11, 2.27, 12.5, 140.77):
            ph = [demod(ch[k], f0)[1] for k in ("ch1", "ch2", "ch3")]
            print(f"  {f0:<8.2f}  " + "  ".join(f"{p:8.1f}" for p in ph))

        # ---------------- 3. 逐段稳定性
        hr("【3】逐 10 s 段: σ / 低频(0.5-5Hz)能量 / 关键谱线幅度")
        seg = 10 * int(FS)
        nseg = len(ch["ch1"]) // seg
        print(f"  {'段':>4}{'ch1σ':>9}{'ch2σ':>9}{'ch3σ':>9}"
              f"{'低频ch1':>9}{'低频ch2':>9}{'低频ch3':>9}{'1.11ch1':>9}{'共模σ':>9}")
        for i in range(nseg):
            sl = slice(i * seg, (i + 1) * seg)
            s = [ch[k][sl] for k in ("ch1", "ch2", "ch3")]
            lo = [band_rms(v, 0.5, 5) for v in s]
            a111 = demod(ch["ch1"][sl], 1.11)[0]
            print(f"  {i:>4}{s[0].std():9.2f}{s[1].std():9.2f}{s[2].std():9.2f}"
                  f"{lo[0]:9.2f}{lo[1]:9.2f}{lo[2]:9.2f}{a111:9.3f}{cm[sl].std():9.2f}")

    # ---------------- 4. 与旧板同口径对比
    if old is not None:
        hr("【4】与旧单探头板同口径对比 (同为 19bit 刻度)")
        o = old[:, 0]
        items = [("旧 ch1 (raw)", o)] + [(f"新 {k}", v) for k, v in ch.items()]
        bands = [(0.5, 1.0), (1.0, 5.0), (5.0, 20.0), (20.0, 50.0), (50.0, 100.0),
                 (100.0, 135.0), (135.0, 146.0), (146.0, 200.0), (200.0, 500.0)]
        print("  频带能量 (LSB rms):")
        print(f"  {'频带':<14}" + "".join(f"{n:>14}" for n, _ in items))
        for lo, hi in bands:
            print(f"  {f'{lo:g}-{hi:g}Hz':<14}" +
                  "".join(f"{band_rms(v, lo, hi):14.3f}" for _, v in items))
        w = [band_rms(v, 5, 500) for _, v in items]
        print(f"  {'5-500Hz合计':<14}" + "".join(f"{x:14.3f}" for x in w) +
              "   <- 宽带本底(真实噪声)")
        print(f"  {'1-5Hz合计':<14}" +
              "".join(f"{band_rms(v, 1, 5):14.3f}" for _, v in items) +
              "   <- 低频摆动")
        print()
        print("  关键谱线幅度 (LSB rms):")
        lines = [("1.11 Hz", 1.11), ("2.27 Hz", 2.27), ("3.40 Hz", 3.40),
                 ("12.5 Hz", 12.5), ("50 Hz", 50.0), ("100 Hz", 100.0),
                 ("140.77 Hz", 140.77)]
        print(f"  {'谱线':<12}" + "".join(f"{n:>14}" for n, _ in items))
        for nm, f0 in lines:
            print(f"  {nm:<12}" + "".join(f"{demod(v, f0)[0]:14.4f}" for _, v in items))
        print()
        print("  量化/白噪自检 (逐点差分 sigma, 纯量化理论 0.4082):")
        for nm, v in items:
            d1 = np.diff(v)
            print(f"    {nm:<12} {d1.std():8.4f}  "
                  f"超出量化部分={max(0.0, np.sqrt(max(d1.var() - 1 / 6, 0))):8.4f}")

    # ---------------- 5. 结论线索
    hr("【5】归因线索 (自动汇总)")
    if len(ch) == 3:
        cm = (ch["ch1"] + ch["ch2"] + ch["ch3"]) / 3.0
        d12 = ch["ch1"] - ch["ch2"]
        a111_ch = [demod(ch[k], 1.11)[0] for k in ("ch1", "ch2", "ch3")]
        a111_cm = demod(cm, 1.11)[0]
        a111_d = demod(d12, 1.11)[0]
        print(f"  1.11 Hz: ch1={a111_ch[0]:.3f} ch2={a111_ch[1]:.3f} ch3={a111_ch[2]:.3f}"
              f" | 共模={a111_cm:.3f} 差模={a111_d:.3f}")
        print(f"    -> 共模/单通道 = {a111_cm / max(a111_ch[0], 1e-9):.2f}  "
              f"(≈1 说明三路同步, 板级/环境; ≈0 说明各路独立, 通道级)")
        lo_c = band_rms(cm, 0.5, 5)
        lo_d = band_rms(d12, 0.5, 5)
        print(f"  低频 0.5-5Hz: 共模={lo_c:.3f} 差模={lo_d:.3f}")
        if old is not None:
            print(f"  旧板 1.11 Hz = {demod(old[:, 0], 1.11)[0]:.4f} LSB  "
                  f"vs 新板 ch1 = {a111_ch[0]:.3f} LSB  "
                  f"({a111_ch[0] / max(demod(old[:, 0], 1.11)[0], 1e-9):.0f}x)")


if __name__ == "__main__":
    main()
