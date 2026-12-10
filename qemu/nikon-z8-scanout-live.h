/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * Copyright (C) 2026 YCX81
 *
 * Opt-in zero-stop shared-memory frame publishers for Nikon Z8 QEMU 11.1.1.
 *
 * Off by default: when neither scanout-live nor toplcd-live is set, no file is
 * created or mapped and no guest or console behavior changes.
 *
 * Publishes:
 *   1) Main LCD DisplaySurface (BGRX8888) via -machine scanout-live=<path>
 *   2) Top shoulder LCD (144x168 monochrome expanded to BGRX8888) via
 *      -machine toplcd-live=<path>
 *
 * Both files begin with a 64-byte seqlock header (magic "Z8FB", version 2;
 * odd seq while updating, even seq when stable) so external viewers or tests
 * can read frames without QMP stop/screendump pauses.
 */
#ifndef NIKON_Z8_SCANOUT_LIVE_H
#define NIKON_Z8_SCANOUT_LIVE_H

#include <fcntl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#include <stdint.h>
#include <string.h>

#define NIKON_SCANOUT_LIVE_MAGIC        0x5A384642u /* "Z8FB" */
#define NIKON_SCANOUT_LIVE_VERSION      2u
#define NIKON_SCANOUT_LIVE_FMT_BGRX8888 1u
#define NIKON_SCANOUT_LIVE_MAX_PIXELS   (16u * 1024u * 1024u)
#define NIKON_SCANOUT_LIVE_HDR_SIZE     64u
#define NIKON_SCANOUT_LIVE_MAP_SIZE     (NIKON_SCANOUT_LIVE_HDR_SIZE + NIKON_SCANOUT_LIVE_MAX_PIXELS)

#define NIKON_SCANOUT_FLAG_VIDEO_ACTIVE (1u << 0)
#define NIKON_SCANOUT_FLAG_SCANOUT_ON   (1u << 1)
#define NIKON_SCANOUT_FLAG_TOPLCD_PANEL (1u << 4)

typedef struct NikonScanoutLiveHeader {
    uint32_t magic;
    uint32_t version;
    uint32_t seq;           /* even = stable, odd = writer updating */
    uint32_t width;
    uint32_t height;
    uint32_t stride;        /* bytes per row (width * 4) */
    uint32_t format;        /* 1 = BGRX8888 (pixman x8r8g8b8 little-endian) */
    uint32_t flags;         /* NIKON_SCANOUT_FLAG_* */
    uint64_t scanout_frames;
    uint64_t video_frames;
    uint64_t virtual_ns;
    uint64_t reserved;
} NikonScanoutLiveHeader;

typedef struct NikonScanoutLive {
    char *path;
    int fd;
    bool fd_valid;
    uint8_t *map;
    size_t map_size;
    uint32_t seq;
    bool failed;
} NikonScanoutLive;

static void nikon_scanout_live_close(NikonScanoutLive *live)
{
    if (!live) {
        return;
    }
    if (live->map && live->map != MAP_FAILED) {
        munmap(live->map, live->map_size);
    }
    live->map = NULL;
    live->map_size = 0;
    if (live->fd_valid && live->fd >= 0) {
        close(live->fd);
    }
    live->fd = -1;
    live->fd_valid = false;
}

static bool nikon_scanout_live_ensure_mapped(NikonScanoutLive *live, size_t map_size)
{
    if (!live || !live->path || !live->path[0] || live->failed) {
        return false;
    }
    if (live->map && live->map != MAP_FAILED) {
        return true;
    }
    int fd = open(live->path, O_RDWR | O_CREAT | O_TRUNC | O_NOFOLLOW, 0644);
    if (fd < 0) {
        live->failed = true;
        return false;
    }
    struct stat st;
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) ||
        ftruncate(fd, (off_t)map_size) != 0) {
        close(fd);
        live->failed = true;
        return false;
    }
    void *ptr = mmap(NULL, map_size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (ptr == MAP_FAILED) {
        close(fd);
        live->failed = true;
        return false;
    }
    memset(ptr, 0, NIKON_SCANOUT_LIVE_HDR_SIZE);
    live->fd = fd;
    live->fd_valid = true;
    live->map = (uint8_t *)ptr;
    live->map_size = map_size;
    live->seq = 0;
    return true;
}

