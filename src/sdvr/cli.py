from __future__ import annotations

import argparse
import json
import sys
import time

from . import __version__
from .envcheck import check_environment, format_environment
from .errors import SDVRError, SafetyError
from .imaging import (
    ImagingService,
    verify_confirmation,
    verify_image,
)
from .mac import MacPlatform, format_bytes
from .pipeline import AnalysisPipeline
from .recovery import recover_items
from .runtime import runtime_tool
from .server import serve
from .session import SessionManager
from .system import SubprocessRunner


class _HashProgress:
    def __init__(self) -> None:
        self.last = 0.0
        self.last_done = 0

    def __call__(self, done: int, total: int) -> None:
        now = time.monotonic()
        if done == total or now - self.last >= 2.0:
            pct = (done * 100.0 / total) if total else 100.0
            end = "\n" if done == total else "\r"
            print(
                f"SHA-256: {pct:5.1f}%  {format_bytes(done)} / {format_bytes(total)}",
                file=sys.stderr,
                end=end,
                flush=True,
            )
            self.last = now
            self.last_done = done


def _cmd_env(args: argparse.Namespace) -> int:
    report = check_environment()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_environment(report))
    return 0 if report["ready_for_stage1"] else 1


def _cmd_devices(args: argparse.Namespace) -> int:
    platform = MacPlatform(SubprocessRunner())
    devices = platform.list_devices()
    if args.json:
        print(json.dumps([item.to_dict() for item in devices], ensure_ascii=False, indent=2))
        return 0
    if not devices:
        print("No whole disks found.")
        return 0
    print("WHOLE DISKS (metadata only; nothing was read from these devices)")
    print(
        f"{'DEVICE':<8} {'ACCESS':<10} {'CAPACITY':>14}  "
        f"{'BUS':<12} {'INTERNAL':<8} NAME"
    )
    for item in devices:
        access = "REFUSED" if not item.eligible_for_imaging else (
            "built-in SD" if item.is_builtin_sd else "external"
        )
        print(
            f"{item.device_id:<8} {access:<10} {format_bytes(item.capacity_bytes):>14}  "
            f"{item.bus_protocol:<14} {str(item.internal):<8} {item.media_name}"
        )
    print()
    print("Internal disks are refused. External disks and the built-in Secure Digital slot are allowed.")
    return 0


def _print_result(result, already_complete: bool = False) -> None:
    print("")
    if already_complete:
        print("Image was already complete; verified stored SHA-256. No card read occurred.")
    print(f"Status:   {result.status}")
    print(f"Image:    {result.image_path}")
    print(f"Mapfile:  {result.map_path}")
    print(f"Metadata: {result.meta_path}")
    print(f"SHA-256:  {result.sha256}")
    print(
        f"Bytes:    {result.finished_bytes:,} recovered, {result.bad_bytes:,} bad, "
        f"{result.unfinished_bytes:,} unfinished "
        f"(card capacity {result.expected_bytes:,})"
    )
    if result.status != "complete":
        print(
            "INCOMPLETE: the image is not a fully recovered copy. "
            "Re-run the same command to resume from the ddrescue mapfile.",
            file=sys.stderr,
        )


def _cmd_image(args: argparse.Namespace) -> int:
    if args.retries < 0:
        raise SafetyError("--retries must be zero or greater.")
    runner = SubprocessRunner()
    platform = MacPlatform(runner)
    service = ImagingService(platform, runner)

    plan = service.prepare(args.device, args.image)

    if plan.state == "complete":
        result = service.execute(plan)
        _print_result(result, already_complete=True)
        return 0

    verify_confirmation(
        plan.source,
        args.confirm_device,
        args.confirm_size_bytes,
    )
    print(
        "Confirmed. Source is opened read-only by ddrescue; "
        "no filesystem check, repair, format, or mount is performed."
    )
    if plan.paths.image.exists():
        print("Existing image + mapfile + metadata found: resuming.")
    else:
        print("No existing bundle found: starting a new image.")
    print(
        f"Destination: {plan.paths.image} "
        f"(free-space requirement {format_bytes(plan.required_bytes)})"
    )
    print("")

    result = service.execute(
        plan,
        retries=args.retries,
        hash_progress=_HashProgress(),
    )
    _print_result(result)
    return result.exit_code


