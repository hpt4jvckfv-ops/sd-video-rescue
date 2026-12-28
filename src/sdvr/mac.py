from __future__ import annotations

import plistlib
import re
import shutil
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Callable, Sequence

from .errors import SafetyError
from .system import CommandRunner

_WHOLE_DISK_RE = re.compile(r"^disk([0-9]+)$")
_MOUNTED_DISK_RE = re.compile(r"^/dev/(disk[0-9]+)(?:s[0-9]+)*$")


@dataclass(frozen=True)
class DeviceInfo:
    device_id: str
    node: str
    raw_node: str
    media_name: str
    capacity_bytes: int
    bus_protocol: str
    internal: bool
    removable: bool | None
    ejectable: bool | None
    mount_point: str
    disk_uuid: str | None

    def to_dict(self) -> dict:
        return asdict(self)

    def confirmation_token(self) -> str:
        return f"{self.device_id}:{self.capacity_bytes}"

    @property
    def is_builtin_sd(self) -> bool:
        return (
            self.internal
            and self.bus_protocol.strip().lower() == "secure digital"
        )

    @property
    def eligible_for_imaging(self) -> bool:
        """External disks and Apple's built-in Secure Digital slot are eligible."""
        return (not self.internal) or self.is_builtin_sd


def normalize_device_id(value: str) -> str:
    """Accept diskN or /dev/diskN and nothing else."""
    text = value.strip()
    if text.startswith("/dev/"):
        text = text[5:]
    if not _WHOLE_DISK_RE.fullmatch(text):
        raise SafetyError(
            f"Invalid whole-disk identifier {value!r}. Expected diskN, for example disk4."
        )
    return text


def format_bytes(value: int) -> str:
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    number = float(value)
    for unit in units:
        if number < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(number):,} B"
            return f"{number:,.2f} {unit}"
        number /= 1024.0
    return f"{value} B"


