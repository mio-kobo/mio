# `kiso/gpu` 标准库模块

`bunko/kiso/gpu`（`yobu "kiso/gpu";`）为 Mio 提供统一的 **Layer 0 GPU 原生接口**（1:1 零开销 C ABI 绑定），并附带已通过 Apple M4 Pro 真机验证的 **Metal 后端** 与预留的 **NVIDIA CUDA 多卡 / P2P** 契约。

## 设计原则

1. **零开销 Layer 0 ABI**：`gpu.mio` 与唯一契约头文件 [`bunko/kiso/gpu/native/include/mio_gpu.h`](../bunko/kiso/gpu/native/include/mio_gpu.h) 保持 1:1 对应，全部使用标量、`cptr` 与 `[]uint8`（`darwin-arm64` / `linux-amd64` 缓冲指针降级），不暴露后端专属结构体或按值聚合。
2. **按需链接**：普通 `mio` 编译、标准单测与 CI **不会**强制链接 Metal 或 CUDA。只有显式构建 GPU 程序时才通过 `--link` 挂入 `native/` 下的后端。
3. **分层边界**：`AllReduce` / `AllGather` / `Broadcast` 等集合通信**不进入** Layer 0；未来由独立的 `mio-comm` 对接 NCCL 或多机网络。

## 目录结构

```text
bunko/kiso/gpu/
├── gpu.mio                      # Layer 0：常量 + 1:1 零开销 C ABI 绑定
├── high.mio                     # 可选 Layer 1：纯 Mio 薄封装
├── gpu_test.mio                 # 纯 Mio 单元测试（无硬件依赖、不链接 Metal）
└── native/
    ├── include/
    │   └── mio_gpu.h            # 唯一 C ABI 契约
    ├── metal/
    │   ├── mio_gpu_metal.m      # Metal 后端（macOS 11+，ARC，-Wall -Wextra 零警告）
    │   ├── build.sh             # 编译 build/mio_gpu_metal.o 与 build/libmio_gpu_metal.a
    │   └── kernels/
    │       ├── saxpy.metal      # 233–236 GB/s @ 16M
    │       ├── gemm_sg_f32.metal # gemm_sg_f32_vec_pad_bk16（5.48 TFLOPS @ 4096）
    │       └── gemm_sg_f16.metal # gemm_sg_f16_fast（5.86 TFLOPS @ 2048）
    └── cuda/
        └── README.md            # CUDA Driver API 1:1 映射与多卡 P2P 说明
```

## Layer 0 接口组

1. **Device / Context**：`mio_gpu_device_count`、`mio_gpu_device_create`、`mio_gpu_device_destroy`、`mio_gpu_device_backend`、`mio_gpu_device_is_unified`、`mio_gpu_device_name`
2. **Stream / Queue**：`mio_gpu_stream_create`、`mio_gpu_stream_destroy`、`mio_gpu_stream_flush`、`mio_gpu_stream_sync`
3. **Persistent Buffer & Async DMA**：`mio_gpu_buf_alloc`、`mio_gpu_buf_free`、`mio_gpu_buf_host_ptr`、`mio_gpu_buf_size`、`mio_gpu_copy_async`、`mio_gpu_copy_h2d_async`、`mio_gpu_copy_d2h_async`
4. **Module / Kernel**：`mio_gpu_module_load`、`mio_gpu_module_free`、`mio_gpu_kernel_get`、`mio_gpu_kernel_free`、`mio_gpu_kernel_max_threads`
5. **Zero-alloc Arg Table + Launch**：`mio_gpu_arg_reset`、`mio_gpu_arg_buf`、`mio_gpu_arg_bytes`、`mio_gpu_launch`
6. **Event / Cross-Stream Dependency**：`mio_gpu_event_create`、`mio_gpu_event_destroy`、`mio_gpu_event_record`、`mio_gpu_stream_wait_event`、`mio_gpu_event_poll`、`mio_gpu_event_wait`
7. **Multi-GPU / Peer Access（预留）**：
   - `mio_gpu_device_memory_bytes(dev: cptr) -> int64`（Metal：`recommendedMaxWorkingSetSize`；CUDA：`cuDeviceTotalMem`）
   - `mio_gpu_device_can_peer(src_dev: cptr, dst_dev: cptr) -> bool`（Metal：同设备 `true`；CUDA：`cuDeviceCanAccessPeer`）
   - `mio_gpu_device_enable_peer(src_dev: cptr, dst_dev: cptr) -> int32`（Metal：同设备 `GPU_OK`，跨设备 `GPU_ERR_UNSUPPORTED`；CUDA：`cuCtxEnablePeerAccess`）
   - `mio_gpu_copy_peer_async(dst_stream, dst_dev, dst_buf, dst_off, src_dev, src_buf, src_off, bytes) -> int32`（Metal：同设备转发 `mio_gpu_copy_async`，跨设备 `GPU_ERR_UNSUPPORTED`；CUDA：`cuMemcpyPeerAsync`）

错误码：`GPU_OK = 0`、`GPU_ERR_NODEV = -1`、`GPU_ERR_COMPILE = -2`、`GPU_ERR_OOM = -3`、`GPU_ERR_ARG = -4`、`GPU_ERR_RUNTIME = -5`、`GPU_ERR_UNSUPPORTED = -6`。

## 按需链接与编译用法

1. 先编译 Metal 原生静态库（产出在 `bunko/kiso/gpu/native/metal/build/`，不入 git）：

```sh
bash bunko/kiso/gpu/native/metal/build.sh
```

2. 显式链接构建 Mio GPU 程序：

```sh
mio build app.mio \
  --target darwin-arm64 \
  --link bunko/kiso/gpu/native/metal/build/libmio_gpu_metal.a \
  -framework Metal \
  -framework Foundation \
  -o app
```

3. 运行无硬件依赖的纯 Mio 单元测试：

```sh
mio test bunko/kiso/gpu --bunko-root bunko
```

## M4 Pro 真机实测基线

- **发射延迟**：`64K` 100 连发均摊 **`10.56 μs/pass`**（`1 → 100` 边际 **`6.63 μs/pass`**）
- **双流流水线（`4M × 20` 轮）**：CPU 串行 `18.46 ms` → GPU 侧 `MTLSharedEvent` **`9.08 ms`（2.03×）**
- **统一内存带宽（`16M` SAXPY）**：`DEVICE_PRIVATE` **`235.78 GB/s`**、`SHARED` **`233.13 GB/s`**（仅差 `1.1%`）、`NoCopy` `223.08 GB/s`
- **GEMM（`max_rel_err = 0`）**：
  - `gemm_sg_f32_vec_pad_bk16`：**`4.90 / 5.41 / 5.48 TFLOPS`**（`1024 / 2048 / 4096`，较旧 `simdgroup_f32` 快 **`9.4–9.7×`**）
  - `gemm_sg_f16_fast`：**`5.82 / 5.86 / 5.56 TFLOPS`**（`1024 / 2048 / 4096`）
