#define _POSIX_C_SOURCE 200809L
#include "mio_gpu_mttd.h"

#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* ---- 与 bunko/kiso/encoding/mttd/{format,v2}.mio 严格一致的常量 ---- */
#define MTTD_V2_HEADER_BYTES          352
#define MTTD_V2_RECORD_BYTES          80
#define MTTD_V2_CLASS_COUNT           5
#define MTTD_V2_GPU_CLASS             5
#define MTTD_V2_PRODUCER_HEADER_BYTES 64
#define MTTD_V2_CLASS_HEADER_BYTES    64
#define MTTD_V2_DEFAULT_BUDGET        16777216
#define MTTD_V2_MAX_BUDGET            67108864

#define MTTD_CHECKSUM_SEED       2166136261u
#define MTTD_CHECKSUM_MULTIPLIER 65599u
#define MTTD_COMPLETED_SEAL      1162760004u /* "DONE" LE */

#define MTTD_KIND_GPU_BASE 26 /* MIO_GPU_TRACE_KERNEL(1) + 26 = gpu_kernel(27) */

struct MioGpuMttdWriter {
    pthread_mutex_t mu;
    char *path;
    uint8_t *buf;
    int64_t total_bytes;
    int64_t class_offsets[MTTD_V2_CLASS_COUNT];
    int64_t class_caps[MTTD_V2_CLASS_COUNT];
    uint64_t producer_seq;
    uint64_t gpu_seq;
    uint64_t gpu_overwrites;
    int closed;
};

static uint32_t read_u32(const uint8_t *p) {
    return (uint32_t)p[0]
         | ((uint32_t)p[1] << 8)
         | ((uint32_t)p[2] << 16)
         | ((uint32_t)p[3] << 24);
}

static uint64_t read_u64(const uint8_t *p) {
    return (uint64_t)read_u32(p) | ((uint64_t)read_u32(p + 4) << 32);
}

static void put_u64(uint8_t *p, uint64_t v) {
    for (int i = 0; i < 8; i++) {
        p[i] = (uint8_t)(v & 0xffu);
        v >>= 8;
    }
}

static void put_text(uint8_t *p, size_t width, const char *s) {
    size_t n = strlen(s);
    if (n > width) n = width;
    memcpy(p, s, n);
}

/* 与 v2.mio v2_checksum 一致：bytes 112..127 按零参与递推 */
static uint32_t mttd_v2_header_checksum(const uint8_t *data) {
    uint32_t value = MTTD_CHECKSUM_SEED;
    for (int at = 0; at < MTTD_V2_HEADER_BYTES; at += 4) {
        uint32_t part = (at < 112 || at >= 128) ? read_u32(data + at) : 0u;
        value = value * MTTD_CHECKSUM_MULTIPLIER + part;
    }
    return value;
}

/* 与 format.mio checksum 一致 */
static uint32_t mttd_checksum(const uint8_t *data, size_t bytes) {
    uint32_t value = MTTD_CHECKSUM_SEED;
    for (size_t at = 0; at < bytes; at += 4) {
        value = value * MTTD_CHECKSUM_MULTIPLIER + read_u32(data + at);
    }
    return value;
}

static int is_pow2_pos(int64_t v) {
    return v >= 1 && (v & (v - 1)) == 0;
}

static const char *gpu_kind_name(uint64_t kind) {
    switch (kind) {
    case 27: return "GPU_KERNEL";
    case 28: return "GPU_COPY_H2D";
    case 29: return "GPU_COPY_D2H";
    case 30: return "GPU_COPY_D2D";
    case 31: return "GPU_COPY_PEER";
    case 32: return "GPU_EVENT_RECORD";
    case 33: return "GPU_EVENT_WAIT";
    case 34: return "GPU_CPU_SYNC";
    default: return "GPU_UNKNOWN";
    }
}

