# ⚡ Mio GPU Layer 0 (CUDA) Real-Hardware Probe Benchmarks

> 📌 **Scope & Status**: Standalone probe-bundle measurements (`mio-cuda-probe-bundle`) validating CUDA Driver API execution, `nvcc` PTX / `FORCE_NVRTC=1` compilation, MTTD V2 trace writer (`MIOTTD02`, class 5 GPU events), multi-GPU peer copy (including true NVLink P2P), and `linux-arm64` unified-memory behavior prior to scaling to flagship GPUs.
>
> 🔀 **Version Separation**: `v1`, `v2`, and `dc_v1` probe bundles use different `gemm_tiled_f32` implementations or expanded datacenter suites; numbers are grouped separately and must not be mixed directly.
>
> 🔒 **Artifact Policy**: Sanitized binary `.mttd` trace files (header + class descriptors + monotonic-tick event records, no hostnames/IPs/paths) are archived under `docs/benchmarks/cuda-layer0/` as raw evidence.

## 🖥️ 1. Test Matrix

| Machine | Arch / OS | Compute Cap | Memory | Driver / CUDA | Compiler | Bundle | Mode |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `1x RTX 5090` | `linux-amd64` | `sm_120` | `31.36 GiB` (`unified=0`) | `580.178.04` / `13.0` | `gcc 13.3.0` | `v1` | `nvcc` PTX |
| `2x RTX 5060 Ti` | `linux-amd64` | `sm_120` | `15.48 GiB/card` (`unified=0`) | `580.178.04` / `13.0` | `gcc 13.3.0` | `v1` | `nvcc` PTX |
| `1x RTX 3080` | `linux-amd64` | `sm_86` | `9.64 GiB` (`unified=0`) | `580.178.04` / `13.0` | `gcc 13.3.0` | `v2` | `nvcc` PTX & `FORCE_NVRTC=1` |
| `1x NVIDIA GB10` | `linux-arm64` | `sm_121` | `121.69 GiB` (`unified=1`) | `620.85.02` / `13.4` | `gcc 13.3.0` | `v2` + `CUevent` pool | `nvcc` PTX |
| `2x H200 NVL` | `linux-amd64` | `sm_90` | `139.79 GiB/card` (`unified=0`) | `610.57.04` / `13.3` | `gcc 13.3.0` | `v2` + `CUevent` pool | `nvcc` PTX |
| `1x NVIDIA B300 SXM6 AC` | `linux-amd64` | `sm_103` | `267.69 GiB` (`unified=0`) | `580.196.07` / `13.0` | `gcc 13.3.0` | `dc_v1` | `nvcc` PTX |
| `4x H200 NVL` (`SYS`) | `linux-amd64` | `sm_90` | `139.81 GiB/card` (`unified=0`) | `620.70.06` / `13.4` | `gcc 13.3.0` | `dc_v1` | `nvcc` PTX |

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
- `cuda/mio_gpu_cuda.c`: per-stream `CUevent` reuse pool (`2 * MAX_PENDING_TRACE_OPS = 128`, included in the `GB10` and `2x H200 NVL` runs below; `RTX 3080` table reflects pre-pool `v2` logs archived locally).
- `miofull.c` / `cuda/bench_cuda.c`: `size_t` allocation + `calloc` for `hC` to eliminate GCC 13 `aarch64` `-Werror=stringop-overflow=` false positive during `constprop`.

