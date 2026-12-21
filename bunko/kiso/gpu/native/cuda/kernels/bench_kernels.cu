extern "C" __global__ void saxpy_f32(
    float *__restrict__ y,
    const float *__restrict__ x,
    float a,
    unsigned int n
) {
    unsigned int i = blockIdx.x * blockDim.x + threadIdx.x;
    if (i < n) {
        y[i] = a * x[i] + y[i];
    }
}

extern "C" __global__ void gemm_naive_f32(
    const float *__restrict__ A,
    const float *__restrict__ B,
    float *__restrict__ C,
    unsigned int M,
    unsigned int N,
    unsigned int K
) {
    unsigned int col = blockIdx.x * blockDim.x + threadIdx.x;
    unsigned int row = blockIdx.y * blockDim.y + threadIdx.y;
    if (row >= M || col >= N) return;

    float acc = 0.0f;
    for (unsigned int k = 0; k < K; ++k) {
        acc += A[row * K + k] * B[k * N + col];
    }
    C[row * N + col] = acc;
}

#define TILE_DIM 32

extern "C" __global__ void gemm_tiled_f32(
    const float *__restrict__ A,
    const float *__restrict__ B,
    float *__restrict__ C,
    unsigned int M,
    unsigned int N,
    unsigned int K
) {
    __shared__ float As[TILE_DIM][TILE_DIM + 1];
    __shared__ float Bs[TILE_DIM][TILE_DIM + 1];

    unsigned int tx = threadIdx.x;
    unsigned int ty = threadIdx.y;
    unsigned int row = blockIdx.y * TILE_DIM + ty;
    unsigned int col = blockIdx.x * TILE_DIM + tx;

    float acc = 0.0f;
    unsigned int num_tiles = (K + TILE_DIM - 1u) / TILE_DIM;

    for (unsigned int t = 0; t < num_tiles; ++t) {
        unsigned int a_col = t * TILE_DIM + tx;
        unsigned int b_row = t * TILE_DIM + ty;

        As[ty][tx] = (row < M && a_col < K) ? A[row * K + a_col] : 0.0f;
        Bs[ty][tx] = (b_row < K && col < N) ? B[b_row * N + col] : 0.0f;
        __syncthreads();

        #pragma unroll
        for (unsigned int k = 0; k < TILE_DIM; ++k) {
            acc += As[ty][k] * Bs[k][tx];
        }
        __syncthreads();
    }

    if (row < M && col < N) {
        C[row * N + col] = acc;
    }
}
