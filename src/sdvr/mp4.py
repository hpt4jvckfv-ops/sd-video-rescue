from __future__ import annotations

import bisect
import math
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Protocol

from .errors import SDVRError


class Mp4Error(SDVRError):
    pass


class Reader(Protocol):
    size: int

    def read_at(self, offset: int, length: int) -> bytes:
        ...


@dataclass(frozen=True)
class Box:
    type: str
    start: int
    size: int
    header_size: int
    data_start: int
    end: int

    @property
    def data_size(self) -> int:
        return self.end - self.data_start


@dataclass
class Chunk:
    index: int
    offset: int
    first_sample: int
    sample_count: int
    total_size: int


@dataclass
class Track:
    track_id: int
    handler: str
    codec: str | None = None
    width: int = 0
    height: int = 0
    timescale: int = 0
    duration: int = 0
    sample_sizes: list[int] = field(default_factory=list)
    chunk_offsets: list[int] = field(default_factory=list)
    stsc: list[tuple[int, int, int]] = field(default_factory=list)
    stts: list[tuple[int, int]] = field(default_factory=list)
    codec_config: bytes | None = None
    length_size: int = 4
    stsd_raw: bytes | None = None
    sample_entry_type: str | None = None

    @property
    def sample_count(self) -> int:
        return len(self.sample_sizes)

    @property
    def is_video(self) -> bool:
        return self.handler == "vide"

    @property
    def family(self) -> str | None:
        if self.codec in ("avc1", "avc3"):
            return "h264"
        if self.codec in ("hvc1", "hev1"):
            return "hevc"
        return None


@dataclass
class Movie:
    boxes: list[Box]
    tracks: list[Track]
    movie_timescale: int = 1000
    ftyp: bytes | None = None

    @property
    def video(self) -> Track | None:
        for track in self.tracks:
            if track.is_video and track.sample_count > 0:
                return track
        return None


@dataclass
class Validation:
    valid: bool
    first_bad_sample: int | None
    checked_samples: int
    error: str = ""


def _u16(data: bytes, offset: int) -> int:
    return struct.unpack_from(">H", data, offset)[0]


def _u32(data: bytes, offset: int) -> int:
    return struct.unpack_from(">I", data, offset)[0]


def _u64(data: bytes, offset: int) -> int:
    return struct.unpack_from(">Q", data, offset)[0]


def read_box_header(reader: Reader, position: int, limit: int | None = None) -> Box | None:
    end_limit = reader.size if limit is None else min(limit, reader.size)
    if position < 0 or position + 8 > end_limit:
        return None
    header = reader.read_at(position, min(16, end_limit - position))
    if len(header) < 8:
        return None
    size = _u32(header, 0)
    box_type = header[4:8].decode("latin1")
    if not all(31 < ord(ch) < 127 for ch in box_type):
        return None
    header_size = 8
    if size == 1:
        if len(header) < 16:
            return None
        size = _u64(header, 8)
        header_size = 16
    elif size == 0:
        size = end_limit - position
    if size < header_size or position + size > end_limit:
        return None
    return Box(
        type=box_type,
        start=position,
        size=int(size),
        header_size=header_size,
        data_start=position + header_size,
        end=position + int(size),
    )


def iter_boxes(reader: Reader, start: int, end: int, max_boxes: int = 100000) -> list[Box]:
    boxes: list[Box] = []
    position = start
    while position + 8 <= end and len(boxes) < max_boxes:
        box = read_box_header(reader, position, end)
        if box is None:
            break
        boxes.append(box)
        position = box.end
    return boxes


def child_boxes(reader: Reader, box: Box, max_boxes: int = 100000) -> list[Box]:
    return iter_boxes(reader, box.data_start, box.end, max_boxes=max_boxes)


def _first_child(reader: Reader, box: Box, box_type: str) -> Box | None:
    for child in child_boxes(reader, box):
        if child.type == box_type:
            return child
    return None


def _descend(reader: Reader, box: Box, path: Iterable[str]) -> Box | None:
    current: Box | None = box
    for name in path:
        if current is None:
            return None
        current = _first_child(reader, current, name)
    return current


def _read_payload(reader: Reader, box: Box, max_bytes: int = 64 * 1024 * 1024) -> bytes:
    if box.data_size > max_bytes:
        raise Mp4Error(f"box {box.type} is too large to parse")
    return reader.read_at(box.data_start, box.data_size)


