#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 YCX81
"""Check the opt-in eye proximity sensor I2C peer (ch3/0x38) and GPIO44 input.

Firmware-free QTest/QMP regression: verifies default-off isolation, startup
dependency rejection, immutability, strict I2C write-shape whitelisting,
GPIO44 readback at 0x0d15100c bit 13, edge/polarity matching, and bank 1
W1C acknowledgement. No camera firmware is loaded.
"""
import argparse
import hashlib
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qemu_control import QMP, stop_child, wait_for_sockets

I2C3 = 0x0e005c00
GPIO_BANK1 = 0x0c86f000
SYSCON_GPIO44 = 0x0d15100c


def run_session(qemu: Path, out: Path, label: str, props: str, fn, checks: list):
    bios = out / f'synthetic-{label}.bin'
    bios.write_bytes(bytes.fromhex('00000014'))
    proc = qmp = stream = sock = None
    log_path = out / f'qemu-{label}.log'
    try:
        with tempfile.TemporaryDirectory(prefix='eye-') as td:
            endpoint = Path(td) / 'qmp'
            qt = Path(td) / 'qt'
            args = [
                str(qemu.resolve()), '-M', props,
                '-cpu', 'cortex-a53', '-smp', '4', '-m', '512M',
                '-kernel', str(bios), '-accel', 'qtest', '-S',
                '-display', 'none', '-serial', 'none', '-monitor', 'none',
                '-qmp', f'unix:{endpoint},server=on,wait=off',
                '-qtest', f'unix:{qt},server=on,wait=off',
            ]
            with log_path.open('wb') as log:
                proc = subprocess.Popen(args, stdout=log, stderr=log)
            wait_for_sockets(proc, endpoint, qt)
            qmp = QMP(endpoint)
            sock = socket.socket(socket.AF_UNIX)
            sock.settimeout(5)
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

            def check(name, passed):
                checks.append(dict(name=f'{label}: {name}', passed=bool(passed)))
                if not passed:
                    raise AssertionError(f'{label}: {name}')

            fn(qmp, rd, wr, check)
    finally:
        if qmp:
            qmp.close()
        if stream:
            stream.close()
        if sock:
            sock.close()
        if proc:
            stop_child(proc, None)
    return log_path.read_text(errors='replace')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    checks = []

    # 1. Dependency rejection: eye-peer-model=on without i2c-fixture=on fails fast
    bios = out / 'dep.bin'
    bios.write_bytes(bytes.fromhex('00000014'))
    dep = subprocess.run(
        [
            str(args.qemu.resolve()),
            '-M', 'nikon-z8-lab,bootstrap-fixtures=on,bus-window-fixture=on,eye-peer-model=on',
            '-cpu', 'cortex-a53', '-smp', '4', '-m', '512M',
            '-kernel', str(bios), '-accel', 'qtest', '-display', 'none', '-serial', 'none', '-monitor', 'none',
        ],
        capture_output=True, text=True, timeout=15,
    )
    ok = dep.returncode != 0 and 'eye-peer-model requires bootstrap-fixtures and i2c-fixture' in dep.stderr
    checks.append(dict(name='dependency rejected without i2c-fixture', passed=ok))
    if not ok:
        raise AssertionError(f'Expected startup rejection, got rc={dep.returncode}: {dep.stderr}')

    # 2. Default-off behavior: bit 13 untouched, I2C 0x38 NACKs, eye-gpio-input rejected
    def check_disabled(qmp, rd, wr, check):
        st = json.loads(qmp.command('qom-get', path='/machine', property='eye-gpio-state'))
        check('default state disabled', not st['enabled'] and not st['peer_model'] and st['level'] == 0)
        check('syscon 0x0d15100c bit13 clear by default', (rd(SYSCON_GPIO44) & 0x2000) == 0)
        rejected = False
        try:
            qmp.command('qom-set', path='/machine', property='eye-gpio-input', value='0')
        except RuntimeError:
            rejected = True
        check('eye-gpio-input rejected while disabled', rejected)
        # Write to I2C3 addr 0x38 without monitor flag -> NACK (ISR bit 2 = 0x4)
        wr(I2C3 + 0x00, 0x46)  # CLR_FIFO + 7-bit + master write + transfer enable
        wr(I2C3 + 0x0c, 0x40)
        wr(I2C3 + 0x0c, 0x01)
        wr(I2C3 + 0x08, 0x38)
        isr = rd(I2C3 + 0x10)
        check('I2C ch3 0x38 NACKs when eye-peer-model is off', (isr & 0x4) == 0x4 and (isr & 0x1) == 0)

    log_off = run_session(
        args.qemu, out, 'disabled',
        'nikon-z8-lab,bootstrap-fixtures=on,bus-window-fixture=on,i2c-fixture=on',
        check_disabled, checks,
    )
    checks.append(dict(name='disabled: zero Z8_UNKNOWN', passed='Z8_UNKNOWN' not in log_off))
    assert 'Z8_UNKNOWN' not in log_off

    # 3. Enabled behavior: I2C whitelist, GPIO44 readback, edge matching, W1C ack
    def check_enabled(qmp, rd, wr, check):
        st = json.loads(qmp.command('qom-get', path='/machine', property='eye-gpio-state'))
        check('enabled defaults to far (level=1)', st['enabled'] and st['peer_model'] and st['level'] == 1)
        check('syscon 0x0d15100c bit13 set initially', (rd(SYSCON_GPIO44) & 0x2000) == 0x2000)

        # Immutability after realization
        rejected = False
        try:
            qmp.command('qom-set', path='/machine', property='eye-peer-model', value=False)
        except RuntimeError:
            rejected = True
        check('eye-peer-model immutable after realization', rejected)

        # Malformed eye-gpio-input values rejected
        for bad in ('', '2', 'on', '01'):
            bad_rej = False
            try:
                qmp.command('qom-set', path='/machine', property='eye-gpio-input', value=bad)
            except RuntimeError:
                bad_rej = True
            check(f'reject invalid eye-gpio-input {bad!r}', bad_rej)

        # I2C ch3 0x38 monitor probe (bit5 monitor, 0 TX bytes) -> ISR bit 4 (0x10)
        wr(I2C3 + 0x10, 0x2ff)  # W1C ISR
        wr(I2C3 + 0x00, 0x66)   # CLR_FIFO + monitor(0x20) + 7-bit(0x4) + enable(0x2)
        wr(I2C3 + 0x08, 0x38)
        check('I2C 0x38 monitor probe sets SLV_RDY', (rd(I2C3 + 0x10) & 0x10) == 0x10)
        check('I2C 0x38 write-only reg 0x24 readable as 0', rd(I2C3 + 0x24) == 0)

        # All observed whitelisted write shapes succeed
        valid_writes = [
            [0x40, 0xaa],
            [0x41, 0x11],
            [0x41, 0x11, 0x22, 0x33],
            [0x43, 0x55],
            [0x4a, 1, 2, 3, 4, 5],
            [0x53, 0x0a, 0x0b],
        ]
        for payload in valid_writes:
            wr(I2C3 + 0x10, 0x2ff)
            wr(I2C3 + 0x00, 0x46)
            for b in payload:
                wr(I2C3 + 0x0c, b)
            wr(I2C3 + 0x08, 0x38)
            check(f'I2C 0x38 write {payload[0]:#x} len={len(payload)} sets COMP', (rd(I2C3 + 0x10) & 1) == 1)

        st_i2c = json.loads(qmp.command('qom-get', path='/machine', property='eye-gpio-state'))
        check('I2C monitor/write counters exact', st_i2c['peer_monitors'] == 1 and st_i2c['peer_writes'] == len(valid_writes))

        # GPIO44 falling-edge (1 -> 0) with polarity=0 (falling) and type=0x10 (edge-enabled)
        wr(GPIO_BANK1 + 0x00, ~0x10 & 0xffffffff)  # unmask bit 4
        wr(GPIO_BANK1 + 0x14, 0x00)                # polarity bit 4 = 0 (match transition to 0)
        wr(GPIO_BANK1 + 0x18, 0x10)                # type bit 4 = 1 (edge enabled)
        qmp.command('qom-set', path='/machine', property='eye-gpio-input', value='0')
        check('syscon 0x0d15100c bit13 clears on near (0)', (rd(SYSCON_GPIO44) & 0x2000) == 0)
        st_near = json.loads(qmp.command('qom-get', path='/machine', property='eye-gpio-state'))
        check('falling edge latches pending bit 4 and increments edges',
              st_near['level'] == 0 and st_near['edges'] == 1 and (st_near['pending'] & 0x10) == 0x10)

        # W1C ack clears pending and increments acks
        wr(GPIO_BANK1 + 0x10, 0x10)
        st_ack = json.loads(qmp.command('qom-get', path='/machine', property='eye-gpio-state'))
        check('W1C clears pending and increments acks',
              st_ack['acks'] == 1 and (st_ack['pending'] & 0x10) == 0)

        # Rising edge (0 -> 1) while polarity=0 must NOT latch pending or increment edges
        qmp.command('qom-set', path='/machine', property='eye-gpio-input', value='1')
        check('syscon 0x0d15100c bit13 sets on far (1)', (rd(SYSCON_GPIO44) & 0x2000) == 0x2000)
        st_far = json.loads(qmp.command('qom-get', path='/machine', property='eye-gpio-state'))
        check('non-matching edge polarity does not latch pending',
              st_far['level'] == 1 and st_far['edges'] == 1 and (st_far['pending'] & 0x10) == 0)

        # Duplicate value (1 -> 1) with rising polarity must NOT latch
        wr(GPIO_BANK1 + 0x14, 0x10)
        qmp.command('qom-set', path='/machine', property='eye-gpio-input', value='1')
        st_dup = json.loads(qmp.command('qom-get', path='/machine', property='eye-gpio-state'))
        check('repeated level does not fire spurious edge', st_dup['edges'] == 1)

    log_on = run_session(
        args.qemu, out, 'enabled',
        'nikon-z8-lab,bootstrap-fixtures=on,bus-window-fixture=on,i2c-fixture=on,eye-peer-model=on',
        check_enabled, checks,
    )
    checks.append(dict(name='enabled: zero Z8_UNKNOWN', passed='Z8_UNKNOWN' not in log_on))
    assert 'Z8_UNKNOWN' not in log_on

    # 4. Separate negative test: out-of-whitelist I2C 0x38 write triggers strict unknown access
    def check_reject_i2c(qmp, rd, wr, check):
        wr(I2C3 + 0x10, 0x2ff)
        wr(I2C3 + 0x00, 0x46)
        wr(I2C3 + 0x0c, 0x99)
        wr(I2C3 + 0x0c, 0x01)
        wr(I2C3 + 0x08, 0x38)
        st = json.loads(qmp.command('qom-get', path='/machine', property='eye-gpio-state'))
        check('unwhitelisted I2C 0x38 write not accepted', st['peer_writes'] == 0 and (rd(I2C3 + 0x10) & 1) == 0)

    log_rej = run_session(
        args.qemu, out, 'i2c-reject',
        'nikon-z8-lab,bootstrap-fixtures=on,bus-window-fixture=on,i2c-fixture=on,eye-peer-model=on',
        check_reject_i2c, checks,
    )
    checks.append(dict(name='i2c-reject: strict Z8_UNKNOWN logged', passed='Z8_UNKNOWN' in log_rej))
    assert 'Z8_UNKNOWN' in log_rej

    (out / 'report.json').write_text(json.dumps(dict(
        original_firmware_loaded=False,
        qemu_sha256=hashlib.sha256(args.qemu.read_bytes()).hexdigest(),
        checks=checks,
    ), indent=2) + '\n')
    print(len(checks), 'checks passed')


if __name__ == '__main__':
    main()
