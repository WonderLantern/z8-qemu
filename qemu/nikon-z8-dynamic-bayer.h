/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * Copyright (C) 2026 YCX81
 *
 * Opt-in dynamic Bayer frame injection for Nikon Z8 QEMU 11.1.1.
 *
 * Off by default: when neither bayer-live nor bayer-live-file is used, the
 * existing static statistics-raw source and pipeline caches are untouched.
 *
 * Supports two explicit runtime input mechanisms:
 *   1) Shared-memory seqlock file (-machine bayer-live=<shm_path>):
 *      64-byte header (magic "NZ8B", version 1) + packed LE uint16 RGGB
 *      samples. Polled only on pipeline ticks via a single atomic load when
 *      unchanged.
 *   2) Runtime QMP file hot-swap (qom-set /machine bayer-live-file <path>):
 *      Atomically loads a regular 32-byte-header NZ9RAW1 file matching the
 *      exact statistics-raw layout (width, height, bits, cfa=0, black, white).
 */
#ifndef NIKON_Z8_DYNAMIC_BAYER_H
#define NIKON_Z8_DYNAMIC_BAYER_H

#include <fcntl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#include <stdint.h>
#include <string.h>

#define NIKON_BAYER_LIVE_MAGIC     0x42385A4Eu /* "NZ8B" */
#define NIKON_BAYER_LIVE_VERSION   1u
#define NIKON_BAYER_LIVE_HDR_SIZE  64u
#define NIKON_BAYER_LIVE_MAX_BYTES (16u * 1024u * 1024u)

typedef struct NikonBayerLiveHeader {
    uint32_t magic;
    uint32_t version;
    uint32_t seq;           /* even = stable, odd = writer updating */
    uint32_t width;
    uint32_t height;
    uint32_t black;
    uint32_t white;
    uint32_t pattern;       /* 0 = RGGB */
    uint64_t frame_id;
    uint64_t host_ns;
    uint64_t reserved[2];
} NikonBayerLiveHeader;

typedef struct NikonBayerLive {
    char *shm_path;
    int fd;
    bool fd_valid;
    uint8_t *map;
    size_t map_size;
    uint32_t last_seq;
    uint64_t shm_reloads;
    uint64_t file_reloads;
    uint64_t last_frame_id;
    unsigned last_width;
    unsigned last_height;
    unsigned last_black;
    unsigned last_white;
    char *last_source;
    bool failed;
} NikonBayerLive;

static void nikon_bayer_live_close(NikonBayerLive *b)
{
    if (!b) {
        return;
    }
    if (b->map && b->map != MAP_FAILED) {
        munmap(b->map, b->map_size);
    }
    b->map = NULL;
    b->map_size = 0;
    if (b->fd_valid && b->fd >= 0) {
        close(b->fd);
    }
    b->fd = -1;
    b->fd_valid = false;
}

static bool nikon_bayer_live_try_map(NikonBayerLive *b)
{
    if (!b || !b->shm_path || !b->shm_path[0]) {
        return false;
    }
    if (b->map && b->map != MAP_FAILED) {
        return true;
    }
    int fd = open(b->shm_path, O_RDONLY | O_NOFOLLOW);
    if (fd < 0) {
        return false;
    }
    struct stat st;
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) ||
        st.st_size < (off_t)NIKON_BAYER_LIVE_HDR_SIZE ||
        (size_t)st.st_size > NIKON_BAYER_LIVE_HDR_SIZE + NIKON_BAYER_LIVE_MAX_BYTES) {
        close(fd);
        return false;
    }
    void *ptr = mmap(NULL, (size_t)st.st_size, PROT_READ, MAP_SHARED, fd, 0);
    if (ptr == MAP_FAILED) {
        close(fd);
        return false;
    }
    b->fd = fd;
    b->fd_valid = true;
    b->map = (uint8_t *)ptr;
    b->map_size = (size_t)st.st_size;
    b->failed = false;
    return true;
}

/* Refresh *dst_pixels if shm_path holds a newer stable frame.
 * Fast path: single atomic load when unchanged. */