def _cmd_verify_image(args: argparse.Namespace) -> int:
    report = verify_image(args.image)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"Recorded SHA-256: {report['recorded_sha256']}")
        print(f"Actual SHA-256:   {report['actual_sha256']}")
        print(f"Image size:       {report['image_size_bytes']:,} bytes")
        print(f"Recorded status:  {report['status']}")
        print("Result:           MATCH" if report["match"] else "Result:           MISMATCH")
    return 0 if report["match"] else 1


def _cmd_serve(args: argparse.Namespace) -> int:
    serve(port=args.port, open_browser=not args.no_browser)
    return 0


def _cmd_analyze(args: argparse.Namespace) -> int:
    def progress(fraction: float, stage: str, message: str) -> None:
        print(f"[{fraction * 100:5.1f}%] {stage}: {message}", file=sys.stderr, flush=True)

    pipeline = AnalysisPipeline(args.session_dir, progress=progress)
    meta = pipeline.run()
    catalog = SessionManager(args.session_dir).catalog(args.session_dir)
    stats = catalog.stats()
    print(f"Session: {meta['id']}")
    print(f"Status:  {meta['status']}")
    print(f"Items:   {stats['total']} (healthy={stats['by_status'].get('healthy', 0)}, "
          f"partial={stats['by_status'].get('partial', 0)}, failed={stats['by_status'].get('failed', 0)}, "
          f"duplicates={stats['duplicates']})")
    print(f"Report:  {meta.get('report_html')}")
    return 0


def _cmd_recover(args: argparse.Namespace) -> int:
    manager = SessionManager(".")
    meta = manager.load(args.session_dir)
    platform = MacPlatform(SubprocessRunner(), which=runtime_tool)
    ids = [item.strip() for item in args.ids.split(",") if item.strip()]
    files = recover_items(platform, meta, ids, args.destination)
    for item in files:
        print(f"{item['sha256']}  {item['path']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sdvr",
        description=(
            "Read-only SD card imaging and video recovery helper. "
            "Stage 1 covers imaging, resume, and SHA-256 recording."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    env_parser = sub.add_parser("env", help="show OS, RAM, Python, and required tools")
    env_parser.add_argument("--json", action="store_true")
    env_parser.set_defaults(func=_cmd_env)

    devices_parser = sub.add_parser("devices", help="list whole disks and mark internal ones")
    devices_parser.add_argument("--json", action="store_true")
    devices_parser.set_defaults(func=_cmd_devices)

    image_parser = sub.add_parser(
        "image",
        help="image an external whole disk with ddrescue, resumable mapfile, and SHA-256",
    )
    image_parser.add_argument("--device", required=True, help="whole disk, for example disk4")
    image_parser.add_argument(
        "--image", required=True, help="destination image path; .map and .meta.json are added beside it"
    )
    image_parser.add_argument(
        "--confirm-device",
        help="exact diskN after visually checking the displayed device",
    )
    image_parser.add_argument(
        "--confirm-size-bytes",
        type=int,
        help="exact capacity in bytes after visually checking the displayed capacity",
    )
    image_parser.add_argument(
        "--retries",
        type=int,
        default=0,
        help="ddrescue retry passes for existing bad sectors (default: 0)",
    )
    image_parser.set_defaults(func=_cmd_image)

    verify_parser = sub.add_parser(
        "verify-image", help="recompute image SHA-256 and compare with metadata"
    )
    verify_parser.add_argument("--image", required=True)
    verify_parser.add_argument("--json", action="store_true")
    verify_parser.set_defaults(func=_cmd_verify_image)

    serve_parser = sub.add_parser("serve", help="run the local Korean web UI")
    serve_parser.add_argument("--port", type=int, default=0, help="0 picks a free localhost port")
    serve_parser.add_argument("--no-browser", action="store_true")
    serve_parser.set_defaults(func=_cmd_serve)

    analyze_parser = sub.add_parser("analyze", help="analyze an existing session image")
    analyze_parser.add_argument("--session-dir", required=True)
    analyze_parser.set_defaults(func=_cmd_analyze)

    recover_parser = sub.add_parser("recover", help="recover selected item ids from a session")
    recover_parser.add_argument("--session-dir", required=True)
    recover_parser.add_argument("--ids", required=True, help="comma-separated item ids")
    recover_parser.add_argument("--destination", required=True)
    recover_parser.set_defaults(func=_cmd_recover)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except SDVRError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted. Existing image and mapfile were left in place.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