static void nikon_scanout_live_publish(NikonScanoutLive *live,
                                       DisplaySurface *surface,
                                       unsigned width,
                                       unsigned height,
                                       uint64_t scanout_frames,
                                       uint64_t video_frames,
                                       int64_t virtual_ns,
                                       bool has_video,
                                       bool active)
{
    if (!live || !live->path || !live->path[0] || !surface || !width || !height) {
        return;
    }
    uint64_t row_bytes64 = (uint64_t)width * 4u;
    uint64_t total_bytes64 = row_bytes64 * (uint64_t)height;
    if (total_bytes64 == 0 || total_bytes64 > NIKON_SCANOUT_LIVE_MAX_PIXELS) {
        return;
    }
    size_t row_bytes = (size_t)row_bytes64;
    size_t total_bytes = (size_t)total_bytes64;
    if (!nikon_scanout_live_ensure_mapped(live, NIKON_SCANOUT_LIVE_MAP_SIZE)) {
        return;
    }

    const uint8_t *src = (const uint8_t *)surface_data(surface);
    int src_stride = surface_stride(surface);
    if (!src || src_stride < (int)row_bytes) {
        return;
    }

    NikonScanoutLiveHeader *hdr = (NikonScanoutLiveHeader *)live->map;
    uint8_t *dst = live->map + NIKON_SCANOUT_LIVE_HDR_SIZE;

    uint32_t next_odd = live->seq + 1u;
    __atomic_store_n(&hdr->seq, next_odd, __ATOMIC_RELEASE);

    if ((size_t)src_stride == row_bytes) {
        memcpy(dst, src, total_bytes);
    } else {
        for (unsigned y = 0; y < height; y++) {
            memcpy(dst + (size_t)y * row_bytes,
                   src + (size_t)y * (size_t)src_stride,
                   row_bytes);
        }
    }

    uint32_t flags = (has_video ? NIKON_SCANOUT_FLAG_VIDEO_ACTIVE : 0u) |
                     (active ? NIKON_SCANOUT_FLAG_SCANOUT_ON : 0u);

    hdr->magic = NIKON_SCANOUT_LIVE_MAGIC;
    hdr->version = NIKON_SCANOUT_LIVE_VERSION;
    hdr->width = width;
    hdr->height = height;
    hdr->stride = (uint32_t)row_bytes;
    hdr->format = NIKON_SCANOUT_LIVE_FMT_BGRX8888;
    hdr->flags = flags;
    hdr->scanout_frames = scanout_frames;
    hdr->video_frames = video_frames;
    hdr->virtual_ns = (uint64_t)(virtual_ns > 0 ? virtual_ns : 0);
    hdr->reserved = 0;

    live->seq = next_odd + 1u;
    __atomic_store_n(&hdr->seq, live->seq, __ATOMIC_RELEASE);
}

/* Publish Z8 144x168 1-bit top-shoulder LCD memory as BGRX8888 into toplcd-live shm. */
#define NIKON_TOPLCD_LIVE_MAP_SIZE (NIKON_SCANOUT_LIVE_HDR_SIZE + 144u * 168u * 4u)

static void nikon_toplcd_live_publish(NikonScanoutLive *live,
                                      const uint8_t mem[168][18],
                                      bool disp_on,
                                      uint64_t packets,
                                      int64_t virtual_ns)
{
    if (!live || !live->path || !live->path[0]) {
        return;
    }
    if (!nikon_scanout_live_ensure_mapped(live, NIKON_TOPLCD_LIVE_MAP_SIZE)) {
        return;
    }
    const unsigned width = 144u;
    const unsigned height = 168u;
    const size_t row_bytes = width * 4u;

    NikonScanoutLiveHeader *hdr = (NikonScanoutLiveHeader *)live->map;
    uint32_t *dst = (uint32_t *)(live->map + NIKON_SCANOUT_LIVE_HDR_SIZE);

    uint32_t next_odd = live->seq + 1u;
    __atomic_store_n(&hdr->seq, next_odd, __ATOMIC_RELEASE);

    for (unsigned y = 0; y < height; y++) {
        for (unsigned x = 0; x < width; x++) {
            bool lit = disp_on && ((mem[y][x >> 3] & (0x80u >> (x & 7))) != 0);
            dst[y * width + x] = lit ? 0x00DCE6E0u : 0x00101414u;
        }
    }

    hdr->magic = NIKON_SCANOUT_LIVE_MAGIC;
    hdr->version = NIKON_SCANOUT_LIVE_VERSION;
    hdr->width = width;
    hdr->height = height;
    hdr->stride = (uint32_t)row_bytes;
    hdr->format = NIKON_SCANOUT_LIVE_FMT_BGRX8888;
    hdr->flags = NIKON_SCANOUT_FLAG_TOPLCD_PANEL |
                 (disp_on ? NIKON_SCANOUT_FLAG_SCANOUT_ON : 0u);
    hdr->scanout_frames = packets;
    hdr->video_frames = 0;
    hdr->virtual_ns = (uint64_t)(virtual_ns > 0 ? virtual_ns : 0);
    hdr->reserved = 0;

    live->seq = next_odd + 1u;
    __atomic_store_n(&hdr->seq, live->seq, __ATOMIC_RELEASE);
}

#endif /* NIKON_Z8_SCANOUT_LIVE_H */
