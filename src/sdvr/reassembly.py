from __future__ import annotations

import base64
import bisect
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from .errors import SDVRError
from .mp4 import (
    Movie,
    Reader,
    _nal_valid,
    parse_movie,
    reconstruct_movie_with_reference,
    sample_offsets_for_track,
    validate_sample,
    validate_track,
)
from .recipes import RecipeReader


class ReassemblyError(SDVRError):
    pass


@dataclass
class ReassemblyResult:
    recipe: dict
    method: str
    details: dict


def _flatten_recipe(recipe: dict) -> list[dict]:
    segments = []
    logical = 0
    for raw in recipe.get("segments", []):
        kind = raw.get("kind")
        if kind == "image":
            length = int(raw["length"])
            offset = int(raw["offset"])
            inline = None
        elif kind == "inline":
            inline = base64.b64decode(raw.get("data_b64", ""))
            length = len(inline)
            offset = 0
        else:
            raise ReassemblyError(f"unsupported recipe segment kind: {kind!r}")
        if length <= 0:
            continue
        segments.append(
            {
                "kind": kind,
                "offset": offset,
                "length": length,
                "inline": inline,
                "logical_start": logical,
                "logical_end": logical + length,
            }
        )
        logical += length
    return segments


def _segments_to_recipe(segments: list[dict]) -> dict:
    payload = []
    for segment in segments:
        if segment["length"] <= 0:
            continue
        if segment["kind"] == "inline":
            payload.append(
                {
                    "kind": "inline",
                    "data_b64": base64.b64encode(segment["inline"]).decode("ascii"),
                }
            )
        else:
            payload.append(
                {
                    "kind": "image",
                    "offset": int(segment["offset"]),
                    "length": int(segment["length"]),
                }
            )
    return {"version": 1, "segments": payload}


def _clip_segments(segments: list[dict], start: int, end: int) -> list[dict]:
    out = []
    for segment in segments:
        overlap_start = max(start, segment["logical_start"])
        overlap_end = min(end, segment["logical_end"])
        if overlap_end <= overlap_start:
            continue
        part_start = overlap_start - segment["logical_start"]
        length = overlap_end - overlap_start
        item = dict(segment)
        item["length"] = length
        item["logical_start"] = overlap_start
        item["logical_end"] = overlap_end
        if segment["kind"] == "inline":
            item["inline"] = segment["inline"][part_start : part_start + length]
        else:
            item["offset"] = segment["offset"] + part_start
        out.append(item)
    return out