def _parse_tkhd(reader: Reader, trak: Box) -> tuple[int, int, int]:
    box = _first_child(reader, trak, "tkhd")
    if box is None:
        return 0, 0, 0
    payload = _read_payload(reader, box, 4096)
    if len(payload) < 84:
        return 0, 0, 0
    version = payload[0]
    if version == 1 and len(payload) >= 96:
        track_id = _u32(payload, 20)
        duration = _u64(payload, 28)
    else:
        track_id = _u32(payload, 12)
        duration = _u32(payload, 20)
    width = _u32(payload, len(payload) - 8) / 65536.0
    height = _u32(payload, len(payload) - 4) / 65536.0
    return track_id, int(width), int(height)


def _parse_mdhd(reader: Reader, mdia: Box) -> tuple[int, int]:
    box = _first_child(reader, mdia, "mdhd")
    if box is None:
        return 0, 0
    payload = _read_payload(reader, box, 4096)
    if len(payload) < 20:
        return 0, 0
    version = payload[0]
    if version == 1 and len(payload) >= 32:
        return _u32(payload, 20), _u64(payload, 24)
    return _u32(payload, 12), _u32(payload, 16)


def _parse_hdlr(reader: Reader, mdia: Box) -> str:
    box = _first_child(reader, mdia, "hdlr")
    if box is None:
        return ""
    payload = _read_payload(reader, box, 4096)
    return payload[8:12].decode("latin1", "replace") if len(payload) >= 12 else ""


def _parse_stsd(reader: Reader, stsd: Box) -> tuple[str | None, int, int, bytes | None, int, bytes | None]:
    payload = _read_payload(reader, stsd, 16 * 1024 * 1024)
    if len(payload) < 16:
        return None, 0, 0, None, 4, None
    entry_count = _u32(payload, 4)
    if entry_count < 1:
        return None, 0, 0, None, 4, None
    entry_start = 8
    if entry_start + 8 > len(payload):
        return None, 0, 0, None, 4, None
    entry_size = _u32(payload, entry_start)
    entry_type = payload[entry_start + 4 : entry_start + 8].decode("latin1")
    entry_end = min(len(payload), entry_start + entry_size)
    if entry_size < 8 or entry_end <= entry_start + 8:
        return entry_type, 0, 0, payload, 4, None
    entry_payload = payload[entry_start + 8 : entry_end]
    width = height = 0
    config: bytes | None = None
    length_size = 4
    codec = entry_type
    if len(entry_payload) >= 78:
        width = _u16(entry_payload, 24)
        height = _u16(entry_payload, 26)
        child_start = entry_start + 8 + 78
        position = child_start
        while position + 8 <= entry_end:
            size = _u32(payload, position)
            kind = payload[position + 4 : position + 8].decode("latin1")
            header = 8
            if size == 1 and position + 16 <= entry_end:
                size = _u64(payload, position + 8)
                header = 16
            elif size == 0:
                size = entry_end - position
            if size < header or position + size > entry_end:
                break
            if kind in ("avcC", "hvcC"):
                config = payload[position + header : position + size]
                if kind == "avcC" and len(config) >= 5:
                    length_size = (config[4] & 0x03) + 1
                elif kind == "hvcC" and len(config) >= 22:
                    length_size = (config[21] & 0x03) + 1
                break
            position += size
    elif entry_type in ("avc1", "avc3", "hvc1", "hev1") and len(entry_payload) >= 78:
        pass
    return codec, width, height, payload, length_size, config


def _parse_stts(reader: Reader, stts: Box) -> list[tuple[int, int]]:
    payload = _read_payload(reader, stts)
    if len(payload) < 8:
        return []
    count = _u32(payload, 4)
    if count > 2_000_000:
        raise Mp4Error("stts entry count is unreasonable")
    entries = []
    offset = 8
    for _ in range(count):
        if offset + 8 > len(payload):
            break
        entries.append((_u32(payload, offset), _u32(payload, offset + 4)))
        offset += 8
    return entries


def _parse_stsc(reader: Reader, stsc: Box) -> list[tuple[int, int, int]]:
    payload = _read_payload(reader, stsc)
    if len(payload) < 8:
        return []
    count = _u32(payload, 4)
    if count > 2_000_000:
        raise Mp4Error("stsc entry count is unreasonable")
    entries = []
    offset = 8
    for _ in range(count):
        if offset + 12 > len(payload):
            break
        entries.append((_u32(payload, offset), _u32(payload, offset + 4), _u32(payload, offset + 8)))
        offset += 12
    return entries


