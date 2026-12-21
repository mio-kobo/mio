# CUDA Driver API 后端（`linux-amd64`）

本目录提供与 [`../include/mio_gpu.h`](../include/mio_gpu.h) 完全一致的 **Layer 0 C ABI** 纯 C CUDA 后端实现（零编译期 CUDA SDK 强依赖）：

- [`mio_gpu_cuda.c`](mio_gpu_cuda.c)：通过 `dlopen("libcuda.so.1", RTLD_LAZY)` 动态加载 CUDA Driver API（含多卡 P2P 真实调用与单卡安全回退）；当 `is_binary == false` 时按需尝试 `dlopen("libnvrtc.so")` / `libnvrtc.so.12` / `libnvrtc.so.11.2` 编译 CUDA C 源码到 PTX。
- [`build.sh`](build.sh)：零警告编译 `build/mio_gpu_cuda.o` 与 `build/libmio_gpu_cuda.a`（`gcc -std=c11 -O2 -Wall -Wextra -Werror -fPIC`）。
- [`kernels/bench_kernels.cu`](kernels/bench_kernels.cu)：`saxpy_f32`、`gemm_naive_f32`、`gemm_tiled_f32`（32×32 shared memory +1 padding）。
- [`bench_cuda.c`](bench_cuda.c)：4 项同口径基准（`64K` 发射开销、`4M × 20` 双流流水线、`16M` SAXPY 显存与 `PINNED` DMA 带宽、`1024 / 2048` GEMM + 16 点抽样 `max_rel_err`）。
- [`run_bench.sh`](run_bench.sh)：先用 `nvidia-smi` 探测显卡与驱动，再编译并自动选择 `nvcc -ptx` 或 NVRTC 运行基准。

## Layer 0 API 映射

| Layer 0 API | CUDA Driver API 映射 |
| --- | --- |
| `mio_gpu_device_count` | `cuInit(0)` + `cuDeviceGetCount` |
| `mio_gpu_device_create` / `destroy` | `cuDeviceGet` + `cuDevicePrimaryCtxRetain` / `cuCtxSetCurrent` / `cuDevicePrimaryCtxRelease_v2` |
| `mio_gpu_device_backend` | 返回 `GPU_BACKEND_CUDA` (2) |
| `mio_gpu_device_is_unified` | `cuDeviceGetAttribute(CU_DEVICE_ATTRIBUTE_INTEGRATED)`（物理集成统一内存，独立显卡返回 `false`） |
| `mio_gpu_device_name` | `cuDeviceGetName` |
| `mio_gpu_device_memory_bytes` | `cuDeviceTotalMem_v2` |
| `mio_gpu_stream_create` / `destroy` / `sync` | `cuStreamCreate(CU_STREAM_NON_BLOCKING)` / `cuStreamDestroy_v2` / `cuStreamSynchronize`（`flush` 返回 `GPU_OK` 空操作） |
| `mio_gpu_buf_alloc` / `free` | `GPU_MEM_DEVICE`: `cuMemAlloc_v2`（`buf_host_ptr` 返回 `NULL`）；`PINNED`: `cuMemAllocHost_v2`；`SHARED`: `cuMemAllocManaged(CU_MEM_ATTACH_GLOBAL)` |
| `mio_gpu_copy_async` / `h2d` / `d2h` | `cuMemcpyDtoDAsync_v2` / `cuMemcpyHtoDAsync_v2` / `cuMemcpyDtoHAsync_v2`（按两端 `mem_mode` 选方向） |
| `mio_gpu_module_load` / `free` | `is_binary=true`: `cuModuleLoadData`（PTX / cubin）；`is_binary=false`: `libnvrtc` 编译到 PTX 后 `cuModuleLoadData`；卸载 `cuModuleUnload` |
| `mio_gpu_kernel_get` / `max_threads` | `cuModuleGetFunction` / `cuFuncGetAttribute(CU_FUNC_ATTRIBUTE_MAX_THREADS_PER_BLOCK)` |
| `mio_gpu_arg_*` / `mio_gpu_launch` | 32 槽固定参数表展开为 `void *params[]` 后调用 `cuLaunchKernel` |
| `mio_gpu_event_*` / `stream_wait_event` | `cuEventCreate(CU_EVENT_DISABLE_TIMING)` / `cuEventDestroy_v2` / `cuEventRecord` / `cuStreamWaitEvent` / `cuEventQuery` / `cuEventSynchronize` |
| `mio_gpu_device_can_peer` | `cuDeviceCanAccessPeer`（同设备返回 `true`） |
| `mio_gpu_device_enable_peer` | `cuCtxEnablePeerAccess`（同设备或 `CUDA_ERROR_PEER_ACCESS_ALREADY_ENABLED` 返回 `GPU_OK`） |
| `mio_gpu_copy_peer_async` | `cuMemcpyPeerAsync`（同设备转发 `mio_gpu_copy_async`） |