class SegmentReader:
    def __init__(self, handle, segments: list[dict]) -> None:
        self.handle = handle
        self.segments = segments
        self.size = segments[-1]["logical_end"] if segments else 0

    def read_at(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0 or offset >= self.size:
            return b""
        end = min(self.size, offset + length)
        out = bytearray()
        for segment in self.segments:
            if segment["logical_end"] <= offset:
                continue
            if segment["logical_start"] >= end:
                break
            start_in_seg = max(offset, segment["logical_start"]) - segment["logical_start"]
            take = min(end, segment["logical_end"]) - max(offset, segment["logical_start"])
            if segment["kind"] == "inline":
                out.extend(segment["inline"][start_in_seg : start_in_seg + take])
            else:
                self.handle.seek(segment["offset"] + start_in_seg)
                data = self.handle.read(take)
                if len(data) != take:
                    raise ReassemblyError("short read from image while reassembling")
                out.extend(data)
        return bytes(out)


def _prefix_with_continuation(prefix: list[dict], break_at: int, physical: int, remaining: int) -> list[dict]:
    trial = [dict(segment) for segment in prefix]
    trial.append(
        {
            "kind": "image",
            "offset": physical,
            "length": remaining,
            "inline": None,
            "logical_start": break_at,
            "logical_end": break_at + remaining,
        }
    )
    return trial


def _candidate_breaks(
    low_limit: int,
    sample_offset: int,
    sample_size: int,
    cluster_size: int,
    file_size: int,
) -> list[int]:
    low = max(0, low_limit)
    high = min(file_size - 1, sample_offset + max(0, sample_size - 1))
    first = ((low + cluster_size - 1) // cluster_size) * cluster_size
    last = (high // cluster_size) * cluster_size
    values = []
    value = last
    while value >= first:
        if value > 0:
            values.append(value)
        if value == 0:
            break
        value -= cluster_size
    # Try the earliest cluster boundary first. A later boundary could leave a
    # damaged NAL payload in the preserved prefix while still passing header
    # checks, yielding a decodable but byte-wrong result.
    values.sort()
    return values


def _prefix_part_is_valid(
    reader: Reader,
    track,
    sample_start: int,
    sample_size: int,
    break_at: int,
) -> bool:
    """True when complete NAL units before break_at are valid in the old mapping."""
    prefix_length = min(sample_start + sample_size, break_at) - sample_start
    if prefix_length <= 0:
        return True
    data = reader.read_at(sample_start, prefix_length)
    if len(data) != prefix_length:
        return False
    family = track.family
    if family is None:
        return False
    length_size = track.length_size if track.length_size in (1, 2, 4) else 4
    minimum_header = 1 if family == "h264" else 2
    position = 0
    while position + length_size <= len(data):
        nal_length = int.from_bytes(data[position : position + length_size], "big")
        if nal_length < minimum_header:
            return False
        if position + length_size + nal_length > len(data):
            # This NAL crosses the candidate break; the continuation supplies its tail.
            return True
        nal = data[position + length_size : position + length_size + nal_length]
        if not _nal_valid(nal, family):
            return False
        position += length_size + nal_length
    return True


def _probe_samples(
    reader: Reader,
    track,
    sample_offsets: list[int],
    start_sample: int,
    max_samples: int,
    max_bytes: int,
) -> tuple[bool, int]:
    """Validate a sample window reading only those samples, not the whole chunk."""
    family = track.family
    if family is None:
        return False, 0
    length_size = track.length_size if track.length_size in (1, 2, 4) else 4
    total = len(sample_offsets)
    start = max(0, start_sample)
    end = min(total, start + max_samples)
    checked = 0
    consumed = 0
    for index in range(start, end):
        size = track.sample_sizes[index]
        data = reader.read_at(sample_offsets[index], size)
        if len(data) != size:
            return False, checked
        ok, _reason = validate_sample(data, family, length_size)
        if not ok:
            return False, checked
        checked += 1
        consumed += size
        if consumed >= max_bytes:
            break
    return True, checked


def _repair_trials(
    handle,
    segments: list[dict],
    track,
    sample_offsets: list[int],
    sample_sizes: list[int],
    bad: int,
    *,
    image_size: int,
    file_size: int,
    cluster_size: int,
    cluster_base: int,
    search_window: int,
    cancel: Callable[[], bool] | None,
) -> Iterator[tuple[list[dict], int, int]]:
    """Yield probe-valid continuations for the sample where validation failed."""
    sample_offset = sample_offsets[bad]
    sample_size = sample_sizes[bad]
    # The corrupting break can lie inside the previous sample: a damaged
    # NAL payload may still pass a header-only check, so the first failing
    # sample can be one after the physical break.
    low_limit = 0 if bad == 0 else sample_offsets[bad - 1]
    raw_breaks = _candidate_breaks(
        low_limit, sample_offset, sample_size, cluster_size, file_size
    )
    reader = SegmentReader(handle, segments)
    # A break above the real one would place already-corrupt bytes in the
    # preserved prefix. Filter those out cheaply before scanning.
    breaks = [
        value
        for value in raw_breaks
        if _prefix_part_is_valid(reader, track, sample_offset, sample_size, value)
    ]
    for break_at in breaks:
        containing = next(
            (
                segment
                for segment in segments
                if segment["logical_start"] <= break_at < segment["logical_end"]
            ),
            None,
        )
        if containing is None:
            continue
        if containing["kind"] != "image":
            old_physical = 0
        else:
            old_physical = containing["offset"] + (break_at - containing["logical_start"])
        first_physical = old_physical + ((cluster_base - old_physical) % cluster_size)
        window_end = min(image_size, first_physical + search_window)
        remaining = file_size - break_at
        if remaining <= 0:
            continue
        prefix = _clip_segments(segments, 0, break_at)
        if not prefix or prefix[-1]["logical_end"] != break_at:
            continue
        physical = first_physical
        checked_candidates = 0
        while physical + remaining <= image_size and physical < window_end:
            checked_candidates += 1
            if checked_candidates > 200000:
                break
            if cancel is not None and cancel():
                raise ReassemblyError("cancelled")
            trial = _prefix_with_continuation(prefix, break_at, physical, remaining)
            trial_reader = SegmentReader(handle, trial)
            probe_start = max(0, bisect.bisect_right(sample_offsets, break_at) - 1)
            first_ok, first_checked = _probe_samples(
                trial_reader, track, sample_offsets, probe_start, 1, 2 * 1024 * 1024
            )
            if first_ok and first_checked > 0:
                probe_ok, probe_checked = _probe_samples(
                    trial_reader,
                    track,
                    sample_offsets,
                    probe_start,
                    48,
                    2 * 1024 * 1024,
                )
                if probe_ok and probe_checked > 0:
                    yield trial, break_at, probe_start
                    # One candidate per break is enough to test the physical
                    # layout; continuing to scan the whole image for the same
                    # break would be needlessly expensive when verification
                    # rejects it.
                    break
            physical += cluster_size


def reassemble_with_sample_tables(
    image_path: Path | str,
    movie: Movie,
    recipe: dict,
    file_size: int,
    *,
    cluster_size: int | None,
    cluster_base: int | None,
    search_window: int = 256 * 1024 * 1024,
    cancel: Callable[[], bool] | None = None,
    verify: Callable[[dict, dict], bool] | None = None,
) -> ReassemblyResult | None:
    """Repair fragmented mdat runs by validating NAL samples at cluster-aligned candidates.

    When ``verify`` is supplied it checks a candidate recipe (for example by
    decoding the repaired region) before a sample-table-valid repair is
    accepted. H.264 payload bytes are not covered by sample-table validation,
    so another candidate can look valid while replacing part of a NAL payload
    with bytes from an unrelated file.
    """
    track = movie.video
    if track is None or track.family is None or not cluster_size or cluster_base is None:
        return None
    image = Path(image_path)
    image_size = image.stat().st_size
    segments = _flatten_recipe(recipe)
    if not segments or segments[-1]["logical_end"] != file_size:
        return None
    sample_offsets = sample_offsets_for_track(track)
    if len(sample_offsets) != track.sample_count:
        return None


    def build_result(
        trial_segments: list[dict], breaks: list[dict], decode_verified: bool
    ) -> ReassemblyResult:
        method = (
            "sample_table_contiguous"
            if len(trial_segments) == 1
            else "sample_table_fragments"
        )
        return ReassemblyResult(
            recipe=_segments_to_recipe(trial_segments),
            method=method,
            details={
                "validated_samples": track.sample_count,
                "fragments": len(trial_segments),
                "breaks": len(breaks),
                "decode_verified": decode_verified,
            },
        )


    with image.open("rb") as handle:
        stack: list[Iterator[tuple[list[dict], list[dict], dict]]] = []
        node_breaks: list[dict] = []
        fallback: tuple[list[dict], list[dict]] | None = None
        checks = 0

        def make_generator(
            current_segments: list[dict], current_breaks: list[dict], bad: int
        ) -> Iterator[tuple[list[dict], list[dict], dict]]:
            for trial, break_at, probe_start in _repair_trials(
                handle,
                current_segments,
                track,
                sample_offsets,
                track.sample_sizes,
                bad,
                image_size=image_size,
                file_size=file_size,
                cluster_size=cluster_size,
                cluster_base=cluster_base,
                search_window=search_window,
                cancel=cancel,
            ):
                info_break = {
                    "logical_offset": break_at,
                    "sample_index": probe_start,
                }
                yield trial, current_breaks + [info_break], info_break

        while True:
            if cancel is not None and cancel():
                raise ReassemblyError("cancelled")
            checks += 1
            if checks > 256:
                break
            reader = SegmentReader(handle, segments)
            validation = validate_track(reader, track)
            if validation.valid:
                if verify is None or verify(
                    _segments_to_recipe(segments), {"breaks": list(node_breaks)}
                ):
                    return build_result(segments, node_breaks, verify is not None)
                if fallback is None:
                    fallback = (segments, list(node_breaks))
            else:
                bad = validation.first_bad_sample
                if bad is not None and bad < len(sample_offsets):
                    stack.append(make_generator(segments, node_breaks, bad))
            advanced = False
            while stack:
                try:
                    trial, trial_breaks, _info = next(stack[-1])
                except StopIteration:
                    stack.pop()
                    continue
                segments, node_breaks = trial, trial_breaks
                advanced = True
                break
            if not advanced:
                break
        if fallback is not None:
            segments, node_breaks = fallback
            return build_result(segments, node_breaks, False)
        return None


def reconstruct_missing_moov(
    image_path: Path | str,
    recipe: dict,
    reference: Movie,
    *,
    cancel: Callable[[], bool] | None = None,
) -> ReassemblyResult | None:
    """Use a healthy camera reference to synthesize a missing moov for ftyp+mdat files."""
    image = Path(image_path)
    with RecipeReader(recipe, image) as reader:
        if parse_movie(reader) is not None:
            return None
        from .mp4 import iter_boxes

        boxes = iter_boxes(reader, 0, reader.size, max_boxes=100)
        if not boxes or boxes[0].type != "ftyp":
            return None
        mdat = next((box for box in boxes if box.type == "mdat"), None)
        if mdat is None:
            return None
        if mdat.end > reader.size:
            return None
        payload_length = mdat.end - mdat.data_start
        if payload_length <= 0:
            return None
        built = reconstruct_movie_with_reference(
            reference,
            reader,
            reader,
            mdat,
            recipe,
            payload_length,
        )
        if built is None:
            return None
        return ReassemblyResult(
            recipe=built["recipe"],
            method="reference_moov",
            details={
                "reference_codec": built.get("codec"),
                "sample_count": built.get("sample_count"),
                "duration_seconds": built.get("duration_seconds"),
            },
        )
