from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from sdvr.mp4 import parse_movie, validate_track
from sdvr.reassembly import reassemble_with_sample_tables, reconstruct_missing_moov
from sdvr.recipes import RecipeReader, materialize_recipe, recipe_from_single_extent


def box(kind: str, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload) + 8) + kind.encode("latin1") + payload


def fullbox(kind: str, version: int, flags: int, payload: bytes) -> bytes:
    return box(kind, bytes([version]) + flags.to_bytes(3, "big") + payload)


def identity_matrix() -> bytes:
    return b"".join(struct.pack(">I", v) for v in (0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000))


def make_avc_mp4(sample_count: int = 250, nal_payload_size: int = 0) -> bytes:
    nal = bytes([0x65, 0x88, 0x84, 0x00]) + bytes(
        (index * 37 + 11) % 251 for index in range(nal_payload_size)
    )
    sample = struct.pack(">I", len(nal)) + nal
    payload = sample * sample_count
    sample_size = len(sample)
    ftyp = box("ftyp", b"isom" + struct.pack(">I", 0x200) + b"isommp42")
    avcc = bytes(
        [1, 0x42, 0x00, 0x1E, 0xFF, 0xE1, 0, 4, 0x67, 0x42, 0, 0x1E, 1, 0, 4, 0x68, 0xCE, 0x3C, 0x80]
    )
    visual = bytearray(78)
    visual[6:8] = b"\x00\x01"
    struct.pack_into(">H", visual, 24, 1920)
    struct.pack_into(">H", visual, 26, 1080)
    avc1 = box("avc1", bytes(visual) + box("avcC", avcc))
    stsd = fullbox("stsd", 0, 0, struct.pack(">I", 1) + avc1)
    stts = fullbox("stts", 0, 0, struct.pack(">III", 1, sample_count, 3000))
    stsc = fullbox("stsc", 0, 0, struct.pack(">IIII", 1, 1, sample_count, 1))
    stsz = fullbox("stsz", 0, 0, struct.pack(">II", sample_size, sample_count))
    width_height = struct.pack(">II", 1920 << 16, 1080 << 16)

    def build_moov(chunk_offset: int) -> bytes:
        mvhd_payload = bytearray(96)
        struct.pack_into(">I", mvhd_payload, 8, 1000)
        mvhd = fullbox("mvhd", 0, 0, bytes(mvhd_payload))
        tkhd_payload = (
            struct.pack(">IIIII", 0, 0, 1, 0, 10000)
            + b"\x00" * 8
            + struct.pack(">HHHH", 0, 0, 0, 0)
            + identity_matrix()
            + width_height
        )
        tkhd = fullbox("tkhd", 0, 7, tkhd_payload)
        mdhd = fullbox("mdhd", 0, 0, struct.pack(">IIIIHH", 0, 0, 90000, sample_count * 3000, 0x55C4, 0))
        hdlr = fullbox("hdlr", 0, 0, b"\x00" * 4 + b"vide" + b"\x00" * 12 + b"VideoHandler\x00")
        stco = fullbox("stco", 0, 0, struct.pack(">II", 1, chunk_offset))
        stbl = box("stbl", stsd + stts + stsc + stsz + stco)
        minf = box("minf", stbl)
        mdia = box("mdia", mdhd + hdlr + minf)
        trak = box("trak", tkhd + mdia)
        return box("moov", mvhd + trak)

    moov_placeholder = build_moov(0)
    chunk_offset = len(ftyp) + len(moov_placeholder) + 8
    moov = build_moov(chunk_offset)
    assert len(moov) == len(moov_placeholder)
    mdat = box("mdat", payload)
    return ftyp + moov + mdat


class BytesReader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.size = len(data)

    def read_at(self, offset: int, length: int) -> bytes:
        return self.data[offset : offset + length]


