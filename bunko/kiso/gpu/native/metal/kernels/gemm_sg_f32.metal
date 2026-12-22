#include <metal_stdlib>
using namespace metal;

struct GemmParams {
    uint M;
    uint N;
    uint K;
};

/*
 * M4 Pro 实测最优 FP32 GEMM：5.48 TFLOPS @ 4096 (max_rel_err = 0)
 * 32x32 threadgroup tile, BK=16, 4 simdgroups (bx=32, by=4),
 * acc[2][2] 低寄存器压力 + float4 向量化搬运 + AS/BS +4 padding。
 */
kernel void gemm_sg_f32_vec_pad_bk16(device const float* A [[buffer(0)]],
                                     device const float* B [[buffer(1)]],
                                     device float* C [[buffer(2)]],
                                     constant GemmParams& p [[buffer(3)]],
                                     uint2 tgid [[threadgroup_position_in_grid]],
                                     uint2 tid [[thread_position_in_threadgroup]]) {
    constexpr uint BM = 32;
    constexpr uint BN = 32;
    constexpr uint BK = 16;
    constexpr uint AS = BK + 4; /* 16B 对齐且避免 bank conflict */
    constexpr uint BS = BN + 4;
    threadgroup float As[BM * AS];
    threadgroup float Bs[BK * BS];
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
            uint ar = flat_tid >> 2;
            uint ac = (flat_tid & 3u) << 2;
            float4 av = *((device const float4*)(A + (block_row + ar) * p.K + kt + ac));
            *((threadgroup float4*)(As + ar * AS + ac)) = av;

            uint br = flat_tid >> 3;
            uint bc = (flat_tid & 7u) << 2;
            float4 bv = *((device const float4*)(B + (kt + br) * p.N + block_col + bc));
            *((threadgroup float4*)(Bs + br * BS + bc)) = bv;
        } else {
            for (uint idx = flat_tid; idx < BM * BK; idx += 128) {
                uint r = idx / BK;
                uint c = idx % BK;
                uint gr = block_row + r;
                uint gc = kt + c;
                As[r * AS + c] = (gr < p.M && gc < p.K) ? A[gr * p.K + gc] : 0.0f;
            }
            for (uint idx = flat_tid; idx < BK * BN; idx += 128) {
                uint r = idx / BN;
                uint c = idx % BN;
                uint gr = kt + r;
                uint gc = block_col + c;
                Bs[r * BS + c] = (gr < p.K && gc < p.N) ? B[gr * p.N + gc] : 0.0f;
            }
        }
        threadgroup_barrier(mem_flags::mem_threadgroup);
        for (uint kk = 0; kk < BK; kk += 8) {
            simdgroup_float8x8 a0, a1, b0, b1;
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