## `linux-amd64` 编译与基准验收

```sh
# 1. 仅编译静态库（无需安装 CUDA Toolkit）
bash bunko/kiso/gpu/native/cuda/build.sh

# 2. 在 NVIDIA Linux 主机运行 4 项同口径基准
bash bunko/kiso/gpu/native/cuda/run_bench.sh
```

若从 macOS 远程触发（将 `<user>@<linux-host>` 与 `<repo-path>` 替换为实际地址）：

```sh
ssh <user>@<linux-host> "cd <repo-path> && bash bunko/kiso/gpu/native/cuda/run_bench.sh"
```

## M4 Pro Metal vs Linux x86 CUDA 同口径对比表

实测节点：`linux-x64`（Ubuntu 24.04 x86_64、`NVIDIA GeForce RTX 3080 10 GiB`、Driver `580.178.04`、CUDA `13.0`、`gcc 13.3.0`）。PTX（`nvcc -ptx`、`is_binary=true`）与 NVRTC（`libnvrtc.so.13`、`is_binary=false`）双路径均通过，GEMM 16 点抽样 `max_rel_err = 0.000e+00`。

| 指标 | M4 Pro Metal（已实测） | RTX 3080 CUDA / PTX | RTX 3080 CUDA / NVRTC |
| --- | --- | --- | --- |
| 发射延迟（`64K` 边际 `1 → 100`） | `6.63 μs/pass` | **`2.16 μs/pass`**（均摊 `2.19`） | **`2.14 μs/pass`**（均摊 `2.17`） |
| 双流流水线（`4M × 20` 轮） | `18.46 → 9.08 ms`（**`2.03×`**） | `3.147 → 3.026 ms`（`1.04×`） | `3.141 → 3.031 ms`（`1.04×`） |
| 显存带宽（`16M` SAXPY `DEVICE`） | `233–236 GB/s` | **`680.44 GB/s`** | **`680.82 GB/s`** |
| `PINNED` H2D 异步 DMA | 统一内存（共享地址） | **`24.60 GB/s`** | **`24.62 GB/s`** |
| `PINNED` D2H 异步 DMA | 统一内存（共享地址） | **`26.32 GB/s`** | **`26.32 GB/s`** |
| GEMM `naive`（`1024 / 2048`） | — | `1.697 / 1.744 TFLOPS` | `1.698 / 1.708 TFLOPS` |
| GEMM `tiled`（`1024 / 2048`） | `1.90 TFLOPS`（`sg_f32_vec_pad_bk16`: `5.48 TFLOPS`） | `1.485 / 1.650 TFLOPS` | `1.485 / 1.585 TFLOPS` |

> 说明：RTX 3080 上单条 `4M` SAXPY 已接近打满 GDDR6X 带宽，双流 `event_pipeline` 主要体现为消除部分主机同步开销（`1.04×`）；当前 `gemm_tiled_f32` 为纯基础 32×32 shared memory 版本，尚未做寄存器分块 / `float4` 向量化 / TF32 Tensor Core 优化。

## 分层边界

- `AllReduce` / `AllGather` / `Broadcast` 等集合通信**不进入** Layer 0；未来由独立的 `mio-comm` 包对接 NCCL 或多机网络。
