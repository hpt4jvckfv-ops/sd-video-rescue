from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from .runtime import runtime_tool
from .system import find_tool

# Korean search words mapped to the English labels produced by Apple's on-device
# Vision classifier. The raw English labels are stored as tags too.
LABEL_KO = {
    "outdoors": "야외",
    "nature": "자연",
    "sky": "하늘",
    "cloud": "구름",
    "mountain": "산",
    "water": "물",
    "ocean": "바다",
    "sea": "바다",
    "beach": "해변",
    "lake": "호수",
    "river": "강",
    "forest": "숲",
    "tree": "나무",
    "plant": "식물",
    "flower": "꽃",
    "road": "도로",
    "street": "거리",
    "city": "도시",
    "building": "건물",
    "house": "집",
    "car": "자동차",
    "vehicle": "차량",
    "bicycle": "자전거",
    "person": "사람",
    "people": "사람",
    "face": "얼굴",
    "dog": "개",
    "cat": "고양이",
    "animal": "동물",
    "bird": "새",
    "food": "음식",
    "indoor": "실내",
    "room": "방",
    "sport": "스포츠",
    "snow": "눈",
    "sunset": "노을",
    "sunrise": "일출",
    "night": "밤",
    "fire": "불",
    "text": "문자",
    "document": "문서",
}

KO_TO_LABELS: dict[str, list[str]] = {}
for english, korean in LABEL_KO.items():
    KO_TO_LABELS.setdefault(korean, []).append(english)


def helper_path() -> str | None:
    env = os.environ.get("SDVR_VISION_HELPER")
    if env and Path(env).is_file():
        return env
    bundled = Path(sys.executable).resolve().parent / "vision_helper"
    if bundled.is_file():
        return str(bundled)
    runtime = runtime_tool("vision_helper")
    if runtime:
        return runtime
    found = find_tool("vision_helper")
    if found:
        return found
    project_helper = Path(__file__).resolve().parents[2] / "build" / "vision_helper"
    if project_helper.is_file():
        return str(project_helper)
    return None


def expand_search_query(query: str) -> list[str]:
    terms = [query.strip()]
    for korean, labels in KO_TO_LABELS.items():
        if korean in query:
            terms.extend(labels)
    return [term for term in terms if term]


def analyze_frames(
    frame_paths: list[Path | str],
    *,
    cancel: Callable[[], bool] | None = None,
) -> dict[str, Any] | None:
    helper = helper_path()
    if helper is None or not frame_paths:
        return None
    try:
        proc = subprocess.run(
            [helper, "analyze", *[str(path) for path in frame_paths]],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) and payload.get("ok") else None


def score_and_tags(
    *,
    decode_status: str,
    payload: dict[str, Any] | None,
    is_proxy: bool = False,
    proxy_inferred: bool = False,
) -> tuple[float, list[str]]:
    score = 0.0
    if decode_status == "partial":
        score += 0.35
    elif decode_status == "failed":
        score += 0.70
    tags: list[str] = []
    if payload:
        for frame in payload.get("frames", []):
            labels = frame.get("labels") or []
            for label in labels[:6]:
                name = str(label.get("name", "")).strip().lower()
                confidence = float(label.get("confidence", 0.0) or 0.0)
                if name and confidence >= 0.12:
                    if name not in tags:
                        tags.append(name)
                    korean = LABEL_KO.get(name)
                    if korean and korean not in tags:
                        tags.append(korean)
            flat = float(frame.get("flat_ratio", 0.0) or 0.0)
            mean = float(frame.get("mean_luma", 128.0) or 0.0)
            std = float(frame.get("std_luma", 64.0) or 0.0)
            green = float(frame.get("green_ratio", 0.0) or 0.0)
            frame_score = 0.0
            if mean < 6 or mean > 250:
                frame_score += 0.15
            if flat > 0.80:
                frame_score += 0.20
            if std < 8:
                frame_score += 0.10
            if green > 0.62:
                frame_score += 0.15
            score = max(score, min(1.0, score + frame_score))
    if score >= 0.55:
        tags.append("화면 깨짐 의심")
    if is_proxy or proxy_inferred:
        tags.append("프록시")
    deduped: list[str] = []
    for tag in tags:
        if tag not in deduped:
            deduped.append(tag)
    return min(1.0, score), deduped
