# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 YCX81
"""Firmware-free unit tests for pure-Python MBR/exFAT virtual card formatting."""
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import inspect_virtual_exfat
import pure_exfat


class PureExfatCardTests(unittest.TestCase):
    def test_64mib_mbr_exfat_layout_checksums_and_inspector(self):
        with tempfile.TemporaryDirectory(prefix='z8-pure-exfat-') as td:
            card = Path(td) / 'card64.raw'
            receipt = pure_exfat.create(card, size_mib=64, label='NIKONZ8')
            self.assertEqual(receipt['bytes'], 64 * 1024 * 1024)
            self.assertEqual(receipt['formatter'], 'pure-python')
            self.assertFalse(receipt['fsck_verified'])
            self.assertTrue(card.with_suffix('.initial.json').is_file())

            with card.open('rb') as f:
                mbr = f.read(512)
                self.assertEqual(mbr[510:512], b'\x55\xAA')
                self.assertEqual(mbr[450], 7)
                part_lba, part_sec = struct.unpack_from('<II', mbr, 454)
                self.assertEqual(part_lba, 2048)
                self.assertEqual(part_sec, (64 * 1024 * 1024 // 512) - 2048)

                f.seek(part_lba * 512)
                main_boot = f.read(12 * 512)
                backup_boot = f.read(12 * 512)
                self.assertEqual(main_boot, backup_boot)
                self.assertEqual(main_boot[3:11], b'EXFAT   ')
                self.assertEqual(main_boot[108], 9)
                self.assertEqual(main_boot[109], 8)
                expected_chk = pure_exfat._boot_checksum(main_boot[:11 * 512])
                self.assertEqual(main_boot[11 * 512:], struct.pack('<I', expected_chk) * 128)

                fat_off, fat_len, heap_off, clusters, root_cluster = struct.unpack_from('<IIIII', main_boot, 80)
                self.assertEqual((fat_off, root_cluster), (24, 4))
                self.assertLessEqual(fat_off + fat_len, heap_off)

                f.seek(part_lba * 512 + fat_off * 512)
                fat0_4 = struct.unpack('<5I', f.read(20))
                self.assertEqual(fat0_4, (0xFFFFFFF8, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF))

                # Cluster 2 = bitmap, cluster 3 = up-case table, cluster 4 = root dir
                heap_bytes = part_lba * 512 + heap_off * 512
                cluster_bytes = 512 << 8
                f.seek(heap_bytes)
                self.assertEqual(f.read(1)[0], 0b00000111)

                f.seek(heap_bytes + 2 * cluster_bytes)
                root_dir = f.read(96)
                self.assertEqual(root_dir[0], 0x83)
                self.assertEqual(root_dir[1], len('NIKONZ8'))
                self.assertEqual(root_dir[2 : 2 + len('NIKONZ8') * 2].decode('utf-16le'), 'NIKONZ8')
                self.assertEqual(root_dir[32], 0x81)
                self.assertEqual(root_dir[64], 0x82)
                up_chk = struct.unpack_from('<I', root_dir, 68)[0]
                up_cluster, up_len = struct.unpack_from('<IQ', root_dir, 84)
                self.assertEqual(up_cluster, 3)
                f.seek(heap_bytes + cluster_bytes)
                up_bytes = f.read(up_len)
                self.assertEqual(pure_exfat._table_checksum(up_bytes), up_chk)

            parsed = inspect_virtual_exfat.catalog(card)
            self.assertEqual(parsed['files'], [])

    def test_make_card_cli_pure_python_8gib_sparse_and_guards(self):
        with tempfile.TemporaryDirectory(prefix='z8-pure-cli-') as td:
            card = Path(td) / 'card8g.raw'
            proc = subprocess.run(
                [sys.executable, str(ROOT / 'tools/make_card.py'), '--pure-python', '--output', str(card)],
                capture_output=True, text=True, check=True,
            )
            data = json.loads(proc.stdout)
            self.assertEqual(data['bytes'], 8192 * 1024 * 1024)
            self.assertEqual(data['formatter'], 'pure-python')
            self.assertEqual(data['label'], 'Z8QEMU')
            self.assertEqual(inspect_virtual_exfat.catalog(card)['files'], [])

            # Existing file must never be silently overwritten
            with self.assertRaises(FileExistsError):
                pure_exfat.create(card, size_mib=64)

            # Symlinks, bad suffixes, invalid sizes/labels are rejected
            sym = Path(td) / 'link.raw'
            sym.symlink_to(card)
            with self.assertRaises(ValueError):
                pure_exfat.create(sym, size_mib=64)
            with self.assertRaises(ValueError):
                pure_exfat.create(Path(td) / 'bad.img', size_mib=64)
            for bad_size in (0, 8, True, 200000):
                with self.assertRaises(ValueError):
                    pure_exfat.create(Path(td) / 'sz.raw', size_mib=bad_size)
            for bad_label in ('', 'TOO_LONG_LBL', 'BAD/NAME', 'A\x00B'):
                with self.assertRaises(ValueError):
                    pure_exfat.create(Path(td) / 'lbl.raw', size_mib=64, label=bad_label)

            # --size-mib without --pure-python must be rejected by CLI
            bad_cli = subprocess.run(
                [sys.executable, str(ROOT / 'tools/make_card.py'), '--output', str(Path(td) / 'x.raw'), '--size-mib', '64'],
                capture_output=True, text=True,
            )
            self.assertNotEqual(bad_cli.returncode, 0)


if __name__ == '__main__':
    unittest.main()
