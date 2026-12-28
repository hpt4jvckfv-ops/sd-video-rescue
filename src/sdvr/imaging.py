from __future__ import annotations

import copy
import hashlib
import json
import os
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .errors import ImagingError, SafetyError
from .mac import DeviceInfo, MacPlatform, format_bytes
from .system import CommandRunner, find_tool

SCHEMA_VERSION = 1
_BLOCK_STATUSES = {"?", "*", "/", "-", "+"}
_CURRENT_STATUSES = {"?", "*", "%", "/", "-", "F", "G", "+"}
_HASH_CHUNK = 4 * 1024 * 1024


@dataclass(frozen=True)
class MapRegion:
    start: int
    size: int
    status: str


@dataclass(frozen=True)
class MapStats:
    current_status: str
    current_pass: int
    total_bytes: int
    finished_bytes: int
    bad_bytes: int
    unfinished_bytes: int
    coverage_complete: bool
    complete: bool
    regions: tuple[MapRegion, ...]


@dataclass(frozen=True)
class BundlePaths:
    image: Path
    map: Path
    meta: Path

    @classmethod
    def from_image(cls, image_path: Path | str) -> "BundlePaths":
        image = Path(image_path).expanduser()
        return cls(
            image=image,
            map=Path(f"{image}.map"),
            meta=Path(f"{image}.meta.json"),
        )

    def resolved(self) -> "BundlePaths":
        return BundlePaths(
            image=self.image.resolve(strict=False),
            map=self.map.resolve(strict=False),
            meta=self.meta.resolve(strict=False),
        )


@dataclass
class ImagingPlan:
    source: DeviceInfo
    paths: BundlePaths
    state: str  # fresh, resume, or complete
    meta: dict | None
    required_bytes: int


@dataclass(frozen=True)
class ImagingResult:
    status: str
    exit_code: int
    image_path: Path
    map_path: Path
    meta_path: Path
    expected_bytes: int
    image_size_bytes: int | None
    sha256: str | None
    finished_bytes: int
    bad_bytes: int
    unfinished_bytes: int
    coverage_complete: bool
    all_bytes_recovered: bool
    ddrescue_exit_code: int | None
    already_complete: bool = False


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_map_int(token: str) -> int:
    text = token.replace("_", "")
    if not text:
        raise ImagingError("Empty integer in ddrescue mapfile.")
    try:
        if text.lower().startswith("0x"):
            value = int(text, 16)
        elif len(text) > 1 and text.startswith("0"):
            value = int(text, 8)
        else:
            value = int(text, 10)
    except ValueError as exc:
        raise ImagingError(f"Invalid integer in ddrescue mapfile: {token!r}") from exc
    if value < 0:
        raise ImagingError(f"Negative integer in ddrescue mapfile: {token!r}")
    return value


def parse_mapfile(path: Path | str, expected_bytes: int | None = None) -> MapStats:
    """Parse GNU ddrescue's mapfile and validate contiguous coverage."""
    map_path = Path(path)
    try:
        raw_lines = map_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ImagingError(f"Could not read ddrescue mapfile {map_path}: {exc}") from exc

    lines: list[str] = []
    for raw in raw_lines:
        content = raw.split("#", 1)[0].strip()
        if content:
            lines.append(content)
    if not lines:
        raise ImagingError("ddrescue mapfile is empty.")

    status_parts = lines[0].split()
    if len(status_parts) != 3:
        raise ImagingError("Invalid ddrescue mapfile status line.")
    _parse_map_int(status_parts[0])
    current_status = status_parts[1]
    if current_status not in _CURRENT_STATUSES:
        raise ImagingError(f"Invalid ddrescue current status: {current_status!r}")
    try:
        current_pass = int(status_parts[2], 10)
    except ValueError as exc:
        raise ImagingError("Invalid current pass in ddrescue mapfile.") from exc

    regions: list[MapRegion] = []
    cursor = 0
    finished = 0
    bad = 0
    unfinished = 0

    for line in lines[1:]:
        parts = line.split()
        if len(parts) != 3:
            raise ImagingError(f"Invalid ddrescue mapfile block line: {line!r}")
        start = _parse_map_int(parts[0])
        size = _parse_map_int(parts[1])
        status = parts[2]
        if status not in _BLOCK_STATUSES:
            raise ImagingError(f"Invalid ddrescue block status: {status!r}")
        if size <= 0:
            raise ImagingError("ddrescue mapfile contains a zero-sized or negative block.")
        if start != cursor:
            raise ImagingError(
                f"ddrescue mapfile is not contiguous at byte {cursor} "
                f"(next block starts at {start})."
            )
        regions.append(MapRegion(start=start, size=size, status=status))
        cursor += size
        if status == "+":
            finished += size
        elif status == "-":
            bad += size
        else:
            unfinished += size

    if not regions:
        raise ImagingError("ddrescue mapfile has no data blocks.")
    if expected_bytes is not None and cursor != expected_bytes:
        raise ImagingError(
            f"ddrescue mapfile covers {cursor} bytes; expected {expected_bytes} bytes."
        )

    coverage_complete = current_status == "+"
    complete = coverage_complete and finished == cursor and bad == 0 and unfinished == 0
    return MapStats(
        current_status=current_status,
        current_pass=current_pass,
        total_bytes=cursor,
        finished_bytes=finished,
        bad_bytes=bad,
        unfinished_bytes=unfinished,
        coverage_complete=coverage_complete,
        complete=complete,
        regions=tuple(regions),
    )


