#!/usr/bin/env bash
set -euo pipefail

HARUKA_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$HARUKA_DIR/../.." && pwd)"
BUILD_DIR="$REPO_ROOT/build/haruka"
mkdir -p "$BUILD_DIR" "$BUILD_DIR/tmp"
export TMPDIR="$BUILD_DIR/tmp"

cd "$HARUKA_DIR"

if xcrun metal -fsyntax-only Shaders/SuperoptKernel.metal >/dev/null 2>&1; then
  echo "[Build] Metal shader 静态语法校验通过"
else
  echo "[Build] 未安装离线 Metal Toolchain，将在运行时通过 MTLDevice.makeLibrary(source:) 编译 MSL"
fi

echo "[Build] 编译 Haruka Swift 主控（输出至 $BUILD_DIR/haruka，零第三方依赖）..."
swiftc -O \
  -module-cache-path "$BUILD_DIR/module-cache" \
  Sources/ISA.swift \
  Sources/Targets.swift \
  Sources/Canonicalizer.swift \
  Sources/Cache.swift \
  Sources/TaskLoader.swift \
  Sources/Verifier.swift \
  Sources/Benchmark.swift \
  Sources/main.swift \
  -framework Metal \
  -framework Foundation \
  -o "$BUILD_DIR/haruka"

echo "[Run] 启动 Haruka 三段式超优化闭环..."
echo ""
exec "$BUILD_DIR/haruka" "$@"
