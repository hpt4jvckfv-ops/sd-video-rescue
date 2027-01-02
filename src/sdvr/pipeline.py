from __future__ import annotations

import json
import shutil
import traceback
from pathlib import Path
from typing import Callable

from .ai import analyze_frames, helper_path, score_and_tags
from .carving import carve_image
from .catalog import Catalog
from .decode import (
    DecodeError,
    _run_capture,
    classify_media,
    extract_frame,
    extract_thumbnail,
)
from .errors import SDVRError
from .filesystem import detect_volumes, recover_directory_items
from .models import Item, guess_kind, utc_now
from .mp4 import Movie, parse_movie, validate_track
from .reassembly import reconstruct_missing_moov, reassemble_with_sample_tables
from .recipes import RecipeError, RecipeReader, hash_recipe, materialize_recipe
from .report import generate_reports
from .runtime import runtime_tool
from .session import SessionManager


class AnalysisError(SDVRError):
    pass


class WorkspaceError(AnalysisError):
    pass


def _sample_time_seconds(track, sample_index: int) -> float:
    if sample_index <= 0 or not track.stts:
        return 0.0
    remaining = sample_index
    elapsed = 0
    for count, delta in track.stts:
        if count <= 0 or delta <= 0:
            continue
        take = min(count, remaining)
        elapsed += take * delta
        remaining -= take
        if remaining <= 0:
            break
    timescale = track.timescale or 0
    return elapsed / timescale if timescale > 0 else 0.0


