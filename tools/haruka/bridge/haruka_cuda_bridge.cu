// Haruka CUDA GPU C ABI 桥接层
// 与 tools/haruka/Shaders/SuperoptKernel.metal 及 haruka_metal_bridge.{h,m} 保持严格一致的
// 结构体布局与返回码约定（返回 < 0 触发纯 Mio CPU 回退）。

#include <cuda_runtime.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "haruka_metal_bridge.h"

// 编译期校验 C ABI 结构体尺寸（与 Metal 端严格一致）
static_assert(sizeof(HarukaTestVector) == 32u, "HarukaTestVector must be 32 bytes");
static_assert(sizeof(HarukaSearchParams) == 32u, "HarukaSearchParams must be 32 bytes");
static_assert(sizeof(HarukaCandidate) == 48u, "HarukaCandidate must be 48 bytes");

// 返回码定义（< 0 表示不可用，调用端自动回退到纯 Mio CPU 搜索）
enum {
    HARUKA_ERR_INVALID_ARG = -1,
    HARUKA_ERR_NO_DEVICE   = -2,
    HARUKA_ERR_DEVICE_INIT = -3,
    HARUKA_ERR_MEMORY      = -4,
    HARUKA_ERR_LAUNCH      = -5,
    HARUKA_ERR_SYNC        = -6
};

// 操作码定义（4-bit，0..15，与 SuperoptKernel.metal 保持一致）
enum HarukaOp : uint32_t {
    OP_NOP    = 0u,
    OP_MOV    = 1u,
    OP_ADD    = 2u,
    OP_SUB    = 3u,
    OP_MUL    = 4u,
    OP_SHL    = 5u,
    OP_SHR    = 6u,
    OP_SAR    = 7u,
    OP_AND    = 8u,
    OP_OR     = 9u,
    OP_XOR    = 10u,
    OP_NEG    = 11u,
    OP_NOT    = 12u,
    OP_CMP_LT = 13u,  // 有符号比较：lt_flag = (int64(src1) < int64(rhs))
    OP_CNEG   = 14u,  // 条件取反：r[dst] = lt_flag ? -r[src1] : r[src1]
    OP_CSEL   = 15u   // 条件选择：r[dst] = lt_flag ? r[src1] : rhs
};

// 常量表：0, 1, -1, 63, 2, 31, 62, 10
__constant__ static int64_t kConstTable[8] = {
    0LL, 1LL, -1LL, 63LL, 2LL, 31LL, 62LL, 10LL
};

__device__ __forceinline__ uint32_t pack_insn(uint32_t op, uint32_t dst, uint32_t src1,
                                              uint32_t use_imm, uint32_t rhs) {
    return (op & 0xFu)
         | ((dst & 0x3u) << 4)
         | ((src1 & 0x3u) << 6)
         | ((use_imm & 0x1u) << 8)
         | ((rhs & 0xFu) << 9);
}

__device__ __forceinline__ uint32_t wang_hash(uint32_t s) {
    s = (s ^ 61u) ^ (s >> 16);
    s *= 9u;
    s = s ^ (s >> 4);
    s *= 0x27d4eb2du;
    s = s ^ (s >> 15);
    return s;
}

__device__ __forceinline__ uint32_t rng_next(uint32_t& state) {
    uint32_t x = state;
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    state = x;
    return x;
}

// 在单个 GPU 线程中解释执行候选序列（64-bit 精确位向量语义）
__device__ __forceinline__ uint64_t exec_seq(const uint32_t* insns, uint32_t len,
                                             uint64_t in0, uint64_t in1) {
    uint64_t r[4] = { in0, in1, 0ULL, 0ULL };
    bool lt_flag = false;

    for (uint32_t i = 0; i < len; ++i) {
        uint32_t inst = insns[i];
        uint32_t op      = inst & 0xFu;
        uint32_t dst     = (inst >> 4) & 0x3u;
        uint32_t src1    = (inst >> 6) & 0x3u;
        uint32_t use_imm = (inst >> 8) & 0x1u;
        uint32_t rhs_idx = (inst >> 9) & 0xFu;

        uint64_t a = r[src1];
        uint64_t b = use_imm ? static_cast<uint64_t>(kConstTable[rhs_idx & 7u]) : r[rhs_idx & 3u];
        uint32_t sh = static_cast<uint32_t>(b & 63ULL);

        switch (op) {
            case OP_NOP:    break;
            case OP_MOV:    r[dst] = a; break;
            case OP_ADD:    r[dst] = a + b; break;
            case OP_SUB:    r[dst] = a - b; break;
            case OP_MUL:    r[dst] = a * b; break;
            case OP_SHL:    r[dst] = a << sh; break;
            case OP_SHR:    r[dst] = a >> sh; break;
            case OP_SAR:    r[dst] = static_cast<uint64_t>(static_cast<int64_t>(a) >> sh); break;
            case OP_AND:    r[dst] = a & b; break;
            case OP_OR:     r[dst] = a | b; break;
            case OP_XOR:    r[dst] = a ^ b; break;
            case OP_NEG:    r[dst] = 0ULL - a; break;
            case OP_NOT:    r[dst] = ~a; break;
            case OP_CMP_LT: lt_flag = (static_cast<int64_t>(a) < static_cast<int64_t>(b)); break;
            case OP_CNEG:   r[dst] = lt_flag ? (0ULL - a) : a; break;
            case OP_CSEL:   r[dst] = lt_flag ? a : b; break;
            default:        break;
        }
    }
    return r[0];
}

