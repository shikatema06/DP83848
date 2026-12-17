#!/usr/bin/env python3
"""Rigorous spectral/time-frequency analysis of the two AD7767 CSV recordings.

Outputs only into _analysis/: JSON numeric results and Plotly HTML figures.
No project source files are modified.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path

import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
from scipy import signal
from scipy.optimize import least_squares
from scipy.stats import linregress, pearsonr

FS = 1000.0
LSB_UV = 19.07
ROOT = Path(r"C:/Vscode_project/AD7767_three_probe_high_precision")
OUT = ROOT / "_analysis"
REC = ROOT / "host_app" / "recordings"
FILES = {
    "164918": REC / "ad7767_record_19bit_20261209_164918.csv",
    "162407": REC / "ad7767_record_19bit_20261209_162407.csv",
}
CHANS = ["ch1_lsb", "ch2_lsb", "ch3_lsb"]
CH_LABEL = {"ch1_lsb": "CH1", "ch2_lsb": "CH2", "ch3_lsb": "CH3"}

OUT.mkdir(parents=True, exist_ok=True)


def clean(obj):
    if isinstance(obj, dict):
        return {str(k): clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [clean(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return clean(obj.tolist())
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.floating):
        return float(obj)
    if isinstance(obj, complex):
        return {"re": float(obj.real), "im": float(obj.imag)}
    if isinstance(obj, np.complexfloating):
        return {"re": float(np.real(obj)), "im": float(np.imag(obj))}
    return obj


def wrap_deg(x):
    return (float(np.degrees(x)) + 180.0) % 360.0 - 180.0


def wrap360_deg(x):
    return float(np.degrees(x)) % 360.0


def phase_diff_deg(a, b):
    """Smallest circular difference a-b in degrees, [-180, 180)."""
    return wrap_deg(np.radians(a - b))


def det(y):
    return signal.detrend(np.asarray(y, dtype=float), type="linear")


def amp_fft(y, window="hann", nfft=None):
    """Single-sided peak-amplitude FFT after linear detrending and window gain correction."""
    x = det(y)
    n = len(x)
    if window == "boxcar":
        w = np.ones(n)
        scale = 2.0 / n
    else:
        w = signal.get_window(window, n)
        scale = 2.0 / np.sum(w)
    if nfft is None:
        nfft = n
    f = np.fft.rfftfreq(nfft, d=1.0 / FS)
    X = np.fft.rfft(x * w, n=nfft)
    a = np.abs(X) * scale
    a[0] = 0.0
    return f, a


def amp_welch(y, nperseg=8192):
    f, P = signal.welch(
        y,
        fs=FS,
        window="hann",
        nperseg=nperseg,
        noverlap=nperseg // 2,
        detrend="linear",
        scaling="spectrum",
    )
    a = np.sqrt(2.0 * np.maximum(P, 0.0))
    a[0] = 0.0
    return f, a


def amp_periodogram_zero(y, factor=8):
    """Hann periodogram with 2^k zero padding; interpolation only, not true resolution gain."""
    x = det(y)
    n = len(x)
    nfft = 2 ** int(np.ceil(np.log2(n * factor)))
    f, P = signal.periodogram(
        x,
        fs=FS,
        window="hann",
        nfft=nfft,
        detrend=False,
        scaling="spectrum",
    )
    a = np.sqrt(2.0 * np.maximum(P, 0.0))
    a[0] = 0.0
    return f, a, nfft


def top_peaks(f, a, fmin, fmax, distance_hz, n=8):
    mask = (f >= fmin) & (f <= fmax)
    ff = f[mask]
    aa = a[mask]
    if len(ff) < 3:
        return []
    df = ff[1] - ff[0]
    dist = max(1, int(round(distance_hz / df)))
    idx, props = signal.find_peaks(aa, distance=dist, prominence=0.0)
    if len(idx) == 0:
        return []
    order = np.argsort(aa[idx])[::-1][:n]
    return [
        {
            "freq_hz": float(ff[idx[k]]),
            "amp_lsb_peak": float(aa[idx[k]]),
            "prominence_lsb": float(props["prominences"][k]),
        }
        for k in order
    ]


def design_sines(t, freqs, trend=True):
    tau = t - np.mean(t)
    cols = [np.ones_like(t)]
    if trend:
        cols.append(tau)
    for f in freqs:
        cols.append(np.cos(2.0 * np.pi * f * tau))
        cols.append(np.sin(2.0 * np.pi * f * tau))
    return np.column_stack(cols), tau


def fit_sines(y, t, freqs, trend=True):
    """Linear least-squares multi-sine fit.

    Model: y = c0 + c1*(t-tmean) + sum_k R_k*cos(2*pi*f_k*t - phi_k)
    phi_k is returned in [0,360) degrees.
    """
    y = np.asarray(y, dtype=float)
    X, tau = design_sines(t, freqs, trend=trend)
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    resid = y - X @ coef
    rss = float(resid @ resid)
    rmse = math.sqrt(rss / len(y))
    tones = []
    start = 2 if trend else 1
    for k, f in enumerate(freqs):
        c = coef[start + 2 * k]
        s = coef[start + 2 * k + 1]
        A = math.hypot(c, s)
        psi = math.atan2(s, c)  # phase relative to tau=t-tmean
        phi = (psi + 2.0 * np.pi * f * np.mean(t)) % (2.0 * np.pi)
        snr = 20.0 * math.log10((A / math.sqrt(2.0)) / rmse) if rmse > 0 else float("inf")
        tones.append(
            {
                "freq_hz": float(f),
                "amp_lsb_peak": float(A),
                "amp_lsb_pp": float(2.0 * A),
                "amp_mV_peak": float(A * LSB_UV / 1000.0),
                "phase_deg_cos_phi": wrap360_deg(phi),
                "snr_db_vs_residual_rms": float(snr),
            }
        )
    model_rms = math.sqrt(sum(x["amp_lsb_peak"] ** 2 for x in tones) / 2.0)
    total_snr = 20.0 * math.log10(model_rms / rmse) if rmse > 0 else float("inf")
    return {
        "coef": coef.tolist(),
        "resid": resid,
        "rss": rss,
        "rmse_lsb": float(rmse),
        "tones": tones,
        "model_rms_lsb": float(model_rms),
        "snr_total_db_vs_residual_rms": float(total_snr),
    }


def fit_free_single(y, t, f0, width):
    lo = max(0.05, f0 - width)
    hi = f0 + width

    def fun(p):
        return fit_sines(y, t, [float(p[0])])["resid"]

    res = least_squares(
        fun,
        np.array([f0]),
        bounds=(np.array([lo]), np.array([hi])),
        xtol=1e-12,
        ftol=1e-12,
        gtol=1e-12,
        max_nfev=500,
    )
    out = fit_sines(y, t, [float(res.x[0])])
    return out, float(res.cost)


def fit_free_two(y, t, f_low0, f_high0, low_width=0.20, high_width=0.15):
    """Fit two sinusoids to one channel with both frequencies optimized."""
    lo_bounds = (max(0.05, f_low0 - low_width), f_high0 - high_width)
    hi_bounds = (f_low0 + low_width, f_high0 + high_width)

    def fun(p):
        fl, fh = float(p[0]), float(p[1])
        if not (fl < fh):
            return np.full(len(t), 1e6)
        return fit_sines(y, t, [fl, fh])["resid"]

    res = least_squares(
        fun,
        np.array([f_low0, f_high0]),
        bounds=(np.array(lo_bounds), np.array(hi_bounds)),
        xtol=1e-12,
        ftol=1e-12,
        gtol=1e-12,
        max_nfev=1000,
    )
    out = fit_sines(y, t, [float(res.x[0]), float(res.x[1])])
    return out, float(res.cost)


def refine_high_line(y, t, f_low, f_high, f_line0, width=2.0):
    """Fit a higher-frequency line while keeping the two refined low frequencies fixed."""
    lo = max(5.0, f_line0 - width)
    hi = f_line0 + width

    def fun(p):
        return fit_sines(y, t, [f_low, f_high, float(p[0])])["resid"]

    res = least_squares(
        fun,
        np.array([f_line0]),
        bounds=(np.array([lo]), np.array([hi])),
        xtol=1e-12,
        ftol=1e-12,
        gtol=1e-12,
        max_nfev=500,
    )
    return fit_sines(y, t, [f_low, f_high, float(res.x[0])])


def joint_two_freqs(ch_data, t, f_low0, f_high0):
    def fun(p):
        lo, hi = float(p[0]), float(p[1])
        if not (lo < hi):
            return np.full(3 * len(t), 1e6)
        return np.concatenate([fit_sines(y, t, [lo, hi])["resid"] for y in ch_data])

    res = least_squares(
        fun,
        np.array([f_low0, f_high0]),
        bounds=(np.array([0.20, 0.75]), np.array([0.70, 1.00])),
        xtol=1e-12,
        ftol=1e-12,
        gtol=1e-12,
        max_nfev=1000,
    )
    return float(res.x[0]), float(res.x[1]), float(res.cost)


def dft_complex_at_freq(y, f):
    """Complex single-sided amplitude R*exp(-i*phi) at f, after linear detrending."""
    x = det(y)
    n = len(x)
    tt = np.arange(n) / FS
    z = np.sum(x * np.exp(-1j * 2.0 * np.pi * f * tt)) * 2.0 / n
    return complex(z)


def acf_peaks(y, max_lag_frac=0.5, min_lag=500, n_out=5):
    x = det(y)
    n = len(x)
    ac = signal.correlate(x, x, mode="full", method="fft")[n - 1 :]
    ac = ac / ac[0]
    max_lag = int(n * max_lag_frac)
    seg = ac[min_lag:max_lag]
    idx, _ = signal.find_peaks(seg, distance=max(50, int(0.18 * FS)), prominence=0.0)
    if len(idx) == 0:
        return []
    order = np.argsort(seg[idx])[::-1][:n_out]
    return [
        {
            "lag_samples": int(min_lag + idx[k]),
            "period_s": float((min_lag + idx[k]) / FS),
            "freq_hz": float(FS / (min_lag + idx[k])),
            "acf": float(seg[idx[k]]),
        }
        for k in order
    ]


def corr_matrix(detrended):
    out = {}
    for i in range(3):
        for j in range(i + 1, 3):
            r, p = pearsonr(detrended[i], detrended[j])
            out[f"{CH_LABEL[CHANS[i]]}-{CH_LABEL[CHANS[j]]}"] = {
                "pearson_r": float(r),
                "p_value": float(p),
            }
    return out


def csd_phase_at(ys, f):
    out = {}
    for i in range(3):
        for j in range(i + 1, 3):
            fq, P = signal.csd(
                ys[i],
                ys[j],
                fs=FS,
                window="hann",
                nperseg=8192,
                noverlap=4096,
                detrend="linear",
            )
            k = int(np.argmin(np.abs(fq - f)))
            out[f"{CH_LABEL[CHANS[i]]}-{CH_LABEL[CHANS[j]]}"] = {
                "welch_bin_hz": float(fq[k]),
                "phase_deg_Pxy": wrap_deg(np.angle(P[k])),
                "coherence": None,
            }
            fq2, C = signal.coherence(
                ys[i], ys[j], fs=FS, window="hann", nperseg=8192, noverlap=4096, detrend="linear"
            )
            k2 = int(np.argmin(np.abs(fq2 - f)))
            out[f"{CH_LABEL[CHANS[i]]}-{CH_LABEL[CHANS[j]]}"]["coherence"] = float(C[k2])
    return out


def line_amplitudes(y, t, line_freqs):
    out = {}
    for f in line_freqs:
        fit = fit_sines(y, t, [f])
        out[f"{f:g}Hz"] = {
            "freq_hz": float(f),
            "amp_lsb_peak": fit["tones"][0]["amp_lsb_peak"],
            "amp_lsb_pp": fit["tones"][0]["amp_lsb_pp"],
            "snr_db": fit["tones"][0]["snr_db_vs_residual_rms"],
        }
    return out


def temp_humi_stats(df, t, detrended, f_low, f_high):
    out = {}
    for col in ["temp_C", "humi_pct"]:
        v = df[col].to_numpy(float)
        dif = np.diff(v)
        uniq, cnt = np.unique(v, return_counts=True)
        dv = det(v)
        dv_std = float(np.std(dv))
        corr = {}
        for i, ch in enumerate(CHANS):
            if dv_std > 0:
                r, p = pearsonr(dv, detrended[i])
                corr[CH_LABEL[ch]] = {"pearson_r": float(r), "p_value": float(p)}
            else:
                corr[CH_LABEL[ch]] = {"pearson_r": None, "p_value": None}
        amp_low = fit_sines(v, t, [f_low])["tones"][0]["amp_lsb_peak"] if False else None
        # Units are degC or percent, but fit_sines labels LSB; keep raw numeric amplitude.
        fl = fit_sines(v, t, [f_low])
        fh = fit_sines(v, t, [f_high])
        out[col] = {
            "min": float(np.min(v)),
            "max": float(np.max(v)),
            "mean": float(np.mean(v)),
            "std": float(np.std(v)),
            "unique_count": int(len(uniq)),
            "most_common_value": float(uniq[int(np.argmax(cnt))]),
            "most_common_fraction": float(cnt.max() / len(v)),
            "change_count": int(np.sum(dif != 0)),
            "change_rate_per_s": float(np.sum(dif != 0) / (len(v) / FS)),
            "detrended_std": dv_std,
            "corr_with_detrended_channels": corr,
            "amplitude_at_f_low": fl["tones"][0]["amp_lsb_peak"],
            "amplitude_at_f_high": fh["tones"][0]["amp_lsb_peak"],
        }
    return out


def segment_analysis(y_by_ch, t, f_low, f_high, nseg_amp=8, nseg_freq=4):
    n = len(t)
    amp_edges = np.linspace(0, n, nseg_amp + 1, dtype=int)
    freq_edges = np.linspace(0, n, nseg_freq + 1, dtype=int)
    amps = []
    freqs = []
    for k in range(nseg_amp):
        a, b = amp_edges[k], amp_edges[k + 1]
        rec = {"segment": k + 1, "start_s": float(t[a]), "end_s": float(t[b - 1]), "channels": {}}
        for ch in CHANS:
            yseg = y_by_ch[ch][a:b]
            fit_l = fit_sines(yseg, t[a:b], [f_low], trend=True)
            fit_h = fit_sines(yseg, t[a:b], [f_high], trend=True)
            rec["channels"][CH_LABEL[ch]] = {
                "f_low_amp_lsb_peak": fit_l["tones"][0]["amp_lsb_peak"],
                "f_high_amp_lsb_peak": fit_h["tones"][0]["amp_lsb_peak"],
                "f_low_phase_deg": fit_l["tones"][0]["phase_deg_cos_phi"],
                "f_high_phase_deg": fit_h["tones"][0]["phase_deg_cos_phi"],
            }
        amps.append(rec)
    for k in range(nseg_freq):
        a, b = freq_edges[k], freq_edges[k + 1]
        rec = {"segment": k + 1, "start_s": float(t[a]), "end_s": float(t[b - 1]), "channels": {}}
        for ch in CHANS:
            yseg = y_by_ch[ch][a:b]
            fit_l, _ = fit_free_single(yseg, t[a:b], f_low, 0.25)
            fit_h, _ = fit_free_single(yseg, t[a:b], f_high, 0.15)
            rec["channels"][CH_LABEL[ch]] = {
                "f_low_fit_hz": fit_l["tones"][0]["freq_hz"],
                "f_low_amp_lsb_peak": fit_l["tones"][0]["amp_lsb_peak"],
                "f_high_fit_hz": fit_h["tones"][0]["freq_hz"],
                "f_high_amp_lsb_peak": fit_h["tones"][0]["amp_lsb_peak"],
            }
        freqs.append(rec)
    # Drift slopes using amplitude segments and fixed global frequencies.
    slopes = {}
    midtimes = np.array([0.5 * (r["start_s"] + r["end_s"]) for r in amps])
    for ch in CHANS:
        sl = {}
        for key, freq_name in [
            ("f_low_amp_lsb_peak", "f_low"),
            ("f_high_amp_lsb_peak", "f_high"),
        ]:
            vals = np.array([r["channels"][CH_LABEL[ch]][key] for r in amps])
            reg = linregress(midtimes, vals)
            sl[freq_name] = {
                "slope_lsb_per_s": float(reg.slope),
                "slope_lsb_per_min": float(reg.slope * 60.0),
                "r_value": float(reg.rvalue),
                "p_value": float(reg.pvalue),
                "mean_amp": float(np.mean(vals)),
                "cv": float(np.std(vals) / np.mean(vals)) if np.mean(vals) != 0 else None,
            }
        slopes[CH_LABEL[ch]] = sl
    return {"amplitude_segments_8": amps, "frequency_segments_4": freqs, "amplitude_drift_slopes": slopes}


def analyze_file(key, path):
    df = pd.read_csv(path)
    n = len(df)
    t = np.arange(n, dtype=float) / FS
    sample_ok = bool(np.array_equal(df["sample_idx"].to_numpy(), np.arange(n)))
    seq = df["frame_seq"].to_numpy()
    dseq = np.diff(seq)
    seq_vals, seq_cnt = np.unique(dseq, return_counts=True)

    y = {ch: df[ch].to_numpy(float) for ch in CHANS}
    dx = {ch: det(y[ch]) for ch in CHANS}

    spectra = {}
    for ch in CHANS:
        ff, af = amp_fft(y[ch], window="hann", nfft=n)
        fw, aw = amp_welch(y[ch], nperseg=8192)
        fp, ap, nfft = amp_periodogram_zero(y[ch], factor=8)
        spectra[ch] = {
            "full_fft_hann": {
                "nfft": int(n),
                "df_hz": float(FS / n),
                "peaks_0p1_5Hz": top_peaks(ff, af, 0.1, 5.0, 0.15, 10),
                "peaks_5_500Hz": top_peaks(ff, af, 5.0, 500.0, 1.0, 10),
                "_f": ff,
                "_a": af,
            },
            "welch_nperseg8192": {
                "nperseg": 8192,
                "df_hz": float(FS / 8192),
                "peaks_0p1_5Hz": top_peaks(fw, aw, 0.1, 5.0, 0.15, 10),
                "peaks_5_500Hz": top_peaks(fw, aw, 5.0, 500.0, 1.0, 10),
                "_f": fw,
                "_a": aw,
            },
            "zero_padded_periodogram": {
                "nfft": int(nfft),
                "df_hz": float(FS / nfft),
                "peaks_0p1_5Hz": top_peaks(fp, ap, 0.1, 5.0, 0.15, 10),
                "peaks_5_500Hz": top_peaks(fp, ap, 5.0, 500.0, 1.0, 10),
                "_f": fp,
                "_a": ap,
            },
        }

    # Initial frequencies: strongest low-band peak per channel, and high-band peak per channel.
    low0 = []
    high0 = []
    for ch in CHANS:
        p = spectra[ch]["zero_padded_periodogram"]
        low0.append(p["peaks_0p1_5Hz"][0]["freq_hz"])
        hp = [x for x in p["peaks_0p1_5Hz"] if 0.75 <= x["freq_hz"] <= 1.0]
        high0.append(hp[0]["freq_hz"] if hp else 0.87)
    f_low_init = float(np.median(low0))
    f_high_init = float(np.median(high0))
    f_low, f_high, joint_cost = joint_two_freqs(
        [y[ch] for ch in CHANS], t, f_low_init, f_high_init
    )

    # Per-channel exact two-tone fit with common global frequencies, plus per-channel free two-tone refinement.
    fits_global = {}
    fits_free = {}
    high_lines = {}
    dft_coeffs = {}
    for ch in CHANS:
        fits_global[ch] = fit_sines(y[ch], t, [f_low, f_high])
        fl, _ = fit_free_single(y[ch], t, f_low, 0.18)
        fh, _ = fit_free_single(y[ch], t, f_high, 0.12)
        free_two, _ = fit_free_two(y[ch], t, f_low, f_high)
        fits_free[ch] = {
            "f_low": fl,
            "f_high": fh,
            "two_tone": free_two,
        }
        dft_coeffs[ch] = {
            "f_low": dft_complex_at_freq(y[ch], f_low),
            "f_high": dft_complex_at_freq(y[ch], f_high),
        }
        hl = []
        for peak in spectra[ch]["zero_padded_periodogram"]["peaks_5_500Hz"]:
            if len(hl) >= 2:
                break
            if all(abs(peak["freq_hz"] - x["initial_freq_hz"]) > 2.0 for x in hl):
                fit3 = refine_high_line(
                    y[ch],
                    t,
                    free_two["tones"][0]["freq_hz"],
                    free_two["tones"][1]["freq_hz"],
                    peak["freq_hz"],
                    width=2.0,
                )
                hl.append(
                    {
                        "initial_freq_hz": float(peak["freq_hz"]),
                        "initial_amp_lsb_peak": float(peak["amp_lsb_peak"]),
                        "fit": fit3,
                    }
                )
        high_lines[ch] = hl

    # Common-mode and pairwise differences.
    derived = {
        "CM=(ch1+ch2+ch3)/3": (y["ch1_lsb"] + y["ch2_lsb"] + y["ch3_lsb"]) / 3.0,
        "D12=ch1-ch2": y["ch1_lsb"] - y["ch2_lsb"],
        "D13=ch1-ch3": y["ch1_lsb"] - y["ch3_lsb"],
        "D23=ch2-ch3": y["ch2_lsb"] - y["ch3_lsb"],
    }
    derived_stats = {}
    for name, v in derived.items():
        fit = fit_sines(v, t, [f_low, f_high])
        fp, ap, _ = amp_periodogram_zero(v, factor=8)
        derived_stats[name] = {
            "mean_lsb": float(np.mean(v)),
            "std_lsb": float(np.std(v)),
            "rms_lsb": float(np.sqrt(np.mean(v ** 2))),
            "ptp_lsb": float(np.ptp(v)),
            "fit_rmse_lsb": fit["rmse_lsb"],
            "tones": fit["tones"],
            "peaks_0p1_5Hz": top_peaks(fp, ap, 0.1, 5.0, 0.15, 8),
            "_f": fp,
            "_a": ap,
        }

    cross = {}
    for freq_name, f in [("f_low", f_low), ("f_high", f_high)]:
        c = {}
        for i in range(3):
            for j in range(i + 1, 3):
                a, b = CHANS[i], CHANS[j]
                P = dft_coeffs[a][freq_name] * np.conj(dft_coeffs[b][freq_name])
                pdeg = wrap_deg(np.angle(P))
                c[f"{CH_LABEL[a]}-{CH_LABEL[b]}"] = {
                    "Pxy_abs": float(abs(P)),
                    "phase_deg_Pxy": float(pdeg),
                    "phi_b_minus_phi_a_deg": float(pdeg),
                    "phi_a_deg": fits_global[a]["tones"][0 if freq_name == "f_low" else 1]["phase_deg_cos_phi"],
                    "phi_b_deg": fits_global[b]["tones"][0 if freq_name == "f_low" else 1]["phase_deg_cos_phi"],
                }
        c["welch_csd"] = csd_phase_at([y[ch] for ch in CHANS], f)
        cross[freq_name] = c

    known_freqs = [1.0, 0.5, 12.5, 31.25, 50.0, 62.5, 125.0, 250.0]
    lines = {ch: line_amplitudes(y[ch], t, known_freqs) for ch in CHANS}

    th = temp_humi_stats(df, t, [dx[ch] for ch in CHANS], f_low, f_high)
    seg = segment_analysis(y, t, f_low, f_high)

    acf = {ch: acf_peaks(y[ch]) for ch in CHANS}

    result = {
        "key": key,
        "path": str(path),
        "rows": int(n),
        "duration_s": float(n / FS),
        "sample_idx_contiguous": sample_ok,
        "frame_seq_start": int(seq[0]),
        "frame_seq_end": int(seq[-1]),
        "frame_seq_step_counts": {str(k): int(v) for k, v in zip(seq_vals, seq_cnt)},
        "frame_count": int(seq[-1] - seq[0] + 1),
        "global_frequencies": {
            "f_low_hz": float(f_low),
            "f_high_hz": float(f_high),
            "initial_low_hz": f_low_init,
            "initial_high_hz": f_high_init,
            "initial_low_per_channel_hz": low0,
            "initial_high_per_channel_hz": high0,
            "joint_cost": joint_cost,
            "fft_bin_full_hz": float(FS / n),
            "welch_bin_hz": float(FS / 8192),
            "zero_pad_bin_hz": float(FS / spectra[CHANS[0]]["zero_padded_periodogram"]["nfft"]),
        },
        "dc_and_basic_stats": {
            ch: {
                "mean_lsb": float(np.mean(y[ch])),
                "median_lsb": float(np.median(y[ch])),
                "std_lsb": float(np.std(y[ch])),
                "ptp_lsb": float(np.ptp(y[ch])),
                "mean_mV_column": float(df[ch.replace("_lsb", "_mV")].mean()),
                "lsb_to_mV_ratio": float(np.mean(df[ch.replace("_lsb", "_mV")] / df[ch])),
            }
            for ch in CHANS
        },
        "spectra": spectra,
        "fit_global_two_tone": fits_global,
        "fit_free_per_channel": fits_free,
        "high_frequency_lines": high_lines,
        "dft_complex_amplitudes": dft_coeffs,
        "common_and_differences": derived_stats,
        "pearson_detrended": corr_matrix([dx[ch] for ch in CHANS]),
        "cross_spectrum": cross,
        "known_frequency_lines": lines,
        "temp_humi": th,
        "segmentation": seg,
        "autocorrelation": acf,
    }
    return df, t, y, dx, result, spectra, derived


def strip_plot_arrays(obj):
    """Remove large internal arrays before writing the numeric JSON result."""
    if isinstance(obj, dict):
        return {
            k: strip_plot_arrays(v)
            for k, v in obj.items()
            if not k.startswith("_") and k not in {"resid", "coef"}
        }
    if isinstance(obj, (list, tuple)):
        return [strip_plot_arrays(v) for v in obj]
    return obj


def plot_time_series(results):
    rows = len(results)
    fig = make_subplots(rows=rows, cols=3, subplot_titles=[f"{k} {CH_LABEL[ch]}" for k in results for ch in CHANS])
    for r, (key, res) in enumerate(results.items(), start=1):
        path = res["path"]
        df = pd.read_csv(path, usecols=["ch1_lsb", "ch2_lsb", "ch3_lsb"])
        t = np.arange(len(df)) / FS
        for c, ch in enumerate(CHANS, start=1):
            fig.add_trace(
                go.Scattergl(x=t, y=df[ch], mode="lines", name=f"{key} {CH_LABEL[ch]}", line=dict(width=1)),
                row=r,
                col=c,
            )
    fig.update_layout(title="AD7767 raw channels (LSB), fs=1000 Hz", height=1000, showlegend=False)
    fig.update_xaxes(title_text="time (s)")
    fig.update_yaxes(title_text="LSB")
    fig.write_html(str(OUT / "01_raw_time_series.html"), include_plotlyjs=True)


def plot_spectra(results):
    fig = make_subplots(
        rows=len(results),
        cols=3,
        subplot_titles=[f"{k} {CH_LABEL[ch]} low-frequency spectra" for k in results for ch in CHANS],
        shared_xaxes=False,
    )
    for r, (key, res) in enumerate(results.items(), start=1):
        fl = res["global_frequencies"]["f_low_hz"]
        fh = res["global_frequencies"]["f_high_hz"]
        for c, ch in enumerate(CHANS, start=1):
            sp = res["spectra"][ch]
            for name, color, dash in [
                ("zero_padded_periodogram", "#1f77b4", "solid"),
                ("welch_nperseg8192", "#ff7f0e", "dash"),
                ("full_fft_hann", "#2ca02c", "dot"),
            ]:
                f = sp[name]["_f"]
                a = sp[name]["_a"]
                mask = (f >= 0.08) & (f <= 5.0)
                fig.add_trace(
                    go.Scattergl(
                        x=f[mask],
                        y=a[mask],
                        mode="lines",
                        name=f"{key} {CH_LABEL[ch]} {name}",
                        line=dict(color=color, dash=dash, width=1.3),
                    ),
                    row=r,
                    col=c,
                )
            for fv, lab in [(fl, "f_low"), (fh, "f_high")]:
                fig.add_vline(x=fv, line_width=1, line_dash="solid", line_color="red", row=r, col=c)
            fig.add_annotation(x=fl, y=1.02, xref=f"x{(r-1)*3+c}", yref="paper", text=lab, showarrow=False, font=dict(color="red", size=9))
    fig.update_layout(title="Detrended amplitude spectra: zero-padded Hann periodogram / Welch 8192 / full Hann FFT", height=900, showlegend=False)
    fig.update_xaxes(title_text="Hz", range=[0.08, 5.0])
    fig.update_yaxes(title_text="amplitude (LSB peak), window-corrected")
    fig.write_html(str(OUT / "02_spectra_comparison_0p08_5Hz.html"), include_plotlyjs=True)


def plot_spectra_high(results):
    fig = make_subplots(
        rows=len(results),
        cols=3,
        subplot_titles=[f"{k} {CH_LABEL[ch]} 5-500 Hz" for k in results for ch in CHANS],
    )
    for r, (key, res) in enumerate(results.items(), start=1):
        for c, ch in enumerate(CHANS, start=1):
            sp = res["spectra"][ch]["zero_padded_periodogram"]
            f, a = sp["_f"], sp["_a"]
            mask = (f >= 5.0) & (f <= 500.0)
            fig.add_trace(
                go.Scattergl(x=f[mask], y=a[mask], mode="lines", name=f"{key} {CH_LABEL[ch]}", line=dict(width=1.0)),
                row=r,
                col=c,
            )
            for line in res["high_frequency_lines"][ch][:2]:
                fv = line["fit"]["tones"][2]["freq_hz"]
                if 5.0 <= fv <= 500.0:
                    fig.add_vline(x=fv, line_width=1, line_dash="solid", line_color="red", row=r, col=c)
    fig.update_layout(title="High-band amplitude spectra (zero-padded Hann periodogram); red = refined top lines", height=900, showlegend=False)
    fig.update_xaxes(title_text="Hz", range=[5.0, 500.0])
    fig.update_yaxes(title_text="amplitude (LSB peak)", type="log")
    fig.write_html(str(OUT / "06_spectra_high_band.html"), include_plotlyjs=True)


def plot_common_diff(results):
    fig = make_subplots(
        rows=len(results),
        cols=4,
        subplot_titles=[f"{k} {name}" for k in results for name in ["CM", "D12", "D13", "D23"]],
    )
    for r, (key, res) in enumerate(results.items(), start=1):
        for c, name in enumerate(["CM=(ch1+ch2+ch3)/3", "D12=ch1-ch2", "D13=ch1-ch3", "D23=ch2-ch3"], start=1):
            sp = res["common_and_differences"][name]
            f, a = sp["_f"], sp["_a"]
            mask = (f >= 0.08) & (f <= 5.0)
            fig.add_trace(
                go.Scattergl(x=f[mask], y=a[mask], mode="lines", name=f"{key} {name}", line=dict(width=1.3)),
                row=r,
                col=c,
            )
            for fv in [res["global_frequencies"]["f_low_hz"], res["global_frequencies"]["f_high_hz"]]:
                fig.add_vline(x=fv, line_width=1, line_dash="solid", line_color="red", row=r, col=c)
    fig.update_layout(title="Common-mode and pairwise-difference spectra (zero-padded Hann periodogram)", height=800, showlegend=False)
    fig.update_xaxes(title_text="Hz", range=[0.08, 5.0])
    fig.update_yaxes(title_text="amplitude (LSB peak)")
    fig.write_html(str(OUT / "03_common_mode_difference_spectra.html"), include_plotlyjs=True)


def plot_spectrograms(results):
    for key, res in results.items():
        fig = make_subplots(rows=3, cols=1, subplot_titles=[f"{key} {CH_LABEL[ch]} STFT amplitude" for ch in CHANS], shared_xaxes=True)
        path = res["path"]
        df = pd.read_csv(path, usecols=CHANS)
        for r, ch in enumerate(CHANS, start=1):
            f, ts, Z = signal.spectrogram(
                df[ch].to_numpy(float),
                fs=FS,
                window="hann",
                nperseg=2048,
                noverlap=1792,
                nfft=8192,
                detrend="linear",
                scaling="spectrum",
                mode="psd",
            )
            A = np.sqrt(2.0 * np.maximum(Z, 0.0))
            mask = (f >= 0.1) & (f <= 2.0)
            fig.add_trace(
                go.Heatmap(
                    x=ts,
                    y=f[mask],
                    z=A[mask, :],
                    colorscale="Viridis",
                    zmin=0,
                    zmax=float(np.percentile(A[mask, :], 98)),
                    colorbar=dict(title="LSB peak"),
                ),
                row=r,
                col=1,
            )
            for fv in [res["global_frequencies"]["f_low_hz"], res["global_frequencies"]["f_high_hz"]]:
                fig.add_hline(y=fv, line_width=1, line_dash="solid", line_color="red", row=r, col=1)
        fig.update_layout(title=f"Time-frequency STFT, {key}", height=1000)
        fig.update_yaxes(title_text="Hz")
        fig.update_xaxes(title_text="time (s)", row=3, col=1)
        fig.write_html(str(OUT / f"04_spectrogram_{key}.html"), include_plotlyjs=True)


def plot_drift(results):
    fig = make_subplots(rows=len(results), cols=1, subplot_titles=[f"{key} segment amplitudes (fixed global frequencies)" for key, _ in results.items()])
    colors = {"CH1": "#1f77b4", "CH2": "#ff7f0e", "CH3": "#2ca02c"}
    for r, (key, res) in enumerate(results.items(), start=1):
        segs = res["segmentation"]["amplitude_segments_8"]
        mid = [0.5 * (s["start_s"] + s["end_s"]) for s in segs]
        for label in CHANS:
            chlab = CH_LABEL[label]
            for freq_name, symbol in [("f_low", "circle"), ("f_high", "square")]:
                vals = [s["channels"][chlab][f"{freq_name}_amp_lsb_peak"] for s in segs]
                fig.add_trace(
                    go.Scatter(
                        x=mid,
                        y=vals,
                        mode="lines+markers",
                        name=f"{key} {chlab} {freq_name}",
                        marker=dict(symbol=symbol, color=colors[chlab]),
                        line=dict(color=colors[chlab], dash="solid" if freq_name == "f_low" else "dash"),
                    ),
                    row=r,
                    col=1,
                )
    fig.update_layout(title="8-segment amplitude drift", height=900)
    fig.update_xaxes(title_text="segment midpoint (s)")
    fig.update_yaxes(title_text="amplitude (LSB peak)")
    fig.write_html(str(OUT / "05_segment_amplitude_drift.html"), include_plotlyjs=True)


def main():
    results = {}
    for key, path in FILES.items():
        df, t, y, dx, res, spectra, derived = analyze_file(key, path)
        results[key] = res
        print(f"{key}: rows={res['rows']}, duration={res['duration_s']:.3f}s, "
              f"f_low={res['global_frequencies']['f_low_hz']:.6f}Hz, "
              f"f_high={res['global_frequencies']['f_high_hz']:.6f}Hz")

    # Cross-file comparisons.
    r1, r2 = results["164918"], results["162407"]
    comp = {
        "dc_delta_162407_minus_164918_lsb": {
            ch: float(r2["dc_and_basic_stats"][ch]["mean_lsb"] - r1["dc_and_basic_stats"][ch]["mean_lsb"])
            for ch in CHANS
        },
        "dc_delta_162407_minus_164918_mV": {
            ch: float(r2["dc_and_basic_stats"][ch]["mean_mV_column"] - r1["dc_and_basic_stats"][ch]["mean_mV_column"])
            for ch in CHANS
        },
        "frequency_delta_hz": {
            "f_low": float(r2["global_frequencies"]["f_low_hz"] - r1["global_frequencies"]["f_low_hz"]),
            "f_high": float(r2["global_frequencies"]["f_high_hz"] - r1["global_frequencies"]["f_high_hz"]),
        },
        "phase_delta_deg_162407_minus_164918_global_freqs": {},
        "phase_delta_deg_relative_channels": {},
    }
    for fname, idx in [("f_low", 0), ("f_high", 1)]:
        comp["phase_delta_deg_162407_minus_164918_global_freqs"][fname] = {
            CH_LABEL[ch]: phase_diff_deg(
                r2["fit_global_two_tone"][ch]["tones"][idx]["phase_deg_cos_phi"],
                r1["fit_global_two_tone"][ch]["tones"][idx]["phase_deg_cos_phi"],
            )
            for ch in CHANS
        }
        comp["phase_delta_deg_relative_channels"][fname] = {}
        for i in range(3):
            for j in range(i + 1, 3):
                a, b = CHANS[i], CHANS[j]
                d1 = phase_diff_deg(
                    r1["fit_global_two_tone"][a]["tones"][idx]["phase_deg_cos_phi"],
                    r1["fit_global_two_tone"][b]["tones"][idx]["phase_deg_cos_phi"],
                )
                d2 = phase_diff_deg(
                    r2["fit_global_two_tone"][a]["tones"][idx]["phase_deg_cos_phi"],
                    r2["fit_global_two_tone"][b]["tones"][idx]["phase_deg_cos_phi"],
                )
                comp["phase_delta_deg_relative_channels"][fname][f"{CH_LABEL[a]}-{CH_LABEL[b]}"] = {
                    "file164918_phi_a_minus_b": d1,
                    "file162407_phi_a_minus_b": d2,
                    "change": phase_diff_deg(d2, d1),
                }

    # Plots.
    plot_time_series(results)
    plot_spectra(results)
    plot_spectra_high(results)
    plot_common_diff(results)
    plot_spectrograms(results)
    plot_drift(results)

    plot_results = {k: strip_plot_arrays(v) for k, v in results.items()}
    full = {
        "fs_hz": FS,
        "lsb_uv": LSB_UV,
        "files": plot_results,
        "cross_file_comparison": comp,
        "method_notes": {
            "detrend": "scipy.signal.detrend(type='linear') applied before spectra and DFT coefficients",
            "sinusoid_model": "y=c0+c1*(t-tmean)+R*cos(2*pi*f*t-phi); phi in [0,360) deg, t=0 at sample_idx=0",
            "snr": "20*log10((R/sqrt(2))/residual_rms), residual after two-tone fit; per-tone SNR uses that tone only",
            "fft_amplitude": "single-sided peak amplitude with Hann coherent gain 2/sum(w)",
            "welch": "Hann, nperseg=8192, noverlap=4096, scaling='spectrum', amplitude=sqrt(2*P)",
            "zero_padding": "Hann periodogram nfft=next power of two >= 8*N; interpolation only, LS used for refinement",
            "cross_spectrum": "Pxy(f)=X_i(f)*conj(X_j(f)) from exact-frequency complex DFT; angle(Pxy)=phi_j-phi_i",
        },
    }
    with open(OUT / "analysis_results.json", "w", encoding="utf-8") as fp:
        json.dump(clean(full), fp, ensure_ascii=False, indent=2)
    print(f"Wrote {OUT / 'analysis_results.json'}")
    print("Wrote figures 01..05 in", OUT)


if __name__ == "__main__":
    main()
