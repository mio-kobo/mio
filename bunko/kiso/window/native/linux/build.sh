#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
OUT="${1:-$DIR/build}"
mkdir -p "$OUT"

CFLAGS=(
  -O2
  -fPIC
  -Wall -Wextra -Werror
  -I"$DIR/../../include"
)

cc "${CFLAGS[@]}" \
  -c "$DIR/mio_window_linux.c" \
  -o "$OUT/mio_window_linux.o"
ar rcs "$OUT/libmio_window_linux.a" "$OUT/mio_window_linux.o"

echo "Built: $OUT/libmio_window_linux.a"
