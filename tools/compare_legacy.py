# -*- coding: utf-8 -*-
"""
新旧数据对比工具 (19bit 兼容模式验证)

用途:
    固件切到 19bit (AD7767_STREAM_BITS=19) 录一段新数据, 用本脚本和旧单探头
    系统的 D:\\BCU_10_21.csv 逐项对账, 判断"刻度/格式是否已经一致"。

两边都是 1 kHz 点率(每点 = 32 个 32kSPS 样本的 1ms 块平均), 带宽相同,
可以直接比 LSB rms。

用法:
    python tools/compare_legacy.py <新CSV>
    python tools/compare_legacy.py <新CSV> --old D:\\BCU_10_21.csv --ch ch1_raw
    python tools/compare_legacy.py <新CSV> --no-old      # 只看新数据自己
"""
import argparse
import os
import sys

import numpy as np
import pandas as pd

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

FS = 1000.0          # 点率(Hz): 新旧一致
DEFAULT_OLD = r"D:\BCU_10_21.csv"


# ---------------------------------------------------------------- 读取
def load_new(path, col):
    df = pd.read_csv(path)
    if col not in df.columns:
        cands = [c for c in df.columns if c.startswith("ch")]
        raise SystemExit(f"列 '{col}' 不存在。可用列: {list(df.columns)}\n"
                         f"三探头列里挑一个, 例如 {cands}")
    x = df[col].to_numpy(np.float64)
    return x[np.isfinite(x)], df


def load_old(path, col):
    """旧文件是逗号分隔的纯文本, 第 1 列是 raw (19bit 整数)"""
    vals = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            p = line.rstrip("\n").split(",")
            if len(p) >= 5 and p[0].isdigit():
                vals.append(int(p[0]))
    return np.array(vals, dtype=np.float64)


# ---------------------------------------------------------------- 频谱
def psd(x, fs=FS):
    """单边 PSD, 归一化到 LSB^2/Hz。积分后应等于时域方差 (白噪声验证用)"""
    n = len(x)
    w = np.hanning(n)
    X = np.fft.rfft((x - x.mean()) * w)
    f = np.fft.rfftfreq(n, 1 / fs)
    P = 2.0 * np.abs(X) ** 2 / (fs * np.sum(w ** 2))
    return f, P, f[1] - f[0]


def band(x, lo, hi, fs=FS):
    f, P, df = psd(x, fs)
    m = (f >= lo) & (f < hi)
    return float(np.sqrt(np.sum(P[m]) * df))


def sq_bands(x, edges, fs=FS):
    f, P, df = psd(x, fs)
    out = []
    for lo, hi in edges:
        m = (f >= lo) & (f < hi)
        out.append(float(np.sqrt(np.sum(P[m]) * df)))
    return out


def line_amp(x, f0, fs=FS):
    """单根谱线的幅度 (LSB rms), 抛物线插值细化峰值"""
    f, P, df = psd(x, fs)
    k = int(np.argmin(np.abs(f - f0)))
    if k <= 0 or k >= len(P) - 1:
        return 0.0
    a, b, c = P[k - 1], P[k], P[k + 1]
    den = (a - 2 * b + c)
    d = 0.5 * (a - c) / den if den != 0 else 0.0
    return float(np.sqrt(max(b + 0.25 * (a - c) * d, 0.0) * df))


