from __future__ import annotations

import heapq
import mmap
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from .errors import SDVRError
from .filesystem import Volume
from .models import Item, item_from_recipe
from .mp4 import parse_movie
from .recipes import recipe_from_single_extent


class CarvingError(SDVRError):
    pass


@dataclass
class CarveHit:
    kind: str
    extension: str
    length: int
    evidence: dict


class MmapSliceReader:
    def __init__(self, mm: mmap.mmap, start: int, length: int) -> None:
        self.mm = mm
        self.start = start
        self.size = length

    def read_at(self, offset: int, length: int) -> bytes:
        if offset < 0 or length <= 0 or offset >= self.size:
            return b""
        end = min(self.size, offset + length)
        return self.mm[self.start + offset : self.start + end]


def _u16be(data: bytes, offset: int) -> int:
    return struct.unpack_from(">H", data, offset)[0]


def _u32le(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


def _u32be(data: bytes, offset: int) -> int:
    return struct.unpack_from(">I", data, offset)[0]


def _iso_box_end(mm: mmap.mmap, start: int, image_size: int, max_boxes: int = 512) -> tuple[int, list[tuple[str, int, int]]] | None:
    position = start
    boxes: list[tuple[str, int, int]] = []
    for _ in range(max_boxes):
        if position + 8 > image_size:
            break
        header = mm[position : position + 16]
        if len(header) < 8:
            break
        size = _u32be(header, 0)
        box_type = bytes(header[4:8]).decode("latin1")
        if not all(31 < ord(ch) < 127 for ch in box_type):
            break
        header_size = 8
        if size == 1:
            if len(header) < 16:
                break
            size = struct.unpack_from(">Q", header, 8)[0]
            header_size = 16
        elif size == 0:
            size = image_size - position
        if size < header_size or position + size > image_size:
            break
        boxes.append((box_type, position, position + size))
        position += size
        box_types = {entry[0] for entry in boxes}
        # Stop at the end of the first complete media container. Parsing on
        # would treat a following file's boxes as trailing boxes of this one.
        if "mdat" in box_types and ({"moov", "meta"} & box_types):
            break
    if not boxes:
        return None
    types = {item[0] for item in boxes}
    if "ftyp" not in types:
        return None
    if not ({"mdat", "moov", "meta"} & types):
        return None
    return position, boxes


def _jpeg_end(mm: mmap.mmap, start: int, image_size: int) -> int | None:
    if start + 4 > image_size or mm[start : start + 3] != b"\xff\xd8\xff":
        return None
    limit = min(image_size, start + 512 * 1024 * 1024)
    position = start + 2
    while position + 2 <= limit:
        if mm[position] != 0xFF:
            position += 1
            continue
        while position < limit and mm[position] == 0xFF:
            position += 1
        if position >= limit:
            return None
        marker = mm[position]
        position += 1
        if marker == 0xD9:
            return position - start
        if marker == 0xD8 or marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue
        if marker == 0x00 or position + 2 > limit:
            return None
        segment_length = _u16be(mm[position : position + 2], 0)
        if segment_length < 2 or position + segment_length > limit:
            return None
        if marker == 0xDA:
            position += segment_length
            while True:
                marker_pos = mm.find(b"\xff", position, limit)
                if marker_pos < 0:
                    return None
                next_pos = marker_pos + 1
                while next_pos < limit and mm[next_pos] == 0xFF:
                    next_pos += 1
                if next_pos >= limit:
                    return None
                code = mm[next_pos]
                if code == 0x00 or 0xD0 <= code <= 0xD7:
                    position = next_pos + 1
                    continue
                position = marker_pos
                break
        else:
            position += segment_length
    return None


def _tiff_end(mm: mmap.mmap, start: int, image_size: int) -> int | None:
    if start + 8 > image_size:
        return None
    header = mm[start : start + 8]
    if header[:2] == b"II":
        endian = "<"
    elif header[:2] == b"MM":
        endian = ">"
    else:
        return None
    if struct.unpack_from(endian + "H", header, 2)[0] != 42:
        return None
    reader = MmapSliceReader(mm, start, min(image_size - start, 512 * 1024 * 1024))
    ifd_offset = struct.unpack_from(endian + "I", header, 4)[0]
    seen: set[int] = set()
    max_end = 0
    for _ in range(8):
        if ifd_offset in seen or ifd_offset < 8 or ifd_offset + 2 > reader.size:
            break
        seen.add(ifd_offset)
        count_raw = reader.read_at(ifd_offset, 2)
        if len(count_raw) != 2:
            break
        count = struct.unpack(endian + "H", count_raw)[0]
        if count > 4096 or ifd_offset + 2 + count * 12 + 4 > reader.size:
            break
        tags: dict[int, list[int]] = {}
        for index in range(count):
            entry = reader.read_at(ifd_offset + 2 + index * 12, 12)
            if len(entry) != 12:
                break
            tag, type_id, value_count = struct.unpack_from(endian + "HHI", entry, 0)
            if tag not in (0x0111, 0x0117, 0x0144, 0x0145, 0x0110):
                continue
            width = 2 if type_id == 3 else 4 if type_id == 4 else 0
            if width == 0 or value_count > 2_000_000:
                continue
            total = width * value_count
            if total <= 4:
                raw = entry[8 : 8 + total]
            else:
                value_offset = struct.unpack_from(endian + "I", entry, 8)[0]
                raw = reader.read_at(value_offset, total)
            if len(raw) != total:
                continue
            fmt = "H" if width == 2 else "I"
            values = list(struct.unpack(endian + str(value_count) + fmt, raw))
            tags[tag] = values
        for offsets_tag, counts_tag in ((0x0111, 0x0117), (0x0144, 0x0145)):
            offsets = tags.get(offsets_tag, [])
            counts = tags.get(counts_tag, [])
            for offset, length in zip(offsets, counts):
                max_end = max(max_end, int(offset) + int(length))
        next_raw = reader.read_at(ifd_offset + 2 + count * 12, 4)
        if len(next_raw) != 4:
            break
        next_ifd = struct.unpack(endian + "I", next_raw)[0]
        if next_ifd <= ifd_offset:
            break
        ifd_offset = next_ifd
    if max_end <= 0 or max_end > image_size - start:
        return None
    return max_end


def _zip_end(mm: mmap.mmap, start: int, image_size: int) -> tuple[int, str, str] | None:
    limit = min(image_size, start + 512 * 1024 * 1024)
    eocd = start + 4
    while True:
        found = mm.find(b"PK\x05\x06", eocd, limit)
        if found < 0:
            return None
        if found + 22 > limit:
            return None
        comment_len = _u16le(mm, found + 20)
        end = found + 22 + comment_len
        if end <= limit:
            comment = mm[found + 22 : end]
            if len(comment) == comment_len:
                head = mm[start : min(end, start + 65536)]
                if b"word/" in head and b"[Content_Types].xml" in head:
                    return end - start, ".docx", "docx"
                if b"xl/" in head and b"[Content_Types].xml" in head:
                    return end - start, ".xlsx", "xlsx"
                if b"ppt/" in head and b"[Content_Types].xml" in head:
                    return end - start, ".pptx", "pptx"
                return end - start, ".zip", "zip"
        eocd = found + 4


def _u16le(data: bytes, offset: int) -> int:
    return data[offset] | (data[offset + 1] << 8)


def _mp3_end(mm: mmap.mmap, start: int, image_size: int) -> int | None:
    position = start
    limit = min(image_size, start + 512 * 1024 * 1024)
    id3_end = start
    if mm[position : position + 3] == b"ID3" and position + 10 <= limit:
        size_bytes = mm[position + 6 : position + 10]
        if all(byte < 0x80 for byte in size_bytes):
            tag_size = (
                (size_bytes[0] << 21)
                | (size_bytes[1] << 14)
                | (size_bytes[2] << 7)
                | size_bytes[3]
            )
            id3_end = position + 10 + tag_size
            if id3_end >= limit:
                return id3_end - start
            position = id3_end
    else:
        position = start
    frames = 0
    frame_position = position
    while frame_position + 4 <= limit and frames < 500000:
        header = mm[frame_position : frame_position + 4]
        if header[0] != 0xFF or (header[1] & 0xE0) != 0xE0:
            break
        version_bits = (header[1] >> 3) & 0x03
        layer_bits = (header[1] >> 1) & 0x03
        bitrate_index = header[2] >> 4
        sample_index = (header[2] >> 2) & 0x03
        padding = (header[2] >> 1) & 0x01
        if version_bits == 1 or layer_bits == 0 or bitrate_index in (0, 15) or sample_index == 3:
            break
        if version_bits == 3:  # MPEG1
            bitrates = (0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448)
            rates = (44100, 48000, 32000)
            samples = 1152
            layer = 4 - layer_bits
            if layer == 3:
                bitrates = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
            elif layer == 4:
                bitrates = (0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256)
            elif layer == 2:
                bitrates = (0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256)
        else:  # MPEG2/2.5
            bitrates = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
            rates = (22050, 24000, 16000) if version_bits == 2 else (11025, 12000, 8000)
            samples = 576 if layer_bits != 3 else 1152
        bitrate = bitrates[bitrate_index] * 1000
        sample_rate = rates[sample_index]
        if bitrate == 0 or sample_rate == 0:
            break
        if layer_bits == 3:
            frame_length = (12 * bitrate // sample_rate + padding) * 4
        else:
            frame_length = samples // 8 * bitrate // sample_rate + padding
        if frame_length < 24 or frame_position + frame_length > limit:
            break
        frames += 1
        frame_position += frame_length
    required_frames = 1 if id3_end > start else 2
    if frames < required_frames:
        return None
    return frame_position - start


def _carve_at(mm: mmap.mmap, image_size: int, hit_offset: int, signature: bytes) -> CarveHit | None:
    if signature == b"ftyp":
        start = hit_offset - 4
        if start < 0:
            return None
        result = _iso_box_end(mm, start, image_size)
        if result is None:
            return None
        end, boxes = result
        length = end - start
        if length < 4096:
            return None
        brand = bytes(mm[start + 8 : start + 12])
        box_types = {item[0] for item in boxes}
        if brand in {b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"heim", b"heis"}:
            return CarveHit("image", ".heic", length, {"signature": "ftyp", "brand": brand.decode("latin1")})
        if brand == b"avif":
            return CarveHit("image", ".avif", length, {"signature": "ftyp", "brand": "avif"})
        if brand in {b"M4A ", b"M4B ", b"F4A "} or (brand == b"M4A " and "moov" in box_types):
            return CarveHit("audio", ".m4a", length, {"signature": "ftyp", "brand": brand.decode("latin1")})
        if "mdat" not in box_types and "moov" not in box_types:
            return None
        evidence = {"signature": "ftyp", "brand": brand.decode("latin1")}
        try:
            movie = parse_movie(MmapSliceReader(mm, start, length))
            track = movie.video if movie else None
            if track is not None:
                evidence["codec"] = track.codec
                evidence["width"] = track.width
                evidence["height"] = track.height
                if 0 < track.width <= 720 and 0 < track.height <= 576:
                    evidence["proxy_inferred"] = True
        except Exception:
            pass
        return CarveHit("video", ".mov" if brand == b"qt  " else ".mp4", length, evidence)

    if signature == b"\xff\xd8\xff":
        length = _jpeg_end(mm, hit_offset, image_size)
        if length is None or length < 2048:
            return None
        return CarveHit("image", ".jpg", length, {"signature": "jpeg", "brand": "jpeg"})

    if signature in (b"II*\x00", b"MM\x00*"):
        length = _tiff_end(mm, hit_offset, image_size)
        if length is None or length < 4096:
            return None
        return CarveHit("image", ".raw", length, {"signature": "tiff", "brand": "raw"})

    if signature == b"%PDF-":
        limit = min(image_size, hit_offset + 512 * 1024 * 1024)
        eof = mm.find(b"%%EOF", hit_offset + 5, limit)
        if eof < 0:
            return None
        end = eof + 5
        while end < image_size and (end - (eof + 5)) < 2 and mm[end] in (0x0A, 0x0D):
            end += 1
        length = end - hit_offset
        if length < 512:
            return None
        return CarveHit("document", ".pdf", length, {"signature": "pdf", "brand": "pdf"})

    if signature == b"PK\x03\x04":
        result = _zip_end(mm, hit_offset, image_size)
        if result is None:
            return None
        length, extension, brand = result
        if length < 512:
            return None
        return CarveHit("document", extension, length, {"signature": "zip", "brand": brand})

    if signature == b"RIFF":
        if hit_offset + 12 > image_size or bytes(mm[hit_offset + 8 : hit_offset + 12]) != b"WAVE":
            return None
        length = 8 + _u32le(mm, hit_offset + 4)
        if length < 44 or hit_offset + length > image_size:
            return None
        return CarveHit("audio", ".wav", length, {"signature": "riff", "brand": "wav"})

    if signature == b"ID3":
        length = _mp3_end(mm, hit_offset, image_size)
        if length is None or length < 512:
            return None
        return CarveHit("audio", ".mp3", length, {"signature": "id3", "brand": "mp3"})
    return None


SIGNATURES = (
    b"ftyp",
    b"\xff\xd8\xff",
    b"II*\x00",
    b"MM\x00*",
    b"%PDF-",
    b"PK\x03\x04",
    b"RIFF",
    b"ID3",
)


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not ranges:
        return []
    ordered = sorted(ranges)
    merged = [list(ordered[0])]
    for start, end in ordered[1:]:
        if start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(item[0], item[1]) for item in merged]


def _fully_covered(start: int, end: int, ranges: list[tuple[int, int]]) -> bool:
    for range_start, range_end in ranges:
        if range_start <= start and end <= range_end:
            return True
        if range_start > start:
            break
    return False


def carve_image(
    image_path: Path | str,
    *,
    skip_ranges: list[tuple[int, int]] | None = None,
    volumes: list[Volume] | None = None,
    progress: Callable[[float, str], None] | None = None,
    cancel: Callable[[], bool] | None = None,
    on_item: Callable[[Item], None] | None = None,
    on_checkpoint: Callable[[int], None] | None = None,
    start_offset: int = 0,
) -> list[Item]:
    path = Path(image_path)
    image_size = path.stat().st_size
    if image_size == 0:
        return []
    covered = _merge_ranges(skip_ranges or [])
    items: list[Item] = []
    with path.open("rb") as handle:
        try:
            mm = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
        except (ValueError, OSError) as exc:
            raise CarvingError(f"could not map image for carving: {exc}") from exc
        try:
            heap: list[tuple[int, int, bytes]] = []
            for sig_index, signature in enumerate(SIGNATURES):
                found = mm.find(signature, max(0, start_offset))
                if found >= 0:
                    heapq.heappush(heap, (found, sig_index, signature))
            last_container_end = -1
            last_checkpoint = max(0, start_offset)
            while heap:
                if cancel is not None and cancel():
                    raise CarvingError("cancelled")
                position, sig_index, signature = heapq.heappop(heap)
                if on_checkpoint is not None and position - last_checkpoint >= 8 * 1024 * 1024:
                    on_checkpoint(position)
                    last_checkpoint = position
                if progress is not None:
                    progress(min(0.99, position / max(1, image_size)), f"카빙 스캔 {position / max(1, image_size):.0%}")
                next_found = mm.find(signature, position + 1)
                if next_found >= 0:
                    heapq.heappush(heap, (next_found, sig_index, signature))
                candidate_start = position - 4 if signature == b"ftyp" else position
                if candidate_start < last_container_end:
                    continue
                try:
                    hit = _carve_at(mm, image_size, position, signature)
                except Exception:
                    hit = None
                if hit is None:
                    continue
                end = candidate_start + hit.length
                if _fully_covered(candidate_start, end, covered):
                    continue
                name = f"carved_{candidate_start:012X}{hit.extension}"
                relative_path = f"carved/{name}"
                evidence = dict(hit.evidence)
                evidence["carve_offset"] = candidate_start
                evidence["length"] = hit.length
                if volumes:
                    for volume in volumes:
                        if volume.offset <= candidate_start < volume.offset + volume.size:
                            evidence["cluster_size"] = volume.cluster_size
                            evidence["cluster_base"] = volume.heap_offset_bytes
                            evidence["filesystem"] = volume.fstype
                            break
                item = item_from_recipe(
                    origin="carved",
                    name=name,
                    relative_path=relative_path,
                    recipe=recipe_from_single_extent(candidate_start, hit.length),
                    kind=hit.kind,
                    size=hit.length,
                    proxy=bool(evidence.get("proxy_inferred")),
                    evidence=evidence,
                )
                items.append(item)
                if on_item is not None:
                    on_item(item)
                last_container_end = max(last_container_end, end)
            if on_checkpoint is not None:
                on_checkpoint(image_size)
        finally:
            mm.close()
    return items
