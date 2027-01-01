# 개발 계획

## 범위와 원칙

- 원본 카드는 `ddrescue` 입력으로만 사용합니다.
- 1단계 이후 모든 분석은 `.img` 파일에만 수행하고, 결과물은 별도 복구 폴더에 씁니다.
- 각 단계는 구현 → 테스트 → 결과 보고 후 멈춥니다.
- 테스트를 통과시키기 위해 기준을 낮추거나 결과를 하드코딩하지 않습니다.

## 단계

1. **이미징** — 완료. `ddrescue` 이어하기, 맵 검증, SHA-256 기록, 내장 디스크·파티션·원본 카드 내 저장 경로 거부.
2. **삭제된 디렉터리 항목 복원** — 예정. FAT32/exFAT 디렉터리 엔트리에서 삭제 항목의 파일명·시각·경로를 복원하고 `fls`/`icat` 결과와 교차 검증.
3. **카빙** — 예정. `ftyp`, `moov`, `mdat` 파싱(64비트 크기 포함), LRV/LRF 프록시 추출.
4. **조각 재조립** — 예정. `stco`/`co64`, `stsc`, `stsz`로 샘플 위치·NAL 길이 검증, 불일치 시 연속 클러스터 탐색. `moov`가 없으면 같은 카메라의 정상 영상 참조(untrunc).
5. **디코딩 분류·리포트** — 예정. `ffmpeg` 전체 디코딩으로 정상/부분 손상/실패 분류.
6. **선택: 로컬 AI** — 예정. 화면 깨짐 판별·장면 검색. 복구 파일은 수정하지 않음.

## 폴더 구조

```text
README.md
pyproject.toml
scripts/
  check_environment.sh
  build_app.sh
  make_icon.py
  ci_smoke_app.sh
src/sdvr/
  __init__.py
  __main__.py
  cli.py
  envcheck.py
  errors.py
  imaging.py
  mac.py
  system.py
  app.py
  server.py
  ... recovery engine modules ...
swift/
  SDVideoRescueApp.swift   # native AppKit host, WKWebView, macOS integration
  vision_helper.swift
web/
  index.html
  app.js
  native.js                # WKWebView native bridge with browser fallback
  style.css
tests/
  helpers.py
  test_mac.py
  test_imaging.py
  integration/        # virtual disk tests
docs/
  PLAN.md
  TEST_PLAN.md
```

## 1단계 설계 메모

- `diskutil info -plist`에서 `WholeDisk`, `ParentWholeDisk`, `Internal`, `TotalSize`를 확인합니다. 값이 없거나 불확실하면 통과시키지 않고 거부합니다.
- 읽기 전에 사용자가 장치명과 정확한 바이트 용량을 확인합니다. 대화형 토큰은 `diskN:<bytes>`입니다.
- 저장 폴더의 가장 가까운 기존 상위 폴더에 대해 `df -P`로 파일시스템을 찾고, `diskutil`로 전체 디스크를 역추적해 원본 `diskN`과 같으면 거부합니다.
- `mount` 출력에서 원본 디스크의 파티션이 하나라도 마운트되어 있으면 거부합니다. 자동으로 언마운트하지 않습니다.
- `ddrescue`는 셸 없이 인자 배열로 실행합니다. 원본에는 `/dev/rdiskN`을 사용합니다.
- 맵파일은 GNU ddrescue 매뉴얼의 상태 문자와 연속 블록 규칙으로 엄격히 파싱합니다. 합계가 카드 용량과 다르거나 블록 사이에 구멍이 있으면 실패입니다.
- SHA-256은 저장된 이미지 전체에 대해 계산합니다. 나쁜 섹터가 있으면 그 부분이 원본과 같지 않을 수 있으므로 `all_bytes_recovered=false`로 구분합니다.
- 완료된 번들은 카드를 다시 읽지 않고 저장된 해시를 재검증합니다.
