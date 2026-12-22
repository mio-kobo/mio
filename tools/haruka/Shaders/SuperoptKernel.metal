#include <metal_stdlib>
using namespace metal;

// 极简 64-bit 位向量虚拟 ISA 配置（需与 Sources/ISA.swift 保持一致）
constant uint MAX_SEQ_LEN = 8;
constant uint NUM_CONSTS  = 8;

// 操作码定义（4-bit，0..15）
enum Op : uint {
    OP_NOP    = 0,
    OP_MOV    = 1,
    OP_ADD    = 2,
    OP_SUB    = 3,
    OP_MUL    = 4,
    OP_SHL    = 5,
    OP_SHR    = 6,
    OP_SAR    = 7,
    OP_AND    = 8,
    OP_OR     = 9,
    OP_XOR    = 10,
    OP_NEG    = 11,
    OP_NOT    = 12,
    OP_CMP_LT = 13,  // 有符号比较：ltFlag = (int64(src1) < int64(rhs))
    OP_CNEG   = 14,  // 条件取反：r[dst] = ltFlag ? -r[src1] : r[src1]
    OP_CSEL   = 15   // 条件选择：r[dst] = ltFlag ? r[src1] : rhs
};

// 常量表：0, 1, -1, 63, 2, 31, 62, 10
constant int64_t CONST_TABLE[NUM_CONSTS] = {
    0LL, 1LL, -1LL, 63LL, 2LL, 31LL, 62LL, 10LL
};

// 单个测试向量（r0 / r1 为输入，expected 为期望输出）
struct TestVector {
    ulong in0;
    ulong in1;
    ulong expected;
    ulong _pad;
};

// 候选指令序列（共享内存输出结构）
struct Candidate {
    uint insns[MAX_SEQ_LEN];
    uint len;
    uint seedId;
    uint score;      // 越低越优（通常等于有效指令长度）
    uint _pad;
};

// 搜索配置参数
struct SearchParams {
    uint maxLen;       // 最大指令长度（默认 5）
    uint numTests;     // GPU 测试集数量（>= 64，默认 256）
    uint maxOutputs;   // 共享输出缓冲容量
    uint baseSeed;     // 固定随机种子
    uint mode;         // 0 = 随机搜索 + 变异, 1 = 结构化骨架枚举（含 cmp_lt/cneg/csel）
    uint numSeeds;     // 变异种子池大小
    uint numInputs;    // 目标函数输入寄存器数量 (1 = r0, 2 = r0/r1)
    uint _pad;
};

// 打包单条 32-bit 指令
inline uint pack_insn(uint op, uint dst, uint src1, uint useImm, uint rhs) {
    return (op & 0xFu)
         | ((dst & 0x3u) << 4)
         | ((src1 & 0x3u) << 6)
         | ((useImm & 0x1u) << 8)
         | ((rhs & 0xFu) << 9);
}

// 轻量级 PRNG (xorshift32 + wang hash 混合)
inline uint wang_hash(uint s) {
    s = (s ^ 61u) ^ (s >> 16);
    s *= 9u;
    s = s ^ (s >> 4);
    s *= 0x27d4eb2du;
    s = s ^ (s >> 15);
    return s;
}

inline uint rng_next(thread uint& state) {
    uint x = state;
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    state = x;
    return x;
}

