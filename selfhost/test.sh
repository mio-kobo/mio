#!/usr/bin/env bash
CI_MODULE=selfhost
source "$(dirname "$0")/../scripts/ci/common.sh"
ci_module() {
  local native_result=0 cache_result=0
  ci_native_and_crosscheck selfhost-native selfhost/... native-lsp-protocol \
    "$PYTHON" tests/lsp/protocol.py --native "$MIO_CI_MIO" || native_result=$?
  ci_check command shio-cache-cli "$PYTHON" tests/shio/cache.py --native "$MIO_CI_MIO" || cache_result=$?
  if (( native_result > cache_result )); then return "$native_result"; fi
  return "$cache_result"
}
ci_main "$@"
