# 현재 검증 상태와 한계

## 현재 검증 상태

- GitHub Actions(`macos-latest`, Apple Silicon)에서 `.app` 빌드·ad-hoc 코드 서명·`codesign --verify --deep --strict`·번들 스모크 테스트 통과를 확인했습니다.
- 단위 테스트 52개 전체 통과를 확인했습니다(디코딩 검증을 포함한 조각 재조립 테스트 포함).
- 실제 `ddrescue` 통합 테스트 통과를 확인했습니다.
- 가상 FAT32/exFAT 통합 테스트 6개(FAT32/exFAT × 삭제·빠른 포맷·조각화 후 삭제)가 모두 통과했고, 6개 시나리오 모두 복구본 SHA-256이 원본과 일치했습니다.
- `main` push 시 GitHub Release `v0.2.0`에 앱 zip(`SD.Video.Rescue.zip`, 약 26MB)을 자동 게시합니다.

## 실제 하드웨어에서 아직 확인하지 못한 것

아래 항목은 자동 테스트가 실제 SD 하드웨어를 사용하지 않으므로 Mac에서 직접 확인해야 합니다.

- 실제 SD 리더기와 내장 SD 슬롯에서의 `diskutil` 필드·언마운트·`sudo` 암호 흐름
- 실제 카메라 SD 카드의 삭제·빠른 포맷·조각화 영상 복구와 화면 확인
- 다른 Mac으로 복사했을 때의 Gatekeeper 경고 동작(ad-hoc 서명)

## 구현상 알려진 한계

- **UI 형태**: `.app`의 실행 파일은 Swift/AppKit 네이티브 호스트이며, 자체 WKWebView 창에서 한국어 웹 UI를 표시합니다. 기본 브라우저를 열지 않고, 복구 엔진은 앱 번들 안의 자식 프로세스로 실행됩니다. 화면 자체는 SwiftUI가 아니라 웹 UI를 네이티브 창에 내장한 하이브리드 방식입니다.
- **macOS 연동**: 기본 폴더 선택 창(`NSOpenPanel`), Finder 열기(`NSWorkspace`), Dock 진행률 배지, 완료·중단 알림을 사용합니다. 알림 권한은 첫 실행 때 macOS가 한 번 묻습니다.
- **로컬 AI**: 외부 AI 모델을 번들하지 않고 macOS 내장 Vision(`VNClassifyImageRequest`, `VNGenerateImageFeaturePrintRequest`)과 프레임 품질 지표를 사용합니다. 장면 검색은 Vision 라벨의 한국어/영어 키워드 기반이며, 임의의 자연어 문장을 이해하는 CLIP 임베딩 검색은 아닙니다. 화면 깨짐 판별도 디코딩 오류 + 휘도·평탄 블록·색 편향·특징 거리 기반의 추정입니다.
- **moov 없는 영상**: 참조 영상의 `stsd`/타이밍 정보로 `ftyp+moov+mdat` 영상 전용 MP4를 재구성합니다. 오디오 트랙은 포함하지 않으며, 조각난 상태에서 moov까지 사라진 영상은 실패할 수 있습니다.
- **조각 재조립**: 조각 경계가 클러스터 경계이고, 같은 카메라 영상의 샘플 테이블을 해석할 수 있으며, 다음 조각이 앞쪽 물리 영역에서 검색 창 안에 있는 경우를 대상으로 합니다. NAL 헤더만 통과하는 잘못된 후보를 배제하기 위해 ffmpeg 디코딩 검증으로 복구 영역의 오류를 확인합니다. 카메라가 임의 순서로 클러스터를 할당했거나 후보 영역 디코딩에 원래부터 오류가 있는 영상은 실패할 수 있습니다.
- **가상 빠른 포맷 테스트**: macOS `newfs_msdos`/`newfs_exfat` CLI는 `wipefs`로 메타데이터 뒤 데이터 영역까지 지웁니다. 실제 빠른 포맷이 이전 파일 클러스터를 남기는 상황을 재현하기 위해, 테스트는 실제 포맷 메타데이터에 포맷 전 파일 클러스터를 복원해 검증합니다.
- **RAW/HEIC/MP3**: TIFF IFD 기반 RAW, ISO BMFF 기반 HEIC/AVIF, 프레임 파싱 기반 MP3 카빙을 구현했지만 실제 카메라 파일로 검증하지 못했습니다.
- **복구 임시 공간**: 시작 전에 카드 용량 + 최소 1GB(카드 용량의 5%, 최대 8GB) 작업 공간을 요구합니다. 가장 큰 영상 하나를 임시로 꺼내 디코딩하기 때문입니다.
- **암호**: UI 암호는 localhost HTTP 본문으로 서버에 전달되어 `sudo -S` 표준 입력으로만 전달됩니다. 디스크·메타데이터에는 저장하지 않습니다.
- **코드 서명**: ad-hoc 서명만 수행합니다. 다른 Mac으로 복사하면 Gatekeeper 경고가 나올 수 있습니다.

## 다음 사람이 먼저 할 일

1. [Releases](https://github.com/hpt4jvckfv-ops/sd-video-rescue/releases)에서 `SD Video Rescue.zip`을 내려받아 응용 프로그램 폴더에 두고 실행합니다.
2. 실제 테스트 SD 카드로 [TEST_CARD_CHECKLIST.md](TEST_CARD_CHECKLIST.md)를 따라 최종 확인합니다.
3. 코드를 바꾼 경우 push 후 `macOS Apple Silicon Build` 결과와 Summary의 가상 디스크 SHA-256 표를 확인합니다. 테스트 기준은 낮추지 않습니다.
