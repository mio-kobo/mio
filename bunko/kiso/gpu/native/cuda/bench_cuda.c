#define _POSIX_C_SOURCE 200809L
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include "mio_gpu.h"

static double now_sec(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
}

static uint8_t *read_file_all(const char *path, int64_t *out_len) {
    FILE *fp = fopen(path, "rb");
    if (!fp) return NULL;
    if (fseek(fp, 0, SEEK_END) != 0) {
        fclose(fp);
        return NULL;
    }
    long sz = ftell(fp);
    if (sz <= 0 || fseek(fp, 0, SEEK_SET) != 0) {
        fclose(fp);
        return NULL;
    }
    uint8_t *buf = (uint8_t *)malloc((size_t)sz);
    if (!buf) {
        fclose(fp);
        return NULL;
    }
    if (fread(buf, 1, (size_t)sz, fp) != (size_t)sz) {
        free(buf);
        fclose(fp);
        return NULL;
    }
    fclose(fp);
    *out_len = (int64_t)sz;
    return buf;
}

static float gemm_ref_elem(const float *A, const float *B, uint32_t row, uint32_t col, uint32_t N, uint32_t K) {
    double acc = 0.0;
    for (uint32_t k = 0; k < K; ++k) {
        acc += (double)A[(size_t)row * K + k] * (double)B[(size_t)k * N + col];
    }
    return (float)acc;
}

static float check_gemm_16(const float *A, const float *B, const float *C, uint32_t M, uint32_t N, uint32_t K) {
    float max_rel = 0.0f;
    for (uint32_t i = 0; i < 4; ++i) {
        for (uint32_t j = 0; j < 4; ++j) {
            uint32_t r = (M - 1u) * i / 3u;
            uint32_t c = (N - 1u) * j / 3u;
            float ref = gemm_ref_elem(A, B, r, c, N, K);
            float got = C[(size_t)r * N + c];
            float denom = fabsf(ref) > 1e-6f ? fabsf(ref) : 1.0f;
            float rel = fabsf(got - ref) / denom;
            if (rel > max_rel) max_rel = rel;
        }
    }
    return max_rel;
}

