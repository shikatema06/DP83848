# -*- coding: utf-8 -*-
"""
三探头板 vs 旧单探头板 —— 噪声归因图表报告 (plotly)

输出: DP83848/tools/report_3ch_vs_legacy.html

包含:
  F1 时域原图对比 (新三通道 + 旧单探头)
  F2 0.5-5 Hz 低频分量波形 (形态判读: 正弦 / 随机游走 / 阶跃)
  F3 PSD 对数图 (板级共模 vs 通道级差模 vs 旧板)
  F4 PSD 0.2-10 Hz 细节 (低频峰簇形态)
  F5 逐 10 s 段的 sigma / 低频能量 / 1.11 Hz 幅度
  F6 频带能量对比
  F7 三通道低频波形互相关
  F8 旧文件 raw 与显示 mV 列的对照 (判断旧系统是否数字滤波)
"""
import os
import sys

import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
from scipy.signal import butter, sosfiltfilt

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

FS = 1000.0
UV = 5000000.0 / 8388608.0 * 32.0          # 19bit 1 LSB = 19.07 uV
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "report_3ch_vs_legacy.html")

NEW = r"C:\Users\hhqk\AppData\Local\Temp\codebuddy-dropped-files\634d289c-3f45-4f13-88d0-dfe1d4bfb066\19bit_test__20261022_091807.csv"
OLD = r"D:\BCU_10_21.csv"


# ----------------------------------------------------------------- helpers
def psd(x, fs=FS):
    n = len(x)
    w = np.hanning(n)
    X = np.fft.rfft((x - x.mean()) * w)
    f = np.fft.rfftfreq(n, 1.0 / fs)
    P = 2.0 * np.abs(X) ** 2 / (fs * np.sum(w ** 2))
    return f, P, f[1] - f[0]


def band(x, lo, hi, fs=FS):
    sos = butter(4, [lo / (fs / 2), hi / (fs / 2)], btype="band", output="sos")
    return sosfiltfilt(sos, x)


def band_rms(x, lo, hi, fs=FS):
    f, P, df = psd(x, fs)
    m = (f >= lo) & (f < hi)
    return float(np.sqrt(np.sum(P[m]) * df))


def demod(x, f0, fs=FS):
    t = np.arange(len(x)) / fs
    z = np.sum((x - x.mean()) * np.exp(-2j * np.pi * f0 * t))
    return 2.0 * abs(z) / len(x), np.degrees(np.angle(z))


CACHE_NPY = os.path.join(os.environ.get("TEMP", "."), "old4.npy")


def load_old(path):
    """支持 .csv / .npy; csv 不存在时退回本机解析缓存并告警"""
    if path.lower().endswith(".npy"):
        a = np.load(path)
        return a[:, 0], a[:, 1], a[:, 2], a[:, 3]
    if not os.path.exists(path):
        if os.path.exists(CACHE_NPY):
            print(f"[!] 旧文件不存在: {path} -> 改用解析缓存 {CACHE_NPY}")
            a = np.load(CACHE_NPY)
            return a[:, 0], a[:, 1], a[:, 2], a[:, 3]
        raise SystemExit(f"找不到旧文件: {path}")
    raw, c1, c2, c3 = [], [], [], []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            p = line.rstrip("\n").split(",")
            if len(p) < 5 or not p[0].isdigit():
                continue
            try:
                raw.append(float(p[0])); c1.append(float(p[1]))
                c2.append(float(p[2])); c3.append(float(p[3]))
            except ValueError:
                pass
    return (np.array(raw), np.array(c1), np.array(c2), np.array(c3))


def kurt(x):
    z = (x - x.mean()) / x.std()
    return float(np.mean(z ** 4))


# ----------------------------------------------------------------- load
df = pd.read_csv(NEW)
ch = {c[:3]: df[f"{c}_raw"].to_numpy(np.float64) for c in ("ch1", "ch2", "ch3")}
o_raw, o_c1, o_c2, o_c3 = load_old(OLD)
n = len(ch["ch1"])

cm = (ch["ch1"] + ch["ch2"] + ch["ch3"]) / 3.0
d12 = ch["ch1"] - ch["ch2"]

print("== 低频形态判读 (0.5-5 Hz 带通后) ==")
morph = {}
for nm, x in list(ch.items()) + [("旧ch1", o_raw)]:
    b = band(x, 0.5, 5.0)
    morph[nm] = b
    crest = np.max(np.abs(b)) / b.std()
    ac = np.correlate(b - b.mean(), b - b.mean(), "full")[len(b) - 1:]
    ac = ac / ac[0]
    tau = int(np.argmax(ac < 0.5)) if np.any(ac < 0.5) else -1
    print(f"  {nm:<7} σ={b.std():8.3f} LSB  峰峰={b.max()-b.min():8.1f}  "
          f"峰峰因数={crest:5.2f}  超峰度={kurt(b):8.2f}  "
          f"自相关半周期≈{tau} ms")

