from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from sdvr.errors import ImagingError, SafetyError
from sdvr.imaging import (
    ImagingService,
    parse_mapfile,
    sha256_file,
    verify_confirmation,
    verify_image,
)
from sdvr.mac import MacPlatform

from tests.helpers import (
    ScriptedRunner,
    make_device_nodes,
    make_external_runner_handler,
)


def map_text(blocks: list[tuple[int, int, str]], current: str = "+") -> str:
    lines = [
        "# Mapfile. Created by GNU ddrescue version 1.30",
        "# current_pos  current_status  current_pass",
        f"0x00000000     {current}               1",
        "#      pos        size  status",
    ]
    for start, size, status in blocks:
        lines.append(f"0x{start:08X}  0x{size:08X}  {status}")
    return "\n".join(lines) + "\n"


class MapfileTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def write_map(self, text: str) -> Path:
        path = self.tmp / "card.img.map"
        path.write_text(text, encoding="utf-8")
        return path

    def test_complete_map(self) -> None:
        stats = parse_mapfile(
            self.write_map(map_text([(0, 16, "+"), (16, 32, "+")])),
            expected_bytes=48,
        )
        self.assertTrue(stats.complete)
        self.assertTrue(stats.coverage_complete)
        self.assertEqual(stats.finished_bytes, 48)
        self.assertEqual(stats.bad_bytes, 0)
        self.assertEqual(stats.unfinished_bytes, 0)

    def test_bad_sectors_are_coverage_complete_but_not_byte_complete(self) -> None:
        stats = parse_mapfile(
            self.write_map(map_text([(0, 16, "+"), (16, 8, "-")])),
            expected_bytes=24,
        )
        self.assertTrue(stats.coverage_complete)
        self.assertFalse(stats.complete)
        self.assertEqual(stats.bad_bytes, 8)
        self.assertEqual(stats.unfinished_bytes, 0)

    def test_interrupted_map(self) -> None:
        stats = parse_mapfile(
            self.write_map(map_text([(0, 16, "+"), (16, 16, "?")], current="?")),
            expected_bytes=32,
        )
        self.assertFalse(stats.complete)
        self.assertFalse(stats.coverage_complete)
        self.assertEqual(stats.finished_bytes, 16)
        self.assertEqual(stats.unfinished_bytes, 16)

    def test_inline_comment_and_decimal_octal_numbers(self) -> None:
        text = (
            "# heading\n"
            "0 + 1 # current\n"
            "0 020 + # 16 bytes\n"
            "020 0x10 +\n"
        )
        stats = parse_mapfile(self.write_map(text), expected_bytes=32)
        self.assertTrue(stats.complete)

    def test_gap_is_rejected(self) -> None:
        with self.assertRaisesRegex(ImagingError, "not contiguous"):
            parse_mapfile(self.write_map(map_text([(0, 16, "+"), (24, 8, "+")])))

    def test_wrong_coverage_is_rejected(self) -> None:
        with self.assertRaisesRegex(ImagingError, "expected 64"):
            parse_mapfile(self.write_map(map_text([(0, 32, "+")])), expected_bytes=64)

    def test_invalid_status_is_rejected(self) -> None:
        with self.assertRaisesRegex(ImagingError, "Invalid ddrescue block status"):
            parse_mapfile(self.write_map(map_text([(0, 32, "X")])))

    def test_zero_size_block_is_rejected(self) -> None:
        with self.assertRaisesRegex(ImagingError, "zero-sized"):
            parse_mapfile(self.write_map(map_text([(0, 0, "+")])))


