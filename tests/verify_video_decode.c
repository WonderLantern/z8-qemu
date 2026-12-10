/* SPDX-License-Identifier: GPL-2.0-or-later
 * Generated lossless streams only; no camera firmware or saved media. */
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#include <glib.h>
#define MiB (1024u * 1024u)
typedef struct QEMUTimer QEMUTimer;
static void timer_del(QEMUTimer *timer) { (void)timer; }
static void timer_free(QEMUTimer *timer) { (void)timer; }
#include "../qemu/nikon-wave5-codec.h"
#include "../qemu/nikon-wave5-decode.h"

static void verify(unsigned mode)
{
    enum { W = 128, H = 128, FRAMES = 4 };
    unsigned crop[4] = {0};
    WlHevcCodec *enc = wl_video_open(mode, W, H, 8, 30, 1, true,
                                    crop, 15, 0, false);
    assert(enc);
    GByteArray *stream = g_byte_array_new();
    uint32_t lengths[4];
    assert(wl_hevc_headers(enc, stream, 0x3c, lengths));
    uint8_t pixels[W * H * 3 / 2];
    uint8_t *planes[3] = {pixels, pixels + W * H, pixels + W * H * 5 / 4};
    unsigned strides[3] = {W, W / 2, W / 2};
    for (unsigned n = 0; n < FRAMES; n++) {
        memset(planes[0], 40 + n * 31, W * H);
        memset(planes[1], 96 + n, W * H / 4);
        memset(planes[2], 160 - n, W * H / 4);
        unsigned nal;
        assert(wl_hevc_picture(enc, planes, strides, n, stream, &nal));
    }
    wl_hevc_close(enc);
    WlVideoDecode *dec = wl_video_dec_open(mode == 1 ? 0 : 2);
    assert(dec);
    unsigned offset = 0, frames = 0, attempts = 0;
    while (offset < stream->len || !g_queue_is_empty(&dec->frames)) {
        assert(++attempts < 128);
        if (g_queue_is_empty(&dec->frames)) {
            unsigned used;
            assert(wl_video_dec_feed(dec, stream->data + offset,
                                    stream->len - offset, &used));
            assert(used && used <= stream->len - offset);
            offset += used;
        }
        while (!g_queue_is_empty(&dec->frames)) {
            AVFrame *f = g_queue_pop_head(&dec->frames);
            assert(frames < FRAMES && f->width == W && f->height == H);
            for (unsigned p = 0; p < 3; p++) {
                unsigned rows = p ? H / 2 : H, cols = p ? W / 2 : W;
                uint8_t value = p == 0 ? 40 + frames * 31 :
                                p == 1 ? 96 + frames : 160 - frames;
                for (unsigned y = 0; y < rows; y++) {
                    for (unsigned x = 0; x < cols; x++) {
                        assert(f->data[p][(ptrdiff_t)y * f->linesize[p] + x] == value);
                    }
                }
            }
            frames++; av_frame_free(&f);
        }
    }
    assert(wl_video_dec_end(dec));
    while (!g_queue_is_empty(&dec->frames)) {
        AVFrame *f = g_queue_pop_head(&dec->frames);
        assert(frames == FRAMES - 1 && f->width == W && f->height == H);
        for (unsigned p = 0; p < 3; p++) {
            unsigned rows = p ? H / 2 : H, cols = p ? W / 2 : W;
            uint8_t value = p == 0 ? 40 + frames * 31 :
                            p == 1 ? 96 + frames : 160 - frames;
            for (unsigned y = 0; y < rows; y++) {
                for (unsigned x = 0; x < cols; x++) {
                    assert(f->data[p][(ptrdiff_t)y * f->linesize[p] + x] == value);
                }
            }
        }
        frames++; av_frame_free(&f);
    }
    assert(frames == FRAMES && dec->pictures == FRAMES && dec->drained);
    assert(wl_video_dec_end(dec) && g_queue_is_empty(&dec->frames));
    unsigned consumed = 99;
    assert(!wl_video_dec_feed(dec, stream->data, 0, &consumed) && consumed == 0);
    assert(!wl_video_dec_feed(dec, stream->data, 4 * MiB + 1, &consumed));
    wl_video_dec_close(dec); g_byte_array_unref(stream);
}
static void verify_h264_full_range(void)
{
    enum { W = 128, H = 108, FRAMES = 2 };
    x264_param_t p;
    assert(x264_param_default_preset(&p, "ultrafast", "zerolatency") == 0);
    p.i_csp = X264_CSP_I420;
    p.i_width = W; p.i_height = H; p.i_bitdepth = 8;
    p.i_fps_num = 30; p.i_fps_den = 1;
    p.i_threads = 1; p.i_bframe = 0; p.rc.i_lookahead = 0;
    p.b_repeat_headers = 0; p.b_annexb = 1; p.b_aud = 1;
    p.i_log_level = X264_LOG_NONE;
    p.rc.i_rc_method = X264_RC_CQP; p.rc.i_qp_constant = 0;
    p.vui.b_fullrange = 1;
    assert(x264_param_apply_profile(&p, "high444") == 0);
    x264_t *enc = x264_encoder_open(&p);
    assert(enc);
    GByteArray *stream = g_byte_array_new();
    x264_nal_t *nals = NULL; int count = 0;
    assert(x264_encoder_headers(enc, &nals, &count) >= 0 && count > 0);
    for (int i = 0; i < count; i++) {
        g_byte_array_append(stream, nals[i].p_payload, nals[i].i_payload);
    }
    uint8_t pixels[W * H * 3 / 2];
    for (unsigned n = 0; n < FRAMES; n++) {
        memset(pixels, 12 + n * 200, W * H);
        memset(pixels + W * H, 64 + n * 40, W * H / 4);
        memset(pixels + W * H * 5 / 4, 200 - n * 40, W * H / 4);
        x264_picture_t pic, out;
        x264_picture_init(&pic);
        pic.i_pts = n;
        pic.img.i_csp = X264_CSP_I420;
        pic.img.i_plane = 3;
        pic.img.i_stride[0] = W;
        pic.img.i_stride[1] = pic.img.i_stride[2] = W / 2;
        pic.img.plane[0] = pixels;
        pic.img.plane[1] = pixels + W * H;
        pic.img.plane[2] = pixels + W * H * 5 / 4;
        assert(x264_encoder_encode(enc, &nals, &count, &pic, &out) > 0);
        for (int i = 0; i < count; i++) {
            g_byte_array_append(stream, nals[i].p_payload, nals[i].i_payload);
        }
    }
    x264_encoder_close(enc);
    WlVideoDecode *dec = wl_video_dec_open(2);
    assert(dec);
    unsigned offset = 0, frames = 0, attempts = 0;
    while (offset < stream->len || !g_queue_is_empty(&dec->frames)) {
        assert(++attempts < 128);
        if (g_queue_is_empty(&dec->frames)) {
            unsigned used;
            assert(wl_video_dec_feed(dec, stream->data + offset,
                                     stream->len - offset, &used));
            assert(used && used <= stream->len - offset);
            offset += used;
        }
        while (!g_queue_is_empty(&dec->frames)) {
            AVFrame *f = g_queue_pop_head(&dec->frames);
            assert(frames < FRAMES && f->width == W && f->height == H);
            assert(f->format == AV_PIX_FMT_YUV420P || f->format == AV_PIX_FMT_YUVJ420P);
            for (unsigned p_i = 0; p_i < 3; p_i++) {
                unsigned rows = p_i ? H / 2 : H, cols = p_i ? W / 2 : W;
                uint8_t value = p_i == 0 ? 12 + frames * 200 :
                                p_i == 1 ? 64 + frames * 40 : 200 - frames * 40;
                for (unsigned y = 0; y < rows; y++) {
                    for (unsigned x = 0; x < cols; x++) {
                        assert(f->data[p_i][(ptrdiff_t)y * f->linesize[p_i] + x] == value);
                    }
                }
            }
            frames++; av_frame_free(&f);
        }
    }
    assert(wl_video_dec_end(dec));
    while (!g_queue_is_empty(&dec->frames)) {
        AVFrame *f = g_queue_pop_head(&dec->frames);
        assert(frames < FRAMES && f->width == W && f->height == H);
        assert(f->format == AV_PIX_FMT_YUV420P || f->format == AV_PIX_FMT_YUVJ420P);
        for (unsigned p_i = 0; p_i < 3; p_i++) {
            unsigned rows = p_i ? H / 2 : H, cols = p_i ? W / 2 : W;
            uint8_t value = p_i == 0 ? 12 + frames * 200 :
                            p_i == 1 ? 64 + frames * 40 : 200 - frames * 40;
            for (unsigned y = 0; y < rows; y++) {
                for (unsigned x = 0; x < cols; x++) {
                    assert(f->data[p_i][(ptrdiff_t)y * f->linesize[p_i] + x] == value);
                }
            }
        }
        frames++; av_frame_free(&f);
    }
    assert(frames == FRAMES && dec->pictures == FRAMES && dec->drained);
    wl_video_dec_close(dec); g_byte_array_unref(stream);
}

int main(void)
{
    assert(!wl_video_dec_open(1));
    verify(1); verify(3);
    verify_h264_full_range();
    return 0;
}
