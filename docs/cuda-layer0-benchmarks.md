# ⚡ Mio GPU Layer 0 (CUDA) Real-Hardware Probe Benchmarks

> 📌 **Scope & Status**: Standalone probe-bundle measurements (`mio-cuda-probe-bundle`) validating CUDA Driver API execution, `nvcc` PTX / `FORCE_NVRTC=1` compilation, MTTD V2 trace writer (`MIOTTD02`, class 5 GPU events), multi-GPU peer copy fallback, and `linux-arm64` unified-memory behavior prior to scaling to flagship GPUs.
>
> 🔀 **Version Separation**: `v1` and `v2` probe bundles use different `gemm_tiled_f32` implementations and slightly different benchmark suites; numbers are grouped separately and must not be mixed directly.
>
> 🔒 **Artifact Policy**: Sanitized binary `.mttd` trace files (header + class descriptors + monotonic-tick event records, no hostnames/IPs/paths) are archived under `docs/benchmarks/cuda-layer0/` as raw evidence.

## 🖥️ 1. Test Matrix

| Machine | Arch / OS | Compute Cap | Memory | Driver / CUDA | Compiler | Bundle | Mode |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `1x RTX 5090` | `linux-amd64` | `sm_120` | `31.36 GiB` (`unified=0`) | `580.178.04` / `13.0` | `gcc 13.3.0` | `v1` | `nvcc` PTX |
| `2x RTX 5060 Ti` | `linux-amd64` | `sm_120` | `15.48 GiB/card` (`unified=0`) | `580.178.04` / `13.0` | `gcc 13.3.0` | `v1` | `nvcc` PTX |
| `1x RTX 3080` | `linux-amd64` | `sm_86` | `9.64 GiB` (`unified=0`) | `580.178.04` / `13.0` | `gcc 13.3.0` | `v2` | `nvcc` PTX & `FORCE_NVRTC=1` |
| `1x NVIDIA GB10` | `linux-arm64` | `sm_121` | `121.69 GiB` (`unified=1`) | `620.85.02` / `13.4` | `gcc 13.3.0` | `v2` + `CUevent` pool | `nvcc` PTX |

## 📊 2. v1 Probe Results (`nvcc` PTX, MTTD ON)

| Metric | `RTX 5090` (`sm_120`) | `2x RTX 5060 Ti` (`sm_120`) |
| --- | ---: | ---: |
| Launch marginal (`1 -> 100`, 64K SAXPY) | `4.10 us/pass` | `7.50 us/pass` |
| Dual-stream pipeline (`4M x 20` rounds) | `0.639 / 0.508 ms` (`1.26x`) | `5.277 / 5.167 ms` (`1.02x`) |
| PINNED H2D DMA (`64 MiB`) | `1.332 ms` / `50.37 GB/s` | `4.850 ms` / `13.84 GB/s` |
| PINNED D2H DMA (`64 MiB`) | `1.187 ms` / `56.54 GB/s` | `4.760 ms` / `14.10 GB/s` |
| DEVICE SAXPY `16M` | `0.087 ms` / `2320.15 GB/s`\* | `0.506 ms` / `397.49 GB/s` |
| GEMM `naive` (`n=1024`) | `0.335 ms` / `6.417 TFLOPS` | `1.435 ms` / `1.497 TFLOPS` |
| GEMM `tiled` (`n=1024`, v1) | `0.367 ms` / `5.846 TFLOPS` | `1.552 ms` / `1.383 TFLOPS` |
| GEMM `naive` (`n=2048`) | `2.504 ms` / `6.861 TFLOPS` | `11.357 ms` / `1.513 TFLOPS` |
| GEMM `tiled` (`n=2048`, v1) | `2.604 ms` / `6.599 TFLOPS` | `12.275 ms` / `1.400 TFLOPS` |
| GEMM `max_rel_err` (16-point) | `0.000e+00` ✅ | `0.000e+00` ✅ |
| Peer self check (`can_peer` / `enable_peer` / copy) | `1 / 0 / rc=0` ✅ | `1 / 0 / rc=0` ✅ |
| MTTD V2 class 5 events (`cap=8192`) | `3613` ✅ | `3635` ✅ |

