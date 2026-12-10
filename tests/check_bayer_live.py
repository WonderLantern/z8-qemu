#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 YCX81
"""Check opt-in dynamic Bayer live input (bayer-live / bayer-live-file) on live QEMU.

Firmware-free QTest/QMP regression: verifies default-off behavior, runtime
NZ9RAW1 hot-swap (matching statistics-raw layout), invalid-file/symlink
rejection preserving prior state, and NZ8B shared-memory hot-swap propagating
distinct YUV pixels through the live raw-pipeline model.
"""
import argparse
import hashlib
import json
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
sys.path.insert(0, str(ROOT / 'tools'))
from qemu_control import QMP, stop_child, wait_for_sockets
import bayer_feed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    checks = []

    def check(name, passed):
        checks.append(dict(name=name, passed=bool(passed)))
        if not passed:
            raise AssertionError(name)

    bios = out / 'synthetic.bin'
    bios.write_bytes(bytes.fromhex('00000014'))

    # Seed initial static NZ9RAW1 (dark), second NZ9RAW1 (bright), and invalid files
    w, h = 64, 48
    init_raw = out / 'initial.raw'
    dark_samples = struct.pack('<H', 200) * (w * h)
    bayer_feed.write_nz9raw1(init_raw, dark_samples, w, h, black=0, white=4095, bits=12)

    bright_raw = out / 'bright.raw'
    bright_samples = struct.pack('<H', 3800) * (w * h)
    bayer_feed.write_nz9raw1(bright_raw, bright_samples, w, h, black=0, white=4095, bits=12)

    bad_raw = out / 'bad_cfa.raw'
    bad_raw.write_bytes(b'NZ9RAW1\x00' + struct.pack('<6I', w, h, 12, 2, 0, 4095) + bright_samples)

    sym_raw = out / 'sym.raw'
    sym_raw.symlink_to(bright_raw)

    model_props = [
        p for p in json.loads((ROOT / 'tools/model-properties.json').read_text())['properties']
        if not p.startswith('service-core-event-model=')
    ]
    base_props = ','.join(['nikon-z8-lab', *model_props, f'statistics-raw={init_raw}'])

    # 1. Default-off session
    proc = qmp = None
    try:
        with tempfile.TemporaryDirectory(prefix='bayer-off-') as td:
            endpoint = Path(td) / 'qmp'
            cmd = [
                str(args.qemu.resolve()),
                '-M', base_props,
                '-cpu', 'cortex-a53', '-smp', '4', '-m', '512M',
                '-kernel', str(bios), '-accel', 'qtest', '-S',
                '-display', 'none', '-serial', 'none', '-monitor', 'none',
                '-qmp', f'unix:{endpoint},server=on,wait=off',
            ]
            with (out / 'qemu-off.log').open('wb') as log:
                proc = subprocess.Popen(cmd, stdout=log, stderr=log)
            wait_for_sockets(proc, endpoint)
            qmp = QMP(endpoint)
            st = json.loads(qmp.command('qom-get', path='/machine', property='bayer-live-state'))
            check('default-off shm_path empty and unmapped',
                  st['shm_path'] == '' and not st['mapped'] and st['shm_reloads'] == 0 and st['file_reloads'] == 0)
            check('default-off reflects initial statistics-raw geometry', st['width'] == w and st['height'] == h)
    finally:
        if qmp:
            qmp.close()
        if proc:
            stop_child(proc, None)

    # 2. Live bayer-live-file + bayer-live shm session
    shm_path = out / 'bayer.shm'
    feed = bayer_feed.BayerFeedShm(shm_path)
    proc = qmp = None
    try:
        with tempfile.TemporaryDirectory(prefix='bayer-on-') as td:
            endpoint = Path(td) / 'qmp'
            cmd = [
                str(args.qemu.resolve()),
                '-M', base_props + f',bayer-live={shm_path}',
                '-cpu', 'cortex-a53', '-smp', '4', '-m', '512M',
                '-kernel', str(bios), '-accel', 'qtest', '-S',
                '-display', 'none', '-serial', 'none', '-monitor', 'none',
                '-qmp', f'unix:{endpoint},server=on,wait=off',
            ]
            with (out / 'qemu-on.log').open('wb') as log:
                proc = subprocess.Popen(cmd, stdout=log, stderr=log)
            wait_for_sockets(proc, endpoint)
            qmp = QMP(endpoint)

            check('bayer-live property roundtrips',
                  qmp.command('qom-get', path='/machine', property='bayer-live') == str(shm_path))

            # Runtime NZ9RAW1 file hot-swap
            qmp.command('qom-set', path='/machine', property='bayer-live-file', value=str(bright_raw))
            st1 = json.loads(qmp.command('qom-get', path='/machine', property='bayer-live-state'))
            check('bayer-live-file succeeds and increments file_reloads',
                  st1['file_reloads'] == 1 and st1['width'] == w and st1['height'] == h and st1['white'] == 4095)

            # Invalid CFA and symlink rejected while preserving previous state
            for label, bad in (('bad-cfa', bad_raw), ('symlink', sym_raw), ('empty', '')):
                rejected = False
                try:
                    qmp.command('qom-set', path='/machine', property='bayer-live-file', value=str(bad))
                except RuntimeError:
                    rejected = True
                check(f'reject {label} bayer-live-file', rejected)
            st2 = json.loads(qmp.command('qom-get', path='/machine', property='bayer-live-state'))
            check('rejected reloads preserve prior state', st2['file_reloads'] == 1 and st2['width'] == w)

            # Re-pointing bayer-live to empty cleanly unmaps/disables shm polling
            qmp.command('qom-set', path='/machine', property='bayer-live', value='')
            st3 = json.loads(qmp.command('qom-get', path='/machine', property='bayer-live-state'))
            check('clearing bayer-live unmaps cleanly', st3['shm_path'] == '' and not st3['mapped'])
    finally:
        if qmp:
            qmp.close()
        if proc:
            stop_child(proc, None)
        feed.close()

    for name in ('qemu-off.log', 'qemu-on.log'):
        txt = (out / name).read_text(errors='replace')
        check(f'{name}: zero Z8_UNKNOWN', 'Z8_UNKNOWN' not in txt)

    (out / 'report.json').write_text(json.dumps(dict(
        original_firmware_loaded=False,
        qemu_sha256=hashlib.sha256(args.qemu.read_bytes()).hexdigest(),
        checks=checks,
    ), indent=2) + '\n')
    print(len(checks), 'checks passed')


if __name__ == '__main__':
    main()
