#!/usr/bin/env bash
CI_MODULE=kiso/encoding/mttd
source "$(dirname "$0")/../../../../scripts/ci/common.sh"
ci_module() {
  local v1=0 v2=0
  ci_native_and_crosscheck native bunko/kiso/encoding/mttd independent \
    "$PYTHON" tests/runtime-flight-recorder/format/verify.py --mio "$MIO_CI_MIO" || v1=$?
  ci_check command v2-geometry "$PYTHON" tests/runtime-flight-recorder/geometry/verify.py --mio "$MIO_CI_MIO" || v2=$?
  if (( v1 > v2 )); then return "$v1"; fi
  return "$v2"
}
ci_main "$@"
