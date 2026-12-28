from __future__ import annotations

import base64
import hashlib
import os
import tempfile
from pathlib import Path
from typing import Callable, Iterator

from .errors import SDVRError

CHUNK = 4 * 1024 * 1024


class RecipeError(SDVRError):
    pass


class RecipeReader:
    """Random-access reader over logical bytes made from image ranges and inline bytes."""

    def __init__(self, recipe: dict, image_path: Path | str) -> None:
        self.recipe = recipe
        self.image_path = Path(image_path)
        self._handle = None
        self._segments: list[dict] = []
        logical = 0
        for raw in recipe.get("segments", []):
            kind = raw.get("kind")
            if kind == "image":
                offset = int(raw["offset"])
                length = int(raw["length"])
                if offset < 0 or length < 0:
                    raise RecipeError("negative image segment")
                inline = None
            elif kind == "inline":
                inline = base64.b64decode(raw.get("data_b64", ""))
                offset = 0
                length = len(inline)
            else:
                raise RecipeError(f"unknown recipe segment kind: {kind!r}")
            if length > 0:
                self._segments.append(
                    {
                        "kind": kind,
                        "offset": offset,
                        "length": length,
                        "inline": inline,
                        "logical_start": logical,
                        "logical_end": logical + length,
                    }
                )
                logical += length
        self.size = logical
        if any(seg["kind"] == "image" for seg in self._segments):
            try:
                self._handle = self.image_path.open("rb")
                image_size = os.fstat(self._handle.fileno()).st_size
            except OSError as exc:
                raise RecipeError(f"cannot open image {self.image_path}: {exc}") from exc
            for seg in self._segments:
                if seg["kind"] == "image" and seg["offset"] + seg["length"] > image_size:
                    self.close()
                    raise RecipeError("recipe references bytes outside the image")

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    def __enter__(self) -> "RecipeReader":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def read_at(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0:
            raise RecipeError("negative read")
        if length == 0 or offset >= self.size:
            return b""
        end = min(self.size, offset + length)
        out = bytearray()
        for seg in self._segments:
            if seg["logical_end"] <= offset:
                continue
            if seg["logical_start"] >= end:
                break
            start_in_seg = max(offset, seg["logical_start"]) - seg["logical_start"]
            take = min(end, seg["logical_end"]) - max(offset, seg["logical_start"])
            if seg["kind"] == "inline":
                out.extend(seg["inline"][start_in_seg : start_in_seg + take])
            else:
                if self._handle is None:
                    raise RecipeError("image handle is closed")
                self._handle.seek(seg["offset"] + start_in_seg)
                data = self._handle.read(take)
                if len(data) != take:
                    raise RecipeError("short read from image")
                out.extend(data)
        return bytes(out)

    def read_exact(self, offset: int, length: int) -> bytes:
        data = self.read_at(offset, length)
        if len(data) != length:
            raise RecipeError(f"short read at logical offset {offset}")
        return data


def iter_recipe_chunks(
    recipe: dict,
    image_path: Path | str,
    chunk_size: int = CHUNK,
) -> Iterator[bytes]:
    with RecipeReader(recipe, image_path) as reader:
        position = 0
        while position < reader.size:
            yield reader.read_at(position, chunk_size)
            position += chunk_size


def materialize_recipe(
    recipe: dict,
    image_path: Path | str,
    destination: Path | str,
    cancel: Callable[[], bool] | None = None,
) -> int:
    dest = Path(destination)
    image = Path(image_path)
    try:
        if dest.exists() and dest.resolve() == image.resolve():
            raise RecipeError("refusing to overwrite the source image")
    except OSError:
        pass
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp_name = None
    total = 0
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=dest.parent, prefix=f".{dest.name}.", suffix=".part", delete=False
        ) as out:
            temp_name = out.name
            with RecipeReader(recipe, image) as reader:
                position = 0
                while position < reader.size:
                    if cancel is not None and cancel():
                        raise RecipeError("cancelled")
                    chunk = reader.read_at(position, CHUNK)
                    if not chunk:
                        break
                    out.write(chunk)
                    total += len(chunk)
                    position += len(chunk)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp_name, dest)
        temp_name = None
    except OSError as exc:
        raise RecipeError(f"could not materialize {dest}: {exc}") from exc
    finally:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
    return total


def hash_recipe(
    recipe: dict,
    image_path: Path | str,
    cancel: Callable[[], bool] | None = None,
) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    for chunk in iter_recipe_chunks(recipe, image_path):
        if cancel is not None and cancel():
            raise RecipeError("cancelled")
        digest.update(chunk)
        total += len(chunk)
    return digest.hexdigest(), total


def recipe_from_single_extent(offset: int, length: int) -> dict:
    return {"version": 1, "segments": [{"kind": "image", "offset": int(offset), "length": int(length)}]}
