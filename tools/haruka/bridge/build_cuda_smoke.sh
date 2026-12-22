#!/usr/bin/env bash
set -euo pipefail

# Haruka CUDA C ABI bridge 构建与冒烟测试脚本（Linux x86-64 + nvcc）
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUILD_DIR="${SCRIPT_DIR}/.build_cuda"
mkdir -p "${BUILD_DIR}"

if ! command -v nvcc >/dev/null 2>&1; then
  echo "nvcc not found in PATH; skipping CUDA smoke build (CPU fallback active)" >&2
  exit 2
fi

# 支持通过 CUDA_ARCH 覆盖目标架构，默认使用 native（或兼容 sm_80/sm_86）
NVCC_ARCH="${CUDA_ARCH:-native}"

echo "[haruka-cuda] nvcc=$(command -v nvcc) arch=${NVCC_ARCH}"

# 1. 构建 C ABI 动态库 libharuka_cuda_bridge.so
nvcc -O3 -std=c++17 -arch="${NVCC_ARCH}" -Xcompiler -fPIC \
  -shared \
  -I"${SCRIPT_DIR}" \
  -o "${BUILD_DIR}/libharuka_cuda_bridge.so" \
  "${SCRIPT_DIR}/haruka_cuda_bridge.cu"

# 2. 构建并运行冒烟测试可执行文件
nvcc -O3 -std=c++17 -arch="${NVCC_ARCH}" \
  -DHARUKA_CUDA_SMOKE_MAIN \
  -I"${SCRIPT_DIR}" \
  -o "${BUILD_DIR}/haruka_cuda_smoke" \
  "${SCRIPT_DIR}/haruka_cuda_bridge.cu"

"${BUILD_DIR}/haruka_cuda_smoke"
