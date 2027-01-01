#!/bin/bash
# Launch the built .app without opening a browser and verify its local API and bundled tools.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
APP="$ROOT/dist/SD Video Rescue.app"
EXEC="$APP/Contents/MacOS/SD Video Rescue"
BACKEND="$APP/Contents/Resources/backend/SDVRBackend"
PORT="${SDVR_SMOKE_PORT:-18765}"
LOG="$ROOT/build/app-smoke.log"
INDEX="$ROOT/build/smoke-index.html"
BOOTSTRAP="$ROOT/build/smoke-bootstrap.json"
READY="$ROOT/build/smoke-ready.json"
rm -f "$LOG" "$INDEX" "$BOOTSTRAP" "$READY"
mkdir -p build test-output

if [ ! -x "$EXEC" ]; then
  echo "App executable not found: $EXEC" >&2
  exit 1
fi
if [ ! -x "$BACKEND" ]; then
  echo "Bundled backend not found: $BACKEND" >&2
  exit 1
fi

echo "== Checking bundle layout and architecture =="
test -f "$APP/Contents/Info.plist"
test -f "$APP/Contents/Resources/AppIcon.icns"
/usr/libexec/PlistBuddy -c "Print :CFBundleExecutable" "$APP/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Print :CFBundleIdentifier" "$APP/Contents/Info.plist"
file "$EXEC"
file "$BACKEND"
file "$APP/Contents/MacOS/ddrescue"
file "$APP/Contents/MacOS/ffmpeg"
file "$APP/Contents/MacOS/ffprobe"
file "$APP/Contents/MacOS/vision_helper"
for binary in "$EXEC" "$BACKEND" "$APP/Contents/MacOS/ddrescue" "$APP/Contents/MacOS/ffmpeg" "$APP/Contents/MacOS/ffprobe" "$APP/Contents/MacOS/vision_helper"; do
  if ! file "$binary" | grep -q "arm64"; then
    echo "Not an arm64 Mach-O binary: $binary" >&2
    exit 1
  fi
done
if otool -L "$EXEC" | grep -Eq "/opt/homebrew|/usr/local"; then
  echo "Native host unexpectedly links Homebrew libraries:" >&2
  otool -L "$EXEC" >&2
  exit 1
fi

codesign --verify --deep --strict "$APP"
echo "codesign verify: ok"

SDVR_PORT="$PORT" SDVR_NO_BROWSER=1 SDVR_READY_FILE="$READY" "$EXEC" --backend-only >"$LOG" 2>&1 &
APP_PID=$!
cleanup() {
  if kill -0 "$APP_PID" 2>/dev/null; then
    kill -TERM "$APP_PID" 2>/dev/null || true
    for _ in $(seq 1 20); do
      if ! kill -0 "$APP_PID" 2>/dev/null; then break; fi
      sleep 0.25
    done
    if kill -0 "$APP_PID" 2>/dev/null; then
      kill -KILL "$APP_PID" 2>/dev/null || true
    fi
    wait "$APP_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT

ready=0
for _ in $(seq 1 60); do
  if curl -fsS --max-time 3 "http://127.0.0.1:$PORT/" -o "$INDEX" 2>/dev/null; then
    ready=1
    break
  fi
  if ! kill -0 "$APP_PID" 2>/dev/null; then
    echo "The app exited before serving HTTP. Log:" >&2
    cat "$LOG" >&2 || true
    exit 1
  fi
  sleep 0.5
done
if [ "$ready" -ne 1 ]; then
  echo "The app did not answer on 127.0.0.1:$PORT. Log:" >&2
  cat "$LOG" >&2 || true
  exit 1
fi

python3 - "$READY" "$PORT" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
port = int(sys.argv[2])
if not path.is_file():
    raise SystemExit(f"ready file was not written: {path}")
payload = json.loads(path.read_text(encoding="utf-8"))
expected = f"http://127.0.0.1:{port}/"
if payload.get("url") != expected:
    raise SystemExit(f"ready URL mismatch: {payload.get('url')!r} != {expected!r}")
if not payload.get("token"):
    raise SystemExit("ready file has no session token")
print("Ready file handshake: ok")
PY

TOKEN="$(python3 - "$INDEX" <<'PY'
import re
import sys
from pathlib import Path

text = Path(sys.argv[1]).read_text(encoding="utf-8")
match = re.search(r'name="sdvr-token" content="([^"]+)"', text)
if not match:
    raise SystemExit("token meta tag not found in index.html")
print(match.group(1))
PY
)"
if [ -z "$TOKEN" ]; then
  echo "Web UI token was empty" >&2
  exit 1
fi

curl -fsS --max-time 15 http://127.0.0.1:$PORT/static/app.js -o /dev/null
curl -fsS --max-time 15 http://127.0.0.1:$PORT/static/native.js -o /dev/null
curl -fsS --max-time 15 http://127.0.0.1:$PORT/static/style.css -o /dev/null
UNAUTH_STATUS="$(curl -s --max-time 15 -o /dev/null -w '%{http_code}' http://127.0.0.1:$PORT/api/bootstrap)"
if [ "$UNAUTH_STATUS" != "403" ]; then
  echo "Expected 403 for unauthenticated /api/bootstrap, got $UNAUTH_STATUS" >&2
  exit 1
fi
curl -fsS --max-time 120 -H "X-SDVR-Token: $TOKEN" "http://127.0.0.1:$PORT/api/bootstrap" -o "$BOOTSTRAP"

python3 - "$BOOTSTRAP" <<'PY'
import json
import sys
from pathlib import Path

data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
tools = data.get("tools", {})
for name in ("ddrescue", "ffmpeg", "ffprobe", "vision"):
    if not tools.get(name):
        raise SystemExit(f"bundled tool was not detected at runtime: {name} ({tools})")
if "devices" not in data or "settings" not in data:
    raise SystemExit("bootstrap payload is missing expected fields")
print("Bootstrap tools:", json.dumps(tools, ensure_ascii=False))
print("Web UI + local API smoke test: ok")
PY

kill -TERM "$APP_PID" 2>/dev/null || true
wait "$APP_PID" 2>/dev/null || true
if grep -qiE "Traceback|ModuleNotFoundError|Library not loaded" "$LOG"; then
  echo "Smoke log contains a runtime error:" >&2
  cat "$LOG" >&2
  exit 1
fi
echo "App smoke test passed."