static int run_bench_gemm(void *dev, void *stream, void *kernel, const char *label, uint32_t n, uint32_t bx, uint32_t by) {
    int64_t bytes = (int64_t)n * (int64_t)n * (int64_t)sizeof(float);
    float *hA = (float *)malloc((size_t)bytes);
    float *hB = (float *)malloc((size_t)bytes);
    float *hC = (float *)malloc((size_t)bytes);
    if (!hA || !hB || !hC) {
        free(hA); free(hB); free(hC);
        return 1;
    }

    size_t total = (size_t)n * (size_t)n;
    for (size_t i = 0; i < total; ++i) {
        hA[i] = (float)((int)(i % 17u) - 8) * 0.125f;
        hB[i] = (float)((int)(i % 13u) - 6) * 0.125f;
        hC[i] = 0.0f;
    }

    void *dA = mio_gpu_buf_alloc(dev, bytes, GPU_MEM_DEVICE);
    void *dB = mio_gpu_buf_alloc(dev, bytes, GPU_MEM_DEVICE);
    void *dC = mio_gpu_buf_alloc(dev, bytes, GPU_MEM_DEVICE);
    if (!dA || !dB || !dC) {
        fprintf(stderr, "GEMM alloc failed for n=%u\n", n);
        mio_gpu_buf_free(dA); mio_gpu_buf_free(dB); mio_gpu_buf_free(dC);
        free(hA); free(hB); free(hC);
        return 1;
    }

    mio_gpu_copy_h2d_async(stream, dA, 0, (const uint8_t *)hA, bytes);
    mio_gpu_copy_h2d_async(stream, dB, 0, (const uint8_t *)hB, bytes);
    mio_gpu_stream_sync(stream);

    uint32_t gx = (n + bx - 1u) / bx;
    uint32_t gy = (n + by - 1u) / by;

    mio_gpu_arg_reset(stream);
    mio_gpu_arg_buf(stream, 0, dA, 0);
    mio_gpu_arg_buf(stream, 1, dB, 0);
    mio_gpu_arg_buf(stream, 2, dC, 0);
    mio_gpu_arg_bytes(stream, 3, (const uint8_t *)&n, 4);
    mio_gpu_arg_bytes(stream, 4, (const uint8_t *)&n, 4);
    mio_gpu_arg_bytes(stream, 5, (const uint8_t *)&n, 4);

    /* warmup */
    int32_t rc = mio_gpu_launch(stream, kernel, gx, gy, 1, bx, by, 1, 0);
    if (rc != GPU_OK) {
        fprintf(stderr, "GEMM warmup launch failed: %d\n", rc);
        mio_gpu_buf_free(dA); mio_gpu_buf_free(dB); mio_gpu_buf_free(dC);
        free(hA); free(hB); free(hC);
        return 1;
    }
    mio_gpu_stream_sync(stream);

    int iters = (n <= 1024u) ? 10 : 5;
    double t0 = now_sec();
    for (int i = 0; i < iters; ++i) {
        mio_gpu_launch(stream, kernel, gx, gy, 1, bx, by, 1, 0);
    }
    mio_gpu_stream_sync(stream);
    double dt = (now_sec() - t0) / (double)iters;

    mio_gpu_copy_d2h_async(stream, (uint8_t *)hC, dC, 0, bytes);
    mio_gpu_stream_sync(stream);

    float max_rel = check_gemm_16(hA, hB, hC, n, n, n);
    double tflops = (2.0 * (double)n * (double)n * (double)n) / (dt * 1e12);
    printf("  GEMM %-8s n=%4u: %7.3f ms  %6.3f TFLOPS  max_rel_err=%.3e\n",
           label, n, dt * 1000.0, tflops, (double)max_rel);

    mio_gpu_buf_free(dA);
    mio_gpu_buf_free(dB);
    mio_gpu_buf_free(dC);
    free(hA);
    free(hB);
    free(hC);
    return (max_rel < 1e-3f) ? 0 : 1;
}