| Metric | `RTX 3080` (`v2`, PTX) | `RTX 3080` (`v2`, NVRTC) | `NVIDIA GB10` (`v2` + pool, PTX) | `2x H200 NVL` (`v2` + pool, PTX) |
| --- | ---: | ---: | ---: | ---: |
| Launch marginal (no MTTD, `1 -> 100`) | `2.15 us/pass` | `1.90 us/pass` | `1.62 us/pass` | `2.05 us/pass` |
| Launch marginal (with MTTD, `1 -> 100`) | `5.42 us/pass` (`+3.27`) | `4.89 us/pass` (`+3.00`) | `4.33 us/pass` (`+2.72`) | `8.30 us/pass` (`+6.25`) |
| Dual-stream pipeline (`4M x 20` rounds) | `3.296 / 3.270 ms` (`1.01x`) | `3.269 / 3.230 ms` (`1.01x`) | `7.143 / 7.856 ms` (`0.91x`) | `1.225 / 1.112 ms` (`1.10x`) |
| PINNED H2D DMA (`64 MiB`) | `2.729 ms` / `24.59 GB/s` | `2.726 ms` / `24.62 GB/s` | `1.143 ms` / `58.70 GB/s` | `1.191 ms` / `56.34 GB/s` |
| PINNED D2H DMA (`64 MiB`) | `2.553 ms` / `26.29 GB/s` | `2.553 ms` / `26.29 GB/s` | `1.133 ms` / `59.24 GB/s` | `1.230 ms` / `54.55 GB/s` |
| DEVICE SAXPY `16M` | `0.297 ms` / `678.91 GB/s` | `0.296 ms` / `679.53 GB/s` | `0.810 ms` / `248.47 GB/s` | `0.072 ms` / `2814.78 GB/s` |
| DEVICE SAXPY `64M` | `1.168 ms` / `689.76 GB/s` | `1.167 ms` / `690.03 GB/s` | `3.239 ms` / `248.65 GB/s` | `0.255 ms` / `3157.19 GB/s` |
| GEMM `naive` (`n=1024`) | `1.269 ms` / `1.692 TFLOPS` | `1.112 ms` / `1.931 TFLOPS` | `1.240 ms` / `1.732 TFLOPS` | `0.534 ms` / `4.021 TFLOPS` |
| GEMM `tiled` (`n=1024`, v2) | `0.382 ms` / `5.620 TFLOPS` | `0.334 ms` / `6.429 TFLOPS` | `0.370 ms` / `5.810 TFLOPS` | `0.121 ms` / `17.733 TFLOPS` |
| GEMM `naive` (`n=2048`) | `9.576 ms` / `1.794 TFLOPS` | `9.338 ms` / `1.840 TFLOPS` | `10.386 ms` / `1.654 TFLOPS` | `3.973 ms` / `4.324 TFLOPS` |
| GEMM `tiled` (`n=2048`, v2) | `2.685 ms` / `6.398 TFLOPS` | `2.651 ms` / `6.482 TFLOPS` | `2.639 ms` / `6.509 TFLOPS` | `0.803 ms` / `21.390 TFLOPS` |
| GEMM `max_rel_err` (16-point) | `0.000e+00` ✅ | `0.000e+00` ✅ | `0.000e+00` ✅ | `0.000e+00` ✅ |
| Peer self check (`can_peer` / `enable_peer` / copy) | `1 / 0 / rc=0` ✅ | `1 / 0 / rc=0` ✅ | `1 / 0 / rc=0` ✅ | `1 / 0 / rc=0` ✅ |
| MTTD V2 class 5 events (`cap=8192`) | `3636` ✅ | `3636` ✅ | `3636` ✅ | `3658` ✅ |

### 🔗 Multi-GPU NVLink P2P Probe (`2x H200 NVL`, `v2` + pool)

- Topology (`nvidia-smi topo -m`): `GPU0 <-> GPU1 = NV6`
- `can_peer(0->1)=1`, `enable_peer(0->1)=0` ✅
- `can_peer(1->0)=1`, `enable_peer(1->0)=0` ✅
- `copy_peer_async 0->1 (16 MiB)`: `rc=0` ✅, `0.157 ms`, `107.12 GB/s`
- `copy_peer_async 1->0 (16 MiB)`: `rc=0` ✅, `0.147 ms`, `114.03 GB/s`
- MTTD recorded `+22` extra events (`3636 -> 3658`): 10× `GPU_COPY_PEER` + 1× `GPU_CPU_SYNC` per direction.

## 🏢 4. dc_v1 Datacenter Probe Results (`B300 SXM6 AC` & `4x H200 NVL`, `nvcc` PTX)

