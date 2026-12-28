from __future__ import annotations

import os
import select
import shutil
import signal
import subprocess
from typing import Callable, Protocol, Sequence, TextIO


class CommandRunner(Protocol):
    def run(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        ...


class SubprocessRunner:
    """Runs argv directly. No shell, so device paths cannot be reinterpreted."""

    def run(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            list(args),
            capture_output=True,
            text=True,
            check=False,
        )

    def run_streaming(
        self,
        args: Sequence[str],
        stream: TextIO | None = None,
        tail_limit: int = 4000,
        cancel: Callable[[], bool] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Stream merged output live while retaining only a bounded tail.

        ddrescue uses carriage-return progress updates. Reading raw chunks with
        os.read lets those updates reach the terminal immediately.
        """
        argv = list(args)
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
        return _stream_process(proc, argv, stream, tail_limit, cancel)


class PrivilegedRunner:
    """Runs ddrescue through sudo -S; the password only travels over stdin."""

    def __init__(self, fallback: SubprocessRunner, password: str) -> None:
        self.fallback = fallback
        self._password = password

    @staticmethod
    def _needs_privilege(args: Sequence[str]) -> bool:
        executable = os.path.basename(args[0]) if args else ""
        return executable in ("ddrescue", "ddrescue.exe") and "--version" not in args

    def _sudo_args(self, args: Sequence[str]) -> list[str]:
        return ["/usr/bin/sudo", "-S", "-p", "", *list(args)]

    def run(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if not self._needs_privilege(args) or os.geteuid() == 0:
            return self.fallback.run(args)
        command = self._sudo_args(args)
        try:
            return subprocess.run(
                command,
                input=self._password + "\n",
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            return subprocess.CompletedProcess(command, 1, "", str(exc))

    def run_streaming(
        self,
        args: Sequence[str],
        stream: TextIO | None = None,
        tail_limit: int = 4000,
        cancel: Callable[[], bool] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if not self._needs_privilege(args) or os.geteuid() == 0:
            return self.fallback.run_streaming(
                args, stream=stream, tail_limit=tail_limit, cancel=cancel
            )
        argv = self._sudo_args(args)
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
        if proc.stdin is None:
            raise OSError("sudo stdin pipe was not created")
        try:
            proc.stdin.write((self._password + "\n").encode("utf-8"))
            proc.stdin.flush()
        finally:
            proc.stdin.close()
        return _stream_process(proc, list(args), stream, tail_limit, cancel)


def _stream_process(
    proc: subprocess.Popen,
    argv: list[str],
    stream: TextIO | None,
    tail_limit: int,
    cancel: Callable[[], bool] | None = None,
) -> subprocess.CompletedProcess[str]:
    if proc.stdout is None:
        raise OSError("Subprocess stdout pipe was not created.")
    tail = ""
    try:
        fd = proc.stdout.fileno()
        while True:
            if cancel is not None and cancel():
                try:
                    proc.send_signal(signal.SIGINT)
                    proc.wait(timeout=15)
                except ProcessLookupError:
                    proc.wait()
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                raise KeyboardInterrupt
            if cancel is not None:
                ready, _, _ = select.select([fd], [], [], 0.2)
                if not ready:
                    continue
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            text = chunk.decode("utf-8", errors="replace")
            if stream is not None:
                stream.write(text)
                stream.flush()
            tail = (tail + text)[-tail_limit:]
    except KeyboardInterrupt:
        try:
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=15)
        except ProcessLookupError:
            proc.wait()
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        raise
    finally:
        proc.stdout.close()
    returncode = proc.wait()
    return subprocess.CompletedProcess(argv, returncode, "", tail)


def find_tool(
    name: str,
    which=shutil.which,
    extra_dirs: Sequence[str] = ("/opt/homebrew/bin", "/usr/local/bin"),
) -> str | None:
    found = which(name)
    if found:
        return found
    for directory in extra_dirs:
        candidate = f"{directory}/{name}"
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None
