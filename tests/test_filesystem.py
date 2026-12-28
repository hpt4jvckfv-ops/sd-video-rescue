from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sdvr.filesystem import detect_volumes, recover_directory_items
from sdvr.recipes import materialize_recipe

from tests.fs_fixtures import ExFatSpec, FileSpec, build_exfat_image, build_fat32_image


class FilesystemRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def materialize(self, image: Path, item) -> bytes:
        out = self.tmp / f"out_{item.id}.bin"
        materialize_recipe(item.recipe, image, out)
        return out.read_bytes()

    def test_fat32_existing_and_deleted_long_names(self) -> None:
        original = b"ORIGINAL-" * 150  # 1350 bytes, 3 clusters
        deleted = b"DELETED-" * 90  # 720 bytes, 2 clusters
        image = build_fat32_image(
            self.tmp / "fat32.img",
            [
                FileSpec("CAMERA_0001.MP4", original),
                FileSpec("DELETED_0002.MOV", deleted, deleted=True),
            ],
        )
        volumes = detect_volumes(image)
        self.assertEqual(len(volumes), 1)
        self.assertEqual(volumes[0].fstype, "fat32")
        self.assertEqual(volumes[0].offset, 2048 * 512)
        items = recover_directory_items(image, volumes=volumes)
        by_name = {item.name: item for item in items}
        self.assertIn("CAMERA_0001.MP4", by_name)
        self.assertIn("DELETED_0002.MOV", by_name)
        existing = by_name["CAMERA_0001.MP4"]
        gone = by_name["DELETED_0002.MOV"]
        self.assertEqual(existing.origin, "existing")
        self.assertEqual(gone.origin, "directory")
        self.assertEqual(gone.mtime, "2024-05-17T14:30:12")
        self.assertEqual(gone.size, len(deleted))
        self.assertEqual(self.materialize(image, existing), original)
        self.assertEqual(self.materialize(image, gone), deleted)
        self.assertTrue(gone.evidence["deleted"])

    def test_exfat_existing_and_deleted(self) -> None:
        original = b"EXISTING-VIDEO-" * 80  # 1200 bytes, 3 clusters
        deleted = b"DELETED-PROXY-" * 50  # 700 bytes, 2 clusters
        image = build_exfat_image(
            self.tmp / "exfat.img",
            [
                ExFatSpec("EXIST_0001.MP4", original, no_fat_chain=True),
                ExFatSpec("DELETED_0002.LRV", deleted, deleted=True),
            ],
        )
        volumes = detect_volumes(image)
        self.assertEqual(len(volumes), 1)
        self.assertEqual(volumes[0].fstype, "exfat")
        items = recover_directory_items(image, volumes=volumes)
        by_name = {item.name: item for item in items}
        self.assertIn("EXIST_0001.MP4", by_name)
        self.assertIn("DELETED_0002.LRV", by_name)
        self.assertEqual(by_name["EXIST_0001.MP4"].origin, "existing")
        self.assertEqual(by_name["DELETED_0002.LRV"].origin, "directory")
        self.assertTrue(by_name["DELETED_0002.LRV"].proxy)
        self.assertEqual(self.materialize(image, by_name["EXIST_0001.MP4"]), original)
        self.assertEqual(self.materialize(image, by_name["DELETED_0002.LRV"]), deleted)

    def test_quick_formatted_fat32_has_no_directory_entries(self) -> None:
        image = build_fat32_image(
            self.tmp / "fat32_quick.img",
            [FileSpec("GONE_0001.MP4", b"x" * 1200)],
            quick_format=True,
        )
        self.assertEqual(recover_directory_items(image), [])

    def test_quick_formatted_exfat_has_no_directory_entries(self) -> None:
        image = build_exfat_image(
            self.tmp / "exfat_quick.img",
            [ExFatSpec("GONE_0001.MP4", b"x" * 1200)],
            quick_format=True,
        )
        self.assertEqual(recover_directory_items(image), [])

    def test_deleted_fragmented_fat32_is_flagged_not_silently_wrong(self) -> None:
        original = b"A" * 512 + b"B" * 512 + b"C" * 512
        image = build_fat32_image(
            self.tmp / "fat32_frag.img",
            [
                FileSpec("FRAG_0001.MP4", original, clusters=[8, 14, 9], deleted=True),
                FileSpec("OTHER_0002.MOV", b"Z" * 512, clusters=[10]),
            ],
        )
        items = recover_directory_items(image)
        gone = next(item for item in items if item.name == "FRAG_0001.MP4")
        self.assertFalse(gone.evidence["fat_chain_complete"])
        self.assertEqual(gone.evidence["recovery_chain"], "contiguous_fallback")
        # Fallback reads clusters 8,9,10, which is intentionally NOT the original.
        self.assertNotEqual(self.materialize(image, gone), original)

    def test_deleted_fragmented_exfat_is_flagged(self) -> None:
        original = b"A" * 512 + b"B" * 512 + b"C" * 512
        image = build_exfat_image(
            self.tmp / "exfat_frag.img",
            [
                ExFatSpec(
                    "FRAG_0001.MP4",
                    original,
                    clusters=[8, 14, 9],
                    deleted=True,
                    no_fat_chain=False,
                )
            ],
        )
        items = recover_directory_items(image)
        gone = next(item for item in items if item.name == "FRAG_0001.MP4")
        self.assertFalse(gone.evidence["fat_chain_complete"])
        self.assertEqual(gone.evidence["recovery_chain"], "contiguous_fallback")
        self.assertNotEqual(self.materialize(image, gone), original)


if __name__ == "__main__":
    unittest.main()
