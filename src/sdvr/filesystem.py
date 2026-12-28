from __future__ import annotations

import math
import struct
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator

from .errors import SDVRError
from .models import Item, item_from_recipe, recipe_from_extents
from .recipes import RecipeError

FAT32_TYPES = {0x0B, 0x0C, 0x0E}
EXFAT_TYPE = 0x07


class FilesystemError(SDVRError):
    pass


@dataclass(frozen=True)
class Volume:
    offset: int
    size: int
    fstype: str
    bytes_per_sector: int
    sectors_per_cluster: int
    fat_offset_sectors: int
    fat_length_sectors: int
    cluster_heap_offset_sectors: int
    cluster_count: int
    root_cluster: int

    @property
    def cluster_size(self) -> int:
        return self.bytes_per_sector * self.sectors_per_cluster

    @property
    def fat_offset_bytes(self) -> int:
        return self.offset + self.fat_offset_sectors * self.bytes_per_sector

    @property
    def heap_offset_bytes(self) -> int:
        return self.offset + self.cluster_heap_offset_sectors * self.bytes_per_sector

    def cluster_offset(self, cluster: int) -> int:
        if cluster < 2 or cluster >= self.cluster_count + 2:
            raise FilesystemError(f"cluster {cluster} is outside the volume")
        return self.heap_offset_bytes + (cluster - 2) * self.cluster_size


@dataclass(frozen=True)
class DirEntry:
    name: str
    short_name: str
    deleted: bool
    is_dir: bool
    first_cluster: int
    size: int
    mtime: str | None
    ctime: str | None
    attrs: int
    no_fat_chain: bool = False


def _u16(data: bytes, offset: int) -> int:
    return struct.unpack_from("<H", data, offset)[0]


