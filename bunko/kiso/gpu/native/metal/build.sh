#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
OUT="$DIR/build"
mkdir -p "$OUT"

xcrun --sdk macosx clang \
  -arch arm64 \
  -mmacosx-version-min=11.0 \
  -O2 \
  -fobjc-arc \
  -Wall -Wextra \
  -I"$DIR/../include" \
  -c "$DIR/mio_gpu_metal.m" \
  -o "$OUT/mio_gpu_metal.o"

xcrun --sdk macosx ar rcs "$OUT/libmio_gpu_metal.a" "$OUT/mio_gpu_metal.o"

echo "Built: $OUT/mio_gpu_metal.o"
echo "Built: $OUT/libmio_gpu_metal.a"