def sha256_file(
    path: Path | str,
    progress: Callable[[int, int], None] | None = None,
    chunk_size: int = _HASH_CHUNK,
) -> tuple[str, int]:
    digest = hashlib.sha256()
    file_path = Path(path)
    try:
        total = file_path.stat().st_size
        done = 0
        with file_path.open("rb") as handle:
            while True:
                chunk = handle.read(chunk_size)
                if not chunk:
                    break
                digest.update(chunk)
                done += len(chunk)
                if progress is not None:
                    progress(done, total)
    except OSError as exc:
        raise ImagingError(f"Could not hash {file_path}: {exc}") from exc
    return digest.hexdigest(), done


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_name = handle.name
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        temp_name = None
    except OSError as exc:
        raise ImagingError(f"Could not write metadata {path}: {exc}") from exc
    finally:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass


def _read_meta(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ImagingError(f"Could not read imaging metadata {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ImagingError("Imaging metadata is not a JSON object.")
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise ImagingError(
            f"Unsupported metadata schema {payload.get('schema_version')!r}; "
            f"expected {SCHEMA_VERSION}."
        )
    return payload


def _source_record(info: DeviceInfo) -> dict:
    return {
        "device_id": info.device_id,
        "node": info.node,
        "raw_node": info.raw_node,
        "media_name": info.media_name,
        "capacity_bytes": info.capacity_bytes,
        "bus_protocol": info.bus_protocol,
        "internal": info.internal,
        "disk_uuid": info.disk_uuid,
    }


def _validate_resume_identity(meta: dict, source: DeviceInfo) -> None:
    old = meta.get("source")
    if not isinstance(old, dict):
        raise ImagingError("Existing metadata has no valid source record.")

    old_capacity = old.get("capacity_bytes")
    if old_capacity != source.capacity_bytes:
        raise ImagingError(
            "REFUSED: this image bundle belongs to a card with a different capacity "
            f"({old_capacity} != {source.capacity_bytes}). Use a new image path."
        )
    if old.get("media_name") != source.media_name:
        raise ImagingError(
            "REFUSED: card media name differs from the existing bundle; "
            "use a new image path."
        )

    old_uuid = old.get("disk_uuid")
    new_uuid = source.disk_uuid
    if old_uuid is not None or new_uuid is not None:
        if old_uuid != new_uuid:
            raise ImagingError(
                "REFUSED: card identity (disk UUID) differs from the existing bundle; "
                "use a new image path."
            )
    elif old.get("device_id") != source.device_id:
        raise ImagingError(
            "REFUSED: card has no stable disk UUID and its device identifier changed. "
            "Reconnect it as the original diskN or use a new image path."
        )


class ImagingService:
    def __init__(
        self,
        platform: MacPlatform,
        runner: CommandRunner,
        which: Callable[[str], str | None] = find_tool,
        clock: Callable[[], str] = utc_now,
    ) -> None:
        self.platform = platform
        self.runner = runner
        self.which = which
        self.clock = clock

    def prepare(self, device_id: str, image_path: Path | str) -> ImagingPlan:
        source = self.platform.require_external_device(device_id)
        system_disk = self.platform.system_whole_disk()
        if system_disk == source.device_id:
            raise SafetyError(
                f"REFUSED: {source.device_id} is the macOS system disk."
            )

        raw_paths = BundlePaths.from_image(image_path)
        for label, candidate in (
            ("image", raw_paths.image),
            ("mapfile", raw_paths.map),
            ("metadata", raw_paths.meta),
        ):
            if candidate.is_symlink():
                raise SafetyError(
                    f"The {label} path must not be a symbolic link: {candidate}"
                )
        paths = raw_paths.resolved()
        has_image = paths.image.exists()
        has_map = paths.map.exists()
        has_meta = paths.meta.exists()

        state: str
        meta: dict | None = None
        required_bytes: int

        if has_meta:
            meta = _read_meta(paths.meta)
            status = meta.get("status")
            if has_image and has_map:
                if status == "complete":
                    state = "complete"
                    required_bytes = 0
                elif status in {"in_progress", "incomplete", "interrupted"}:
                    _validate_resume_identity(meta, source)
                    state = "resume"
                    required_bytes = max(0, source.capacity_bytes - paths.image.stat().st_size)
                else:
                    raise ImagingError(
                        f"Existing bundle has unexpected status {status!r}; "
                        "refusing to guess how to continue."
                    )
            elif status == "failed_before_copy" and not has_image and not has_map:
                state = "fresh"
                required_bytes = source.capacity_bytes
            else:
                raise ImagingError(
                    "Inconsistent image bundle: image, map, and metadata must all exist. "
                    f"Found image={has_image}, map={has_map}, metadata={has_meta}."
                )
        else:
            if has_image or has_map:
                raise ImagingError(
                    "Image or mapfile already exists without metadata. "
                    "Refusing to overwrite or mix an unknown rescue."
                )
            state = "fresh"
            required_bytes = source.capacity_bytes

        self.platform.check_destination_path(
            paths.image, source, required_bytes=required_bytes
        )
        return ImagingPlan(
            source=source,
            paths=paths,
            state=state,
            meta=meta,
            required_bytes=required_bytes,
        )

    def execute(
        self,
        plan: ImagingPlan,
        retries: int = 0,
        hash_progress: Callable[[int, int], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> ImagingResult:
        if retries < 0:
            raise ImagingError("--retries must be zero or greater.")

        if plan.state == "complete":
            return self._verify_existing_complete(plan)

        ddrescue = self.which("ddrescue")
        if ddrescue is None:
            raise ImagingError(
                "ddrescue was not found. Install it with: brew install ddrescue"
            )

        try:
            version_proc = self.runner.run([ddrescue, "--version"])
        except OSError as exc:
            raise ImagingError(f"Could not execute ddrescue: {exc}") from exc
        if version_proc.returncode != 0:
            raise ImagingError(
                f"ddrescue --version failed: {(version_proc.stderr or version_proc.stdout).strip()}"
            )
        version_line = (version_proc.stdout or "").splitlines()
        ddrescue_version = version_line[0].strip() if version_line else "unknown"

        plan.paths.image.parent.mkdir(parents=True, exist_ok=True)

        now = self.clock()
        if plan.meta is None:
            meta: dict = {
                "schema_version": SCHEMA_VERSION,
                "status": "in_progress",
                "source": _source_record(plan.source),
                "image_path": str(plan.paths.image),
                "map_path": str(plan.paths.map),
                "created_at": now,
                "updated_at": now,
                "attempts": [],
            }
        else:
            meta = copy.deepcopy(plan.meta)
        meta["source"]["device_id"] = plan.source.device_id
        meta["source"]["node"] = plan.source.node
        meta["source"]["raw_node"] = plan.source.raw_node
        meta["status"] = "in_progress"
        meta["updated_at"] = now
        attempt = {
            "started_at": now,
            "ddrescue_path": ddrescue,
            "ddrescue_version": ddrescue_version,
            "resumed": plan.state == "resume",
            "retry_passes": retries,
        }
        meta.setdefault("attempts", []).append(attempt)
        _write_json_atomic(plan.paths.meta, meta)

        command = [ddrescue]
        if retries > 0:
            command.extend(["-r", str(retries)])
        command.extend(
            [plan.source.raw_node, str(plan.paths.image), str(plan.paths.map)]
        )

        try:
            stream_runner = getattr(self.runner, "run_streaming", None)
            if callable(stream_runner):
                try:
                    proc = stream_runner(
                        command,
                        stream=sys.stderr,
                        tail_limit=4000,
                        cancel=cancel,
                    )
                except TypeError:
                    proc = stream_runner(
                        command, stream=sys.stderr, tail_limit=4000
                    )
            else:
                proc = self.runner.run(command)
        except KeyboardInterrupt:
            meta["status"] = "interrupted"
            meta["updated_at"] = self.clock()
            attempt["finished_at"] = meta["updated_at"]
            attempt["exit_code"] = 130
            if plan.paths.map.exists():
                try:
                    stats = parse_mapfile(
                        plan.paths.map, expected_bytes=plan.source.capacity_bytes
                    )
                    meta["map"] = self._map_record(stats)
                except ImagingError:
                    pass
            _write_json_atomic(plan.paths.meta, meta)
            raise
        except OSError as exc:
            meta["status"] = "failed_before_copy"
            meta["updated_at"] = self.clock()
            attempt["finished_at"] = meta["updated_at"]
            attempt["exit_code"] = None
            attempt["error"] = str(exc)
            _write_json_atomic(plan.paths.meta, meta)
            raise ImagingError(f"Could not execute ddrescue: {exc}") from exc

        attempt["finished_at"] = self.clock()
        attempt["exit_code"] = proc.returncode
        meta["updated_at"] = attempt["finished_at"]

        if not plan.paths.map.exists():
            meta["status"] = (
                "failed_before_copy" if not plan.paths.image.exists() else "failed"
            )
            meta["error"] = "ddrescue did not create a mapfile."
            _write_json_atomic(plan.paths.meta, meta)
            detail = (proc.stderr or proc.stdout or "").strip()
            raise ImagingError(
                f"ddrescue exited with code {proc.returncode} and created no mapfile."
                + (f" {detail}" if detail else "")
            )
        if not plan.paths.image.exists():
            meta["status"] = "failed"
            meta["error"] = "ddrescue created a mapfile but no image file."
            _write_json_atomic(plan.paths.meta, meta)
            raise ImagingError("ddrescue created a mapfile but no image file.")

        try:
            stats = parse_mapfile(
                plan.paths.map, expected_bytes=plan.source.capacity_bytes
            )
            sha256, image_size = sha256_file(plan.paths.image, progress=hash_progress)
        except ImagingError as exc:
            meta["status"] = "failed"
            meta["error"] = str(exc)
            meta["updated_at"] = self.clock()
            _write_json_atomic(plan.paths.meta, meta)
            raise

        status = (
            "complete"
            if proc.returncode == 0
            and stats.complete
            and image_size == plan.source.capacity_bytes
            else "incomplete"
        )
        meta["status"] = status
        meta["sha256"] = sha256
        meta["image_size_bytes"] = image_size
        meta["expected_bytes"] = plan.source.capacity_bytes
        meta["map"] = self._map_record(stats)
        meta["ddrescue_exit_code"] = proc.returncode
        meta["hash_scope"] = (
            "Entire image file as stored. If ddrescue left bad sectors, "
            "those bytes are not a byte-exact copy of the card."
        )
        if proc.stderr:
            meta["ddrescue_stderr_tail"] = proc.stderr[-4000:]
        meta["updated_at"] = self.clock()
        _write_json_atomic(plan.paths.meta, meta)

        exit_code = 0 if status == "complete" else 2
        return ImagingResult(
            status=status,
            exit_code=exit_code,
            image_path=plan.paths.image,
            map_path=plan.paths.map,
            meta_path=plan.paths.meta,
            expected_bytes=plan.source.capacity_bytes,
            image_size_bytes=image_size,
            sha256=sha256,
            finished_bytes=stats.finished_bytes,
            bad_bytes=stats.bad_bytes,
            unfinished_bytes=stats.unfinished_bytes,
            coverage_complete=stats.coverage_complete,
            all_bytes_recovered=stats.complete,
            ddrescue_exit_code=proc.returncode,
        )

    def _verify_existing_complete(self, plan: ImagingPlan) -> ImagingResult:
        meta = plan.meta or {}
        old_sha = meta.get("sha256")
        if not isinstance(old_sha, str) or len(old_sha) != 64:
            raise ImagingError("Completed bundle has no valid SHA-256 record.")
        if meta.get("source", {}).get("capacity_bytes") != plan.source.capacity_bytes:
            raise ImagingError("Completed bundle capacity does not match its metadata.")
        actual_size = plan.paths.image.stat().st_size
        if actual_size != plan.source.capacity_bytes:
            raise ImagingError(
                f"Completed image size {actual_size} does not match card capacity "
                f"{plan.source.capacity_bytes}."
            )
        actual_sha, _ = sha256_file(plan.paths.image)
        if actual_sha != old_sha:
            raise ImagingError(
                "REFUSED: completed image SHA-256 no longer matches metadata. "
                "The image may have been modified."
            )
        stats = parse_mapfile(plan.paths.map, expected_bytes=plan.source.capacity_bytes)
        return ImagingResult(
            status="complete",
            exit_code=0,
            image_path=plan.paths.image,
            map_path=plan.paths.map,
            meta_path=plan.paths.meta,
            expected_bytes=plan.source.capacity_bytes,
            image_size_bytes=actual_size,
            sha256=actual_sha,
            finished_bytes=stats.finished_bytes,
            bad_bytes=stats.bad_bytes,
            unfinished_bytes=stats.unfinished_bytes,
            coverage_complete=stats.coverage_complete,
            all_bytes_recovered=stats.complete,
            ddrescue_exit_code=meta.get("ddrescue_exit_code"),
            already_complete=True,
        )

    @staticmethod
    def _map_record(stats: MapStats) -> dict:
        return {
            "current_status": stats.current_status,
            "current_pass": stats.current_pass,
            "total_bytes": stats.total_bytes,
            "finished_bytes": stats.finished_bytes,
            "bad_bytes": stats.bad_bytes,
            "unfinished_bytes": stats.unfinished_bytes,
            "coverage_complete": stats.coverage_complete,
            "all_bytes_recovered": stats.complete,
        }


def verify_confirmation(
    info: DeviceInfo,
    confirm_device: str | None,
    confirm_size: int | None,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> None:
    """Require an explicit device + byte-count confirmation before any read."""
    output_fn(f"Device:   {info.device_id} ({info.node}, raw {info.raw_node})")
    output_fn(f"Name:     {info.media_name}")
    output_fn(f"Capacity: {info.capacity_bytes:,} bytes ({format_bytes(info.capacity_bytes)})")
    output_fn(f"Bus:      {info.bus_protocol}")
    output_fn("Internal: no")

    token = info.confirmation_token()
    if confirm_device is not None or confirm_size is not None:
        if confirm_device != info.device_id or confirm_size != info.capacity_bytes:
            raise SafetyError(
                "Confirmation flags do not match the inspected card. "
                f"Provide --confirm-device {info.device_id} "
                f"--confirm-size-bytes {info.capacity_bytes}."
            )
        return

    try:
        answer = input_fn(f"Type {token} to confirm read-only access (anything else aborts): ")
    except (EOFError, OSError) as exc:
        raise SafetyError(
            "No interactive confirmation available. Pass both confirmation flags."
        ) from exc
    if answer.strip() != token:
        raise SafetyError("Confirmation did not match. No read was started.")


def verify_image(image_path: Path | str) -> dict:
    paths = BundlePaths.from_image(image_path).resolved()
    if not paths.meta.exists() or not paths.image.exists():
        raise ImagingError("Image or metadata file is missing.")
    meta = _read_meta(paths.meta)
    recorded = meta.get("sha256")
    if not isinstance(recorded, str) or len(recorded) != 64:
        raise ImagingError("Metadata has no SHA-256 record.")
    actual, size = sha256_file(paths.image)
    return {
        "match": actual == recorded,
        "recorded_sha256": recorded,
        "actual_sha256": actual,
        "image_size_bytes": size,
        "status": meta.get("status"),
    }