MioGpuMttdWriter *mio_gpu_mttd_create(
    const char *path,
    const char *os_name,
    const char *arch_name,
    const char *runtime_name,
    int64_t gpu_cap
) {
    if (!path || !os_name || !arch_name || !runtime_name) return NULL;
    if (gpu_cap == 0) gpu_cap = 4096;
    if (!is_pow2_pos(gpu_cap)) return NULL;

    int os_ok = (strcmp(os_name, "darwin") == 0 && strcmp(arch_name, "arm64") == 0)
             || (strcmp(os_name, "linux") == 0 && strcmp(arch_name, "amd64") == 0);
    if (!os_ok) return NULL;

    int64_t caps[MTTD_V2_CLASS_COUNT] = { 16, 16, 16, 16, gpu_cap };
    int64_t offsets[MTTD_V2_CLASS_COUNT];
    int64_t stride = MTTD_V2_PRODUCER_HEADER_BYTES;
    for (int i = 0; i < MTTD_V2_CLASS_COUNT; i++) {
        offsets[i] = stride;
        stride += MTTD_V2_CLASS_HEADER_BYTES + caps[i] * MTTD_V2_RECORD_BYTES;
    }
    int64_t total = MTTD_V2_HEADER_BYTES + stride;
    int64_t budget = MTTD_V2_DEFAULT_BUDGET;
    if (total > budget) budget = total;
    if (budget > MTTD_V2_MAX_BUDGET) return NULL;

    MioGpuMttdWriter *w = (MioGpuMttdWriter *)calloc(1, sizeof(MioGpuMttdWriter));
    if (!w) return NULL;
    w->path = strdup(path);
    w->buf = (uint8_t *)calloc(1, (size_t)total);
    if (!w->path || !w->buf) {
        free(w->path);
        free(w->buf);
        free(w);
        return NULL;
    }
    pthread_mutex_init(&w->mu, NULL);
    w->total_bytes = total;
    for (int i = 0; i < MTTD_V2_CLASS_COUNT; i++) {
        w->class_offsets[i] = offsets[i];
        w->class_caps[i] = caps[i];
    }

    uint8_t *h = w->buf;
    put_text(h + 0, 8, "MIOTTD02");
    put_u64(h + 8, 2);
    put_u64(h + 16, (uint64_t)total);
    put_u64(h + 24, 1); /* producers */
    put_u64(h + 32, MTTD_V2_HEADER_BYTES);
    put_u64(h + 40, 0); /* flags */
    put_u64(h + 48, 1000000000ull); /* tick_hz = 1ns */
    put_text(h + 56, 8, os_name);
    put_text(h + 64, 8, arch_name);
    put_text(h + 72, 16, runtime_name);
    put_text(h + 88, 24, "Mio GPU Layer 0 trace");
    put_u64(h + 136, (uint64_t)budget);
    put_u64(h + 144, MTTD_V2_RECORD_BYTES);
    put_u64(h + 152, MTTD_V2_PRODUCER_HEADER_BYTES);
    put_u64(h + 160, MTTD_V2_CLASS_HEADER_BYTES);
    put_u64(h + 168, MTTD_V2_CLASS_COUNT);
    put_u64(h + 176, (uint64_t)stride);
    for (int i = 0; i < MTTD_V2_CLASS_COUNT; i++) {
        uint8_t *desc = h + 192 + i * 32;
        put_u64(desc + 0, (uint64_t)(i + 1));
        put_u64(desc + 8, (uint64_t)caps[i]);
        put_u64(desc + 16, MTTD_V2_RECORD_BYTES);
        put_u64(desc + 24, (uint64_t)offsets[i]);
    }
    put_u64(h + 112, (uint64_t)mttd_v2_header_checksum(h));
    return w;
}

void mio_gpu_mttd_sink(const MioGpuTraceEvent *ev, void *user) {
    if (!ev || !user) return;
    if (ev->kind < MIO_GPU_TRACE_KERNEL || ev->kind > MIO_GPU_TRACE_CPU_SYNC) return;

    MioGpuMttdWriter *w = (MioGpuMttdWriter *)user;
    pthread_mutex_lock(&w->mu);
    if (w->closed) {
        pthread_mutex_unlock(&w->mu);
        return;
    }

    uint64_t prod_seq = ++w->producer_seq;
    uint64_t class_seq = ++w->gpu_seq;
    int64_t cap = w->class_caps[MTTD_V2_GPU_CLASS - 1];
    uint8_t *prod = w->buf + MTTD_V2_HEADER_BYTES;
    uint8_t *cls = prod + w->class_offsets[MTTD_V2_GPU_CLASS - 1];
    uint64_t slot_idx = (class_seq - 1) & (uint64_t)(cap - 1);
    uint8_t *rec = cls + MTTD_V2_CLASS_HEADER_BYTES + slot_idx * MTTD_V2_RECORD_BYTES;

    uint64_t prev_seq = read_u64(rec + 0);
    if (prev_seq != 0) {
        w->gpu_overwrites = prev_seq;
    }

    uint64_t actor = ((uint64_t)(uint32_t)ev->backend << 16)
                   | ((uint64_t)((uint32_t)ev->device_id & 0xffu) << 8)
                   | ((uint64_t)((uint32_t)ev->stream_id & 0xffu));
    uint64_t kind = (uint64_t)(MTTD_KIND_GPU_BASE + ev->kind);
    uint64_t tick = (ev->gpu_start_ns != 0) ? ev->gpu_start_ns : ev->submit_ns;
    uint64_t payload = (ev->gpu_end_ns >= ev->gpu_start_ns && ev->gpu_start_ns != 0)
                     ? (ev->gpu_end_ns - ev->gpu_start_ns)
                     : ev->bytes;

    put_u64(rec + 0, class_seq);
    put_u64(rec + 8, tick);
    put_u64(rec + 16, actor);
    put_u64(rec + 24, kind);
    put_u64(rec + 32, payload);
    put_u64(rec + 40, ev->op_id);
    put_u64(rec + 48, ev->submit_ns);
    put_u64(rec + 56, prod_seq);
    put_u64(rec + 64, 0); /* site */
    put_u64(rec + 72, (uint64_t)mttd_checksum(rec, 72));

    put_u64(prod + 0, prod_seq);
    put_u64(cls + 0, class_seq);
    put_u64(cls + 8, w->gpu_overwrites);
    put_u64(cls + 24, prod_seq);

    pthread_mutex_unlock(&w->mu);
}