def _parse_stsz(reader: Reader, stsz: Box) -> list[int]:
    payload = _read_payload(reader, stsz, 256 * 1024 * 1024)
    if len(payload) < 12:
        return []
    sample_size = _u32(payload, 4)
    count = _u32(payload, 8)
    if count > 5_000_000:
        raise Mp4Error("stsz sample count is unreasonable")
    if sample_size:
        return [sample_size] * count
    needed = count * 4
    if 12 + needed > len(payload):
        raise Mp4Error("stsz table is truncated")
    return list(struct.unpack_from(f">{count}I", payload, 12)) if count else []


def _parse_chunk_offsets(reader: Reader, box: Box, wide: bool) -> list[int]:
    payload = _read_payload(reader, box, 256 * 1024 * 1024)
    if len(payload) < 8:
        return []
    count = _u32(payload, 4)
    if count > 5_000_000:
        raise Mp4Error("chunk offset count is unreasonable")
    width = 8 if wide else 4
    if 8 + count * width > len(payload):
        raise Mp4Error("chunk offset table is truncated")
    if wide:
        return list(struct.unpack_from(f">{count}Q", payload, 8)) if count else []
    return list(struct.unpack_from(f">{count}I", payload, 8)) if count else []


def _parse_track(reader: Reader, trak: Box) -> Track:
    track_id, tkhd_width, tkhd_height = _parse_tkhd(reader, trak)
    mdia = _first_child(reader, trak, "mdia")
    if mdia is None:
        return Track(track_id=track_id, handler="")
    handler = _parse_hdlr(reader, mdia)
    timescale, duration = _parse_mdhd(reader, mdia)
    track = Track(
        track_id=track_id,
        handler=handler,
        timescale=timescale,
        duration=duration,
        width=tkhd_width,
        height=tkhd_height,
    )
    stbl = _descend(reader, trak, ("mdia", "minf", "stbl"))
    if stbl is None:
        return track
    for box in child_boxes(reader, stbl):
        try:
            if box.type == "stsd":
                codec, width, height, stsd_raw, length_size, config = _parse_stsd(reader, box)
                track.codec = codec
                track.length_size = length_size
                track.codec_config = config
                track.stsd_raw = stsd_raw
                track.sample_entry_type = codec
                if width:
                    track.width = width
                if height:
                    track.height = height
            elif box.type == "stts":
                track.stts = _parse_stts(reader, box)
            elif box.type == "stsc":
                track.stsc = _parse_stsc(reader, box)
            elif box.type == "stsz":
                track.sample_sizes = _parse_stsz(reader, box)
            elif box.type == "stco":
                track.chunk_offsets = _parse_chunk_offsets(reader, box, wide=False)
            elif box.type == "co64":
                track.chunk_offsets = _parse_chunk_offsets(reader, box, wide=True)
        except (Mp4Error, struct.error):
            continue
    return track


def parse_movie(reader: Reader) -> Movie | None:
    boxes = iter_boxes(reader, 0, reader.size, max_boxes=10000)
    if not boxes:
        return None
    moov_box = next((box for box in boxes if box.type == "moov"), None)
    if moov_box is None:
        return None
    tracks: list[Track] = []
    movie_timescale = 1000
    try:
        for child in child_boxes(reader, moov_box):
            if child.type == "mvhd":
                payload = _read_payload(reader, child, 4096)
                if len(payload) >= 20:
                    movie_timescale = _u32(payload, (20 if payload[0] == 1 else 12))
            elif child.type == "trak":
                tracks.append(_parse_track(reader, child))
    except (Mp4Error, struct.error):
        return None
    if not tracks:
        return None
    ftyp_box = next((box for box in boxes if box.type == "ftyp"), None)
    ftyp = reader.read_at(ftyp_box.start, ftyp_box.size) if ftyp_box else None
    return Movie(boxes=boxes, tracks=tracks, movie_timescale=movie_timescale or 1000, ftyp=ftyp)


