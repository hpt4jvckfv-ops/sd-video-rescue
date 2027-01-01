#!/bin/bash
# Build a self-contained Apple Silicon .app.
# Build-time prerequisites: brew install ffmpeg ddrescue dylibbundler
# Python 3.10+, Xcode command line tools, and network for PyInstaller are needed.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

VERSION="0.2.0"
MIN_MACOS="13.0"

if [ "$(uname -s)" != "Darwin" ]; then
  echo "This build script must run on macOS." >&2
  exit 1
fi
if [ "$(uname -m)" != "arm64" ]; then
  echo "WARNING: building on $(uname -m); the app targets Apple Silicon." >&2
fi

for package in ffmpeg ddrescue dylibbundler; do
  if ! command -v brew >/dev/null 2>&1 || ! brew list --formula "$package" >/dev/null 2>&1; then
    echo "Missing build prerequisite: $package" >&2
    echo "Install build prerequisites once with:" >&2
    echo "  brew install ffmpeg ddrescue dylibbundler" >&2
    exit 1
  fi
done

PYTHON="${PYTHON:-$(command -v python3 || true)}"
if [ -z "$PYTHON" ]; then
  echo "python3 was not found. Install Python 3.10 or newer." >&2
  exit 1
fi
if ! command -v xcrun >/dev/null 2>&1; then
  echo "Xcode Command Line Tools are required for swiftc and codesign." >&2
  exit 1
fi
SWIFTC="$(xcrun --find swiftc)"
MACOS_SDK="$(xcrun --sdk macosx --show-sdk-path)"

FFMPEG="$(command -v ffmpeg || true)"
if [ -z "$FFMPEG" ] && command -v brew >/dev/null 2>&1; then
  FFMPEG="$(brew --prefix ffmpeg)/bin/ffmpeg"
fi
FFPROBE="$(dirname "$FFMPEG")/ffprobe"
DDRESCUE="$(command -v ddrescue || true)"
if [ -z "$DDRESCUE" ] && command -v brew >/dev/null 2>&1; then
  DDRESCUE="$(brew --prefix ddrescue)/bin/ddrescue"
fi
for tool in "$FFMPEG" "$FFPROBE" "$DDRESCUE"; do
  if [ ! -x "$tool" ]; then
    echo "Required build input is not executable: $tool" >&2
    exit 1
  fi
done

rm -rf build dist
mkdir -p build/bin build/pyinstaller

echo "== Compiling on-device Vision helper =="
"$SWIFTC" -O -sdk "$MACOS_SDK" -target "arm64-apple-macosx$MIN_MACOS" \
  -framework Foundation -framework Vision -framework ImageIO -framework CoreGraphics \
  swift/vision_helper.swift -o build/bin/vision_helper

echo "== Creating build virtual environment =="
if [ ! -x .build-venv/bin/python ]; then
  "$PYTHON" -m venv .build-venv
fi
if ! .build-venv/bin/python -c "import PyInstaller" >/dev/null 2>&1; then
  .build-venv/bin/python -m pip install \
    --disable-pip-version-check --no-input --timeout 30 --retries 2 \
    pyinstaller >/dev/null
fi

echo "== Building bundled Python recovery engine (onedir) =="
.build-venv/bin/python -m PyInstaller \
  --noconfirm --clean --onedir --console \
  --name "SDVRBackend" \
  --paths "$ROOT/src" \
  --add-data "$ROOT/web:web" \
  --distpath "$ROOT/dist" \
  --workpath "$ROOT/build/pyinstaller" \
  --specpath "$ROOT/build" \
  "$ROOT/app_entry.py"

BACKEND="$ROOT/dist/SDVRBackend/SDVRBackend"
if [ ! -x "$BACKEND" ]; then
  echo "PyInstaller did not create the backend executable: $BACKEND" >&2
  exit 1
fi

APP="$ROOT/dist/SD Video Rescue.app"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources" "$APP/Contents/Frameworks"

echo "== Assembling native .app bundle =="
ditto "$ROOT/dist/SDVRBackend" "$APP/Contents/Resources/backend"

echo "== Generating app icon =="
"$PYTHON" scripts/make_icon.py build/AppIcon.png
ICONSET="$ROOT/build/AppIcon.iconset"
rm -rf "$ICONSET"
mkdir -p "$ICONSET"
for size in 16 32 128 256 512; do
  sips -z "$size" "$size" build/AppIcon.png --out "$ICONSET/icon_${size}x${size}.png" >/dev/null
  double=$((size * 2))
  sips -z "$double" "$double" build/AppIcon.png --out "$ICONSET/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$APP/Contents/Resources/AppIcon.icns"

