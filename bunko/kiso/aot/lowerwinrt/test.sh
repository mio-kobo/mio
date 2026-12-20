#!/usr/bin/env bash
CI_MODULE=kiso/aot/lowerwinrt
source "$(dirname "$0")/../../../../scripts/ci/common.sh"
ci_module() {
  ci_native native bunko/kiso/aot/lowerwinrt
}
ci_main "$@"
