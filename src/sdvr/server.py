from __future__ import annotations

import json
import mimetypes
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .ai import expand_search_query, helper_path
from .catalog import Catalog
from .decode import make_preview
from .errors import SDVRError
from .jobs import JobError, JobManager, analysis_workspace_bytes
from .mac import MacPlatform
from .models import safe_recovery_name
from .recovery import RecoveryError, check_recovery_destination, recover_items
from .runtime import (
    app_support_dir,
    bundle_root as runtime_bundle_root,
    default_image_root,
    default_recovery_root,
    runtime_tool,
)
from .session import SessionError, SessionManager
from .system import SubprocessRunner

MIME = {
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".json": "application/json; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
}


def web_root() -> Path:
    packaged = Path(__file__).resolve().parent / "web"
    if packaged.is_dir():
        return packaged
    for candidate in (
        runtime_bundle_root() / "web",
        Path(__file__).resolve().parents[2] / "web",
    ):
        if candidate.is_dir():
            return candidate
    return Path(__file__).resolve().parents[2] / "web"


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


def _applescript_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class AppState:
    def __init__(
        self,
        *,
        platform: MacPlatform | None = None,
        jobs: JobManager | None = None,
        settings_path: Path | str | None = None,
    ) -> None:
        self.platform = platform or MacPlatform(SubprocessRunner())
        self.jobs = jobs or JobManager(self.platform)
        self.settings_path = (
            Path(settings_path)
            if settings_path
            else app_support_dir() / "settings.json"
        )
        self.token = secrets.token_urlsafe(24)
        self.lock = threading.RLock()
        self.preview_locks: dict[str, threading.Lock] = {}
        self.settings = {
            "image_root": str(default_image_root()),
            "recovery_root": str(default_recovery_root()),
            "known_roots": [str(default_image_root())],
        }
        self._load_settings()

    def _load_settings(self) -> None:
        try:
            payload = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                for key in ("image_root", "recovery_root"):
                    if isinstance(payload.get(key), str) and payload[key]:
                        self.settings[key] = payload[key]
                roots = payload.get("known_roots")
                if isinstance(roots, list):
                    self.settings["known_roots"] = [
                        str(item) for item in roots if isinstance(item, str)
                    ]
        except (OSError, json.JSONDecodeError):
            pass

    def save_settings(self) -> None:
        try:
            _atomic_write_json(self.settings_path, self.settings)
        except OSError:
            pass

    def remember_root(self, root: str, *, image: bool = False) -> None:
        with self.lock:
            normalized = str(Path(root).expanduser().resolve())
            if image:
                self.settings["image_root"] = normalized
            roots = self.settings.setdefault("known_roots", [])
            if normalized not in roots:
                roots.append(normalized)
            self.save_settings()

    def remember_recovery_root(self, root: str) -> None:
        with self.lock:
            self.settings["recovery_root"] = str(Path(root).expanduser().resolve())
            self.save_settings()

    def device_public(self, info) -> dict:
        payload = info.to_dict()
        payload["eligible"] = info.eligible_for_imaging
        payload["builtin_sd"] = info.is_builtin_sd
        return payload

    def devices(self) -> tuple[list[dict], str | None]:
        try:
            devices = self.platform.list_devices()
            system_disk = self.platform.system_whole_disk()
            eligible = [
                self.device_public(item)
                for item in devices
                if item.eligible_for_imaging and item.device_id != system_disk
            ]
            return eligible, None
        except Exception as exc:
            return [], str(exc)

    def all_sessions(self) -> list[dict]:
        seen: dict[str, dict] = {}
        roots = list(self.settings.get("known_roots", []))
        if self.settings.get("image_root"):
            roots.append(self.settings["image_root"])
        for root in roots:
            try:
                for session in SessionManager(root).list_in_base(root):
                    seen[session.get("session_dir", session.get("id", ""))] = session
            except Exception:
                continue
        sessions = list(seen.values())
        sessions.sort(key=lambda item: item.get("created_at", ""), reverse=True)
        return sessions

    def find_session(self, session_id: str) -> dict:
        if not session_id:
            raise SessionError("session_id가 필요합니다.")
        for session in self.all_sessions():
            if session.get("id") == session_id:
                return session
        with self.jobs.lock:
            for job in self.jobs.jobs.values():
                if job.get("session_id") == session_id and job.get("session_dir"):
                    try:
                        return SessionManager(job["session_dir"]).load(job["session_dir"])
                    except Exception:
                        continue
        raise SessionError("세션을 찾지 못했습니다.")

    def catalog_for(self, meta: dict) -> Catalog:
        return Catalog(meta["db_path"])

    def public_session(self, meta: dict) -> dict:
        payload = dict(meta)
        source = payload.get("source")
        if isinstance(source, dict):
            payload["source"] = {
                key: source.get(key)
                for key in (
                    "device_id",
                    "media_name",
                    "capacity_bytes",
                    "bus_protocol",
                    "internal",
                    "disk_uuid",
                )
            }
        return payload


class AppHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, app: AppState) -> None:
        super().__init__(address, handler)
        self.app = app


class SDVRHandler(BaseHTTPRequestHandler):
    server_version = "SDVideoRescue/1.0"

    @property
    def app(self) -> AppState:
        return self.server.app

    def log_message(self, format: str, *args) -> None:
        return

    def _host_ok(self) -> bool:
        host = self.headers.get("Host", "")
        try:
            hostname = urlparse("//" + host).hostname
        except Exception:
            hostname = None
        return hostname in ("127.0.0.1", "localhost", "::1")

    def _auth_ok(self, query: dict[str, list[str]] | None = None) -> bool:
        supplied = self.headers.get("X-SDVR-Token", "")
        if not supplied and query:
            supplied = (query.get("t") or [""])[0]
        return secrets.compare_digest(supplied, self.app.token)

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, status: int, message: str) -> None:
        self._send_json(status, {"error": message})

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ValueError("Content-Length가 잘못되었습니다.")
        if length < 0 or length > 1024 * 1024:
            raise ValueError("요청 본문이 너무 큽니다.")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"JSON 본문이 잘못되었습니다: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("JSON 객체가 필요합니다.")
        return payload

    def _serve_path(
        self,
        path: Path,
        *,
        download_name: str | None = None,
        content_type: str | None = None,
    ) -> None:
        if not path.is_file():
            self._error(404, "파일을 찾지 못했습니다.")
            return
        size = path.stat().st_size
        ctype = content_type or MIME.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        start = 0
        end = size - 1
        status = 200
        range_header = self.headers.get("Range")
        if range_header and range_header.startswith("bytes="):
            spec = range_header[6:].split(",", 1)[0].strip()
            if "-" in spec:
                left, right = spec.split("-", 1)
                try:
                    if left:
                        start = int(left)
                        end = int(right) if right else size - 1
                    elif right:
                        length = int(right)
                        start = max(0, size - length)
                        end = size - 1
                except ValueError:
                    start, end = 0, size - 1
                start = max(0, min(start, max(0, size - 1)))
                end = max(start, min(end, size - 1))
                if size > 0:
                    status = 206
        length = max(0, end - start + 1) if size else 0
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download_name:
            self.send_header(
                "Content-Disposition",
                f"attachment; filename*=UTF-8''{download_name}",
            )
        self.end_headers()
        if self.command == "HEAD" or length == 0:
            return
        with path.open("rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining > 0:
                chunk = handle.read(min(65536, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break
                remaining -= len(chunk)

    def _static_path(self, relative: str) -> Path | None:
        root = web_root()
        candidate = (root / relative).resolve()
        try:
            candidate.relative_to(root.resolve())
        except ValueError:
            return None
        return candidate if candidate.is_file() else None

    def do_HEAD(self) -> None:
        self._handle_get()

    def do_GET(self) -> None:
        self._handle_get()

    def _handle_get(self) -> None:
        if not self._host_ok():
            self._error(403, "localhost 요청만 허용됩니다.")
            return
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        try:
            if path == "/":
                index = (web_root() / "index.html").read_text(encoding="utf-8")
                body = index.replace("__SDVR_TOKEN__", self.app.token).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
                return
            if path.startswith("/static/"):
                static = self._static_path(path[len("/static/") :])
                if static is None:
                    self._error(404, "정적 파일을 찾지 못했습니다.")
                else:
                    self._serve_path(static)
                return
            if not path.startswith("/api/"):
                self._error(404, "경로를 찾지 못했습니다.")
                return
            if not self._auth_ok(query):
                self._error(403, "세션 토큰이 없거나 올바르지 않습니다.")
                return
            if path == "/api/bootstrap":
                devices, device_error = self.app.devices()
                sessions = self.app.all_sessions()
                incomplete = [item for item in sessions if item.get("status") != "complete"][:12]
                self._send_json(
                    200,
                    {
                        "devices": devices,
                        "device_error": device_error,
                        "settings": {
                            "image_root": self.app.settings.get("image_root"),
                            "recovery_root": self.app.settings.get("recovery_root"),
                        },
                        "defaults": {
                            "image_root": str(default_image_root()),
                            "recovery_root": str(default_recovery_root()),
                        },
                        "incomplete_sessions": [self.app.public_session(item) for item in incomplete],
                        "recent_sessions": [self.app.public_session(item) for item in sessions[:8]],
                        "tools": {
                            "ddrescue": runtime_tool("ddrescue") is not None,
                            "ffmpeg": runtime_tool("ffmpeg") is not None,
                            "ffprobe": runtime_tool("ffprobe") is not None,
                            "vision": helper_path() is not None,
                        },
                    },
                )
                return
            if path == "/api/devices":
                devices, error = self.app.devices()
                self._send_json(200, {"devices": devices, "device_error": error})
                return
            if path == "/api/jobs":
                self._send_json(200, {"jobs": self.app.jobs.list()})
                return
            if path.startswith("/api/jobs/"):
                job_id = path.split("/")[-1]
                job = self.app.jobs.get(job_id)
                if job is None:
                    self._error(404, "작업을 찾지 못했습니다.")
                else:
                    self._send_json(200, job)
                return
            if path == "/api/session":
                session_id = (query.get("session_id") or [""])[0]
                meta = self.app.find_session(session_id)
                catalog = self.app.catalog_for(meta)
                self._send_json(
                    200,
                    {"session": self.app.public_session(meta), "stats": catalog.stats()},
                )
                return
            if path == "/api/items":
                self._handle_items(query)
                return
            if path == "/api/thumb":
                self._handle_thumb(query)
                return
            if path == "/api/preview":
                self._handle_preview(query)
                return
            if path == "/api/report":
                self._handle_report(query)
                return
            self._error(404, "API 경로를 찾지 못했습니다.")
        except SessionError as exc:
            self._error(404, str(exc))
        except (ValueError, JobError, RecoveryError, SDVRError) as exc:
            self._error(400, str(exc))
        except Exception as exc:
            self._error(500, f"서버 오류: {exc}")

    def _handle_items(self, query: dict[str, list[str]]) -> None:
        session_id = (query.get("session_id") or [""])[0]
        meta = self.app.find_session(session_id)
        catalog = self.app.catalog_for(meta)
        include_duplicates = (query.get("duplicates") or ["0"])[0] == "1"
        recent = (query.get("recent") or ["0"])[0] == "1"
        try:
            limit = int((query.get("limit") or ["100000"])[0])
        except ValueError:
            limit = 100000
        limit = max(1, min(limit, 100000))
        items = catalog.list_items(
            kind=(query.get("kind") or [None])[0],
            status=(query.get("status") or [None])[0],
            origin=(query.get("origin") or [None])[0],
            date_from=(query.get("date_from") or [None])[0],
            date_to=(query.get("date_to") or [None])[0],
            include_duplicates=include_duplicates,
            recent=recent,
            limit=limit,
        )
        search = (query.get("q") or [""])[0].strip().lower()
        if search:
            terms = [term.lower() for term in expand_search_query(search)]
            filtered = []
            for item in items:
                haystack = " ".join([item.name, item.path, " ".join(item.tags)]).lower()
                if any(term in haystack for term in terms):
                    filtered.append(item)
            items = filtered
        self._send_json(
            200,
            {
                "items": [item.public_dict() for item in items],
                "stats": catalog.stats(),
                "session": self.app.public_session(meta),
            },
        )

    def _handle_thumb(self, query: dict[str, list[str]]) -> None:
        session_id = (query.get("session_id") or [""])[0]
        item_id = (query.get("item_id") or [""])[0]
        meta = self.app.find_session(session_id)
        item = self.app.catalog_for(meta).get_item(item_id)
        if item is None:
            self._error(404, "항목을 찾지 못했습니다.")
            return
        thumb = Path(meta["session_dir"]) / "thumbnails" / f"{item.id}.jpg"
        if not thumb.is_file():
            self._error(404, "썸네일이 없습니다.")
            return
        self._serve_path(thumb)

    def _handle_preview(self, query: dict[str, list[str]]) -> None:
        session_id = (query.get("session_id") or [""])[0]
        item_id = (query.get("item_id") or [""])[0]
        meta = self.app.find_session(session_id)
        item = self.app.catalog_for(meta).get_item(item_id)
        if item is None:
            self._error(404, "항목을 찾지 못했습니다.")
            return
        session_dir = Path(meta["session_dir"])
        if item.kind == "image":
            thumb = session_dir / "thumbnails" / f"{item.id}.jpg"
            if thumb.is_file():
                self._serve_path(thumb)
                return
        preview_dir = session_dir / "previews"
        preview_dir.mkdir(parents=True, exist_ok=True)
        lock_key = f"{session_id}:{item_id}"
        with self.app.lock:
            lock = self.app.preview_locks.setdefault(lock_key, threading.Lock())
        with lock:
            if item.kind == "video":
                preview = preview_dir / f"{item.id}.mp4"
                if not preview.is_file():
                    ffmpeg = runtime_tool("ffmpeg")
                    if ffmpeg is None or item.recipe is None:
                        self._error(422, "미리보기를 만들 수 없습니다.")
                        return
                    suffix = Path(item.name).suffix or ".mp4"
                    temp = session_dir / "tmp" / f"preview_src_{item.id}{suffix}"
                    try:
                        from .recipes import materialize_recipe

                        materialize_recipe(item.recipe, meta["image_path"], temp)
                        ok = make_preview(
                            temp,
                            preview,
                            ffmpeg,
                            duration=item.duration,
                        )
                    finally:
                        try:
                            temp.unlink()
                        except OSError:
                            pass
                    if not ok or not preview.is_file():
                        self._error(422, "미리보기 변환에 실패했습니다.")
                        return
                self._serve_path(preview)
                return
            if item.kind == "audio":
                suffix = Path(item.name).suffix or ".m4a"
                preview = preview_dir / f"{item.id}{suffix}"
                if not preview.is_file():
                    if item.recipe is None:
                        self._error(422, "미리보기를 만들 수 없습니다.")
                        return
                    from .recipes import materialize_recipe

                    materialize_recipe(item.recipe, meta["image_path"], preview)
                self._serve_path(preview)
                return
        self._error(415, "이 형식은 미리보기를 지원하지 않습니다.")

    def _handle_report(self, query: dict[str, list[str]]) -> None:
        session_id = (query.get("session_id") or [""])[0]
        fmt = (query.get("format") or ["html"])[0]
        meta = self.app.find_session(session_id)
        report_dir = Path(meta["session_dir"]) / "report"
        path = report_dir / ("report.csv" if fmt == "csv" else "report.html")
        if not path.is_file():
            self._error(404, "리포트가 아직 없습니다.")
            return
        self._serve_path(
            path,
            download_name=path.name if fmt == "csv" else None,
            content_type="text/csv; charset=utf-8" if fmt == "csv" else "text/html; charset=utf-8",
        )

    def do_POST(self) -> None:
        if not self._host_ok():
            self._error(403, "localhost 요청만 허용됩니다.")
            return
        if not self._auth_ok():
            self._error(403, "세션 토큰이 없거나 올바르지 않습니다.")
            return
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json()
            if path == "/api/check-destination":
                device_id = str(body.get("device_id", ""))
                root = str(body.get("root_dir", "")).strip()
                if not root:
                    raise JobError("이미지 저장 폴더를 선택하세요.")
                source = self.app.platform.query_device(device_id)
                if not source.eligible_for_imaging:
                    raise JobError("내장 디스크는 선택할 수 없습니다.")
                if self.app.platform.system_whole_disk() == source.device_id:
                    raise JobError("macOS 시스템 디스크는 선택할 수 없습니다.")
                manager = SessionManager(root)
                planned = manager.plan(device_id, "check-destination")
                workspace = analysis_workspace_bytes(source.capacity_bytes)
                required = source.capacity_bytes + workspace
                self.app.platform.check_destination_path(
                    Path(planned["image_path"]),
                    source,
                    required_bytes=required,
                )
                ancestor = Path(planned["image_path"]).parent
                while not ancestor.exists() and ancestor.parent != ancestor:
                    ancestor = ancestor.parent
                free = shutil.disk_usage(ancestor).free
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "required_bytes": required,
                        "image_bytes": source.capacity_bytes,
                        "workspace_bytes": workspace,
                        "free_bytes": free,
                        "session_root": planned["session_dir"],
                    },
                )
                return
            if path == "/api/start":
                device_id = str(body.get("device_id", ""))
                root = str(body.get("root_dir", "")).strip()
                password = str(body.get("password", ""))
                if not root:
                    raise JobError("이미지 저장 폴더를 선택하세요.")
                job = self.app.jobs.start_new(device_id, root, password)
                self.app.remember_root(root, image=True)
                self._send_json(200, job)
                return
            if path == "/api/resume":
                session_id = str(body.get("session_id", ""))
                meta = self.app.find_session(session_id)
                password = body.get("password")
                job = self.app.jobs.resume(
                    meta["session_dir"], str(password) if password is not None else None
                )
                self._send_json(200, job)
                return
            if path.startswith("/api/jobs/") and path.endswith("/cancel"):
                job_id = path.split("/")[-2]
                ok = self.app.jobs.cancel(job_id)
                if not ok:
                    self._error(409, "중단할 수 없는 상태입니다.")
                    return
                self._send_json(200, self.app.jobs.get(job_id))
                return
            if path == "/api/pick-folder":
                purpose = str(body.get("purpose", "image"))
                if purpose not in ("image", "recovery"):
                    raise ValueError("폴더 용도가 잘못되었습니다.")
                path_value = self._pick_folder(purpose)
                if purpose == "image":
                    self.app.remember_root(path_value, image=True)
                else:
                    self.app.remember_recovery_root(path_value)
                self._send_json(200, {"path": path_value})
                return
            if path == "/api/recover":
                session_id = str(body.get("session_id", ""))
                destination = str(body.get("destination", "")).strip()
                item_ids = body.get("item_ids")
                if not isinstance(item_ids, list) or not all(isinstance(x, str) for x in item_ids):
                    raise RecoveryError("복구할 항목 ID 목록이 잘못되었습니다.")
                if not destination:
                    raise RecoveryError("저장 폴더를 선택하세요.")
                meta = self.app.find_session(session_id)
                files = recover_items(self.app.platform, meta, item_ids, destination)
                self.app.remember_recovery_root(destination)
                self._send_json(200, {"files": files, "destination": destination})
                return
            if path == "/api/open-folder":
                target = str(body.get("path", "")).strip()
                if not target:
                    raise ValueError("폴더 경로가 없습니다.")
                folder = Path(target).expanduser()
                if not folder.is_dir():
                    raise ValueError("폴더가 존재하지 않습니다.")
                try:
                    subprocess.Popen(["/usr/bin/open", str(folder)])
                except OSError as exc:
                    raise ValueError(f"Finder를 열지 못했습니다: {exc}") from exc
                self._send_json(200, {"ok": True})
                return
            self._error(404, "API 경로를 찾지 못했습니다.")
        except SessionError as exc:
            self._error(404, str(exc))
        except (ValueError, JobError, RecoveryError, SDVRError) as exc:
            self._error(400, str(exc))
        except Exception as exc:
            self._error(500, f"서버 오류: {exc}")

    def _pick_folder(self, purpose: str) -> str:
        if purpose == "image":
            prompt = "카드 이미지와 분석 결과를 저장할 폴더를 선택하세요"
            default = self.app.settings.get("image_root") or str(default_image_root())
        else:
            prompt = "복구 파일을 저장할 폴더를 선택하세요"
            default = self.app.settings.get("recovery_root") or str(default_recovery_root())
        default_path = Path(default).expanduser()
        while not default_path.exists() and default_path.parent != default_path:
            default_path = default_path.parent
        script = (
            "on run argv\n"
            "  set promptText to item 1 of argv\n"
            "  set defaultPath to item 2 of argv\n"
            "  set chosen to choose folder with prompt promptText default location POSIX file defaultPath\n"
            "  return POSIX path of chosen\n"
            "end run"
        )
        proc = subprocess.run(
            ["/usr/bin/osascript", "-e", script, prompt, str(default_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip()
            if "User canceled" in detail or "-128" in detail:
                raise ValueError("폴더 선택이 취소되었습니다.")
            raise ValueError(f"폴더 선택 창을 열지 못했습니다: {detail[:200]}")
        return proc.stdout.strip().rstrip("/") or "/"


def create_server(app: AppState, port: int = 0) -> AppHTTPServer:
    return AppHTTPServer(("127.0.0.1", port), SDVRHandler, app)


def _watch_parent(server: AppHTTPServer, parent_pid: int) -> None:
    while True:
        if os.getppid() != parent_pid:
            server.shutdown()
            return
        time.sleep(0.5)


def serve(
    app: AppState | None = None,
    *,
    port: int = 0,
    open_browser: bool = True,
    ready_file: Path | str | None = None,
    parent_pid: int | None = None,
) -> None:
    application = app or AppState()
    server = create_server(application, port=port)
    url = f"http://127.0.0.1:{server.server_port}/"
    ready_path = Path(ready_file) if ready_file else None
    if ready_path is not None:
        try:
            _atomic_write_json(
                ready_path,
                {"url": url, "token": application.token, "pid": os.getpid()},
            )
        except OSError as exc:
            print(f"Could not write ready file: {exc}", file=sys.stderr)
    if parent_pid is not None and parent_pid > 0:
        threading.Thread(
            target=_watch_parent,
            args=(server, parent_pid),
            name="sdvr-parent-watch",
            daemon=True,
        ).start()
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        if ready_path is not None:
            try:
                ready_path.unlink()
            except OSError:
                pass
        with application.jobs.lock:
            jobs = list(application.jobs.jobs.values())
        for job in jobs:
            if job.get("status") in ("queued", "running"):
                application.jobs.cancel(job["id"])
        deadline = time.time() + 6
        for job in jobs:
            thread = job.get("_thread")
            if thread is not None and thread.is_alive():
                thread.join(timeout=max(0.0, deadline - time.time()))
        server.server_close()