__device__ __forceinline__ uint32_t random_insn(uint32_t& rng, uint32_t live_mask, bool is_last) {
    uint32_t op_roll = rng_next(rng) % 15u;
    uint32_t op = OP_MOV + op_roll;
    uint32_t dst = (op == OP_CMP_LT) ? 0u : (is_last ? 0u : (rng_next(rng) & 3u));

    uint32_t src1 = rng_next(rng) & 3u;
    for (uint32_t t = 0; t < 4u; ++t) {
        if ((live_mask & (1u << src1)) != 0u) break;
        src1 = (src1 + 1u) & 3u;
    }

    uint32_t use_imm = (rng_next(rng) % 100u < 35u) ? 1u : 0u;
    uint32_t rhs = 0u;
    if (op == OP_MOV || op == OP_NEG || op == OP_NOT || op == OP_CNEG) {
        use_imm = 0u;
        rhs = 0u;
    } else if (use_imm) {
        if (op == OP_SHL || op == OP_SHR || op == OP_SAR) {
            const uint32_t shift_consts[5] = { 1u, 3u, 4u, 5u, 6u }; // 1, 63, 2, 31, 62
            rhs = shift_consts[rng_next(rng) % 5u];
        } else {
            rhs = rng_next(rng) % 4u; // 0, 1, -1, 63
        }
    } else {
        rhs = rng_next(rng) & 3u;
        for (uint32_t t = 0; t < 4u; ++t) {
            if ((live_mask & (1u << rhs)) != 0u) break;
            rhs = (rhs + 1u) & 3u;
        }
    }
    return pack_insn(op, dst, src1, use_imm, rhs);
}

__device__ __forceinline__ bool test_candidate(const uint32_t* insns,
                                               uint32_t len,
                                               const HarukaTestVector* tests,
                                               uint32_t num_tests) {
    for (uint32_t t = 0; t < num_tests; ++t) {
        uint64_t got = exec_seq(insns, len, tests[t].in0, tests[t].in1);
        if (got != tests[t].expected) {
            return false; // 早退剪枝
        }
    }
    return true;
}

