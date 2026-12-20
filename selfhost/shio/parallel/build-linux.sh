#!/usr/bin/env bash
# Build the Linux x86-64 CLI with the in-process parser. Mio resolves imports
# before lowering, so a runtime branch alone cannot isolate thread natives.
set -euo pipefail
cd "$(dirname "$0")/../../.."
mkdir -p build
stage=$(mktemp -d build/shio-cli.XXXXXXXX)
trap 'rm -rf "$stage"' EXIT
cp selfhost/cli/*.mio "$stage/"
cp selfhost/shio/parallel/driver/driver.mio "$stage/worker_driver.mio"
"${MIO:-mio}" build "$stage" --bunko-root bunko --target=linux-amd64 -o "${1:-build/mio-linux-amd64}"
