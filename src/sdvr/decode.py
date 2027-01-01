from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .errors import SDVRError


class DecodeError(SDVRError):
    pass


@dataclass
class DecodeResult:
    status: str = "failed"
    detail: str = ""
    duration: float | None = None
    width: int | None = None
    height: int | None = None
    codec: str | None = None
    decoded_frames: int = 0
    error_lines: list[str] = field(default_factory=list)
    probe: dict[str, Any] = field(default_factory=dict)


def _run_capture(
    args: list[str],
    *,
    cancel: Callable[[], bool] | None = None,
    tail_limit: int = 65536,
    timeout: float = 120.0,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise DecodeError(f"could not execute {args[0]}: {exc}") from exc
    buffers = [bytearray(), bytearray()]

    def drain(stream, buffer: bytearray) -> None:
        try:
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    break
                buffer.extend(chunk)
                if len(buffer) > tail_limit:
                    del buffer[: len(buffer) - tail_limit]
        finally:
            try:
                stream.close()
            except OSError:
                pass

    threads = [
        threading.Thread(target=drain, args=(proc.stdout, buffers[0]), daemon=True),
        threading.Thread(target=drain, args=(proc.stderr, buffers[1]), daemon=True),
    ]
    for thread in threads:
        thread.start()
    cancelled = False
    timed_out = False
    started = time.monotonic()
    while proc.poll() is None:
        if cancel is not None and cancel():
            cancelled = True
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            break
        if timeout is not None and time.monotonic() - started > timeout:
            timed_out = True
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            break
        time.sleep(0.05)
    returncode = proc.wait()
    for thread in threads:
        thread.join(timeout=2)
    if cancelled:
        returncode = -15
    if timed_out:
        returncode = -9
        buffers[1].extend(f"\ndecoder timed out after {timeout:g}s".encode("utf-8"))
    return (
        returncode,
        bytes(buffers[0]).decode("utf-8", "replace"),
        bytes(buffers[1]).decode("utf-8", "replace"),
    )


def _safe_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def probe_media(path: Path | str, ffprobe: str, cancel=None) -> dict[str, Any]:
    returncode, stdout, stderr = _run_capture(
        [
            ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        cancel=cancel,
    )
    if returncode != 0:
        raise DecodeError(f"ffprobe failed: {stderr.strip()[:500]}")
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise DecodeError(f"ffprobe returned invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise DecodeError("ffprobe returned unexpected data")
    return payload


def _progress_values(stdout: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def _decode_errors(stderr: str) -> list[str]:
    return [line.strip() for line in stderr.splitlines() if line.strip()]


def classify_media(
    path: Path | str,
    kind: str,
    ffmpeg: str,
    ffprobe: str,
    *,
    cancel: Callable[[], bool] | None = None,
) -> DecodeResult:
    media_path = Path(path)
    result = DecodeResult(status="failed")
    if kind == "document":
        try:
            head = media_path.read_bytes()[:16]
        except OSError as exc:
            result.detail = f"파일을 읽을 수 없음: {exc}"
            return result
        if head.startswith(b"%PDF-"):
            try:
                with media_path.open("rb") as handle:
                    handle.seek(0, os.SEEK_END)
                    size = handle.tell()
                    handle.seek(max(0, size - 4096))
                    tail = handle.read()
                ok = b"%%EOF" in tail
            except OSError:
                ok = False
            result.status = "healthy" if ok else "partial"
            result.detail = "PDF 구조 확인" if ok else "PDF 끝 표식(%%EOF) 없음"
        elif head.startswith(b"PK\x03\x04"):
            result.status = "healthy"
            result.detail = "ZIP 기반 문서 헤더 확인"
        else:
            result.status = "partial"
            result.detail = "문서 서명만 확인됨"
        return result

    try:
        probe = probe_media(media_path, ffprobe, cancel=cancel)
    except DecodeError as exc:
        result.detail = str(exc)
        return result
    result.probe = probe
    streams = probe.get("streams", [])
    fmt = probe.get("format", {})
    result.duration = _safe_float(fmt.get("duration"))
    stream = None
    if kind == "audio":
        stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
        map_spec = "0:a:0"
    else:
        stream = next((s for s in streams if s.get("codec_type") == "video"), None)
        map_spec = "0:v:0"
    if stream is None:
        result.detail = "해당 종류의 미디어 스트림이 없음"
        return result
    result.codec = stream.get("codec_name")
    width = stream.get("width")
    height = stream.get("height")
    result.width = int(width) if isinstance(width, int) else None
    result.height = int(height) if isinstance(height, int) else None
    if result.duration is None:
        result.duration = _safe_float(stream.get("duration"))

    command = [
        ffmpeg,
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(media_path),
        "-map",
        map_spec,
    ]
    if kind == "image":
        command.extend(["-frames:v", "1", "-f", "null", "-"])
    else:
        command.extend(["-progress", "pipe:1", "-nostats", "-f", "null", "-"])
    returncode, stdout, stderr = _run_capture(command, cancel=cancel)
    errors = _decode_errors(stderr)
    result.error_lines = errors[:12]
    progress = _progress_values(stdout)
    frame_value = progress.get("frame")
    try:
        result.decoded_frames = int(frame_value.split(".")[0]) if frame_value else 0
    except ValueError:
        result.decoded_frames = 0
    out_time_us = progress.get("out_time_us") or progress.get("out_time_ms")
    try:
        decoded_time = int(out_time_us) / 1_000_000 if out_time_us else 0.0
    except ValueError:
        decoded_time = 0.0

    if kind == "image":
        decoded_ok = returncode == 0 and not errors
        result.status = "healthy" if decoded_ok else ("partial" if returncode == 0 else "failed")
        result.decoded_frames = 1 if decoded_ok else result.decoded_frames
    elif returncode != 0:
        result.status = "partial" if (result.decoded_frames > 0 or decoded_time > 0) else "failed"
    elif errors:
        result.status = "partial" if (result.decoded_frames > 0 or decoded_time > 0 or kind == "audio") else "failed"
    elif result.decoded_frames > 0 or decoded_time > 0 or kind == "audio":
        result.status = "healthy"
    else:
        result.status = "failed"
    if result.status == "healthy":
        result.detail = f"{result.codec or 'media'} 전체 디코딩 정상"
    elif result.status == "partial":
        result.detail = f"디코딩 오류 {len(errors)}건, 복구된 프레임 {result.decoded_frames}"
    else:
        result.detail = errors[0][:300] if errors else "미디어를 디코딩하지 못함"
    return result


def extract_thumbnail(
    media_path: Path | str,
    output_path: Path | str,
    kind: str,
    ffmpeg: str,
    *,
    duration: float | None = None,
    cancel: Callable[[], bool] | None = None,
) -> bool:
    if kind not in ("video", "image"):
        return False
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    attempt_times = [0.0]
    if kind == "video" and duration and duration > 2:
        attempt_times = [min(1.0, duration * 0.1), 0.0]
    for seek in attempt_times:
        command = [ffmpeg, "-y", "-nostdin", "-v", "error"]
        if seek > 0:
            command.extend(["-ss", f"{seek:.3f}"])
        command.extend(
            [
                "-i",
                str(media_path),
                "-frames:v",
                "1",
                "-vf",
                "scale=480:-2:force_original_aspect_ratio=decrease",
                "-q:v",
                "4",
                str(output),
            ]
        )
        try:
            returncode, _, _ = _run_capture(command, cancel=cancel)
        except DecodeError:
            return False
        if returncode == 0 and output.exists() and output.stat().st_size > 0:
            return True
    return False


def extract_frame(
    media_path: Path | str,
    output_path: Path | str,
    ffmpeg: str,
    timestamp: float,
    *,
    cancel: Callable[[], bool] | None = None,
) -> bool:
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    command = [
        ffmpeg,
        "-y",
        "-nostdin",
        "-v",
        "error",
        "-ss",
        f"{max(0.0, timestamp):.3f}",
        "-i",
        str(media_path),
        "-frames:v",
        "1",
        "-vf",
        "scale=640:-2:force_original_aspect_ratio=decrease",
        "-q:v",
        "3",
        str(output),
    ]
    try:
        returncode, _, _ = _run_capture(command, cancel=cancel)
    except DecodeError:
        return False
    return returncode == 0 and output.exists() and output.stat().st_size > 0


def make_preview(
    media_path: Path | str,
    output_path: Path | str,
    ffmpeg: str,
    *,
    duration: float | None = None,
    cancel: Callable[[], bool] | None = None,
) -> bool:
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    command = [
        ffmpeg,
        "-y",
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(media_path),
        "-t",
        "12",
        "-map",
        "0:v:0?",
        "-map",
        "0:a:0?",
        "-vf",
        "scale=960:-2:force_original_aspect_ratio=decrease",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "25",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        "-movflags",
        "+faststart",
        str(output),
    ]
    try:
        returncode, _, _ = _run_capture(command, cancel=cancel)
    except DecodeError:
        return False
    return returncode == 0 and output.exists() and output.stat().st_size > 0
