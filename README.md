# SD Video Rescue

Apple Silicon Mac용 개인용 SD 카드 영상 복구 앱입니다. FAT32/exFAT 카드의 기존 파일과 삭제된 항목을 복구하고, 빠른 포맷·조각화된 MP4/MOV(H.264/HEVC)를 카빙·재조립하며, ffmpeg 전체 디코딩과 macOS 내장 Vision으로 상태·장면을 분석합니다. 한국어 UI를 제공하는 로컬 앱이며 외부로 데이터를 전송하지 않습니다.

## 사용 흐름

1. `SD Video Rescue.app` 더블클릭
2. 카드 자동 감지 → 저장 폴더 확인 → **복구 시작**
3. macOS 관리자 암호 1회 입력
4. 카드 이미지 생성(ddrescue, 이어하기) → SHA-256 → 분석 → 결과 목록
5. 항목 체크 → 저장 폴더 선택 → **선택 복구**
6. HTML/CSV 포렌식 리포트 열기

진행 중 찾은 항목은 결과 목록에 바로 추가됩니다. 중단하거나 앱을 종료해도 세션이 남으며 첫 화면의 **이어하기**로 이미지 생성·분석을 이어갑니다.

## 안전 규칙

- 원본 카드는 읽기만 합니다. 분석은 전부 `.img` 이미지에서만 합니다.
- 시작 시 원본 카드의 마운트만 해제합니다(`diskutil unmountDisk`). `fsck`, 복구, 포맷, 초기화는 하지 않습니다.
- macOS 시스템 디스크는 선택 불가입니다. 외장 디스크와 내장 SD 슬롯(`BusProtocol: Secure Digital`)은 허용합니다.
- 이미지·분석 작업 폴더가 원본 카드 위이면 거부합니다.
- 복구 결과 저장 폴더가 원본 카드 위이면 거부합니다.
- 복구 파일은 복사 후 SHA-256을 다시 계산해 검증하며, 분석·미리보기·AI 단계는 복구 파일을 수정하지 않습니다.
- 포맷·삭제·조각화 테스트는 테스트가 만든 가상 디스크 이미지에만 수행합니다.

## 포함 기능

- **이미징**: ddrescue, 재개용 맵, SHA-256, 나쁜 섹터 정직 표시, 실시간 진행률
- **파일시스템**: FAT32/exFAT MBR·GPT 볼륨 탐지, 기존 파일, 삭제된 LFN/exFAT 이름·폴더·시간, FAT 체인/연속 클러스터 복구
- **카빙**: MP4/MOV(64비트 박스 크기 포함), HEIC/AVIF, JPG, TIFF 기반 RAW, M4A, MP3, WAV, PDF, DOCX/XLSX/PPTX/ZIP
- **영상 재조립**: `stco`/`co64`/`stsc`/`stsz` 샘플 테이블과 H.264/HEVC NAL 길이 검증, 클러스터 경계 후보 탐색, ffmpeg 디코딩으로 잘못된 페이로드 후보 배제, moov 누락 시 같은 카드의 정상 영상 참조
- **프록시**: LRV/LRF 파일명 인식, 저해상도 카빙 프록시 추정
- **분류**: ffmpeg 전체 디코딩으로 정상/일부 손상/손상 판정, 중복 SHA-256 정리
- **로컬 AI**: macOS Vision 장면 라벨·특징 거리와 프레임 품질 지표로 화면 깨짐 의심 점수·장면 검색 태그 생성. 모델은 macOS에 내장된 것을 사용하며 네트워크 전송 없음
- **리포트**: 썸네일 내장 HTML, UTF-8 CSV. 이미지 SHA-256, 파일별 SHA-256·이미지 위치·시간·출처·복구 방식 기록
- **macOS 시스템 연동**: Swift/AppKit 네이티브 창과 WKWebView가 복구 엔진을 앱 내부 자식 프로세스로 실행합니다. 기본 브라우저를 열지 않으며, macOS 기본 폴더 선택 창, Finder에서 열기, Dock 진행률 배지, 완료·중단 알림을 사용합니다.
- **UI**: macOS Liquid Glass 디자인 언어와 Apple HIG를 따라 반투명 재질, 캡슐형 컨트롤, SF 계열 타이포그래피를 적용했습니다. 다크 모드, 키보드 포커스 링, 투명도 줄이기·모션 줄이기·고대비 접근성 설정을 반영합니다.

