from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from sdvr.carving import carve_image
from sdvr.recipes import materialize_recipe, recipe_from_single_extent

from tests.test_mp4_reassembly import make_avc_mp4


def make_jpeg(total_payload: int = 2200) -> bytes:
    # SOI + APP1 (contains a fake embedded EOI that must not terminate the file)
    # + COM padding + SOS entropy + real EOI.
    app1_data = b"Exif\x00\x00" + b"\xff\xd8\xff\xd9" * 4
    app1 = b"\xff\xe1" + struct.pack(">H", len(app1_data) + 2) + app1_data
    comment_len = max(2, total_payload)
    comment = b"A" * comment_len
    com = b"\xff\xfe" + struct.pack(">H", len(comment) + 2) + comment
    sos_header = b"\xff\xda" + struct.pack(">H", 8) + b"\x01\x01\x00\x00\x3f\x00"
    entropy = b"\x12\x34\xff\x00\x56\x78\xff\xd0\x9a\xbc"
    return b"\xff\xd8" + app1 + com + sos_header + entropy + b"\xff\xd9"


def make_pdf() -> bytes:
    return b"%PDF-1.4\n1 0 obj<<>>endobj\n" + b"%" * 800 + b"\n%%EOF\n"


class CarvingTests(unittest.TestCase):
    def test_carves_pdf_mp4_and_jpeg_exact_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            pdf = make_pdf()
            mp4 = make_avc_mp4(320)
            self.assertGreater(len(mp4), 4096)
            jpeg = make_jpeg()
            self.assertGreaterEqual(len(jpeg), 2048)
            image = bytearray(64 * 1024)
            pdf_off = 1024
            mp4_off = 16384
            jpg_off = 32768
            image[pdf_off : pdf_off + len(pdf)] = pdf
            image[mp4_off : mp4_off + len(mp4)] = mp4
            image[jpg_off : jpg_off + len(jpeg)] = jpeg
            image_path = tmp / "carve.img"
            image_path.write_bytes(image)
            items = carve_image(image_path)
            by_kind = {}
            for item in items:
                by_kind.setdefault(item.kind, []).append(item)
            self.assertEqual(sorted(i.evidence["brand"] for i in by_kind["document"]), ["pdf"])
            self.assertEqual(sorted(i.evidence["brand"] for i in by_kind["image"]), ["jpeg"])
            self.assertEqual(len(by_kind["video"]), 1)
            video = by_kind["video"][0]
            self.assertEqual(video.evidence["signature"], "ftyp")
            self.assertEqual(video.evidence["codec"], "avc1")
            self.assertEqual((video.evidence["width"], video.evidence["height"]), (1920, 1080))
            expected = {
                by_kind["document"][0].id: (pdf_off, pdf),
                by_kind["image"][0].id: (jpg_off, jpeg),
                video.id: (mp4_off, mp4),
            }
            for item in items:
                offset, data = expected[item.id]
                self.assertEqual(item.recipe["segments"][0]["offset"], offset)
                self.assertEqual(item.size, len(data))
                out = tmp / f"{item.id}.out"
                materialize_recipe(item.recipe, image_path, out)
                self.assertEqual(out.read_bytes(), data)

    def test_skip_ranges_suppresses_known_existing_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            pdf = make_pdf()
            image = bytearray(16 * 1024)
            offset = 512
            image[offset : offset + len(pdf)] = pdf
            image_path = tmp / "skip.img"
            image_path.write_bytes(image)
            items = carve_image(image_path, skip_ranges=[(offset, offset + len(pdf))])
            self.assertEqual(items, [])


if __name__ == "__main__":
    unittest.main()
