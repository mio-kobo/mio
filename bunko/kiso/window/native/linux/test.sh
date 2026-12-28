#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
OUT="${1:-$DIR/build}"

bash "$DIR/build.sh" "$OUT"

cc -O2 -Wall -Wextra -Werror -I"$DIR/../../include" \
  "$DIR/smoke_linux.c" "$OUT/libmio_window_linux.a" -lX11 \
  -o "$OUT/smoke_linux"

if [[ -n "${DISPLAY:-}" ]]; then
  "$OUT/smoke_linux"
elif command -v xvfb-run >/dev/null 2>&1; then
  xvfb-run -a "$OUT/smoke_linux"
else
  echo "SKIP: no DISPLAY and xvfb-run not installed (build and link succeeded)"
fi