## macOS 시스템 연동

- 앱 실행 파일은 Swift/AppKit 네이티브 호스트입니다. 브라우저를 열지 않고 자체 창에 UI를 표시합니다.
- 폴더 선택은 macOS 기본 `NSOpenPanel`을 사용합니다.
- 복구 폴더는 `NSWorkspace`로 Finder에서 엽니다.
- 작업 중에는 Dock 타일에 진행률 배지를 표시합니다.
- 복구 완료·중단·오류 시 Dock 주의 요청과 macOS 로컬 알림을 사용합니다.
- 복구 엔진은 앱 번들 안의 자식 프로세스로 실행되며, 앱 종료 시 함께 정리됩니다. 엔진 로그는 `~/Library/Logs/SDVideoRescue/backend.log`에 남습니다.
- 로컬 HTTP 서버는 `127.0.0.1`에만 바인딩되고, UI에는 매 실행마다 새 세션 토큰이 주입됩니다.

## 빌드 (개발자 1회)

요구사항: macOS 13+, Apple Silicon, Xcode Command Line Tools, Python 3.10+, Homebrew.

```sh
brew install ffmpeg ddrescue dylibbundler
bash scripts/build_app.sh
open "dist/SD Video Rescue.app"
```

빌드 스크립트가 수행하는 일:

- 로컬 `vision_helper`를 Swift로 컴파일
- PyInstaller `--onedir`로 Python 복구 엔진과 웹 UI를 앱 번들 안에 포함
- Swift/AppKit·WebKit으로 네이티브 macOS 창 호스트를 컴파일해 앱 실행 파일로 사용
- `ffmpeg`, `ffprobe`, `ddrescue`와 비시스템 dylib을 앱 번들에 포함
- 앱 아이콘을 생성해 `.icns`로 포함
- ad-hoc 코드 서명, zip 생성

빌드 후에는 Homebrew나 Python이 없는 상태에서도 `.app` 하나로 동작하도록 설계되어 있습니다. 복구 엔진은 앱의 `Contents/Resources/backend`에서 실행되고, 네이티브 호스트가 종료될 때 함께 정리됩니다. (서명은 ad-hoc이므로 이 개인용 Mac에서만 사용)

## GitHub Actions 빌드

`.github/workflows/build-macos.yml`이 GitHub의 Apple Silicon 러너(`macos-latest`)에서 다음을 자동 수행합니다.

1. Homebrew로 `ffmpeg`, `ddrescue`, `dylibbundler` 설치
2. Swift Vision 도우미와 AppKit/WebKit 네이티브 창 호스트를 컴파일하고 `.app` 빌드
3. 번들된 `.app`의 네이티브 실행 파일에서 백엔드 모드로 로컬 API·UI·번들 도구를 스모크 테스트
4. 단위 테스트와 가상 디스크·실제 ddrescue 통합 테스트 실행
5. 테스트가 실패해도 앱과 로그를 아티팩트로 업로드한 뒤, 마지막 단계에서 전체 성공/실패 판정

트리거는 모든 `push`, `pull_request`, 수동 실행(`workflow_dispatch`)입니다. `main` 브랜치에서 모든 빌드·테스트가 통과하면 `v0.2.0` GitHub Release에 앱 zip(`SD.Video.Rescue.zip`)을 자동 첨부하거나 갱신합니다. Actions 실행 페이지의 **Summary**에서 단계별 결과와 가상 디스크 SHA-256 복구율 표를 볼 수 있고, **Artifacts**에서 다음을 내려받을 수 있습니다.

- `SD-Video-Rescue-macOS-arm64` → `SD Video Rescue.zip` (실행용 `.app`)
- `test-and-smoke-results` → 테스트 로그, `virtual_disk_results.csv`, 스모크 로그

