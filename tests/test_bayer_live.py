# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 YCX81
"""Firmware-free unit tests for nikon-z8-dynamic-bayer.h and tools/bayer_feed.py."""
import json
import os
from pathlib import Path
import shlex
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import bayer_feed


class DynamicBayerHeaderTests(unittest.TestCase):
    def test_c_header_seqlock_file_validation_and_json_escaping(self):
        with tempfile.TemporaryDirectory(prefix='z8-bayer-c-') as td:
            out = Path(td)
            src = out / 'test_bayer.c'
            exe = out / 'test_bayer'
            src.write_text(r'''
#include <assert.h>
#include <errno.h>
#include <inttypes.h>
#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <glib.h>

#define MiB (1024u * 1024u)
#ifndef MIN
#define MIN(a,b) ((a)<(b)?(a):(b))
#endif
#ifndef CLAMP
#define CLAMP(x,lo,hi) ((x)<(lo)?(lo):((x)>(hi)?(hi):(x)))
#endif
static uint16_t lduw_le_p(const void *p) {
    const uint8_t *b = (const uint8_t *)p;
    return (uint16_t)b[0] | ((uint16_t)b[1] << 8);
}
static uint32_t ldl_le_p(const void *p) {
    const uint8_t *b = (const uint8_t *)p;
    return (uint32_t)b[0] | ((uint32_t)b[1] << 8) | ((uint32_t)b[2] << 16) | ((uint32_t)b[3] << 24);
}
typedef struct Error { char msg[256]; } Error;
#define error_setg(errp, fmt, ...) do { if (errp) { *errp = g_new0(Error, 1); snprintf((*errp)->msg, sizeof((*errp)->msg), fmt, ##__VA_ARGS__); } } while (0)

#include "nikon-z8-raw-pixels.h"
#include "nikon-z8-dynamic-bayer.h"

int main(int argc, char **argv)
{
    assert(argc == 5);
    const char *shm_path = argv[1];
    const char *good_raw = argv[2];
    const char *bad_cfa_raw = argv[3];
    const char *sym_raw = argv[4];

    /* Zero-initialized struct must NOT close fd 0 (stdin). */
    NikonBayerLive b;
    memset(&b, 0, sizeof(b));
    nikon_bayer_live_close(&b);
    assert(fcntl(0, F_GETFD) != -1 || errno != EBADF);

    /* Shm refresh: valid frame loads cleanly and second call with same seq is a no-op. */
    NikonRawPixels *pixels = NULL;
    b.shm_path = g_strdup(shm_path);
    assert(nikon_bayer_live_refresh(&b, &pixels));
    assert(pixels && pixels->width == 8 && pixels->height == 6 && pixels->white == 4095);
    assert(b.shm_reloads == 1 && b.last_seq == 2 && b.last_frame_id == 7);
    assert(!nikon_bayer_live_refresh(&b, &pixels));

    /* Odd sequence (writer in progress) must be ignored. */
    NikonBayerLiveHeader *hdr = (NikonBayerLiveHeader *)b.map;
    uint32_t saved_seq = hdr->seq;
    /* Remap read-write separately via fd? Use separate writable fd for test mutations. */
    int wfd = open(shm_path, O_RDWR);
    assert(wfd >= 0);
    uint8_t *wmap = mmap(NULL, b.map_size, PROT_READ | PROT_WRITE, MAP_SHARED, wfd, 0);
    assert(wmap != MAP_FAILED);
    NikonBayerLiveHeader *whdr = (NikonBayerLiveHeader *)wmap;

    whdr->seq = 3;
    assert(!nikon_bayer_live_refresh(&b, &pixels));
    assert(b.shm_reloads == 1);

    /* Non-zero CFA pattern must be rejected. */
    whdr->pattern = 1;
    whdr->seq = 4;
    assert(!nikon_bayer_live_refresh(&b, &pixels));
    assert(b.shm_reloads == 1);

    /* Verify YUV conversion reflects dark vs bright samples across hot-swap. */
    uint8_t *yuv1 = nikon_raw_pixels_yuv(pixels, 4, 4, 4, true);
    assert(yuv1 && yuv1[0] > 0);
    uint8_t luma1 = yuv1[0];
    g_free(yuv1);

    /* Valid in-place update with same geometry updates samples without realloc. */
    whdr->pattern = 0;
    uint16_t *wsamp = (uint16_t *)(wmap + NIKON_BAYER_LIVE_HDR_SIZE);
    for (unsigned i = 0; i < 8 * 6; i++) { wsamp[i] = 4000; }
    whdr->frame_id = 8;
    whdr->seq = 6;
    NikonRawPixels *before_ptr = pixels;
    assert(nikon_bayer_live_refresh(&b, &pixels));
    assert(pixels == before_ptr && pixels->samples[0] == 4000 && b.shm_reloads == 2);
    uint8_t *yuv2 = nikon_raw_pixels_yuv(pixels, 4, 4, 4, true);
    assert(yuv2 && yuv2[0] > luma1);
    g_free(yuv2);
    (void)saved_seq;

    /* Valid NZ9RAW1 regular file replaces pixels with exact statistics-raw field offsets. */
    Error *err = NULL;
    assert(nikon_bayer_live_load_file(&b, good_raw, &pixels, &err));
    assert(!err && pixels->width == 4 && pixels->height == 4 && b.last_black == 64 && b.last_white == 4095);
    assert(b.file_reloads == 1 && pixels->samples[0] == 1234);

    /* Bad CFA file rejected without clobbering existing pixels. */
    assert(!nikon_bayer_live_load_file(&b, bad_cfa_raw, &pixels, &err));
    assert(err && pixels->samples[0] == 1234 && b.file_reloads == 1);
    g_free(err); err = NULL;

    /* Symlink rejected without clobbering existing pixels. */
    assert(!nikon_bayer_live_load_file(&b, sym_raw, &pixels, &err));
    assert(err && pixels->samples[0] == 1234 && b.file_reloads == 1);
    g_free(err); err = NULL;

    /* JSON state escapes quotes and backslashes cleanly. */
    g_free(b.last_source);
    b.last_source = g_strdup("a\"b\\c");
    g_autofree char *js = nikon_bayer_live_state_json(&b, pixels);
    assert(strstr(js, "\"last_source\":\"a\\\"b\\\\c\"") != NULL);

    munmap(wmap, b.map_size);
    close(wfd);
    nikon_raw_pixels_free(pixels);
    nikon_bayer_live_close(&b);
    g_free(b.shm_path);
    g_free(b.last_source);
    puts("BAYER_C_OK");
    return 0;
}
''', encoding='utf-8')
            glib_flags = shlex.split(subprocess.check_output(
                ['pkg-config', '--cflags', '--libs', 'glib-2.0'], text=True))
            cmd = [
                os.environ.get('CC', 'cc'), '-std=c11', '-Wall', '-Wextra', '-Werror',
                '-Wno-unused-function',
                '-fsanitize=address,undefined', '-fno-sanitize-recover=all',
                f'-I{ROOT / "qemu"}', str(src), '-o', str(exe), *glib_flags, '-lm',
            ]
            built = subprocess.run(cmd, capture_output=True, text=True)
            if built.returncode != 0:
                fallback = [x for x in cmd if not x.startswith('-fsanitize') and not x.startswith('-fno-sanitize')]
                subprocess.run(fallback, check=True)

            shm = out / 'live.shm'
            hdr = struct.pack('<IIIIIIIIQQQQ', bayer_feed.NZ8B_MAGIC, 1, 2, 8, 6, 0, 4095, 0, 7, 1000, 0, 0)
            shm.write_bytes(hdr + struct.pack('<H', 2000) * (8 * 6))

            good = out / 'good.raw'
            bayer_feed.write_nz9raw1(good, struct.pack('<H', 1234) * 16, 4, 4, black=64, white=4095, bits=12)

            bad_cfa = out / 'bad_cfa.raw'
            bad_cfa.write_bytes(b'NZ9RAW1\x00' + struct.pack('<6I', 4, 4, 12, 1, 64, 4095) + struct.pack('<H', 100) * 16)

            sym = out / 'sym.raw'
            sym.symlink_to(good)

            res = subprocess.run([str(exe), str(shm), str(good), str(bad_cfa), str(sym)],
                                 capture_output=True, text=True, check=True)
            self.assertIn('BAYER_C_OK', res.stdout)

    def test_bayer_feed_scenes_shm_and_nz9raw1_layout(self):
        with tempfile.TemporaryDirectory(prefix='z8-bayer-py-') as td:
            root = Path(td)
            shm_path = root / 'bayer.shm'
            raw_path = root / 'scene.raw'
            feed = bayer_feed.BayerFeedShm(shm_path)
            try:
                for scene in bayer_feed.SCENES:
                    fid = feed.publish_scene(scene, 64, 48)
                    self.assertGreaterEqual(fid, 1)
                hdr = shm_path.read_bytes()[:64]
                magic, ver, seq, w, h, black, white, pat = struct.unpack_from('<4sIIIIIII', hdr, 0)
                self.assertEqual((magic, ver, w, h, black, white, pat), (b'NZ8B', 1, 64, 48, 0, 4095, 0))
                self.assertEqual(seq % 2, 0)

                samples, rw, rh = bayer_feed.rgb_image_to_rggb_u16(
                    bayer_feed.generate_scene_image('colorchecker', 64, 48), 64, 48, black=128, white=4095
                )
                bayer_feed.write_nz9raw1(raw_path, samples, rw, rh, black=128, white=4095)
                magic_r, w_r, h_r, bits_r, cfa_r, black_r, white_r = struct.unpack('<8s6I', raw_path.read_bytes()[:32])
                self.assertEqual((magic_r, w_r, h_r, bits_r, cfa_r, black_r, white_r),
                                 (b'NZ9RAW1\x00', 64, 48, 12, 0, 128, 4095))
            finally:
                feed.close()

            subprocess.run([sys.executable, str(ROOT / 'tools/bayer_feed.py'), '--help'],
                           check=True, stdout=subprocess.DEVNULL)


if __name__ == '__main__':
    unittest.main()