*\*Note: `RTX 5090` `16M SAXPY` (`64 MiB` per buffer) fits partially in L2 cache, inflating effective bandwidth above HBM/GDDR7 peak. `v2` added `64M SAXPY` (`256 MiB` per buffer) to avoid this artifact.*

### 🔗 Multi-GPU Peer Probe (`2x RTX 5060 Ti`, `v1`)

- Topology (`nvidia-smi topo -m`): `GPU0 <-> GPU1 = NODE`
- `can_peer(0->1)=0`, `enable_peer(0->1)=-5`
- `can_peer(1->0)=0`, `enable_peer(1->0)=-5`
- `copy_peer_async 0->1 (16 MiB)`: `rc=0` ✅, `1.434 ms`, `11.70 GB/s`
- `copy_peer_async 1->0 (16 MiB)`: `rc=0` ✅, `1.385 ms`, `12.12 GB/s`
- MTTD recorded `+22` extra events (`3613 -> 3635`): 10× `GPU_COPY_PEER` + 1× `GPU_CPU_SYNC` per direction.

## 🚀 3. v2 Probe Results (2D Register-Blocked GEMM, `64M SAXPY`, MTTD Overhead Split)

Key changes in `v2`:
- `gemm_tiled_f32`: rewritten to 2D register blocking (`BM=64, BN=64, BK=16`, `blockDim=(16,16)`, 4×4 outputs/thread, padded transpose `As[BK][BM+1]`, bounds checks for arbitrary `M/N/K`).
- `trace/mio_gpu_mttd.c`: `("linux", "arm64")` enabled, little-endian `memcpy` helpers, atomic spinlock, deferred per-record checksum in `mio_gpu_mttd_close()`, per-record checksum verification in `mio_gpu_mttd_dump()`.
- `cuda/mio_gpu_cuda.c`: per-stream `CUevent` reuse pool (`2 * MAX_PENDING_TRACE_OPS = 128`, included in the `GB10` run below; `RTX 3080` table reflects pre-pool `v2` logs archived locally).
- `miofull.c` / `cuda/bench_cuda.c`: `size_t` allocation + `calloc` for `hC` to eliminate GCC 13 `aarch64` `-Werror=stringop-overflow=` false positive during `constprop`.

| Metric | `RTX 3080` (`v2`, PTX) | `RTX 3080` (`v2`, NVRTC) | `NVIDIA GB10` (`v2` + pool, PTX) |
| --- | ---: | ---: | ---: |
| Launch marginal (no MTTD, `1 -> 100`) | `2.15 us/pass` | `1.90 us/pass` | `1.62 us/pass` |
| Launch marginal (with MTTD, `1 -> 100`) | `5.42 us/pass` (`+3.27`) | `4.89 us/pass` (`+3.00`) | `4.33 us/pass` (`+2.72`) |
| Dual-stream pipeline (`4M x 20` rounds) | `3.296 / 3.270 ms` (`1.01x`) | `3.269 / 3.230 ms` (`1.01x`) | `7.143 / 7.856 ms` (`0.91x`) |
| PINNED H2D DMA (`64 MiB`) | `2.729 ms` / `24.59 GB/s` | `2.726 ms` / `24.62 GB/s` | `1.143 ms` / `58.70 GB/s` |
| PINNED D2H DMA (`64 MiB`) | `2.553 ms` / `26.29 GB/s` | `2.553 ms` / `26.29 GB/s` | `1.133 ms` / `59.24 GB/s` |
| DEVICE SAXPY `16M` | `0.297 ms` / `678.91 GB/s` | `0.296 ms` / `679.53 GB/s` | `0.810 ms` / `248.47 GB/s` |
| DEVICE SAXPY `64M` | `1.168 ms` / `689.76 GB/s` | `1.167 ms` / `690.03 GB/s` | `3.239 ms` / `248.65 GB/s` |
| GEMM `naive` (`n=1024`) | `1.269 ms` / `1.692 TFLOPS` | `1.112 ms` / `1.931 TFLOPS` | `1.240 ms` / `1.732 TFLOPS` |
| GEMM `tiled` (`n=1024`, v2) | `0.382 ms` / `5.620 TFLOPS` | `0.334 ms` / `6.429 TFLOPS` | `0.370 ms` / `5.810 TFLOPS` |
| GEMM `naive` (`n=2048`) | `9.576 ms` / `1.794 TFLOPS` | `9.338 ms` / `1.840 TFLOPS` | `10.386 ms` / `1.654 TFLOPS` |
| GEMM `tiled` (`n=2048`, v2) | `2.685 ms` / `6.398 TFLOPS` | `2.651 ms` / `6.482 TFLOPS` | `2.639 ms` / `6.509 TFLOPS` |
| GEMM `max_rel_err` (16-point) | `0.000e+00` ✅ | `0.000e+00` ✅ | `0.000e+00` ✅ |
| Peer self check (`can_peer` / `enable_peer` / copy) | `1 / 0 / rc=0` ✅ | `1 / 0 / rc=0` ✅ | `1 / 0 / rc=0` ✅ |
| MTTD V2 class 5 events (`cap=8192`) | `3636` ✅ | `3636` ✅ | `3636` ✅ |

