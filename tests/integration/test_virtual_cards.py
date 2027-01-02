from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from sdvr.pipeline import AnalysisPipeline
from sdvr.runtime import runtime_tool
from sdvr.session import SessionManager
from tests.integration.virtual_card import VirtualCard


def _tool(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for directory in ("/opt/homebrew/bin", "/usr/local/bin", "/sbin", "/usr/sbin", "/usr/bin", "/bin"):
        candidate = Path(directory) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


FFMPEG = _tool("ffmpeg")
FFPROBE = _tool("ffprobe")
HAS_MAC_TOOLS = (
    sys.platform == "darwin"
    and FFMPEG is not None
    and FFPROBE is not None
    and _tool("hdiutil") is not None
    and _tool("newfs_msdos") is not None
    and _tool("newfs_exfat") is not None
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run_ffmpeg(args: list[str]) -> None:
    proc = subprocess.run([FFMPEG or "ffmpeg", "-y", "-v", "error", *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {proc.stderr[-1000:]}")


@unittest.skipUnless(
    HAS_MAC_TOOLS,
    "virtual FAT32/exFAT integration tests require macOS, ffmpeg/ffprobe, hdiutil, newfs_msdos, newfs_exfat",
)
class VirtualCardRecoveryTests(unittest.TestCase):
    fixtures: dict[str, Path] = {}
    source_data: dict[str, bytes] = {}
    source_sha: dict[str, str] = {}
    results: list[dict] = []
    tmp_root: Path
    result_root: Path

    @classmethod
    def setUpClass(cls) -> None:
        os.environ["SDVR_FFMPEG"] = FFMPEG or ""
        os.environ["SDVR_FFPROBE"] = FFPROBE or ""
        cls.tmp_root = Path(tempfile.mkdtemp(prefix="sdvr-virtual-"))
        cls.result_root = cls.tmp_root / "results"
        cls.fixtures = {}
        cls.source_data = {}
        cls.source_sha = {}
        cls.results = []
        fixtures = cls.tmp_root / "fixtures"
        fixtures.mkdir()

        def make(name: str, ffargs: list[str]) -> None:
            path = fixtures / name
            run_ffmpeg([*ffargs, str(path)])
            cls.fixtures[name] = path
            cls.source_data[name] = path.read_bytes()
            cls.source_sha[name] = sha256_bytes(cls.source_data[name])

        make(
            "H264_CLIP.MP4",
            [
                "-f", "lavfi", "-i", "testsrc2=size=480x270:rate=24",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
                "-t", "3", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-g", "24", "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart",
            ],
        )
        make(
            "LRV_PROXY.MP4",
            [
                "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24",
                "-t", "2", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-an", "-movflags", "+faststart",
            ],
        )
        make(
            "HEVC_CLIP.MP4",
            [
                "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24",
                "-t", "2", "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=error",
                "-tag:v", "hvc1", "-pix_fmt", "yuv420p", "-an", "-movflags", "+faststart",
            ],
        )
        make(
            "FRAG_A.MP4",
            [
                "-f", "lavfi", "-i", "testsrc2=size=480x270:rate=24",
                "-t", "4", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-g", "24", "-an", "-movflags", "+faststart",
            ],
        )
        make(
            "FRAG_B.MP4",
            [
                "-f", "lavfi", "-i", "testsrc2=size=400x240:rate=25",
                "-t", "3", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-g", "25", "-an", "-movflags", "+faststart",
            ],
        )
        make("PHOTO.JPG", ["-f", "lavfi", "-i", "testsrc2=size=640x360", "-frames:v", "1", "-q:v", "2"])
        make("VOICE.WAV", ["-f", "lavfi", "-i", "sine=frequency=880:duration=2", "-c:a", "pcm_s16le"])
        pdf = fixtures / "DOC.PDF"
        pdf.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\n" + b"%" * 700 + b"\n%%EOF\n")
        cls.fixtures["DOC.PDF"] = pdf
        cls.source_data["DOC.PDF"] = pdf.read_bytes()
        cls.source_sha["DOC.PDF"] = sha256_bytes(cls.source_data["DOC.PDF"])

    @classmethod
    def tearDownClass(cls) -> None:
        output = ROOT / "test-output"
        output.mkdir(exist_ok=True)
        if cls.results:
            csv_path = output / "virtual_disk_results.csv"
            with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=list(cls.results[0].keys()))
                writer.writeheader()
                writer.writerows(cls.results)
            print("\n| 시나리오 | 파일시스템 | 조작 | 원본 | SHA 일치 | 복구율 |")
            print("| --- | --- | --- | ---: | ---: | ---: |")
            for row in cls.results:
                print(
                    f"| {row['scenario']} | {row['fstype']} | {row['operation']} | "
                    f"{row['expected_files']} | {row['matched_files']} | {row['recovery_rate_percent']}% |"
                )
        shutil.rmtree(cls.tmp_root, ignore_errors=True)

    @staticmethod
    def _write(path: Path, data: bytes) -> None:
        with path.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())

    def _run_pipeline(self, raw_image: Path, scenario: str, fstype: str) -> tuple[dict, object]:
        manager = SessionManager(self.result_root)
        session_id = scenario
        planned = manager.plan("disk-test", session_id)
        meta = manager.create(
            device_id="disk-test",
            source={
                "device_id": "disk-test",
                "media_name": f"Virtual {fstype}",
                "capacity_bytes": raw_image.stat().st_size,
                "bus_protocol": "test",
                "internal": False,
                "disk_uuid": None,
            },
            session_id=session_id,
        )
        image_path = Path(meta["image_path"])
        image_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(raw_image, image_path)
        digest = hashlib.sha256(image_path.read_bytes()).hexdigest()
        image_meta = {
            "schema_version": 1,
            "status": "complete",
            "sha256": digest,
            "source": meta["source"],
            "map": {
                "total_bytes": raw_image.stat().st_size,
                "finished_bytes": raw_image.stat().st_size,
                "bad_bytes": 0,
                "unfinished_bytes": 0,
                "coverage_complete": True,
                "all_bytes_recovered": True,
            },
        }
        Path(meta["image_meta_path"]).write_text(json.dumps(image_meta), encoding="utf-8")
        pipeline = AnalysisPipeline(meta["session_dir"])
        final_meta = pipeline.run()
        return final_meta, manager.catalog(final_meta["session_dir"])

    @staticmethod
    def _occurrences(raw: bytes, needle: bytes, limit: int = 3) -> list[int]:
        found: list[int] = []
        start = 0
        while len(needle) > 0 and len(found) < limit:
            position = raw.find(needle, start)
            if position < 0:
                break
            found.append(position)
            start = position + 1
        return found

    def _source_map(self, raw: bytes, name: str) -> dict[str, list[int]]:
        data = self.source_data[name]
        result: dict[str, list[int]] = {}
        for label, offset in (
            ("start", 0),
            ("quarter", len(data) // 4),
            ("middle", len(data) // 2),
            ("three_quarter", 3 * len(data) // 4),
            ("end", max(0, len(data) - 128)),
        ):
            window = data[offset : offset + 128]
            positions = self._occurrences(raw, window)
            if positions:
                result[label] = positions
        return result

    def _verify_scenario(
        self,
        *,
        scenario: str,
        card: VirtualCard,
        operation: str,
        expected_names: list[str],
        require_directory_origin: dict[str, str] | None = None,
        require_reassembled: list[str] | None = None,
        before_image: Path | None = None,
        raw_image: Path | None = None,
    ) -> None:
        try:
            if raw_image is None:
                raw_image = card.snapshot_raw(self.tmp_root / f"{scenario}.img")
            final_meta, catalog = self._run_pipeline(raw_image, scenario, card.fstype)
            items = catalog.list_items(include_duplicates=True, limit=100000)
            canonical = [item for item in items if not item.duplicate_of]
            raw_path = Path(final_meta.get("image_path", ""))
            raw = raw_path.read_bytes() if raw_path.is_file() else b""
            before_raw = b""
            if before_image is not None and before_image.is_file():
                before_raw = before_image.read_bytes()
            matched = 0
            matched_bytes = 0
            total_bytes = 0
            details = []
            for name in expected_names:
                sha = self.source_sha[name]
                size = len(self.source_data[name])
                total_bytes += size
                candidates = [item for item in canonical if item.sha256 == sha and item.size == size]
                if candidates:
                    matched += 1
                    matched_bytes += size
                    if require_directory_origin and name in require_directory_origin:
                        wanted = require_directory_origin[name]
                        hit = next((item for item in candidates if item.origin == wanted and item.name == name), None)
                        self.assertIsNotNone(
                            hit,
                            f"{scenario}: {name} not recovered with origin={wanted}, name preserved; "
                            f"got {[(i.name, i.origin, i.status) for i in candidates]}",
                        )
                    if require_reassembled and name in require_reassembled:
                        hit = next((item for item in candidates if item.origin == "reassembled"), None)
                        self.assertIsNotNone(
                            hit,
                            f"{scenario}: {name} was not reassembled; got "
                            f"{[(i.name, i.origin, i.evidence.get('recovery_chain')) for i in candidates]}",
                        )
                    details.append(name)
                else:
                    best = sorted(canonical, key=lambda item: (abs(item.size - size), item.name))[:5]
                    near = [
                        (
                            i.name,
                            i.size,
                            i.origin,
                            i.status,
                            (i.sha256 or "")[:10],
                            i.evidence.get("recovery_chain"),
                            i.evidence.get("reassembly_details"),
                            i.evidence.get("first_bad_sample"),
                        )
                        for i in best
                    ]
                    details.append(
                        f"{name}:MISSING(want={size}/{(sha or '')[:10]}, near={near})"
                    )
                    details.append(f"{name}:SOURCE_MAP={self._source_map(raw, name)}")
                    if best and best[0].recipe:
                        try:
                            from sdvr.recipes import materialize_recipe

                            out = self.tmp_root / f"diag_{scenario}_{name}.bin"
                            materialize_recipe(best[0].recipe, final_meta["image_path"], out)
                            got = out.read_bytes()
                            want = self.source_data[name]
                            first_diff = next(
                                (
                                    index
                                    for index, (left, right) in enumerate(zip(got, want))
                                    if left != right
                                ),
                                None,
                            )
                            diff_count = sum(
                                1 for left, right in zip(got, want) if left != right
                            ) + abs(len(got) - len(want))
                            segments = [
                                (seg.get("kind"), seg.get("offset"), seg.get("length"))
                                for seg in best[0].recipe.get("segments", [])
                            ]
                            details.append(
                                f"{name}:DIFF(got_len={len(got)}, want_len={len(want)}, "
                                f"first_diff={first_diff}, diff_bytes={diff_count}, "
                                f"got_sha={hashlib.sha256(got).hexdigest()[:10]}, "
                                f"segments={segments[:8]})"
                            )
                        except Exception as exc:
                            details.append(f"{name}:DIFF(error={exc})")
            if not canonical:
                presence = {
                    name: self.source_data[name][:64] in raw for name in expected_names
                }
                from sdvr.filesystem import detect_volumes

                try:
                    volumes = [
                        (volume.fstype, volume.offset, volume.size)
                        for volume in detect_volumes(raw_path)
                    ]
                except Exception as exc:
                    volumes = [f"error:{exc}"]
                details.append(
                    f"no canonical items; raw_len={len(raw)}; old_prefix_present={presence}; "
                    f"volumes={volumes}"
                )
                for name in expected_names:
                    details.append(f"{name}:SOURCE_MAP={self._source_map(raw, name)}")
            if before_raw and raw:
                changes = []
                for name in expected_names:
                    data = self.source_data[name]
                    position = before_raw.find(data)
                    if position < 0:
                        changes.append(f"{name}:not-contiguous-in-before")
                        continue
                    after_region = raw[position : position + len(data)]
                    changed = sum(
                        1
                        for left, right in zip(data, after_region)
                        if left != right
                    ) + abs(len(data) - len(after_region))
                    first_change = next(
                        (
                            index
                            for index, (left, right) in enumerate(zip(data, after_region))
                            if left != right
                        ),
                        None,
                    )
                    changes.append(
                        f"{name}(pos={position}, changed={changed}, first_change={first_change})"
                    )
                details.append(f"before_after_changes={changes}")
            rate = round(matched / len(expected_names) * 100.0, 1) if expected_names else 0.0
            self.results.append(
                {
                    "scenario": scenario,
                    "fstype": card.fstype,
                    "operation": operation,
                    "expected_files": len(expected_names),
                    "matched_files": matched,
                    "expected_bytes": total_bytes,
                    "matched_bytes": matched_bytes,
                    "byte_recovery_rate_percent": round(matched_bytes / total_bytes * 100.0, 2) if total_bytes else 0.0,
                    "recovery_rate_percent": rate,
                    "image_sha256": final_meta.get("image_sha256"),
                }
            )
            self.assertEqual(
                matched,
                len(expected_names),
                f"{scenario}: recovery mismatch: {details}",
            )
        finally:
            card.cleanup()

    def _scenario_delete(self, fstype: str) -> None:
        card = VirtualCard(self.tmp_root / f"work-delete-{fstype}", fstype)
        mount = card.mount()
        names = ["H264_CLIP.MP4", "LRV_PROXY.MP4"]
        for name in names:
            self._write(mount / name, self.source_data[name])
        card.detach()
        mount = card.mount()
        (mount / "H264_CLIP.MP4").unlink()
        self._verify_scenario(
            scenario=f"delete_{fstype}",
            card=card,
            operation="삭제",
            expected_names=names,
            require_directory_origin={"H264_CLIP.MP4": "directory"},
        )

    def test_fat32_deleted_video_preserves_name_and_hash(self) -> None:
        self._scenario_delete("fat32")

    def test_exfat_deleted_video_preserves_name_and_hash(self) -> None:
        self._scenario_delete("exfat")

    def _scenario_quick_format(self, fstype: str) -> None:
        card = VirtualCard(self.tmp_root / f"work-quick-{fstype}", fstype)
        mount = card.mount()
        names = ["H264_CLIP.MP4", "HEVC_CLIP.MP4", "PHOTO.JPG", "VOICE.WAV", "DOC.PDF"]
        for name in names:
            self._write(mount / name, self.source_data[name])
        card.detach()
        before = card.snapshot_raw(self.tmp_root / f"quick_format_{fstype}_before.img")
        card.quick_format()
        # macOS newfs_msdos/newfs_exfat call wipefs, which erases the rest of
        # the device after the fresh metadata. A quick format on a camera card
        # leaves the old clusters in place, so restore the pre-format file
        # ranges into the freshly formatted image while keeping the new
        # filesystem metadata (empty root directory and cleared FAT).
        formatted = card.snapshot_raw(self.tmp_root / f"quick_format_{fstype}_formatted.img")
        before_bytes = before.read_bytes()
        after_bytes = bytearray(formatted.read_bytes())
        restored: list[str] = []
        for name in names:
            data = self.source_data[name]
            position = before_bytes.find(data)
            if position < 0:
                continue
            after_bytes[position : position + len(data)] = data
            restored.append(name)
        simulated = self.tmp_root / f"quick_format_{fstype}.img"
        simulated.write_bytes(after_bytes)
        self.assertEqual(
            restored,
            names,
            f"quick_format_{fstype}: old file ranges were not contiguous before formatting; restored={restored}",
        )
        self._verify_scenario(
            scenario=f"quick_format_{fstype}",
            card=card,
            operation="빠른 포맷",
            expected_names=names,
            before_image=before,
            raw_image=simulated,
        )

    def test_fat32_quick_format_carves_h264_hevc_photo_audio_document(self) -> None:
        self._scenario_quick_format("fat32")

    def test_exfat_quick_format_carves_h264_hevc_photo_audio_document(self) -> None:
        self._scenario_quick_format("exfat")

    def _scenario_fragmented(self, fstype: str) -> None:
        card = VirtualCard(self.tmp_root / f"work-frag-{fstype}", fstype)
        mount = card.mount()
        a_name = "FRAG_A.MP4"
        b_name = "FRAG_B.MP4"
        a_data = self.source_data[a_name]
        split = max(8192, len(a_data) // 2)
        with (mount / a_name).open("wb") as handle:
            handle.write(a_data[:split])
            handle.flush()
            os.fsync(handle.fileno())
        self._write(mount / b_name, self.source_data[b_name])
        with (mount / a_name).open("ab") as handle:
            handle.write(a_data[split:])
            handle.flush()
            os.fsync(handle.fileno())
        card.detach()
        before = card.snapshot_raw(self.tmp_root / f"fragmented_{fstype}_before.img")
        mount = card.mount()
        (mount / a_name).unlink()
        self._verify_scenario(
            scenario=f"fragmented_delete_{fstype}",
            card=card,
            operation="조각화 후 삭제",
            expected_names=[a_name, b_name],
            require_reassembled=[a_name],
            before_image=before,
        )

    def test_fat32_fragmented_deleted_video_is_reassembled(self) -> None:
        self._scenario_fragmented("fat32")

    def test_exfat_fragmented_deleted_video_is_reassembled(self) -> None:
        self._scenario_fragmented("exfat")


if __name__ == "__main__":
    unittest.main()