def chunk_layout(track: Track) -> tuple[list[Chunk], list[int], list[int]]:
    """Return chunks, cumulative sample offsets, and cumulative sizes."""
    if not track.sample_sizes or not track.chunk_offsets or not track.stsc:
        return [], [], []
    cumulative_sizes = [0]
    for size in track.sample_sizes:
        cumulative_sizes.append(cumulative_sizes[-1] + size)
    stsc = sorted(track.stsc, key=lambda item: item[0])
    chunks: list[Chunk] = []
    sample_cursor = 0
    stsc_index = 0
    sample_count = len(track.sample_sizes)
    for chunk_number, offset in enumerate(track.chunk_offsets, start=1):
        while stsc_index + 1 < len(stsc) and stsc[stsc_index + 1][0] <= chunk_number:
            stsc_index += 1
        per_chunk = stsc[stsc_index][1] if stsc else 0
        if per_chunk <= 0 or sample_cursor >= sample_count:
            break
        take = min(per_chunk, sample_count - sample_cursor)
        total = cumulative_sizes[sample_cursor + take] - cumulative_sizes[sample_cursor]
        chunks.append(
            Chunk(
                index=chunk_number,
                offset=int(offset),
                first_sample=sample_cursor,
                sample_count=take,
                total_size=total,
            )
        )
        sample_cursor += take
    return chunks, cumulative_sizes[:-1], cumulative_sizes


def _nal_valid(nal: bytes, family: str) -> bool:
    if family == "h264":
        if len(nal) < 1 or (nal[0] & 0x80):
            return False
        nal_type = nal[0] & 0x1F
        return 1 <= nal_type <= 23
    if family == "hevc":
        if len(nal) < 2 or (nal[0] & 0x80):
            return False
        nal_type = (nal[0] >> 1) & 0x3F
        temporal_id_plus1 = nal[1] & 0x07
        return nal_type <= 47 and temporal_id_plus1 != 0
    return False


def validate_sample(data: bytes, family: str, length_size: int) -> tuple[bool, str]:
    if not data:
        return False, "empty sample"
    position = 0
    count = 0
    minimum_header = 1 if family == "h264" else 2
    while position < len(data):
        if position + length_size > len(data):
            return False, "truncated NAL length"
        length = int.from_bytes(data[position : position + length_size], "big")
        position += length_size
        if length < minimum_header or position + length > len(data):
            return False, "invalid NAL length"
        nal = data[position : position + length]
        if not _nal_valid(nal, family):
            return False, "invalid NAL header"
        position += length
        count += 1
        if count > 100000:
            return False, "too many NAL units in one sample"
    return (position == len(data) and count > 0), "ok"


def validate_track(
    reader: Reader,
    track: Track,
    start_sample: int = 0,
    max_samples: int | None = None,
    max_bytes: int | None = None,
) -> Validation:
    family = track.family
    if family is None:
        return Validation(False, None, 0, "unsupported codec")
    chunks, sample_offsets, _ = chunk_layout(track)
    if not chunks:
        return Validation(False, None, 0, "missing sample tables")
    length_size = track.length_size if track.length_size in (1, 2, 4) else 4
    checked = 0
    consumed = 0
    for chunk in chunks:
        chunk_end_sample = chunk.first_sample + chunk.sample_count
        if chunk_end_sample <= start_sample:
            continue
        try:
            data = reader.read_at(chunk.offset, chunk.total_size)
        except Exception as exc:
            return Validation(False, chunk.first_sample, checked, f"read failed: {exc}")
        position = 0
        for sample_index in range(chunk.first_sample, chunk_end_sample):
            size = track.sample_sizes[sample_index]
            if sample_index < start_sample:
                position += size
                continue
            sample = data[position : position + size]
            if len(sample) != size:
                return Validation(False, sample_index, checked, "sample outside available data")
            ok, reason = validate_sample(sample, family, length_size)
            if not ok:
                return Validation(False, sample_index, checked, reason)
            checked += 1
            consumed += size
            position += size
            if max_samples is not None and checked >= max_samples:
                return Validation(True, None, checked, "probe complete")
            if max_bytes is not None and consumed >= max_bytes:
                return Validation(True, None, checked, "probe complete")
    return Validation(True, None, checked, "ok")


def sample_offsets_for_track(track: Track) -> list[int]:
    chunks, sample_offsets, sizes = chunk_layout(track)
    offsets: list[int] = []
    for chunk in chunks:
        base = sample_offsets[chunk.first_sample]
        for index in range(chunk.first_sample, chunk.first_sample + chunk.sample_count):
            offsets.append(chunk.offset + (sample_offsets[index] - base))
    return offsets


