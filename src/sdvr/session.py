from __future__ import annotations

import json
import os
import secrets
import tempfile
from datetime import datetime
from pathlib import Path

from .catalog import Catalog
from .models import utc_now


class SessionError(Exception):
    pass


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as handle:
            temp_name = handle.name
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        temp_name = None
    finally:
        if temp_name:
            try:
                os.unlink(temp_name)
            except OSError:
                pass


class SessionManager:
    def __init__(self, root_base: Path | str) -> None:
        self.base = Path(root_base).expanduser().resolve()
        self.sessions_root = (
            self.base if self.base.name == "SDVideoRescue" else self.base / "SDVideoRescue"
        )

    def new_id(self, device_id: str) -> str:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        return f"{stamp}-{device_id}-{secrets.token_hex(2)}"

    def plan(self, device_id: str, session_id: str | None = None) -> dict:
        identifier = session_id or self.new_id(device_id)
        session_dir = self.sessions_root / identifier
        return {
            "id": identifier,
            "base": str(self.base),
            "session_dir": str(session_dir),
            "image_path": str(session_dir / "image" / "card.img"),
            "db_path": str(session_dir / "catalog.sqlite"),
        }

    def create(
        self,
        *,
        device_id: str,
        source: dict,
        session_id: str | None = None,
    ) -> dict:
        planned = self.plan(device_id, session_id)
        session_dir = Path(planned["session_dir"])
        for name in ("image", "thumbnails", "previews", "report", "tmp", "recovered"):
            (session_dir / name).mkdir(parents=True, exist_ok=True)
        now = utc_now()
        meta = {
            "id": planned["id"],
            "base": planned["base"],
            "session_dir": str(session_dir),
            "image_path": planned["image_path"],
            "db_path": planned["db_path"],
            "created_at": now,
            "updated_at": now,
            "status": "prepared",
            "stage": "prepared",
            "progress": 0.0,
            "message": "복구 준비됨",
            "error": "",
            "source": source,
            "image_meta_path": f"{planned['image_path']}.meta.json",
            "image_sha256": None,
            "analyzed_at": None,
            "report_html": None,
            "report_csv": None,
        }
        Catalog(planned["db_path"])
        self.save(session_dir, meta)
        return meta

    @staticmethod
    def find_session_dir(path: Path | str) -> Path:
        candidate = Path(path).expanduser()
        if candidate.is_file():
            candidate = candidate.parent
        if not candidate.exists():
            raise SessionError(f"세션 폴더가 없습니다: {candidate}")
        if (candidate / "session.json").exists():
            return candidate
        if (candidate / "SDVideoRescue").exists():
            sessions = sorted(
                (item for item in (candidate / "SDVideoRescue").iterdir() if item.is_dir()),
                key=lambda item: item.name,
                reverse=True,
            )
            for item in sessions:
                if (item / "session.json").exists():
                    return item
        raise SessionError("session.json을 찾지 못했습니다.")

    def load(self, session_dir: Path | str) -> dict:
        directory = self.find_session_dir(session_dir)
        try:
            payload = json.loads((directory / "session.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SessionError(f"세션 정보를 읽지 못했습니다: {exc}") from exc
        if not isinstance(payload, dict):
            raise SessionError("세션 정보 형식이 잘못되었습니다.")
        return payload

    def save(self, session_dir: Path | str, meta: dict) -> None:
        directory = Path(session_dir)
        payload = dict(meta)
        payload["updated_at"] = utc_now()
        _atomic_json(directory / "session.json", payload)
        db_path = directory / "catalog.sqlite"
        if db_path.exists():
            try:
                Catalog(db_path).set_meta("session", payload)
            except Exception:
                pass

    def update(self, session_dir: Path | str, **fields) -> dict:
        meta = self.load(session_dir)
        meta.update(fields)
        self.save(session_dir, meta)
        return meta

    def catalog(self, session_dir: Path | str) -> Catalog:
        directory = self.find_session_dir(session_dir)
        return Catalog(directory / "catalog.sqlite")

    def list_in_base(self, base: Path | str | None = None) -> list[dict]:
        root = Path(base).expanduser().resolve() if base else self.sessions_root
        if not root.exists():
            return []
        candidates = [root] if root.name == "SDVideoRescue" else [root / "SDVideoRescue"]
        sessions: list[dict] = []
        for base_dir in candidates:
            if not base_dir.exists():
                continue
            for child in base_dir.iterdir():
                if child.is_dir() and (child / "session.json").exists():
                    try:
                        sessions.append(json.loads((child / "session.json").read_text(encoding="utf-8")))
                    except (OSError, json.JSONDecodeError):
                        continue
        sessions.sort(key=lambda item: item.get("created_at", ""), reverse=True)
        return sessions

    def incomplete_sessions(self, base: Path | str | None = None) -> list[dict]:
        return [
            item
            for item in self.list_in_base(base)
            if item.get("status") != "complete"
        ]