// 在单个 GPU 线程中解释执行候选序列（64-bit 精确位向量语义）
inline ulong exec_seq(const thread uint* insns, uint len, ulong in0, ulong in1) {
    ulong r[4];
    r[0] = in0;
    r[1] = in1;
    r[2] = 0UL;
    r[3] = 0UL;
    bool ltFlag = false;

    for (uint i = 0; i < len; ++i) {
        uint inst = insns[i];
        uint op     = inst & 0xFu;
        uint dst    = (inst >> 4) & 0x3u;
        uint src1   = (inst >> 6) & 0x3u;
        uint useImm = (inst >> 8) & 0x1u;
        uint rhsIdx = (inst >> 9) & 0xFu;

        ulong a = r[src1];
        ulong b = useImm ? as_type<ulong>(CONST_TABLE[rhsIdx & 7u]) : r[rhsIdx & 3u];
        uint sh = uint(b & 63UL);

        switch (op) {
            case OP_NOP:    break;
            case OP_MOV:    r[dst] = a; break;
            case OP_ADD:    r[dst] = a + b; break;
            case OP_SUB:    r[dst] = a - b; break;
            case OP_MUL:    r[dst] = a * b; break;
            case OP_SHL:    r[dst] = a << sh; break;
            case OP_SHR:    r[dst] = a >> sh; break;
            case OP_SAR:    r[dst] = as_type<ulong>(as_type<long>(a) >> long(sh)); break;
            case OP_AND:    r[dst] = a & b; break;
            case OP_OR:     r[dst] = a | b; break;
            case OP_XOR:    r[dst] = a ^ b; break;
            case OP_NEG:    r[dst] = 0UL - a; break;
            case OP_NOT:    r[dst] = ~a; break;
            case OP_CMP_LT: ltFlag = (as_type<long>(a) < as_type<long>(b)); break;
            case OP_CNEG:   r[dst] = ltFlag ? (0UL - a) : a; break;
            case OP_CSEL:   r[dst] = ltFlag ? a : b; break;
            default:        break;
        }
    }
    return r[0];
}

// 生成单条随机指令（偏向活跃寄存器，减少无意义指令）
inline uint random_insn(thread uint& rng, uint liveMask, bool isLast) {
    // 选操作码：OP_MOV..OP_CSEL (1..15)
    uint opRoll = rng_next(rng) % 15u;
    uint op = OP_MOV + opRoll;
    uint dst = (op == OP_CMP_LT) ? 0u : (isLast ? 0u : (rng_next(rng) & 3u));

    // 优先从已初始化的寄存器中选 src1
    uint src1 = rng_next(rng) & 3u;
    for (uint t = 0; t < 4; ++t) {
        if ((liveMask & (1u << src1)) != 0u) break;
        src1 = (src1 + 1u) & 3u;
    }

    uint useImm = (rng_next(rng) % 100u < 35u) ? 1u : 0u;
    uint rhs = 0u;
    if (op == OP_MOV || op == OP_NEG || op == OP_NOT || op == OP_CNEG) {
        useImm = 0u;
        rhs = 0u;
    } else if (useImm) {
        if (op == OP_SHL || op == OP_SHR || op == OP_SAR) {
            const uint shiftConsts[5] = { 1u, 3u, 4u, 5u, 6u }; // 1, 63, 2, 31, 62
            rhs = shiftConsts[rng_next(rng) % 5u];
        } else {
            rhs = rng_next(rng) % 4u; // 0, 1, -1, 63
        }
    } else {
        rhs = rng_next(rng) & 3u;
        for (uint t = 0; t < 4; ++t) {
            if ((liveMask & (1u << rhs)) != 0u) break;
            rhs = (rhs + 1u) & 3u;
        }
    }
    return pack_insn(op, dst, src1, useImm, rhs);
}

// 判断指令序列是否与全部 GPU 测试向量一致（首个不匹配立即早退）
inline bool test_candidate(const thread uint* insns,
                           uint len,
                           device const TestVector* tests,
                           uint numTests) {
    for (uint t = 0; t < numTests; ++t) {
        ulong got = exec_seq(insns, len, tests[t].in0, tests[t].in1);
        if (got != tests[t].expected) {
            return false; // 早退剪枝
        }
    }
    return true;
}