def media_end(track: Track) -> int:
    chunks, _, _ = chunk_layout(track)
    return max((chunk.offset + chunk.total_size for chunk in chunks), default=0)


def dominant_sample_delta(track: Track) -> int:
    if not track.stts:
        return 3000
    weighted: dict[int, int] = {}
    for count, delta in track.stts:
        weighted[delta] = weighted.get(delta, 0) + count
    return max(weighted.items(), key=lambda item: (item[1], -item[0]))[0] if weighted else 3000


def _box(box_type: str, payload: bytes, largesize: bool = False) -> bytes:
    name = box_type.encode("latin1")
    if largesize or len(payload) + 8 > 0xFFFFFFFF:
        return struct.pack(">I", 1) + name + struct.pack(">Q", len(payload) + 16) + payload
    return struct.pack(">I", len(payload) + 8) + name + payload


def _fullbox(box_type: str, version: int, flags: int, payload: bytes) -> bytes:
    header = bytes([version]) + flags.to_bytes(3, "big")
    return _box(box_type, header + payload)


def _inline_payload_recipe(header: bytes, payload_recipe: dict, payload_start: int, payload_length: int) -> dict:
    from .models import inline_segment

    segments = [inline_segment(header)]
    logical = 0
    end = payload_start + payload_length
    for seg in payload_recipe.get("segments", []):
        length = int(seg.get("length", 0)) if seg.get("kind") == "image" else None
        if seg.get("kind") == "inline":
            import base64

            length = len(base64.b64decode(seg.get("data_b64", "")))
        if length is None:
            continue
        seg_start = logical
        seg_end = logical + length
        logical = seg_end
        overlap_start = max(seg_start, payload_start)
        overlap_end = min(seg_end, end)
        if overlap_end <= overlap_start:
            continue
        part_start = overlap_start - seg_start
        take = overlap_end - overlap_start
        if seg.get("kind") == "inline":
            import base64

            raw = base64.b64decode(seg.get("data_b64", ""))
            segments.append(inline_segment(raw[part_start : part_start + take]))
        else:
            segments.append(
                {
                    "kind": "image",
                    "offset": int(seg["offset"]) + part_start,
                    "length": take,
                }
            )
    return {"version": 1, "segments": segments}


