#!/bin/sh
# Read-only environment probe. Does not mount, modify, or write to any disk.
set -u

for dir in /opt/homebrew/bin /usr/local/bin; do
    if [ -d "$dir" ]; then
        PATH="$dir:$PATH"
    fi
done
export PATH

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PROJECT_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

echo "== Shell probe =="
echo "Kernel: $(uname -srm 2>/dev/null || echo unknown)"
if [ "$(uname -s 2>/dev/null || true)" = "Darwin" ]; then
    echo "macOS:  $(sw_vers -productVersion 2>/dev/null || echo unknown) (build $(sw_vers -buildVersion 2>/dev/null || echo unknown))"
    echo "Model:  $(sysctl -n hw.model 2>/dev/null || echo unknown)"
    echo "RAM:    $(sysctl -n hw.memsize 2>/dev/null || echo unknown) bytes"
else
    echo "WARNING: this probe targets macOS; current kernel is not Darwin."
fi

echo ""
echo "== Tool paths =="
for tool in python3 ddrescue fls icat ffmpeg ffprobe diskutil hdiutil; do
    if path=$(command -v "$tool" 2>/dev/null); then
        echo "[OK] $tool: $path"
    else
        echo "[--] $tool: not found"
    fi
done

echo ""
if ! command -v python3 >/dev/null 2>&1; then
    echo "Python 3 is required for sdvr. Stage 1 is NOT READY."
    exit 1
fi

PYTHONPATH="$PROJECT_ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONPATH
python3 -m sdvr env
