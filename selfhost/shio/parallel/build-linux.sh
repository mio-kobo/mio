#!/usr/bin/env bash
# 兼容包装：转发到通用构建脚本 build-workers.sh。
set -euo pipefail
exec "$(dirname "$0")/build-workers.sh" linux-amd64 "${1:-build/mio-linux-amd64}"
