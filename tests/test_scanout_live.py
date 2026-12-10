# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 YCX81
"""Firmware-free unit tests for qemu/nikon-z8-scanout-live.h."""
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ScanoutLiveHeaderTests(unittest.TestCase):
    def test_c_header_main_lcd_toplcd_and_safety_guards(self):
        with tempfile.TemporaryDirectory(prefix='z8-scanout-c-') as td:
            out = Path(td)
            src = out / 'test_scanout.c'
            exe = out / 'test_scanout'
            src.write_text(r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct DisplaySurface {
    uint8_t *data;
    int stride;
} DisplaySurface;

static void *surface_data(DisplaySurface *s) { return s->data; }
static int surface_stride(DisplaySurface *s) { return s->stride; }

#include "nikon-z8-scanout-live.h"

int main(int argc, char **argv)
{
    assert(argc == 4);
    const char *lcd_path = argv[1];
    const char *top_path = argv[2];
    const char *sym_path = argv[3];

    /* Zero-initialized struct must never close fd 0 (stdin). */
    NikonScanoutLive live;
    memset(&live, 0, sizeof(live));
    nikon_scanout_live_close(&live);
    assert(fcntl(0, F_GETFD) != -1 || errno != EBADF);

    /* Main LCD publish with padded source stride (width=4, height=2, src_stride=24). */
    uint8_t buf[2 * 24];
    memset(buf, 0xaa, sizeof(buf));
    uint32_t row0[4] = { 0x00112233u, 0x00445566u, 0x00778899u, 0x00aabbccu };
    uint32_t row1[4] = { 0x00ddeeffu, 0x00010203u, 0x00040506u, 0x00070809u };
    memcpy(buf, row0, sizeof(row0));
    memcpy(buf + 24, row1, sizeof(row1));
    DisplaySurface surf = { .data = buf, .stride = 24 };

    live.path = (char *)lcd_path;
    nikon_scanout_live_publish(&live, &surf, 4, 2, 11, 5, 123456789LL, true, true);
    assert(live.map && live.seq == 2);
    const NikonScanoutLiveHeader *hdr = (const NikonScanoutLiveHeader *)live.map;
    assert(hdr->magic == NIKON_SCANOUT_LIVE_MAGIC);
    assert(hdr->version == NIKON_SCANOUT_LIVE_VERSION);
    assert(hdr->seq == 2 && hdr->width == 4 && hdr->height == 2 && hdr->stride == 16);
    assert(hdr->format == NIKON_SCANOUT_LIVE_FMT_BGRX8888);
    assert(hdr->flags == (NIKON_SCANOUT_FLAG_VIDEO_ACTIVE | NIKON_SCANOUT_FLAG_SCANOUT_ON));
    assert(hdr->scanout_frames == 11 && hdr->video_frames == 5 && hdr->virtual_ns == 123456789ULL);
    const uint32_t *pix = (const uint32_t *)(live.map + NIKON_SCANOUT_LIVE_HDR_SIZE);
    assert(memcmp(pix, row0, sizeof(row0)) == 0);
    assert(memcmp(pix + 4, row1, sizeof(row1)) == 0);

    /* Oversized geometry is ignored cleanly without advancing seq. */
    nikon_scanout_live_publish(&live, &surf, 4096, 4096, 12, 5, 123456790LL, false, true);
    assert(live.seq == 2);
    nikon_scanout_live_close(&live);

    /* Symlink destination must be rejected via O_NOFOLLOW. */
    NikonScanoutLive sym;
    memset(&sym, 0, sizeof(sym));
    sym.path = (char *)sym_path;
    nikon_scanout_live_publish(&sym, &surf, 4, 2, 1, 0, 1, false, true);
    assert(sym.failed && !sym.map);
    nikon_scanout_live_close(&sym);

    /* Top-LCD 144x168 publish: disp=false blanks all pixels, disp=true renders bits. */
    uint8_t mem[168][18];
    memset(mem, 0xff, sizeof(mem));
    mem[0][0] = 0x7f;      /* pixel (0,0) dark, (1,0) lit */
    mem[167][17] = 0xfe;   /* pixel (143,167) dark */
    NikonScanoutLive top;
    memset(&top, 0, sizeof(top));
    top.path = (char *)top_path;

    nikon_toplcd_live_publish(&top, mem, false, 3, 999);
    assert(top.map && top.seq == 2);
    const NikonScanoutLiveHeader *thdr = (const NikonScanoutLiveHeader *)top.map;
    const uint32_t *tpix = (const uint32_t *)(top.map + NIKON_SCANOUT_LIVE_HDR_SIZE);
    assert(thdr->width == 144 && thdr->height == 168 && thdr->flags == NIKON_SCANOUT_FLAG_TOPLCD_PANEL);
    assert(tpix[0] == 0x00101414u && tpix[1] == 0x00101414u);

    nikon_toplcd_live_publish(&top, mem, true, 4, 1000);
    assert(top.seq == 4);
    assert(thdr->flags == (NIKON_SCANOUT_FLAG_TOPLCD_PANEL | NIKON_SCANOUT_FLAG_SCANOUT_ON));
    assert(thdr->scanout_frames == 4);
    assert(tpix[0] == 0x00101414u);
    assert(tpix[1] == 0x00DCE6E0u);
    assert(tpix[167 * 144 + 143] == 0x00101414u);
    assert(tpix[167 * 144 + 142] == 0x00DCE6E0u);
    nikon_scanout_live_close(&top);

    puts("SCANOUT_LIVE_C_OK");
    return 0;
}
''', encoding='utf-8')
            cmd = [
                os.environ.get('CC', 'cc'), '-std=c11', '-Wall', '-Wextra', '-Werror',
                '-fsanitize=address,undefined', '-fno-sanitize-recover=all',
                f'-I{ROOT / "qemu"}', str(src), '-o', str(exe),
            ]
            built = subprocess.run(cmd, capture_output=True, text=True)
            if built.returncode != 0:
                fallback = [x for x in cmd if not x.startswith('-fsanitize') and not x.startswith('-fno-sanitize')]
                subprocess.run(fallback, check=True)

            lcd_p = out / 'lcd.shm'
            top_p = out / 'top.shm'
            target_p = out / 'target.txt'
            target_p.write_text('keep', encoding='utf-8')
            sym_p = out / 'sym.shm'
            sym_p.symlink_to(target_p)

            res = subprocess.run([str(exe), str(lcd_p), str(top_p), str(sym_p)],
                                 capture_output=True, text=True, check=True)
            self.assertIn('SCANOUT_LIVE_C_OK', res.stdout)
            self.assertEqual(target_p.read_text(encoding='utf-8'), 'keep')
            hdr = struct.unpack('<IIIIIIIIQQQQ', top_p.read_bytes()[:64])
            self.assertEqual((hdr[0], hdr[1], hdr[2], hdr[3], hdr[4], hdr[5], hdr[6]),
                             (0x5A384642, 2, 4, 144, 168, 576, 1))


if __name__ == '__main__':
    unittest.main()
