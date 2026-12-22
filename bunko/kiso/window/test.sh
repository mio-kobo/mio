#!/usr/bin/env bash
CI_MODULE=kiso/window
source "$(dirname "$0")/../../../scripts/ci/common.sh"
ci_module() {
  ci_check command native bash bunko/kiso/window/native/macos/test.sh \
    "$MIO_CI_MIO" "$CI_ROOT/bunko" "$MIO_CI_MODULE_DIR/window-abi"
}
ci_main "$@"
