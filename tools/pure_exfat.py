# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 YCX81
"""Pure-Python MBR + exFAT virtual card image formatter.

Generates a fresh sparse MBR + exFAT .raw virtual card without requiring host
disk utilities (mkfs.exfat, newfs_exfat, or hdiutil). Layout and checksums
follow the public Microsoft exFAT specification (sections 3 and 7):
https://learn.microsoft.com/en-us/windows/win32/fileio/exfat-specification

No camera files, firmware, or vendor filesystem code are included.
"""
import hashlib
import json
from pathlib import Path
import struct
from inspect_virtual_exfat import catalog

SECTOR_SIZE = 512
SECTORS_PER_CLUSTER = 256  # 128 KiB clusters
CLUSTER_BYTES = SECTOR_SIZE * SECTORS_PER_CLUSTER
PARTITION_OFFSET_SECTORS = 2048  # 1 MiB
FAT_OFFSET_SECTORS = 24
MIN_SIZE_MIB = 16
MAX_SIZE_MIB = 131072  # 128 GiB (allocation bitmap fits in one 128 KiB cluster)
FORBIDDEN_LABEL_CHARS = set('"*/:<>?\\|')


def _boot_checksum(region_11_sectors: bytes | bytearray) -> int:
    if len(region_11_sectors) != 11 * SECTOR_SIZE:
        raise ValueError('Boot checksum requires exactly 11 sectors')
    checksum = 0
    for idx, value in enumerate(region_11_sectors):
        if idx in (106, 107, 112):
            continue
        checksum = (((checksum >> 1) | ((checksum & 1) << 31)) + value) & 0xFFFFFFFF
    return checksum


def _table_checksum(data: bytes) -> int:
    checksum = 0
    for value in data:
        checksum = (((checksum >> 1) | ((checksum & 1) << 31)) + value) & 0xFFFFFFFF
    return checksum


def _build_upcase_table() -> bytes:
    """Build a standard compressed BMP exFAT up-case table."""
    out = bytearray()
    cp = 0
    while cp <= 0xFFFF:
        if 0x61 <= cp <= 0x7A or 0xE0 <= cp <= 0xF6 or 0xF8 <= cp <= 0xFE:
            up = cp - 0x20
        else:
            u = chr(cp).upper()
            up = ord(u) if len(u) == 1 and ord(u) <= 0xFFFF else cp
        if up != cp:
            out += struct.pack('<H', up)
            cp += 1
            continue
        start = cp
        while cp <= 0xFFFF:
            if 0x61 <= cp <= 0x7A or 0xE0 <= cp <= 0xF6 or 0xF8 <= cp <= 0xFE:
                break
            u = chr(cp).upper()
            if len(u) == 1 and ord(u) <= 0xFFFF and ord(u) != cp:
                break
            cp += 1
        run = cp - start
        if run >= 4:
            rem = run
            while rem > 0:
                step = min(rem, 0xFFFF)
                if step >= 4:
                    out += struct.pack('<HH', 0xFFFF, step)
                else:
                    for k in range(step):
                        out += struct.pack('<H', start + (run - rem) + k)
                rem -= step
        else:
            for k in range(run):
                out += struct.pack('<H', start + k)
    return bytes(out)


def _validate_label(label: str) -> str:
    if not isinstance(label, str) or not (1 <= len(label) <= 11):
        raise ValueError('Volume label must be 1..11 characters')
    for ch in label:
        code = ord(ch)
        if code < 0x20 or code > 0xFFFF or ch in FORBIDDEN_LABEL_CHARS:
            raise ValueError('Volume label contains forbidden character')
    return label


