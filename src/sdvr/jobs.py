from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

from .imaging import ImagingService, parse_mapfile
from .mac import MacPlatform
from .models import utc_now
from .pipeline import AnalysisPipeline
from .session import SessionManager
from .system import PrivilegedRunner, SubprocessRunner


class JobError(Exception):
    pass


def analysis_workspace_bytes(capacity_bytes: int) -> int:
    """Temporary space reserved for one-at-a-time decode/preview materialization."""
    capacity = max(0, int(capacity_bytes))
    return min(8 * 1024**3, max(1024**3, int(capacity * 0.05)))


class JobManager:
    def __init__(
        self,
        platform: MacPlatform | None = None,
        runner: SubprocessRunner | None = None,
    ) -> None:
        self.platform = platform or MacPlatform(SubprocessRunner())
        self.runner = runner or SubprocessRunner()
        self.jobs: dict[str, dict] = {}
        self.lock = threading.RLock()

    def _new_job(self, kind: str, session_dir: str | None, session_id: str | None) -> dict:
        job_id = uuid.uuid4().hex[:12]
        job = {
            "id": job_id,
            "kind": kind,
            "session_dir": session_dir,
            "session_id": session_id,
            "status": "queued",
            "stage": "queued",
            "progress": 0.0,
            "message": "대기 중",
            "error": "",
            "created_at": utc_now(),
            "updated_at": utc_now(),
            "cancel_requested": False,
        }
        with self.lock:
            self.jobs[job_id] = job
            job["_cancel"] = threading.Event()
        return job

    def public(self, job: dict) -> dict:
        return {key: value for key, value in job.items() if not key.startswith("_")}

    def get(self, job_id: str) -> dict | None:
        with self.lock:
            job = self.jobs.get(job_id)
            return self.public(job) if job else None

    def list(self) -> list[dict]:
        with self.lock:
            return [self.public(job) for job in self.jobs.values()]

    def _update(self, job: dict, **fields) -> None:
        with self.lock:
            job.update(fields)
            job["updated_at"] = utc_now()

    def _progress(self, job: dict, fraction: float, stage: str, message: str) -> None:
        with self.lock:
            fraction = max(0.0, min(1.0, fraction))
            if fraction >= float(job.get("progress", 0.0)) - 0.0001:
                job["progress"] = fraction
            job["stage"] = stage
            job["message"] = message
            job["updated_at"] = utc_now()

    @staticmethod
    def _friendly_error(message: str) -> str:
        lower = message.lower()
        if (
            "sorry, try again" in lower
            or "incorrect password" in lower
            or "no password was provided" in lower
            or "a terminal is required" in lower
        ):
            return "암호가 올바르지 않거나 관리자 권한이 없습니다."
        if "is mounted" in lower:
            return "카드를 언마운트하지 못했습니다. 다른 앱에서 카드를 사용 중인지 확인하세요."
        return message[:1000]

    def start_new(self, device_id: str, root_base: str, password: str) -> dict:
        if not password or "\n" in password or "\r" in password:
            raise JobError("암호를 입력하세요.")
        source = self.platform.query_device(device_id)
        if not source.eligible_for_imaging:
            raise JobError("내장 디스크는 선택할 수 없습니다.")
        if self.platform.system_whole_disk() == source.device_id:
            raise JobError("macOS 시스템 디스크는 선택할 수 없습니다.")
        manager = SessionManager(root_base)
        session_id = manager.new_id(source.device_id)
        planned = manager.plan(source.device_id, session_id)
        required = source.capacity_bytes + analysis_workspace_bytes(source.capacity_bytes)
        self.platform.check_destination_path(
            Path(planned["image_path"]), source, required_bytes=required
        )
        job = self._new_job("new", planned["session_dir"], session_id)
        thread = threading.Thread(
            target=self._run_new,
            args=(job, source.to_dict(), planned, password),
            daemon=True,
        )
        with self.lock:
            job["_thread"] = thread
        thread.start()
        return self.public(job)

    def resume(self, session_dir: str, password: str | None = None) -> dict:
        session_path = Path(session_dir)
        manager = SessionManager(session_path.parent.parent)
        meta = manager.load(session_path)
        if meta.get("status") == "complete":
            raise JobError("이미 완료된 세션입니다.")
        image_meta_path = Path(meta.get("image_meta_path", f"{meta['image_path']}.meta.json"))
        image_coverage_complete = False
        if image_meta_path.exists() and Path(meta["image_path"]).exists():
            try:
                image_meta = json.loads(image_meta_path.read_text(encoding="utf-8"))
                image_coverage_complete = bool((image_meta.get("map") or {}).get("coverage_complete"))
            except (OSError, json.JSONDecodeError):
                image_coverage_complete = False
        if image_coverage_complete:
            job = self._new_job("resume", str(Path(meta["session_dir"])), meta.get("id"))
            thread = threading.Thread(target=self._run_analysis_only, args=(job,), daemon=True)
            with self.lock:
                job["_thread"] = thread
            thread.start()
            return self.public(job)

        if not password:
            raise JobError("이미지 생성을 이어하려면 관리자 암호가 필요합니다.")
        if "\n" in password or "\r" in password:
            raise JobError("암호에 줄바꿈을 넣을 수 없습니다.")
        device = self._find_session_card(meta)
        if device is None:
            raise JobError("이 세션의 카드를 찾지 못했습니다. 같은 카드를 다시 연결하세요.")
        image_path = Path(meta["image_path"])
        existing_image = image_path.stat().st_size if image_path.exists() else 0
        remaining = max(0, device.capacity_bytes - existing_image)
        self.platform.check_destination_path(
            image_path,
            device,
            required_bytes=remaining + analysis_workspace_bytes(device.capacity_bytes),
        )
        job = self._new_job("resume", str(Path(meta["session_dir"])), meta.get("id"))
        thread = threading.Thread(
            target=self._run_resume,
            args=(job, meta, device.device_id, password),
            daemon=True,
        )
        with self.lock:
            job["_thread"] = thread
        thread.start()
        return self.public(job)

    def cancel(self, job_id: str) -> bool:
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return False
            if job["status"] in ("complete", "error", "paused"):
                return False
            job["cancel_requested"] = True
            job["status"] = "cancelling"
            job["message"] = "중단 요청 접수 · 현재 작업을 정리하는 중"
            job["updated_at"] = utc_now()
            job["_cancel"].set()
            return True

    def _find_session_card(self, meta: dict):
        source = meta.get("source") or {}
        target_capacity = source.get("capacity_bytes")
        target_media = source.get("media_name")
        target_uuid = source.get("disk_uuid")
        target_id = source.get("device_id")
        candidates = []
        for device in self.platform.list_devices():
            if not device.eligible_for_imaging:
                continue
            if self.platform.system_whole_disk() == device.device_id:
                continue
            if device.capacity_bytes != target_capacity:
                continue
            if target_media and device.media_name != target_media:
                continue
            if target_uuid is not None and device.disk_uuid != target_uuid:
                continue
            candidates.append(device)
        if not candidates:
            return None
        exact = [device for device in candidates if device.device_id == target_id]
        return exact[0] if exact else candidates[0]

    def _run_new(self, job: dict, source: dict, planned: dict, password: str) -> None:
        self._update(job, status="running", stage="prepare", message="카드 안전 확인")
        try:
            self.platform.unmount_card(source["device_id"])
            manager = SessionManager(planned["base"])
            meta = manager.create(
                device_id=source["device_id"],
                source=source,
                session_id=planned["id"],
            )
            self._update(job, session_dir=meta["session_dir"])
            self._image_then_analyze(job, meta, source["device_id"], password, fresh=True)
        except KeyboardInterrupt:
            self._finish_paused(job, "사용자가 중단했습니다. 같은 세션에서 이어할 수 있습니다.")
        except Exception as exc:
            self._finish_error(job, exc)

    def _run_resume(self, job: dict, meta: dict, device_id: str, password: str) -> None:
        self._update(job, status="running", stage="prepare", message="카드 안전 확인")
        try:
            self.platform.unmount_card(device_id)
            self._image_then_analyze(job, meta, device_id, password, fresh=False)
        except KeyboardInterrupt:
            self._finish_paused(job, "사용자가 중단했습니다. 같은 세션에서 이어할 수 있습니다.")
        except Exception as exc:
            self._finish_error(job, exc)

    def _run_analysis_only(self, job: dict) -> None:
        self._update(job, status="running", stage="prepare", message="분석 재개")
        try:
            self._analyze(job, job["session_dir"], offset=0.0, scale=1.0)
        except KeyboardInterrupt:
            self._finish_paused(job, "분석을 중단했습니다. 같은 세션에서 이어할 수 있습니다.")
        except Exception as exc:
            self._finish_error(job, exc)

    def _image_then_analyze(
        self,
        job: dict,
        meta: dict,
        device_id: str,
        password: str,
        *,
        fresh: bool,
    ) -> None:
        runner = PrivilegedRunner(self.runner, password)
        service = ImagingService(self.platform, runner)
        self._progress(job, 0.01, "imaging", "이미지 생성 준비")
        plan = service.prepare(device_id, meta["image_path"])
        session_dir = meta["session_dir"]
        manager = SessionManager(Path(session_dir).parent.parent)
        meta["status"] = "imaging"
        meta["source"] = plan.source.to_dict()
        meta["image_path"] = str(plan.paths.image)
        meta["image_meta_path"] = str(plan.paths.meta)
        manager.save(session_dir, meta)

        map_path = plan.paths.map
        stop_monitor = threading.Event()
        capacity = max(1, plan.source.capacity_bytes)

        def monitor() -> None:
            while not stop_monitor.wait(1.5):
                if not map_path.exists():
                    continue
                try:
                    stats = parse_mapfile(map_path, expected_bytes=plan.source.capacity_bytes)
                except Exception:
                    continue
                covered = stats.finished_bytes + stats.bad_bytes
                fraction = min(1.0, covered / capacity)
                self._progress(
                    job,
                    0.02 + 0.46 * fraction,
                    "imaging",
                    f"카드 이미지 생성 {fraction * 100:.1f}% · {plan.source.device_id}",
                )

        monitor_thread = threading.Thread(target=monitor, daemon=True)
        monitor_thread.start()
        try:
            result = service.execute(
                plan,
                hash_progress=lambda done, total: self._progress(
                    job,
                    0.48 + 0.07 * (done / total if total else 1.0),
                    "hash",
                    "이미지 SHA-256 계산",
                ),
                cancel=job["_cancel"].is_set,
            )
        finally:
            stop_monitor.set()
            monitor_thread.join(timeout=3)

        image_meta = {}
        try:
            image_meta = json.loads(Path(meta["image_meta_path"]).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
        meta.update(
            {
                "image_sha256": result.sha256,
                "image_status": result.status,
                "image_coverage_complete": result.coverage_complete,
                "image_all_bytes_recovered": result.all_bytes_recovered,
                "image_size_bytes": result.image_size_bytes,
                "image_map": image_meta.get("map", {}),
                "status": "analyzing",
                "error": "",
            }
        )
        manager.save(session_dir, meta)
        if not result.coverage_complete or result.image_size_bytes != plan.source.capacity_bytes:
            meta["status"] = "paused"
            meta["message"] = "이미지 생성이 완료되지 않았습니다. 같은 세션으로 이어하기 가능"
            manager.save(session_dir, meta)
            self._update(
                job,
                status="paused",
                stage="imaging",
                message=meta["message"],
                error="이미지 생성이 완료되지 않았습니다.",
            )
            return
        if not result.all_bytes_recovered:
            meta["image_warning"] = "나쁜 섹터가 있어 이미지가 바이트 단위 완전 복사본은 아닙니다."
            manager.save(session_dir, meta)
        self._analyze(job, session_dir, offset=0.55, scale=0.45)

    def _analyze(self, job: dict, session_dir: str, *, offset: float, scale: float) -> None:
        self._progress(job, offset, "analyze", "이미지 분석 시작")

        def progress(fraction: float, stage: str, message: str) -> None:
            self._progress(job, offset + scale * fraction, stage, message)

        pipeline = AnalysisPipeline(
            session_dir,
            progress=progress,
            cancel=job["_cancel"].is_set,
        )
        meta = pipeline.run()
        self._update(
            job,
            status="complete",
            stage="complete",
            progress=1.0,
            message="복구 가능한 항목을 찾았습니다.",
            session_dir=meta["session_dir"],
            error="",
        )

    def _finish_paused(self, job: dict, message: str) -> None:
        session_dir = job.get("session_dir")
        if session_dir and (Path(session_dir) / "session.json").exists():
            try:
                manager = SessionManager(Path(session_dir).parent.parent)
                manager.update(session_dir, status="paused", message=message, error="")
            except Exception:
                pass
        self._update(
            job,
            status="paused",
            stage="paused",
            message=message,
            error="",
        )

    def _finish_error(self, job: dict, exc: Exception) -> None:
        if job.get("_cancel") is not None and job["_cancel"].is_set():
            self._finish_paused(job, "사용자가 중단했습니다. 같은 세션에서 이어할 수 있습니다.")
            return
        message = self._friendly_error(str(exc) or exc.__class__.__name__)
        session_dir = job.get("session_dir")
        if session_dir and (Path(session_dir) / "session.json").exists():
            try:
                manager = SessionManager(Path(session_dir).parent.parent)
                manager.update(
                    session_dir,
                    status="error",
                    message="오류로 중단됨 · 이어하기 가능",
                    error=message,
                )
            except Exception:
                pass
        self._update(
            job,
            status="error",
            stage="error",
            message=message,
            error=message,
        )