def reconstruct_movie_with_reference(
    reference: Movie,
    reference_reader: Reader,
    reader: Reader,
    mdat_box: Box,
    payload_recipe: dict,
    payload_length: int,
) -> dict[str, Any] | None:
    """Build a video-only faststart MP4 using access units from mdat and tables from a reference."""
    track = reference.video
    if track is None or track.family is None or track.stsd_raw is None:
        return None
    family = track.family
    length_size = track.length_size if track.length_size in (1, 2, 4) else 4
    payload = reader.read_at(mdat_box.data_start, payload_length)
    if len(payload) != payload_length or payload_length == 0:
        return None
    samples: list[int] = []
    position = 0
    current_start = 0
    seen_vcl = False
    while position < payload_length:
        if position + length_size > payload_length:
            return None
        length = int.from_bytes(payload[position : position + length_size], "big")
        nal_start = position + length_size
        nal_end = nal_start + length
        if length < (1 if family == "h264" else 2) or nal_end > payload_length:
            return None
        nal = payload[nal_start:nal_end]
        if not _nal_valid(nal, family):
            return None
        nal_type = (nal[0] & 0x1F) if family == "h264" else ((nal[0] >> 1) & 0x3F)
        starts_picture = False
        if family == "h264":
            if nal_type == 9:
                starts_picture = True
            elif 1 <= nal_type <= 5:
                starts_picture = _h264_first_mb_zero(nal)
            elif nal_type == 6:
                # SEI before the first slice belongs to the upcoming access unit.
                pass
        else:
            if nal_type == 35:
                starts_picture = True
            elif nal_type < 32:
                starts_picture = bool((nal[2] & 0x80) if len(nal) > 2 else 0)
        if starts_picture and seen_vcl and position > current_start:
            samples.append(position - current_start)
            current_start = position
        if (family == "h264" and 1 <= nal_type <= 5) or (family == "hevc" and nal_type < 32):
            seen_vcl = True
        position = nal_end
    if position > current_start:
        samples.append(position - current_start)
    if not samples:
        return None

    media_timescale = track.timescale or 90000
    delta = max(1, dominant_sample_delta(track) or int(media_timescale / 30))

    ftyp = reference.ftyp or _box("ftyp", b"isom" + struct.pack(">I", 0x200) + b"isomiso2mp41")
    stsd = _box("stsd", track.stsd_raw)
    stts = _fullbox("stts", 0, 0, struct.pack(">I", 1) + struct.pack(">II", len(samples), delta))
    stsc = _fullbox(
        "stsc", 0, 0, struct.pack(">I", 1) + struct.pack(">III", 1, len(samples), 1)
    )
    stsz_payload = struct.pack(">II", 0, len(samples)) + b"".join(
        struct.pack(">I", size) for size in samples
    )
    stsz = _fullbox("stsz", 0, 0, stsz_payload)
    media_duration = len(samples) * delta
    movie_timescale = reference.movie_timescale or 1000
    movie_duration = max(1, int(round(media_duration * movie_timescale / media_timescale)))
    width = track.width or 0
    height = track.height or 0

    def build_moov(chunk_offset: int) -> bytes:
        mvhd_payload = (
            struct.pack(">IIII", 0, 0, movie_timescale, movie_duration)
            + struct.pack(">IH", 0x00010000, 0x0100)
            + b"\x00" * 10
            + _identity_matrix()
            + b"\x00" * 24
            + struct.pack(">I", 2)
        )
        mvhd = _fullbox("mvhd", 0, 0, mvhd_payload)
        tkhd_payload = (
            struct.pack(">IIIII", 0, 0, 1, 0, movie_duration)
            + b"\x00" * 8
            + struct.pack(">HHHH", 0, 0, 0, 0)
            + _identity_matrix()
            + struct.pack(">II", int(width * 65536), int(height * 65536))
        )
        tkhd = _fullbox("tkhd", 0, 7, tkhd_payload)
        mdhd = _fullbox(
            "mdhd", 0, 0, struct.pack(">IIIIHH", 0, 0, media_timescale, media_duration, 0x55C4, 0)
        )
        hdlr = _fullbox(
            "hdlr", 0, 0, b"\x00" * 4 + b"vide" + b"\x00" * 12 + b"VideoHandler\x00"
        )
        vmhd = _fullbox("vmhd", 0, 1, struct.pack(">HHHH", 0, 0, 0, 0))
        url = _fullbox("url ", 0, 1, b"")
        dref = _fullbox("dref", 0, 0, struct.pack(">I", 1) + url)
        dinf = _box("dinf", dref)
        stco = _fullbox("stco", 0, 0, struct.pack(">II", 1, chunk_offset))
        stbl = _box("stbl", stsd + stts + stsc + stsz + stco)
        minf = _box("minf", vmhd + dinf + stbl)
        mdia = _box("mdia", mdhd + hdlr + minf)
        trak = _box("trak", tkhd + mdia)
        return _box("moov", mvhd + trak)

    placeholder_moov = build_moov(0)
    mdat_header_size = 16 if payload_length + 8 > 0xFFFFFFFF else 8
    chunk_offset = len(ftyp) + len(placeholder_moov) + mdat_header_size
    moov = build_moov(chunk_offset)
    if len(moov) != len(placeholder_moov):
        chunk_offset += len(moov) - len(placeholder_moov)
        moov = build_moov(chunk_offset)
    if mdat_header_size == 16:
        mdat_header = struct.pack(">I", 1) + b"mdat" + struct.pack(">Q", payload_length + 16)
    else:
        mdat_header = struct.pack(">I", payload_length + 8) + b"mdat"
    header = ftyp + moov + mdat_header
    recipe = _inline_payload_recipe(header, payload_recipe, mdat_box.data_start, payload_length)
    return {
        "recipe": recipe,
        "sample_count": len(samples),
        "duration_seconds": media_duration / media_timescale,
        "codec": track.codec,
    }


def _h264_first_mb_zero(nal: bytes) -> bool:
    """ue(v) first_mb_in_slice is zero exactly when the first RBSP bit is 1."""
    return len(nal) >= 2 and bool(nal[1] & 0x80)


def _identity_matrix() -> bytes:
    values = [0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000]
    return b"".join(struct.pack(">I", value) for value in values)
