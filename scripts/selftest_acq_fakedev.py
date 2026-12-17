#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集链路自测：用假设备（本机 TCP 服务端）跑通 GUI 的收包/解析/绘图，
不需要真板子。改完 onekey_upgrade*.py 后先跑这个，再上板。

用法: python selftest_acq_fakedev.py [738|498]
"""
import math
import socket
import sys
import threading
import time
import tkinter as tk

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import onekey_upgrade_gui as G
import onekey_upgrade as U

HDR = bytes.fromhex("02012541424344")   # v2: 41 42 43 44 ("ABCD")
TAIL = bytes.fromhex("ADDADDAA")
ACK = bytes.fromhex("020105000000DDAA")


def build_738(pkg, c1, c2, c3):
    f = bytearray(738)
    f[0:7] = HDR
    for ch, vals in enumerate((c1, c2, c3)):
        for i, v in enumerate(vals):
            o = 7 + ch * 240 + i * 3
            f[o:o + 3] = (v & 0xFFFFFF).to_bytes(3, "big")
    f[731] = (pkg >> 8) & 0xFF
    f[732] = pkg & 0xFF
    f[733] = sum(f[0:733]) & 0xFF
    f[734:738] = TAIL
    return bytes(f)


def build_498(pkg, c1, c2, c3):
    f = bytearray(498)
    f[0:7] = HDR
    for ch, vals in enumerate((c1, c2, c3)):
        for i, v in enumerate(vals):
            o = 7 + ch * 160 + i * 2
            f[o] = (v >> 8) & 0xFF
            f[o + 1] = v & 0xFF
    f[491] = (pkg >> 8) & 0xFF
    f[492] = pkg & 0xFF
    f[493] = sum(f[0:493]) & 0xFF
    f[494:498] = TAIL
    return bytes(f)


def make_points(k):
    """三通道各 80 点：CH1 直流 + 小噪声；CH2/CH3 同频反相（模拟实测）"""
    t0 = k * 0.08

    def c1(i):
        return 2248664 + int(60 * math.sin(i * 1.7))

    def c2(i):
        return 2328570 + int(1380 * math.sin(2 * math.pi * 130.4 * (t0 + i * 0.001)))

    def c3(i):
        return 2328372 - int(1374 * math.sin(2 * math.pi * 130.4 * (t0 + i * 0.001)))

    return [c1(i) for i in range(80)], [c2(i) for i in range(80)], [c3(i) for i in range(80)]


class FakeDevice(threading.Thread):
    def __init__(self, port_holder, fmt, n_frames=80):
        super().__init__(daemon=True)
        self.fmt = fmt
        self.n = n_frames
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(4)
        port_holder.append(self.srv.getsockname()[1])

    def run(self):
        conn, _ = self.srv.accept()
        conn.settimeout(3.0)
        try:
            req = b""
            while len(req) < 8:
                req += conn.recv(8 - len(req))
            conn.sendall(ACK)
            for k in range(self.n):
                c1, c2, c3 = make_points(k)
                fr = (build_738 if self.fmt == 738 else build_498)(k, c1, c2, c3)
                conn.sendall(fr)
                if k in (3, 9):                      # 混入垃圾字节，测重对齐
                    conn.sendall(b"\x00\x00\x00")
                time.sleep(0.01)
            time.sleep(2.0)
        except Exception as e:
            print("server:", e)
        finally:
            try:
                conn.close()
            except Exception:
                pass


def synth_stats(v2=True):
    """构造一帧 0x1A 统计并走真实解析路径（v2=True → 153B/含 err_outlier）"""
    import struct
    ch_len = 44 if v2 else 40
    nfield = 11 if v2 else 10
    n = 16 + ch_len * 3 + 5
    f = bytearray(n)
    f[0] = 0x02
    f[1] = 0x01
    f[2] = 0x1A
    f[3] = 7
    struct.pack_into(">I", f, 4, 1234)
    struct.pack_into(">I", f, 8, 2)
    f[12] = 0
    vals = [(566164, 560640, 4120, 695, 0, 32, 666, 168004, 167896, 168116, 9876),
            (566162, 566002, 0, 0, 0, 0, 0, 168004, 167900, 168108, 0),
            (566179, 566179, 0, 0, 0, 0, 0, 168004, 167901, 168107, 3)]
    o = 16
    for ch in vals:
        for v in ch[:nfield]:
            struct.pack_into(">I", f, o, v)
            o += 4
    body = n - 5
    f[body] = sum(f[0:body]) & 0xFF
    f[body + 1:body + 5] = TAIL
    return U.parse_w2_stats(bytes(f))


def main():
    fmt = int(sys.argv[1]) if len(sys.argv) > 1 else 738
    ports = []
    FakeDevice(ports, fmt).start()
    while not ports:
        time.sleep(0.02)
    port = ports[0]
    print("fake device on 127.0.0.1:%d, frame=%dB" % (port, fmt))

    real_cc = G.socket.create_connection
    G.socket.create_connection = lambda addr, *a, **kw: real_cc(("127.0.0.1", port), *a, **kw)

    root = tk.Tk()
    root.geometry("940x880+40+40")
    gui = G.UpgradeGUI(root)
    gui.acq_ip_var.set("127.0.0.1")
    gui.csv_var.set(False)
    # 未选中的 Notebook 页不会被 map，Canvas 宽度=1 → 绘图会 early-return，
    # 所以自测必须切到「数据采集」页
    for w in root.winfo_children():
        if isinstance(w, tk.ttk.Notebook):
            w.select(2)
    root.update_idletasks()

    deadline = time.time() + 15
    state = {"result": None}

    def finish(ok):
        info = {
            "ok": ok,
            "frame_len": gui.acq_frame_len,
            "last_pkg": gui.acq_last_pkg,
            "lost": gui.acq_lost,
            "bad": gui.acq_bad,
            "last_val": dict(gui.acq_last_val),
            "fps": gui.acq_fps,
            "items": len(gui.canvas.find_all()),
            "label": gui.noise_labels[1].cget("text"),
            "status": gui.acq_status.get(),
        }
        # 统计表格 + 切 DC/单位 后重绘（验证格式化与量程切换不炸）
        try:
            st_v2 = synth_stats(True)
            st_v1 = synth_stats(False)
            info["stats_len"] = (st_v2["len"], st_v1["len"],
                                 st_v2["ch"][0]["err_outlier"], st_v1["ch"][0]["err_outlier"])
            gui._show_stats(st_v2)
            info["stats"] = gui.stats_text.get("1.0", tk.END).strip()
        except Exception as e:
            info["stats"] = "EXC %r" % (e,)
        try:
            gui.acq_ac_var.set("DC(原始)")
            gui.acq_unit_var.set("mV")
            gui._on_win_changed()
            gui._acq_refresh()
            info["dc_items"] = len(gui.canvas.find_all())
            info["dc_label"] = gui.noise_labels[1].cget("text")
        except Exception as e:
            info["dc_items"] = "EXC %r" % (e,)
        state["result"] = info
        gui.acq_running = False
        try:
            if gui.acq_sock:
                gui.acq_sock.close()
        except Exception:
            pass
        root.after(120, root.destroy)

    def poll():
        done = gui.acq_last_pkg is not None and gui.acq_last_pkg >= 60
        if done or time.time() > deadline:
            root.after(400, lambda: finish(done))
        else:
            root.after(50, poll)

    root.after(150, gui._acq_start)
    root.after(300, poll)
    root.mainloop()

    r = state["result"] or {}
    print("frame_len  :", r.get("frame_len"))
    print("last_pkg   :", r.get("last_pkg"), " lost:", r.get("lost"), " bad:", r.get("bad"))
    print("last_val   :", r.get("last_val"))
    print("fps        : %.2f" % (r.get("fps") or 0))
    print("canvas pts :", r.get("items"), "items")
    print("noise label:", r.get("label"))
    print("status     :", r.get("status"))
    print("DC/mV 重绘 :", r.get("dc_items"), "items |", r.get("dc_label"))
    print("stats len  :", r.get("stats_len"), "(期望 153,141,9876,-1)")
    print("stats table:")
    print(r.get("stats"))
    ok = (bool(r.get("ok")) and r.get("frame_len") == fmt and r.get("lost") == 0
          and isinstance(r.get("dc_items"), int) and r.get("dc_items") > 0
          and "CH1" in (r.get("stats") or "")
          and r.get("stats_len") == (153, 141, 9876, -1))
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