print()
print("== 三通道低频互相关 (0.5-5 Hz) ==")
for a, b in (("ch1", "ch2"), ("ch1", "ch3"), ("ch2", "ch3")):
    c = np.corrcoef(morph[a], morph[b])[0, 1]
    print(f"  corr({a},{b}) = {c:+.4f}")

print()
print("== 旧系统: raw 列 vs 显示 mV 列 的频谱 (判断旧系统是否做过数字滤波) ==")
for nm, x in (("旧raw", o_raw), ("旧mV1", o_c1), ("旧mV2", o_c2)):
    print(f"  {nm:<8} 1-5Hz={band_rms(x, 1, 5):8.4f}  5-500Hz={band_rms(x, 5, 500):8.4f}  "
          f"sigma={x.std():8.3f}  uniq={len(np.unique(x))}")

print()
print("== 残差(去掉 0.5-5Hz) 的相关性: 判断剩余宽带噪声是否三路独立 ==")
res = {k: v - band(v, 0.5, 5.0) for k, v in ch.items()}
for a, b in (("ch1", "ch2"), ("ch1", "ch3"), ("ch2", "ch3")):
    print(f"  resid corr({a},{b}) = {np.corrcoef(res[a], res[b])[0, 1]:+.4f}")
print(f"  resid corr(ch1, 旧raw) = "
      f"{np.corrcoef(res['ch1'][:len(o_raw)], o_raw[:len(ch['ch1'])])[0, 1]:+.4f}")

print()
print("== 逐 10 s 段的低频能量包络 (看是否同涨同落) ==")
seg = 10000
ns = n // seg
env = np.zeros((ns, 3))
for i in range(ns):
    sl = slice(i * seg, (i + 1) * seg)
    for j, k in enumerate(("ch1", "ch2", "ch3")):
        env[i, j] = band_rms(ch[k][sl], 0.5, 5.0)
print("  段:      " + "".join(f"{i:>8}" for i in range(ns)))
for j, k in enumerate(("ch1", "ch2", "ch3")):
    print(f"  {k}低频:  " + "".join(f"{v:8.1f}" for v in env[:, j]))
print(f"  corr(ch1,ch2) 段能量 = {np.corrcoef(env[:,0],env[:,1])[0,1]:+.3f}")
print(f"  corr(ch1,ch3) 段能量 = {np.corrcoef(env[:,0],env[:,2])[0,1]:+.3f}")
print(f"  corr(ch2,ch3) 段能量 = {np.corrcoef(env[:,1],env[:,2])[0,1]:+.3f}")

# ----------------------------------------------------------------- figures
figs = []

# F1 时域
fig = make_subplots(rows=2, cols=1, shared_xaxes=True,
                    subplot_titles=("原始数据 20 s 窗口 (新三探头 vs 旧单探头)",
                                    "去均值后的对比 (注意纵轴刻度差异)"))
DS = 4                                   # 显示降采样 4x (4 ms/点), 控制 HTML 体积
w = slice(0, 20000)
t = np.arange(20000)[::DS] / FS
for k, c in zip(("ch1", "ch2", "ch3"), ("#d62728", "#2ca02c", "#1f77b4")):
    fig.add_trace(go.Scatter(x=t, y=ch[k][w][::DS], name=f"新 {k}",
                             line=dict(width=1), opacity=0.9), row=1, col=1)
fig.add_trace(go.Scatter(x=t, y=o_raw[:20000][::DS], name="旧 ch1",
                         line=dict(width=1, color="#888", dash="dot")), row=1, col=1)
for k, c in zip(("ch1", "ch2", "ch3"), ("#d62728", "#2ca02c", "#1f77b4")):
    fig.add_trace(go.Scatter(x=t, y=ch[k][w][::DS] - ch[k][w].mean(), name=f"新 {k}",
                             line=dict(width=1, color=c)), row=2, col=1)
fig.add_trace(go.Scatter(x=t, y=o_raw[:20000][::DS] - o_raw[:20000].mean(), name="旧 ch1",
                         line=dict(width=1, color="#888", dash="dot")), row=2, col=1)
fig.update_yaxes(title_text="LSB (原始)", row=1, col=1)
fig.update_yaxes(title_text="LSB (去均值)", row=2, col=1)
figs.append(fig)

# F2 低频波形
fig = make_subplots(rows=2, cols=1, shared_xaxes=True,
                    subplot_titles=("0.5-5 Hz 低频分量 60 s 窗口 (三通道 vs 旧)",
                                    "同上, 但三通道画在一起看共模/差模"))
