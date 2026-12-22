#!/usr/bin/env bash
set -euo pipefail

dir="$(cd "$(dirname "$0")" && pwd)"
mio="$1"
bunko="$2"
out="$3"

bash "$dir/build.sh" "$out"
"$mio" build "$dir/abi_smoke.mio" --bunko-root "$bunko" \
  --link "$out/libmio_window_macos.a" --link "$out/libmio_gfx_metal.a" \
  -framework AppKit -framework CoreGraphics -framework CoreText -framework QuartzCore -framework Metal \
  -o "$out/abi-smoke"
"$out/abi-smoke"
