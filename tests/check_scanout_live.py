#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 YCX81
"""Check opt-in scanout-live and toplcd-live shared-memory publishers on live QEMU.

Firmware-free regression: verifies default-off isolation, QOM property roundtrip,
and live Z8FB v2 top-panel publishing driven by the synthetic Cortex-M4 SPI2
panel program from tests/check_mcu_panel.py. No camera firmware is loaded.
"""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
from check_mcu_panel import M4
from check_mcu_reset import FIXTURES, elf_text
from qemu_control import QMP, stop_child, wait_for_sockets


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--clang', default='clang')
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    checks = []

    def check(name, passed):
        checks.append(dict(name=name, passed=bool(passed)))
        if not passed:
            raise AssertionError(name)

    def compile_asm(name, text, target, flags=()):
        source = out / (name + '.S')
        source.write_text(text)
        obj = out / (name + '.o')
        binary = out / (name + '.bin')
        subprocess.run([args.clang, '--target=' + target, '-c', str(source), '-o', str(obj), *flags],
                       check=True, capture_output=True)
        binary.write_bytes(elf_text(obj.read_bytes()))
        return binary

    a53 = compile_asm('a53', (FIXTURES / 'a53-reset-heartbeat.S').read_text(), 'aarch64-none-elf')
    mcu = compile_asm('mcu', M4, 'arm-none-eabi', ('-mcpu=cortex-m4', '-mthumb'))

    scanout_shm = out / 'scanout.shm'
    toplcd_shm = out / 'toplcd.shm'

    # 1. Default-off check: properties empty and no shm files created
    proc = qmp = None
    try:
        with tempfile.TemporaryDirectory(prefix='z8-live-off-') as td:
            endpoint = Path(td) / 'qmp'
            cmd = [
                str(args.qemu.resolve()),
                '-M', 'nikon-z8-lab,bootstrap-fixtures=on,bus-window-fixture=on',
                '-cpu', 'cortex-a53', '-smp', '4', '-m', '512M',
                '-kernel', str(a53), '-accel', 'qtest', '-S',
                '-display', 'none', '-serial', 'none', '-monitor', 'none',
                '-qmp', f'unix:{endpoint},server=on,wait=off',
            ]
            with (out / 'off.log').open('wb') as log:
                proc = subprocess.Popen(cmd, stdout=log, stderr=log)
            wait_for_sockets(proc, endpoint)
            qmp = QMP(endpoint)
            check('scanout-live defaults empty', qmp.command('qom-get', path='/machine', property='scanout-live') == '')
            check('toplcd-live defaults empty', qmp.command('qom-get', path='/machine', property='toplcd-live') == '')
            check('no shm files created when off', not scanout_shm.exists() and not toplcd_shm.exists())
    finally:
        if qmp:
            qmp.close()
        if proc:
            stop_child(proc, None)

    # 2. Live toplcd-live publishing driven by synthetic M4 SPI2 program
    proc = qmp = None
    try:
        with tempfile.TemporaryDirectory(prefix='z8-live-top-') as td:
            endpoint = Path(td) / 'qmp'
            cmd = [
                str(args.qemu.resolve()),
                '-M', (
                    f'nikon-z8-lab,mcu-image={mcu},bootstrap-fixtures=on,'
                    f'bus-window-fixture=on,serial-fixture=on,image-bank-model=on,'
                    f'scanout-live={scanout_shm},toplcd-live={toplcd_shm}'
                ),
                '-cpu', 'cortex-a53', '-smp', '4,maxcpus=5', '-kernel', str(a53),
                '-accel', 'tcg,thread=single', '-display', 'none', '-serial', 'none',
                '-monitor', 'none', '-nic', 'none', '-S', '-no-reboot',
                '-qmp', f'unix:{endpoint},server=on,wait=off',
            ]
            with (out / 'top.log').open('wb') as log:
                proc = subprocess.Popen(cmd, stdout=log, stderr=log)
            wait_for_sockets(proc, endpoint)
            qmp = QMP(endpoint)
            check('scanout-live QOM roundtrip',
                  qmp.command('qom-get', path='/machine', property='scanout-live') == str(scanout_shm))
            check('toplcd-live QOM roundtrip',
                  qmp.command('qom-get', path='/machine', property='toplcd-live') == str(toplcd_shm))
            qmp.command('cont')
            deadline = time.monotonic() + 5
            while True:
                time.sleep(0.01)
                qmp.command('stop')
                qmp.command('memsave', val=0x20001000, size=28,
                            filename=str(out / 'mcu-state.bin'), **{'cpu-index': 4})
                words = struct.unpack('<7I', (out / 'mcu-state.bin').read_bytes())
                if words[6] == 0x600d600d:
                    break
                if time.monotonic() > deadline:
                    raise TimeoutError('Synthetic M4 panel program did not finish')
                qmp.command('cont')

            check('toplcd-live file published', toplcd_shm.is_file())
            raw = toplcd_shm.read_bytes()
            check('toplcd-live expected mapped size', len(raw) == 64 + 144 * 168 * 4)
            magic, ver, seq, w, h, stride, fmt, flags, frames, vframes, vns, res = struct.unpack('<IIIIIIIIQQQQ', raw[:64])
            check('toplcd-live Z8FB v2 header valid',
                  (magic, ver, w, h, stride, fmt, vframes, res) == (0x5A384642, 2, 144, 168, 576, 1, 0, 0))
            check('toplcd-live even stable seq and flags', seq >= 2 and (seq & 1) == 0 and flags == ((1 << 4) | (1 << 1)))
            check('toplcd-live packet count matches M4 transfers', frames == 5)
            pix = raw[64:]
            px0 = struct.unpack_from('<I', pix, 0)[0]
            px1 = struct.unpack_from('<I', pix, 4)[0]
            px_last = struct.unpack_from('<I', pix, (167 * 144 + 143) * 4)[0]
            px_prev = struct.unpack_from('<I', pix, (167 * 144 + 142) * 4)[0]
            check('toplcd-live pixels match bit pattern (7f ff..ff fe)',
                  px0 == 0x00101414 and px1 == 0x00DCE6E0 and px_last == 0x00101414 and px_prev == 0x00DCE6E0)
            # Clearing properties via QOM succeeds cleanly
            qmp.command('qom-set', path='/machine', property='toplcd-live', value='')
            qmp.command('qom-set', path='/machine', property='scanout-live', value='')
            check('clearing live properties succeeds',
                  qmp.command('qom-get', path='/machine', property='toplcd-live') == ''
                  and qmp.command('qom-get', path='/machine', property='scanout-live') == '')
    finally:
        if qmp:
            qmp.close()
        if proc:
            stop_child(proc, None)

    for name in ('off.log', 'top.log'):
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