class Mp4ReassemblyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.original = make_avc_mp4()
        self.assertTrue(len(self.original) <= 8 * 512, len(self.original))

    def test_synthetic_faststart_mp4_parses_and_validates(self) -> None:
        movie = parse_movie(BytesReader(self.original))
        self.assertIsNotNone(movie)
        video = movie.video
        self.assertIsNotNone(video)
        self.assertEqual(video.codec, "avc1")
        self.assertEqual((video.width, video.height), (1920, 1080))
        self.assertEqual(video.sample_count, 250)
        validation = validate_track(BytesReader(self.original), video)
        self.assertTrue(validation.valid, validation.error)
        self.assertEqual(validation.checked_samples, 250)

    def test_fragmented_mdat_is_reassembled_by_sample_validation(self) -> None:
        heap = 0x10000
        cluster = 512
        a_start = heap + (8 - 2) * cluster  # 4 clusters: logical 0..2047
        b_start = heap + (12 - 2) * cluster  # 2 clusters of another file
        a_second = heap + (14 - 2) * cluster  # continuation clusters
        image = bytearray(heap + 24 * cluster)
        image[a_start : a_start + 2048] = self.original[:2048]
        image[b_start : b_start + 1024] = b"B" * 1024
        image[a_second : a_second + len(self.original) - 2048] = self.original[2048:]
        image_path = self.tmp / "fragmented.img"
        image_path.write_bytes(image)
        recipe = recipe_from_single_extent(a_start, len(self.original))
        with RecipeReader(recipe, image_path) as reader:
            movie = parse_movie(reader)
            self.assertIsNotNone(movie)
            self.assertFalse(validate_track(reader, movie.video).valid)
        result = reassemble_with_sample_tables(
            image_path,
            movie,
            recipe,
            len(self.original),
            cluster_size=cluster,
            cluster_base=heap,
            search_window=16 * 1024 * 1024,
        )
        self.assertIsNotNone(result)
        out = self.tmp / "reassembled.mp4"
        materialize_recipe(result.recipe, image_path, out)
        self.assertEqual(out.read_bytes(), self.original)
        with RecipeReader(result.recipe, image_path) as reader:
            updated = parse_movie(reader)
            self.assertTrue(validate_track(reader, updated.video).valid)

    def test_verify_rejects_payload_shifted_reassembly_candidate(self) -> None:
        original = make_avc_mp4(sample_count=12, nal_payload_size=4090)
        reader = BytesReader(original)
        movie = parse_movie(reader)
        self.assertIsNotNone(movie)
        track = movie.video
        self.assertIsNotNone(track)
        from sdvr.mp4 import sample_offsets_for_track

        offsets = sample_offsets_for_track(track)
        cluster = 512
        heap = 0x10000
        chosen: int | None = None
        for index in range(len(offsets) - 2):
            payload_start = offsets[index] + 8
            payload_end = offsets[index] + track.sample_sizes[index] - 1
            candidate = ((payload_start + 2 * cluster - 1) // cluster) * cluster
            while candidate + cluster <= payload_end:
                if offsets[index + 1] > candidate + cluster:
                    chosen = candidate
                    break
                candidate += cluster
            if chosen is not None:
                break
        self.assertIsNotNone(chosen, "no payload-spanning cluster boundary found")
        true_break = chosen
        assert true_break is not None
        self.assertGreaterEqual(true_break - cluster, offsets[0] + 8)

        a_start = heap + (8 - 2) * cluster
        b_start = a_start + true_break
        b_clusters = 4
        second_start = b_start + b_clusters * cluster
        remaining = len(original) - true_break
        image = bytearray(second_start + remaining + cluster)
        image[a_start:b_start] = original[:true_break]
        image[b_start:second_start] = b"B" * (b_clusters * cluster)
        image[second_start : second_start + remaining] = original[true_break:]
        image_path = self.tmp / "payload_shift.img"
        image_path.write_bytes(image)

        recipe = recipe_from_single_extent(a_start, len(original))
        with RecipeReader(recipe, image_path) as fallback_reader:
            movie = parse_movie(fallback_reader)
            self.assertIsNotNone(movie)
            self.assertFalse(validate_track(fallback_reader, movie.video).valid)

        verified: list[bool] = []

        def verify(candidate_recipe: dict, info: dict) -> bool:
            output = self.tmp / f"verify_{len(verified)}.mp4"
            materialize_recipe(candidate_recipe, image_path, output)
            ok = output.read_bytes() == original
            verified.append(ok)
            return ok

        result = reassemble_with_sample_tables(
            image_path,
            movie,
            recipe,
            len(original),
            cluster_size=cluster,
            cluster_base=heap,
            search_window=16 * 1024 * 1024,
            verify=verify,
        )
        self.assertIsNotNone(result)
        self.assertTrue(result.details.get("decode_verified"))
        self.assertTrue(verified)
        self.assertTrue(verified[-1])
        out = self.tmp / "verified_reassembled.mp4"
        materialize_recipe(result.recipe, image_path, out)
        self.assertEqual(out.read_bytes(), original)

    def test_missing_moov_is_reconstructed_from_reference(self) -> None:
        reference_reader = BytesReader(self.original)
        reference = parse_movie(reference_reader)
        self.assertIsNotNone(reference)
        # Keep only ftyp + mdat, dropping moov entirely.
        from sdvr.mp4 import iter_boxes

        boxes = iter_boxes(reference_reader, 0, len(self.original))
        ftyp = next(b for b in boxes if b.type == "ftyp")
        mdat = next(b for b in boxes if b.type == "mdat")
        no_moov = self.original[ftyp.start : ftyp.end] + self.original[mdat.start : mdat.end]
        image_path = self.tmp / "untrunc.img"
        image_path.write_bytes(no_moov)
        recipe = recipe_from_single_extent(0, len(no_moov))
        with RecipeReader(recipe, image_path) as reader:
            self.assertIsNone(parse_movie(reader))
        result = reconstruct_missing_moov(image_path, recipe, reference)
        self.assertIsNotNone(result)
        out = self.tmp / "reconstructed.mp4"
        materialize_recipe(result.recipe, image_path, out)
        with RecipeReader(result.recipe, image_path) as reader:
            rebuilt = parse_movie(reader)
            self.assertIsNotNone(rebuilt)
            self.assertEqual(rebuilt.video.sample_count, 250)
            self.assertTrue(validate_track(reader, rebuilt.video).valid)


if __name__ == "__main__":
    unittest.main()
