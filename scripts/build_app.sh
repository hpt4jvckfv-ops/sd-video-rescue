#!/bin/bash
# Build a self-contained Apple Silicon .app. Build-time prerequisites:
#   brew install ffmpeg ddrescue dylibbundler
# Python 3.10+, Xcode command line tools, and network for PyInstaller are needed.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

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
"$SWIFTC" -O \
  -framework Foundation -framework Vision -framework ImageIO -framework CoreGraphics \
  swift/vision_helper.swift -o build/bin/vision_helper

echo "== Creating build virtual environment =="
if [ ! -x .build-venv/bin/python ]; then
  "$PYTHON" -m venv .build-venv
fi
.build-venv/bin/python -m pip install --upgrade pip pyinstaller >/dev/null

echo "== Running PyInstaller =="
.build-venv/bin/python -m PyInstaller \
  --noconfirm --clean --windowed \
  --name "SD Video Rescue" \
  --osx-bundle-identifier "local.personal.sd-video-rescue" \
  --paths "$ROOT/src" \
  --add-data "$ROOT/web:web" \
  --distpath "$ROOT/dist" \
  --workpath "$ROOT/build/pyinstaller" \
  --specpath "$ROOT/build" \
  "$ROOT/app_entry.py"

APP="$ROOT/dist/SD Video Rescue.app"
if [ ! -d "$APP" ]; then
  echo "PyInstaller did not create $APP" >&2
  exit 1
fi

echo "== Copying bundled tools into the app =="
cp "$FFMPEG" "$APP/Contents/MacOS/ffmpeg"
cp "$FFPROBE" "$APP/Contents/MacOS/ffprobe"
cp "$DDRESCUE" "$APP/Contents/MacOS/ddrescue"
cp build/bin/vision_helper "$APP/Contents/MacOS/vision_helper"
chmod u+w "$APP/Contents/MacOS/ffmpeg" "$APP/Contents/MacOS/ffprobe" "$APP/Contents/MacOS/ddrescue" "$APP/Contents/MacOS/vision_helper"

echo "== Bundling non-system dylibs =="
dylibbundler -of -cd -b \
  -x "$APP/Contents/MacOS/ffmpeg" \
  -x "$APP/Contents/MacOS/ffprobe" \
  -x "$APP/Contents/MacOS/ddrescue" \
  -d "$APP/Contents/Frameworks/third_party" \
  -p "@executable_path/../Frameworks/third_party/"

/usr/libexec/PlistBuddy -c "Add :LSMinimumSystemVersion string 13.0" "$APP/Contents/Info.plist" 2>/dev/null || \
  /usr/libexec/PlistBuddy -c "Set :LSMinimumSystemVersion 13.0" "$APP/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Add :NSHighResolutionCapable bool true" "$APP/Contents/Info.plist" 2>/dev/null || \
  /usr/libexec/PlistBuddy -c "Set :NSHighResolutionCapable true" "$APP/Contents/Info.plist"

echo "== Ad-hoc signing =="
codesign --force --deep --sign - "$APP"
xattr -cr "$APP"

echo "== Sanity-checking bundled executables =="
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