__global__ void haruka_search_kernel(
    const HarukaTestVector* __restrict__ tests,
    const HarukaCandidate*  __restrict__ seeds,
    HarukaSearchParams                   params,
    uint32_t                             total_threads,
    HarukaCandidate*        __restrict__ out_buf,
    uint32_t*               __restrict__ out_count
) {
    uint32_t gid = blockIdx.x * blockDim.x + threadIdx.x;
    if (gid >= total_threads) return;

    uint32_t max_len = (params.max_len < HARUKA_MAX_SEQ_LEN) ? params.max_len : HARUKA_MAX_SEQ_LEN;
    uint32_t rng = wang_hash(params.base_seed ^ (gid * 747796405u + 2891336453u));

    uint32_t insns[HARUKA_MAX_SEQ_LEN];
    for (uint32_t i = 0; i < HARUKA_MAX_SEQ_LEN; ++i) insns[i] = 0u;
    uint32_t len = 3u;

    if (params.mode == 0u) {
        // 模式 0：固定种子随机搜索 + 种子池变异
        bool do_mutate = (params.num_seeds > 0u) && ((rng_next(rng) & 3u) != 0u);
        if (do_mutate) {
            uint32_t s_idx = rng_next(rng) % params.num_seeds;
            len = (seeds[s_idx].len < max_len) ? seeds[s_idx].len : max_len;
            for (uint32_t i = 0; i < len; ++i) insns[i] = seeds[s_idx].insns[i];
            uint32_t n_mut = 1u + (rng_next(rng) & 1u);
            uint32_t live_mask = (params.num_inputs >= 2u) ? 0x3u : 0x1u;
            for (uint32_t m = 0; m < n_mut; ++m) {
                uint32_t kind = rng_next(rng) % 4u;
                if (kind == 0u && len > 0u) {
                    uint32_t pos = rng_next(rng) % len;
                    uint32_t mask = live_mask;
                    for (uint32_t k = 0; k < pos; ++k) {
                        uint32_t k_op = insns[k] & 0xFu;
                        if (k_op != OP_CMP_LT && k_op != OP_NOP) {
                            mask |= (1u << ((insns[k] >> 4) & 3u));
                        }
                    }
                    insns[pos] = random_insn(rng, mask, pos + 1u == len);
                } else if (kind == 1u && len < max_len) {
                    uint32_t mask = live_mask;
                    for (uint32_t k = 0; k < len; ++k) {
                        uint32_t k_op = insns[k] & 0xFu;
                        if (k_op != OP_CMP_LT && k_op != OP_NOP) {
                            mask |= (1u << ((insns[k] >> 4) & 3u));
                        }
                    }
                    insns[len] = random_insn(rng, mask, true);
                    len++;
                } else if (kind == 2u && len > 2u) {
                    uint32_t pos = rng_next(rng) % (len - 1u);
                    for (uint32_t k = pos; k + 1u < len; ++k) insns[k] = insns[k + 1u];
                    insns[len - 1u] = 0u;
                    len--;
                } else if (kind == 3u && len > 0u) {
                    uint32_t pos = rng_next(rng) % len;
                    uint32_t inst = insns[pos];
                    uint32_t new_op = OP_MOV + (rng_next(rng) % 15u);
                    insns[pos] = (inst & ~0xFu) | (new_op & 0xFu);
                }
            }
        } else {
            len = 2u + (rng_next(rng) % (max_len - 1u));
            uint32_t live_mask = (params.num_inputs >= 2u) ? 0x3u : 0x1u;
            for (uint32_t i = 0; i < len; ++i) {
                insns[i] = random_insn(rng, live_mask, i + 1u == len);
                uint32_t k_op = insns[i] & 0xFu;
                if (k_op != OP_CMP_LT && k_op != OP_NOP) {
                    live_mask |= (1u << ((insns[i] >> 4) & 3u));
                }
            }
        }
    } else {
        // 模式 1：结构化枚举（覆盖无分支移位掩码 + 条件指令 cmp_lt/cneg/csel 2-op 骨架）
        if (max_len < 2u) return;

        if (gid < 4096u) {
            uint32_t id = gid;
            uint32_t cmp_src = id & 1u; id >>= 1;
            uint32_t cmp_imm = id & 1u; id >>= 1;
            uint32_t cmp_rhs = id % 4u; id /= 4u;
            uint32_t sel_op  = id & 1u; id >>= 1;
            uint32_t sel_src = id & 1u; id >>= 1;
            uint32_t sel_imm = id & 1u; id >>= 1;
            uint32_t sel_rhs = id % 4u;
            if (params.num_inputs < 2u &&
                (cmp_src == 1u || sel_src == 1u ||
                 (!cmp_imm && cmp_rhs == 1u) || (!sel_imm && sel_rhs == 1u))) {
                return;
            }
            len = 2u;
            insns[0] = pack_insn(OP_CMP_LT, 0u, cmp_src, cmp_imm, cmp_rhs);
            if (sel_op == 0u) {
                insns[1] = pack_insn(OP_CNEG, 0u, sel_src, 0u, 0u);
            } else {
                insns[1] = pack_insn(OP_CSEL, 0u, sel_src, sel_imm, sel_rhs);
            }
        } else {
            if (max_len < 3u) return;

            const uint32_t ops[10] = {
                OP_ADD, OP_SUB, OP_MUL, OP_SHL, OP_SHR,
                OP_SAR, OP_AND, OP_OR, OP_XOR, OP_NEG
            };
            const uint32_t op_count = 10u;

            uint32_t id = gid - 4096u;
            uint32_t op3_idx = id % op_count; id /= op_count;
            uint32_t op2_idx = id % op_count; id /= op_count;
            uint32_t r2_kind = id % 6u;       id /= 6u;
            uint32_t r3_src  = id % 3u;       id /= 3u;
            uint32_t r3_rhs  = id % 4u;       id /= 4u;
            uint32_t variant = id % 4u;

            uint32_t op2 = ops[op2_idx];
            uint32_t op3 = ops[op3_idx];

            uint32_t rhs2_use_imm = (r2_kind >= 2u) ? 1u : 0u;
            uint32_t rhs2_val = (r2_kind == 0u) ? 0u :
                                (r2_kind == 1u) ? 2u : (r2_kind - 2u);

            uint32_t rhs3_use_imm = (r3_rhs == 3u) ? 1u : 0u;
            uint32_t rhs3_val = (r3_rhs == 0u) ? 0u :
                                (r3_rhs == 1u) ? 2u :
                                (r3_rhs == 2u) ? 3u : 1u;

            if (variant == 0u) {
                len = 3u;
                insns[0] = pack_insn(OP_SAR, 2u, 0u, 1u, 3u);
                insns[1] = pack_insn(op2,    3u, 0u, rhs2_use_imm, rhs2_val);
                insns[2] = pack_insn(op3,    0u, 3u, rhs3_use_imm, rhs3_val);
            } else if (variant == 1u) {
                len = 3u;
                insns[0] = pack_insn(OP_SAR, 2u, 0u, 1u, 3u);
                insns[1] = pack_insn(op2,    2u, 2u, rhs2_use_imm, rhs2_val);
                insns[2] = pack_insn(op3,    0u, 0u, 0u, 2u);
            } else if (variant == 2u && max_len >= 4u) {
                len = 4u;
                insns[0] = pack_insn(OP_SAR, 2u, 0u, 1u, 3u);
                insns[1] = pack_insn(op2,    2u, 2u, 1u, 1u);
                insns[2] = pack_insn(op3,    2u, 2u, 1u, 1u);
                insns[3] = pack_insn(OP_MUL, 0u, 0u, 0u, 2u);
            } else if (max_len >= 4u) {
                len = 4u;
                insns[0] = pack_insn(OP_SAR, 2u, 0u, 1u, 3u);
                insns[1] = pack_insn(op2,    3u, 0u, rhs2_use_imm, rhs2_val);
                insns[2] = pack_insn(op3,    3u, (r3_src == 0u ? 0u : (r3_src == 1u ? 2u : 3u)), rhs3_use_imm, rhs3_val);
                insns[3] = pack_insn(OP_MOV, 0u, 3u, 0u, 0u);
            } else {
                return;
            }
        }
    }

    if (test_candidate(insns, len, tests, params.num_tests)) {
        uint32_t slot = atomicAdd(out_count, 1u);
        if (slot < params.max_outputs) {
            HarukaCandidate c;
            for (uint32_t i = 0; i < HARUKA_MAX_SEQ_LEN; ++i) c.insns[i] = insns[i];
            c.len = len;
            c.seed_id = gid;
            c.score = len;
            c._pad = 0u;
            out_buf[slot] = c;
        }
    }
}