w = slice(0, 60000)
t = np.arange(60000)[::DS] / FS
for k, c in zip(("ch1", "ch2", "ch3"), ("#d62728", "#2ca02c", "#1f77b4")):
    fig.add_trace(go.Scatter(x=t, y=morph[k][w][::DS], name=f"新 {k}",
                             line=dict(width=1, color=c)), row=1, col=1)
fig.add_trace(go.Scatter(x=t, y=morph["旧ch1"][:60000][::DS], name="旧 ch1",
                         line=dict(width=1, color="#888", dash="dot")), row=1, col=1)
for k, c in zip(("ch1", "ch2", "ch3"), ("#d62728", "#2ca02c", "#1f77b4")):
    fig.add_trace(go.Scatter(x=t, y=morph[k][w][::DS], name=f"新 {k}",
                             line=dict(width=1, color=c)), row=2, col=1)
fig.add_trace(go.Scatter(x=t, y=band(cm, 0.5, 5.0)[w][::DS], name="共模",
                         line=dict(width=2, color="#000")), row=2, col=1)
fig.add_trace(go.Scatter(x=t, y=band(d12, 0.5, 5.0)[w][::DS], name="差模 ch1-ch2",
                         line=dict(width=2, color="#ff7f0e")), row=2, col=1)
fig.update_yaxes(title_text="LSB rms", row=1, col=1)
fig.update_yaxes(title_text="LSB rms", row=2, col=1)
figs.append(fig)

# F3 PSD log
def logdec(f, P, keep=1200):
    """对数横轴抽稀: 低频密、高频疏, 控制 HTML 体积"""
    idx = np.arange(1, len(f))
    step = np.maximum(1, (idx / keep).astype(int))
    sel = idx[::1]
    out = [0]
    for i in idx:
        if i - out[-1] >= step[min(i, len(step) - 1)]:
            out.append(i)
    out = np.array(out)
    return f[out], P[out]


fig = go.Figure()
for k, c in zip(("ch1", "ch2", "ch3"), ("#d62728", "#2ca02c", "#1f77b4")):
    f, P, df_ = psd(ch[k])
    fd, Pd = logdec(f, P)
    fig.add_trace(go.Scatter(x=fd, y=10 * np.log10(Pd + 1e-12), name=f"新 {k}",
                             line=dict(width=1, color=c)))
f, P, _ = psd(cm)
fd, Pd = logdec(f, P)
fig.add_trace(go.Scatter(x=fd, y=10 * np.log10(Pd + 1e-12), name="共模",
                         line=dict(width=2, color="#000")))
f, P, _ = psd(d12)
fd, Pd = logdec(f, P)
fig.add_trace(go.Scatter(x=fd, y=10 * np.log10(Pd + 1e-12), name="差模 ch1-ch2",
                         line=dict(width=2, color="#ff7f0e")))
f, P, _ = psd(o_raw)
fd, Pd = logdec(f, P)
fig.add_trace(go.Scatter(x=fd, y=10 * np.log10(Pd + 1e-12), name="旧 ch1",
                         line=dict(width=2, color="#888", dash="dot")))
fig.update_xaxes(type="log", title_text="频率 (Hz)")
fig.update_yaxes(title_text="PSD (dB / LSB²/Hz)")
fig.update_layout(title="F3 全频段 PSD (对数)", xaxis_type="log")
figs.append(fig)

# F4 PSD 0.2-10 Hz
fig = go.Figure()
for k, c in zip(("ch1", "ch2", "ch3"), ("#d62728", "#2ca02c", "#1f77b4")):
    f, P, _ = psd(ch[k])
    m = (f >= 0.2) & (f <= 10)
    fig.add_trace(go.Scatter(x=f[m], y=P[m], name=f"新 {k}",
                             line=dict(width=1.5, color=c)))
f, P, _ = psd(o_raw)
m = (f >= 0.2) & (f <= 10)
fig.add_trace(go.Scatter(x=f[m], y=P[m], name="旧 ch1",
                         line=dict(width=2, color="#888", dash="dot")))
fig.update_xaxes(title_text="频率 (Hz)")
fig.update_yaxes(title_text="PSD (LSB²/Hz)")
fig.update_layout(title="F4 低频段 PSD 细节 0.2-10 Hz (看峰簇=窄带/宽带随机)")
figs.append(fig)

# F5 逐段
fig = make_subplots(rows=3, cols=1, shared_xaxes=True,
                    subplot_titles=("每 10 s 段 σ (LSB)", "每 10 s 段 0.5-5 Hz 能量 (LSB rms)",
                                    "每 10 s 段 1.11 Hz 幅度 (LSB rms)"))