class MacPlatform:
    """macOS disk metadata and destination safety checks.

    All commands are argv arrays through CommandRunner. This class never
    formats, repairs, mounts, or writes to a block device.
    """

    def __init__(
        self,
        runner: CommandRunner,
        device_root: Path = Path("/dev"),
        which: Callable[[str], str | None] = shutil.which,
        disk_usage: Callable[[Path], object] = shutil.disk_usage,
    ) -> None:
        self.runner = runner
        self.device_root = device_root
        self.which = which
        self.disk_usage = disk_usage

    def _run_checked(self, args: Sequence[str]) -> str:
        try:
            proc = self.runner.run(args)
        except OSError as exc:
            raise SafetyError(f"Could not execute {args[0]}: {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise SafetyError(
                f"{args[0]} failed with exit code {proc.returncode}"
                + (f": {detail}" if detail else "")
            )
        return proc.stdout

    def _diskutil_info(self, target: str) -> dict:
        output = self._run_checked(["diskutil", "info", "-plist", target])
        try:
            info = plistlib.loads(output.encode("utf-8"))
        except Exception as exc:
            raise SafetyError(f"Could not parse diskutil output for {target}: {exc}") from exc
        if not isinstance(info, dict):
            raise SafetyError(f"Unexpected diskutil output for {target}")
        return info

    def query_device(self, value: str) -> DeviceInfo:
        """Read whole-disk metadata. Internal disks are returned for display only."""
        device_id = normalize_device_id(value)
        info = self._diskutil_info(f"/dev/{device_id}")

        identifier = info.get("DeviceIdentifier")
        if identifier != device_id:
            raise SafetyError(
                f"diskutil resolved {device_id} to {identifier!r}; refusing an ambiguous target."
            )

        whole = info.get("WholeDisk")
        parent = info.get("ParentWholeDisk", device_id)
        if whole is not True or parent != device_id:
            raise SafetyError(
                f"{device_id} is not a whole physical disk. Select the whole card, not a partition."
            )

        internal = info.get("Internal")
        if not isinstance(internal, bool):
            raise SafetyError(
                f"diskutil did not report whether {device_id} is internal. Refusing to guess."
            )

        capacity = info.get("TotalSize")
        if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity <= 0:
            raise SafetyError(f"diskutil did not report a valid capacity for {device_id}.")

        node = str(info.get("DeviceNode") or f"/dev/{device_id}")
        raw_node = f"/dev/r{device_id}"
        media_name = str(
            info.get("MediaName") or info.get("VolumeName") or info.get("DeviceIdentifier")
        )
        bus_protocol = str(info.get("BusProtocol") or info.get("Protocol") or "unknown")
        disk_uuid = info.get("DiskUUID")
        if disk_uuid is not None:
            disk_uuid = str(disk_uuid)

        return DeviceInfo(
            device_id=device_id,
            node=node,
            raw_node=raw_node,
            media_name=media_name,
            capacity_bytes=capacity,
            bus_protocol=bus_protocol,
            internal=internal,
            removable=info.get("RemovableMedia") if isinstance(info.get("RemovableMedia"), bool) else None,
            ejectable=info.get("Ejectable") if isinstance(info.get("Ejectable"), bool) else None,
            mount_point=str(info.get("MountPoint") or ""),
            disk_uuid=disk_uuid,
        )

    def require_external_device(self, value: str) -> DeviceInfo:
        info = self.query_device(value)
        if info.internal and not info.is_builtin_sd:
            raise SafetyError(
                f"REFUSED: {info.device_id} ({info.media_name}) is an internal disk."
            )
        node = self.device_root / info.device_id
        raw_node = self.device_root / f"r{info.device_id}"
        if not node.exists() or not raw_node.exists():
            raise SafetyError(
                f"Device nodes for {info.device_id} were not found under {self.device_root}."
            )
        mounted = self.mounted_partitions(info.device_id)
        if mounted:
            raise SafetyError(
                f"REFUSED: {info.device_id} is mounted ({', '.join(mounted)}). "
                f"Unmount it yourself first with: diskutil unmountDisk /dev/{info.device_id} "
                "then retry. The tool never mounts or unmounts disks."
            )
        return info

    def unmount_card(self, device_id: str) -> None:
        """Unmount (never eject or erase) a card so raw imaging is consistent."""
        normalized = normalize_device_id(device_id)
        if not self.mounted_partitions(normalized):
            return
        self._run_checked(["diskutil", "unmountDisk", f"/dev/{normalized}"])
        mounted = self.mounted_partitions(normalized)
        if mounted:
            raise SafetyError(
                f"{normalized} still has mounted volumes after unmountDisk: "
                f"{', '.join(mounted)}"
            )

    def mounted_partitions(self, device_id: str) -> list[str]:
        """Return mounted device nodes that belong to device_id."""
        output = self._run_checked(["mount"])
        matches: set[str] = set()
        for line in output.splitlines():
            if " on " not in line:
                continue
            node = line.split(" on ", 1)[0].strip()
            match = _MOUNTED_DISK_RE.fullmatch(node)
            if match and match.group(1) == device_id:
                matches.add(node)
        return sorted(matches)

    def list_devices(self) -> list[DeviceInfo]:
        """Return whole disks found under /dev. Internal disks are included, flagged."""
        if not self.device_root.is_dir():
            raise SafetyError(f"Device directory not found: {self.device_root}")
        devices: list[DeviceInfo] = []
        names: list[str] = []
        for path in self.device_root.iterdir():
            match = _WHOLE_DISK_RE.fullmatch(path.name)
            if match:
                names.append(path.name)
        for name in sorted(names, key=lambda item: int(_WHOLE_DISK_RE.fullmatch(item).group(1))):
            try:
                devices.append(self.query_device(name))
            except SafetyError:
                # A stale or unreadable /dev node is not a selectable card.
                continue
        return devices

    def system_whole_disk(self) -> str | None:
        """Whole disk backing /. Used as a second guard against internal targets."""
        try:
            info = self._diskutil_info("/")
        except SafetyError:
            return None
        parent = info.get("ParentWholeDisk") or info.get("DeviceIdentifier")
        if isinstance(parent, str) and _WHOLE_DISK_RE.fullmatch(parent):
            return parent
        return None

    def backing_whole_disk_for_path(self, path: Path) -> str | None:
        """Whole disk that contains path, or None for a non-disk mount."""
        output = self._run_checked(["df", "-P", str(path)])
        lines = [line for line in output.splitlines() if line.strip()]
        if len(lines) < 2:
            raise SafetyError(f"Could not determine the filesystem containing {path}.")
        filesystem = lines[1].split(None, 1)[0]
        if not filesystem.startswith("/dev/disk"):
            return None
        info = self._diskutil_info(filesystem)
        parent = info.get("ParentWholeDisk") or info.get("DeviceIdentifier")
        if not isinstance(parent, str) or not _WHOLE_DISK_RE.fullmatch(parent):
            raise SafetyError(
                f"Could not map destination filesystem {filesystem} to a whole disk."
            )
        return parent

    @staticmethod
    def _nearest_existing_directory(path: Path) -> Path:
        candidate = path
        while not candidate.exists():
            if candidate.parent == candidate:
                raise SafetyError(f"Could not find an existing parent directory for {path}.")
            candidate = candidate.parent
        if not candidate.is_dir():
            raise SafetyError(f"Destination parent is not a directory: {candidate}")
        return candidate

    def check_destination_path(
        self,
        image_path: Path,
        source: DeviceInfo,
        required_bytes: int = 0,
    ) -> Path:
        """Refuse destinations on the source card or unsafe file types.

        Returns the resolved image path. The map and metadata files are always
        placed beside the image, so checking the image covers all three.
        """
        expanded = Path(image_path).expanduser()
        if expanded.is_symlink():
            raise SafetyError("The image path must not be a symbolic link.")
        resolved = expanded.resolve(strict=False)

        if str(resolved) in (source.node, source.raw_node):
            raise SafetyError("The image path points at the source device.")
        if resolved.exists() and not resolved.is_file():
            raise SafetyError(f"Image path exists and is not a regular file: {resolved}")

        ancestor = self._nearest_existing_directory(resolved.parent)
        backing_disk = self.backing_whole_disk_for_path(ancestor)
        if backing_disk == source.device_id:
            raise SafetyError(
                f"REFUSED: destination {resolved} is on source card {source.device_id}."
            )

        if required_bytes > 0:
            free_bytes = self.disk_usage(ancestor).free
            if free_bytes < required_bytes:
                raise SafetyError(
                    f"Not enough free space at {ancestor}: "
                    f"need {format_bytes(required_bytes)}, have {format_bytes(free_bytes)}."
                )
        return resolved