def sdr_check(x, fs=FS):
    """PSD 积分 / 时域方差。接近 1 说明能量都在带宽内 (没有带宽外的东西)"""
    f, P, df = psd(x, fs)
    return float(np.sum(P[1:]) * df / np.var(x))


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv", help="新录的 CSV (19bit 模式)")
    ap.add_argument("--old", default=DEFAULT_OLD, help="旧系统 CSV")
    ap.add_argument("--ch", default="ch1_raw", help="用哪个通道比 (默认 ch1_raw)")
    ap.add_argument("--no-old", action="store_true", help="只分析新数据, 不和旧的比")
    args = ap.parse_args()

    if not os.path.exists(args.csv):
        raise SystemExit(f"找不到文件: {args.csv}")

    new, df = load_new(args.csv, args.ch)
    old = None
    if not args.no_old:
        if not os.path.exists(args.old):
            print(f"[!] 旧文件不存在: {args.old}  (跳过对比, 只分析新数据)")
        else:
            old = load_old(args.old, "raw")

    print("=" * 78)
    print(f"新数据: {args.csv}   通道={args.ch}   点数={len(new)}   "
          f"时长={len(new) / FS:.1f}s")
    if old is not None:
        print(f"旧数据: {args.old}   raw 列   点数={len(old)}   "
              f"时长={len(old) / FS:.1f}s")
    print("=" * 78)

    # ---- 基本量 ----
    print()
    print("【1】基本量 (同刻度 LSB)")
    hdr = f"  {'项目':<26}{'旧':>14}{'新':>14}{'新/旧':>10}"
    print(hdr)
    rows = [
        ("DC (LSB)", lambda x: x.mean()),
        ("sigma (LSB rms)", lambda x: x.std()),
        ("峰峰 (LSB)", lambda x: x.max() - x.min()),
        ("不同取值个数", lambda x: float(len(np.unique(x.astype(int))))),
        ("PSD积分/方差", lambda x: sdr_check(x)),
    ]
    for name, fn in rows:
        a = fn(old) if old is not None else None
        b = fn(new)
        sa = f"{a:14.3f}" if a is not None else f"{'—':>14}"
        ra = f"{b / a:9.2f}x" if (a is not None and abs(a) > 1e-9) else f"{'—':>10}"
        print(f"  {name:<26}{sa}{b:14.3f}{ra}")

    # ---- 频带 ----
    edges = [(0.0, 1.0), (1.0, 5.0), (5.0, 20.0), (20.0, 50.0), (50.0, 100.0),
             (100.0, 135.0), (135.0, 146.0), (146.0, 200.0), (200.0, 500.0)]
    bn = sq_bands(new, edges)
    bo = sq_bands(old, edges) if old is not None else None
    print()
    print("【2】频带能量 (LSB rms)")
    print(f"  {'频带':<16}{'旧':>14}{'新':>14}{'新/旧':>10}")
    for (lo, hi), b in zip(edges, bn):
        a = bo[edges.index((lo, hi))] if bo is not None else None
        sa = f"{a:14.3f}" if a is not None else f"{'—':>14}"
        ra = f"{b / a:9.2f}x" if (a is not None and a > 1e-9) else f"{'—':>10}"
        print(f"  {f'{lo:g}-{hi:g} Hz':<16}{sa}{b:14.3f}{ra}")

    # ---- 关键谱线 ----
    lines = [("1.11 Hz  (机械摆动)", 1.11),
             ("2.27 Hz  (2次谐波)", 2.27),
             ("140.77 Hz (差模干扰)", 140.77),
             ("12.5 Hz  (帧率伪迹)", 12.5),
             ("25 Hz / 50 Hz (工频)", 25.0),
             ("50 Hz    (工频)", 50.0)]
    print()
    print("【3】关键谱线幅度 (LSB rms)")
    print(f"  {'谱线':<26}{'旧':>14}{'新':>14}{'新/旧':>10}")
    for name, f0 in lines:
        a = line_amp(old, f0) if old is not None else None
        b = line_amp(new, f0)
        sa = f"{a:14.4f}" if a is not None else f"{'—':>14}"
        ra = f"{b / a:9.2f}x" if (a is not None and a > 1e-9) else f"{'—':>10}"
        print(f"  {name:<26}{sa}{b:14.4f}{ra}")

    # ---- 量化噪声底 ----
    print()
    print("【4】量化/截断噪声底自检")
    d1 = np.diff(new)
    q_theory = 1.0 / np.sqrt(6.0)
    print(f"  新数据逐点差分 sigma = {d1.std():.4f} LSB "
          f"(纯量化理论值 {q_theory:.4f})")
    print(f"  → 差分里超出纯量化的部分 = {max(0.0, np.sqrt(max(d1.var() - q_theory ** 2, 0))):.4f} LSB")
    print(f"  → 19bit 下 1 LSB = 19.07 uV (24bit 的 32 倍)")
    if old is not None:
        d1o = np.diff(old)
        print(f"  旧数据逐点差分 sigma = {d1o.std():.4f} LSB "
              f"(纯量化理论值 {q_theory:.4f})")
        print(f"  → 旧数据超出纯量化部分 = "
              f"{max(0.0, np.sqrt(max(d1o.var() - q_theory ** 2, 0))):.4f} LSB")
    print()
    print("  判读: 差分 sigma 明显大于 1/√6 说明还有 19bit 截断台阶 + 宽带噪声;")
    print("        两者接近说明新数据已经退化到和旧数据一样的刻度。")


if __name__ == "__main__":
    main()
