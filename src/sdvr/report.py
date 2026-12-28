from __future__ import annotations

import base64
import csv
import html
import json
from datetime import datetime, timezone
from pathlib import Path

from .catalog import Catalog
from .models import Item

ORIGIN_KO = {
    "existing": "기존 파일",
    "directory": "삭제 기록",
    "carved": "카빙",
    "reassembled": "재조립",
}
KIND_KO = {"video": "영상", "image": "사진", "audio": "음성", "document": "문서", "other": "기타"}
STATUS_KO = {"healthy": "정상", "partial": "일부 손상", "failed": "손상", "pending": "분석 중"}


def _fmt_size(value: int) -> str:
    number = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if number < 1024 or unit == "TB":
            return f"{int(number)} {unit}" if unit == "B" else f"{number:.1f} {unit}"
        number /= 1024
    return f"{value} B"


def _fmt_duration(value: float | None) -> str:
    if value is None:
        return ""
    seconds = int(value)
    return f"{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"


def generate_reports(session_dir: Path | str, catalog: Catalog) -> tuple[Path, Path]:
    session_dir = Path(session_dir)
    session = catalog.get_meta("session", {}) or {}
    image_meta = {}
    image_meta_path = session_dir / "image" / "card.img.meta.json"
    if image_meta_path.exists():
        try:
            image_meta = json.loads(image_meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            image_meta = {}
    items = catalog.list_items(include_duplicates=True, limit=100000)
    stats = catalog.stats()
    report_dir = session_dir / "report"
    report_dir.mkdir(parents=True, exist_ok=True)
    csv_path = report_dir / "report.csv"
    html_path = report_dir / "report.html"

    headers = [
        "id",
        "name",
        "kind",
        "origin",
        "status",
        "date",
        "size",
        "duration_seconds",
        "width",
        "height",
        "codec",
        "sha256",
        "source_offset",
        "source_length",
        "relative_path",
        "recovery_method",
        "proxy",
        "duplicate_of",
        "tags",
        "status_detail",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        for item in items:
            writer.writerow(
                [
                    item.id,
                    item.name,
                    item.kind,
                    item.origin,
                    item.status,
                    item.mtime or "",
                    item.size,
                    item.duration if item.duration is not None else "",
                    item.width or "",
                    item.height or "",
                    item.codec or "",
                    item.sha256 or "",
                    item.source_offset if item.source_offset is not None else "",
                    item.source_length if item.source_length is not None else "",
                    item.path,
                    item.evidence.get("recovery_chain", item.origin),
                    "yes" if item.proxy else "no",
                    item.duplicate_of or "",
                    " | ".join(item.tags),
                    item.status_detail,
                ]
            )

    card = (image_meta.get("source") or {}) if isinstance(image_meta, dict) else {}
    source = session.get("source") or card
    image_sha = image_meta.get("sha256") if isinstance(image_meta, dict) else None
    generated = datetime.now(timezone.utc).isoformat(timespec="seconds")

    def row(item: Item) -> str:
        thumb_path = session_dir / "thumbnails" / f"{item.id}.jpg"
        thumb_html = ""
        if thumb_path.exists():
            try:
                encoded = base64.b64encode(thumb_path.read_bytes()).decode("ascii")
                thumb_html = (
                    f'<img src="data:image/jpeg;base64,{encoded}" '
                    'alt="썸네일" loading="lazy">'
                )
            except OSError:
                thumb_html = ""
        location = ""
        if item.source_offset is not None:
            location = f"0x{item.source_offset:X}"
        tags = " ".join(f"<span class='tag'>{html.escape(tag)}</span>" for tag in item.tags)
        duplicate = (
            f"<div class='muted'>중복: {html.escape(item.duplicate_of)}</div>"
            if item.duplicate_of
            else ""
        )
        return (
            "<tr>"
            f"<td class='thumb'>{thumb_html}</td>"
            f"<td><strong>{html.escape(item.name)}</strong>"
            f"<div class='muted'>{html.escape(item.path)}</div>{duplicate}</td>"
            f"<td>{KIND_KO.get(item.kind, item.kind)}"
            + ("<div class='muted'>프록시</div>" if item.proxy else "")
            + "</td>"
            f"<td>{ORIGIN_KO.get(item.origin, item.origin)}</td>"
            f"<td class='st-{html.escape(item.status)}'>{STATUS_KO.get(item.status, item.status)}"
            f"<div class='muted'>{html.escape(item.status_detail[:160])}</div></td>"
            f"<td>{html.escape(item.mtime or '')}</td>"
            f"<td>{_fmt_size(item.size)}</td>"
            f"<td>{_fmt_duration(item.duration)}</td>"
            f"<td>{(str(item.width) + '×' + str(item.height)) if item.width and item.height else ''}</td>"
            f"<td class='mono'>{html.escape(item.sha256 or '')}</td>"
            f"<td class='mono'>{location}"
            f"<div class='muted'>{html.escape(str(item.evidence.get('recovery_chain', '')))}</div></td>"
            f"<td>{tags}</td>"
            "</tr>"
        )

    rows = "\n".join(row(item) for item in items)
    stat_cards = "".join(
        f"<div class='stat'><b>{label}</b><span>{value}</span></div>"
        for label, value in (
            ("전체", stats["total"]),
            ("정상", stats["by_status"].get("healthy", 0)),
            ("일부 손상", stats["by_status"].get("partial", 0)),
            ("손상", stats["by_status"].get("failed", 0)),
            ("중복", stats.get("duplicates", 0)),
        )
    )
    document = f"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SD Video Rescue 포렌식 리포트</title>
<style>
:root {{ color-scheme: light dark; --bg:#f6f7f9; --panel:#fff; --text:#17202a; --muted:#667085; --line:#dfe3e8; --accent:#1f6feb; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#0f1216; --panel:#171c22; --text:#e8edf3; --muted:#94a3b8; --line:#2b3440; --accent:#6ea8fe; }} }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--text); font-family:-apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Noto Sans KR",sans-serif; }}
main {{ max-width:1500px; margin:0 auto; padding:28px; }}
h1 {{ margin:0 0 6px; font-size:26px; }}
.muted {{ color:var(--muted); font-size:12px; word-break:break-all; }}
.meta {{ background:var(--panel); border:1px solid var(--line); border-radius:14px; padding:18px; margin:18px 0; display:grid; grid-template-columns:repeat(auto-fit,minmax(280px,1fr)); gap:10px 24px; }}
.meta div {{ font-size:13px; overflow-wrap:anywhere; }}
.stats {{ display:flex; gap:10px; flex-wrap:wrap; margin:14px 0; }}
.stat {{ background:var(--panel); border:1px solid var(--line); border-radius:12px; padding:12px 18px; min-width:110px; }}
.stat b {{ display:block; font-size:12px; color:var(--muted); font-weight:600; }}
.stat span {{ font-size:22px; font-weight:700; }}
table {{ width:100%; border-collapse:collapse; background:var(--panel); border:1px solid var(--line); border-radius:12px; overflow:hidden; font-size:13px; }}
th,td {{ padding:10px; border-bottom:1px solid var(--line); vertical-align:top; text-align:left; }}
th {{ position:sticky; top:0; background:var(--panel); z-index:1; font-size:12px; color:var(--muted); }}
td.thumb {{ width:136px; }}
td.thumb img {{ width:120px; height:68px; object-fit:cover; border-radius:8px; background:#0004; }}
.mono {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:11px; }}
.tag {{ display:inline-block; background:#1f6feb22; color:var(--accent); border-radius:999px; padding:2px 7px; margin:0 4px 4px 0; font-size:11px; }}
.st-healthy {{ color:#17803d; }} .st-partial {{ color:#b45309; }} .st-failed {{ color:#c02626; }} .st-pending {{ color:var(--muted); }}
</style>
</head>
<body><main>
<h1>SD Video Rescue 포렌식 리포트</h1>
<div class="muted">생성 시각: {html.escape(generated)}</div>
<div class="meta">
  <div><b>세션</b><br>{html.escape(str(session.get('id','')))}</div>
  <div><b>원본 카드</b><br>{html.escape(str(source.get('media_name','')))} · {html.escape(str(source.get('device_id','')))} · {int(source.get('capacity_bytes',0) or 0):,} bytes</div>
  <div><b>이미지 SHA-256</b><br><span class="mono">{html.escape(str(image_sha or ''))}</span></div>
  <div><b>이미지 상태</b><br>{html.escape(str(image_meta.get('status','')))}, all_bytes_recovered={html.escape(str((image_meta.get('map') or {}).get('all_bytes_recovered','')))}</div>
  <div><b>이미지 경로</b><br>{html.escape(str(session.get('image_path','')))}</div>
  <div><b>분석 시각</b><br>{html.escape(str(session.get('analyzed_at','')))}</div>
</div>
<div class="stats">{stat_cards}</div>
<table>
<thead><tr><th>썸네일</th><th>파일</th><th>종류</th><th>출처</th><th>상태</th><th>날짜</th><th>크기</th><th>길이</th><th>해상도</th><th>SHA-256</th><th>이미지 위치</th><th>태그</th></tr></thead>
<tbody>{rows}</tbody>
</table>
<p class="muted">이 리포트는 복구 대상이 아닌 별도 보고서입니다. 원본 카드와 이미지 파일은 수정되지 않았습니다.</p>
</main></body></html>
"""
    html_path.write_text(document, encoding="utf-8")
    return html_path, csv_path