배포용 파일은 [Releases](https://github.com/hpt4jvckfv-ops/sd-video-rescue/releases) 페이지에서 바로 내려받는 것이 가장 간단합니다. [SD.Video.Rescue.zip](https://github.com/hpt4jvckfv-ops/sd-video-rescue/releases/download/v0.2.0/SD.Video.Rescue.zip)을 두 번 풀어 `SD Video Rescue.app`을 응용 프로그램 폴더로 옮긴 뒤, 처음 실행 시 오른쪽 클릭 → 열기를 누르세요. 아티팩트를 직접 내려받은 경우:

```sh
ditto -x -k "SD Video Rescue.zip" .
xattr -dr com.apple.quarantine "SD Video Rescue.app" 2>/dev/null || true
open "SD Video Rescue.app"
```

저장소를 clone해서 직접 빌드하려면 위의 "빌드" 절차를 그대로 실행하면 됩니다.

## 테스트

단위 테스트:

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

macOS 가상 디스크 통합 테스트(ffmpeg, hdiutil, newfs_msdos, newfs_exfat 필요):

```sh
PYTHONPATH=src python3 -m unittest tests.integration.test_virtual_cards -v
```

통합 테스트는 6개 시나리오(FAT32/exFAT × 삭제·빠른 포맷·조각화 후 삭제)에서 원본과 복구본의 SHA-256을 비교하고 `test-output/virtual_disk_results.csv`와 콘솔 표를 만듭니다. 테스트는 실패를 숨기지 않으며, 생성한 가상 디스크 외에는 포맷·삭제하지 않습니다. macOS의 `newfs_*` CLI가 `wipefs`로 데이터 영역까지 지우므로, 빠른 포맷 시나리오는 실제 포맷 메타데이터에 빠른 포맷이 보존하는 이전 파일 클러스터를 복원한 이미지로 검증합니다.

개발 중 UI 실행:

```sh
PYTHONPATH=src python3 -m sdvr serve
```

## 검증 상태

GitHub Actions(`macos-latest`, Apple Silicon)에서 `.app` 빌드·서명·번들 스모크 테스트, 단위 테스트 52개, 실제 `ddrescue` 통합 테스트, 가상 FAT32/exFAT 6개 시나리오(삭제·빠른 포맷·조각화 후 삭제, SHA-256 일치)가 모두 통과했습니다. 실행 파일은 [Releases](https://github.com/hpt4jvckfv-ops/sd-video-rescue/releases)에서 내려받을 수 있습니다. 실제 SD 리더기와 카드에서의 최종 확인 순서는 [docs/TEST_CARD_CHECKLIST.md](docs/TEST_CARD_CHECKLIST.md), 현재 한계는 [docs/STATUS.md](docs/STATUS.md)를 참고하세요.

## 구조

```text
app_entry.py               PyInstaller 복구 엔진 진입점
swift/SDVideoRescueApp.swift  네이티브 macOS 창·WKWebView·시스템 연동
swift/vision_helper.swift  macOS Vision 로컬 분석 도우미
web/                       한국어 UI (HTML/CSS/JS, native.js 브리지 포함)
scripts/build_app.sh       .app 빌드 스크립트
scripts/make_icon.py       앱 아이콘 생성
scripts/ci_smoke_app.sh     빌드된 앱 스모크 테스트
scripts/check_environment.sh
src/sdvr/
  app.py                   .app 진입점
  cli.py                   CLI (env, devices, image, verify-image, serve, analyze, recover)
  mac.py                   카드 감지·안전 검사·언마운트
  imaging.py               ddrescue 이미징·재개·맵·SHA-256
  filesystem.py            FAT32/exFAT 파티션·디렉터리·삭제 항목
  carving.py               시그니처 카빙
  mp4.py                   MP4 박스·샘플 테이블·NAL 검증·moov 재구성
  reassembly.py            조각 재조립·참조 moov 복원
  decode.py                ffmpeg 디코딩·썸네일·미리보기
  ai.py                    Vision 결과 점수·태그·장면 검색 확장
  catalog.py               SQLite 항목 저장소
  pipeline.py              분석 파이프라인·체크포인트·중복 정리
  report.py                HTML/CSV 포렌식 리포트
  recovery.py              선택 복구·해시 재검증·매니페스트
  jobs.py                  백그라운드 작업·권한·이어하기
  server.py                localhost API·미디어 스트리밍
  session.py               세션 폴더·상태 저장
  runtime.py               번들 도구 경로
tests/
  test_mac.py, test_imaging.py, test_filesystem.py,
  test_carving.py, test_mp4_reassembly.py
  integration/test_virtual_cards.py, virtual_card.py, test_real_ddrescue.py
```
