from __future__ import annotations

import shutil
import tempfile
import types
import unittest
from pathlib import Path

from sdvr.errors import SafetyError
from sdvr.mac import MacPlatform, normalize_device_id

from tests.helpers import (
    ScriptedRunner,
    disk_plist,
    make_device_nodes,
    make_external_runner_handler,
)


class DeviceSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.devroot = self.tmp / "dev"
        make_device_nodes(self.devroot, "disk3", "disk4", "disk5")

    def platform(self, handler, free=None) -> MacPlatform:
        runner = ScriptedRunner(handler)
        usage = (
            (lambda _path: types.SimpleNamespace(free=free))
            if free is not None
            else shutil.disk_usage
        )
        return MacPlatform(runner, device_root=self.devroot, disk_usage=usage)

    def test_normalize_accepts_only_whole_disk_names(self) -> None:
        self.assertEqual(normalize_device_id("disk4"), "disk4")
        self.assertEqual(normalize_device_id("/dev/disk12"), "disk12")
        for bad in ("disk4s1", "rdisk4", "sda", "../disk4", "/dev/disk4s1", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(SafetyError):
                    normalize_device_id(bad)

    def test_external_whole_disk_is_accepted(self) -> None:
        info = self.platform(
            make_external_runner_handler(self.tmp, source_bytes=b"x" * 4096)
        ).require_external_device("disk4")
        self.assertFalse(info.internal)
        self.assertEqual(info.device_id, "disk4")
        self.assertEqual(info.raw_node, "/dev/rdisk4")
        self.assertEqual(info.capacity_bytes, 4096)

    def test_internal_disk_is_refused(self) -> None:
        handler = make_external_runner_handler(self.tmp, internal=True)
        with self.assertRaisesRegex(SafetyError, "internal disk"):
            self.platform(handler).require_external_device("disk4")

    def test_builtin_secure_digital_slot_is_allowed(self) -> None:
        handler = make_external_runner_handler(
            self.tmp, internal=True, bus="Secure Digital", media="Apple SDXC Reader"
        )
        info = self.platform(handler).require_external_device("disk4")
        self.assertTrue(info.internal)
        self.assertTrue(info.is_builtin_sd)
        self.assertTrue(info.eligible_for_imaging)

    def test_other_internal_protocol_is_still_refused(self) -> None:
        handler = make_external_runner_handler(
            self.tmp, internal=True, bus="Apple Fabric", media="APPLE SSD"
        )
        with self.assertRaisesRegex(SafetyError, "internal disk"):
            self.platform(handler).require_external_device("disk4")

    def test_mounted_source_card_is_refused(self) -> None:
        handler = make_external_runner_handler(
            self.tmp,
            mount_output=(
                "/dev/disk3s1s1 on / (apfs, local, read-only, journaled)\n"
                "/dev/disk4s1 on /Volumes/SD CARD (exfat, local, nodev, nosuid)\n"
            ),
        )
        with self.assertRaisesRegex(SafetyError, "is mounted"):
            self.platform(handler).require_external_device("disk4")

    def test_mounted_other_disk_does_not_block_source(self) -> None:
        handler = make_external_runner_handler(
            self.tmp,
            mount_output="/dev/disk3s1s1 on / (apfs, local, read-only, journaled)\n",
        )
        info = self.platform(handler).require_external_device("disk4")
        self.assertEqual(info.device_id, "disk4")

    def test_partition_is_refused(self) -> None:
        def handler(args):
            return {
                "stdout": disk_plist(
                    "disk4", whole=False, parent="disk4", internal=False
                )
            }

        with self.assertRaisesRegex(SafetyError, "not a whole physical disk"):
            self.platform(handler).query_device("disk4")

    def test_missing_internal_flag_fails_closed(self) -> None:
        def handler(args):
            return {
                "stdout": disk_plist(
                    "disk4", include_internal=False, internal=False
                )
            }

        with self.assertRaisesRegex(SafetyError, "whether disk4 is internal"):
            self.platform(handler).query_device("disk4")

    def test_missing_capacity_fails_closed(self) -> None:
        def handler(args):
            return {"stdout": disk_plist("disk4", total_size_key="", internal=False)}

        with self.assertRaisesRegex(SafetyError, "valid capacity"):
            self.platform(handler).query_device("disk4")

    def test_system_whole_disk_maps_root_volume(self) -> None:
        self.assertEqual(
            self.platform(make_external_runner_handler(self.tmp)).system_whole_disk(),
            "disk3",
        )

    def test_list_devices_marks_internal_but_returns_it(self) -> None:
        def handler(args):
            target = args[3]
            if target == "/dev/disk3":
                return {"stdout": disk_plist("disk3", internal=True, size=100, media="APPLE SSD")}
            if target == "/dev/disk4":
                return {"stdout": disk_plist("disk4", internal=False, size=200)}
            if target == "/":
                return {"stdout": disk_plist("disk3s1", whole=False, parent="disk3", internal=True)}
            return {"returncode": 1}

        devices = self.platform(handler).list_devices()
        by_id = {item.device_id: item for item in devices}
        self.assertTrue(by_id["disk3"].internal)
        self.assertFalse(by_id["disk4"].internal)
        self.assertNotIn("disk5", by_id)

    def test_destination_on_source_partition_is_refused(self) -> None:
        handler = make_external_runner_handler(
            self.tmp, df_filesystem="/dev/disk4s2"
        )
        platform = self.platform(handler)
        source = platform.require_external_device("disk4")
        with self.assertRaisesRegex(SafetyError, "on source card"):
            platform.check_destination_path(self.tmp / "out.img", source)

    def test_destination_on_system_disk_is_allowed(self) -> None:
        handler = make_external_runner_handler(self.tmp)
        platform = self.platform(handler)
        source = platform.require_external_device("disk4")
        resolved = platform.check_destination_path(self.tmp / "out.img", source)
        self.assertEqual(resolved, (self.tmp / "out.img").resolve())

    def test_destination_on_network_mount_is_allowed(self) -> None:
        handler = make_external_runner_handler(
            self.tmp, df_filesystem="//server/share"
        )
        platform = self.platform(handler)
        source = platform.require_external_device("disk4")
        platform.check_destination_path(self.tmp / "out.img", source)

    def test_insufficient_free_space_is_refused(self) -> None:
        handler = make_external_runner_handler(self.tmp)
        platform = self.platform(handler, free=10)
        source = platform.require_external_device("disk4")
        with self.assertRaisesRegex(SafetyError, "Not enough free space"):
            platform.check_destination_path(self.tmp / "out.img", source, required_bytes=20)

    def test_symlink_image_path_is_refused(self) -> None:
        handler = make_external_runner_handler(self.tmp)
        platform = self.platform(handler)
        source = platform.require_external_device("disk4")
        target = self.tmp / "target.img"
        target.write_bytes(b"x")
        link = self.tmp / "link.img"
        link.symlink_to(target)
        with self.assertRaisesRegex(SafetyError, "symbolic link"):
            platform.check_destination_path(link, source)

    def test_existing_directory_as_image_path_is_refused(self) -> None:
        handler = make_external_runner_handler(self.tmp)
        platform = self.platform(handler)
        source = platform.require_external_device("disk4")
        directory = self.tmp / "folder.img"
        directory.mkdir()
        with self.assertRaisesRegex(SafetyError, "not a regular file"):
            platform.check_destination_path(directory, source)


if __name__ == "__main__":
    unittest.main()