class AnalysisPipeline:
    def __init__(
        self,
        session_dir: Path | str,
        *,
        progress: Callable[[float, str, str], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> None:
        session_dir = Path(session_dir).resolve()
        self.manager = SessionManager(session_dir.parent.parent)
        self.session_dir = session_dir
        self.meta = self.manager.load(self.session_dir)
        self.image_path = Path(self.meta["image_path"])
        self.catalog = Catalog(self.meta["db_path"])
        self.tmp_dir = self.session_dir / "tmp"
        self.thumbnails_dir = self.session_dir / "thumbnails"
        self.progress_cb = progress
        self.cancel = cancel or (lambda: False)
        self.ffmpeg = runtime_tool("ffmpeg")
        self.ffprobe = runtime_tool("ffprobe")
        self._ai_available = helper_path() is not None
        self._probe_serial = 0

    def _progress(self, fraction: float, stage: str, message: str) -> None:
        fraction = max(0.0, min(1.0, fraction))
        if self.progress_cb is not None:
            self.progress_cb(fraction, stage, message)
        self.meta["progress"] = fraction
        self.meta["stage"] = stage
        self.meta["message"] = message

    def _save(self) -> None:
        self.manager.save(self.session_dir, self.meta)

    def _checkpoint(self, stage: str, **extra) -> None:
        payload = {"stage": stage, **extra}
        self.catalog.set_meta("analysis_checkpoint", payload)

    def run(self) -> dict:
        if self.ffmpeg is None or self.ffprobe is None:
            raise AnalysisError(
                "ffmpeg/ffprobe를 찾지 못했습니다. 앱 번들 또는 설치 경로를 확인하세요."
            )
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.thumbnails_dir.mkdir(parents=True, exist_ok=True)
        self.meta["status"] = "analyzing"
        self.meta["error"] = ""
        self.meta["message"] = "이미지 분석 준비"
        self._save()
        checkpoint = self.catalog.get_meta("analysis_checkpoint", {}) or {}
        stage = checkpoint.get("stage", "directory")
        try:
            volumes = detect_volumes(self.image_path)
            if stage == "directory":
                self._directory_stage(volumes)
                stage = "carving"
                checkpoint = {"stage": "carving", "offset": 0}
                self._checkpoint("carving", offset=0)
            if stage == "carving":
                start_offset = int(checkpoint.get("offset", 0) or 0)
                self._carving_stage(volumes, start_offset)
                stage = "reassembly"
                self._checkpoint("reassembly")
            if stage == "reassembly":
                self._reassembly_stage()
                stage = "decode"
                self._checkpoint("decode")
            if stage == "decode":
                self._decode_stage()
                stage = "report"
            self._deduplicate()
            self._progress(0.97, "report", "포렌식 리포트 생성")
            catalog = self.catalog
            image_meta = self._image_meta()
            self.meta.update(
                {
                    "status": "complete",
                    "stage": "complete",
                    "progress": 1.0,
                    "message": "복구 가능한 항목 분석 완료",
                    "analyzed_at": utc_now(),
                    "image_sha256": image_meta.get("sha256"),
                    "error": "",
                }
            )
            catalog.set_meta("session", self.meta)
            html_path, csv_path = generate_reports(self.session_dir, catalog)
            self.meta["report_html"] = str(html_path)
            self.meta["report_csv"] = str(csv_path)
            self._save()
            return self.meta
        except RecipeError as exc:
            if self.cancel():
                self._mark_paused()
            else:
                self._mark_error(exc)
            raise
        except Exception as exc:
            if self.cancel():
                self._mark_paused()
            else:
                self._mark_error(exc)
            raise

    def _mark_paused(self) -> None:
        self.meta["status"] = "paused"
        self.meta["message"] = "사용자가 중단함 · 같은 세션으로 이어하기 가능"
        self.meta["error"] = ""
        self._save()

    def _mark_error(self, exc: Exception) -> None:
        self.meta["status"] = "error"
        self.meta["message"] = "분석 오류"
        self.meta["error"] = str(exc)[:1000]
        self._save()

    def _image_meta(self) -> dict:
        path = Path(self.meta.get("image_meta_path", f"{self.image_path}.meta.json"))
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def _directory_stage(self, volumes) -> None:
        self._progress(0.02, "directory", "FAT32/exFAT 디렉터리 분석")
        items = recover_directory_items(
            self.image_path,
            volumes=volumes,
            cancel=self.cancel,
            progress=lambda fraction, message: self._progress(
                0.02 + 0.12 * fraction, "directory", message
            ),
        )
        self.catalog.upsert_items(items)
        self._checkpoint("carving", offset=0)

    def _trusted_skip_ranges(self) -> list[tuple[int, int]]:
        ranges: list[tuple[int, int]] = []
        for item in self.catalog.list_items(include_duplicates=True, limit=100000):
            evidence = item.evidence
            chain = evidence.get("recovery_chain")
            trusted = chain == "fat" or chain == "contiguous"
            if not item.recipe:
                continue
            if item.origin in ("existing", "directory") and trusted:
                for seg in item.recipe.get("segments", []):
                    if seg.get("kind") == "image":
                        start = int(seg["offset"])
                        ranges.append((start, start + int(seg["length"])))
        return ranges

    def _carving_stage(self, volumes, start_offset: int) -> None:
        image_size = self.image_path.stat().st_size
        if start_offset >= image_size:
            self._progress(0.55, "carving", "카빙 완료 지점에서 재개")
            return
        self._progress(
            0.14 + 0.40 * (start_offset / max(1, image_size)),
            "carving",
            "미할당 영역 카빙",
        )
        skip_ranges = self._trusted_skip_ranges()

        def on_item(item: Item) -> None:
            self.catalog.upsert_item(item)

        def on_checkpoint(offset: int) -> None:
            self._checkpoint("carving", offset=offset)

        def progress(fraction: float, message: str) -> None:
            absolute = start_offset + fraction * max(0, image_size - start_offset)
            self._progress(0.14 + 0.40 * (absolute / max(1, image_size)), "carving", message)

        carve_image(
            self.image_path,
            skip_ranges=skip_ranges,
            volumes=volumes,
            progress=progress,
            cancel=self.cancel,
            on_item=on_item,
            on_checkpoint=on_checkpoint,
            start_offset=start_offset,
        )
        self._checkpoint("carving", offset=image_size)
        self._progress(0.55, "carving", "카빙 완료")

    def _reassembly_stage(self) -> None:
        videos = [item for item in self.catalog.list_items(kind="video", include_duplicates=True, limit=100000) if item.recipe]
        total = max(1, len(videos))
        best_reference: Movie | None = None
        best_score = -1
        no_moov: list[Item] = []
        for index, item in enumerate(videos):
            if self.cancel():
                raise AnalysisError("cancelled")
            self._progress(
                0.55 + 0.10 * (index / total),
                "reassembly",
                f"조각 검증 {index + 1}/{total} · {item.name}",
            )
            evidence = dict(item.evidence)
            try:
                with RecipeReader(item.recipe, self.image_path) as reader:
                    movie = parse_movie(reader)
                    if movie is None:
                        no_moov.append(item)
                        evidence["moov_present"] = False
                        item.evidence = evidence
                        self.catalog.update_fields(item.id, evidence=evidence)
                        continue
                    track = movie.video
                    if track is None:
                        evidence["moov_present"] = True
                        evidence["video_track"] = False
                        self.catalog.update_fields(item.id, evidence=evidence)
                        continue
                    evidence["moov_present"] = True
                    evidence["video_track"] = True
                    evidence["codec"] = track.codec
                    evidence["width"] = track.width
                    evidence["height"] = track.height
                    if track.family is None:
                        evidence["sample_tables_valid"] = False
                        self.catalog.update_fields(
                            item.id,
                            evidence=evidence,
                            codec=track.codec,
                            width=track.width or None,
                            height=track.height or None,
                        )
                        continue
                    validation = validate_track(reader, track)
                    if validation.valid:
                        evidence["sample_tables_valid"] = True
                        evidence["validated_samples"] = validation.checked_samples
                        score = (track.width or 0) * (track.height or 0) + track.sample_count
                        if track.family in ("h264", "hevc") and score > best_score:
                            best_reference = movie
                            best_score = score
                        self.catalog.update_fields(
                            item.id,
                            evidence=evidence,
                            codec=track.codec,
                            width=track.width or None,
                            height=track.height or None,
                        )
                        continue
                    evidence["sample_tables_valid"] = False
                    evidence["sample_table_error"] = validation.error
                    evidence["first_bad_sample"] = validation.first_bad_sample
            except (RecipeError, SDVRError, OSError) as exc:
                evidence["mp4_parse_error"] = str(exc)[:300]
                self.catalog.update_fields(item.id, evidence=evidence)
                continue

            cluster_size = evidence.get("cluster_size")
            cluster_base = evidence.get("cluster_base")
            file_size = item.size
            try:
                result = reassemble_with_sample_tables(
                    self.image_path,
                    movie,
                    item.recipe,
                    file_size,
                    cluster_size=cluster_size,
                    cluster_base=cluster_base,
                    cancel=self.cancel,
                    verify=lambda candidate, info, _track=track, _item=item.id: self._reassembly_decode_clean(
                        candidate, info, _track, _item
                    ),
                )
            except Exception as exc:
                evidence["reassembly_error"] = str(exc)[:300]
                self.catalog.update_fields(item.id, evidence=evidence)
                continue
            if result is not None:
                evidence.update(
                    {
                        "reassembly_method": result.method,
                        "reassembly_details": result.details,
                        "sample_tables_valid": True,
                        "recovery_chain": "reassembled",
                    }
                )
                track = movie.video
                self.catalog.update_fields(
                    item.id,
                    origin="reassembled",
                    recipe=result.recipe,
                    evidence=evidence,
                    codec=track.codec if track else item.codec,
                    width=(track.width or None) if track else item.width,
                    height=(track.height or None) if track else item.height,
                )
            else:
                evidence["reassembly_attempted"] = True
                self.catalog.update_fields(item.id, evidence=evidence)

        if no_moov:
            self._progress(0.65, "reassembly", "moov 없는 영상 참조 복원")
        if best_reference is not None:
            for item in no_moov:
                if self.cancel():
                    raise AnalysisError("cancelled")
                try:
                    result = reconstruct_missing_moov(
                        self.image_path,
                        item.recipe,
                        best_reference,
                        cancel=self.cancel,
                    )
                except Exception as exc:
                    evidence = dict(item.evidence)
                    evidence["untrunc_error"] = str(exc)[:300]
                    self.catalog.update_fields(item.id, evidence=evidence)
                    continue
                if result is not None:
                    evidence = dict(item.evidence)
                    evidence.update(
                        {
                            "moov_present": True,
                            "sample_tables_valid": True,
                            "reassembly_method": result.method,
                            "reassembly_details": result.details,
                            "recovery_chain": "reference_moov",
                        }
                    )
                    track = best_reference.video
                    self.catalog.update_fields(
                        item.id,
                        origin="reassembled",
                        recipe=result.recipe,
                        evidence=evidence,
                        codec=track.codec if track else item.codec,
                        width=(track.width or None) if track else item.width,
                        height=(track.height or None) if track else item.height,
                    )
                else:
                    evidence = dict(item.evidence)
                    evidence["untrunc_failed"] = True
                    self.catalog.update_fields(item.id, evidence=evidence)
        self._progress(0.66, "reassembly", "조각 재조립 완료")

    def _reassembly_decode_clean(self, recipe: dict, info: dict, track, item_id: str) -> bool:
        """Decode a window around each repaired break and reject byte-corrupt repairs."""
        if self.ffmpeg is None:
            return True
        self._probe_serial += 1
        probe_path = self.tmp_dir / f"reassembly_{item_id}_{self._probe_serial}.mp4"
        try:
            materialize_recipe(recipe, self.image_path, probe_path, cancel=self.cancel)
            windows: list[float] = []
            breaks = info.get("breaks") or []
            for entry in breaks[-4:]:
                try:
                    index = max(0, int(entry.get("sample_index", 0)))
                except (TypeError, ValueError):
                    index = 0
                start = max(0.0, _sample_time_seconds(track, index) - 0.5)
                if not any(abs(start - existing) < 0.25 for existing in windows):
                    windows.append(start)
            if not windows:
                windows.append(0.0)
            for start in windows:
                command = [
                    self.ffmpeg,
                    "-nostdin",
                    "-v",
                    "error",
                    "-ss",
                    f"{start:.3f}",
                    "-i",
                    str(probe_path),
                    "-map",
                    "0:v:0",
                    "-t",
                    "4",
                    "-f",
                    "null",
                    "-",
                ]
                returncode, _stdout, stderr = _run_capture(
                    command, cancel=self.cancel, timeout=60.0
                )
                if returncode != 0 or stderr.strip():
                    return False
            return True
        except Exception:
            return True
        finally:
            try:
                probe_path.unlink()
            except OSError:
                pass

    def _decode_stage(self) -> None:
        pending = self.catalog.pending_items()
        total = max(1, len(pending))
        for index, item in enumerate(pending):
            if self.cancel():
                raise AnalysisError("cancelled")
            stage_fraction = 0.66 + 0.28 * (index / total)
            self._progress(
                stage_fraction,
                "decode",
                f"디코딩·분류 {index + 1}/{total} · {item.name}",
            )
            self._classify_item(item, index, total)

    def _classify_item(self, item: Item, index: int, total: int) -> None:
        suffix = Path(item.name).suffix
        if not suffix:
            suffix = {
                "video": ".mp4",
                "image": ".jpg",
                "audio": ".m4a",
                "document": ".bin",
            }.get(item.kind, ".bin")
        temp_path = self.tmp_dir / f"media_{item.id}{suffix}"
        frames: list[Path] = []
        try:
            if item.recipe is None:
                raise RecipeError("복구 레시피가 없습니다.")
            free = shutil.disk_usage(self.tmp_dir).free
            if free < item.size + 32 * 1024 * 1024:
                raise WorkspaceError(
                    "임시 작업 공간이 부족해 분석을 계속할 수 없습니다. "
                    "저장 디스크의 공간을 확보한 뒤 이어하기를 누르세요."
                )
            materialize_recipe(item.recipe, self.image_path, temp_path, cancel=self.cancel)
            sha256 = item.sha256
            if not sha256:
                sha256, _ = hash_recipe(item.recipe, self.image_path, cancel=self.cancel)
            result = classify_media(
                temp_path,
                item.kind,
                self.ffmpeg,
                self.ffprobe,
                cancel=self.cancel,
            )
            if self.cancel():
                raise AnalysisError("cancelled")
            evidence = dict(item.evidence)
            evidence["decode"] = {
                "frames": result.decoded_frames,
                "errors": result.error_lines,
            }
            evidence["ai_available"] = self._ai_available
            proxy = item.proxy
            if (
                item.kind == "video"
                and result.width
                and result.height
                and result.width <= 720
                and result.height <= 576
                and not item.proxy
            ):
                proxy = True
                evidence["proxy_inferred"] = True
            thumbnail_rel = None
            if item.kind in ("video", "image"):
                thumb_path = self.thumbnails_dir / f"{item.id}.jpg"
                if extract_thumbnail(
                    temp_path,
                    thumb_path,
                    item.kind,
                    self.ffmpeg,
                    duration=result.duration,
                    cancel=self.cancel,
                ):
                    thumbnail_rel = f"thumbnails/{item.id}.jpg"
                    evidence["thumbnail"] = thumbnail_rel
            ai_payload = None
            if self._ai_available and item.kind in ("video", "image"):
                frame_paths: list[Path] = []
                if item.kind == "image":
                    frame_paths = [temp_path]
                elif result.duration and result.duration > 0:
                    fractions = [0.1, 0.5, 0.9] if result.duration > 2 else [0.0]
                    for frame_index, fraction in enumerate(fractions):
                        frame_path = self.tmp_dir / f"frame_{item.id}_{frame_index}.jpg"
                        if extract_frame(
                            temp_path,
                            frame_path,
                            self.ffmpeg,
                            result.duration * fraction,
                            cancel=self.cancel,
                        ):
                            frames.append(frame_path)
                            frame_paths.append(frame_path)
                if frame_paths:
                    ai_payload = analyze_frames(frame_paths)
            score, tags = score_and_tags(
                decode_status=result.status,
                payload=ai_payload,
                is_proxy=item.proxy,
                proxy_inferred=bool(evidence.get("proxy_inferred")),
            )
            evidence["broken_score"] = score
            evidence["tags"] = tags
            if ai_payload:
                evidence["ai_frames"] = len(ai_payload.get("frames", []))
            self.catalog.update_fields(
                item.id,
                status=result.status,
                status_detail=result.detail,
                duration=result.duration,
                width=result.width,
                height=result.height,
                codec=result.codec,
                sha256=sha256,
                proxy=proxy,
                broken_score=score,
                tags=tags,
                evidence=evidence,
            )
        except WorkspaceError:
            raise
        except Exception as exc:
            if self.cancel():
                raise
            status_detail = f"분석 오류: {str(exc)[:300]}"
            evidence = dict(item.evidence)
            evidence["analysis_error"] = str(exc)[:500]
            self.catalog.update_fields(
                item.id,
                status="failed",
                status_detail=status_detail,
                evidence=evidence,
            )
        finally:
            for frame_path in frames:
                try:
                    frame_path.unlink()
                except OSError:
                    pass
            try:
                temp_path.unlink()
            except OSError:
                pass
        self._progress(
            0.66 + 0.28 * ((index + 1) / max(1, total)),
            "decode",
            f"분류 완료 {index + 1}/{total}",
        )

    def _deduplicate(self) -> None:
        self._progress(0.95, "dedupe", "중복 항목 정리")
        items = self.catalog.list_items(include_duplicates=True, limit=100000)
        groups: dict[tuple[str, int], list[Item]] = {}
        for item in items:
            if not item.sha256 or item.size <= 0:
                continue
            groups.setdefault((item.sha256, item.size), []).append(item)
        status_rank = {"healthy": 0, "partial": 1, "failed": 2, "pending": 3}
        origin_rank = {"existing": 0, "directory": 1, "reassembled": 2, "carved": 3}
        for group in groups.values():
            if len(group) < 2:
                if group and group[0].duplicate_of:
                    self.catalog.update_fields(group[0].id, duplicate_of=None)
                continue
            ordered = sorted(
                group,
                key=lambda item: (
                    status_rank.get(item.status, 9),
                    origin_rank.get(item.origin, 9),
                    item.name,
                ),
            )
            canonical = ordered[0]
            if canonical.duplicate_of:
                self.catalog.update_fields(canonical.id, duplicate_of=None)
            for duplicate in ordered[1:]:
                if duplicate.duplicate_of != canonical.id:
                    self.catalog.update_fields(duplicate.id, duplicate_of=canonical.id)
