from __future__ import annotations

import os
import signal
import sys
from pathlib import Path

from .server import serve


def _interrupt(signum, frame) -> None:
    raise KeyboardInterrupt


def main() -> int:
    # The native host redirects backend output to a log file. Keep this guard
    # for headless or windowed launches where stdout/stderr may be closed.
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
        ready_raw = os.environ.get("SDVR_READY_FILE", "").strip()
        ready_file = Path(ready_raw) if ready_raw else None
        parent_raw = os.environ.get("SDVR_PARENT_PID", "").strip()
        try:
            parent_pid = int(parent_raw) if parent_raw else None
        except ValueError:
            parent_pid = None
        serve(
            port=port,
            open_browser=open_browser,
            ready_file=ready_file,
            parent_pid=parent_pid,
        )
        return 0
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