static bool nikon_bayer_live_refresh(NikonBayerLive *b, NikonRawPixels **dst_pixels)
{
    if (!b || !b->shm_path || !b->shm_path[0] || !dst_pixels) {
        return false;
    }
    if (!nikon_bayer_live_try_map(b)) {
        return false;
    }
    const NikonBayerLiveHeader *hdr = (const NikonBayerLiveHeader *)b->map;
    uint32_t seq1 = __atomic_load_n(&hdr->seq, __ATOMIC_ACQUIRE);
    if (seq1 == 0 || (seq1 & 1u) || seq1 == b->last_seq) {
        return false;
    }

    uint32_t magic = hdr->magic;
    uint32_t ver = hdr->version;
    uint32_t w = hdr->width;
    uint32_t h = hdr->height;
    uint32_t black = hdr->black;
    uint32_t white = hdr->white;
    uint32_t pattern = hdr->pattern;
    uint64_t frame_id = hdr->frame_id;
    uint64_t pixels = (uint64_t)w * (uint64_t)h;

    if (magic != NIKON_BAYER_LIVE_MAGIC || ver != NIKON_BAYER_LIVE_VERSION ||
        pattern != 0 || w < 2 || h < 2 || ((w | h) & 1u) ||
        w > NIKON_RAW_MAX_DIMENSION || h > NIKON_RAW_MAX_DIMENSION ||
        pixels > NIKON_RAW_MAX_SAMPLES || black >= white || white > 65535u) {
        return false;
    }
    size_t sample_bytes = (size_t)(pixels * 2u);
    if (sample_bytes > b->map_size - NIKON_BAYER_LIVE_HDR_SIZE) {
        return false;
    }

    g_autofree uint8_t *copy = g_malloc(sample_bytes);
    memcpy(copy, b->map + NIKON_BAYER_LIVE_HDR_SIZE, sample_bytes);

    __atomic_thread_fence(__ATOMIC_ACQUIRE);
    uint32_t seq2 = __atomic_load_n(&hdr->seq, __ATOMIC_ACQUIRE);
    if (seq2 != seq1) {
        return false; /* Writer updated mid-copy; retry next tick. */
    }

    /* Fast in-place update when geometry and tone curve match previous shm load. */
    NikonRawPixels *cur = *dst_pixels;
    if (cur && cur->width == w && cur->height == h &&
        cur->white == white && b->shm_reloads > 0 &&
        b->last_black == black && b->last_white == white) {
        for (size_t i = 0; i < (size_t)pixels; i++) {
            cur->samples[i] = lduw_le_p(copy + i * 2u);
        }
    } else {
        NikonRawPixels *fresh = nikon_raw_pixels_new(copy, w, h, black, white);
        if (!fresh) {
            return false;
        }
        nikon_raw_pixels_free(cur);
        *dst_pixels = fresh;
    }

    b->last_seq = seq1;
    b->shm_reloads++;
    b->last_frame_id = frame_id;
    b->last_width = w;
    b->last_height = h;
    b->last_black = black;
    b->last_white = white;
    g_free(b->last_source);
    b->last_source = g_strdup(b->shm_path);
    return true;
}

/* Load a standard NZ9RAW1 regular file atomically into *dst_pixels.
 * Header matches statistics_load(): "NZ9RAW1\0", width, height, bits, cfa, black, white. */
