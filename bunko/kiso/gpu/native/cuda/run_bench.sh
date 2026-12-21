#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
OUT="$DIR/build"
mkdir -p "$OUT"

if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv
else
  echo "ERROR: nvidia-smi not found (not running on an NVIDIA Linux host?)" >&2
  exit 1
fi

bash "$DIR/build.sh"

CC="${CC:-gcc}"
"$CC" -std=c11 -O2 -Wall -Wextra -Werror \
  -I"$DIR/../include" \
  "$DIR/bench_cuda.c" \
  "$OUT/libmio_gpu_cuda.a" \
  -ldl -lm \
  -o "$OUT/bench_cuda"

KERNEL_INPUT="$DIR/kernels/bench_kernels.cu"
if command -v nvcc >/dev/null 2>&1; then
  nvcc -O3 -ptx "$DIR/kernels/bench_kernels.cu" -o "$OUT/bench_kernels.ptx"
  KERNEL_INPUT="$OUT/bench_kernels.ptx"
  echo "Compiled PTX with nvcc: $KERNEL_INPUT"
else
  echo "nvcc not found; using NVRTC dynamic compile via libnvrtc.so"
fi

"$OUT/bench_cuda" "$KERNEL_INPUT"