def _u32(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


def _u64(data: bytes, offset: int) -> int:
    return struct.unpack_from("<Q", data, offset)[0]


def _parse_boot(boot: bytes, offset: int, image_size: int) -> Volume | None:
    if len(boot) < 512 or boot[510:512] != b"\x55\xaa":
        return None
    if boot[3:11] == b"EXFAT   ":
        bps_shift = boot[108]
        spc_shift = boot[109]
        if bps_shift < 9 or bps_shift > 12 or spc_shift > 25 - bps_shift:
            return None
        bps = 1 << bps_shift
        spc = 1 << spc_shift
        volume_length = _u64(boot, 72)
        fat_offset = _u32(boot, 80)
        fat_length = _u32(boot, 84)
        heap_offset = _u32(boot, 88)
        cluster_count = _u32(boot, 92)
        root_cluster = _u32(boot, 96)
        if (
            volume_length == 0
            or spc == 0
            or fat_length == 0
            or cluster_count == 0
            or root_cluster < 2
            or root_cluster >= cluster_count + 2
            or heap_offset < fat_offset + fat_length
        ):
            return None
        size = min(volume_length * bps, max(0, image_size - offset))
        if size <= heap_offset * bps:
            return None
        return Volume(
            offset=offset,
            size=size,
            fstype="exfat",
            bytes_per_sector=bps,
            sectors_per_cluster=spc,
            fat_offset_sectors=fat_offset,
            fat_length_sectors=fat_length,
            cluster_heap_offset_sectors=heap_offset,
            cluster_count=cluster_count,
            root_cluster=root_cluster,
        )

    bps = _u16(boot, 11)
    spc = boot[13]
    reserved = _u16(boot, 14)
    num_fats = boot[16]
    root_entries = _u16(boot, 17)
    total16 = _u16(boot, 19)
    fat16 = _u16(boot, 22)
    total32 = _u32(boot, 32)
    fat32 = _u32(boot, 36)
    root_cluster = _u32(boot, 44)
    if (
        bps not in (512, 1024, 2048, 4096)
        or spc == 0
        or spc & (spc - 1)
        or reserved == 0
        or num_fats == 0
        or root_entries != 0
        or fat16 != 0
        or fat32 == 0
        or root_cluster < 2
    ):
        return None
    total = total32 if total32 != 0 else total16
    if total == 0:
        return None
    heap_offset = reserved + num_fats * fat32
    if heap_offset >= total:
        return None
    cluster_count = (total - heap_offset) // spc
    if cluster_count < 8 or root_cluster >= cluster_count + 2:
        return None
    size = min(total * bps, max(0, image_size - offset))
    if size <= heap_offset * bps:
        return None
    return Volume(
        offset=offset,
        size=size,
        fstype="fat32",
        bytes_per_sector=bps,
        sectors_per_cluster=spc,
        fat_offset_sectors=reserved,
        fat_length_sectors=fat32,
        cluster_heap_offset_sectors=heap_offset,
        cluster_count=cluster_count,
        root_cluster=root_cluster,
    )


def _read_at(handle, offset: int, length: int) -> bytes:
    handle.seek(offset)
    return handle.read(length)


def _detect_gpt(handle, image_size: int) -> list[Volume]:
    header = _read_at(handle, 512, 512)
    if len(header) < 92 or header[:8] != b"EFI PART":
        return []
    entry_lba = _u64(header, 72)
    entry_count = _u32(header, 80)
    entry_size = _u32(header, 84)
    if entry_size < 128 or entry_size > 4096 or entry_count > 4096:
        return []
    entries_len = entry_count * entry_size
    if entry_lba * 512 + entries_len > image_size:
        entry_count = max(0, (image_size - entry_lba * 512) // entry_size)
        entries_len = entry_count * entry_size
    table = _read_at(handle, entry_lba * 512, entries_len)
    volumes: list[Volume] = []
    for index in range(entry_count):
        entry = table[index * entry_size : (index + 1) * entry_size]
        if len(entry) < 128 or entry[:16] == b"\x00" * 16:
            continue
        first_lba = _u64(entry, 32)
        last_lba = _u64(entry, 40)
        if last_lba < first_lba:
            continue
        offset = first_lba * 512
        size = (last_lba - first_lba + 1) * 512
        if offset >= image_size:
            continue
        boot = _read_at(handle, offset, 512)
        volume = _parse_boot(boot, offset, image_size)
        if volume is not None:
            volumes.append(volume)
    return volumes


def detect_volumes(image_path: Path | str) -> list[Volume]:
    path = Path(image_path)
    image_size = path.stat().st_size
    volumes: list[Volume] = []
    with path.open("rb") as handle:
        first = _read_at(handle, 0, 512)
        raw = _parse_boot(first, 0, image_size)
        if raw is not None:
            return [raw]
        if len(first) < 512 or first[510:512] != b"\x55\xaa":
            return []
        for index in range(4):
            entry = first[446 + index * 16 : 446 + (index + 1) * 16]
            ptype = entry[4]
            if ptype == 0:
                continue
            lba = _u32(entry, 8)
            sectors = _u32(entry, 12)
            if sectors == 0 or lba == 0:
                continue
            offset = lba * 512
            if offset >= image_size:
                continue
            if ptype == 0xEE:
                gpt_volumes = _detect_gpt(handle, image_size)
                volumes.extend(gpt_volumes)
                continue
            if ptype not in FAT32_TYPES | {EXFAT_TYPE, 0x06, 0x04, 0x01}:
                continue
            boot = _read_at(handle, offset, 512)
            volume = _parse_boot(boot, offset, image_size)
            if volume is not None:
                volumes.append(volume)
    unique: dict[tuple[int, str], Volume] = {(v.offset, v.fstype): v for v in volumes}
    return sorted(unique.values(), key=lambda item: item.offset)


def _dos_datetime(date_word: int, time_word: int, tenths: int = 0) -> str | None:
    if date_word == 0:
        return None
    year = 1980 + ((date_word >> 9) & 0x7F)
    month = (date_word >> 5) & 0x0F
    day = date_word & 0x1F
    hour = (time_word >> 11) & 0x1F
    minute = (time_word >> 5) & 0x3F
    second = (time_word & 0x1F) * 2 + (1 if tenths >= 100 else 0)
    try:
        return datetime(year, month, day, hour, minute, min(second, 59)).isoformat(timespec="seconds")
    except ValueError:
        return None


def _exfat_datetime(timestamp: int, centiseconds: int = 0) -> str | None:
    if timestamp == 0:
        return None
    second = (timestamp & 0x1F) * 2
    minute = (timestamp >> 5) & 0x3F
    hour = (timestamp >> 11) & 0x1F
    day = (timestamp >> 16) & 0x1F
    month = (timestamp >> 21) & 0x0F
    year = 1980 + ((timestamp >> 25) & 0x7F)
    try:
        return datetime(year, month, day, hour, minute, min(second, 59)).isoformat(timespec="seconds")
    except ValueError:
        return None


def _lfn_chunk(entry: bytes) -> str:
    raw = entry[1:11] + entry[14:26] + entry[28:32]
    chars = []
    for index in range(0, len(raw), 2):
        code = raw[index] | (raw[index + 1] << 8)
        if code in (0x0000, 0xFFFF):
            break
        chars.append(code)
    return bytes().join(struct.pack("<H", code) for code in chars).decode("utf-16le", "replace")


def _short_name(entry: bytes) -> str:
    base = entry[0:8].decode("cp437", "replace").rstrip(" ")
    ext = entry[8:11].decode("cp437", "replace").rstrip(" ")
    if entry[0] == 0xE5:
        base = "?" + base[1:]
    flags = entry[12]
    if flags & 0x08:
        base = base.lower()
    if flags & 0x10:
        ext = ext.lower()
    return f"{base}.{ext}" if ext else base


class FatWalker:
    def __init__(self, image_path: Path | str, volume: Volume, handle=None) -> None:
        self.image_path = Path(image_path)
        self.volume = volume
        self._handle = handle or self.image_path.open("rb")
        self._owns_handle = handle is None
        self._fat_cache: dict[int, bytes] = {}

    def close(self) -> None:
        if self._owns_handle and self._handle is not None:
            self._handle.close()
            self._handle = None

    def __enter__(self) -> "FatWalker":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _fat_bytes(self, position: int, length: int) -> bytes:
        page_size = 1 << 20
        page = position // page_size
        end_page = (position + length - 1) // page_size
        parts = []
        for number in range(page, end_page + 1):
            data = self._fat_cache.get(number)
            if data is None:
                if len(self._fat_cache) > 16:
                    self._fat_cache.clear()
                self._fat_cache[number] = _read_at(
                    self._handle, self.volume.fat_offset_bytes + number * page_size, page_size
                )
                data = self._fat_cache[number]
            parts.append(data)
        joined = b"".join(parts)
        start = position - page * page_size
        return joined[start : start + length]

    def fat_next(self, cluster: int) -> int:
        if cluster < 2 or cluster >= self.volume.cluster_count + 2:
            return 0
        raw = self._fat_bytes(cluster * 4, 4)
        if len(raw) != 4:
            return 0
        value = _u32(raw, 0)
        if self.volume.fstype == "fat32":
            value &= 0x0FFFFFFF
            if value >= 0x0FFFFFF8:
                return 0xFFFFFFFF
            if value in (0, 1, 0x0FFFFFF7) or value >= self.volume.cluster_count + 2:
                return 0
            return value
        if value >= 0xFFFFFFF8:
            return 0xFFFFFFFF
        if value in (0, 1, 0xFFFFFFF7) or value >= self.volume.cluster_count + 2:
            return 0
        return value

    def chain(self, start_cluster: int, limit: int | None = None) -> tuple[list[int], bool]:
        if start_cluster < 2 or start_cluster >= self.volume.cluster_count + 2:
            return [], False
        clusters: list[int] = []
        seen: set[int] = set()
        current = start_cluster
        while 2 <= current < self.volume.cluster_count + 2:
            if current in seen:
                return clusters, False
            seen.add(current)
            clusters.append(current)
            if limit is not None and len(clusters) >= limit:
                return clusters, True
            nxt = self.fat_next(current)
            if nxt == 0xFFFFFFFF:
                return clusters, True
            if nxt == 0:
                return clusters, False
            current = nxt
        return clusters, False

    def clusters_to_extents(self, clusters: list[int], length: int) -> list[dict[str, int]]:
        if length <= 0 or not clusters:
            return []
        extents: list[dict[str, int]] = []
        remaining = length
        for cluster in clusters:
            if remaining <= 0:
                break
            take = min(self.volume.cluster_size, remaining)
            offset = self.volume.cluster_offset(cluster)
            if extents and extents[-1]["offset"] + extents[-1]["length"] == offset:
                extents[-1]["length"] += take
            else:
                extents.append({"offset": offset, "length": take})
            remaining -= take
        return extents

    def read_cluster(self, cluster: int) -> bytes:
        return _read_at(self._handle, self.volume.cluster_offset(cluster), self.volume.cluster_size)

    def directory_clusters(self, start_cluster: int, allow_contiguous: bool) -> tuple[list[int], bool]:
        if start_cluster < 2 or start_cluster >= self.volume.cluster_count + 2:
            return [], False
        clusters, complete = self.chain(start_cluster, limit=1024)
        if complete and clusters:
            return clusters, True
        if not allow_contiguous:
            return clusters, complete
        contiguous = [start_cluster]
        raw = self.read_cluster(start_cluster)
        for offset in range(0, len(raw), 32):
            if raw[offset] == 0x00:
                break
        for index in range(1, 256):
            candidate = start_cluster + index
            if candidate >= self.volume.cluster_count + 2:
                break
            data = self.read_cluster(candidate)
            if not data or data == b"\x00" * len(data):
                break
            contiguous.append(candidate)
            if b"\x00" * 32 in b"".join(data[i : i + 32] for i in range(0, len(data), 32)):
                break
        return contiguous, len(contiguous) >= 1

    def _parse_fat32_dir(
        self, clusters: list[int], inherited_deleted: bool
    ) -> Iterator[DirEntry]:
        raw = b"".join(self.read_cluster(cluster) for cluster in clusters)
        lfn: list[str] = []
        lfn_deleted = False
        for offset in range(0, len(raw) - 31, 32):
            entry = raw[offset : offset + 32]
            first = entry[0]
            if first == 0x00:
                break
            is_deleted = first == 0xE5 or inherited_deleted
            attrs = entry[11]
            if attrs == 0x0F:
                lfn.append(_lfn_chunk(entry))
                lfn_deleted = lfn_deleted or first == 0xE5
                continue
            long_name = "".join(reversed(lfn)).strip("\x00 ") if lfn else None
            lfn = []
            lfn_deleted = False
            if attrs & 0x08:
                continue
            short = _short_name(entry)
            name = long_name or short
            if name in (".", "..", "") or name.startswith("._"):
                continue
            high = _u16(entry, 20)
            low = _u16(entry, 26)
            first_cluster = (high << 16) | low
            size = _u32(entry, 28)
            ctime = _dos_datetime(_u16(entry, 16), _u16(entry, 14), entry[13])
            mtime = _dos_datetime(_u16(entry, 24), _u16(entry, 22))
            yield DirEntry(
                name=name,
                short_name=short,
                deleted=is_deleted or lfn_deleted,
                is_dir=bool(attrs & 0x10),
                first_cluster=first_cluster,
                size=size,
                mtime=mtime,
                ctime=ctime,
                attrs=attrs,
            )

    def _parse_exfat_dir(
        self, clusters: list[int], inherited_deleted: bool
    ) -> Iterator[DirEntry]:
        raw = b"".join(self.read_cluster(cluster) for cluster in clusters)
        index = 0
        total = len(raw) // 32
        while index < total:
            entry = raw[index * 32 : (index + 1) * 32]
            entry_type = entry[0]
            if entry_type == 0x00:
                break
            base_type = entry_type & 0x7F
            in_use = bool(entry_type & 0x80)
            if base_type == 0x05:  # File directory entry
                secondary_count = entry[1]
                attrs = _u16(entry, 4)
                create_ts = _u32(entry, 8)
                modify_ts = _u32(entry, 12)
                create_10ms = entry[20]
                modify_10ms = entry[21]
                name_parts: list[str] = []
                stream: bytes | None = None
                set_deleted = (not in_use) or inherited_deleted
                for extra in range(1, secondary_count + 1):
                    if index + extra >= total:
                        break
                    sec = raw[(index + extra) * 32 : (index + extra + 1) * 32]
                    sec_type = sec[0] & 0x7F
                    if not (sec[0] & 0x80):
                        set_deleted = True
                    if sec_type == 0x40:  # Stream extension
                        stream = sec
                    elif sec_type == 0x41:  # File name
                        name_len = stream[3] if stream is not None else 15
                        chars = sec[2:32]
                        text = chars.decode("utf-16le", "replace")
                        text = text.split("\x00", 1)[0]
                        name_parts.append(text[: max(0, name_len)])
                if stream is not None:
                    flags = stream[1]
                    first_cluster = _u32(stream, 16)
                    size = _u64(stream, 24)
                    name = "".join(name_parts).strip("\x00 ")
                    if name and name not in (".", "..") and not (attrs & 0x08):
                        yield DirEntry(
                            name=name,
                            short_name=name,
                            deleted=set_deleted,
                            is_dir=bool(attrs & 0x10),
                            first_cluster=first_cluster,
                            size=size,
                            mtime=_exfat_datetime(modify_ts, modify_10ms),
                            ctime=_exfat_datetime(create_ts, create_10ms),
                            attrs=attrs,
                            no_fat_chain=bool(flags & 0x02),
                        )
                index += secondary_count + 1
                continue
            index += 1

    def parse_directory(
        self, clusters: list[int], inherited_deleted: bool
    ) -> list[DirEntry]:
        generator = (
            self._parse_fat32_dir(clusters, inherited_deleted)
            if self.volume.fstype == "fat32"
            else self._parse_exfat_dir(clusters, inherited_deleted)
        )
        return list(generator)

    def recover_items(
        self,
        progress: Callable[[float, str], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> list[Item]:
        root_clusters, root_complete = self.directory_clusters(
            self.volume.root_cluster, allow_contiguous=self.volume.fstype == "fat32"
        )
        if not root_clusters:
            raise FilesystemError("root directory cluster is unreadable")
        items: list[Item] = []
        visited: set[int] = set()
        scanned_dirs = 0

        def walk(clusters: list[int], prefix: str, inherited_deleted: bool, depth: int) -> None:
            nonlocal scanned_dirs
            if cancel is not None and cancel():
                raise FilesystemError("cancelled")
            if depth > 32 or not clusters:
                return
            start = clusters[0]
            if start in visited:
                return
            visited.add(start)
            scanned_dirs += 1
            if progress is not None:
                progress(min(0.95, scanned_dirs / (scanned_dirs + 8)), f"디렉터리 분석: {prefix or '/'}")
            entries = self.parse_directory(clusters, inherited_deleted)
            for entry in entries:
                child_path = f"{prefix}/{entry.name}" if prefix else entry.name
                if entry.is_dir:
                    if entry.first_cluster < 2:
                        continue
                    child_clusters, _ = self.directory_clusters(
                        entry.first_cluster,
                        allow_contiguous=entry.deleted or inherited_deleted or self.volume.fstype == "exfat",
                    )
                    if child_clusters:
                        walk(
                            child_clusters,
                            child_path,
                            inherited_deleted or entry.deleted,
                            depth + 1,
                        )
                    continue
                if entry.size <= 0 or entry.first_cluster < 2:
                    continue
                needed = math.ceil(entry.size / self.volume.cluster_size)
                source_deleted = inherited_deleted or entry.deleted
                chain_kind = "fat"
                selected: list[int]
                complete = False
                chain: list[int] = []
                if entry.no_fat_chain:
                    fallback = list(
                        range(entry.first_cluster, entry.first_cluster + needed)
                    )
                    if fallback[-1] >= self.volume.cluster_count + 2:
                        continue
                    selected = fallback
                    chain_kind = "contiguous"
                    complete = True
                else:
                    chain, complete = self.chain(entry.first_cluster, limit=needed)
                    selected = chain
                if len(selected) < needed:
                    if entry.no_fat_chain or source_deleted:
                        fallback = list(
                            range(entry.first_cluster, entry.first_cluster + needed)
                        )
                        if fallback[-1] >= self.volume.cluster_count + 2:
                            continue
                        selected = fallback
                        chain_kind = "contiguous_fallback"
                    else:
                        continue
                extents = self.clusters_to_extents(selected[:needed], entry.size)
                if not extents:
                    continue
                recipe = recipe_from_extents(extents)
                item = item_from_recipe(
                    origin="directory" if source_deleted else "existing",
                    name=entry.name,
                    relative_path=child_path,
                    recipe=recipe,
                    mtime=entry.mtime,
                    size=entry.size,
                    evidence={
                        "filesystem": self.volume.fstype,
                        "first_cluster": entry.first_cluster,
                        "cluster_size": self.volume.cluster_size,
                        "cluster_base": self.volume.heap_offset_bytes,
                        "needed_clusters": needed,
                        "fat_chain_complete": complete and len(chain) >= needed,
                        "recovery_chain": chain_kind,
                        "fragmented": len(extents) > 1,
                        "volume_offset": self.volume.offset,
                        "deleted": source_deleted,
                    },
                )
                items.append(item)

        walk(root_clusters, "", False, 0)
        return items


def recover_directory_items(
    image_path: Path | str,
    progress: Callable[[float, str], None] | None = None,
    cancel: Callable[[], bool] | None = None,
    volumes: list[Volume] | None = None,
) -> list[Item]:
    path = Path(image_path)
    found_volumes = volumes if volumes is not None else detect_volumes(path)
    items: list[Item] = []
    with path.open("rb") as handle:
        for index, volume in enumerate(found_volumes):
            walker = FatWalker(path, volume, handle=handle)
            try:
                part = walker.recover_items(
                    progress=(
                        (lambda fraction, message, i=index, total=len(found_volumes): progress(
                            (i + fraction) / max(1, total), message
                        ))
                        if progress is not None
                        else None
                    ),
                    cancel=cancel,
                )
            except RecipeError:
                part = []
            items.extend(part)
    return items
