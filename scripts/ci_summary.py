#!/usr/bin/env python3
"""Write a concise GitHub Actions job summary without hiding failed steps."""
from __future__ import annotations

import csv
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def markdown_table(header: list[str], rows: list[list[str]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "| " + " | ".join("---" for _ in header) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(str(cell).replace("|", "\\|") for cell in row) + " |")
    return lines


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    outcomes = [
        ("macOS 앱 빌드", os.environ.get("BUILD_OUTCOME", "skipped")),
        ("번들 스모크 테스트", os.environ.get("SMOKE_OUTCOME", "skipped")),
        ("단위 테스트", os.environ.get("UNIT_OUTCOME", "skipped")),
        ("가상 디스크·ddrescue 통합 테스트", os.environ.get("INTEGRATION_OUTCOME", "skipped")),
    ]
    lines = ["## SD Video Rescue macOS build", "", "### 검증 단계", ""]
    lines += markdown_table(["단계", "결과"], outcomes)

    csv_path = ROOT / "test-output" / "virtual_disk_results.csv"
    lines += ["", "### 가상 디스크 SHA-256 복구율", ""]
    if csv_path.is_file():
        try:
            with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            if rows:
                header = ["시나리오", "파일시스템", "조작", "원본", "SHA 일치", "복구율"]
                table_rows = [
                    [
                        row.get("scenario", ""),
                        row.get("fstype", ""),
                        row.get("operation", ""),
                        row.get("expected_files", ""),
                        row.get("matched_files", ""),
                        f"{row.get('recovery_rate_percent', '')}%",
                    ]
                    for row in rows
                ]
                lines += markdown_table(header, table_rows)
            else:
                lines.append("CSV가 비어 있습니다.")
        except Exception as exc:  # summary must never hide the real test failure
            lines.append(f"CSV를 읽지 못했습니다: `{exc}`")
    else:
        lines.append("통합 테스트가 실행되지 않아 `test-output/virtual_disk_results.csv`가 없습니다.")

    lines += ["", "### 산출물", ""]
    lines.append("- `SD-Video-Rescue-macOS-arm64` 아티팩트: `SD Video Rescue.zip` (.app 번들)")
    lines.append("- `test-and-smoke-results` 아티팩트: 테스트 로그, 복구율 CSV, 스모크 로그")
    lines.append("- 빌드가 성공한 경우 Actions 실행 페이지의 Artifacts에서 내려받아 Mac에서 압축을 풀고 앱을 실행합니다.")
    failed = [(name, outcome) for name, outcome in outcomes if outcome != "success"]
    if failed:
        lines += ["", "### 실패로 끝난 단계", ""]
        lines += [f"- {name}: `{outcome}`" for name, outcome in failed]

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    text = "\n".join(lines) + "\n"
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8", errors="replace") as handle:
                handle.write(text)
        except Exception as exc:
            print(f"Could not append job summary: {exc}", file=sys.stderr)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
