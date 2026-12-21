#include <metal_stdlib>
using namespace metal;

struct SaxpyParams {
    uint n;
    float alpha;
};

/* M4 Pro 实测：16M float32 达到 233–236 GB/s */
kernel void saxpy_add(device const float* a [[buffer(0)]],
                      device const float* b [[buffer(1)]],
                      device float* out [[buffer(2)]],
                      constant SaxpyParams& p [[buffer(3)]],
                      uint i [[thread_position_in_grid]]) {
    if (i < p.n) {
        out[i] = p.alpha * a[i] + b[i];
    }
}
