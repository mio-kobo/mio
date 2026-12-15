#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
VERSION="$(tr -d '[:space:]' < "$REPO_ROOT/VERSION" 2>/dev/null || echo "2.2.0")"
OUTPUT_APP="$REPO_ROOT/build/Mio.app"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --output)
      OUTPUT_APP="$2"
      shift 2
      ;;
    --version)
      VERSION="$2"
      shift 2
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

ICON_DIR="$REPO_ROOT/assets/icons"
APP_ICON_PNG="$ICON_DIR/app-icon.png"
MIO_FILE_PNG="$ICON_DIR/mio-file.png"
MOCHI_FILE_PNG="$ICON_DIR/mochi-file.png"

for f in "$APP_ICON_PNG" "$MIO_FILE_PNG" "$MOCHI_FILE_PNG"; do
  if [[ ! -f "$f" ]]; then
    echo "Missing required icon: $f" >&2
    exit 1
  fi
done

WORK_DIR="$(mktemp -d)"
trap 'rm -rf "$WORK_DIR"' EXIT

make_icns() {
  local src_png="$1"
  local out_icns="$2"
  local iconset="$WORK_DIR/$(basename "$out_icns" .icns).iconset"
  mkdir -p "$iconset"

  sips -s format png -z 16 16     "$src_png" --out "$iconset/icp4.png" >/dev/null
  sips -s format png -z 32 32     "$src_png" --out "$iconset/icp5.png" >/dev/null
  sips -s format png -z 64 64     "$src_png" --out "$iconset/icp6.png" >/dev/null
  sips -s format png -z 128 128   "$src_png" --out "$iconset/ic07.png" >/dev/null
  sips -s format png -z 256 256   "$src_png" --out "$iconset/ic08.png" >/dev/null
  sips -s format png -z 512 512   "$src_png" --out "$iconset/ic09.png" >/dev/null
  sips -s format png -z 1024 1024 "$src_png" --out "$iconset/ic10.png" >/dev/null

  python3 - "$iconset" "$out_icns" << 'PY'
import os, struct, sys

iconset, out_icns = sys.argv[1], sys.argv[2]
chunks = []
for code in ("icp4", "icp5", "icp6", "ic07", "ic08", "ic09", "ic10"):
    data = open(os.path.join(iconset, f"{code}.png"), "rb").read()
    chunks.append(code.encode("ascii") + struct.pack(">I", 8 + len(data)) + data)
body = b"".join(chunks)
with open(out_icns, "wb") as f:
    f.write(b"icns" + struct.pack(">I", 8 + len(body)) + body)
PY
}

rm -rf "$OUTPUT_APP"
mkdir -p "$OUTPUT_APP/Contents/MacOS" "$OUTPUT_APP/Contents/Resources"

make_icns "$APP_ICON_PNG"   "$OUTPUT_APP/Contents/Resources/Mio.icns"
make_icns "$MIO_FILE_PNG"   "$OUTPUT_APP/Contents/Resources/mio-file.icns"
make_icns "$MOCHI_FILE_PNG" "$OUTPUT_APP/Contents/Resources/mochi-file.icns"

printf 'APPL????' > "$OUTPUT_APP/Contents/PkgInfo"

cat > "$OUTPUT_APP/Contents/MacOS/mio-launcher" << 'EOF'
#!/usr/bin/env bash
if [[ $# -gt 0 ]] && [[ -d "/Applications/Visual Studio Code.app" ]]; then
  open -a "Visual Studio Code" "$@"
fi
EOF
chmod +x "$OUTPUT_APP/Contents/MacOS/mio-launcher"

cat > "$OUTPUT_APP/Contents/Info.plist" << EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>en</string>
  <key>CFBundleDisplayName</key>
  <string>Mio</string>
  <key>CFBundleExecutable</key>
  <string>mio-launcher</string>
  <key>CFBundleIconFile</key>
  <string>Mio</string>
  <key>CFBundleIdentifier</key>
  <string>cc.kaelexvp.mio</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>Mio</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>${VERSION}</string>
  <key>CFBundleVersion</key>
  <string>${VERSION}</string>
  <key>LSMinimumSystemVersion</key>
  <string>12.0</string>
  <key>LSUIElement</key>
  <true/>
  <key>CFBundleDocumentTypes</key>
  <array>
    <dict>
      <key>CFBundleTypeName</key>
      <string>Mio Source File</string>
      <key>CFBundleTypeRole</key>
      <string>Editor</string>
      <key>CFBundleTypeIconFile</key>
      <string>mio-file</string>
      <key>LSHandlerRank</key>
      <string>Default</string>
      <key>LSItemContentTypes</key>
      <array>
        <string>cc.kaelexvp.mio.source</string>
      </array>
    </dict>
    <dict>
      <key>CFBundleTypeName</key>
      <string>Mochi Bytecode</string>
      <key>CFBundleTypeRole</key>
      <string>Viewer</string>
      <key>CFBundleTypeIconFile</key>
      <string>mochi-file</string>
      <key>LSHandlerRank</key>
      <string>Default</string>
      <key>LSItemContentTypes</key>
      <array>
        <string>cc.kaelexvp.mio.mochi</string>
      </array>
    </dict>
  </array>
  <key>UTExportedTypeDeclarations</key>
  <array>
    <dict>
      <key>UTTypeConformsTo</key>
      <array>
        <string>public.source-code</string>
        <string>public.plain-text</string>
      </array>
      <key>UTTypeDescription</key>
      <string>Mio Source File</string>
      <key>UTTypeIconFile</key>
      <string>mio-file</string>
      <key>UTTypeIdentifier</key>
      <string>cc.kaelexvp.mio.source</string>
      <key>UTTypeTagSpecification</key>
      <dict>
        <key>public.filename-extension</key>
        <array>
          <string>mio</string>
        </array>
        <key>public.mime-type</key>
        <array>
          <string>text/x-mio</string>
        </array>
      </dict>
    </dict>
    <dict>
      <key>UTTypeConformsTo</key>
      <array>
        <string>public.data</string>
      </array>
      <key>UTTypeDescription</key>
      <string>Mochi Bytecode</string>
      <key>UTTypeIconFile</key>
      <string>mochi-file</string>
      <key>UTTypeIdentifier</key>
      <string>cc.kaelexvp.mio.mochi</string>
      <key>UTTypeTagSpecification</key>
      <dict>
        <key>public.filename-extension</key>
        <array>
          <string>mochi</string>
        </array>
        <key>public.mime-type</key>
        <array>
          <string>application/x-mochi</string>
        </array>
      </dict>
    </dict>
  </array>
</dict>
</plist>
EOF

plutil -lint "$OUTPUT_APP/Contents/Info.plist"
echo "Built $OUTPUT_APP"