Key additions in `dc_v1` (`mio-cuda-dc-probe-bundle`):
- Hardware attribute queries (`SMs`, `L2`, `bus-width`, `async_engines`, `max_smem/SM`) plus `ECC` / `MIG` / `PCIe` link telemetry.
- `sampled 1/16` MTTD launch marginal overhead check alongside full-MTTD timing (`cap=16384`).
- Large-buffer L2-bypass bandwidth sweep: `PINNED H2D/D2H` (`64 MiB` / `256 MiB` / `1 GiB`), `DEVICE D2D self` (`256 MiB` / `1 GiB`), `DEVICE SAXPY` (`16M` / `64M` / `256M` / `512M`).
- FP32 2D-tiled GEMM scaling up to `n=8192`, multi-GPU N×N `can_peer/enable_peer` matrix + large-packet / bidirectional full-duplex P2P, and optional `cuBLAS` reference ceiling (`FP32` / `TF32` / `FP16` / `BF16` via CUDA Events, including `n=16384` for `>=40 GiB` VRAM).

### ⚙️ Hardware & Execution Snapshot

- **`1x NVIDIA B300 SXM6 AC`**: `sm_103`, `148` SMs, `L2=126.5 MiB`, `bus=7680-bit`, `async_engines=4`, `max_smem/SM=228 KiB`, `275040 MiB` (`267.69 GiB` total, `267.08 GiB` free), `Intel(R) Xeon(R) 6776P` (`256` CPUs, `2` NUMA nodes), `PCIe Gen6 x16`, `P0`, `power.limit=1100.00 W` (idle `137.95 W`), `clocks.current.memory=3996 MHz`, `ECC Enabled`, `MIG Disabled`, `can_peer/enable_peer=1/0` ✅
- **`4x NVIDIA H200 NVL` (`SYS`)**: `sm_90`, `132` SMs/card, `L2=60.0 MiB`, `bus=6016-bit`, `async_engines=3`, `max_smem/SM=228 KiB`, `143771 MiB/card` (`139.81 GiB` total, `139.30 GiB` free on dev 0), `INTEL(R) XEON(R) PLATINUM 8592+` (`256` CPUs, `4` NUMA nodes), `PCIe Gen5 x16`, `P0`, `power.limit=600.00 W` (idle `~71–74 W`), `clocks.current.memory=3201 MHz`, `ECC Enabled`, `MIG Disabled`, no NVLink (`nvidia-smi topo -m`: all `SYS`) ✅

### 📈 Probe Measurements (`miofull_dc`)

| Metric | `1x NVIDIA B300 SXM6 AC` (`dc_v1`, PTX) | `4x H200 NVL` (`dc_v1`, `SYS`, PTX) |
| --- | ---: | ---: |
| Launch marginal (no MTTD, `1 -> 100`) | `3.05 us/pass` | `2.29 us/pass` |
| Launch marginal (`sampled 1/16`, `1 -> 100`) | `3.57 us/pass` (`+0.52`) | `2.50 us/pass` (`+0.22`) |
| Launch marginal (full MTTD, `1 -> 100`) | `10.36 us/pass` (`+7.31`) | `5.98 us/pass` (`+3.69`) |
| Dual-stream pipeline (`4M x 20` rounds) | `1.078 / 0.915 ms` (`1.18x`) | `1.092 / 0.951 ms` (`1.15x`) |
| PINNED H2D DMA (`64 MiB` / `256 MiB` / `1 GiB`) | `55.16` / `55.63` / `55.73 GB/s` | `55.24` / `55.49` / `55.55 GB/s` |
| PINNED D2H DMA (`64 MiB` / `256 MiB` / `1 GiB`) | `56.68` / `57.17` / `57.29 GB/s` | `56.64` / `56.89` / `56.94 GB/s` |
| DEVICE D2D self (`256 MiB` / `1 GiB`, r+w) | `5706.34` / `6326.32 GB/s` | `3708.49` / `3896.18 GB/s` |
| DEVICE SAXPY (`16M` / `64M` / `256M` / `512M`) | `3219.77` / `3716.46` / `3899.97` / `3963.96 GB/s` | `2780.75` / `3110.37` / `3241.14` / `3206.48 GB/s` |
| GEMM `naive` (`n=1024` / `n=2048`) | `0.421 ms` (`5.096`) / `3.117 ms` (`5.511 TFLOPS`) | `0.534 ms` (`4.021`) / `3.972 ms` (`4.325 TFLOPS`) |
| GEMM `tiled` (`n=1024` / `n=2048`, 64×64) | `0.111 ms` (`19.339`) / `0.609 ms` (`28.208 TFLOPS`) | `0.118 ms` (`18.229`) / `0.798 ms` (`21.517 TFLOPS`) |
| GEMM `tiled` (`n=4096` / `n=8192`, 64×64) | `4.612 ms` (`29.799`) / `36.285 ms` (`30.302 TFLOPS`) | `5.959 ms` (`23.065`) / `46.013 ms` (`23.895 TFLOPS`) |
| GEMM `max_rel_err` (16-point) | `0.000e+00` ✅ | `0.000e+00` ✅ |
| MTTD V2 class 5 events (`cap=16384`) | `3780` (`1.3M`) ✅ | `4026` (`1.3M`) ✅ |