int32_t mio_gpu_mttd_close(MioGpuMttdWriter *w) {
    if (!w) return GPU_ERR_ARG;

    pthread_mutex_lock(&w->mu);
    if (w->closed) {
        pthread_mutex_unlock(&w->mu);
        return GPU_OK;
    }
    w->closed = 1;
    put_u64(w->buf + 120, MTTD_COMPLETED_SEAL);
    put_u64(w->buf + 112, (uint64_t)mttd_v2_header_checksum(w->buf));

    int32_t rc = GPU_OK;
    FILE *fp = fopen(w->path, "wb");
    if (!fp) {
        rc = GPU_ERR_RUNTIME;
    } else {
        size_t written = fwrite(w->buf, 1, (size_t)w->total_bytes, fp);
        if (written != (size_t)w->total_bytes || fclose(fp) != 0) {
            rc = GPU_ERR_RUNTIME;
        }
    }
    pthread_mutex_unlock(&w->mu);

    pthread_mutex_destroy(&w->mu);
    free(w->path);
    free(w->buf);
    free(w);
    return rc;
}

int64_t mio_gpu_mttd_count(const MioGpuMttdWriter *w) {
    if (!w) return 0;
    return (int64_t)w->gpu_seq;
}

int32_t mio_gpu_mttd_dump(const char *path) {
    if (!path) return GPU_ERR_ARG;
    FILE *fp = fopen(path, "rb");
    if (!fp) return GPU_ERR_RUNTIME;

    uint8_t header[MTTD_V2_HEADER_BYTES];
    if (fread(header, 1, MTTD_V2_HEADER_BYTES, fp) != MTTD_V2_HEADER_BYTES) {
        fclose(fp);
        return GPU_ERR_RUNTIME;
    }
    if (memcmp(header, "MIOTTD02", 8) != 0 || read_u64(header + 8) != 2 || read_u64(header + 168) != MTTD_V2_CLASS_COUNT) {
        fclose(fp);
        return GPU_ERR_RUNTIME;
    }
    if (read_u64(header + 112) != (uint64_t)mttd_v2_header_checksum(header)) {
        fclose(fp);
        return GPU_ERR_RUNTIME;
    }

    const uint8_t *desc = header + 192 + (MTTD_V2_GPU_CLASS - 1) * 32;
    uint64_t cap = read_u64(desc + 8);
    uint64_t offset = read_u64(desc + 24);
    if (fseek(fp, (long)(MTTD_V2_HEADER_BYTES + offset), SEEK_SET) != 0) {
        fclose(fp);
        return GPU_ERR_RUNTIME;
    }

    uint8_t cls[MTTD_V2_CLASS_HEADER_BYTES];
    if (fread(cls, 1, MTTD_V2_CLASS_HEADER_BYTES, fp) != MTTD_V2_CLASS_HEADER_BYTES) {
        fclose(fp);
        return GPU_ERR_RUNTIME;
    }
    uint64_t seq = read_u64(cls + 0);
    uint64_t count = (seq < cap) ? seq : cap;
    printf("MTTD V2 GPU class 5: seq=%llu cap=%llu showing=%llu\n",
           (unsigned long long)seq, (unsigned long long)cap, (unsigned long long)count);

    for (uint64_t i = 0; i < count; i++) {
        uint8_t rec[MTTD_V2_RECORD_BYTES];
        if (fread(rec, 1, MTTD_V2_RECORD_BYTES, fp) != MTTD_V2_RECORD_BYTES) {
            fclose(fp);
            return GPU_ERR_RUNTIME;
        }
        uint64_t rseq = read_u64(rec + 0);
        if (rseq == 0) continue;
        uint64_t tick = read_u64(rec + 8);
        uint64_t actor = read_u64(rec + 16);
        uint64_t kind = read_u64(rec + 24);
        uint64_t payload = read_u64(rec + 32);
        uint64_t op_id = read_u64(rec + 40);
        uint64_t submit_ns = read_u64(rec + 48);
        int64_t queue_ns = (int64_t)tick - (int64_t)submit_ns;
        printf("  #%llu %-16s backend=%llu dev=%llu stream=%llu op=%llu dur=%llu ns queue=%lld ns\n",
               (unsigned long long)rseq,
               gpu_kind_name(kind),
               (unsigned long long)((actor >> 16) & 0xffu),
               (unsigned long long)((actor >> 8) & 0xffu),
               (unsigned long long)(actor & 0xffu),
               (unsigned long long)op_id,
               (unsigned long long)payload,
               (long long)queue_ns);
    }

    fclose(fp);
    return GPU_OK;
}