xs = list(range(ns))
for k, c in zip(("ch1", "ch2", "ch3"), ("#d62728", "#2ca02c", "#1f77b4")):
    s = [ch[k][i * seg:(i + 1) * seg].std() for i in range(ns)]
    fig.add_trace(go.Bar(x=xs, y=s, name=k, marker_color=c), row=1, col=1)
    fig.add_trace(go.Bar(x=xs, y=env[:, ("ch1", "ch2", "ch3").index(k)],
                         name=k, marker_color=c, showlegend=False), row=2, col=1)
    a = [demod(ch[k][i * seg:(i + 1) * seg], 1.11)[0] for i in range(ns)]
    fig.add_trace(go.Bar(x=xs, y=a, name=k, marker_color=c, showlegend=False), row=3, col=1)
figs.append(fig)

# F6 频带能量
bands = [(0.5, 1), (1, 5), (5, 20), (20, 50), (50, 100), (100, 135),
         (135, 146), (146, 200), (200, 500)]
items = [("旧 ch1", o_raw), ("新 ch1", ch["ch1"]), ("新 ch2", ch["ch2"]), ("新 ch3", ch["ch3"])]
fig = go.Figure()
for nm, x in items:
    fig.add_trace(go.Bar(x=[f"{lo:g}-{hi:g}" for lo, hi in bands],
                         y=[band_rms(x, lo, hi) for lo, hi in bands], name=nm))
fig.update_xaxes(title_text="频带 (Hz)")
fig.update_yaxes(title_text="幅度 (LSB rms)")
fig.update_layout(barmode="group", title="F6 频带能量对比 (对数纵轴更清楚)")
fig.update_yaxes(type="log")
figs.append(fig)

# F7 互相关热图
names = ["ch1", "ch2", "ch3"]
M = np.zeros((3, 3))
for i, a in enumerate(names):
    for j, b in enumerate(names):
        M[i, j] = np.corrcoef(morph[a], morph[b])[0, 1]
fig = go.Figure(go.Heatmap(z=M, x=names, y=names, zmin=-1, zmax=1,
                           colorscale="RdBu_r",
                           text=[[f"{v:+.3f}" for v in r] for r in M]))
fig.update_layout(title="F7 三通道 0.5-5 Hz 波形互相关", xaxis_title="", yaxis_title="")
figs.append(fig)

# F8 旧系统 raw vs 显示列
fig = make_subplots(rows=2, cols=1, shared_xaxes=True,
                    subplot_titles=("旧系统 raw 列 (前 30 s)", "旧系统显示 mV 列 (前 30 s, 同一时间轴)"))
w = slice(0, 30000)
t = np.arange(30000)[::DS] / FS
fig.add_trace(go.Scatter(x=t, y=o_raw[w][::DS], name="旧 raw (LSB)"), row=1, col=1)
fig.add_trace(go.Scatter(x=t, y=o_c1[w][::DS], name="旧 mV1 (显示值)",
                         line=dict(color="#2ca02c")), row=2, col=1)
fig.add_trace(go.Scatter(x=t, y=o_c2[w][::DS], name="旧 mV2 (显示值)",
                         line=dict(color="#ff7f0e")), row=2, col=1)
figs.append(fig)

# ----------------------------------------------------------------- write
html = ["<html><head><meta charset='utf-8'><title>三探头 vs 旧单探头 噪声归因</title>",
        "<style>body{font-family:Segoe UI,Microsoft YaHei,sans-serif;margin:24px;background:#fff}",
        "h1{font-size:20px}h2{font-size:16px;margin-top:8px;border-left:4px solid #4472c4;padding-left:8px}",
        ".note{background:#f5f7fa;border:1px solid #dde;padding:10px 14px;border-radius:6px;"
        "white-space:pre-wrap;font-family:Consolas,monospace;font-size:12px;line-height:1.55}",
        "</style><body>",
        "<h1>三探头板 vs 旧单探头板 —— 波动来源归因报告</h1>",
        "<div class='note'>新数据: 19bit 三探头板 (207.1 s, 零丢帧)\n"
        "旧数据: D:\\BCU_10_21.csv 单探头板 (168.5 s)\n"
        "点率: 两边均按 1 kHz (1 ms 一行) 处理; 1 LSB(19bit) = 19.07 uV\n"
        "旧文件无可靠时间戳, 点率为推定值 (与旧系统 1 ms 块一致)</div>"]
for i, fig in enumerate(figs, 1):
    html.append(f"<h2>F{i}</h2>")
    html.append(fig.to_html(full_html=False, include_plotlyjs="cdn"))
html.append("</body></html>")
with open(OUT, "w", encoding="utf-8") as f:
    f.write("\n".join(html))
print()
print("报告已生成:", OUT)
