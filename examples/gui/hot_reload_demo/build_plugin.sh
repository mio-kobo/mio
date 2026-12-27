#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"

MIO_BIN="${MIO_BIN:-/tmp/mio-v2.3-build/mio-v2.3}"
BUNKO_ROOT="${BUNKO_ROOT:-${REPO_ROOT}/bunko}"
PLUGIN_SRC="${PLUGIN_SRC:-${SCRIPT_DIR}/ui_plugin.mio}"
OUT_DYLIB="${OUT_DYLIB:-/tmp/mio_hot_ui.dylib}"
GEN_FILE="${GEN_FILE:-/tmp/mio_hot_ui.gen}"

TMP_DYLIB="${OUT_DYLIB%.dylib}.tmp.$$.dylib"
TMP_GEN="${GEN_FILE}.tmp.$$"

cleanup() {
  rm -f "${TMP_DYLIB}" "${TMP_GEN}"
}
trap cleanup EXIT

# 1. 编译纯标量无状态 UI 插件 dylib（先写临时文件，避免 Host 读到半成品）
"${MIO_BIN}" build --kind dylib "${PLUGIN_SRC}" \
  --bunko-root "${BUNKO_ROOT}" \
  --export ui_version=mio_ui_version \
  --export ui_bg_color=mio_ui_bg_color \
  --export ui_panel_color=mio_ui_panel_color \
  --export ui_accent_color=mio_ui_accent_color \
  --export ui_on_click=mio_ui_on_click \
  --export ui_layout_value=mio_ui_layout_value \
  -o "${TMP_DYLIB}"

# 2. 原子替换目标 dylib
mv -f "${TMP_DYLIB}" "${OUT_DYLIB}"

# 3. 原子递增版本号文件，通知长驻 Host 触发热重载
NEXT_GEN=1
if [[ -f "${GEN_FILE}" ]]; then
  CURRENT_GEN="$(tr -d '[:space:]' < "${GEN_FILE}")"
  if [[ "${CURRENT_GEN}" =~ ^[0-9]+$ ]]; then
    NEXT_GEN="$((CURRENT_GEN + 1))"
  fi
fi
printf '%s\n' "${NEXT_GEN}" > "${TMP_GEN}"
mv -f "${TMP_GEN}" "${GEN_FILE}"

echo "[hot-reload] built ${OUT_DYLIB} (gen=${NEXT_GEN})"
