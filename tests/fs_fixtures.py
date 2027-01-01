from __future__ import annotations

import struct
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

SECTOR = 512


@dataclass
class FileSpec:
    name: str
    data: bytes
    clusters: list[int] | None = None
    deleted: bool = False
    clear_chain: bool = True
    mtime: tuple[int, int, int, int, int, int] = (2024, 5, 17, 14, 30, 12)
    attr: int = 0x20
    no_fat_chain: bool = False


def _dos_date(year: int, month: int, day: int) -> int:
    return ((year - 1980) << 9) | (month << 5) | day


def _dos_time(hour: int, minute: int, second: int) -> int:
    return (hour << 11) | (minute << 5) | (second // 2)


def _short_name(name: str) -> bytes:
    upper = name.upper().replace(" ", "_")
    if "." in upper:
        base, ext = upper.rsplit(".", 1)
    else:
        base, ext = upper, ""
    base = base[:8].ljust(8)[:8]
    ext = ext[:3].ljust(3)[:3]
    return base.encode("ascii", "replace") + ext.encode("ascii", "replace")


def _lfn_entries(name: str) -> list[bytes]:
    chars = [ord(ch) for ch in name] + [0]
    while len(chars) % 13:
        chars.append(0xFFFF)
    chunks = [chars[i : i + 13] for i in range(0, len(chars), 13)]
    entries = []
    for index, chunk in enumerate(chunks):
        seq = index + 1
        if index == len(chunks) - 1:
            seq |= 0x40
        entry = bytearray(32)
        entry[0] = seq
        entry[11] = 0x0F
        raw = b"".join(struct.pack("<H", value) for value in chunk)
        entry[1:11] = raw[0:10]
        entry[14:26] = raw[10:22]
        entry[28:32] = raw[22:26]
        entries.append(bytes(entry))
    entries.reverse()  # Highest sequence number first on disk.
    return entries


def _fat32_entry(name: str, first_cluster: int, size: int, attr: int, when) -> bytes:
    entry = bytearray(32)
    short = _short_name(name)
    entry[0:11] = short
    entry[11] = attr
    date = _dos_date(*when[:3])
    time = _dos_time(*when[3:])
    struct.pack_into("<H", entry, 14, time)
    struct.pack_into("<H", entry, 16, date)
    struct.pack_into("<H", entry, 18, date)
    struct.pack_into("<H", entry, 20, (first_cluster >> 16) & 0xFFFF)
    struct.pack_into("<H", entry, 22, time)
    struct.pack_into("<H", entry, 24, date)
    struct.pack_into("<H", entry, 26, first_cluster & 0xFFFF)
    struct.pack_into("<I", entry, 28, size)
    return bytes(entry)


def build_fat32_image(path: Path | str, files: list[FileSpec], *, quick_format: bool = False) -> Path:
    image_path = Path(path)
    partition_lba = 2048
    volume_sectors = 6000
    reserved = 32
    num_fats = 2
    fat_sectors = 48
    heap_sector = reserved + num_fats * fat_sectors
    root_cluster = 2
    total_sectors = partition_lba + volume_sectors
    image = bytearray(total_sectors * SECTOR)
    mbr = memoryview(image)[0:SECTOR]
    mbr[510:512] = b"\x55\xaa"
    entry = 446
    image[entry] = 0x00
    image[entry + 4] = 0x0C
    struct.pack_into("<I", image, entry + 8, partition_lba)
    struct.pack_into("<I", image, entry + 12, volume_sectors)

    vol = partition_lba * SECTOR
    boot = memoryview(image)[vol : vol + SECTOR]
    boot[0:3] = b"\xeb\x58\x90"
    boot[3:11] = b"MSDOS5.0"
    struct.pack_into("<H", boot, 11, SECTOR)
    boot[13] = 1
    struct.pack_into("<H", boot, 14, reserved)
    boot[16] = num_fats
    struct.pack_into("<H", boot, 17, 0)
    struct.pack_into("<H", boot, 19, 0)
    boot[21] = 0xF8
    struct.pack_into("<H", boot, 22, 0)
    struct.pack_into("<I", boot, 32, volume_sectors)
    struct.pack_into("<I", boot, 36, fat_sectors)
    struct.pack_into("<I", boot, 44, root_cluster)
    boot[510:512] = b"\x55\xaa"

    fat_base = vol + reserved * SECTOR
    fat_bytes = fat_sectors * SECTOR
    fat = [0] * (fat_bytes // 4)
    fat[0] = 0x0FFFFFF8
    fat[1] = 0x0FFFFFFF
    fat[root_cluster] = 0x0FFFFFFF

    cluster_size = SECTOR

    def cluster_offset(cluster: int) -> int:
        return vol + heap_sector * SECTOR + (cluster - 2) * cluster_size

    next_free = 8
    root_entries: list[bytes] = []
    for spec in files:
        needed = (len(spec.data) + cluster_size - 1) // cluster_size
        if spec.clusters is None:
            chosen = list(range(next_free, next_free + needed))
            next_free = chosen[-1] + 1
        else:
            chosen = list(spec.clusters)
            assert len(chosen) >= needed
            chosen = chosen[:needed]
        for index, cluster in enumerate(chosen):
            chunk = spec.data[index * cluster_size : (index + 1) * cluster_size]
            start = cluster_offset(cluster)
            image[start : start + len(chunk)] = chunk
            if not (spec.deleted and spec.clear_chain):
                if index + 1 < len(chosen):
                    fat[cluster] = chosen[index + 1]
                else:
                    fat[cluster] = 0x0FFFFFFF
        lfn = _lfn_entries(spec.name)
        sfn = bytearray(_fat32_entry(spec.name, chosen[0], len(spec.data), spec.attr, spec.mtime))
        if spec.deleted:
            for lfn_entry in lfn:
                root_entries.append(b"\xe5" + lfn_entry[1:])
            sfn[0] = 0xE5
            root_entries.append(bytes(sfn))
        else:
            root_entries.extend(lfn)
            root_entries.append(bytes(sfn))

    if quick_format:
        fat = [0] * (fat_bytes // 4)
        fat[0] = 0x0FFFFFF8
        fat[1] = 0x0FFFFFFF
        fat[root_cluster] = 0x0FFFFFFF
        root_entries = []

    root_raw = b"".join(root_entries)
    assert len(root_raw) <= cluster_size, "test fixture root directory overflow"
    root_start = cluster_offset(root_cluster)
    image[root_start : root_start + cluster_size] = b"\x00" * cluster_size
    image[root_start : root_start + len(root_raw)] = root_raw

    for copy_index in range(num_fats):
        start = fat_base + copy_index * fat_bytes
        packed = struct.pack(f"<{len(fat)}I", *fat)
        image[start : start + fat_bytes] = packed

    image_path.parent.mkdir(parents=True, exist_ok=True)
    image_path.write_bytes(image)
    return image_path


@dataclass
class ExFatSpec(FileSpec):
    pass


def _exfat_timestamp(when) -> int:
    year, month, day, hour, minute, second = when
    return (
        ((year - 1980) << 25)
        | (month << 21)
        | (day << 16)
        | (hour << 11)
        | (minute << 5)
        | (second // 2)
    )


def build_exfat_image(path: Path | str, files: list[ExFatSpec], *, quick_format: bool = False) -> Path:
    image_path = Path(path)
    partition_lba = 2048
    volume_sectors = 6000
    reserved = 24
    fat_offset = 24
    fat_length = 48
    heap_offset = 72
    cluster_size = SECTOR
    total_sectors = partition_lba + volume_sectors
    image = bytearray(total_sectors * SECTOR)
    image[510:512] = b"\x55\xaa"
    entry = 446
    image[entry + 4] = 0x07
    struct.pack_into("<I", image, entry + 8, partition_lba)
    struct.pack_into("<I", image, entry + 12, volume_sectors)

    vol = partition_lba * SECTOR
    boot = memoryview(image)[vol : vol + SECTOR]
    boot[0:3] = b"\xeb\x76\x90"
    boot[3:11] = b"EXFAT   "
    struct.pack_into("<Q", boot, 72, volume_sectors)
    struct.pack_into("<I", boot, 80, fat_offset)
    struct.pack_into("<I", boot, 84, fat_length)
    struct.pack_into("<I", boot, 88, heap_offset)
    cluster_count = volume_sectors - heap_offset
    struct.pack_into("<I", boot, 92, cluster_count)
    struct.pack_into("<I", boot, 96, 2)
    struct.pack_into("<I", boot, 100, 0x12345678)
    struct.pack_into("<H", boot, 104, 0x0100)
    boot[108] = 9
    boot[109] = 0
    boot[110] = 1
    boot[111] = 0x80
    boot[510:512] = b"\x55\xaa"

    fat_base = vol + fat_offset * SECTOR
    fat_length_bytes = fat_length * SECTOR
    fat = [0] * (fat_length_bytes // 4)
    fat[0] = 0xFFFFFFF8
    fat[1] = 0xFFFFFFFF
    fat[2] = 0xFFFFFFFF

    def cluster_offset(cluster: int) -> int:
        return vol + heap_offset * SECTOR + (cluster - 2) * cluster_size

    next_free = 8
    root_entries: list[bytes] = []
    for spec in files:
        needed = (len(spec.data) + cluster_size - 1) // cluster_size
        if spec.clusters is None:
            chosen = list(range(next_free, next_free + needed))
            next_free = chosen[-1] + 1
        else:
            chosen = list(spec.clusters[:needed])
        for index, cluster in enumerate(chosen):
            chunk = spec.data[index * cluster_size : (index + 1) * cluster_size]
            start = cluster_offset(cluster)
            image[start : start + len(chunk)] = chunk
            if not (spec.deleted and spec.clear_chain):
                fat[cluster] = chosen[index + 1] if index + 1 < len(chosen) else 0xFFFFFFFF
        timestamp = _exfat_timestamp(spec.mtime)
        file_entry = bytearray(32)
        file_entry[0] = 0x05 if spec.deleted else 0x85
        struct.pack_into("<H", file_entry, 4, spec.attr)
        struct.pack_into("<I", file_entry, 8, timestamp)
        struct.pack_into("<I", file_entry, 12, timestamp)
        struct.pack_into("<I", file_entry, 16, timestamp)
        stream = bytearray(32)
        stream[0] = 0x40 if spec.deleted else 0xC0
        stream[1] = 0x02 if spec.no_fat_chain else 0x00
        stream[3] = len(spec.name)
        struct.pack_into("<Q", stream, 8, len(spec.data))
        struct.pack_into("<I", stream, 20, chosen[0])
        struct.pack_into("<Q", stream, 24, len(spec.data))
        encoded = spec.name.encode("utf-16le")
        name_entries: list[bytes] = []
        for index in range(0, len(encoded), 30):
            name_entry = bytearray(32)
            name_entry[0] = 0x41 if spec.deleted else 0xC1
            chunk = encoded[index : index + 30]
            name_entry[2 : 2 + len(chunk)] = chunk
            name_entries.append(bytes(name_entry))
        # One stream extension entry plus ceil(name_length / 15) file-name entries.
        file_entry[1] = 1 + len(name_entries)
        root_entries.extend([bytes(file_entry), bytes(stream), *name_entries])

    if quick_format:
        fat = [0] * (fat_length_bytes // 4)
        fat[0] = 0xFFFFFFF8
        fat[1] = 0xFFFFFFFF
        fat[2] = 0xFFFFFFFF
        root_entries = []

    root_raw = b"".join(root_entries)
    assert len(root_raw) <= cluster_size, "test fixture root directory overflow"
    root_start = cluster_offset(2)
    image[root_start : root_start + cluster_size] = b"\x00" * cluster_size
    image[root_start : root_start + len(root_raw)] = root_raw
    packed = struct.pack(f"<{len(fat)}I", *fat)
    image[fat_base : fat_base + fat_length_bytes] = packed
    image_path.parent.mkdir(parents=True, exist_ok=True)
    image_path.write_bytes(image)
    return image_path
