#!/usr/bin/env bash
# 使用独立暂存目录构建带进程内 Shio 并行解析器的实验性 CLI。
# Mio 在 lowering 之前解析 import，因此必须在构建期通过替换 worker_driver.mio 隔离线程原生函数。
set -euo pipefail

if [[ $# -lt 1 || $# -gt 2 ]]; then
    echo "usage: $0 <darwin-arm64|linux-arm64|linux-amd64|windows-amd64|windows-arm64> [output]" >&2
    exit 2
fi

target="$1"
case "$target" in
    darwin-arm64|linux-arm64|linux-amd64)
        default_output="build/mio-${target}"
        ;;
    windows-amd64|windows-arm64)
        default_output="build/mio-${target}.exe"
        ;;
    *)
        echo "unsupported Shio worker target: ${target}" >&2
        exit 2
        ;;
esac

output="${2:-$default_output}"
cd "$(dirname "$0")/../../.."
mkdir -p build
stage=$(mktemp -d build/shio-cli.XXXXXXXX)
trap 'rm -rf "$stage"' EXIT
cp selfhost/cli/*.mio "$stage/"
cp selfhost/shio/parallel/driver/driver.mio "$stage/worker_driver.mio"
if [[ "$target" == darwin-arm64 ]]; then
    cp selfhost/shio/parallel/driver/darwin_test_driver.mio "$stage/test_driver.mio"
fi
"${MIO:-mio}" build "$stage" --bunko-root bunko --target="$target" -o "$output"