extern "C" {

// 极薄 CUDA GPU 海选入口。
// 成功返回写入 out_buf 的候选数量（>= 0）；
// 返回 < 0 表示无 NVIDIA GPU / CUDA 初始化或执行失败，调用端应回退到纯 Mio CPU 搜索。
int haruka_cuda_search(
    const HarukaTestVector* tests,
    uint32_t num_tests,
    const HarukaSearchParams* params,
    HarukaCandidate* out_buf,
    uint32_t max_out
) {
    if (!tests || num_tests == 0u || !params || !out_buf || max_out == 0u) {
        return HARUKA_ERR_INVALID_ARG;
    }

    int device_count = 0;
    if (cudaGetDeviceCount(&device_count) != cudaSuccess || device_count <= 0) {
        return HARUKA_ERR_NO_DEVICE;
    }

    // 规范化搜索参数（_pad 复用为总线程数，为 0 时按 mode 取默认值）
    HarukaSearchParams kparams = *params;
    uint32_t total_threads = kparams._pad;
    if (total_threads == 0u) {
        total_threads = (kparams.mode == 1u) ? 65536u : 262144u;
    }
    kparams.num_tests = num_tests;
    kparams.max_outputs = max_out;
    kparams.num_seeds = 0u;
    kparams._pad = 0u;
    if (kparams.max_len == 0u || kparams.max_len > HARUKA_MAX_SEQ_LEN) {
        kparams.max_len = 5u;
    }
    if (kparams.num_inputs == 0u) {
        kparams.num_inputs = 1u;
    }

    size_t tests_bytes = static_cast<size_t>(num_tests) * sizeof(HarukaTestVector);
    size_t out_bytes   = static_cast<size_t>(max_out) * sizeof(HarukaCandidate);

    HarukaTestVector* d_tests = nullptr;
    HarukaCandidate*  d_seeds = nullptr;
    HarukaCandidate*  d_out   = nullptr;
    uint32_t*         d_count = nullptr;
    int rc = HARUKA_ERR_MEMORY;

    if (cudaMalloc(&d_tests, tests_bytes) != cudaSuccess) goto cleanup;
    if (cudaMalloc(&d_seeds, sizeof(HarukaCandidate)) != cudaSuccess) goto cleanup;
    if (cudaMalloc(&d_out, out_bytes) != cudaSuccess) goto cleanup;
    if (cudaMalloc(&d_count, sizeof(uint32_t)) != cudaSuccess) goto cleanup;

    if (cudaMemcpy(d_tests, tests, tests_bytes, cudaMemcpyHostToDevice) != cudaSuccess) goto cleanup;
    if (cudaMemset(d_seeds, 0, sizeof(HarukaCandidate)) != cudaSuccess) goto cleanup;
    if (cudaMemset(d_count, 0, sizeof(uint32_t)) != cudaSuccess) goto cleanup;

    {
        const uint32_t block_size = 256u;
        const uint32_t grid_size  = (total_threads + block_size - 1u) / block_size;
        haruka_search_kernel<<<grid_size, block_size>>>(
            d_tests, d_seeds, kparams, total_threads, d_out, d_count
        );
        if (cudaGetLastError() != cudaSuccess) {
            rc = HARUKA_ERR_LAUNCH;
            goto cleanup;
        }
        if (cudaDeviceSynchronize() != cudaSuccess) {
            rc = HARUKA_ERR_SYNC;
            goto cleanup;
        }
    }

    {
        uint32_t raw_found = 0u;
        if (cudaMemcpy(&raw_found, d_count, sizeof(uint32_t), cudaMemcpyDeviceToHost) != cudaSuccess) {
            rc = HARUKA_ERR_MEMORY;
            goto cleanup;
        }
        uint32_t copied = (raw_found < max_out) ? raw_found : max_out;
        if (copied > 0u) {
            if (cudaMemcpy(out_buf, d_out, static_cast<size_t>(copied) * sizeof(HarukaCandidate),
                           cudaMemcpyDeviceToHost) != cudaSuccess) {
                rc = HARUKA_ERR_MEMORY;
                goto cleanup;
            }
        }
        rc = static_cast<int>(copied);
    }

cleanup:
    if (d_tests) cudaFree(d_tests);
    if (d_seeds) cudaFree(d_seeds);
    if (d_out)   cudaFree(d_out);
    if (d_count) cudaFree(d_count);
    return rc;
}

} // extern "C"

