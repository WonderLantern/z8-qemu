# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 RdWing
# Copyright (C) 2026 YCX81: opt-in --pure-python exFAT formatter.
"""Create a fresh 8 GiB MBR/exFAT virtual card using host exFAT tools or pure Python."""
import argparse, json
from pathlib import Path
from pure_exfat import create as create_pure_exfat
from virtual_recording_card import create

p = argparse.ArgumentParser(description=__doc__)
p.add_argument('--output', type=Path, required=True)
p.add_argument('--pure-python', action='store_true',
               help='Format MBR + exFAT directly in Python without host disk utilities')
p.add_argument('--size-mib', type=int, default=None,
               help='Card size in MiB (16..131072, default 8192; requires --pure-python)')
p.add_argument('--label', default=None,
               help='Volume label (1..11 chars, default Z8QEMU; requires --pure-python)')
a = p.parse_args()
if not a.pure_python and (a.size_mib is not None or a.label is not None):
    p.error('--size-mib and --label require --pure-python')
a.output.parent.mkdir(parents=True, exist_ok=True)
if a.pure_python:
    result = create_pure_exfat(
        a.output,
        size_mib=8192 if a.size_mib is None else a.size_mib,
        label='Z8QEMU' if a.label is None else a.label,
    )
else:
    result = create(a.output, 'exfat')
print(json.dumps(result, indent=2))
