#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 YCX81
"""Check Wave5 full-range YUVJ420P decode and opt-in 16-aligned height reporting.

Generates synthetic lossless streams with installed FFmpeg only; no camera
firmware or saved media are loaded.
"""
import argparse
import hashlib
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qemu_control import QMP, stop_child, wait_for_sockets


def make_stream(out: Path, codec: str, width: int, height: int, full_range: bool):
    frames = [
        bytes([20 + n * 80]) * (width * height)
        + bytes([80 + n * 20]) * (width * height // 4)
        + bytes([180 - n * 20]) * (width * height // 4)
        for n in range(2)
    ]
    media = out / f'synthetic-{codec}-{width}x{height}-{"full" if full_range else "tv"}.bin'
    cmd = [
        'ffmpeg', '-v', 'error', '-f', 'rawvideo',
        '-pixel_format', 'yuvj420p' if full_range else 'yuv420p',
        '-video_size', f'{width}x{height}', '-framerate', '30', '-i', 'pipe:0', '-an',
    ]
    if codec == 'hevc':
        cmd += [
            '-c:v', 'libx265',
            '-x265-params', 'lossless=1:aud=1:keyint=15:bframes=0:rc-lookahead=0:log-level=error',
            '-f', 'hevc', str(media),
        ]
    else:
        params = 'qp=0:aud=1:keyint=15:bframes=0:rc-lookahead=0:log-level=none'
        if full_range:
            params += ':fullrange=on'
        cmd += ['-c:v', 'libx264', '-x264-params', params, '-f', 'h264', str(media)]
    subprocess.run(cmd, input=b''.join(frames), check=True)
    return media.read_bytes(), frames


def run_decode_case(qemu: Path, out: Path, label: str, *, mode: int, width: int, height: int,
                    stream_bytes: bytes, source_frames: list[bytes], align: bool, checks: list):
    bios = out / f'synthetic-{label}.bin'
    bios.write_bytes(bytes.fromhex('00000014'))
    stride = (width + 31) & ~31

    def check(name, passed):
        checks.append(dict(name=f'{label}: {name}', passed=bool(passed)))
        if not passed:
            raise AssertionError(f'{label}: {name}')

    props = (
        'nikon-z8-lab,bootstrap-fixtures=on,bus-window-fixture=on,'
        'wave5-vpu-model=on,wave5-host-codec-diagnostic=on,'
        'wave5-host-decoder-diagnostic=on'
    )
    if align:
        props += ',wave5-coded-height-align=on'

    proc = qmp = stream = sock = None
    try:
        with tempfile.TemporaryDirectory(prefix='w5compat-') as td:
            endpoint = Path(td) / 'qmp'
            qt = Path(td) / 'qt'
            args = [
                str(qemu.resolve()), '-M', props,
                '-cpu', 'cortex-a53', '-smp', '4', '-m', '512M',
                '-kernel', str(bios), '-accel', 'qtest',
                '-display', 'none', '-serial', 'none', '-monitor', 'none',
                '-qmp', f'unix:{endpoint},server=on,wait=off',
                '-qtest', f'unix:{qt},server=on,wait=off',
            ]
            with (out / f'qemu-{label}.log').open('wb') as log:
                proc = subprocess.Popen(args, stdout=log, stderr=log)
            wait_for_sockets(proc, endpoint, qt)
            qmp = QMP(endpoint)
            sock = socket.socket(socket.AF_UNIX)
            sock.connect(str(qt))
            stream = sock.makefile('rwb', buffering=0)

            def cmd(x):
                stream.write((x + '\n').encode())
                while True:
                    r = stream.readline().decode().strip()
                    if r.startswith('IRQ '):
                        continue
                    if not r.startswith('OK'):
                        raise RuntimeError(r)
                    return r.split()[1:]

            def wr(a, v):
                cmd(f'writel {a:#x} {v:#x}')

            def rd(a):
                return int(cmd(f'readl {a:#x}')[0], 0)

            def data(a, b):
                cmd(f'write {a:#x} {len(b):#x} 0x{b.hex()}')

            def read(a, n):
                return bytes.fromhex(cmd(f'read {a:#x} {n:#x}')[0][2:])

            base = 0x16010000

            def w(off, value):
                wr(base + off, value)

            def command(op, core=False):
                before = json.loads(qmp.command('qom-get', path='/machine', property='wave5-vpu-state'))['commands']
                w(0x100, op)
                w(0x70, 1)
                w(0x6c if core else 0x38, 1)
                if op == 0x100:
                    cmd('clock_step 1000000')
                after = json.loads(qmp.command('qom-get', path='/machine', property='wave5-vpu-state'))
                check(f'op {op:#x} accepted', after['commands'] == before + 1 and after['rejects'] == 0 and rd(base + 0x108) == 1)

            # Immutability after realization
            rejected = False
            try:
                qmp.command('qom-set', path='/machine', property='wave5-coded-height-align', value=not align)
            except RuntimeError:
                rejected = True
            check('wave5-coded-height-align immutable after realization', rejected)
            check('wave5-coded-height-align readback matches config',
                  qmp.command('qom-get', path='/machine', property='wave5-coded-height-align') is align)

            data(0xa00010000, b'\x5a' * 4096)
            for off, v in [(0x110, 0x40010000), (0x114, 4096), (0x11c, 0x40020000), (0x120, 4096)]:
                w(off, v)
            command(1, True)
            for off, v in [(0x110, mode << 16), (0x114, 0x40030000), (0x118, 0x10000),
                           (0x11c, 0x40040000), (0x120, 0x405f800), (0x124, 0)]:
                w(off, v)
            w(0x13c, 3)
            command(8)
            w(0x34, 8)
            data(0xa00040000, stream_bytes)
            w(0x110, mode << 16)
            w(0x118, 0x40040000)
            w(0x11c, 0x40040000 + len(stream_bytes))
            w(0x120, 0)
            w(0x104, 0)
            command(0x40)
            w(0x34, 64)
            w(0x110, mode << 16)
            w(0x104, 2)
            command(0x4000)
            expected_h = ((height + 15) & ~15) if align else height
            check('reported dimensions match alignment policy', rd(base + 0x14c) == ((width << 16) | expected_h))

            # Register compressed + linear framebuffers and decode frame 0
            w(0x110, mode << 16)
            w(0x118, (1 << 16) | stride)
            w(0x120, 2)
            for slot in range(3):
                w(0x134 + slot * 16, 0x46000000 + slot * 0x10000)
                w(0x138 + slot * 16, 0x46008000 + slot * 0x10000)
            command(0x80)

            all_planes = []
            for slot in range(4):
                phys = 0xa08000000 + slot * 0x1000000
                planes = [
                    (phys, stride, height, width),
                    (phys + 0x900000, stride // 2, height // 2, width // 2),
                    (phys + 0xc00000, stride // 2, height // 2, width // 2),
                ]
                all_planes.append(planes)
                for address, pitch, rows, _active in planes:
                    data(address - 16, b'Z' * 16)
                    data(address + pitch * rows, b'Y' * 16)
            w(0x110, mode << 16)
            w(0x118, (1 << 28) | (1 << 23) | stride)
            w(0x120, 3)
            for slot, planes in enumerate(all_planes):
                for plane, (phys, _pitch, _rows, _active) in enumerate(planes):
                    w(0x134 + slot * 16 + plane * 4, 0x40000000 + phys - 0xa00000000)
            command(0x80)

            w(0x110, mode << 16)
            w(0x118, 0x40040000)
            w(0x11c, 0x40040000 + len(stream_bytes))
            w(0x120, 3)
            w(0x104, 0)
            command(0x100)
            w(0x34, 256)
            w(0x110, mode << 16)
            w(0x104, 2)
            command(0x4000)
            check('decoded picture reported dimensions match alignment policy',
                  rd(base + 0x14c) == ((width << 16) | expected_h))
            slot = rd(base + 0x174)
            check('valid display slot', slot < 4)
            actual = bytearray()
            for phys, pitch, rows, active in all_planes[slot]:
                body = read(phys, pitch * rows)
                actual += b''.join(body[y * pitch : y * pitch + active] for y in range(rows))
                check('destination canaries intact',
                      read(phys - 16, 16) == b'Z' * 16 and read(phys + pitch * rows, 16) == b'Y' * 16)
            check('decoded frame pixels match source CRC', zlib.crc32(actual) == zlib.crc32(source_frames[0]))
    finally:
        if qmp:
            qmp.close()
        if stream:
            stream.close()
        if sock:
            sock.close()
        if proc:
            stop_child(proc, None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    checks = []

    # 1. Dependency check: wave5-coded-height-align=on without decoder fails fast
    bios = out / 'dep.bin'
    bios.write_bytes(bytes.fromhex('00000014'))
    dep = subprocess.run(
        [
            str(args.qemu.resolve()),
            '-M', 'nikon-z8-lab,bootstrap-fixtures=on,bus-window-fixture=on,wave5-vpu-model=on,wave5-coded-height-align=on',
            '-cpu', 'cortex-a53', '-smp', '4', '-m', '512M',
            '-kernel', str(bios), '-accel', 'qtest', '-display', 'none', '-serial', 'none', '-monitor', 'none',
        ],
        capture_output=True, text=True, timeout=15,
    )
    ok = dep.returncode != 0 and 'wave5-coded-height-align requires wave5-host-decoder-diagnostic' in dep.stderr
    checks.append(dict(name='dependency rejected without decoder', passed=ok))
    if not ok:
        raise AssertionError(f'Expected startup rejection, got rc={dep.returncode}: {dep.stderr}')

    # 2. Non-16-aligned HEVC (128x108): default reports 108, aligned reports 112
    hevc_bytes, hevc_frames = make_stream(out, 'hevc', 128, 108, full_range=False)
    run_decode_case(args.qemu, out, 'hevc-default-108', mode=0, width=128, height=108,
                    stream_bytes=hevc_bytes, source_frames=hevc_frames, align=False, checks=checks)
    run_decode_case(args.qemu, out, 'hevc-aligned-112', mode=0, width=128, height=108,
                    stream_bytes=hevc_bytes, source_frames=hevc_frames, align=True, checks=checks)

    # 3. Full-range H.264 (yuvj420p, 128x108) with coded-height alignment enabled
    h264_bytes, h264_frames = make_stream(out, 'h264', 128, 108, full_range=True)
    run_decode_case(args.qemu, out, 'h264-yuvj420p-aligned', mode=2, width=128, height=108,
                    stream_bytes=h264_bytes, source_frames=h264_frames, align=True, checks=checks)

    (out / 'report.json').write_text(json.dumps(dict(
        original_firmware_loaded=False,
        qemu_sha256=hashlib.sha256(args.qemu.read_bytes()).hexdigest(),
        checks=checks,
    ), indent=2) + '\n')
    print(len(checks), 'checks passed')


if __name__ == '__main__':
    main()
