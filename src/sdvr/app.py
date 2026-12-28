from __future__ import annotations

import os
import signal
import sys

from .server import serve


def _interrupt(signum, frame) -> None:
    raise KeyboardInterrupt


def main() -> int:
    # PyInstaller's windowed macOS app has no terminal. Keep server output on
    # stderr only instead of trying to write to a closed stdout.
    try:
        if sys.stdout is None:
            sys.stdout = open(os.devnull, "w")
        if sys.stderr is None:
            sys.stderr = open(os.devnull, "w")
        signal.signal(signal.SIGTERM, _interrupt)
        signal.signal(signal.SIGINT, _interrupt)
        raw_port = os.environ.get("SDVR_PORT", "0").strip() or "0"
        try:
            port = int(raw_port)
        except ValueError:
            port = 0
        open_browser = os.environ.get("SDVR_NO_BROWSER", "").strip().lower() not in (
            "1",
            "true",
            "yes",
        )
        serve(port=port, open_browser=open_browser)
        return 0
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
