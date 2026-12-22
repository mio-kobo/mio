#include <metal_stdlib>
using namespace metal;

struct GemmParams {
    uint M;
    uint N;
    uint K;
};

/*
 * M4 Pro 实测最优 FP16→FP32 GEMM：5.86 TFLOPS @ 2048 (max_rel_err = 0)
 * 32x32 threadgroup tile, BK=32, 4 simdgroups (bx=32, by=4),
 * half4 向量化搬运 + AS/BS +8 padding + acc[2][2] 流式加载。
 */
kernel void gemm_sg_f16_fast(device const half* A [[buffer(0)]],
                             device const half* B [[buffer(1)]],
                             device float* C [[buffer(2)]],
                             constant GemmParams& p [[buffer(3)]],
                             uint2 tgid [[threadgroup_position_in_grid]],
                             uint2 tid [[thread_position_in_threadgroup]]) {
    constexpr uint BM = 32;
    constexpr uint BN = 32;
    constexpr uint BK = 32;
    constexpr uint AS = BK + 8;
    constexpr uint BS = BN + 8;
    threadgroup half As[BM * AS];
    threadgroup half Bs[BK * BS];
    uint block_row = tgid.y * BM;
    uint block_col = tgid.x * BN;
    uint sg_id = tid.y;
    uint sg_row = (sg_id >> 1) * 16;
    uint sg_col = (sg_id & 1) * 16;
    uint flat_tid = tid.y * 32 + tid.x;
    bool aligned4 = ((p.K & 3u) == 0u) && ((p.N & 3u) == 0u);

    simdgroup_float8x8 acc00(0.0f);
    simdgroup_float8x8 acc01(0.0f);
    simdgroup_float8x8 acc10(0.0f);
    simdgroup_float8x8 acc11(0.0f);

    for (uint kt = 0; kt < p.K; kt += BK) {
        if (aligned4 && block_row + BM <= p.M && block_col + BN <= p.N && kt + BK <= p.K) {
            for (uint v = flat_tid; v < (BM * BK) / 4; v += 128) {
                uint r = v >> 3;
                uint c = (v & 7u) << 2;
                half4 av = *((device const half4*)(A + (block_row + r) * p.K + kt + c));
                *((threadgroup half4*)(As + r * AS + c)) = av;
            }
            for (uint v = flat_tid; v < (BK * BN) / 4; v += 128) {
                uint r = v >> 3;
                uint c = (v & 7u) << 2;
                half4 bv = *((device const half4*)(B + (kt + r) * p.N + block_col + c));
                *((threadgroup half4*)(Bs + r * BS + c)) = bv;
            }
        } else {
            for (uint idx = flat_tid; idx < BM * BK; idx += 128) {
                uint r = idx / BK;
                uint c = idx % BK;
                uint gr = block_row + r;
                uint gc = kt + c;
                As[r * AS + c] = (gr < p.M && gc < p.K) ? A[gr * p.K + gc] : half(0.0h);
            }
            for (uint idx = flat_tid; idx < BK * BN; idx += 128) {
                uint r = idx / BN;
                uint c = idx % BN;
                uint gr = kt + r;
                uint gc = block_col + c;
                Bs[r * BS + c] = (gr < p.K && gc < p.N) ? B[gr * p.N + gc] : half(0.0h);
            }
        }
        threadgroup_barrier(mem_flags::mem_threadgroup);
        for (uint kk = 0; kk < BK; kk += 8) {
            simdgroup_half8x8 a0, a1, b0, b1;
            simdgroup_load(a0, As + sg_row * AS + kk, AS);
            simdgroup_load(a1, As + (sg_row + 8) * AS + kk, AS);
            simdgroup_load(b0, Bs + kk * BS + sg_col, BS);
            simdgroup_load(b1, Bs + kk * BS + sg_col + 8, BS);
            simdgroup_multiply_accumulate(acc00, a0, b0, acc00);
            simdgroup_multiply_accumulate(acc01, a0, b1, acc01);
            simdgroup_multiply_accumulate(acc10, a1, b0, acc10);
            simdgroup_multiply_accumulate(acc11, a1, b1, acc11);
        }
        threadgroup_barrier(mem_flags::mem_threadgroup);
    }

    uint gr = block_row + sg_row;
    uint gc = block_col + sg_col;
    if (gr + 16 <= p.M && gc + 16 <= p.N) {
        simdgroup_store(acc00, C + gr * p.N + gc, p.N);
        simdgroup_store(acc01, C + gr * p.N + gc + 8, p.N);
        simdgroup_store(acc10, C + (gr + 8) * p.N + gc, p.N);
        simdgroup_store(acc11, C + (gr + 8) * p.N + gc + 8, p.N);
    }
}
