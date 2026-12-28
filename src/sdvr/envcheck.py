from __future__ import annotations

import platform
import shutil
import sys
from pathlib import Path

from .mac import format_bytes
from .system import CommandRunner, SubprocessRunner, find_tool

TOOL_SPECS = (
    ("ddrescue", "required: stage 1 imaging", ("--version",)),
    ("fls", "required later: stage 2 Sleuth Kit directory listing", ("-V",)),
    ("icat", "required later: stage 2 Sleuth Kit file extraction", ("-V",)),
    ("ffmpeg", "required later: stage 5 full decode", ("-version",)),
    ("ffprobe", "required later: stage 5 container inspection", ("-version",)),
    ("diskutil", "built in: device metadata and safety checks", None),
    ("hdiutil", "built in: test disk images", None),
)


def _run_optional(
    runner: CommandRunner, args: list[str]
) -> tuple[int | None, str]:
    try:
        proc = runner.run(args)
    except OSError as exc:
        return None, str(exc)
    text = (proc.stdout or proc.stderr or "").strip()
    first_line = text.splitlines()[0].strip() if text else ""
    return proc.returncode, first_line


def check_environment(
    runner: CommandRunner | None = None,
    which=find_tool,
) -> dict:
    runner = runner or SubprocessRunner()
    system = platform.system()
    is_macos = system == "Darwin"

    os_version = platform.release()
    os_build = None
    model = None
    memory_bytes = None
    if is_macos:
        code, value = _run_optional(runner, ["sw_vers", "-productVersion"])
        if code == 0 and value:
            os_version = value
        code, value = _run_optional(runner, ["sw_vers", "-buildVersion"])
        if code == 0 and value:
            os_build = value
        code, value = _run_optional(runner, ["sysctl", "-n", "hw.model"])
        if code == 0 and value:
            model = value
        code, value = _run_optional(runner, ["sysctl", "-n", "hw.memsize"])
        if code == 0:
            try:
                memory_bytes = int(value)
            except ValueError:
                memory_bytes = None

    tools = []
    for name, role, version_args in TOOL_SPECS:
        path = which(name)
        version = None
        if path and version_args:
            code, line = _run_optional(runner, [path, *version_args])
            if code == 0 and line:
                version = line
        tools.append(
            {
                "name": name,
                "role": role,
                "found": path is not None,
                "path": path,
                "version": version,
                "required_now": name == "ddrescue",
            }
        )

    home = Path.home()
    try:
        free_bytes = shutil.disk_usage(home).free
    except OSError:
        free_bytes = None

    missing_required = [
        item["name"] for item in tools if item["required_now"] and not item["found"]
    ]
    python_supported = sys.version_info >= (3, 10)
    return {
        "compatible": is_macos,
        "os": {
            "name": "macOS" if is_macos else system,
            "version": os_version,
            "build": os_build,
            "machine": platform.machine(),
            "model": model,
        },
        "memory_bytes": memory_bytes,
        "python_version": platform.python_version(),
        "python_executable": sys.executable,
        "home_free_bytes": free_bytes,
        "tools": tools,
        "missing_required_now": missing_required,
        "python_supported": python_supported,
        "ready_for_stage1": is_macos and python_supported and not missing_required,
    }


def format_environment(report: dict) -> str:
    os_info = report["os"]
    lines = [
        "SD Video Rescue environment",
        f"OS:      {os_info['name']} {os_info['version']}"
        + (f" (build {os_info['build']})" if os_info.get("build") else ""),
        f"Machine: {os_info.get('machine') or 'unknown'}"
        + (f", model {os_info['model']}" if os_info.get("model") else ""),
    ]
    memory = report.get("memory_bytes")
    lines.append(
        "RAM:     " + (format_bytes(memory) if memory is not None else "unknown")
    )
    free = report.get("home_free_bytes")
    lines.append(
        "Free:    "
        + (format_bytes(free) if free is not None else "unknown")
        + f" under {Path.home()}"
    )
    lines.append(
        f"Python:  {report['python_version']} ({report['python_executable']})"
    )
    lines.append("")
    lines.append("Tools:")
    for item in report["tools"]:
        mark = "OK" if item["found"] else "--"
        detail = item["version"] or item["path"] or "not found"
        lines.append(f"  [{mark}] {item['name']:<9} {item['role']}")
        lines.append(f"       {detail}")
    lines.append("")
    if report["ready_for_stage1"]:
        lines.append("Stage 1 readiness: OK")
    else:
        reasons = []
        if not report["compatible"]:
            reasons.append("this is not macOS")
        if report["missing_required_now"]:
            reasons.append(
                "missing " + ", ".join(report["missing_required_now"])
            )
        if not report.get("python_supported", True):
            reasons.append("Python 3.10 or newer is required")
        lines.append("Stage 1 readiness: NOT READY (" + "; ".join(reasons) + ")")
    return "\n".join(lines)