def create(path: Path, *, size_mib: int = 8192, label: str = 'Z8QEMU') -> dict:
    """Create a fresh sparse MBR + exFAT .raw card image in pure Python."""
    raw_path = Path(path)
    if raw_path.is_symlink():
        raise ValueError('Refusing symlink output path')
    if raw_path.suffix != '.raw' or not raw_path.parent.is_dir():
        raise ValueError('Fresh regular .raw file in an existing directory required')
    if not isinstance(size_mib, int) or isinstance(size_mib, bool) or not (MIN_SIZE_MIB <= size_mib <= MAX_SIZE_MIB):
        raise ValueError(f'size_mib must be an integer in {MIN_SIZE_MIB}..{MAX_SIZE_MIB}')
    label = _validate_label(label)

    resolved = raw_path.resolve()
    size_bytes = size_mib * 1024 * 1024
    part_offset = PARTITION_OFFSET_SECTORS * SECTOR_SIZE
    total_sectors = size_bytes // SECTOR_SIZE
    part_sectors = total_sectors - PARTITION_OFFSET_SECTORS

    # Align cluster heap to 1 MiB (2048 sectors) while keeping FAT before heap.
    est_clusters = (part_sectors - 2048) // SECTORS_PER_CLUSTER
    fat_length_sec = ((((est_clusters + 2) * 4) + SECTOR_SIZE - 1) // SECTOR_SIZE + 7) // 8 * 8
    heap_offset_sec = max(2048, ((FAT_OFFSET_SECTORS + fat_length_sec + 2047) // 2048) * 2048)
    cluster_count = (part_sectors - heap_offset_sec) // SECTORS_PER_CLUSTER
    fat_length_sec = ((((cluster_count + 2) * 4) + SECTOR_SIZE - 1) // SECTOR_SIZE + 7) // 8 * 8
    if cluster_count < 8 or FAT_OFFSET_SECTORS + fat_length_sec > heap_offset_sec:
        raise ValueError('Inconsistent exFAT volume geometry')

    upcase = _build_upcase_table()
    upcase_checksum = _table_checksum(upcase)
    bitmap_bytes = (cluster_count + 7) // 8
    if bitmap_bytes > CLUSTER_BYTES or len(upcase) > CLUSTER_BYTES:
        raise ValueError('System tables exceed single-cluster layout bound')

    bitmap = bytearray(bitmap_bytes)
    bitmap[0] = 0b00000111  # clusters 2 (bitmap), 3 (upcase), 4 (root dir)

    boot = bytearray(11 * SECTOR_SIZE)
    boot[0:3] = b'\xEB\x76\x90'
    boot[3:11] = b'EXFAT   '
    struct.pack_into('<QQ', boot, 64, PARTITION_OFFSET_SECTORS, part_sectors)
    struct.pack_into(
        '<IIIIII',
        boot,
        80,
        FAT_OFFSET_SECTORS,
        fat_length_sec,
        heap_offset_sec,
        cluster_count,
        4,           # root directory first cluster
        0x5A38C311,  # deterministic volume serial
    )
    struct.pack_into('<HHBBBB', boot, 104, 0x0100, 0x0000, 9, 8, 1, 0x80)
    boot[112] = 0xFF  # PercentInUse unknown
    boot[510:512] = b'\x55\xAA'
    for sec in range(1, 9):
        boot[sec * SECTOR_SIZE + 510 : sec * SECTOR_SIZE + 512] = b'\x55\xAA'

    boot_chk = _boot_checksum(boot)
    boot_region = bytes(boot) + struct.pack('<I', boot_chk) * 128

    root = bytearray(CLUSTER_BYTES)
    e_lbl = bytearray(32)
    e_lbl[0] = 0x83
    e_lbl[1] = len(label)
    e_lbl[2 : 2 + len(label) * 2] = label.encode('utf-16le')
    root[0:32] = e_lbl

    e_bm = bytearray(32)
    e_bm[0] = 0x81
    struct.pack_into('<IQ', e_bm, 20, 2, bitmap_bytes)
    root[32:64] = e_bm

    e_up = bytearray(32)
    e_up[0] = 0x82
    struct.pack_into('<I', e_up, 4, upcase_checksum)
    struct.pack_into('<IQ', e_up, 20, 3, len(upcase))
    root[64:96] = e_up

    mbr = bytearray(SECTOR_SIZE)
    struct.pack_into(
        '<B3sB3sII',
        mbr,
        446,
        0,
        b'\x20\x21\x00',
        7,
        b'\xFE\xFF\xFF',
        PARTITION_OFFSET_SECTORS,
        part_sectors,
    )
    mbr[510:512] = b'\x55\xAA'

    def cluster_offset(cluster: int) -> int:
        return part_offset + heap_offset_sec * SECTOR_SIZE + (cluster - 2) * CLUSTER_BYTES

    with resolved.open('xb') as stream:
        stream.truncate(size_bytes)
        stream.seek(0)
        stream.write(mbr)
        stream.seek(part_offset)
        stream.write(boot_region)
        stream.write(boot_region)
        stream.seek(part_offset + FAT_OFFSET_SECTORS * SECTOR_SIZE)
        stream.write(struct.pack('<5I', 0xFFFFFFF8, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF))
        stream.seek(cluster_offset(2))
        stream.write(bitmap)
        stream.seek(cluster_offset(3))
        stream.write(upcase)
        stream.seek(cluster_offset(4))
        stream.write(root)

    # Self-check with the repository's read-only exFAT inspector.
    parsed = catalog(resolved)
    if parsed['files']:
        raise ValueError('Fresh formatted volume unexpectedly contains entries')

    result = dict(
        path=str(resolved),
        bytes=size_bytes,
        format='raw',
        filesystem='exfat',
        formatter='pure-python',
        label=label,
        initially_blank=False,
        camera_files_supplied=False,
        physical_card_identity_verified=False,
        fsck_verified=False,
        partition_offset=part_offset,
        partition_bytes=part_sectors * SECTOR_SIZE,
        cluster_bytes=CLUSTER_BYTES,
        cluster_count=cluster_count,
        mbr_sha256=hashlib.sha256(mbr).hexdigest(),
        sparse_zero_holes=True,
        allocated_bytes=resolved.stat().st_blocks * 512,
        source_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    )
    resolved.with_suffix('.initial.json').write_text(json.dumps(result, indent=2) + '\n')
    return result
