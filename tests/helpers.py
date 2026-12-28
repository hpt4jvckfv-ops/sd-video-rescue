from __future__ import annotations

import plistlib
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


@dataclass
class ScriptedRunner:
    handler: Callable[[list[str]], dict]
    calls: list[list[str]] | None = None

    def __post_init__(self) -> None:
        if self.calls is None:
            self.calls = []

    def run(self, args) -> subprocess.CompletedProcess[str]:
        argv = list(args)
        self.calls.append(argv)
        result = self.handler(argv)
        return subprocess.CompletedProcess(
            argv,
            result.get("returncode", 0),
            result.get("stdout", ""),
            result.get("stderr", ""),
        )


def disk_plist(
    identifier: str = "disk4",
    *,
    internal: bool = False,
    size: int = 4096,
    whole: bool = True,
    parent: str | None = None,
    media: str = "USB SD Reader",
    bus: str = "USB",
    uuid: str | None = None,
    total_size_key: str = "TotalSize",
    include_internal: bool = True,
) -> str:
    payload = {
        "DeviceIdentifier": identifier,
        "DeviceNode": f"/dev/{identifier}",
        "MediaName": media,
        "BusProtocol": bus,
        "WholeDisk": whole,
        "ParentWholeDisk": parent if parent is not None else identifier,
        "RemovableMedia": True,
        "Ejectable": True,
        "MountPoint": "",
    }
    if include_internal:
        payload["Internal"] = internal
    if total_size_key:
        payload[total_size_key] = size
    if uuid is not None:
        payload["DiskUUID"] = uuid
    return plistlib.dumps(payload).decode("utf-8")


def make_device_nodes(device_root: Path, *ids: str) -> None:
    device_root.mkdir(parents=True, exist_ok=True)
    for device_id in ids:
        (device_root / device_id).write_bytes(b"")
        (device_root / f"r{device_id}").write_bytes(b"")


def make_external_runner_handler(
    tmp_path: Path,
    *,
    device_id: str = "disk4",
    source_bytes: bytes = b"0123456789abcdef",
    capacity: int | None = None,
    internal: bool = False,
    media: str = "USB SD Reader",
    bus: str = "USB",
    disk_uuid: str | None = None,
    ddrescue_behavior: Callable[[list[str]], dict] | None = None,
    df_filesystem: str = "/dev/disk3s1s1",
    system_parent: str = "disk3",
    mount_output: str = "",
) -> Callable[[list[str]], dict]:
    capacity = capacity if capacity is not None else len(source_bytes)

    def handler(args: list[str]) -> dict:
        if args[:3] == ["diskutil", "info", "-plist"]:
            target = args[3]
            if target == f"/dev/{device_id}":
                return {
                    "stdout": disk_plist(
                        device_id,
                        internal=internal,
                        size=capacity,
                        media=media,
                        bus=bus,
                        uuid=disk_uuid,
                    )
                }
            if target == "/":
                return {
                    "stdout": disk_plist(
                        "disk3s1s1", whole=False, parent=system_parent, internal=True
                    )
                }
            if target == "/dev/disk3s1s1":
                return {
                    "stdout": disk_plist(
                        "disk3s1s1", whole=False, parent=system_parent, internal=True
                    )
                }
            if target.startswith("/dev/disk") and "s" in target:
                match = re.match(r"^/dev/(disk\d+)s\d+", target)
                if not match:
                    return {"returncode": 1, "stderr": f"bad partition node {target}"}
                whole = match.group(1)
                # Handles /dev/disk4s2 style partitions for destination tests.
                return {
                    "stdout": disk_plist(
                        f"{whole}s1", whole=False, parent=whole, internal=False
                    )
                }
            return {"returncode": 1, "stderr": f"unknown diskutil target {target}"}
        if args[:2] == ["df", "-P"]:
            return {
                "stdout": (
                    "Filesystem 512-blocks Used Available Capacity Mounted on\n"
                    f"{df_filesystem} 100 1 99 1% /Volumes/Backup\n"
                )
            }
        if args == ["mount"]:
            return {"stdout": mount_output}
        if args and args[0] == "/fake/ddrescue":
            if "--version" in args:
                return {"stdout": "GNU ddrescue 1.30\n"}
            if ddrescue_behavior is not None:
                return ddrescue_behavior(args)
            return {"returncode": 1, "stderr": "ddrescue behavior not configured"}
        return {"returncode": 1, "stderr": f"unexpected command: {args}"}

    return handler


def default_require_external_handler(tmp_path: Path):
    """Handler sufficient for device-only tests (no ddrescue)."""
    return make_external_runner_handler(tmp_path, source_bytes=b"x" * 4096)
