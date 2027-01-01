from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path

from sdvr.imaging import ImagingService
from sdvr.mac import DeviceInfo
from sdvr.system import SubprocessRunner, find_tool


class RegularFilePlatform:
    """Test-only platform adapter: exposes a regular file as the input 'disk'."""

    def __init__(self, source: Path) -> None:
        self.source = source
        self.size = source.stat().st_size

    def require_external_device(self, value: str) -> DeviceInfo:
        if value != "disk4":
            raise AssertionError(f"unexpected test device {value}")
        return DeviceInfo(
            device_id="disk4",
            node=str(self.source),
            raw_node=str(self.source),
            media_name="ddrescue integration fixture",
            capacity_bytes=self.size,
            bus_protocol="file",
            internal=False,
            removable=True,
            ejectable=True,
            mount_point="",
            disk_uuid=None,
        )

    def system_whole_disk(self) -> None:
        return None

    def check_destination_path(self, image_path, source, required_bytes=0) -> Path:
        return Path(image_path).resolve()


def ddrescue_path() -> str | None:
    return find_tool("ddrescue")


@unittest.skipUnless(os.name == "posix", "real ddrescue test requires POSIX")
@unittest.skipUnless(ddrescue_path(), "GNU ddrescue is not installed")
class RealDdrescueTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.source = self.tmp / "source.bin"
        self.data = bytes(range(256)) * 4096  # 1 MiB
        self.source.write_bytes(self.data)
        self.image = self.tmp / "out" / "fixture.img"
        self.runner = SubprocessRunner()
        self.service = ImagingService(
            RegularFilePlatform(self.source),
            self.runner,
            which=lambda _name: ddrescue_path(),
        )

    def test_real_ddrescue_full_image_matches_source_sha256(self) -> None:
        plan = self.service.prepare("disk4", self.image)
        result = self.service.execute(plan)
        self.assertEqual(result.status, "complete")
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.sha256, hashlib.sha256(self.data).hexdigest())
        self.assertEqual(self.image.read_bytes(), self.data)
        meta = json.loads(Path(f"{self.image}.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["status"], "complete")
        self.assertTrue(meta["map"]["all_bytes_recovered"])

    def test_real_ddrescue_extends_partial_map_on_resume(self) -> None:
        self.image.parent.mkdir(parents=True)
        map_path = Path(f"{self.image}.map")
        meta_path = Path(f"{self.image}.meta.json")
        tool = ddrescue_path()
        self.assertIsNotNone(tool)

        partial = self.runner.run(
            [tool, "--size", str(len(self.data) // 2), str(self.source), str(self.image), str(map_path)]
        )
        self.assertEqual(partial.returncode, 0, partial.stderr)
        self.assertTrue(self.image.exists())
        self.assertTrue(map_path.exists())

        meta = {
            "schema_version": 1,
            "status": "incomplete",
            "source": {
                "device_id": "disk4",
                "node": str(self.source),
                "raw_node": str(self.source),
                "media_name": "ddrescue integration fixture",
                "capacity_bytes": len(self.data),
                "bus_protocol": "file",
                "internal": False,
                "disk_uuid": None,
            },
            "created_at": "fixture",
            "updated_at": "fixture",
            "attempts": [],
        }
        meta_path.write_text(json.dumps(meta), encoding="utf-8")

        plan = self.service.prepare("disk4", self.image)
        self.assertEqual(plan.state, "resume")
        result = self.service.execute(plan)
        self.assertEqual(result.status, "complete")
        self.assertEqual(result.sha256, hashlib.sha256(self.data).hexdigest())
        self.assertEqual(self.image.read_bytes(), self.data)


if __name__ == "__main__":
    unittest.main()
