#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
OUT="${1:-$DIR/build}"
mkdir -p "$OUT"

CFLAGS=(
  -arch arm64
  -mmacosx-version-min=11.0
  -O2
  -fobjc-arc
  -Wall -Wextra -Werror
  -I"$DIR/../../include"
)

xcrun --sdk macosx clang "${CFLAGS[@]}" \
  -c "$DIR/mio_window_macos.m" \
  -o "$OUT/mio_window_macos.o"
xcrun --sdk macosx ar rcs "$OUT/libmio_window_macos.a" "$OUT/mio_window_macos.o"

xcrun --sdk macosx clang "${CFLAGS[@]}" \
  -c "$DIR/mio_gfx_metal.m" \
  -o "$OUT/mio_gfx_metal.o"
xcrun --sdk macosx ar rcs "$OUT/libmio_gfx_metal.a" "$OUT/mio_gfx_metal.o"

echo "Built: $OUT/libmio_window_macos.a"
echo "Built: $OUT/libmio_gfx_metal.a"