echo "== Copying bundled tools into the app =="
cp "$FFMPEG" "$APP/Contents/MacOS/ffmpeg"
cp "$FFPROBE" "$APP/Contents/MacOS/ffprobe"
cp "$DDRESCUE" "$APP/Contents/MacOS/ddrescue"
cp build/bin/vision_helper "$APP/Contents/MacOS/vision_helper"
chmod u+w "$APP/Contents/MacOS/ffmpeg" "$APP/Contents/MacOS/ffprobe" "$APP/Contents/MacOS/ddrescue" "$APP/Contents/MacOS/vision_helper"

echo "== Compiling native macOS window host =="
"$SWIFTC" -O -parse-as-library -sdk "$MACOS_SDK" -target "arm64-apple-macosx$MIN_MACOS" \
  -framework Cocoa -framework WebKit -framework UserNotifications \
  swift/SDVideoRescueApp.swift -o "$APP/Contents/MacOS/SD Video Rescue"
chmod u+w "$APP/Contents/MacOS/SD Video Rescue"

echo "== Bundling non-system dylibs for CLI tools =="
mkdir -p "$APP/Contents/Frameworks/third_party"
if ! dylibbundler -of -cd -b \
  -x "$APP/Contents/MacOS/ffmpeg" \
  -x "$APP/Contents/MacOS/ffprobe" \
  -x "$APP/Contents/MacOS/ddrescue" \
  -d "$APP/Contents/Frameworks/third_party" \
  -p "@executable_path/../Frameworks/third_party/" \
  >build/dylibbundler.log 2>&1; then
  echo "dylibbundler failed; tail and non-warning output follow:" >&2
  echo "--- tail ---" >&2
  tail -n 40 build/dylibbundler.log >&2 || true
  echo "--- non-warning ---" >&2
  grep -v "warning:" build/dylibbundler.log | tail -n 20 >&2 || true
  exit 1
fi

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>ko</string>
  <key>CFBundleDisplayName</key>
  <string>SD Video Rescue</string>
  <key>CFBundleExecutable</key>
  <string>SD Video Rescue</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>local.personal.sd-video-rescue</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>SD Video Rescue</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>$VERSION</string>
  <key>CFBundleVersion</key>
  <string>1</string>
  <key>LSApplicationCategoryType</key>
  <string>public.app-category.utilities</string>
  <key>LSMinimumSystemVersion</key>
  <string>$MIN_MACOS</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsLocalNetworking</key>
    <true/>
    <key>NSAllowsArbitraryLoadsInWebContent</key>
    <true/>
  </dict>
</dict>
</plist>
PLIST
printf 'APPL????' > "$APP/Contents/PkgInfo"
plutil -lint "$APP/Contents/Info.plist"

echo "== Ad-hoc signing =="
find "$APP/Contents/Frameworks/third_party" -type f -name "*.dylib" \
  -exec codesign --force --sign - {} \;
find "$APP/Contents/Resources/backend" -type d -name "*.framework" -prune \
  -exec codesign --force --deep --sign - {} \;
find "$APP/Contents/Resources/backend" -type f \( -name "*.dylib" -o -name "*.so" \) \
  -exec codesign --force --sign - {} \;
for binary in \
  "$APP/Contents/MacOS/SD Video Rescue" \
  "$APP/Contents/MacOS/ffmpeg" \
  "$APP/Contents/MacOS/ffprobe" \
  "$APP/Contents/MacOS/ddrescue" \
  "$APP/Contents/MacOS/vision_helper" \
  "$APP/Contents/Resources/backend/SDVRBackend"; do
  codesign --force --sign - "$binary"
done
codesign --force --sign - "$APP"
xattr -cr "$APP"
codesign --verify --deep --strict "$APP"

echo "== Sanity-checking bundled executables =="
file "$APP/Contents/MacOS/SD Video Rescue"
file "$APP/Contents/Resources/backend/SDVRBackend"
"$APP/Contents/MacOS/ddrescue" --version | head -n 1
"$APP/Contents/MacOS/ffmpeg" -version | head -n 1
"$APP/Contents/MacOS/ffprobe" -version | head -n 1
set +e
"$APP/Contents/MacOS/vision_helper" >/dev/null 2>&1
VISION_RC=$?
set -e
if [ "$VISION_RC" -ne 2 ]; then
  echo "vision_helper self-check failed (exit $VISION_RC)" >&2
  exit 1
fi

echo "== Creating distributable zip =="
ditto -c -k --keepParent "$APP" "$ROOT/dist/SD Video Rescue.zip"

echo ""
echo "Built: $APP"
echo "Zip:   $ROOT/dist/SD Video Rescue.zip"
echo "Open with: open \"$APP\""
