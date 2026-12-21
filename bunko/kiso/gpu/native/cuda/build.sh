#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
OUT="$DIR/build"
mkdir -p "$OUT"

CC="${CC:-gcc}"
AR="${AR:-ar}"

"$CC" \
  -std=c11 \
  -O2 \
  -Wall -Wextra -Werror \
  -fPIC \
  -I"$DIR/../include" \
  -c "$DIR/mio_gpu_cuda.c" \
  -o "$OUT/mio_gpu_cuda.o"

"$AR" rcs "$OUT/libmio_gpu_cuda.a" "$OUT/mio_gpu_cuda.o"

echo "Built: $OUT/mio_gpu_cuda.o"
echo "Built: $OUT/libmio_gpu_cuda.a"
