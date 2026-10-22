#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gen_flags.py — 单独生成 factory_flash 用的 48B flags.bin，不烧 Flash

用法:
    python scripts/gen_flags.py [APP_BIN] [-o flags.bin]

默认 APP_BIN = <repo>/build/Debug/app_a.bin
输出 flags.bin = <repo>/flags.bin
"""
import argparse, binascii, struct, sys
from pathlib import Path
SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT  = SCRIPT_DIR.parent
SLOT_A_META_ADDR  = 0x080DFFD0
BOOT_REQUEST_ADDR = 0x080DFFF8
BOOT_SLOT_ADDR    = 0x080DFFFC
SLOT_META_MAGIC   = 0x49415053
IMG_VALID, COMMIT_DONE = 0x01, 0x03
ACTIVE_A          = 0x55AA0000
REQUEST_NORMAL    = 0xFFFFFFFF
FLAGS_SIZE        = 48

def build_flags(app_bytes):
    flags = bytearray(FLAGS_SIZE)
    for i in range(FLAGS_SIZE): flags[i] = 0xFF
    struct.pack_into("<IIII", flags, 0,
        SLOT_META_MAGIC, len(app_bytes),
        binascii.crc32(app_bytes) & 0xFFFFFFFF,
        (COMMIT_DONE << 8) | IMG_VALID)
    struct.pack_into("<I", flags, 40, REQUEST_NORMAL)
    struct.pack_into("<I", flags, 44, ACTIVE_A)
    return bytes(flags)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("app", nargs="?", default=str(REPO_ROOT/"build"/"Debug"/"app_a.bin"))
    ap.add_argument("-o", "--out", default=str(REPO_ROOT/"flags.bin"))
    args = ap.parse_args()
    app = Path(args.app).read_bytes()
    flags = build_flags(app)
    Path(args.out).write_bytes(flags)
    print(f"App     : {args.app} ({len(app)} B)")
    print(f"CRC32   : 0x{binascii.crc32(app)&0xFFFFFFFF:08X}")
    print(f"flags.bin: {args.out} ({len(flags)} B)")
    print(f"  -> 烧于 0x{SLOT_A_META_ADDR:08X} (含 Slot A meta + 0x{BOOT_SLOT_ADDR:08X} active 槽字)")
    print("  字节内容（hex）:", flags.hex())

if __name__ == "__main__":
    main()
