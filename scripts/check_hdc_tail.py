# -*- coding: utf-8 -*-
"""不开界面，直接抓帧并解出帧尾温湿度（HDC1010）—— 用于快速验证固件出数是否正常。

用法:
    python check_hdc_tail.py                     # 默认 172.16.1.69，抓 5 帧
    python check_hdc_tail.py -n 20               # 抓 20 帧
    python check_hdc_tail.py --ip 172.16.1.70    # 指定设备
    python check_hdc_tail.py --seconds 10        # 按时间抓

输出每帧的 [727:729] 温度、[729:731] 湿度、包序号与 CRC 结果，
最后打印一行统计（温湿度变化范围、帧率、丢帧）。
"""
import argparse
import socket
import struct
import sys
import time

sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.abspath(__file__)))

from onekey_upgrade import (parse_stream_frame, parse_hdc_tail, sniff_frame_len,
                            STREAM_HEADER_MAGIC, STREAM_HDR_LEN)

DEFAULT_IP = "172.16.1.69"
PORT = 1030

# 二进制命令（与固件 tcp_echoserver.c 的命令码一致）
CMD_START = bytes([0x02, 0x01, 0x05, 0x00, 0x00, 0x00, 0xDD, 0xAA])
CMD_STOP = bytes([0x02, 0x01, 0x06, 0x00, 0x00, 0x00, 0xDD, 0xAA])


def main(argv=None):
    ap = argparse.ArgumentParser(description="抓帧并解出帧尾温湿度")
    ap.add_argument("--ip", default=DEFAULT_IP, help="设备 IP，默认 %s" % DEFAULT_IP)
    ap.add_argument("-n", "--frames", type=int, default=5, help="抓多少帧，默认 5")
    ap.add_argument("--seconds", type=float, default=0.0,
                    help="按时间抓（秒）；给了这个参数就忽略 -n")
    args = ap.parse_args(argv)

    s = socket.socket()
    s.settimeout(6.0)
    try:
        s.connect((args.ip, PORT))
    except OSError as e:
        print("[FAIL] 连不上 %s:1030 -> %s" % (args.ip, e))
        print("       检查：网线、PC 是否在 172.16.1.x 网段、板子是否启动（先 ping %s）" % args.ip)
        return 1

    s.sendall(CMD_START)
    buf = b""
    got = 0
    t_start = time.time()
    t_first = None
    pkg0 = pkg_last = None
    temps, humis = [], []
    crc_bad = 0

    print("抓帧中... (Ctrl+C 可提前结束)\n")
    print("  包号   [727:729]  [729:731]    温度      湿度     CRC")
    print("  " + "-" * 62)
    try:
        while True:
            if args.seconds > 0:
                if time.time() - t_start >= args.seconds:
                    break
            elif got >= args.frames:
                break

            try:
                data = s.recv(65536)
            except socket.timeout:
                break
            if not data:
                break
            buf += data

            while len(buf) >= 738:
                flen = sniff_frame_len(buf)
                if flen is None:
                    pos = buf.find(STREAM_HEADER_MAGIC, 1)
                    buf = buf[-(STREAM_HDR_LEN - 1):] if pos < 0 else buf[pos:]
                    continue

                t_bytes = bytes(buf[727:729])
                h_bytes = bytes(buf[729:731])
                t_raw = struct.unpack(">h", t_bytes)[0]
                h_raw = struct.unpack(">H", h_bytes)[0]
                crc_ok = (sum(buf[0:733]) & 0xFF) == buf[733]

                r = parse_stream_frame(buf, flen)
                t_val, h_val = parse_hdc_tail(buf, flen)
                pkg = (buf[731] << 8) | buf[732]
                buf = buf[flen:]

                if r is None:
                    continue
                if not crc_ok:
                    crc_bad += 1

                if t_first is None:
                    t_first = time.time()
                    pkg0 = pkg
                pkg_last = pkg
                got += 1

                if t_val is not None:
                    temps.append(t_val)
                    humis.append(h_val)
                    t_s = "%7.2f C" % t_val
                    h_s = "%7.2f %%" % h_val
                else:
                    t_s = "  无效(哨兵)"
                    h_s = "  无效(哨兵)"

                print("  %5d   %s     %s  %s  %s  %s" %
                      (pkg, t_bytes.hex(" ").upper(), h_bytes.hex(" ").upper(),
                       t_s, h_s, "OK" if crc_ok else "BAD"))
    except KeyboardInterrupt:
        print("\n(手动中断)")
    finally:
        try:
            s.sendall(CMD_STOP)
        except OSError:
            pass
        s.close()

    print()
    if got == 0:
        print("[FAIL] 一帧都没收到。可能：固件未起流 / 帧长不是 738B / 网络抖动。")
        return 2

    span = 0
    if pkg0 is not None and pkg_last is not None:
        span = (pkg_last - pkg0) & 0xFFFF
    el = (time.time() - t_first) if t_first else 0.0

    print("=== 汇总 ===")
    print("  收到帧数    : %d" % got)
    print("  包号范围    : %d .. %d (跨度 %d)" % (pkg0, pkg_last, span))
    print("  丢帧        : %d" % max(0, span - (got - 1)))
    print("  CRC 坏帧    : %d" % crc_bad)
    if el > 0 and span > 0 and got >= 20:
        print("  帧率        : %.3f fps / %.3f ms 每帧" % (span / el, el / span * 1000.0))
    else:
        print("  帧率        : 帧数太少(<20)不计算 —— TCP 合包会把短窗口算偏，"
              "要测帧率请用 -n 200 或 --seconds 15")
    if temps:
        print("  温度        : %.2f ~ %.2f °C" % (min(temps), max(temps)))
        print("  湿度        : %.2f ~ %.2f %%RH" % (min(humis), max(humis)))
        print("  取值个数    : 温度 %d 种 / 湿度 %d 种"
              "（相邻帧重复同一值是正常的：温湿度约 10 Hz 刷新，帧是 12.5 Hz）"
              % (len(set(temps)), len(set(humis))))
    else:
        print("  温度/湿度   : 全部无效 —— 检查 hdc 命令与 hdcscan")
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())