class Sha256Tests(unittest.TestCase):
    def test_known_vector(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "abc.bin"
            path.write_bytes(b"abc")
            digest, size = sha256_file(path, chunk_size=2)
            self.assertEqual(size, 3)
            self.assertEqual(
                digest,
                "ba7816bf8f01cfea414140de5dae2223"
                "b00361a396177a9cb410ff61f20015ad",
            )


class ImagingServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.devroot = self.tmp / "dev"
        make_device_nodes(self.devroot, "disk3", "disk4")
        self.source = bytes(range(64))
        self.source_node = self.devroot / "rdisk4"
        self.source_node.write_bytes(self.source)
        self.image = self.tmp / "backup" / "card.img"

    def make_service(self, behavior, **overrides) -> tuple[ImagingService, ScriptedRunner]:
        params = {
            "source_bytes": self.source,
            "capacity": len(self.source),
            "ddrescue_behavior": behavior,
        }
        params.update(overrides)
        handler = make_external_runner_handler(self.tmp, **params)
        runner = ScriptedRunner(handler)
        platform = MacPlatform(runner, device_root=self.devroot)
        service = ImagingService(
            platform,
            runner,
            which=lambda name: "/fake/ddrescue" if name == "ddrescue" else None,
        )
        return service, runner

    def full_behavior(self, calls: list[list[str]] | None = None):
        def behavior(args: list[str]) -> dict:
            if calls is not None:
                calls.append(list(args))
            source = self.source
            image = Path(args[-2])
            map_path = Path(args[-1])
            image.write_bytes(source)
            map_path.write_text(
                map_text([(0, len(source), "+")]), encoding="utf-8"
            )
            return {"returncode": 0}

        return behavior

    def test_fresh_imaging_records_sha_and_never_changes_source(self) -> None:
        before_stat = self.source_node.stat()
        service, runner = self.make_service(self.full_behavior())
        plan = service.prepare("disk4", self.image)
        self.assertEqual(plan.state, "fresh")
        result = service.execute(plan)

        self.assertEqual(result.status, "complete")
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.sha256, hashlib.sha256(self.source).hexdigest())
        self.assertEqual(self.image.read_bytes(), self.source)
        self.assertEqual(self.source_node.read_bytes(), self.source)
        self.assertEqual(self.source_node.stat().st_mtime_ns, before_stat.st_mtime_ns)

        meta = json.loads(Path(f"{self.image}.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["status"], "complete")
        self.assertEqual(meta["sha256"], result.sha256)
        self.assertEqual(meta["source"]["device_id"], "disk4")
        self.assertTrue(meta["map"]["all_bytes_recovered"])
        self.assertEqual(len(meta["attempts"]), 1)

        ddrescue_calls = [
            call for call in runner.calls if call[0] == "/fake/ddrescue" and "--version" not in call
        ]
        self.assertEqual(len(ddrescue_calls), 1)
        self.assertEqual(
            ddrescue_calls[0],
            ["/fake/ddrescue", "/dev/rdisk4", str(self.image.resolve()), str(Path(f"{self.image}.map").resolve())],
        )
        self.assertTrue(verify_image(self.image)["match"])

    def test_complete_bundle_is_verified_without_reading_card_again(self) -> None:
        service, runner = self.make_service(self.full_behavior())
        first = service.execute(service.prepare("disk4", self.image))
        self.assertEqual(first.status, "complete")
        version_calls_before = len(runner.calls)

        plan = service.prepare("disk4", self.image)
        self.assertEqual(plan.state, "complete")
        second = service.execute(plan)
        self.assertTrue(second.already_complete)
        self.assertEqual(second.sha256, first.sha256)
        ddrescue_after = [call for call in runner.calls[version_calls_before:] if call[0] == "/fake/ddrescue"]
        self.assertEqual(ddrescue_after, [])

    def test_tampered_complete_image_is_refused(self) -> None:
        service, _ = self.make_service(self.full_behavior())
        service.execute(service.prepare("disk4", self.image))
        self.image.write_bytes(b"tampered" + b"\x00" * (len(self.source) - 8))
        with self.assertRaisesRegex(ImagingError, "no longer matches metadata"):
            service.execute(service.prepare("disk4", self.image))

    def test_interrupted_image_resumes_with_same_mapfile(self) -> None:
        src = self.source
        ddrescue_calls: list[list[str]] = []

        def behavior(args: list[str]) -> dict:
            ddrescue_calls.append(list(args))
            image = Path(args[-2])
            map_path = Path(args[-1])
            if not image.exists():
                image.write_bytes(src[:32])
                map_path.write_text(
                    map_text([(0, 32, "+"), (32, 32, "?")], current="?"),
                    encoding="utf-8",
                )
                return {"returncode": 1, "stderr": "simulated interruption"}
            # Simulate ddrescue resuming from the existing mapfile.
            old = image.read_bytes()
            image.write_bytes(old + src[len(old):])
            map_path.write_text(map_text([(0, 64, "+")]), encoding="utf-8")
            return {"returncode": 0}

        service, _ = self.make_service(behavior)
        first_plan = service.prepare("disk4", self.image)
        first = service.execute(first_plan)
        self.assertEqual(first.status, "incomplete")
        self.assertEqual(first.exit_code, 2)
        self.assertEqual(first.finished_bytes, 32)
        self.assertEqual(first.unfinished_bytes, 32)
        self.assertFalse(first.coverage_complete)
        self.assertEqual(
            first.sha256, hashlib.sha256(src[:32]).hexdigest()
        )
        self.assertEqual(self.source_node.read_bytes(), src)

        second_plan = service.prepare("disk4", self.image)
        self.assertEqual(second_plan.state, "resume")
        self.assertEqual(second_plan.required_bytes, 32)
        second = service.execute(second_plan, retries=2)
        self.assertEqual(second.status, "complete")
        self.assertEqual(second.sha256, hashlib.sha256(src).hexdigest())
        self.assertEqual(self.image.read_bytes(), src)
        self.assertEqual(len(ddrescue_calls), 2)
        self.assertEqual(ddrescue_calls[1][-3:], ddrescue_calls[0][-3:])
        self.assertIn("-r", ddrescue_calls[1])
        self.assertNotIn("-r", ddrescue_calls[0])

        meta = json.loads(Path(f"{self.image}.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["status"], "complete")
        self.assertEqual(len(meta["attempts"]), 2)
        self.assertFalse(meta["attempts"][0]["resumed"])
        self.assertTrue(meta["attempts"][1]["resumed"])
        self.assertEqual(meta["attempts"][1]["retry_passes"], 2)

    def test_bad_sectors_are_reported_not_hidden(self) -> None:
        def behavior(args: list[str]) -> dict:
            image = Path(args[-2])
            map_path = Path(args[-1])
            image.write_bytes(self.source[:32] + b"\x00" * 32)
            map_path.write_text(
                map_text([(0, 32, "+"), (32, 32, "-")], current="+"),
                encoding="utf-8",
            )
            return {"returncode": 0}

        service, _ = self.make_service(behavior)
        result = service.execute(service.prepare("disk4", self.image))
        self.assertEqual(result.status, "incomplete")
        self.assertEqual(result.exit_code, 2)
        self.assertTrue(result.coverage_complete)
        self.assertFalse(result.all_bytes_recovered)
        self.assertEqual(result.bad_bytes, 32)
        self.assertEqual(result.finished_bytes, 32)
        self.assertEqual(result.sha256, hashlib.sha256(self.image.read_bytes()).hexdigest())
        meta = json.loads(Path(f"{self.image}.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["status"], "incomplete")
        self.assertEqual(meta["map"]["bad_bytes"], 32)
        self.assertFalse(meta["map"]["all_bytes_recovered"])

    def test_failure_before_copy_allows_clean_retry(self) -> None:
        def behavior(args: list[str]) -> dict:
            return {"returncode": 1, "stderr": "device vanished"}

        service, _ = self.make_service(behavior)
        with self.assertRaisesRegex(ImagingError, "created no mapfile"):
            service.execute(service.prepare("disk4", self.image))
        meta_path = Path(f"{self.image}.meta.json")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["status"], "failed_before_copy")
        self.assertFalse(Path(f"{self.image}.map").exists())
        self.assertFalse(self.image.exists())

        retry_plan = service.prepare("disk4", self.image)
        self.assertEqual(retry_plan.state, "fresh")

    def test_unknown_bundle_without_metadata_is_refused(self) -> None:
        self.image.parent.mkdir(parents=True)
        self.image.write_bytes(b"unknown")
        service, _ = self.make_service(self.full_behavior())
        with self.assertRaisesRegex(ImagingError, "without metadata"):
            service.prepare("disk4", self.image)
        self.assertEqual(self.image.read_bytes(), b"unknown")

    def test_symlink_bundle_path_is_refused_before_resolution(self) -> None:
        service, _ = self.make_service(self.full_behavior())
        self.image.parent.mkdir(parents=True)
        target = self.tmp / "target.bin"
        target.write_bytes(b"target")
        self.image.symlink_to(target)
        with self.assertRaisesRegex(SafetyError, "symbolic link"):
            service.prepare("disk4", self.image)
        self.assertEqual(target.read_bytes(), b"target")

    def test_resume_refuses_different_capacity(self) -> None:
        def partial(args: list[str]) -> dict:
            image = Path(args[-2])
            map_path = Path(args[-1])
            image.write_bytes(self.source[:32])
            map_path.write_text(
                map_text([(0, 32, "+"), (32, 32, "?")], current="?"),
                encoding="utf-8",
            )
            return {"returncode": 1}

        service, _ = self.make_service(partial)
        service.execute(service.prepare("disk4", self.image))

        other_service, _ = self.make_service(
            self.full_behavior(), source_bytes=b"x" * 128, capacity=128
        )
        with self.assertRaisesRegex(ImagingError, "different capacity"):
            other_service.prepare("disk4", self.image)

    def test_resume_refuses_changed_disk_uuid(self) -> None:
        def partial(args: list[str]) -> dict:
            image = Path(args[-2])
            map_path = Path(args[-1])
            image.write_bytes(self.source[:32])
            map_path.write_text(
                map_text([(0, 32, "+"), (32, 32, "?")], current="?"),
                encoding="utf-8",
            )
            return {"returncode": 1}

        service, _ = self.make_service(partial, disk_uuid="UUID-A")
        service.execute(service.prepare("disk4", self.image))
        other, _ = self.make_service(self.full_behavior(), disk_uuid="UUID-B")
        with self.assertRaisesRegex(ImagingError, "disk UUID"):
            other.prepare("disk4", self.image)

    def test_missing_ddrescue_is_reported_before_creating_bundle(self) -> None:
        service, _ = self.make_service(self.full_behavior())
        service.which = lambda name: None
        plan = service.prepare("disk4", self.image)
        with self.assertRaisesRegex(ImagingError, "ddrescue was not found"):
            service.execute(plan)
        self.assertFalse(self.image.exists())
        self.assertFalse(Path(f"{self.image}.map").exists())
        self.assertFalse(Path(f"{self.image}.meta.json").exists())

    def test_confirmation_flags_require_exact_device_and_size(self) -> None:
        service, _ = self.make_service(self.full_behavior())
        info = service.platform.query_device("disk4")
        output: list[str] = []
        verify_confirmation(
            info,
            "disk4",
            len(self.source),
            input_fn=lambda _prompt: (_ for _ in ()).throw(AssertionError("prompted")),
            output_fn=output.append,
        )
        self.assertIn("USB SD Reader", "\n".join(output))

        with self.assertRaises(SafetyError):
            verify_confirmation(
                info, "disk4", len(self.source) + 1, output_fn=lambda _line: None
            )
        with self.assertRaises(SafetyError):
            verify_confirmation(
                info, None, len(self.source), output_fn=lambda _line: None
            )

    def test_interactive_confirmation_requires_exact_token(self) -> None:
        service, _ = self.make_service(self.full_behavior())
        info = service.platform.query_device("disk4")
        token = info.confirmation_token()
        verify_confirmation(
            info,
            None,
            None,
            input_fn=lambda _prompt: token,
            output_fn=lambda _line: None,
        )
        with self.assertRaisesRegex(SafetyError, "did not match"):
            verify_confirmation(
                info,
                None,
                None,
                input_fn=lambda _prompt: "disk4",
                output_fn=lambda _line: None,
            )


if __name__ == "__main__":
    unittest.main()
