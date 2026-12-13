#!/usr/bin/env bash
CI_MODULE=kiso/encoding/mttd
source "$(dirname "$0")/../../../../scripts/ci/common.sh"
ci_module() {
  ci_native_and_crosscheck native bunko/kiso/encoding/mttd independent \
    "$PYTHON" tests/runtime-flight-recorder/format/verify.py --mio "$MIO_CI_MIO"
}
ci_main "$@"
