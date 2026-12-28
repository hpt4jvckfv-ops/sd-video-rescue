from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

from .catalog import Catalog
from .mac import DeviceInfo, MacPlatform
from .models import Item, safe_relative_path
from .recipes import materialize_recipe


class RecoveryError(Exception):
    pass


def _same_card(info: DeviceInfo, source: dict) -> bool:
    old_uuid = source.get("disk_uuid")
    if old_uuid and info.disk_uuid:
        return old_uuid == info.disk_uuid
    return (
        source.get("capacity_bytes") == info.capacity_bytes
        and source.get("media_name") == info.media_name
    )


def check_recovery_destination(
    platform: MacPlatform,
    destination: Path | str,
    session_meta: dict,
) -> Path:
    dest = Path(destination).expanduser().resolve(strict=False)
    if dest.exists() and not dest.is_dir():
        raise RecoveryError("복구 대상 경로가 폴더가 아닙니다.")
    ancestor = dest
    while not ancestor.exists():
        if ancestor.parent == ancestor:
            break
        ancestor = ancestor.parent
    if not ancestor.exists() or not ancestor.is_dir():
        raise RecoveryError("복구 대상 폴더를 만들 수 없습니다.")
    backing = platform.backing_whole_disk_for_path(ancestor)
    if backing:
        try:
            info = platform.query_device(backing)
        except Exception as exc:
            raise RecoveryError(f"복구 대상 디스크를 확인하지 못했습니다: {exc}") from exc
        source = session_meta.get("source") or {}
        if _same_card(info, source):
            raise RecoveryError("원본 카드에는 결과를 저장할 수 없습니다. 다른 폴더를 선택하세요.")
    return dest


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(4 * 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def unique_destination(dest_dir: Path, relative: Path) -> Path:
    candidate = dest_dir / relative
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    for index in range(2, 10000):
        alternative = candidate.with_name(f"{stem} ({index}){suffix}")
        if not alternative.exists():
            return alternative
    raise RecoveryError("같은 이름의 파일이 너무 많습니다.")


def recover_items(
    platform: MacPlatform,
    session_meta: dict,
    item_ids: list[str],
    destination: Path | str,
) -> list[dict]:
    catalog = Catalog(session_meta["db_path"])
    dest_root = check_recovery_destination(platform, destination, session_meta)
    image_path = Path(session_meta["image_path"])
    if not image_path.exists():
        raise RecoveryError("이미지 파일이 없습니다.")
    items: list[Item] = []
    for item_id in item_ids:
        item = catalog.get_item(item_id)
        if item is None:
            raise RecoveryError(f"항목을 찾지 못했습니다: {item_id}")
        if item.recipe is None:
            raise RecoveryError(f"복구 정보가 없는 항목입니다: {item.name}")
        items.append(item)
    if not items:
        raise RecoveryError("복구할 항목을 선택하세요.")
    dest_root.mkdir(parents=True, exist_ok=True)
    required = sum(item.size for item in items)
    free = shutil.disk_usage(dest_root).free
    if free < required:
        raise RecoveryError(
            f"복구 폴더의 여유 공간이 부족합니다. 필요 {required:,} bytes, 여유 {free:,} bytes."
        )
    recovered: list[dict] = []
    for item in items:
        relative = safe_relative_path(item.path or item.name, item.name)
        target = unique_destination(dest_root, relative)
        total = materialize_recipe(item.recipe, image_path, target)
        actual_sha, written = _sha256_file(target)
        if written != total or (item.sha256 and actual_sha != item.sha256):
            try:
                target.unlink()
            except OSError:
                pass
            raise RecoveryError(f"복구본 해시가 분석 당시와 다릅니다: {item.name}")
        recovered.append(
            {
                "id": item.id,
                "name": item.name,
                "path": str(target),
                "size": total,
                "sha256": actual_sha,
                "origin": item.origin,
            }
        )
    manifest_path = dest_root / "recovery_manifest.json"
    previous = []
    if manifest_path.exists():
        try:
            old = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(old, list):
                previous = old
            elif isinstance(old, dict) and isinstance(old.get("files"), list):
                previous = old["files"]
        except (OSError, json.JSONDecodeError):
            previous = []
    manifest = {
        "session_id": session_meta.get("id"),
        "image_sha256": session_meta.get("image_sha256"),
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "files": previous + recovered,
    }
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return recovered
