#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
738B data-frame verifier (W3.4) -- one short run, tells you whether this firmware's
data path is healthy. Exit code is CI-friendly (0 = pass, 1 = fail).

Division of labour with monitor_7x24.py:
  - this script: grab N frames (default 25), byte-level check + decode all 3 channels
  - monitor_7x24.py: 7x24 long run, only counts frame loss / disconnects, no decoding

Frame layout (must match Core/Src/tcp_echoserver.c):
  offset 0..6    : 02 01 25 41 42 43 44
  offset 7..726  : 720 B payload = 3 ch x 80 pts x 3 B (big-endian 24-bit two's complement)
                   channel ch, point i -> 7 + ch*240 + i*3
  offset 727..730: 00 00 00 00
  offset 731..732: frame sequence (big-endian 16-bit, +1 per frame)
  offset 733     : checksum = sum(bytes[0..732]) & 0xFF
  offset 734..737: AD DA DD AA

Usage:
  python verify_frame_v2.py                        # 172.16.1.69, 25 frames
  python verify_frame_v2.py --frames 120           # ~10 s
  python verify_frame_v2.py --no-decode            # structure only (faster)
"""

import argparse
import socket
import struct
import sys
import time

# ---- frame constants (keep in sync with firmware) ----
FRAME_LEN = 738
HDR = bytes.fromhex("02012541424344")   # v2: 02 01 25 41 42 43 44 ("ABCD")
# 还没烧新固件的板子仍发 v1 帧头 31 32 33 34, 一并接受, 免得升级过渡期误报失败。
HDRS = (HDR, bytes.fromhex("02012531323334"))
HDR_LEN = 7
CH_NUM = 3
PTS_PER_CH = 80
CH_BYTES = PTS_PER_CH * 3          # 240
DATA_LEN = CH_BYTES * CH_NUM       # 720
SEQ_OFF = 731
CRC_OFF = 733
TAIL = bytes.fromhex("ADDADDAA")   # 734..737

CMD_START = bytes.fromhex("020105000000DDAA")
CMD_STOP = bytes.fromhex("020106000000DDAA")


def decode_points(frame):
    """Return [[ch1 80 pts], [ch2 ...], [ch3 ...]] in signed 24-bit."""
    out = []
    for ch in range(CH_NUM):
        base = HDR_LEN + ch * CH_BYTES
        pts = []
        for i in range(PTS_PER_CH):
            o = base + i * 3
            v = (frame[o] << 16) | (frame[o + 1] << 8) | frame[o + 2]
            if v & 0x800000:
                v -= 0x1000000
            pts.append(v)
        out.append(pts)
    return out


def recv_frames(sock, want, timeout_s):
    """Slice `want` complete frames out of the TCP stream."""
    buf = bytearray()
    frames = []
    # t_frame[k] = wall time when frame k became complete in our buffer
    stats = {"resync": 0, "bytes": 0, "ack": b"", "t_frame": []}
    deadline = time.monotonic() + timeout_s

    while len(frames) < want and time.monotonic() < deadline:
        try:
            chunk = sock.recv(8192)
        except socket.timeout:
            continue
        if not chunk:
            break
        stats["bytes"] += len(chunk)
        buf.extend(chunk)

        # first 8 bytes are the 0x05 ACK
        if not stats["ack"] and len(buf) >= 8:
            stats["ack"] = bytes(buf[:8])
            del buf[:8]

        while len(frames) < want:
            pos = -1
            for h in HDRS:                       # 取两种帧头里最靠前的那个
                p = buf.find(h)
                if p >= 0 and (pos < 0 or p < pos):
                    pos = p
            if pos < 0:
                keep = max(0, len(buf) - (HDR_LEN - 1))
                del buf[:keep]
                break
            if pos > 0:
                stats["resync"] += 1
                del buf[:pos]
            if len(buf) < FRAME_LEN:
                break
            frames.append(bytes(buf[:FRAME_LEN]))
            stats["t_frame"].append(time.monotonic())
            del buf[:FRAME_LEN]

    return frames, stats


def main():
    ap = argparse.ArgumentParser(description="738B data-frame verifier")
    ap.add_argument("--ip", default="172.16.1.69")
    ap.add_argument("--port", type=int, default=1030)
    ap.add_argument("--frames", type=int, default=25)
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--no-decode", action="store_true", help="structure only, skip payload decode")
    args = ap.parse_args()

    print("=" * 72)
    print("[738B frame verifier] target %s:%d, want %d frames" % (args.ip, args.port, args.frames))
    print("=" * 72)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(1.0)
    try:
        sock.connect((args.ip, args.port))
    except OSError as e:
        print("FAIL: connect failed: %s" % e)
        return 2

    t0 = time.monotonic()
    sock.sendall(CMD_START)
    frames, st = recv_frames(sock, args.frames, args.timeout)
    t1 = time.monotonic()
    try:
        sock.sendall(CMD_STOP)
    except OSError:
        pass
    time.sleep(0.05)
    sock.close()

    n = len(frames)
    if n == 0:
        print("FAIL: no frame received")
        print("      hint: device must be awake (firmware wakes AD7767 at boot) "
              "and 0x05 must be accepted")
        return 1

    crc_ok = crc_bad = tail_bad = 0
    seqs = []
    rng = [[0x7FFFFFFF, -0x80000000] for _ in range(CH_NUM)]
    flat = [0] * CH_NUM

    for fr in frames:
        if fr[CRC_OFF] == (sum(fr[:CRC_OFF]) & 0xFF):
            crc_ok += 1
        else:
            crc_bad += 1
        if fr[FRAME_LEN - 4:] != TAIL:
            tail_bad += 1
        seqs.append(struct.unpack(">H", fr[SEQ_OFF:SEQ_OFF + 2])[0])

        if not args.no_decode:
            pts = decode_points(fr)
            for ch in range(CH_NUM):
                lo, hi = min(pts[ch]), max(pts[ch])
                if lo < rng[ch][0]:
                    rng[ch][0] = lo
                if hi > rng[ch][1]:
                    rng[ch][1] = hi
                if len(set(pts[ch])) == 1:      # whole frame identical -> channel stuck?
                    flat[ch] += 1

    gaps = dups = 0
    for a, b in zip(seqs, seqs[1:]):
        d = (b - a) & 0xFFFF
        if d == 0:
            dups += 1
        elif d > 1:
            gaps += d - 1

    # Rate is measured from the 1st to the last *complete* frame, so the 0x05 ACK
    # round-trip and the initial "FIFO is empty" transient do not bias it.
    tf = st["t_frame"]
    if len(tf) >= 2:
        elapsed = tf[-1] - tf[0]
        fps = (n - 1) / elapsed if elapsed > 0 else 0.0
    else:
        elapsed = t1 - t0
        fps = 0.0
    itv = 1000.0 / fps if fps else 0.0

    print("frames          : %d (measured over %.2f s)" % (n, elapsed))
    print("ack             : %s" % (st["ack"].hex(" ").upper() if st["ack"] else "(none)"))
    print("crc             : ok=%d bad=%d" % (crc_ok, crc_bad))
    print("tail            : bad=%d" % tail_bad)
    print("seq             : first=%d last=%d gaps=%d dups=%d" % (seqs[0], seqs[-1], gaps, dups))
    print("resync events   : %d" % st["resync"])
    print("rate            : %.2f fps, mean interval %.2f ms (expect 12.50 fps / 80.0 ms)" % (fps, itv))
    print("throughput      : %.0f B/s (expect ~9225)" % (fps * FRAME_LEN))
    if not args.no_decode:
        for ch in range(CH_NUM):
            print("CH%d range      : [%d, %d]   flat-frames=%d"
                  % (ch + 1, rng[ch][0], rng[ch][1], flat[ch]))

    ok = (crc_bad == 0 and tail_bad == 0 and gaps == 0 and dups == 0
          and st["resync"] == 0 and crc_ok == n)
    print("-" * 72)
    print("RESULT: " + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