## 🧠 4. Key Engineering Findings

1. **`linux-arm64` + unified memory (`GB10`)**: `MIOTTD02` writer and per-record checksum verification pass cleanly on `aarch64`. `unified=1` reports `121.69 GiB` via CUDA Driver API even though `nvidia-smi` reports `memory.total [MiB] = [N/A]`; tooling must not assume `nvidia-smi` always prints a numeric VRAM value.
2. **GCC 13 `aarch64` portability**: Computing `int64_t bytes` then casting to `size_t` for `malloc` before a zeroing loop triggered `-Werror=stringop-overflow=` under `constprop`; switching to `size_t` + `calloc` resolves it cleanly.
3. **MTTD hot-path bottleneck**: Deferring checksums and adding a `CUevent` reuse pool removed allocation overhead, leaving `~2.72–3.19 us/pass` attributable primarily to dual `cuEventRecord` plus `cuEventQuery` / `cuEventElapsedTime` calls per launch.
4. **Unified-memory dual-stream behavior**: On `GB10`, `4M x 20` dual-stream event pipelining measured `0.91x` vs serial (`7.856 ms` vs `7.143 ms`), consistent with a single shared `~248 GB/s` memory bus saturated by one stream while adding cross-stream event overhead.
5. **Next hardware validation gap**: ⏳ True NVLink P2P (`can_peer(0->1)=1`, `enable_peer=0`) remains untested (`2x RTX 5060 Ti` used `NODE` topology fallback). `2x A100 SXM4` (`NVLink`) is the lowest-cost candidate before flagship cards.

## 🗂️ 5. Raw Evidence

| Machine | Bundle | Mode | ✅ MTTD Evidence (`MIOTTD02`) |
| --- | --- | --- | --- |
| `1x RTX 5090` | `v1` | PTX | [`probe_20261221_084703.mttd`](benchmarks/cuda-layer0/probe_20261221_084703.mttd) |
| `2x RTX 5060 Ti` | `v1` | PTX | [`probe_20261221_085623.mttd`](benchmarks/cuda-layer0/probe_20261221_085623.mttd) |
| `1x RTX 3080` | `v2` | PTX | [`probe_20261221_180155.mttd`](benchmarks/cuda-layer0/probe_20261221_180155.mttd) |
| `1x RTX 3080` | `v2` | NVRTC | [`probe_20261221_180156.mttd`](benchmarks/cuda-layer0/probe_20261221_180156.mttd) |
| `1x NVIDIA GB10` | `v2` + pool | PTX | [`probe_20261221_091330.mttd`](benchmarks/cuda-layer0/probe_20261221_091330.mttd) |