### 🔗 Multi-GPU `SYS` P2P Matrix & Full-Duplex Sweep (`4x H200 NVL`, `dc_v1`)

- Topology (`nvidia-smi topo -m`): all `GPUi <-> GPUj = SYS` (no NVLink bridge; 4 NUMA nodes).
- 4×4 `can_peer / enable_peer` matrix: **all off-diagonal pairs `1/0` ✅**.
- Unidirectional P2P (`GPU0 <-> GPU1`): `16 MiB` `33.40 / 33.46 GB/s`, `256 MiB` `32.34 / 32.44 GB/s`, `1 GiB` `32.58 / 32.52 GB/s`.
- Unidirectional P2P (`GPU0 <-> GPU2`): `16 MiB` `30.43 / 30.51 GB/s`, `256 MiB` `28.98 / 29.01 GB/s`, `1 GiB` `29.19 / 29.51 GB/s`.
- Unidirectional P2P (`GPU0 <-> GPU3`): `16 MiB` `30.28 / 30.30 GB/s`, `256 MiB` `29.19 / 29.00 GB/s`, `1 GiB` `29.27 / 29.29 GB/s`.
- Bidirectional full-duplex (`GPU0 <-> GPU1`): `256 MiB` `8.294 ms` **`64.73 GB/s`** agg (`32.36 GB/s/dir`); `1 GiB` `33.822 ms` **`63.49 GB/s`** agg (`31.75 GB/s/dir`).

### 🎯 Optional `cuBLAS` Reference Ceiling (CUDA Events)

| Matrix / GPU | `FP32` | `TF32` | `FP16` | `BF16` |
| --- | ---: | ---: | ---: | ---: |
| `B300` `n=4096` | `2.104 ms` (`65.32 TFLOPS`) | `0.153 ms` (`896.73 TFLOPS`) | `0.075 ms` (`1825.86 TFLOPS`) | `0.075 ms` (`1822.99 TFLOPS`) |
| `B300` `n=8192` | `16.090 ms` (`68.33 TFLOPS`) | `0.996 ms` (`1104.35 TFLOPS`) | `0.492 ms` (`2233.20 TFLOPS`) | `0.492 ms` (`2235.49 TFLOPS`) |
| `B300` `n=16384` | — | — | `3.934 ms` (`2236.10 TFLOPS`) | `3.934 ms` (`2236.16 TFLOPS`) |
| `H200` `n=4096` | `2.970 ms` (`46.28 TFLOPS`) | `0.358 ms` (`383.61 TFLOPS`) | `0.176 ms` (`780.92 TFLOPS`) | `0.177 ms` (`777.81 TFLOPS`) |
| `H200` `n=8192` | `23.707 ms` (`46.38 TFLOPS`) | `2.682 ms` (`409.96 TFLOPS`) | `1.368 ms` (`803.75 TFLOPS`) | `1.367 ms` (`804.07 TFLOPS`) |
| `H200` `n=16384` | — | — | `10.717 ms` (`820.78 TFLOPS`) | `10.710 ms` (`821.33 TFLOPS`) |

## 🧠 5. Key Engineering Findings