#ifdef HARUKA_CUDA_SMOKE_MAIN
#include <time.h>

static uint64_t abs_i64_ref(uint64_t x) {
    int64_t sx = static_cast<int64_t>(x);
    uint64_t mask = static_cast<uint64_t>(sx >> 63);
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
    printf("  len=%u seed=%u: ", c->len, c->seed_id);
    for (uint32_t i = 0; i < c->len; ++i) {
        uint32_t inst = c->insns[i];
        uint32_t op = inst & 0xFu;
        uint32_t dst = (inst >> 4) & 0x3u;
        uint32_t src1 = (inst >> 6) & 0x3u;
        uint32_t use_imm = (inst >> 8) & 0x1u;
        uint32_t rhs = (inst >> 9) & 0xFu;
        if (i > 0) printf("; ");
        if (op == 13u) {
            if (use_imm) printf("cmp r%u, #%lld", src1, (long long)kConsts[rhs & 7u]);
            else printf("cmp r%u, r%u", src1, rhs & 3u);
        } else if (op == 14u) {
            printf("cneg r%u, r%u, lt", dst, src1);
        } else if (op == 15u) {
            if (use_imm) printf("csel r%u, r%u, #%lld, lt", dst, src1, (long long)kConsts[rhs & 7u]);
            else printf("csel r%u, r%u, r%u, lt", dst, src1, rhs & 3u);
        } else {
            if (use_imm) printf("%s r%u, r%u, #%lld", op_name(op), dst, src1, (long long)kConsts[rhs & 7u]);
            else printf("%s r%u, r%u, r%u", op_name(op), dst, src1, rhs & 3u);
        }
    }
    printf("\n");
}

