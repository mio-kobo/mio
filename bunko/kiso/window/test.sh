#!/usr/bin/env bash
CI_MODULE=kiso/window
source "$(dirname "$0")/../../../scripts/ci/common.sh"
ci_module() {
  bash bunko/kiso/window/native/macos/build.sh
}
ci_main "$@"
