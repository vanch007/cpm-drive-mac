#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP="$ROOT/MLXLocalSkydive.app"
BUILD_TMP="$(mktemp -d)"
trap 'rm -rf "$BUILD_TMP"' EXIT

echo "[1/4] Preparing macOS .app bundle layout..."
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$ROOT/hud/Info.plist" "$APP/Contents/Info.plist"

echo "[2/4] Generating Dark-Mode Retina AppIcon.icns..."
swiftc "$ROOT/hud/Sources/AppIconGen.swift" -o "$BUILD_TMP/icon_gen" -framework AppKit
"$BUILD_TMP/icon_gen" "$BUILD_TMP/AppIcon.iconset"
iconutil -c icns "$BUILD_TMP/AppIcon.iconset" -o "$APP/Contents/Resources/AppIcon.icns"

echo "[3/5] Compiling native Swift/AppKit HUD + Overlay + SessionComet binary..."
swiftc \
  "$ROOT/hud/Sources/BackendClient.swift" \
  "$ROOT/hud/Sources/SystemAudioCapture.swift" \
  "$ROOT/hud/Sources/DuplexAudioEngine.swift" \
  "$ROOT/hud/Sources/OverlayWindow.swift" \
  "$ROOT/hud/Sources/SessionComet.swift" \
  "$ROOT/hud/Sources/OrbView.swift" \
  "$ROOT/hud/Sources/HUDWindow.swift" \
  "$ROOT/hud/Sources/main.swift" \
  -o "$APP/Contents/MacOS/MLXLocalSkydive" \
  -framework AppKit \
  -framework AVFoundation \
  -framework ScreenCaptureKit \
  -framework CoreMedia \
  -framework CoreImage \
  -framework CoreVideo \
  -framework ImageIO \
  -framework UniformTypeIdentifiers \
  -framework QuartzCore \
  -framework WebKit \
  -framework Foundation \
  -O

echo "[4/5] Compiling Dual-AX & Clipboard snapshot helper CLI..."
swiftc \
  "$ROOT/hud/Sources/AXClipboardHelper.swift" \
  -o "$ROOT/scripts/skydive-ax-helper" \
  -framework AppKit \
  -framework ApplicationServices \
  -framework Foundation \
  -O
chmod +x "$ROOT/scripts/skydive-ax-helper"

echo "[5/5] Signing MLXLocalSkydive.app with stable identity..."
chmod +x "$ROOT/scripts/run_engine.sh"
SIGN_ID="$(security find-identity -v -p codesigning 2>/dev/null | awk -F'"' '/Apple Development/{print $2; exit}' || true)"
if [[ -n "$SIGN_ID" ]]; then
  echo "  -> Using certificate: $SIGN_ID"
  codesign --force --deep --sign "$SIGN_ID" "$APP" || {
    echo "  -> Cert signing failed, falling back to ad-hoc"
    codesign --force --deep --sign - "$APP"
  }
else
  echo "  -> No Apple Development cert found, using ad-hoc signature"
  codesign --force --deep --sign - "$APP"
fi
echo "[OK] Built $APP"
