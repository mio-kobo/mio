#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#include "haruka_metal_bridge.h"

static uint64_t abs_i64_ref(uint64_t x) {
    int64_t sx = (int64_t)x;
    uint64_t mask = (uint64_t)(sx >> 63);
    return (x ^ mask) - mask;
}

static uint64_t splitmix64(uint64_t* state) {
    uint64_t z = (*state += 0x9e3779b97f4a7c15ULL);
    z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
    z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
    return z ^ (z >> 31);
}

static const char* op_name(uint32_t op) {
    static const char* names[16] = {
        "nop", "mov", "add", "sub", "mul", "shl", "shr", "sar",
        "and", "or", "xor", "neg", "not", "cmp", "cneg", "csel"
    };
    return op < 16u ? names[op] : "?";
}

static void print_candidate(const HarukaCandidate* c) {
    static const int64_t kConsts[8] = { 0, 1, -1, 63, 2, 31, 62, 10 };
    printf("len=%u seed=%u: ", c->len, c->seed_id);
    for (uint32_t i = 0; i < c->len; ++i) {
        uint32_t inst = c->insns[i];
        uint32_t op = inst & 0xFu;
        uint32_t dst = (inst >> 4) & 0x3u;
        uint32_t src1 = (inst >> 6) & 0x3u;
        uint32_t use_imm = (inst >> 8) & 0x1u;
        uint32_t rhs = (inst >> 9) & 0xFu;
        if (i > 0) printf("; ");
        if (op == 13u) { // cmp_lt
            if (use_imm) printf("cmp r%u, #%lld", src1, (long long)kConsts[rhs & 7u]);
            else printf("cmp r%u, r%u", src1, rhs & 3u);
        } else if (op == 14u) { // cneg
            printf("cneg r%u, r%u, lt", dst, src1);
        } else if (op == 15u) { // csel
            if (use_imm) printf("csel r%u, r%u, #%lld, lt", dst, src1, (long long)kConsts[rhs & 7u]);
            else printf("csel r%u, r%u, r%u, lt", dst, src1, rhs & 3u);
        } else {
            if (use_imm) printf("%s r%u, r%u, #%lld", op_name(op), dst, src1, (long long)kConsts[rhs & 7u]);
            else printf("%s r%u, r%u, r%u", op_name(op), dst, src1, rhs & 3u);
        }
    }
    printf("\n");
}

int main(void) {
    const uint32_t num_tests = 64u;
    HarukaTestVector tests[64];
    const int64_t core[] = {
        0, 1, -1, 2, -2, 3, -3, 7, -7, 10, -10, 63, -63, 64, -64,
        INT64_MAX, INT64_MIN, INT64_MAX - 1, INT64_MIN + 1,
        2147483647LL, -2147483648LL, 2147483648LL, -2147483649LL
    };
    uint32_t n_core = (uint32_t)(sizeof(core) / sizeof(core[0]));
    for (uint32_t i = 0; i < n_core; ++i) {
        uint64_t x = (uint64_t)core[i];
        tests[i].in0 = x;
        tests[i].in1 = 0ULL;
        tests[i].expected = abs_i64_ref(x);
        tests[i]._pad = 0ULL;
    }
    uint64_t rng = 0x20261221ULL;
    for (uint32_t i = n_core; i < num_tests; ++i) {
        uint64_t x = splitmix64(&rng);
        tests[i].in0 = x;
        tests[i].in1 = 0ULL;
        tests[i].expected = abs_i64_ref(x);
        tests[i]._pad = 0ULL;
    }

    HarukaSearchParams params = {
        .max_len = 4u,
        .num_tests = num_tests,
        .max_outputs = 32u,
        .base_seed = 42u,
        .mode = 1u,       // 结构化枚举（含 cmp_lt/cneg/csel）
        .num_seeds = 0u,
        .num_inputs = 1u,
        ._pad = 65536u
    };

    HarukaCandidate out[32];
    int found = haruka_metal_search(tests, num_tests, &params, out, 32u);
    if (found < 0) {
        fprintf(stderr, "haruka_metal_search failed: %d (would fallback to pure Mio CPU search)\n", found);
        return 2;
    }

    int found_len2_cneg = 0;
    printf("haruka_metal_search returned %d candidate(s)\n", found);
    for (int i = 0; i < found; ++i) {
        print_candidate(&out[i]);
        if (out[i].len == 2u &&
            (out[i].insns[0] & 0xFu) == 13u &&
            (out[i].insns[1] & 0xFu) == 14u) {
            found_len2_cneg = 1;
        }
    }

    if (!found_len2_cneg) {
        fprintf(stderr, "ERROR: expected at least one 2-insn cmp; cneg candidate\n");
        return 1;
    }
    printf("SMOKE TEST PASS: found 2-insn cmp; cneg abs_i64 solution via Metal GPU C ABI\n");
    return 0;
}