int main(int argc, char **argv) {
    const char *src_path = (argc >= 2) ? argv[1] : "kernels/bench_kernels.cu";
    int is_binary = 0;
    size_t plen = strlen(src_path);
    if ((plen >= 4 && strcmp(src_path + plen - 4, ".ptx") == 0) ||
        (plen >= 6 && strcmp(src_path + plen - 6, ".cubin") == 0)) {
        is_binary = 1;
    }

    int32_t dev_count = mio_gpu_device_count();
    printf("CUDA devices: %d\n", dev_count);
    if (dev_count <= 0) {
        fprintf(stderr, "No CUDA device available.\n");
        return 1;
    }

    void *dev = mio_gpu_device_create(0);
    if (!dev) {
        fprintf(stderr, "mio_gpu_device_create(0) failed.\n");
        return 1;
    }

    uint8_t name_buf[256];
    int64_t nlen = mio_gpu_device_name(dev, name_buf, sizeof(name_buf) - 1);
    if (nlen < 0) nlen = 0;
    name_buf[nlen] = '\0';
    int64_t mem_bytes = mio_gpu_device_memory_bytes(dev);
    printf("Device 0: %s | backend=%d | unified=%d | mem=%.2f GiB\n",
           (const char *)name_buf,
           mio_gpu_device_backend(dev),
           mio_gpu_device_is_unified(dev) ? 1 : 0,
           (double)mem_bytes / (1024.0 * 1024.0 * 1024.0));
    printf("Peer self check: can_peer=%d enable_peer=%d\n",
           mio_gpu_device_can_peer(dev, dev) ? 1 : 0,
           mio_gpu_device_enable_peer(dev, dev));

    void *s1 = mio_gpu_stream_create(dev);
    void *s2 = mio_gpu_stream_create(dev);
    if (!s1 || !s2) {
        fprintf(stderr, "stream create failed.\n");
        return 1;
    }

    int64_t src_len = 0;
    uint8_t *src = read_file_all(src_path, &src_len);
    if (!src) {
        fprintf(stderr, "Failed to read kernel file: %s\n", src_path);
        return 1;
    }

    void *mod = mio_gpu_module_load(dev, src, src_len, is_binary ? true : false);
    free(src);
    if (!mod) {
        fprintf(stderr, "mio_gpu_module_load failed for %s (is_binary=%d)\n", src_path, is_binary);
        return 1;
    }

    const char *k_saxpy_name = "saxpy_f32";
    const char *k_naive_name = "gemm_naive_f32";
    const char *k_tiled_name = "gemm_tiled_f32";
    void *k_saxpy = mio_gpu_kernel_get(mod, (const uint8_t *)k_saxpy_name, (int64_t)strlen(k_saxpy_name));
    void *k_naive = mio_gpu_kernel_get(mod, (const uint8_t *)k_naive_name, (int64_t)strlen(k_naive_name));
    void *k_tiled = mio_gpu_kernel_get(mod, (const uint8_t *)k_tiled_name, (int64_t)strlen(k_tiled_name));
    if (!k_saxpy || !k_naive || !k_tiled) {
        fprintf(stderr, "kernel_get failed.\n");
        return 1;
    }
    printf("Kernel max_threads: saxpy=%d naive=%d tiled=%d\n",
           mio_gpu_kernel_max_threads(k_saxpy),
           mio_gpu_kernel_max_threads(k_naive),
           mio_gpu_kernel_max_threads(k_tiled));

    /* 1. 发射开销: 64K 连发 1 / 10 / 50 / 100 pass */
    printf("\n[1] Launch overhead (64K SAXPY)\n");
    uint32_t n_launch = 65536u;
    int64_t b_launch = (int64_t)n_launch * 4;
    void *lx = mio_gpu_buf_alloc(dev, b_launch, GPU_MEM_DEVICE);
    void *ly = mio_gpu_buf_alloc(dev, b_launch, GPU_MEM_DEVICE);
    float alpha = 2.0f;
    mio_gpu_arg_reset(s1);
    mio_gpu_arg_buf(s1, 0, ly, 0);
    mio_gpu_arg_buf(s1, 1, lx, 0);
    mio_gpu_arg_bytes(s1, 2, (const uint8_t *)&alpha, 4);
    mio_gpu_arg_bytes(s1, 3, (const uint8_t *)&n_launch, 4);
    mio_gpu_launch(s1, k_saxpy, (n_launch + 255u) / 256u, 1, 1, 256, 1, 1, 0);
    mio_gpu_stream_sync(s1);

    int pass_counts[4] = {1, 10, 50, 100};
    double pass_total_us[4] = {0};
    for (int p = 0; p < 4; ++p) {
        int np = pass_counts[p];
        int repeats = 20;
        double t0 = now_sec();
        for (int r = 0; r < repeats; ++r) {
            for (int i = 0; i < np; ++i) {
                mio_gpu_launch(s1, k_saxpy, (n_launch + 255u) / 256u, 1, 1, 256, 1, 1, 0);
            }
            mio_gpu_stream_sync(s1);
        }
        double total_us = ((now_sec() - t0) * 1e6) / (double)repeats;
        pass_total_us[p] = total_us;
        printf("  passes=%3d: total=%8.2f us  us_per_pass=%6.2f\n", np, total_us, total_us / (double)np);
    }
    double marginal_us = (pass_total_us[3] - pass_total_us[0]) / (double)(100 - 1);
    printf("  marginal (1 -> 100): %.2f us/pass\n", marginal_us);
    mio_gpu_buf_free(lx);
    mio_gpu_buf_free(ly);

    /* 2. 双流并发: 4M x 20 轮 */
    printf("\n[2] Dual-stream pipeline (4M x 20 rounds)\n");
    uint32_t n_pipe = 4u * 1024u * 1024u;
    int64_t b_pipe = (int64_t)n_pipe * 4;
    void *px1 = mio_gpu_buf_alloc(dev, b_pipe, GPU_MEM_DEVICE);
    void *py1 = mio_gpu_buf_alloc(dev, b_pipe, GPU_MEM_DEVICE);
    void *px2 = mio_gpu_buf_alloc(dev, b_pipe, GPU_MEM_DEVICE);
    void *py2 = mio_gpu_buf_alloc(dev, b_pipe, GPU_MEM_DEVICE);
    void *ev1 = mio_gpu_event_create(dev);
    void *ev2 = mio_gpu_event_create(dev);

    mio_gpu_arg_reset(s1);
    mio_gpu_arg_buf(s1, 0, py1, 0);
    mio_gpu_arg_buf(s1, 1, px1, 0);
    mio_gpu_arg_bytes(s1, 2, (const uint8_t *)&alpha, 4);
    mio_gpu_arg_bytes(s1, 3, (const uint8_t *)&n_pipe, 4);

    mio_gpu_arg_reset(s2);
    mio_gpu_arg_buf(s2, 0, py2, 0);
    mio_gpu_arg_buf(s2, 1, px2, 0);
    mio_gpu_arg_bytes(s2, 2, (const uint8_t *)&alpha, 4);
    mio_gpu_arg_bytes(s2, 3, (const uint8_t *)&n_pipe, 4);

    uint32_t g_pipe = (n_pipe + 255u) / 256u;
    double ts0 = now_sec();
    for (int r = 0; r < 20; ++r) {
        mio_gpu_launch(s1, k_saxpy, g_pipe, 1, 1, 256, 1, 1, 0);
        mio_gpu_stream_sync(s1);
        mio_gpu_launch(s2, k_saxpy, g_pipe, 1, 1, 256, 1, 1, 0);
        mio_gpu_stream_sync(s2);
    }
    double serial_ms = (now_sec() - ts0) * 1000.0;

    double tp0 = now_sec();
    for (int r = 0; r < 20; ++r) {
        mio_gpu_launch(s1, k_saxpy, g_pipe, 1, 1, 256, 1, 1, 0);
        mio_gpu_event_record(s1, ev1);
        mio_gpu_stream_wait_event(s2, ev1);
        mio_gpu_launch(s2, k_saxpy, g_pipe, 1, 1, 256, 1, 1, 0);
        mio_gpu_event_record(s2, ev2);
        mio_gpu_stream_wait_event(s1, ev2);
    }
    mio_gpu_stream_sync(s1);
    mio_gpu_stream_sync(s2);
    double pipe_ms = (now_sec() - tp0) * 1000.0;
    printf("  serial=%7.3f ms  event_pipeline=%7.3f ms  speedup=%.2fx\n",
           serial_ms, pipe_ms, serial_ms / pipe_ms);

    mio_gpu_event_destroy(ev1);
    mio_gpu_event_destroy(ev2);
    mio_gpu_buf_free(px1);
    mio_gpu_buf_free(py1);
    mio_gpu_buf_free(px2);
    mio_gpu_buf_free(py2);

    /* 3. 带宽: 16M SAXPY DEVICE + PINNED H2D/D2H async DMA */
    printf("\n[3] Bandwidth (16M SAXPY & PINNED DMA)\n");
    uint32_t n_bw = 16u * 1024u * 1024u;
    int64_t b_bw = (int64_t)n_bw * 4;
    void *dx = mio_gpu_buf_alloc(dev, b_bw, GPU_MEM_DEVICE);
    void *dy = mio_gpu_buf_alloc(dev, b_bw, GPU_MEM_DEVICE);
    void *pin = mio_gpu_buf_alloc(dev, b_bw, GPU_MEM_PINNED);
    if (!dx || !dy || !pin) {
        fprintf(stderr, "BW buffer alloc failed.\n");
        return 1;
    }

    /* H2D / D2H DMA */
    double th0 = now_sec();
    for (int i = 0; i < 10; ++i) {
        mio_gpu_copy_async(s1, dx, 0, pin, 0, b_bw);
    }
    mio_gpu_stream_sync(s1);
    double h2d_dt = (now_sec() - th0) / 10.0;
    printf("  PINNED H2D DMA: %7.3f ms  %6.2f GB/s\n", h2d_dt * 1000.0, ((double)b_bw / h2d_dt) / 1e9);

    double td0 = now_sec();
    for (int i = 0; i < 10; ++i) {
        mio_gpu_copy_async(s1, pin, 0, dx, 0, b_bw);
    }
    mio_gpu_stream_sync(s1);
    double d2h_dt = (now_sec() - td0) / 10.0;
    printf("  PINNED D2H DMA: %7.3f ms  %6.2f GB/s\n", d2h_dt * 1000.0, ((double)b_bw / d2h_dt) / 1e9);

    /* DEVICE SAXPY: read x + read y + write y = 3 * bytes */
    mio_gpu_arg_reset(s1);
    mio_gpu_arg_buf(s1, 0, dy, 0);
    mio_gpu_arg_buf(s1, 1, dx, 0);
    mio_gpu_arg_bytes(s1, 2, (const uint8_t *)&alpha, 4);
    mio_gpu_arg_bytes(s1, 3, (const uint8_t *)&n_bw, 4);
    uint32_t g_bw = (n_bw + 255u) / 256u;
    mio_gpu_launch(s1, k_saxpy, g_bw, 1, 1, 256, 1, 1, 0);
    mio_gpu_stream_sync(s1);

    double tb0 = now_sec();
    for (int i = 0; i < 20; ++i) {
        mio_gpu_launch(s1, k_saxpy, g_bw, 1, 1, 256, 1, 1, 0);
    }
    mio_gpu_stream_sync(s1);
    double bw_dt = (now_sec() - tb0) / 20.0;
    printf("  DEVICE SAXPY  : %7.3f ms  %6.2f GB/s\n", bw_dt * 1000.0, ((3.0 * (double)b_bw) / bw_dt) / 1e9);

    /* Peer copy same-device fallback smoke */
    int32_t prc = mio_gpu_copy_peer_async(s1, dev, dy, 0, dev, dx, 0, 4096);
    mio_gpu_stream_sync(s1);
    printf("  Peer self copy: rc=%d\n", prc);

    mio_gpu_buf_free(dx);
    mio_gpu_buf_free(dy);
    mio_gpu_buf_free(pin);

    /* 4. GEMM: naive & shared memory tiled (1024 / 2048) */
    printf("\n[4] GEMM (naive & tiled, 16-point max_rel_err)\n");
    int fail = 0;
    fail |= run_bench_gemm(dev, s1, k_naive, "naive", 1024u, 16u, 16u);
    fail |= run_bench_gemm(dev, s1, k_tiled, "tiled", 1024u, 32u, 32u);
    fail |= run_bench_gemm(dev, s1, k_naive, "naive", 2048u, 16u, 16u);
    fail |= run_bench_gemm(dev, s1, k_tiled, "tiled", 2048u, 32u, 32u);

    mio_gpu_kernel_free(k_saxpy);
    mio_gpu_kernel_free(k_naive);
    mio_gpu_kernel_free(k_tiled);
    mio_gpu_module_free(mod);
    mio_gpu_stream_destroy(s1);
    mio_gpu_stream_destroy(s2);
    mio_gpu_device_destroy(dev);

    return fail;
}
