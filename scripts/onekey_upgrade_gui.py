#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
onekey_upgrade_gui.py — 图形化一键 OTA 升级 + IP 切换 + 三探头数据采集

产线使用：双击 exe 打开窗口 →
    Tab「IP 配置」: 查询设备 IP 列表 / 切换 IP / 恢复默认 172.16.1.69
    Tab「固件升级」: 选择固件 → 选择目标槽 → 点"开始升级"
    Tab「数据采集」: 波形 / 实时值 / 噪声统计 / σ 与均值漂移趋势 / CSV /
                    0x1A 采集统计 / 文本命令（adc、trig…）
无需命令行，无需安装 Python。

数据帧自动识别两代固件：
    738B — AD7767 24bit（当前工程，3 路 × 80 点 × 3B，int24 补码）
    498B — ADS8354 16bit（旧固件，3 路 × 80 点 × 2B，uint16）
波形默认「DC(原始)」：直接画码值（绝对值），不做居中；需要看交流细节可切
到「AC(去直流)」，此时各自减窗口**中位数**（均值会被坏点拉偏）。

依赖同目录 onekey_upgrade.py 的核心函数。

打包:
    python -m PyInstaller --onefile --windowed --name 三探头测试软件 \
        onekey_upgrade_gui.py
"""

import binascii
import csv
import ctypes
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from onekey_upgrade import (detect_slot, make_upload, read_active_slot,
                            send_enter_bootloader, tftp_put, tcp_query,
                            list_ips, select_ip, restore_default_ip,
                            start_stream, stop_stream, read_version_text,
                            parse_stream_frame, calc_channel_stats,
                            parse_hdc_tail,
                            parse_list_response, FACTORY_IPS,
                            CMD_READ_VERSION, CMD_LIST_IP,
                            sniff_frame_len, read_w2_stats, send_text_command,
                            STREAM_FRAME_LENS, STREAM_HDR_LEN,
                            STREAM_HEADER_MAGIC, CYC_PER_US)

DEFAULT_IP = "172.16.1.69"

# ---- 采集显示参数 ----
VREF_V = 5.0                              # AD7767 参考电压（仅用于 LSB -> mV 换算）
POINT_RATE = 1000                         # 每通道 1000 点/秒（1ms 一块）
MAX_DRAW_PTS = 2000                       # 单条曲线最多画这么多点（多了抽稀）
AC_DEFAULT = "DC(原始)"                    # 默认画原始码值（绝对值）；AC(去直流) 仍可切换

# ---- 输出位宽 ----
# 24 = AD7767 原生 24bit; 19 = 旧单探头系统兼容 (固件把 24bit 块值 >>5 再发出来)。
# 固件版本串里带 "Output: NNbit"，采集启动时自动识别并覆盖这个默认值。
# 千万别写死：19bit 时 1 LSB = 32 * 0.596 uV = 19.07 uV，mV 显示会差 32 倍。
STREAM_BITS = 24


def lsb_mv(bits=STREAM_BITS):
    """1 LSB 折算成多少 mV。24bit -> 0.000596; 19bit -> 0.019073"""
    return VREF_V * 1000.0 / float(1 << (bits - 1))


def detect_stream_bits(text):
    """从固件版本串里抠出输出位宽; 认不出来返回 None（调用方保持默认值）"""
    if not text:
        return None
    for line in text.splitlines():
        if "Output:" not in line:
            continue
        digits = ""
        for ch in line.split("Output:", 1)[1]:
            if ch.isdigit():
                digits += ch
            else:
                break
        if digits:
            b = int(digits)
            return b if b in (16, 19, 24) else None
    return None


class UpgradeGUI:
    def __init__(self, root):
        self.root = root
        root.title("三探头v3版本 OTA升级 + IP配置")
        root.geometry("940x880")
        self.worker = None
        self.ips = []          # 缓存 IP 列表 [(ip, valid)]

        # ---- 采集状态 ----
        self.acq_running = False
        self.acq_sock = None
        self.acq_buf = {0: [], 1: [], 2: []}   # 每通道最近 N 点
        self.acq_last_pkg = None
        self.acq_lost = 0
        self.acq_bad = 0
        self.acq_max_pts = 1000                 # 曲线显示窗口(点)
        self.acq_csv = None
        self.acq_csv_path = None
        self.acq_mode = "raw"                   # raw / first / stats
        self.stream_bits = STREAM_BITS          # 固件输出位宽(采集时自动识别)
        self.acq_interval = 10
        self.csv_prev_active = False            # 上次开始采集时 CSV 是否勾选
        self.csv_last_base = None               # 上次使用的基础路径(不含时间戳)
        self.csv_last_real = None               # 上次实际打开的文件路径
        self.acq_noise = {0: None, 1: None, 2: None}
        self.acq_trend = {0: [], 1: [], 2: []}
        self.acq_auto_vmin = None
        self.acq_auto_vmax = None
        self.acq_last_val = {0: None, 1: None, 2: None}   # 每通道最新一个点
        self.acq_t_prev = None                            # 上一帧到达时刻（算 fps）
        self.acq_fps = 0.0
        self.acq_frame_len = None                         # 识别到的帧长 738/498

        # ---- 扫描状态 ----
        self.scan_running = False
        self.scan_found = []          # 扫描发现的设备 [(ip, version_text)]

        self._build()
        root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _on_close(self):
        self._acq_stop()
        self.root.destroy()

    # ================= 界面 =================
    def _build(self):
        nb = ttk.Notebook(self.root)
        nb.pack(fill=tk.BOTH, expand=True)
        self.nb = nb                     # 供 --auto 等外部代码切页

        self._build_ip_tab(nb)
        self._build_upgrade_tab(nb)
        self._build_acq_tab(nb)

    # ---- Tab 1: IP 配置 ----
    def _build_ip_tab(self, nb):
        tab = ttk.Frame(nb, padding=10)
        nb.add(tab, text=" IP 配置 ")

        # 连接 IP + 查询
        row = ttk.Frame(tab)
        row.pack(fill=tk.X, pady=3)
        ttk.Label(row, text="连接 IP:").pack(side=tk.LEFT)
        self.cfg_ip_var = tk.StringVar(value=DEFAULT_IP)
        ttk.Entry(row, textvariable=self.cfg_ip_var, width=16).pack(side=tk.LEFT)
        ttk.Button(row, text="查询列表", command=self._query_ips).pack(side=tk.LEFT, padx=4)
        ttk.Button(row, text="恢复默认(172.16.1.69)", command=self._restore_default).pack(side=tk.LEFT)

        # 网段扫描
        row2 = ttk.Frame(tab)
        row2.pack(fill=tk.X, pady=3)
        self.scan_btn = ttk.Button(row2, text="完整扫描", command=self._scan_subnet)
        self.scan_btn.pack(side=tk.LEFT)
        self.scan_fast_btn = ttk.Button(row2, text="快速扫描(10个出厂IP)",
                                        command=self._scan_fast)
        self.scan_fast_btn.pack(side=tk.LEFT, padx=4)
        ttk.Label(row2, text="范围:").pack(side=tk.LEFT, padx=(8, 0))
        self.scan_range_var = tk.StringVar(value="172.16.0.0/16")
        self.scan_range_entry = ttk.Entry(row2, textvariable=self.scan_range_var, width=24)
        self.scan_range_entry.pack(side=tk.LEFT)
        self.scan_progress = ttk.Progressbar(row2, mode="determinate", length=200)
        self.scan_progress.pack(side=tk.LEFT, padx=8)
        self.scan_status = tk.StringVar(value="")
        ttk.Label(row2, textvariable=self.scan_status, foreground="gray").pack(side=tk.LEFT)

        # IP 列表
        cols = ("idx", "ip", "status")
        self.tree = ttk.Treeview(tab, columns=cols, show="headings", height=8)
        self.tree.heading("idx", text="序号")
        self.tree.heading("ip", text="IP 地址")
        self.tree.heading("status", text="状态")
        self.tree.column("idx", width=60, anchor=tk.CENTER)
        self.tree.column("ip", width=160, anchor=tk.CENTER)
        self.tree.column("status", width=140, anchor=tk.CENTER)
        sb = ttk.Scrollbar(tab, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)

        ttk.Button(tab, text="切换到此 IP", command=self._switch_selected).pack(pady=6)

        # 日志
        self.cfg_log = tk.Text(tab, height=12, state=tk.DISABLED, font=("Microsoft YaHei", 10))
        self.cfg_log.pack(fill=tk.BOTH, expand=True)

        ttk.Label(tab,
                  text="提示: 切换后设备 IP 立即变化; 目标网段需与 PC 网卡同段(172.16.x.x/24)",
                  foreground="gray").pack(anchor=tk.W)

    # ---- Tab 2: 固件升级 ----
    def _build_upgrade_tab(self, nb):
        tab = ttk.Frame(nb, padding=10)
        nb.add(tab, text=" 固件升级 ")

        # 设备 IP
        row = ttk.Frame(tab)
        row.pack(fill=tk.X, pady=3)
        ttk.Label(row, text="设备 IP:").pack(side=tk.LEFT)
        self.ip_var = tk.StringVar(value=DEFAULT_IP)
        ttk.Entry(row, textvariable=self.ip_var, width=16).pack(side=tk.LEFT)

        # 固件文件
        row = ttk.Frame(tab)
        row.pack(fill=tk.X, pady=3)
        ttk.Label(row, text="固件文件:").pack(side=tk.LEFT)
        self.fw_var = tk.StringVar()
        ttk.Entry(row, textvariable=self.fw_var).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(row, text="浏览…", command=self._browse).pack(side=tk.LEFT, padx=4)

        # 目标槽模式
        row = ttk.Frame(tab)
        row.pack(fill=tk.X, pady=3)
        ttk.Label(row, text="目标槽:").pack(side=tk.LEFT)
        self.slot_var = tk.StringVar(value="auto")
        ttk.Radiobutton(row, text="自动", value="auto", variable=self.slot_var).pack(side=tk.LEFT)
        ttk.Radiobutton(row, text="Slot A", value="A", variable=self.slot_var).pack(side=tk.LEFT)
        ttk.Radiobutton(row, text="Slot B", value="B", variable=self.slot_var).pack(side=tk.LEFT)

        # 开始按钮
        self.btn = ttk.Button(tab, text="开始升级", command=self._start)
        self.btn.pack(pady=8)

        # 日志区
        self.log = tk.Text(tab, height=14, state=tk.DISABLED, font=("Microsoft YaHei", 10))
        self.log.pack(fill=tk.BOTH, expand=True)

        ttk.Label(tab,
                  text="提示: 固件须链接到 spare 槽地址; 自动模式需板子已烧支持槽查询的固件",
                  foreground="gray").pack(anchor=tk.W)

    # ================= IP 配置页 =================
    def _cfg(self, msg):
        self.cfg_log.configure(state=tk.NORMAL)
        self.cfg_log.insert(tk.END, msg + "\n")
        self.cfg_log.see(tk.END)
        self.cfg_log.configure(state=tk.DISABLED)

    def _query_ips(self):
        if self.worker and self.worker.is_alive():
            return
        host = self.cfg_ip_var.get().strip()
        self._cfg(f"[*] 查询 {host} 的 IP 列表 ...")
        self.worker = threading.Thread(target=self._query_thread, args=(host,), daemon=True)
        self.worker.start()

    def _query_thread(self, host):
        try:
            count, active, slots = list_ips(host)
        except Exception as e:
            self._cfg(f"[FAIL] 查询失败: {e}")
            self._cfg("       请确认设备 IP 正确、网线连接、PC 网卡网段匹配")
            return
        self.ips = slots
        self.root.after(0, lambda: self._render_list(count, active, slots))

    # ---- 网段扫描 ----
    def _is_admin(self):
        """检查当前进程是否具有管理员权限"""
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False

    def _ensure_17216_route(self):
        """确保存在 172.16.0.0/16 直连路由（跨网段扫描必需）。
        返回 True 表示路由可用（含已存在的情况）。"""
        # 若已存在则不重复添加
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-NetRoute -DestinationPrefix '172.16.0.0/16' -ErrorAction SilentlyContinue | "
                 "Measure-Object | Select-Object -ExpandProperty Count"],
                capture_output=True, text=True, timeout=10)
            if out.stdout.strip() != "0":
                self._cfg("[*] 路由 172.16.0.0/16 已存在，跳过添加")
                return True
        except Exception:
            pass
        # 找到 172.16 网段的以太网卡接口索引
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-NetIPAddress -AddressFamily IPv4 | Where-Object "
                 "{ $_.IPAddress -like '172.16.*' } | "
                 "Select-Object -First 1 -ExpandProperty InterfaceIndex"],
                capture_output=True, text=True, timeout=10)
            idx = out.stdout.strip()
            if not idx.isdigit():
                self._cfg("[!] 未找到 172.16 网段的以太网卡，无法添加路由")
                return False
        except Exception as e:
            self._cfg(f"[!] 查找网卡失败: {e}")
            return False
        # 添加直连路由: gateway 用 0.0.0.0 直连, IF 指定网卡
        try:
            r = subprocess.run(
                ["route", "add", "172.16.0.0", "mask", "255.255.0.0",
                 "0.0.0.0", f"IF {idx}"],
                capture_output=True, text=True, timeout=10,
                encoding="gbk", errors="ignore")
            if r.returncode != 0:
                self._cfg(f"[!] 添加路由失败: {r.stderr.strip() or r.stdout.strip()}")
                self._cfg("   跨网段扫描需管理员权限。请以管理员身份运行本程序。")
                return False
            self._cfg(f"[*] 已添加路由 172.16.0.0/16 → 网卡索引 {idx}")
            return True
        except Exception as e:
            self._cfg(f"[!] 添加路由异常: {e}")
            return False

    def _remove_17216_route(self):
        """删除 172.16.0.0/16 直连路由（若是我们添加的）"""
        try:
            subprocess.run(["route", "delete", "172.16.0.0", "mask", "255.255.0.0"],
                           capture_output=True, text=True, timeout=10,
                           encoding="gbk", errors="ignore")
            self._cfg("[*] 已删除路由 172.16.0.0/16")
        except Exception:
            pass

    def _parse_scan_range(self, text):
        """解析扫描范围输入，返回目标 IP 列表。
        支持:
          CIDR     172.16.0.0/16
          范围     172.16.0.0-172.16.255.255
          通配符   172.16.x.x  /  172.16.*.*
          单 IP    172.16.70.1
        失败返回 None。"""
        import ipaddress
        text = (text or "").strip().replace(" ", "")
        if not text:
            return None
        # CIDR
        if "/" in text:
            try:
                net = ipaddress.ip_network(text, strict=False)
            except ValueError:
                return None
            hosts = []
            for ip in net.hosts():
                hosts.append(str(ip))
            return hosts
        # 范围 a.b.c.d - e.f.g.h
        if "-" in text:
            parts = text.split("-")
            if len(parts) == 2:
                try:
                    a = ipaddress.ip_address(parts[0])
                    b = ipaddress.ip_address(parts[1])
                except ValueError:
                    return None
                if int(a) > int(b):
                    a, b = b, a
                out = []
                cur = int(a)
                while cur <= int(b):
                    out.append(str(ipaddress.ip_address(cur)))
                    cur += 1
                return out
            return None
        # 通配符 x / * 替换为 0-255 全扫描
        if "x" in text.lower() or "*" in text:
            segs = text.lower().replace("*", "x").split(".")
            if len(segs) != 4:
                return None
            ranges = []
            for s in segs:
                if s == "x":
                    ranges.append(list(range(256)))
                else:
                    try:
                        v = int(s)
                    except ValueError:
                        return None
                    if v < 0 or v > 255:
                        return None
                    ranges.append([v])
            out = []
            for a in ranges[0]:
                for b in ranges[1]:
                    for c in ranges[2]:
                        for d in ranges[3]:
                            out.append(f"{a}.{b}.{c}.{d}")
            return out
        # 单个 IP
        try:
            ipaddress.ip_address(text)
            return [text]
        except ValueError:
            return None

    def _scan_subnet(self):
        if self.scan_running:
            return
        targets = self._parse_scan_range(self.scan_range_var.get())
        if not targets:
            messagebox.showwarning(
                "范围无效",
                f"无法解析扫描范围: {self.scan_range_var.get()!r}\n\n"
                "支持格式:\n"
                "  CIDR:    172.16.0.0/16\n"
                "  范围:    172.16.0.0-172.16.255.255\n"
                "  通配符:  172.16.x.x\n"
                "  单 IP:   172.16.70.1")
            return
        self._start_scan(targets, f"完整扫描 {self.scan_range_var.get()}", need_route=True)

    def _scan_fast(self):
        """快速扫描 10 个出厂 IP，几秒内完成"""
        if self.scan_running:
            return
        targets = list(FACTORY_IPS)
        self._start_scan(targets, "快速扫描 10个出厂IP", need_route=False)

    def _start_scan(self, targets, label, need_route):
        # 跨网段扫描需管理员权限添加路由；非管理员时提示提权
        if need_route and not self._is_admin():
            ret = messagebox.askyesno(
                "需要管理员权限",
                "跨网段完整扫描需要临时添加系统路由（172.16.0.0/16），\n"
                "必须使用管理员权限运行。\n\n"
                "是否以管理员身份重新启动本程序？")
            if ret:
                if _relaunch_as_admin():
                    return
                messagebox.showerror("提权失败", "无法以管理员身份启动，请手动右键以管理员运行。")
            self._cfg("[!] 非管理员运行，无法添加路由，仅能扫描当前网段")
        self.scan_running = True
        self.scan_found = []
        self.scan_btn.configure(state=tk.DISABLED)
        self.scan_fast_btn.configure(state=tk.DISABLED)
        self.scan_progress.configure(value=0, maximum=len(targets))
        self.scan_status.set(f"扫描中: 0/{len(targets)}")
        # 完整扫描前确保 172.16.0.0/16 直连路由存在
        self.route_owned = self._ensure_17216_route() if need_route else False
        self._cfg(f"[*] 开始{label} ({len(targets)}个IP, 50线程, 300ms超时) ...")
        self.scan_targets = targets
        self.worker = threading.Thread(target=self._scan_thread, daemon=True)
        self.worker.start()

    def _try_connect(self, ip):
        """尝试探测单个IP，返回 (ip, active_ip) 或 None。
        复用 tcp_query + parse_list_response，与「查询列表」同一套验证逻辑。"""
        resp = tcp_query(ip, CMD_LIST_IP, timeout=0.5)
        if not resp:
            return None
        try:
            count, active, slots = parse_list_response(resp)
        except Exception:
            return None
        if not count or active >= count:
            return None
        return (ip, slots[active][0])

    def _scan_thread(self):
        targets = self.scan_targets
        total = len(targets)
        completed = 0

        with ThreadPoolExecutor(max_workers=50) as executor:
            futures = {executor.submit(self._try_connect, ip): ip for ip in targets}
            for future in as_completed(futures):
                completed += 1
                result = future.result()
                if result:
                    self.scan_found.append(result)
                    ip, active_ip = result
                    self.root.after(0, lambda ip=ip: self._cfg(f"[发现] 设备 {ip} (当前IP: {active_ip})"))
                # 每完成 10 个更新一次进度
                if completed % 10 == 0 or completed == total:
                    self.root.after(0, lambda c=completed, t=total: self._update_scan_progress(c, t))

        self.root.after(0, self._on_scan_complete)

    def _update_scan_progress(self, completed, total):
        self.scan_progress.configure(value=completed)
        self.scan_status.set(f"扫描中: {completed}/{total}")

    def _on_scan_complete(self):
        self.scan_running = False
        self.scan_btn.configure(state=tk.NORMAL)
        self.scan_fast_btn.configure(state=tk.NORMAL)
        total = len(self.scan_targets)
        self.scan_progress.configure(value=total)
        self.scan_status.set(f"扫描完成: 发现 {len(self.scan_found)} 台设备")
        self._cfg(f"[OK] 扫描完成，共发现 {len(self.scan_found)} 台设备")
        # 扫描结束删除我们添加的路由
        if getattr(self, "route_owned", False):
            self._remove_17216_route()
        # 将发现的设备显示在 IP 列表中，并自动填入连接 IP
        self.tree.delete(*self.tree.get_children())
        for i, (ip, active_ip) in enumerate(self.scan_found):
            self.tree.insert("", tk.END, values=(i, ip, f"当前IP: {active_ip}"))
        if self.scan_found:
            self.cfg_ip_var.set(self.scan_found[0][0])
            self._cfg(f"[*] 已自动填入连接 IP: {self.scan_found[0][0]}")

    def _render_list(self, count, active, slots):
        self.tree.delete(*self.tree.get_children())
        for i, (ip, valid) in enumerate(slots[:count]):
            st = "可用" if valid else "不可用"
            if i == active:
                st += "  ← 当前"
            self.tree.insert("", tk.END, values=(i, ip, st))
        self._cfg(f"[OK] 列表 count={count}, active={active} ({slots[active][0] if active < count else '?'})")

    def _switch_selected(self):
        sel = self.tree.selection()
        if not sel:
            self._cfg("[!] 请先在列表中选择一行")
            return
        if self.worker and self.worker.is_alive():
            return
        idx = int(self.tree.item(sel[0], "values")[0])
        target_ip = self.ips[idx][0]
        cur = self.cfg_ip_var.get().strip()

        # 方案2: 切换前提醒操作人员先改电脑 IP
        target_net = ".".join(target_ip.split(".")[:2]) + ".x"
        ret = messagebox.askokcancel(
            "切换 IP 确认",
            f"即将把设备从 {cur} 切换到 {target_ip}\n\n"
            f"⚠️ 请先将电脑网卡 IP 手动改为 {target_net} 网段\n"
            f"   (例如 172.16.70.x/24)，\n"
            f"   否则切换后验证会失败，设备会失联。\n\n"
            f"已改好？点击“确定”继续切换，点击“取消”放弃。")
        if not ret:
            self._cfg("[*] 用户取消切换")
            return

        cur = self.cfg_ip_var.get().strip()
        self.worker = threading.Thread(target=self._switch_thread,
                                       args=(cur, idx, target_ip), daemon=True)
        self.worker.start()

    def _switch_thread(self, cur, idx, target_ip):
        self._cfg(f"[*] 发送 SELECT idx {idx} → {target_ip}")
        try:
            select_ip(cur, idx)
        except Exception as e:
            self._cfg(f"[FAIL] 发送 SELECT 失败: {e}")
            return
        self._cfg("[*] 设备正在切换 IP，自动重连验证 ...")
        for attempt in range(1, 4):
            time.sleep(2.0 if attempt == 1 else 1.5)
            try:
                count, active, _slots = list_ips(target_ip)
            except Exception:
                continue
                count, active, _slots = list_ips(target_ip)
            except Exception:
                continue
            if active == idx:
                self._cfg(f"[OK] 验证成功：{target_ip} 已是 active（第 {attempt} 次尝试）")
                self.root.after(0, lambda: self.ip_var.set(target_ip))
                self.root.after(0, lambda: self.cfg_ip_var.set(target_ip))
                self.root.after(0, lambda: self.acq_ip_var.set(target_ip))
                self._cfg(f"[*] 已同步「固件升级」页设备 IP → {target_ip}")
                self._cfg(f"[*] 已同步「数据采集」页设备 IP → {target_ip}")
                return
        self._cfg(f"[FAIL] 重连验证 {target_ip} 失败")
        self._cfg("       请确认 PC 网卡已配置 172.16.x.x 网段，再手动重试")

    def _restore_default(self):
        if self.worker and self.worker.is_alive():
            return
        cur = self.cfg_ip_var.get().strip()
        self._cfg(f"[*] 发送 RESTORE(0x0B) → 恢复默认 {DEFAULT_IP}")
        self.worker = threading.Thread(target=self._restore_thread, args=(cur,), daemon=True)
        self.worker.start()

    def _restore_thread(self, cur):
        try:
            restore_default_ip(cur)
        except Exception as e:
            self._cfg(f"[FAIL] 发送 RESTORE 失败: {e}")
            return
        self._cfg("[*] 设备正在恢复默认 IP，自动重连验证 ...")
        for attempt in range(1, 4):
            time.sleep(2.0 if attempt == 1 else 1.5)
            try:
                count, active, _ = list_ips(DEFAULT_IP)
            except Exception:
                continue
            self._cfg(f"[OK] 已恢复默认 IP {DEFAULT_IP} (count={count}, active={active})")
            self.root.after(0, lambda: self.ip_var.set(DEFAULT_IP))
            self.root.after(0, lambda: self.cfg_ip_var.set(DEFAULT_IP))
            self.root.after(0, lambda: self.acq_ip_var.set(DEFAULT_IP))
            return
        self._cfg(f"[FAIL] 重连验证 {DEFAULT_IP} 失败，请检查 PC 网卡网段")

    # ================= 固件升级页 =================
    def _browse(self):
        p = filedialog.askopenfilename(title="选择固件",
                                       filetypes=[("固件 BIN", "*.bin"), ("所有文件", "*.*")])
        if p:
            self.fw_var.set(p)

    def _log(self, msg):
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, msg + "\n")
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def _start(self):
        if self.worker and self.worker.is_alive():
            return
        self.btn.configure(state=tk.DISABLED)
        self._log("=" * 52)
        self.worker = threading.Thread(target=self._run, daemon=True)
        self.worker.start()

    def _run(self):
        ip = self.ip_var.get().strip()
        fw = self.fw_var.get().strip()
        mode = self.slot_var.get()
        self._log(f"[*] 设备 IP : {ip}")
        self._log(f"[*] 固件    : {fw}")

        if not fw:
            self._log("[FAIL] 未选择固件文件")
            self._finish(False)
            return

        try:
            fw_slot, reset_addr, img = detect_slot(fw)
        except FileNotFoundError:
            self._log("[FAIL] 固件文件不存在")
            self._finish(False)
            return
        if fw_slot is None:
            self._log(f"[FAIL] 无法识别固件链接槽 (Reset_Handler=0x{reset_addr:08X})")
            self._finish(False)
            return
        self._log(f"[*] 固件链接槽: Slot {fw_slot}")

        # ---- 确定目标 spare 槽 ----
        app_online = False
        if mode == "auto":
            active, _ = read_active_slot(ip)
            if active:
                app_online = True
                spare = "B" if active == "A" else "A"
                self._log(f"[*] active=Slot {active} → spare=Slot {spare} (自动)")
            else:
                self._log("[FAIL] 无法查询 active 槽（App 不在线或固件不支持槽查询）")
                self._log("       → 请手动选择 Slot A 或 Slot B")
                self._finish(False)
                return
        else:
            spare = mode
            app_online = tcp_query(ip, CMD_READ_VERSION) is not None
            self._log(f"[*] 目标 spare: Slot {spare} (显式)")

        # ---- 校验固件链接槽 == spare 槽 ----
        if fw_slot != spare:
            self._log(f"[FAIL] 固件链接槽 Slot {fw_slot} ≠ 目标 spare 槽 Slot {spare}")
            self._log(f"       请换用链接到 Slot {spare} 的固件，或改选目标槽 Slot {fw_slot}")
            self._finish(False)
            return
        self._log(f"[OK] 固件链接槽与目标 spare 槽匹配 (Slot {spare})")

        # ---- 发 ENTER_BOOTLOADER ----
        if app_online:
            self._log("[1/4] 发送 ENTER_BOOTLOADER(0x0C)，设备复位进 Bootloader ...")
            send_enter_bootloader(ip)
            self._log("[2/4] 等待 Bootloader 初始化 LwIP/TFTP ...")
            time.sleep(5)
        else:
            self._log("[1/4] App 不在线，假定设备已在 IAP 模式，直接上传 ...")

        # ---- TFTP 上传 ----
        crc = binascii.crc32(img) & 0xFFFFFFFF
        upload = make_upload(img)
        self._log(f"[*] CRC32 : 0x{crc:08X}")
        self._log(f"[*] 上传  : {len(upload)} B (固件 + 4B CRC)")
        self._log("[3/4] TFTP 上传中 ...")
        rc = tftp_put(ip, upload)

        if rc == 0:
            self._log("[OK] 上传完成，设备即将校验 CRC → 提交 → 复位运行新固件")
            self._finish(True)
        else:
            self._log(f"[FAIL] TFTP 上传失败 (code={rc})")
            self._finish(False)

    def _finish(self, ok):
        self.root.after(0, lambda: self.btn.configure(state=tk.NORMAL))
        if ok:
            self.root.after(0, lambda: messagebox.showinfo(
                "完成", "升级完成！设备即将复位并运行新固件。"))
        else:
            self.root.after(0, lambda: messagebox.showerror("失败", "升级失败，请查看日志。"))

    # ================= Tab 3: 数据采集 =================
    def _build_acq_tab(self, nb):
        tab = ttk.Frame(nb, padding=10)
        nb.add(tab, text=" 数据采集 ")

        # 设备 IP + 版本号 + 开始/停止
        row = ttk.Frame(tab)
        row.pack(fill=tk.X, pady=2)
        ttk.Label(row, text="设备 IP:").pack(side=tk.LEFT)
        self.acq_ip_var = tk.StringVar(value=DEFAULT_IP)
        ttk.Entry(row, textvariable=self.acq_ip_var, width=14).pack(side=tk.LEFT)
        ttk.Button(row, text="读版本号", command=self._acq_read_version).pack(side=tk.LEFT, padx=6)
        self.acq_btn_start = ttk.Button(row, text="开始采集", command=self._acq_start)
        self.acq_btn_start.pack(side=tk.LEFT, padx=4)
        self.acq_btn_stop = ttk.Button(row, text="停止采集", command=self._acq_stop, state=tk.DISABLED)
        self.acq_btn_stop.pack(side=tk.LEFT)
        self.acq_status = tk.StringVar(value="未采集")
        ttk.Label(row, textvariable=self.acq_status, foreground="blue").pack(side=tk.LEFT, padx=10)
        # 温湿度（取自 738B 帧尾 [727:731]，HDC1010）
        self.hdc_status = tk.StringVar(value="温湿度 -")
        ttk.Label(row, textvariable=self.hdc_status,
                  foreground="#b35c00").pack(side=tk.LEFT, padx=10)

        # 显示模式 / 单位 / 窗口 / 比例
        row = ttk.Frame(tab)
        row.pack(fill=tk.X, pady=2)
        ttk.Label(row, text="显示:").pack(side=tk.LEFT)
        self.acq_ac_var = tk.StringVar(value=AC_DEFAULT)
        cb_ac = ttk.Combobox(row, textvariable=self.acq_ac_var,
                             values=("AC(去直流)", "DC(原始)"), state="readonly", width=10)
        cb_ac.pack(side=tk.LEFT)
        cb_ac.bind("<<ComboboxSelected>>", lambda *_: self._reset_yscale())
        ttk.Label(row, text="单位:").pack(side=tk.LEFT, padx=(8, 0))
        self.acq_unit_var = tk.StringVar(value="LSB")
        cb_unit = ttk.Combobox(row, textvariable=self.acq_unit_var,
                               values=("LSB", "mV"), state="readonly", width=5)
        cb_unit.pack(side=tk.LEFT)
        cb_unit.bind("<<ComboboxSelected>>", lambda *_: self._reset_yscale())
        ttk.Label(row, text="窗口:").pack(side=tk.LEFT, padx=(8, 0))
        self.acq_win_var = tk.StringVar(value="1s")
        cb_win = ttk.Combobox(row, textvariable=self.acq_win_var,
                              values=("1s", "2s", "5s"), state="readonly", width=4)
        cb_win.pack(side=tk.LEFT)
        cb_win.bind("<<ComboboxSelected>>", self._on_win_changed)
        ttk.Label(row, text="Y 轴:").pack(side=tk.LEFT, padx=(8, 0))
        self.acq_yscale = tk.StringVar(value="自动")
        ttk.Combobox(row, textvariable=self.acq_yscale, values=("自动", "固定"),
                     state="readonly", width=6).pack(side=tk.LEFT)
        ttk.Label(row, text="范围:").pack(side=tk.LEFT, padx=(8, 0))
        self.acq_ymin_var = tk.StringVar(value="0")
        ttk.Entry(row, textvariable=self.acq_ymin_var, width=8).pack(side=tk.LEFT)
        ttk.Label(row, text="~").pack(side=tk.LEFT)
        self.acq_ymax_var = tk.StringVar(value="8388607")
        ttk.Entry(row, textvariable=self.acq_ymax_var, width=8).pack(side=tk.LEFT)

        # 三通道波形曲线（含坐标轴）
        self.canvas = tk.Canvas(tab, bg="white", height=260)
        self.canvas.pack(fill=tk.BOTH, expand=True)
        leg = ttk.Frame(tab)
        leg.pack(fill=tk.X)
        for name, col in (("探头1 (SPI1)", "#d00"), ("探头2 (SPI2)", "#0a0"),
                          ("探头3 (SPI3)", "#00c")):
            ttk.Label(leg, text=name, foreground=col).pack(side=tk.LEFT, padx=10)

        # 噪声统计（每通道 均值/σ/峰峰值）
        nz = ttk.Frame(tab)
        nz.pack(fill=tk.X, pady=2)
        ttk.Label(nz, text="噪声:").pack(side=tk.LEFT)
        self.noise_labels = {}
        for ch, (name, col) in enumerate((("探头1", "#d00"), ("探头2", "#0a0"),
                                          ("探头3", "#00c"))):
            lbl = ttk.Label(nz, text=f"{name}: 均值- σ- 峰峰-", foreground=col)
            lbl.pack(side=tk.LEFT, padx=10)
            self.noise_labels[ch] = lbl

        # 噪声趋势曲线（σ）
        self.trend_canvas = tk.Canvas(tab, bg="white", height=70)
        self.trend_canvas.pack(fill=tk.X)
        ttk.Label(tab, text="σ 趋势 (上:波形 下:噪声标准差)", foreground="gray").pack(anchor=tk.W)

        # 均值趋势曲线（每间隔秒一个点）
        self.mean_canvas = tk.Canvas(tab, bg="white", height=70)
        self.mean_canvas.pack(fill=tk.X)
        self.mean_trend_label = ttk.Label(tab, text="均值漂移 (相对首点, 每 间隔 秒一个点)",
                                          foreground="gray")
        self.mean_trend_label.pack(anchor=tk.W)

        # 统计 (0x1A) / 文本命令
        row = ttk.Frame(tab)
        row.pack(fill=tk.X, pady=2)
        ttk.Button(row, text="读统计(0x1A)", command=self._acq_read_stats).pack(side=tk.LEFT)
        ttk.Button(row, text="清零统计",
                   command=lambda: self._acq_read_stats(True)).pack(side=tk.LEFT, padx=4)
        ttk.Label(row, text="命令:").pack(side=tk.LEFT, padx=(10, 0))
        self.cmd_var = tk.StringVar()
        ent_cmd = ttk.Entry(row, textvariable=self.cmd_var, width=16)
        ent_cmd.pack(side=tk.LEFT)
        ent_cmd.bind("<Return>", lambda *_: self._acq_send_cmd())
        ttk.Button(row, text="发送", command=self._acq_send_cmd).pack(side=tk.LEFT, padx=4)
        ttk.Label(row, text="(adc / trig / drop / ver / uptime)",
                  foreground="gray").pack(side=tk.LEFT)
        self.stats_text = tk.Text(tab, height=5, state=tk.DISABLED, font=("Consolas", 9))
        self.stats_text.pack(fill=tk.X)

        # CSV 保存策略
        row = ttk.Frame(tab)
        row.pack(fill=tk.X, pady=2)
        self.csv_var = tk.BooleanVar(value=False)
        self.csv_var.trace_add("write", self._on_csv_toggle)
        ttk.Checkbutton(row, text="保存 CSV", variable=self.csv_var).pack(side=tk.LEFT)
        ttk.Label(row, text="模式:").pack(side=tk.LEFT, padx=(8, 0))
        self.acq_mode_var = tk.StringVar(value="真实数据采集(原始数据)")
        self.acq_mode_combo = ttk.Combobox(row, textvariable=self.acq_mode_var,
                                           values=("真实数据采集(原始数据)", "长期数据监测"),
                                           state="readonly", width=26)
        self.acq_mode_combo.pack(side=tk.LEFT)
        self.acq_mode_combo.bind("<<ComboboxSelected>>", self._acq_mode_changed)
        ttk.Label(row, text="间隔:").pack(side=tk.LEFT, padx=(8, 0))
        self.acq_int_var = tk.StringVar(value="10s")
        self.acq_int_combo = ttk.Combobox(row, textvariable=self.acq_int_var,
                                          values=("1s", "10s", "60s"),
                                          state="readonly", width=5)
        self.acq_int_combo.pack(side=tk.LEFT)
        self._acq_mode_changed()
        self.csv_path_var = tk.StringVar()
        ttk.Entry(row, textvariable=self.csv_path_var).pack(side=tk.LEFT, fill=tk.X,
                                                            expand=True, padx=4)
        ttk.Button(row, text="选择路径", command=self._acq_choose_csv).pack(side=tk.LEFT)

        # 日志
        self.acq_log = tk.Text(tab, height=7, state=tk.DISABLED, font=("Microsoft YaHei", 9))
        self.acq_log.pack(fill=tk.BOTH, expand=True)

    def _acq(self, msg):
        self.acq_log.configure(state=tk.NORMAL)
        self.acq_log.insert(tk.END, msg + "\n")
        self.acq_log.see(tk.END)
        self.acq_log.configure(state=tk.DISABLED)

    def _acq_choose_csv(self):
        p = filedialog.asksaveasfilename(title="保存 CSV", defaultextension=".csv",
                                         filetypes=[("CSV", "*.csv")])
        if p:
            self.csv_path_var.set(p)

    def _acq_mode_changed(self, *_):
        # 真实数据采集时无需间隔，置灰间隔下拉防误操作
        if "长期" in self.acq_mode_var.get():
            self.acq_int_combo.configure(state="readonly")
        else:
            self.acq_int_combo.configure(state="disabled")

    def _on_csv_toggle(self, *_):
        # 取消勾选 → 下次再勾选时必须新建文件（不再续写）
        if not self.csv_var.get():
            self.csv_prev_active = False

    def _acq_read_version(self):
        if self.worker and self.worker.is_alive():
            return
        ip = self.acq_ip_var.get().strip()
        self.worker = threading.Thread(target=self._acq_version_thread, args=(ip,), daemon=True)
        self.worker.start()

    def _acq_version_thread(self, ip):
        try:
            text = read_version_text(ip)
        except Exception as e:
            self.root.after(0, lambda e=e: self._acq(f"[FAIL] 读版本号失败: {e}"))
            return
        self.root.after(0, lambda: self._acq(f"[版本] {text.strip()}"))

    # ---- 采集线程 ----
    def _acq_start(self):
        if self.acq_running:
            return
        ip = self.acq_ip_var.get().strip()
        self._acq(f"[*] 连接 {ip} 并请求开始采集 ...")

        mode_text = self.acq_mode_var.get()
        mode = "stats" if "长期" in mode_text else "raw"
        try:
            interval = int(self.acq_int_var.get().replace("s", ""))
        except ValueError:
            interval = 10

        # CSV 打开:勾选状态不变且路径未改 → 追加续写;否则新建带时间戳文件
        csv_file = None
        if self.csv_var.get():
            base = self.csv_path_var.get().strip()
            if not base:
                self._acq("[!] 已勾选保存 CSV 但未选择路径，先点「选择路径」")
                return
            append = (self.csv_prev_active and base == self.csv_last_base
                      and self.csv_last_real is not None)
            if append:
                path = self.csv_last_real
                self._acq(f"[*] 续写 CSV: {path}")
            else:
                root, ext = os.path.splitext(base)
                if not ext:
                    ext = ".csv"
                path = f"{root}_{datetime.now().strftime('%Y%m%d_%H%M%S')}{ext}"
                self._acq(f"[*] 新建 CSV: {path}")
                self.csv_last_base = base
                self.csv_last_real = path
            try:
                csv_file = open(path, "a" if append else "w", newline="")
            except OSError as e:
                self._acq(f"[FAIL] 无法打开 CSV: {e}")
                return
            if not append:
                # 表头：码值是"原始整数"（738B = int24 有符号，498B = uint16 无符号）
                if mode == "raw":
                    # "reserved" 原来是恒 0 的保留列；2026-10-27 起固件在 [727:731]
                    # 输出 HDC1010 温湿度，这里拆成 temp_c / rh 两列（进度 0.01，
                    # 保留两位小数；无效帧写空字符串，便于 pandas 自动转 NaN）。
                    hdr = ["ch1_raw", "ch2_raw", "ch3_raw",
                           "temp_c", "rh", "pkg", "time"]
                else:
                    hdr = ["time"]
                    for c in range(3):
                        hdr += [f"ch{c + 1}_avg", f"ch{c + 1}_min", f"ch{c + 1}_max"]
                csv.writer(csv_file).writerow(hdr)
                csv_file.flush()

        self.csv_prev_active = self.csv_var.get()
        self.acq_csv = csv_file
        self.acq_csv_path = path if csv_file else None
        self.acq_mode = mode
        self.acq_interval = interval
        self.mean_trend_label.config(
            text=f"均值 (每 {interval} 秒一个点, 共600点窗口)")
        self.acq_buf = {0: [], 1: [], 2: []}
        self.acq_last_pkg = None
        self.acq_lost = 0
        self.acq_bad = 0
        self.acq_hdc = (None, None)      # 最近一帧的 (温度 °C, 湿度 %RH)，None = 无效
        self.acq_noise = {0: None, 1: None, 2: None}
        self.acq_trend = {0: [], 1: [], 2: []}
        self.acq_mean_trend = {0: [], 1: [], 2: []}
        self.acq_mean_agg = {0: [0, 0], 1: [0, 0], 2: [0, 0]}
        self.acq_mean_t0 = time.time()
        self.acq_auto_vmin = None
        self.acq_auto_vmax = None
        self.acq_last_val = {0: None, 1: None, 2: None}
        self.acq_t_prev = None
        self.acq_fps = 0.0
        self.acq_frame_len = None
        # CSV 时间戳用"设备时基"，不能用主机收到时刻：
        # 实测帧间隔在主机侧是 0/42/80/160 ms（TCP 聚合 + 调度），而器件是严格 80 ms。
        # 设备时基 = 首帧墙钟 + 累计帧号×80ms + 帧内点序（1ms/点），见 _acq_worker。
        self.csv_t0_ms = 0          # 首帧时刻（当天 0 点起的毫秒数）
        self.csv_pkg_prev = None    # 上一帧包号（用于累计帧号，兼容 uint16 回绕）
        self.csv_frame_no = 0       # 累计帧号
        self.csv_dev_ms = 0         # 当前帧的设备时刻
        self._acq(f"[*] CSV 模式: {self.acq_mode_var.get()}"
                  + (f" 间隔: {interval}s" if mode == "stats" else ""))
        if csv_file:
            self._acq(f"[*] CSV 文件: {path}")

        self.acq_btn_start.configure(state=tk.DISABLED)
        self.acq_btn_stop.configure(state=tk.NORMAL)
        self.worker = threading.Thread(target=self._acq_worker, args=(ip,), daemon=True)
        self.worker.start()

    def _acq_worker(self, ip):
        import csv as _csv
        writer = None
        if self.acq_csv:
            writer = _csv.writer(self.acq_csv)

        # 先问固件当前输出位宽 (24bit 原生 / 19bit 旧系统兼容)。
        # 必须在开流之前问: 流起来之后同一个连接上就是 738B 帧流了,
        # 版本应答会被淹在里面。0x07 只是回一个字符串, 不碰 SPI 采集管道。
        try:
            vtext = read_version_text(ip)
            bits = detect_stream_bits(vtext)
            if bits:
                self.stream_bits = bits
                self.root.after(0, lambda b=bits: self._acq(
                    f"[位宽] 固件输出 {b}bit (1 LSB = {lsb_mv(b):.6f} mV)"))
            else:
                self.root.after(0, lambda: self._acq(
                    f"[位宽] 版本串里没认出版位, 沿用 {self.stream_bits}bit"))
        except Exception as e:
            self.root.after(0, lambda e=e: self._acq(
                f"[位宽] 读版本失败({e}), 沿用 {self.stream_bits}bit"))

        # 写行后立即 flush，保证文件大小实时增长、异常退出不丢数据
        def csv_flush():
            try:
                self.acq_csv.flush()
            except Exception:
                pass

        # stats 模式聚合状态
        agg = None
        agg_t0 = time.time()

        def flush_stats():
            nonlocal agg, agg_t0
            if agg and writer:
                # 同样用设备时基（本间隔结束那一帧的时刻），不用主机时刻
                dt = self._fmt_ms(self.csv_dev_ms)
                row = [dt]
                for c in range(3):
                    if agg[c][3] > 0:
                        row += [round(agg[c][0] / agg[c][3], 3), agg[c][1], agg[c][2]]
                    else:
                        row += [0.0, agg[c][1], agg[c][2]]
                writer.writerow(row)
                csv_flush()
            agg = {c: [0, 1 << 30, -1, 0] for c in range(3)}
            agg_t0 = time.time()

        if self.acq_mode == "stats":
            agg = {c: [0, 1 << 30, -1, 0] for c in range(3)}

        sock = None
        try:
            try:
                sock = socket.create_connection((ip, 1030), timeout=5)
                sock.settimeout(1.0)
                sock.sendall(bytes([0x02, 0x01, 0x05, 0x00, 0x00, 0x00, 0xDD, 0xAA]))
                ack = sock.recv(8)
                if len(ack) != 8 or ack[2] != 0x05:
                    self.root.after(0, lambda: self._acq(f"[FAIL] 开始采集 ACK 异常: {ack.hex()}"))
                    return
            except Exception as e:
                self.root.after(0, lambda e=e: self._acq(f"[FAIL] 连接失败: {e}"))
                return
            self.acq_sock = sock
            self.acq_running = True
            self.root.after(0, lambda: self._acq("[OK] 采集已开始，接收数据中 ..."))

            buf = b""
            max_len = max(STREAM_FRAME_LENS)
            while self.acq_running:
                try:
                    data = sock.recv(8192)
                    if not data:
                        break
                except socket.timeout:
                    continue
                except OSError:
                    break
                buf += data

                # 先攒够"最长帧"的字节再判定：否则可能把 738B 帧当坏帧滑掉
                while len(buf) >= max_len:
                    flen = sniff_frame_len(buf)
                    if flen is None:
                        # 帧头对不上 → 直接跳到下一个候选帧头（比逐字节滑动快很多）
                        pos = buf.find(STREAM_HEADER_MAGIC, 1)
                        if pos < 0:
                            buf = buf[-(STREAM_HDR_LEN - 1):]
                        else:
                            buf = buf[pos:]
                            self.acq_bad += 1
                        continue
                    r = parse_stream_frame(buf, flen)
                    if r is None:
                        buf = buf[1:]          # 滑窗重对齐
                        self.acq_bad += 1
                        continue
                    self.acq_frame_len = flen
                    pkg, c1, c2, c3 = r
                    # 温湿度必须在 buf 前移之前取（[727:731] 属于本帧尾部）
                    self.acq_hdc = parse_hdc_tail(buf, flen)
                    buf = buf[flen:]

                    # 丢帧检测（uint16 回绕安全）
                    if self.acq_last_pkg is not None:
                        diff = (pkg - self.acq_last_pkg - 1) & 0xFFFF
                        if diff:
                            self.acq_lost += diff
                    self.acq_last_pkg = pkg

                    # 帧率（EMA，抹掉 TCP 聚合造成的抖动）
                    now = time.monotonic()
                    if self.acq_t_prev is not None:
                        dt = now - self.acq_t_prev
                        if dt > 1e-6:
                            inst = 1.0 / dt
                            self.acq_fps = inst if self.acq_fps <= 0 else (
                                0.9 * self.acq_fps + 0.1 * inst)
                    self.acq_t_prev = now

                    # 更新曲线缓冲
                    for ch, vals in ((0, c1), (1, c2), (2, c3)):
                        self.acq_last_val[ch] = vals[-1]
                        self.acq_buf[ch].extend(vals)
                        if len(self.acq_buf[ch]) > self.acq_max_pts * 2:
                            del self.acq_buf[ch][:len(self.acq_buf[ch]) - self.acq_max_pts]

                    # 噪声统计 + 趋势
                    stats = [calc_channel_stats(v) for v in (c1, c2, c3)]
                    for ch in range(3):
                        self.acq_noise[ch] = stats[ch]
                        self.acq_trend[ch].append(stats[ch][1])     # σ
                        if len(self.acq_trend[ch]) > 200:
                            del self.acq_trend[ch][:-200]

                    # 均值趋势聚合（每间隔秒一个点，与 CSV 模式无关）
                    for c, vals in enumerate((c1, c2, c3)):
                        a = self.acq_mean_agg[c]
                        a[0] += sum(vals)
                        a[1] += len(vals)
                    if time.time() - self.acq_mean_t0 >= self.acq_interval:
                        for c in range(3):
                            a = self.acq_mean_agg[c]
                            self.acq_mean_trend[c].append(a[0] / a[1] if a[1] else 0.0)
                            if len(self.acq_mean_trend[c]) > 600:
                                del self.acq_mean_trend[c][:-600]
                            self.acq_mean_agg[c] = [0, 0]
                        self.acq_mean_t0 = time.time()

                    # CSV 写入（按模式）
                    if writer:
                        # 设备时基：首帧墙钟 + 累计帧号×80ms + 帧内点序(1ms)。
                        # 不能用 datetime.now()：主机侧帧间隔实测 0/42/80/160ms，
                        # 那是 TCP 聚合与调度造成的，不是采集时刻。
                        # 用"累计帧号"而不是 (pkg - pkg0)，可以正确跨 uint16 回绕，
                        # 且丢帧时包号跳变会自动反映成时间跳变（真实情况）。
                        if self.csv_pkg_prev is None:
                            now = datetime.now()
                            self.csv_t0_ms = ((now.hour * 60 + now.minute) * 60
                                              + now.second) * 1000 + now.microsecond // 1000
                            self.csv_frame_no = 0
                        else:
                            self.csv_frame_no += (pkg - self.csv_pkg_prev) & 0xFFFF
                        self.csv_pkg_prev = pkg
                        dev_ms = self.csv_t0_ms + self.csv_frame_no * 80
                        self.csv_dev_ms = dev_ms

                        if self.acq_mode == "raw":
                            hdc_t, hdc_h = self.acq_hdc
                            t_txt = "" if hdc_t is None else f"{hdc_t:.2f}"
                            h_txt = "" if hdc_h is None else f"{hdc_h:.2f}"
                            for i in range(80):
                                writer.writerow([c1[i], c2[i], c3[i],
                                                 t_txt, h_txt, pkg,
                                                 self._fmt_ms(dev_ms + i)])
                            csv_flush()
                        else:
                            for c, vals in enumerate((c1, c2, c3)):
                                a = agg[c]
                                a[0] += sum(vals)
                                a[1] = min(a[1], min(vals))
                                a[2] = max(a[2], max(vals))
                                a[3] += len(vals)
                            if time.time() - agg_t0 >= self.acq_interval:
                                flush_stats()

                    # UI 刷新（每帧）
                    self.root.after(0, self._acq_refresh)

        finally:
            # 无论正常退出还是异常，都恢复 UI 状态
            if writer and self.acq_mode == "stats":
                flush_stats()
            self.acq_running = False
            if sock:
                try:
                    sock.close()
                except Exception:
                    pass
            if self.acq_csv:
                try:
                    self.acq_csv.flush()
                    self.acq_csv.close()
                except Exception:
                    pass
            self.acq_csv = None
            self.root.after(0, lambda: self._acq(
                f"[*] 采集结束: 末包={self.acq_last_pkg}, 丢帧={self.acq_lost}, 坏帧={self.acq_bad}"))
            self.root.after(0, self._acq_reset_ui)

    def _acq_refresh(self):
        self._acq_redraw()
        self._acq_redraw_trend()
        self._acq_redraw_mean()
        # 实时值 + 噪声统计标签
        unit_k = self._lsb_mv() if self.acq_unit_var.get() == "mV" else 1.0
        unit = "mV" if unit_k != 1.0 else "LSB"
        for ch, lbl in self.noise_labels.items():
            st = self.acq_noise[ch]
            cur = self.acq_last_val[ch]
            if st is None:
                lbl.config(text=f"探头{ch + 1}: 当前- 均值- σ- 峰峰-")
            else:
                lbl.config(text=(
                    f"探头{ch + 1}: 当前{self._fmt_num((cur or 0) * unit_k)} "
                    f"均值{self._fmt_num(st[0] * unit_k)} "
                    f"σ{self._fmt_num(st[1] * unit_k)} "
                    f"峰峰{self._fmt_num(st[2] * unit_k)} [{unit}]"))
        # 状态栏
        size_txt = ""
        if self.acq_csv_path:
            try:
                size_txt = f" | 已存 {os.path.getsize(self.acq_csv_path) / 1024:.1f} KB"
            except OSError:
                pass
        self.acq_status.set(
            f"{self.acq_frame_len or '-'}B | {self.acq_fps:4.1f} fps | "
            f"包号 {self.acq_last_pkg if self.acq_last_pkg is not None else '-'} | "
            f"丢帧 {self.acq_lost} | 坏帧 {self.acq_bad}" + size_txt)

        # 温湿度：498B 老帧或固件未接 HDC 时显示 "-"
        hdc_t, hdc_h = getattr(self, "acq_hdc", (None, None))
        if hdc_t is None or hdc_h is None:
            self.hdc_status.set("温湿度 -（无器件/帧内无效）")
        else:
            self.hdc_status.set(f"温湿度 {hdc_t:.2f} °C / {hdc_h:.2f} %RH")

    @staticmethod
    def _fmt_ms(ms_of_day):
        """毫秒数(当天) → HH:MM:SS:mmm，跨零点自动回绕。"""
        ms_of_day %= 86400000
        return "%02d:%02d:%02d:%03d" % (ms_of_day // 3600000,
                                        (ms_of_day // 60000) % 60,
                                        (ms_of_day // 1000) % 60,
                                        ms_of_day % 1000)

    @staticmethod
    def _fmt_num(v):
        """把码值/电压压成紧凑刻度文字：2.249M / 3.20k / -1.45 / 0.5964"""
        a = abs(v)
        if a >= 1e6:
            return f"{v / 1e6:.3f}M"
        if a >= 1e3:
            return f"{v / 1e3:.2f}k"
        if a >= 10:
            return f"{v:.1f}"
        if a >= 1:
            return f"{v:.2f}"
        return f"{v:.4f}"

    @staticmethod
    def _median(data):
        """中位数（纯标准库，1000 点时约 60us，12.5Hz 刷新完全够）。"""
        s = sorted(data)
        m = len(s) // 2
        return float(s[m]) if len(s) % 2 else 0.5 * (s[m - 1] + s[m])

    def _reset_yscale(self):
        """切换显示模式/单位时清掉自动量程的平滑状态，避免量程慢慢爬。"""
        self.acq_auto_vmin = None
        self.acq_auto_vmax = None

    def _lsb_mv(self):
        """当前固件位宽下 1 LSB 等于多少 mV（19bit 模式是 24bit 的 32 倍）"""
        return lsb_mv(self.stream_bits)

    def _on_win_changed(self, *_):
        try:
            sec = float(self.acq_win_var.get().replace("s", ""))
        except ValueError:
            sec = 1.0
        self.acq_max_pts = max(200, int(sec * POINT_RATE))
        self._reset_yscale()

    # ---- 波形 Canvas（坐标轴 + 网格 + 比例）----
    def _acq_redraw(self):
        W = self.canvas.winfo_width()
        H = self.canvas.winfo_height()
        if W < 20 or H < 20:
            return
        self.canvas.delete("all")
        colors = ("#d00", "#0a0", "#00c")
        ml, mt, mr, mb = 64, 6, 8, 22          # 左侧留宽：要放得下 2.249M
        pw, ph = W - ml - mr, H - mt - mb
        n_max = max(2, self.acq_max_pts)

        ac = "AC" in self.acq_ac_var.get()
        k = self._lsb_mv() if self.acq_unit_var.get() == "mV" else 1.0
        unit = "mV" if k != 1.0 else "LSB"

        # 每通道取显示窗口内的点。
        # 默认 DC(原始) = 直接画码值，不做任何居中；切到 AC(去直流) 时才各自减中位数。
        series = []
        for ch in range(3):
            data = self.acq_buf[ch][-n_max:]
            if len(data) >= 2:
                base = self._median(data) if ac else 0.0
                series.append([(v - base) * k for v in data])
            else:
                series.append([])

        # 纵轴范围
        if self.acq_yscale.get() == "固定":
            try:
                vmin = float(self.acq_ymin_var.get()) * k
                vmax = float(self.acq_ymax_var.get()) * k
            except ValueError:
                vmin, vmax = -8388608.0 * k, 8388607.0 * k
            if vmax <= vmin:
                vmax = vmin + 1.0
        else:
            # 自动 = 直接取本窗口三路的 min/max（原始行为：保证所有曲线都在视野内）
            allv = [v for s in series for v in s]
            if not allv:
                return
            lo, hi = min(allv), max(allv)
            span = hi - lo
            pad = max(span * 0.08, 1.0 if k == 1.0 else 1e-3)
            vmin, vmax = lo - pad, hi + pad
            if self.acq_auto_vmin is not None:  # 轻微平滑防跳动
                vmin = 0.5 * vmin + 0.5 * self.acq_auto_vmin
                vmax = 0.5 * vmax + 0.5 * self.acq_auto_vmax
            self.acq_auto_vmin, self.acq_auto_vmax = vmin, vmax

        def my(v):
            return mt + (vmax - v) / (vmax - vmin) * ph

        def x_of(offset):
            # 右对齐：最新点贴右边，横轴刻度才是真实时间
            return ml + pw * offset / (n_max - 1)

        # Y 网格 + 刻度（紧凑写法）
        for j in range(5):
            v = vmin + (vmax - vmin) * j / 4
            y = my(v)
            self.canvas.create_line(ml, y, ml + pw, y, fill="#e0e0e0", dash=(2, 2))
            self.canvas.create_text(ml - 4, y, text=self._fmt_num(v), anchor=tk.E,
                                    font=("Microsoft YaHei", 7))
        self.canvas.create_text(ml + 2, mt + 2,
                                text=f"{'AC(去直流)' if ac else 'DC(原始)'} / {unit}",
                                anchor=tk.NW, font=("Microsoft YaHei", 7), fill="#666")
        # X 轴刻度（秒；每通道 1000 点/秒）
        win_s = n_max / float(POINT_RATE)
        for j in range(5):
            t = -win_s + win_s * j / 4
            x = ml + pw * j / 4
            self.canvas.create_line(x, mt + ph, x, mt + ph + 4, fill="#999")
            self.canvas.create_text(x, mt + ph + 6, text=f"{t:.2f}s", anchor=tk.N,
                                    font=("Microsoft YaHei", 6))
        if vmin < 0 < vmax:                     # 零基线
            y0 = my(0)
            self.canvas.create_line(ml, y0, ml + pw, y0, fill="#bbb")

        # 三通道曲线（点太密时按像素列做 min/max 包络抽稀，避开混叠假象）
        for ch in range(3):
            data = series[ch]
            n = len(data)
            if n < 2:
                continue
            left = n_max - n
            coords = []
            if n <= MAX_DRAW_PTS:
                for i, v in enumerate(data):
                    coords.append(x_of(left + i))
                    coords.append(my(v))
            else:
                cols = max(2, min(int(pw), 900))
                per = n / float(cols)
                for c in range(cols):
                    a = int(c * per)
                    b = max(a + 1, int((c + 1) * per))
                    seg = data[a:b]
                    coords.append(x_of(left + a))
                    coords.append(my(min(seg)))
                    coords.append(x_of(left + b - 1))
                    coords.append(my(max(seg)))
            self.canvas.create_line(*coords, fill=colors[ch], width=1)

    # ---- σ 趋势 Canvas ----
    def _acq_redraw_trend(self):
        W = self.trend_canvas.winfo_width()
        H = self.trend_canvas.winfo_height()
        if W < 20 or H < 20:
            return
        self.trend_canvas.delete("all")
        colors = ("#d00", "#0a0", "#00c")
        tmax = 200
        vm = 0.0
        for ch in range(3):
            if self.acq_trend[ch]:
                vm = max(vm, max(self.acq_trend[ch]))
        vmax = vm * 1.1 if vm > 0 else 1.0
        for ch in range(3):
            data = self.acq_trend[ch]
            n = len(data)
            if n < 2:
                continue
            coords = []
            for i, v in enumerate(data):
                x = (i / (tmax - 1)) * W
                y = H - 3 - (v / vmax) * (H - 6)
                coords.extend((x, y))
            self.trend_canvas.create_line(*coords, fill=colors[ch], width=1)
        self.trend_canvas.create_text(3, 2, text=f"max σ {vm:.1f}", anchor=tk.NW,
font=("Microsoft YaHei", 7), fill="#666")

    # ---- 均值趋势 Canvas（每间隔秒一个点，画"相对首点的漂移"）----
    def _acq_redraw_mean(self):
        W = self.mean_canvas.winfo_width()
        H = self.mean_canvas.winfo_height()
        if W < 20 or H < 20:
            return
        self.mean_canvas.delete("all")
        colors = ("#d00", "#0a0", "#00c")
        tmax = 600
        # 原始行为：画**绝对均值**（不相对首点、不居中）
        series = [list(self.acq_mean_trend[ch]) for ch in range(3)]
        allv = [v for s in series for v in s]
        if not allv:
            return
        vmin, vmax = min(allv), max(allv)
        pad = max((vmax - vmin) * 0.1, 1.0)
        vmin -= pad
        vmax += pad
        for ch in range(3):
            data = series[ch]
            n = len(data)
            if n < 2:
                continue
            coords = []
            for i, v in enumerate(data):
                x = (i / (tmax - 1)) * W
                y = H - 3 - (v - vmin) / (vmax - vmin) * (H - 6)
                coords.extend((x, y))
            self.mean_canvas.create_line(*coords, fill=colors[ch], width=1)
        self.mean_canvas.create_text(
            3, 2,
            text=f"均值 {self._fmt_num(vmin + pad)}~{self._fmt_num(vmax - pad)} "
                 f"({len(self.acq_mean_trend[0])}点)",
            anchor=tk.NW, font=("Microsoft YaHei", 7), fill="#666")

    # ---- W2 统计 (0x1A) / 文本命令 ----
    def _acq_read_stats(self, clear=False):
        ip = self.acq_ip_var.get().strip()
        self._acq(f"[*] 读 0x1A 统计{'（先清零）' if clear else ''} ...")

        def work():
            try:
                st = read_w2_stats(ip, clear=clear)
            except Exception as e:
                self.root.after(0, lambda e=e: self._acq(f"[FAIL] 0x1A: {e}"))
                return
            self.root.after(0, lambda: self._show_stats(st))

        threading.Thread(target=work, daemon=True).start()

    def _show_stats(self, st):
        lines = [f"0x1A seq={st['seq']}  帧数={st['frames']}  丢帧={st['drops']}  "
                 f"断流={st['stalled']}  帧长={st['len']}B   "
                 f"(dur 目标 1000.0us, CH1 ok% 90~99, CH2/3 =100, outl 应随突发增长)"]
        lines.append("通道 %9s %9s %7s %6s %6s %8s %5s %5s %5s %8s %8s %8s" % (
            "trig", "ok", "ok%", "late", "ready", "timeout", "drop", "skip", "outl",
            "dur(us)", "min(us)", "max(us)"))
        for i, d in enumerate(st["ch"]):
            outl = "-" if d["err_outlier"] < 0 else "%d" % d["err_outlier"]
            lines.append(
                "CH%d  %9d %9d %7.2f %6d %6d %8d %5d %5d %5s %8.1f %8.1f %8.1f" % (
                    i + 1, d["trig"], d["ok"], d["ok_pct"], d["late"], d["err_ready"],
                    d["err_timeout"], d["blk_drop"], d["skip"], outl,
                    d["blk_dur"] / CYC_PER_US, d["blk_dur_min"] / CYC_PER_US,
                    d["blk_dur_max"] / CYC_PER_US))
        self.stats_text.configure(state=tk.NORMAL)
        self.stats_text.delete("1.0", tk.END)
        self.stats_text.insert(tk.END, "\n".join(lines))
        self.stats_text.configure(state=tk.DISABLED)
        self._acq("[OK] 统计已更新（CH1 ok% 正常 90~99，CH2/CH3 应 =100，drop 应 =0）")

    def _acq_send_cmd(self):
        cmd = self.cmd_var.get().strip()
        if not cmd:
            return
        ip = self.acq_ip_var.get().strip()
        self._acq(f"[>] {cmd}")

        def work():
            try:
                txt = send_text_command(ip, cmd)
            except Exception as e:
                self.root.after(0, lambda e=e: self._acq(f"[FAIL] {e}"))
                return
            msg = (txt or "(无响应)").strip().replace("\r\n", "\n       ")
            self.root.after(0, lambda: self._acq("[<] " + msg))

        threading.Thread(target=work, daemon=True).start()

    def _acq_stop(self):
        if not self.acq_running and self.acq_sock is None:
            return
        self.acq_running = False
        ip = self.acq_ip_var.get().strip()
        try:
            stop_stream(ip)          # 发 0x06 让设备停 TIM7
        except Exception:
            pass
        try:
            if self.acq_sock:
                self.acq_sock.close()
        except Exception:
            pass
        self.acq_sock = None
        self._acq_reset_ui()

    def _acq_reset_ui(self):
        self.acq_btn_start.configure(state=tk.NORMAL)
        self.acq_btn_stop.configure(state=tk.DISABLED)


def _relaunch_as_admin():
    """以管理员身份重新启动本程序（触发 UAC 提示）。返回是否成功发起。"""
    try:
        if getattr(sys, "frozen", False):
            exe, params = sys.executable, ""
        else:
            exe, params = sys.executable, f'"{__file__}"'
        ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)
        return True
    except Exception:
        return False


def main(argv=None):
    """命令行参数:
        --ip 172.16.1.69   指定设备 IP
        --auto             打开就切到「数据采集」并自动开流（省一次点击）
        --window 5s        波形窗口 1s/2s/5s
        --dc               默认 DC 原始显示（默认 AC 去直流）
        --csv <路径前缀>   自动勾选录制 CSV（实际文件名会加时间戳）
    """
    import argparse
    ap = argparse.ArgumentParser(description="三探头 AD7767 上位机（采集/OTA/IP）")
    ap.add_argument("--ip", default=None, help="设备 IP，默认 %s" % DEFAULT_IP)
    ap.add_argument("--auto", action="store_true", help="自动切到采集页并开流")
    ap.add_argument("--window", default=None, choices=("1s", "2s", "5s"), help="波形窗口")
    ap.add_argument("--dc", action="store_true", help="默认 DC 原始显示")
    ap.add_argument("--csv", default=None, metavar="PATH", help="自动录制 CSV")
    args, _unknown = ap.parse_known_args(argv)

    root = tk.Tk()
    gui = UpgradeGUI(root)

    if args.ip:
        for var in (gui.acq_ip_var, gui.ip_var, gui.cfg_ip_var):
            var.set(args.ip)
    if args.window:
        gui.acq_win_var.set(args.window)
        gui._on_win_changed()
    if args.dc:
        gui.acq_ac_var.set("DC(原始)")
        gui._reset_yscale()
    if args.csv:
        gui.csv_var.set(True)
        gui.csv_path_var.set(args.csv)

    if args.auto:
        # 未选中的 Notebook 页不会被 map，Canvas 宽度为 1 → 绘图会 early-return，
        # 所以必须先切到「数据采集」页再开流。
        root.after(80, lambda: gui.nb.select(2))
        root.after(200, gui._acq_start)

    root.mainloop()


if __name__ == "__main__":
    main()
