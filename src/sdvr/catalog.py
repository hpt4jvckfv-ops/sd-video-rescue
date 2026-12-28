from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .models import Item

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    origin TEXT NOT NULL,
    path TEXT NOT NULL,
    size INTEGER NOT NULL,
    status TEXT NOT NULL,
    status_detail TEXT NOT NULL DEFAULT '',
    mtime TEXT,
    duration REAL,
    width INTEGER,
    height INTEGER,
    codec TEXT,
    sha256 TEXT,
    source_offset INTEGER,
    source_length INTEGER,
    recipe_json TEXT,
    tags_json TEXT NOT NULL DEFAULT '[]',
    broken_score REAL,
    duplicate_of TEXT,
    proxy INTEGER NOT NULL DEFAULT 0,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_items_kind ON items(kind);
CREATE INDEX IF NOT EXISTS idx_items_status ON items(status);
CREATE INDEX IF NOT EXISTS idx_items_origin ON items(origin);
CREATE INDEX IF NOT EXISTS idx_items_sha ON items(sha256);
"""

ITEM_COLUMNS = (
    "id",
    "name",
    "kind",
    "origin",
    "path",
    "size",
    "status",
    "status_detail",
    "mtime",
    "duration",
    "width",
    "height",
    "codec",
    "sha256",
    "source_offset",
    "source_length",
    "recipe_json",
    "tags_json",
    "broken_score",
    "duplicate_of",
    "proxy",
    "evidence_json",
    "created_at",
)


class Catalog:
    def __init__(self, db_path: Path | str) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA busy_timeout=30000")
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.executescript(SCHEMA)

    def get_meta(self, key: str, default: Any = None) -> Any:
        with self._connect() as connection:
            row = connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return default

    def set_meta(self, key: str, value: Any) -> None:
        payload = json.dumps(value, ensure_ascii=False)
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, payload),
            )

    @staticmethod
    def _item_values(item: Item) -> tuple:
        return (
            item.id,
            item.name,
            item.kind,
            item.origin,
            item.path,
            item.size,
            item.status,
            item.status_detail,
            item.mtime,
            item.duration,
            item.width,
            item.height,
            item.codec,
            item.sha256,
            item.source_offset,
            item.source_length,
            json.dumps(item.recipe, ensure_ascii=False) if item.recipe is not None else None,
            json.dumps(item.tags, ensure_ascii=False),
            item.broken_score,
            item.duplicate_of,
            1 if item.proxy else 0,
            json.dumps(item.evidence, ensure_ascii=False),
            item.created_at,
        )

    def upsert_item(self, item: Item) -> None:
        placeholders = ", ".join("?" for _ in ITEM_COLUMNS)
        updates = ", ".join(
            f"{column} = excluded.{column}"
            for column in ITEM_COLUMNS
            if column not in ("id", "created_at")
        )
        sql = (
            f"INSERT INTO items({', '.join(ITEM_COLUMNS)}) VALUES({placeholders}) "
            f"ON CONFLICT(id) DO UPDATE SET {updates}"
        )
        with self._connect() as connection:
            connection.execute(sql, self._item_values(item))

    def upsert_items(self, items: list[Item]) -> None:
        if not items:
            return
        placeholders = ", ".join("?" for _ in ITEM_COLUMNS)
        updates = ", ".join(
            f"{column} = excluded.{column}"
            for column in ITEM_COLUMNS
            if column not in ("id", "created_at")
        )
        sql = (
            f"INSERT INTO items({', '.join(ITEM_COLUMNS)}) VALUES({placeholders}) "
            f"ON CONFLICT(id) DO UPDATE SET {updates}"
        )
        with self._connect() as connection:
            connection.executemany(sql, [self._item_values(item) for item in items])

    def get_item(self, item_id: str) -> Item | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        return self._row_to_item(row) if row is not None else None

    def delete_item(self, item_id: str) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM items WHERE id = ?", (item_id,))

    def update_fields(self, item_id: str, **fields: Any) -> None:
        allowed = {
            "name",
            "kind",
            "origin",
            "path",
            "size",
            "status",
            "status_detail",
            "mtime",
            "duration",
            "width",
            "height",
            "codec",
            "sha256",
            "source_offset",
            "source_length",
            "recipe",
            "tags",
            "broken_score",
            "duplicate_of",
            "proxy",
            "evidence",
        }
        assignments = []
        values = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "recipe":
                column = "recipe_json"
                value = json.dumps(value, ensure_ascii=False) if value is not None else None
            elif key == "tags":
                column = "tags_json"
                value = json.dumps(value, ensure_ascii=False)
            elif key == "evidence":
                column = "evidence_json"
                value = json.dumps(value, ensure_ascii=False)
            elif key == "proxy":
                column = "proxy"
                value = 1 if value else 0
            else:
                column = key
            assignments.append(f"{column} = ?")
            values.append(value)
        if not assignments:
            return
        values.append(item_id)
        with self._connect() as connection:
            connection.execute(
                f"UPDATE items SET {', '.join(assignments)} WHERE id = ?", values
            )

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> Item:
        def load(value: str | None, default: Any) -> Any:
            if value is None:
                return default
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return default

        return Item(
            id=row["id"],
            name=row["name"],
            kind=row["kind"],
            origin=row["origin"],
            path=row["path"],
            size=row["size"],
            status=row["status"],
            status_detail=row["status_detail"],
            mtime=row["mtime"],
            duration=row["duration"],
            width=row["width"],
            height=row["height"],
            codec=row["codec"],
            sha256=row["sha256"],
            source_offset=row["source_offset"],
            source_length=row["source_length"],
            recipe=load(row["recipe_json"], None),
            tags=load(row["tags_json"], []),
            broken_score=row["broken_score"],
            duplicate_of=row["duplicate_of"],
            proxy=bool(row["proxy"]),
            evidence=load(row["evidence_json"], {}),
            created_at=row["created_at"],
        )

    def list_items(
        self,
        *,
        kind: str | None = None,
        status: str | None = None,
        origin: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        query: str | None = None,
        include_duplicates: bool = False,
        recent: bool = False,
        limit: int = 5000,
    ) -> list[Item]:
        clauses = []
        params: list[Any] = []
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if origin:
            clauses.append("origin = ?")
            params.append(origin)
        if date_from:
            clauses.append("substr(COALESCE(mtime, ''), 1, 10) >= ?")
            params.append(date_from[:10])
        if date_to:
            clauses.append("substr(COALESCE(mtime, ''), 1, 10) <= ?")
            params.append(date_to[:10])
        if query:
            clauses.append("(name LIKE ? OR path LIKE ? OR tags_json LIKE ?)")
            wildcard = f"%{query}%"
            params.extend([wildcard, wildcard, wildcard])
        if not include_duplicates:
            clauses.append("duplicate_of IS NULL")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        order = (
            " ORDER BY created_at DESC, rowid DESC LIMIT ?"
            if recent
            else " ORDER BY CASE kind WHEN 'video' THEN 0 WHEN 'image' THEN 1 WHEN 'audio' THEN 2 "
            "WHEN 'document' THEN 3 ELSE 4 END, COALESCE(mtime, '') DESC, name ASC LIMIT ?"
        )
        sql = "SELECT * FROM items" + where + order
        params.append(limit)
        with self._connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [self._row_to_item(row) for row in rows]

    def pending_items(self) -> list[Item]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM items WHERE status = 'pending' ORDER BY created_at, name"
            ).fetchall()
        return [self._row_to_item(row) for row in rows]

    def stats(self) -> dict:
        with self._connect() as connection:
            total = connection.execute("SELECT COUNT(*) AS c FROM items").fetchone()["c"]
            by_status = {
                row["status"]: row["c"]
                for row in connection.execute(
                    "SELECT status, COUNT(*) AS c FROM items GROUP BY status"
                )
            }
            by_kind = {
                row["kind"]: row["c"]
                for row in connection.execute(
                    "SELECT kind, COUNT(*) AS c FROM items GROUP BY kind"
                )
            }
            by_origin = {
                row["origin"]: row["c"]
                for row in connection.execute(
                    "SELECT origin, COUNT(*) AS c FROM items GROUP BY origin"
                )
            }
            duplicates = connection.execute(
                "SELECT COUNT(*) AS c FROM items WHERE duplicate_of IS NOT NULL"
            ).fetchone()["c"]
        return {
            "total": total,
            "by_status": by_status,
            "by_kind": by_kind,
            "by_origin": by_origin,
            "duplicates": duplicates,
        }