static bool nikon_bayer_live_load_file(NikonBayerLive *b, const char *path,
                                       NikonRawPixels **dst_pixels, Error **errp)
{
    if (!b || !dst_pixels || !path || !path[0]) {
        error_setg(errp, "bayer-live-file requires a non-empty path");
        return false;
    }
    int fd = open(path, O_RDONLY | O_NOFOLLOW);
    if (fd < 0) {
        error_setg(errp, "bayer-live-file open failed");
        return false;
    }
    struct stat st;
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode)) {
        close(fd);
        error_setg(errp, "bayer-live-file requires a regular non-symlink file");
        return false;
    }
    uint64_t max_file = 32u + NIKON_RAW_MAX_SAMPLES * 2u;
    if (st.st_size < 32 || (uint64_t)st.st_size > max_file) {
        close(fd);
        error_setg(errp, "bayer-live-file size out of bounds");
        return false;
    }
    size_t raw_len = (size_t)st.st_size;
    g_autofree uint8_t *raw = g_malloc(raw_len);
    size_t got = 0;
    while (got < raw_len) {
        ssize_t n = read(fd, raw + got, raw_len - got);
        if (n <= 0) {
            close(fd);
            error_setg(errp, "bayer-live-file short read");
            return false;
        }
        got += (size_t)n;
    }
    close(fd);

    if (memcmp(raw, "NZ9RAW1\0", 8) != 0) {
        error_setg(errp, "bayer-live-file must start with NZ9RAW1 header");
        return false;
    }
    unsigned w = ldl_le_p(raw + 8);
    unsigned h = ldl_le_p(raw + 12);
    unsigned bits = ldl_le_p(raw + 16);
    unsigned cfa = ldl_le_p(raw + 20);
    unsigned black = ldl_le_p(raw + 24);
    unsigned white = ldl_le_p(raw + 28);
    uint64_t pixels = (uint64_t)w * (uint64_t)h;
    if (w < 2 || h < 2 || ((w | h) & 1u) ||
        w > NIKON_RAW_MAX_DIMENSION || h > NIKON_RAW_MAX_DIMENSION ||
        !bits || bits > 16 || cfa != 0 || black >= white ||
        white >= (1u << bits) || pixels > NIKON_RAW_MAX_SAMPLES ||
        raw_len != 32u + pixels * 2u) {
        error_setg(errp, "bayer-live-file rejected invalid geometry, CFA, range or length");
        return false;
    }
    uint32_t limit = 1u << bits;
    for (uint64_t i = 0; i < pixels; i++) {
        if (lduw_le_p(raw + 32u + i * 2u) >= limit) {
            error_setg(errp, "bayer-live-file sample exceeds declared bit depth");
            return false;
        }
    }
    NikonRawPixels *fresh = nikon_raw_pixels_new(raw + 32u, w, h, black, white);
    if (!fresh) {
        error_setg(errp, "bayer-live-file pixel allocation rejected");
        return false;
    }
    nikon_raw_pixels_free(*dst_pixels);
    *dst_pixels = fresh;
    b->file_reloads++;
    b->last_width = w;
    b->last_height = h;
    b->last_black = black;
    b->last_white = white;
    g_free(b->last_source);
    b->last_source = g_strdup(path);
    return true;
}

static void nikon_bayer_append_json_str(GString *out, const char *s)
{
    g_string_append_c(out, '"');
    if (s) {
        for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
            if (*p == '"' || *p == '\\') {
                g_string_append_c(out, '\\');
                g_string_append_c(out, (char)*p);
            } else if (*p < 0x20) {
                g_string_append_printf(out, "\\u%04x", *p);
            } else {
                g_string_append_c(out, (char)*p);
            }
        }
    }
    g_string_append_c(out, '"');
}

static char *nikon_bayer_live_state_json(const NikonBayerLive *b, const NikonRawPixels *cur)
{
    unsigned w = cur ? cur->width : b->last_width;
    unsigned h = cur ? cur->height : b->last_height;
    GString *j = g_string_new("{\"shm_path\":");
    nikon_bayer_append_json_str(j, b->shm_path);
    g_string_append_printf(
        j,
        ",\"mapped\":%s,\"seq\":%u,\"shm_reloads\":%" PRIu64
        ",\"file_reloads\":%" PRIu64 ",\"frame_id\":%" PRIu64
        ",\"width\":%u,\"height\":%u,\"black\":%u,\"white\":%u,\"last_source\":",
        (b->map && b->map != MAP_FAILED) ? "true" : "false",
        b->last_seq, b->shm_reloads, b->file_reloads, b->last_frame_id,
        w, h, b->last_black, cur ? cur->white : b->last_white);
    nikon_bayer_append_json_str(j, b->last_source);
    g_string_append_c(j, '}');
    return g_string_free(j, false);
}

#endif /* NIKON_Z8_DYNAMIC_BAYER_H */
