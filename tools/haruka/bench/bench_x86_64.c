// Haruka Linux x86-64 System V 原生微基准门禁
// 7 轮 × 20M 次串行依赖链，含防 DCE 屏障与 checksum 校验。
// 自动标记「指令更短但实测更慢」的反例，使用独立 cpu_profile 避免与 apple-m4 规则表混用。

#define _POSIX_C_SOURCE 200809L

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#ifndef HARUKA_CPU_PROFILE
#define HARUKA_CPU_PROFILE "linux-x86_64-rocketlake"
#endif

#define RUNS 7
#define ITERS 20000000ULL

static inline double now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec * 1000.0 + (double)ts.tv_nsec * 1e-6;
}

static int cmp_double(const void* a, const void* b) {
    double da = *(const double*)a;
    double db = *(const double*)b;
    return (da > db) - (da < db);
}

// -----------------------------------------------------------------------------
// 目标 1: abs_i64
// -----------------------------------------------------------------------------

__attribute__((noinline))
static int64_t abs_gcc_o3(int64_t x) {
    uint64_t ux = (uint64_t)x;
    return (int64_t)(x < 0 ? (0ULL - ux) : ux);
}

__attribute__((always_inline))
static inline int64_t abs_cqo_xor_sub(int64_t x) {
    int64_t res;
    __asm__ volatile(
        "cqo\n\t"
        "xorq %%rdx, %%rax\n\t"
        "subq %%rdx, %%rax\n\t"
        : "=a"(res)
        : "a"(x)
        : "rdx", "cc"
    );
    return res;
}

__attribute__((always_inline))
static inline int64_t abs_mov_sar_xor_sub(int64_t x) {
    int64_t t;
    __asm__ volatile(
        "movq %[x], %[t]\n\t"
        "sarq $63, %[t]\n\t"
        "xorq %[t], %[x]\n\t"
        "subq %[t], %[x]\n\t"
        : [x] "+r"(x), [t] "=&r"(t)
        :
        : "cc"
    );
    return x;
}

__attribute__((always_inline))
static inline int64_t abs_neg_cmovns(int64_t x) {
    int64_t t;
    __asm__ volatile(
        "movq %[x], %[t]\n\t"
        "negq %[t]\n\t"
        "cmovnsq %[t], %[x]\n\t"
        : [x] "+r"(x), [t] "=&r"(t)
        :
        : "cc"
    );
    return x;
}

// -----------------------------------------------------------------------------
// 目标 2: clamp_nonneg (x < 0 ? 0 : x)
// -----------------------------------------------------------------------------

__attribute__((noinline))
static int64_t clamp_gcc_o3(int64_t x) {
    return x < 0 ? 0 : x;
}

__attribute__((always_inline))
static inline int64_t clamp_sar_not_and(int64_t x) {
    int64_t t;
    __asm__ volatile(
        "movq %[x], %[t]\n\t"
        "sarq $63, %[t]\n\t"
        "notq %[t]\n\t"
        "andq %[t], %[x]\n\t"
        : [x] "+r"(x), [t] "=&r"(t)
        :
        : "cc"
    );
    return x;
}

__attribute__((always_inline))
static inline int64_t clamp_sar_andn(int64_t x) {
    int64_t t;
    __asm__ volatile(
        "movq %[x], %[t]\n\t"
        "sarq $63, %[t]\n\t"
        "andnq %[x], %[t], %[x]\n\t"
        : [x] "+r"(x), [t] "=&r"(t)
        :
        : "cc"
    );
    return x;
}

__attribute__((always_inline))
static inline int64_t clamp_xor_test_cmovl(int64_t x) {
    int64_t z;
    __asm__ volatile(
        "xorl %k[z], %k[z]\n\t"
        "testq %[x], %[x]\n\t"
        "cmovlq %[z], %[x]\n\t"
        : [x] "+r"(x), [z] "=&r"(z)
        :
        : "cc"
    );
    return x;
}

__attribute__((always_inline))
static inline int64_t clamp_test_cmovns(int64_t x) {
    int64_t z;
    __asm__ volatile(
        "xorl %k[z], %k[z]\n\t"
        "testq %[x], %[x]\n\t"
        "cmovnsq %[x], %[z]\n\t"
        : [z] "=&r"(z)
        : [x] "r"(x)
        : "cc"
    );
    return z;
}

// -----------------------------------------------------------------------------
// 基准测试框架（串行依赖链，防止乱序并行吞吐掩盖关键路径延迟）
// -----------------------------------------------------------------------------

typedef struct {
    const char* target;
    const char* name;
    int insns;
    int is_baseline;
    double median_ms;
    double ns_per_op;
    double speedup;
    uint64_t checksum;
} BenchResult;