1. **`linux-arm64` + unified memory (`GB10`)**: `MIOTTD02` writer and per-record checksum verification pass cleanly on `aarch64`. `unified=1` reports `121.69 GiB` via CUDA Driver API even though `nvidia-smi` reports `memory.total [MiB] = [N/A]`; tooling must not assume `nvidia-smi` always prints a numeric VRAM value.
2. **GCC 13 `aarch64` portability**: Computing `int64_t bytes` then casting to `size_t` for `malloc` before a zeroing loop triggered `-Werror=stringop-overflow=` under `constprop`; switching to `size_t` + `calloc` resolves it cleanly.
3. **MTTD hot-path bottleneck & sampling win**: Deferring checksums and adding a `CUevent` reuse pool removed allocation overhead, leaving `~2.72–3.19 us/pass` on consumer/integrated GPUs, **`+3.69–6.25 us/pass` on `H200 NVL`**, and **`+7.31 us/pass` on `B300 SXM6 AC`** (`3.05 -> 10.36 us/pass`). Enabling **`sampled 1/16`** tracing dropped marginal overhead by **~14x on `B300`** (`+7.31 -> +0.52 us/pass`) and **~16.8x on `H200 NVL`** (`+3.69 -> +0.22 us/pass`), confirming production tracing should sample or use chained single-`CUevent` timing.
4. **Unified-memory dual-stream behavior**: On `GB10`, `4M x 20` dual-stream event pipelining measured `0.91x` vs serial (`7.856 ms` vs `7.143 ms`), consistent with a single shared `~248 GB/s` memory bus saturated by one stream while adding cross-stream event overhead.
5. **NVLink (`NV6`) vs `SYS` P2P on `H200 NVL`**: With `NV6` NVLink (`2x H200 NVL`, `v2`), `16 MiB` async peer copy hits **`107.12 / 114.03 GB/s`**. Without NVLink (`4x H200 NVL`, `dc_v1`, 4-NUMA `SYS`), all 4×4 pairs still report `can_peer=1 / enable_peer=0` ✅, but unidirectional P2P drops **~3.3–3.5×** to **`~29.0–33.5 GB/s`** across `16 MiB`–`1 GiB`, while full-duplex `0<->1` scales cleanly to **`64.73 GB/s`** (`256 MiB`) / **`63.49 GB/s`** (`1 GiB`) aggregate.
6. **Datacenter L2-bypass & Tensor Core headroom (`B300` vs `H200`)**: Extending `SAXPY` to `512M` saturates at `3963.96 GB/s` (`B300`) and `3206.48 GB/s` (`H200`), while `1 GiB` D2D self-copy reaches **`6326.32 GB/s`** vs **`3896.18 GB/s`**. The custom FP32 2D-tiled `64x64` kernel (`n=8192`) hits **`30.302 TFLOPS`** on `B300` (`~44.3%` of `cuBLAS FP32` `68.33 TFLOPS`) and **`23.895 TFLOPS`** on `H200` (`~51.5%` of `cuBLAS FP32` `46.38 TFLOPS`), while `B300` leads `H200` by **~2.7×** on `cuBLAS TF32` / `FP16` / `BF16`.

## 🗂️ 6. Raw Evidence

| Machine | Bundle | Mode | ✅ MTTD Evidence (`MIOTTD02`) |
| --- | --- | --- | --- |
| `1x RTX 5090` | `v1` | PTX | [`probe_20261221_084703.mttd`](benchmarks/cuda-layer0/probe_20261221_084703.mttd) |
| `2x RTX 5060 Ti` | `v1` | PTX | [`probe_20261221_085623.mttd`](benchmarks/cuda-layer0/probe_20261221_085623.mttd) |
| `1x RTX 3080` | `v2` | PTX | [`probe_20261221_180155.mttd`](benchmarks/cuda-layer0/probe_20261221_180155.mttd) |
| `1x RTX 3080` | `v2` | NVRTC | [`probe_20261221_180156.mttd`](benchmarks/cuda-layer0/probe_20261221_180156.mttd) |
| `1x NVIDIA GB10` | `v2` + pool | PTX | [`probe_20261221_091330.mttd`](benchmarks/cuda-layer0/probe_20261221_091330.mttd) |
| `2x H200 NVL` (`NV6`) | `v2` + pool | PTX | [`probe_20261221_092630.mttd`](benchmarks/cuda-layer0/probe_20261221_092630.mttd) |
| `1x NVIDIA B300 SXM6 AC` | `dc_v1` | PTX | [`probe_20261221_093536.mttd`](benchmarks/cuda-layer0/probe_20261221_093536.mttd) |
| `4x H200 NVL` (`SYS`) | `dc_v1` | PTX | [`probe_20261221_094306.mttd`](benchmarks/cuda-layer0/probe_20261221_094306.mttd) |
