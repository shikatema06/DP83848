#!/usr/bin/env python3
"""Capture 738B stream frames to CSV in host_app format.

Usage: python capture_unified.py <output.csv> [seconds]
"""
import sys
import socket
import struct
import time
from datetime import datetime

HOST, PORT = '172.16.1.69', 1030
FRAME_LEN = 738
HDR_LEN = 7
CH_BYTES = 240
PTS = 80
TAIL = 727
MAGIC = b'\xad\xda\xdd\xaa'
CMD_START = bytes([0x02, 0x01, 0x05, 0, 0, 0, 0xDD, 0xAA])
CMD_STOP = bytes([0x02, 0x01, 0x06, 0, 0, 0, 0xDD, 0xAA])
UV_PER_LSB = 19.0729  # 19bit


def read_int24(buf, off):
    v = (buf[off] << 16) | (buf[off + 1] << 8) | buf[off + 2]
    return v - 0x1000000 if v & 0x800000 else v


def find_frames(buf):
    """Yield (frame, remainder) for every complete valid frame in buf."""
    out = []
    pos = 0
    while len(buf) - pos >= FRAME_LEN:
        # search for header + magic
        idx = buf.find(b'\x02\x01\x25\x41\x42\x43\x44', pos)
        if idx < 0:
            break
        if len(buf) - idx < FRAME_LEN:
            break
        f = buf[idx:idx + FRAME_LEN]
        if f[TAIL + 7:TAIL + 11] != MAGIC:
            pos = idx + 1
            continue
        crc = sum(f[:TAIL + 6]) & 0xFF
        if crc != f[TAIL + 6]:
            pos = idx + 1
            continue
        out.append(f)
        pos = idx + FRAME_LEN
    return out, buf[pos:]


def main():
    path = sys.argv[1]
    duration = float(sys.argv[2]) if len(sys.argv) > 2 else 60.0

    s = socket.create_connection((HOST, PORT), timeout=5)
    s.settimeout(0.5)
    # drain any pending data
    try:
        s.recv(65536)
    except socket.timeout:
        pass

    fh = open(path, 'w', encoding='utf-8')
    fh.write('sample_idx,frame_seq,ch1_lsb,ch2_lsb,ch3_lsb,ch1_mV,ch2_mV,ch3_mV,temp_C,humi_pct\n')
    s.sendall(CMD_START)

    buf = b''
    nframes = 0
    nsamples = 0
    t0 = time.time()
    last_report = t0
    mv = UV_PER_LSB / 1000.0
    while time.time() - t0 < duration:
        try:
            chunk = s.recv(65536)
            if chunk:
                buf += chunk
        except socket.timeout:
            pass
        frames, buf = find_frames(buf)
        for f in frames:
            seq = struct.unpack('>H', f[TAIL + 4:TAIL + 6])[0]
            temp_raw = struct.unpack('>h', f[TAIL:TAIL + 2])[0]
            humi_raw = struct.unpack('>H', f[TAIL + 2:TAIL + 4])[0]
            temp = f'{temp_raw / 100.0:.2f}' if temp_raw != 0x7FFF else ''
            humi = f'{humi_raw / 100.0:.2f}' if humi_raw != 0xFFFF else ''
            lines = []
            for i in range(PTS):
                c = [read_int24(f, HDR_LEN + ch * CH_BYTES + i * 3) for ch in range(3)]
                lines.append(
                    f'{nsamples},{seq},{c[0]},{c[1]},{c[2]},'
                    f'{c[0] * mv:.4f},{c[1] * mv:.4f},{c[2] * mv:.4f},{temp},{humi}\n'
                )
                nsamples += 1
            fh.write(''.join(lines))
            nframes += 1
        now = time.time()
        if now - last_report >= 5.0:
            print(f'  {now - t0:.0f}s  frames={nframes} samples={nsamples}', flush=True)
            last_report = now

    s.sendall(CMD_STOP)
    time.sleep(0.2)
    s.close()
    fh.close()
    print(f'DONE: {path}  frames={nframes} samples={nsamples} duration={time.time() - t0:.1f}s')


if __name__ == '__main__':
    main()
