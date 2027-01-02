from __future__ import annotations

import plistlib
import re
import shutil
import subprocess
import tempfile
from pathlib import Path


class VirtualDiskError(RuntimeError):
    pass


def _run(
    args: list[str], check: bool = True, timeout: int = 180
) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            args, capture_output=True, text=True, check=False, timeout=timeout
        )
    except subprocess.TimeoutExpired as exc:
        raise VirtualDiskError(
            f"command timed out after {timeout}s: {' '.join(args)}"
        ) from exc
    if check and proc.returncode != 0:
        output = "\n".join(part.strip() for part in (proc.stderr, proc.stdout) if part.strip())
        raise VirtualDiskError(
            f"command failed ({proc.returncode}): {' '.join(args)}\n{output}"
        )
    return proc


class VirtualCard:
    """macOS hdiutil-backed disposable disk image. Only touches its own image."""

    def __init__(self, workdir: Path, fstype: str, size_mb: int = 96) -> None:
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.fstype = fstype
        self.size_mb = size_mb
        self.image_path = self.workdir / f"virtual_{fstype}.dmg"
        if self.image_path.exists():
            self.image_path.unlink()
        # The card is a whole-disk filesystem with no partition map (layout
        # NONE), so quick formatting rewrites only filesystem metadata at the
        # same offsets and leaves the old file clusters in place.
        _run(
            [
                "hdiutil",
                "create",
                "-size",
                f"{size_mb}m",
                "-type",
                "UDIF",
                "-layout",
                "NONE",
                "-fs",
                "FAT32",
                "-volname",
                "SDVRTEMP",
                "-ov",
                str(self.image_path),
            ]
        )
        self.devices: list[str] = []
        self.mountpoint: Path | None = None
        self._attach(nomount=True)
        self._format()
        self._detach()
        self.mount()

    def _whole_device(self) -> str:
        for device in self.devices:
            if re.fullmatch(r"disk[0-9]+", Path(device).name):
                return device
        return self.devices[0]

    def _attach(self, nomount: bool = False) -> None:
        args = ["hdiutil", "attach", "-plist", "-nobrowse", "-noverify"]
        if nomount:
            args.append("-nomount")
        args.append(str(self.image_path))
        output = _run(args).stdout
        try:
            payload = plistlib.loads(output.encode("utf-8"))
        except Exception as exc:
            raise VirtualDiskError(f"could not parse hdiutil attach output: {exc}") from exc
        entities = payload.get("system-entities", [])
        self.devices = [
            entity.get("dev-entry")
            for entity in entities
            if isinstance(entity.get("dev-entry"), str)
        ]
        if not self.devices:
            raise VirtualDiskError("hdiutil attach returned no device")
        mount = next(
            (entity.get("mount-point") for entity in entities if entity.get("mount-point")),
            None,
        )
        self.mountpoint = Path(mount) if mount else None
        self._assert_virtual()

    def _assert_virtual(self) -> None:
        whole = self._whole_device()
        info = _run(["diskutil", "info", "-plist", whole]).stdout
        payload = plistlib.loads(info.encode("utf-8"))
        protocol = str(payload.get("BusProtocol") or payload.get("Protocol") or "")
        virtual = str(payload.get("VirtualOrPhysical") or "")
        if "Disk Image" not in protocol and "Virtual" not in virtual:
            self._detach()
            raise VirtualDiskError(
                f"refusing to format non-virtual device {whole} (protocol={protocol!r})"
            )

    def _format(self) -> None:
        device = self._whole_device()
        base = Path(device).name
        raw = f"/dev/r{base}"
        if self.fstype == "fat32":
            _run(["newfs_msdos", "-F", "32", "-c", "1", "-v", "SDVRFAT", raw])
        elif self.fstype == "exfat":
            _run(["newfs_exfat", "-b", "4096", "-v", "SDVREX", raw])
        else:
            raise VirtualDiskError(f"unsupported fs {self.fstype}")

    def _detach(self) -> None:
        if not self.devices:
            return
        _run(["/bin/sync"], check=False)
        whole = self._whole_device()
        _run(["hdiutil", "detach", whole, "-force"], check=False)
        self.devices = []
        self.mountpoint = None

    def mount(self) -> Path:
        if self.devices:
            self._detach()
        self._attach(nomount=False)
        if self.mountpoint is None or not self.mountpoint.is_dir():
            raise VirtualDiskError("virtual disk did not mount")
        return self.mountpoint

    def detach(self) -> None:
        _run(["/bin/sync"], check=False)
        self._detach()

    def quick_format(self) -> None:
        self._detach()
        self._attach(nomount=True)
        self._format()
        self._detach()

    def snapshot_raw(self, destination: Path) -> Path:
        """Copy the virtual disk's raw block stream into a plain image file."""
        _run(["/bin/sync"], check=False)
        self._detach()
        destination.parent.mkdir(parents=True, exist_ok=True)
        self._attach(nomount=True)
        try:
            whole = self._whole_device()
            info = plistlib.loads(_run(["diskutil", "info", "-plist", whole]).stdout.encode("utf-8"))
            total = int(info["TotalSize"])
            raw = f"/dev/r{Path(whole).name}"
            proc = subprocess.run(
                ["/bin/dd", f"if={raw}", f"of={destination}", "bs=4194304"],
                capture_output=True,
                text=True,
                check=False,
                timeout=180,
            )
            if proc.returncode != 0:
                raise VirtualDiskError(f"raw image copy failed: {proc.stderr}")
            if destination.stat().st_size < min(total, 1):
                raise VirtualDiskError("raw image copy is empty")
        finally:
            self._detach()
        return destination

    def cleanup(self) -> None:
        try:
            self._detach()
        except Exception:
            pass
        try:
            self.image_path.unlink()
        except OSError:
            pass