#define RUN_BENCH(TARGET_STR, NAME_STR, INSNS, IS_BASE, EXPR, OUT_RES) do {       \
    double samples[RUNS];                                                         \
    uint64_t last_chk = 0;                                                        \
    for (int r = 0; r < RUNS; ++r) {                                              \
        int64_t x = (int64_t)(0x9e3779b97f4a7c15ULL ^ (uint64_t)(r + 1));         \
        uint64_t acc = 0;                                                         \
        double t0 = now_ms();                                                     \
        for (uint64_t i = 0; i < ITERS; ++i) {                                    \
            int64_t y = (EXPR);                                                   \
            acc += (uint64_t)y;                                                   \
            /* 强制依赖上一轮输出 y，并交替产生正负值 */                            \
            x = y ^ (int64_t)((i * 0x517cc1b727220a95ULL) | 1ULL);                \
            if ((i & 1ULL) == 0ULL) x = -x;                                       \
        }                                                                         \
        double elapsed = now_ms() - t0;                                           \
        samples[r] = elapsed;                                                     \
        last_chk = acc ^ (uint64_t)x;                                             \
        __asm__ volatile("" : "+r"(last_chk) : : "memory");                       \
    }                                                                             \
    qsort(samples, RUNS, sizeof(double), cmp_double);                             \
    (OUT_RES).target = (TARGET_STR);                                              \
    (OUT_RES).name = (NAME_STR);                                                  \
    (OUT_RES).insns = (INSNS);                                                    \
    (OUT_RES).is_baseline = (IS_BASE);                                            \
    (OUT_RES).median_ms = samples[RUNS / 2];                                      \
    (OUT_RES).ns_per_op = ((OUT_RES).median_ms * 1e6) / (double)ITERS;            \
    (OUT_RES).speedup = 1.0;                                                      \
    (OUT_RES).checksum = last_chk;                                                \
} while (0)

static void print_group(const char* title, BenchResult* results, int count) {
    double base_ms = results[0].median_ms;
    int base_insns = results[0].insns;
    uint64_t base_chk = results[0].checksum;

    printf("\n=== %s (cpu_profile=%s, %d runs x %llu iters) ===\n",
           title, HARUKA_CPU_PROFILE, RUNS, (unsigned long long)ITERS);
    printf("%-24s %6s %10s %9s %9s %18s %s\n",
           "Variant", "Insns", "Median(ms)", "ns/op", "Speedup", "Checksum", "Gate");

    for (int i = 0; i < count; ++i) {
        results[i].speedup = base_ms / results[i].median_ms;
        const char* gate = "OK";
        if (results[i].checksum != base_chk) {
            gate = "FAIL:CHECKSUM";
        } else if (!results[i].is_baseline &&
                   results[i].insns < base_insns &&
                   results[i].median_ms > base_ms * 1.02) {
            gate = "COUNTEREXAMPLE(shorter-but-slower)";
        } else if (!results[i].is_baseline &&
                   results[i].median_ms > base_ms * 1.02) {
            gate = "SLOWER";
        } else if (!results[i].is_baseline &&
                   results[i].median_ms < base_ms * 0.98) {
            gate = "FASTER";
        }
        printf("%-24s %6d %10.3f %9.3f %8.3fx 0x%016llx %s\n",
               results[i].name,
               results[i].insns,
               results[i].median_ms,
               results[i].ns_per_op,
               results[i].speedup,
               (unsigned long long)results[i].checksum,
               gate);
    }
}

int main(void) {
    // 快速边界语义校验（含 INT64_MIN）
    const int64_t edge[] = { 0, 1, -1, 42, -42, INT64_MAX, INT64_MIN, INT64_MIN + 1 };
    for (size_t i = 0; i < sizeof(edge) / sizeof(edge[0]); ++i) {
        int64_t x = edge[i];
        int64_t ref_abs = abs_gcc_o3(x);
        if (abs_cqo_xor_sub(x) != ref_abs ||
            abs_mov_sar_xor_sub(x) != ref_abs ||
            abs_neg_cmovns(x) != ref_abs) {
            fprintf(stderr, "abs_i64 edge mismatch at %lld\n", (long long)x);
            return 1;
        }
        int64_t ref_clamp = clamp_gcc_o3(x);
        if (clamp_sar_not_and(x) != ref_clamp ||
            clamp_sar_andn(x) != ref_clamp ||
            clamp_xor_test_cmovl(x) != ref_clamp ||
            clamp_test_cmovns(x) != ref_clamp) {
            fprintf(stderr, "clamp_nonneg edge mismatch at %lld\n", (long long)x);
            return 1;
        }
    }

    BenchResult abs_res[4];
    RUN_BENCH("abs_i64", "gcc -O3 (baseline)", 3, 1, abs_gcc_o3(x), abs_res[0]);
    RUN_BENCH("abs_i64", "cqo; xor; sub",      3, 0, abs_cqo_xor_sub(x), abs_res[1]);
    RUN_BENCH("abs_i64", "mov; sar; xor; sub", 4, 0, abs_mov_sar_xor_sub(x), abs_res[2]);
    RUN_BENCH("abs_i64", "mov; neg; cmovns",   3, 0, abs_neg_cmovns(x), abs_res[3]);
    print_group("abs_i64", abs_res, 4);

    BenchResult clamp_res[5];
    RUN_BENCH("clamp_nonneg", "gcc -O3 (baseline)",  3, 1, clamp_gcc_o3(x), clamp_res[0]);
    RUN_BENCH("clamp_nonneg", "mov; sar; not; and",  4, 0, clamp_sar_not_and(x), clamp_res[1]);
    RUN_BENCH("clamp_nonneg", "mov; sar; andn",      3, 0, clamp_sar_andn(x), clamp_res[2]);
    RUN_BENCH("clamp_nonneg", "xor; test; cmovl",    3, 0, clamp_xor_test_cmovl(x), clamp_res[3]);
    RUN_BENCH("clamp_nonneg", "xor; test; cmovns",   3, 0, clamp_test_cmovns(x), clamp_res[4]);
    print_group("clamp_nonneg", clamp_res, 5);

    return 0;
}
