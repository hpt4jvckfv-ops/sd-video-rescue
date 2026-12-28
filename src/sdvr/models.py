from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ORIGINS = {"existing", "directory", "carved", "reassembled"}
KINDS = {"video", "image", "audio", "document", "other"}
STATUSES = {"pending", "healthy", "partial", "failed"}

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".lrv", ".lrf", ".3gp", ".mkv", ".avi", ".mts", ".m2ts"}
IMAGE_EXT = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".gif", ".tif", ".tiff", ".dng", ".cr2", ".cr3", ".nef", ".arw", ".raf", ".rw2", ".orf", ".srw"}
AUDIO_EXT = {".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus", ".wma"}
DOCUMENT_EXT = {".pdf", ".docx", ".xlsx", ".pptx", ".odt", ".txt", ".rtf", ".csv", ".zip"}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def guess_kind(name: str, mime_hint: str | None = None) -> str:
    suffix = Path(name).suffix.lower()
    if suffix in VIDEO_EXT:
        return "video"
    if suffix in IMAGE_EXT:
        return "image"
    if suffix in AUDIO_EXT:
        return "audio"
    if suffix in DOCUMENT_EXT:
        return "document"
    if mime_hint:
        lower = mime_hint.lower()
        if lower.startswith("video/"):
            return "video"
        if lower.startswith("image/"):
            return "image"
        if lower.startswith("audio/"):
            return "audio"
        if "pdf" in lower or "word" in lower or "sheet" in lower or "text" in lower:
            return "document"
    return "other"


def is_proxy_name(name: str) -> bool:
    upper = name.upper()
    suffix = Path(name).suffix.lower()
    return suffix in {".lrv", ".lrf"} or re.search(r"(^|[_\-.])LR[VF]($|[_\-.])", upper) is not None


def deterministic_id(origin: str, path: str, source_offset: int | None, size: int, name: str) -> str:
    payload = f"{origin}|{path}|{source_offset}|{size}|{name}".encode("utf-8", "replace")
    return hashlib.sha1(payload).hexdigest()[:16]


def safe_recovery_name(name: str) -> str:
    """Return one path component that cannot escape the recovery directory."""
    base = os.path.basename(name.replace("\\", "/"))
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip().strip(".")
    if not base:
        base = "recovered"
    if len(base.encode("utf-8")) > 180:
        stem, suffix = os.path.splitext(base)
        suffix_bytes = suffix.encode("utf-8")[:30]
        suffix = suffix_bytes.decode("utf-8", "ignore")
        stem = stem.encode("utf-8")[: max(1, 180 - len(suffix_bytes))].decode("utf-8", "ignore")
        base = stem + suffix
    return base


def safe_relative_path(path: str, fallback_name: str) -> Path:
    parts = []
    for raw in path.replace("\\", "/").split("/"):
        if raw in ("", ".", ".."):
            continue
        parts.append(safe_recovery_name(raw))
    if not parts:
        parts = [safe_recovery_name(fallback_name)]
    return Path(*parts)


@dataclass
class Item:
    id: str
    name: str
    kind: str
    origin: str
    path: str
    size: int
    status: str = "pending"
    status_detail: str = ""
    mtime: str | None = None
    duration: float | None = None
    width: int | None = None
    height: int | None = None
    codec: str | None = None
    sha256: str | None = None
    source_offset: int | None = None
    source_length: int | None = None
    recipe: dict[str, Any] | None = None
    tags: list[str] = field(default_factory=list)
    broken_score: float | None = None
    duplicate_of: str | None = None
    proxy: bool = False
    evidence: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if self.origin not in ORIGINS:
            raise ValueError(f"unknown origin: {self.origin}")
        if self.kind not in KINDS:
            raise ValueError(f"unknown kind: {self.kind}")
        if self.status not in STATUSES:
            raise ValueError(f"unknown status: {self.status}")

    @property
    def segments(self) -> list[dict[str, Any]]:
        if not isinstance(self.recipe, dict):
            return []
        value = self.recipe.get("segments")
        return value if isinstance(value, list) else []

    @property
    def segment_count(self) -> int:
        return len(self.segments)

    def public_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload.pop("recipe", None)
        payload["segment_count"] = self.segment_count
        payload["proxy"] = self.proxy
        return payload


def recipe_from_extents(extents: list[dict[str, int]]) -> dict[str, Any]:
    return {
        "version": 1,
        "segments": [
            {"kind": "image", "offset": int(item["offset"]), "length": int(item["length"])}
            for item in extents
            if int(item.get("length", 0)) > 0
        ],
    }


def inline_segment(data: bytes) -> dict[str, Any]:
    import base64

    return {"kind": "inline", "data_b64": base64.b64encode(data).decode("ascii")}


def recipe_size(recipe: dict[str, Any]) -> int:
    total = 0
    for segment in recipe.get("segments", []):
        if segment.get("kind") == "image":
            total += int(segment.get("length", 0))
        elif segment.get("kind") == "inline":
            import base64

            total += len(base64.b64decode(segment.get("data_b64", "")))
    return total


def item_from_recipe(
    *,
    origin: str,
    name: str,
    relative_path: str,
    recipe: dict[str, Any],
    kind: str | None = None,
    mtime: str | None = None,
    size: int | None = None,
    proxy: bool = False,
    source_offset: int | None = None,
    evidence: dict[str, Any] | None = None,
) -> Item:
    actual_size = recipe_size(recipe) if size is None else size
    segments = recipe.get("segments", [])
    first_image = next((seg for seg in segments if seg.get("kind") == "image"), None)
    if source_offset is None and first_image is not None:
        source_offset = int(first_image["offset"])
    resolved_kind = kind or guess_kind(name)
    item_id = deterministic_id(origin, relative_path, source_offset, actual_size, name)
    return Item(
        id=item_id,
        name=name,
        kind=resolved_kind,
        origin=origin,
        path=relative_path,
        size=actual_size,
        status="pending",
        mtime=mtime,
        source_offset=source_offset,
        source_length=actual_size,
        recipe=recipe,
        proxy=proxy or is_proxy_name(name),
        evidence=dict(evidence or {}),
    )
