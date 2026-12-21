# CUDA Driver API 后端映射与多卡 P2P 预留

本目录尚未提交未经真机验证的 `.cu` / `.c` 实现。后续接入 NVIDIA GPU 时，按 [`../include/mio_gpu.h`](../include/mio_gpu.h) 做 1:1 映射：

| Layer 0 API | CUDA Driver API 映射 |
| --- | --- |
| `mio_gpu_device_count` | `cuInit` + `cuDeviceGetCount` |
| `mio_gpu_device_create` / `destroy` | `cuDeviceGet` + `cuCtxCreate` / `cuCtxDestroy` |
| `mio_gpu_device_backend` | 返回 `GPU_BACKEND_CUDA` (2) |
| `mio_gpu_device_is_unified` | `cuDeviceGetAttribute(CU_DEVICE_ATTRIBUTE_UNIFIED_ADDRESSING)` |
| `mio_gpu_device_memory_bytes` | `cuDeviceTotalMem` |
| `mio_gpu_stream_create` / `destroy` / `sync` | `cuStreamCreate` / `cuStreamDestroy` / `cuStreamSynchronize` |
| `mio_gpu_buf_alloc` / `free` | `GPU_MEM_DEVICE`: `cuMemAlloc`; `PINNED`: `cuMemAllocHost`; `SHARED`: `cuMemAllocManaged` |
| `mio_gpu_copy_async` / `h2d` / `d2h` | `cuMemcpyDtoDAsync` / `cuMemcpyHtoDAsync` / `cuMemcpyDtoHAsync` |
| `mio_gpu_module_load` / `free` | `cuModuleLoadData`（PTX / cubin） / `cuModuleUnload` |
| `mio_gpu_kernel_get` | `cuModuleGetFunction` |
| `mio_gpu_launch` | `cuLaunchKernel`（参数表展开为 `void *params[]`） |
| `mio_gpu_event_record` / `stream_wait_event` / `poll` / `wait` | `cuEventRecord` / `cuStreamWaitEvent` / `cuEventQuery` / `cuEventSynchronize` |
| `mio_gpu_device_can_peer` | `cuDeviceCanAccessPeer` |
| `mio_gpu_device_enable_peer` | `cuCtxEnablePeerAccess`（切到 `src_dev` 上下文后启用对 `dst_dev` 访问） |
| `mio_gpu_copy_peer_async` | `cuMemcpyPeerAsync`（跨卡 NVLink / PCIe P2P 异步拷贝） |

## 分层边界

- `AllReduce` / `AllGather` / `Broadcast` 等集合通信**不进入** Layer 0；未来由独立的 `mio-comm` 包对接 NCCL 或多机网络。
