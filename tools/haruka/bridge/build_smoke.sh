#!/usr/bin/env bash
set -euo pipefail

BRIDGE_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$BRIDGE_DIR/../../.." && pwd)"
BUILD_DIR="$REPO_ROOT/build/haruka"
mkdir -p "$BUILD_DIR" "$BUILD_DIR/tmp"
export TMPDIR="$BUILD_DIR/tmp"

# 编译薄 C ABI 动态库（可供后续 Mio FFI/dlsym 或 C 调用）
clang -O2 -arch arm64 -dynamiclib -fobjc-arc \
  "$BRIDGE_DIR/haruka_metal_bridge.m" \
  -I"$BRIDGE_DIR" \
  -framework Metal \
  -framework Foundation \
  -o "$BUILD_DIR/libharuka_metal_bridge.dylib"

# 编译并运行最小 smoke test
clang -O2 -arch arm64 \
  "$BRIDGE_DIR/smoke_test.c" \
  "$BUILD_DIR/libharuka_metal_bridge.dylib" \
  -I"$BRIDGE_DIR" \
  -Wl,-rpath,"$BUILD_DIR" \
  -o "$BUILD_DIR/haruka_metal_smoke"

HARUKA_METAL_SHADER_PATH="$REPO_ROOT/tools/haruka/Shaders/SuperoptKernel.metal" \
  "$BUILD_DIR/haruka_metal_smoke"