static double now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec * 1000.0 + ts.tv_nsec * 1e-6;
}

int main(void) {
    printf("ABI sizes: TestVector=%zu SearchParams=%zu Candidate=%zu\n",
           sizeof(HarukaTestVector), sizeof(HarukaSearchParams), sizeof(HarukaCandidate));

    // 校验参数非法时返回 < 0 触发 CPU 回退
    int err_rc = haruka_cuda_search(nullptr, 0u, nullptr, nullptr, 0u);
    if (err_rc >= 0) {
        fprintf(stderr, "ERROR: expected < 0 on invalid args, got %d\n", err_rc);
        return 1;
    }
    printf("Fallback guard check: invalid args returned %d (< 0 OK)\n", err_rc);

    int dev_count = 0;
    if (cudaGetDeviceCount(&dev_count) != cudaSuccess || dev_count <= 0) {
        printf("No CUDA GPU detected; haruka_cuda_search returns < 0 for pure Mio CPU fallback\n");
        return 0;
    }

    cudaDeviceProp prop;
    if (cudaGetDeviceProperties(&prop, 0) == cudaSuccess) {
        printf("GPU: %s (SM %d.%d, %d SMs)\n", prop.name, prop.major, prop.minor, prop.multiProcessorCount);
    }

    const uint32_t num_tests = 64u;
    HarukaTestVector tests[64];
    const int64_t core[] = {
        0, 1, -1, 2, -2, 3, -3, 7, -7, 10, -10, 63, -63, 64, -64,
        INT64_MAX, INT64_MIN, INT64_MAX - 1, INT64_MIN + 1,
        2147483647LL, -2147483648LL, 2147483648LL, -2147483649LL
    };
    uint32_t n_core = static_cast<uint32_t>(sizeof(core) / sizeof(core[0]));
    for (uint32_t i = 0; i < n_core; ++i) {
        uint64_t x = static_cast<uint64_t>(core[i]);
        tests[i] = { x, 0ULL, abs_i64_ref(x), 0ULL };
    }
    uint64_t rng = 0x20261221ULL;
    for (uint32_t i = n_core; i < num_tests; ++i) {
        uint64_t x = splitmix64(&rng);
        tests[i] = { x, 0ULL, abs_i64_ref(x), 0ULL };
    }

    const uint32_t total_threads = 65536u;
    HarukaSearchParams params = {
        4u, num_tests, 32u, 42u, 1u, 0u, 1u, total_threads
    };
    HarukaCandidate out[32];

    // 预热一次（避免将 CUDA context 初始化耗时混入搜索耗时）
    int warmup = haruka_cuda_search(tests, num_tests, &params, out, 32u);
    if (warmup < 0) {
        fprintf(stderr, "haruka_cuda_search failed during warmup: %d\n", warmup);
        return 2;
    }

    double t0 = now_ms();
    int found = haruka_cuda_search(tests, num_tests, &params, out, 32u);
    double elapsed_ms = now_ms() - t0;

    if (found < 0) {
        fprintf(stderr, "haruka_cuda_search failed: %d (would fallback to pure Mio CPU search)\n", found);
        return 2;
    }

    printf("threads=%u elapsed=%.3f ms candidates=%d\n", total_threads, elapsed_ms, found);
    int found_cneg = 0;
    int found_sar_xor_sub = 0;
    for (int i = 0; i < found; ++i) {
        print_candidate(&out[i]);
        if (out[i].len == 2u &&
            (out[i].insns[0] & 0xFu) == OP_CMP_LT &&
            (out[i].insns[1] & 0xFu) == OP_CNEG) {
            found_cneg = 1;
        }
        if (out[i].len == 3u &&
            (out[i].insns[0] & 0xFu) == OP_SAR &&
            (out[i].insns[1] & 0xFu) == OP_XOR &&
            (out[i].insns[2] & 0xFu) == OP_SUB) {
            found_sar_xor_sub = 1;
        }
    }

    if (!found_cneg && !found_sar_xor_sub) {
        fprintf(stderr, "ERROR: expected cmp;cneg or sar;xor;sub candidate for abs_i64\n");
        return 1;
    }
    printf("CUDA SMOKE TEST PASS: cmp;cneg=%d sar;xor;sub=%d\n", found_cneg, found_sar_xor_sub);
    return 0;
}
#endif // HARUKA_CUDA_SMOKE_MAIN