// Metal Compute Kernel：并行海选等价候选
kernel void search_candidates(
    device const TestVector* tests     [[buffer(0)]],
    device const Candidate*  seeds     [[buffer(1)]],
    constant SearchParams&   params    [[buffer(2)]],
    device Candidate*        outBuf    [[buffer(3)]],
    device atomic_uint*      outCount  [[buffer(4)]],
    uint                     gid       [[thread_position_in_grid]]
) {
    uint maxLen = min(params.maxLen, MAX_SEQ_LEN);
    uint rng = wang_hash(params.baseSeed ^ (gid * 747796405u + 2891336453u));

    uint insns[MAX_SEQ_LEN];
    for (uint i = 0; i < MAX_SEQ_LEN; ++i) insns[i] = 0u;
    uint len = 3u;

    if (params.mode == 0u) {
        // 模式 0：固定种子随机搜索 + 种子池变异
        bool doMutate = (params.numSeeds > 0u) && ((rng_next(rng) & 3u) != 0u); // 75% 变异, 25% 纯随机
        if (doMutate) {
            uint sIdx = rng_next(rng) % params.numSeeds;
            len = min(seeds[sIdx].len, maxLen);
            for (uint i = 0; i < len; ++i) {
                insns[i] = seeds[sIdx].insns[i];
            }
            uint nMut = 1u + (rng_next(rng) & 1u);
            uint liveMask = (params.numInputs >= 2u) ? 0x3u : 0x1u;
            for (uint m = 0; m < nMut; ++m) {
                uint kind = rng_next(rng) % 4u;
                if (kind == 0u && len > 0u) {
                    uint pos = rng_next(rng) % len;
                    uint mask = liveMask;
                    for (uint k = 0; k < pos; ++k) {
                        uint kOp = insns[k] & 0xFu;
                        if (kOp != OP_CMP_LT && kOp != OP_NOP) {
                            mask |= (1u << ((insns[k] >> 4) & 3u));
                        }
                    }
                    insns[pos] = random_insn(rng, mask, pos + 1u == len);
                } else if (kind == 1u && len < maxLen) {
                    uint mask = liveMask;
                    for (uint k = 0; k < len; ++k) {
                        uint kOp = insns[k] & 0xFu;
                        if (kOp != OP_CMP_LT && kOp != OP_NOP) {
                            mask |= (1u << ((insns[k] >> 4) & 3u));
                        }
                    }
                    insns[len] = random_insn(rng, mask, true);
                    len++;
                } else if (kind == 2u && len > 2u) {
                    uint pos = rng_next(rng) % (len - 1u);
                    for (uint k = pos; k + 1u < len; ++k) insns[k] = insns[k + 1u];
                    insns[len - 1u] = 0u;
                    len--;
                } else if (kind == 3u && len > 0u) {
                    uint pos = rng_next(rng) % len;
                    uint inst = insns[pos];
                    uint newOp = OP_MOV + (rng_next(rng) % 15u);
                    insns[pos] = (inst & ~0xFu) | (newOp & 0xFu);
                }
            }
        } else {
            len = 2u + (rng_next(rng) % (maxLen - 1u)); // [2, maxLen]
            uint liveMask = (params.numInputs >= 2u) ? 0x3u : 0x1u;
            for (uint i = 0; i < len; ++i) {
                insns[i] = random_insn(rng, liveMask, i + 1u == len);
                uint kOp = insns[i] & 0xFu;
                if (kOp != OP_CMP_LT && kOp != OP_NOP) {
                    liveMask |= (1u << ((insns[i] >> 4) & 3u));
                }
            }
        }
    } else {
        // 模式 1：结构化枚举（覆盖无分支移位掩码 + 条件指令 cmp_lt/cneg/csel 2-op 骨架）
        if (maxLen < 2u) return;

        if (gid < 4096u) {
            // 通用 2-op 条件指令骨架：cmp_lt r0/r1, rhs; cneg/csel r0, s1, rhs2
            uint id = gid;
            uint cmpSrc = id & 1u;      id >>= 1;
            uint cmpImm = id & 1u;      id >>= 1;
            uint cmpRhs = id % 4u;      id /= 4u;  // imm: 0,1,-1,63 | reg: r0..r3
            uint selOp  = id & 1u;      id >>= 1;  // 0: cneg, 1: csel
            uint selSrc = id & 1u;      id >>= 1;  // r0/r1
            uint selImm = id & 1u;      id >>= 1;
            uint selRhs = id % 4u;
            if (params.numInputs < 2u && (cmpSrc == 1u || selSrc == 1u || (!cmpImm && cmpRhs == 1u) || (!selImm && selRhs == 1u))) {
                return;
            }
            len = 2u;
            insns[0] = pack_insn(OP_CMP_LT, 0u, cmpSrc, cmpImm, cmpRhs);
            if (selOp == 0u) {
                insns[1] = pack_insn(OP_CNEG, 0u, selSrc, 0u, 0u);
            } else {
                insns[1] = pack_insn(OP_CSEL, 0u, selSrc, selImm, selRhs);
            }
        } else {
            if (maxLen < 3u) return;

            const uint ops[10] = { OP_ADD, OP_SUB, OP_MUL, OP_SHL, OP_SHR, OP_SAR, OP_AND, OP_OR, OP_XOR, OP_NEG };
            const uint opCount = 10u;

            uint id = gid - 4096u;
            uint op3Idx = id % opCount; id /= opCount;
            uint op2Idx = id % opCount; id /= opCount;
            uint r2Kind = id % 6u;      id /= 6u; // 0:r0, 1:r2, 2:#0, 3:#1, 4:#-1, 5:#63
            uint r3Src  = id % 3u;      id /= 3u; // 0:r0, 1:r2, 2:r3
            uint r3Rhs  = id % 4u;      id /= 4u; // 0:r0, 1:r2, 2:r3, 3:#1
            uint variant = id % 4u;

            uint op2 = ops[op2Idx];
            uint op3 = ops[op3Idx];

            uint rhs2UseImm = (r2Kind >= 2u) ? 1u : 0u;
            uint rhs2Val = (r2Kind == 0u) ? 0u :
                           (r2Kind == 1u) ? 2u : (r2Kind - 2u);

            uint rhs3UseImm = (r3Rhs == 3u) ? 1u : 0u;
            uint rhs3Val = (r3Rhs == 0u) ? 0u :
                           (r3Rhs == 1u) ? 2u :
                           (r3Rhs == 2u) ? 3u : 1u;

            if (variant == 0u) {
                len = 3u;
                insns[0] = pack_insn(OP_SAR, 2u, 0u, 1u, 3u);
                insns[1] = pack_insn(op2,    3u, 0u, rhs2UseImm, rhs2Val);
                insns[2] = pack_insn(op3,    0u, 3u, rhs3UseImm, rhs3Val);
            } else if (variant == 1u) {
                len = 3u;
                insns[0] = pack_insn(OP_SAR, 2u, 0u, 1u, 3u);
                insns[1] = pack_insn(op2,    2u, 2u, rhs2UseImm, rhs2Val);
                insns[2] = pack_insn(op3,    0u, 0u, 0u, 2u);
            } else if (variant == 2u && maxLen >= 4u) {
                len = 4u;
                insns[0] = pack_insn(OP_SAR, 2u, 0u, 1u, 3u);
                insns[1] = pack_insn(op2,    2u, 2u, 1u, 1u);
                insns[2] = pack_insn(op3,    2u, 2u, 1u, 1u);
                insns[3] = pack_insn(OP_MUL, 0u, 0u, 0u, 2u);
            } else if (maxLen >= 4u) {
                len = 4u;
                insns[0] = pack_insn(OP_SAR, 2u, 0u, 1u, 3u);
                insns[1] = pack_insn(op2,    3u, 0u, rhs2UseImm, rhs2Val);
                insns[2] = pack_insn(op3,    3u, (r3Src == 0u ? 0u : (r3Src == 1u ? 2u : 3u)), rhs3UseImm, rhs3Val);
                insns[3] = pack_insn(OP_MOV, 0u, 3u, 0u, 0u);
            } else {
                return;
            }
        }
    }

    // 全部测试向量通过才写入共享输出缓冲
    if (test_candidate(insns, len, tests, params.numTests)) {
        uint slot = atomic_fetch_add_explicit(outCount, 1u, memory_order_relaxed);
        if (slot < params.maxOutputs) {
            Candidate c;
            for (uint i = 0; i < MAX_SEQ_LEN; ++i) c.insns[i] = insns[i];
            c.len = len;
            c.seedId = gid;
            c.score = len;
            c._pad = 0u;
            outBuf[slot] = c;
        }
    }
}
