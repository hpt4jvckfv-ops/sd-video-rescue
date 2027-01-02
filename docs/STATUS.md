# 현재 검증 상태와 한계

## 현재 검증 상태

- GitHub Actions(`macos-latest`, Apple Silicon)에서 `.app` 빌드·코드 서명·번들 스모크 테스트 통과를 확인했습니다.
- 단위 테스트 51개 전체 통과를 확인했습니다.
- 실제 `ddrescue` 통합 테스트 통과를 확인했습니다.
- 가상 FAT32/exFAT 통합 테스트 6개 중 삭제·exFAT 조각화 등은 통과했고, 빠른 포맷 2개와 FAT32 조각화 1개는 원인을 수정해 재검증 중입니다.

## 검증하지 못한 것 (작성 환경에 셸 없음)

아래 항목은 코드는 작성했지만 이 환경에서 직접 실행 확인하지 못했습니다. GitHub Actions(`.github/workflows/build-macos.yml`)가 push 시 자동으로 검증하도록 추가했으며, 첫 실행 결과를 기준으로 남은 문제를 고쳐야 합니다.

- `scripts/build_app.sh`로 `.app` 생성·코드 서명·실행 (GitHub Actions의 `Build self-contained macOS app`, `Smoke test bundled app and runtime tools` 단계)
- Swift 네이티브 호스트(`SDVideoRescueApp.swift`) 컴파일과 WKWebView 창 실행
- 단위 테스트 전체 실행
- macOS `hdiutil`/`newfs_msdos`/`newfs_exfat` 기반 6개 가상 디스크 시나리오와 복구율 표 생성
- 실제 `ffmpeg`로 만든 H.264/HEVC 영상의 카빙·재조립·디코딩
- 실제 SD 리더기와 내장 SD 슬롯에서의 `diskutil` 필드·언마운트·`sudo` 암호 흐름
- `vision_helper` Swift 컴파일과 macOS Vision 분류 결과 (컴파일은 CI 빌드 단계에서 수행)

## 구현상 알려진 한계

- **UI 형태**: `.app`의 실행 파일은 Swift/AppKit 네이티브 호스트이며, 자체 WKWebView 창에서 한국어 웹 UI를 표시합니다. 기본 브라우저를 열지 않고, 복구 엔진은 앱 번들 안의 자식 프로세스로 실행됩니다. 화면 자체는 SwiftUI가 아니라 웹 UI를 네이티브 창에 내장한 하이브리드 방식입니다.
- **macOS 연동**: 기본 폴더 선택 창(`NSOpenPanel`), Finder 열기(`NSWorkspace`), Dock 진행률 배지, 완료·중단 알림을 사용합니다. 알림 권한은 첫 실행 때 macOS가 한 번 묻습니다.
- **로컬 AI**: 외부 AI 모델을 번들하지 않고 macOS 내장 Vision(`VNClassifyImageRequest`, `VNGenerateImageFeaturePrintRequest`)과 프레임 품질 지표를 사용합니다. 장면 검색은 Vision 라벨의 한국어/영어 키워드 기반이며, 임의의 자연어 문장을 이해하는 CLIP 임베딩 검색은 아닙니다. 화면 깨짐 판별도 디코딩 오류 + 휘도·평탄 블록·색 편향·특징 거리 기반의 추정입니다.
- **moov 없는 영상**: 참조 영상의 `stsd`/타이밍 정보로 `ftyp+moov+mdat` 영상 전용 MP4를 재구성합니다. 오디오 트랙은 포함하지 않으며, 조각난 상태에서 moov까지 사라진 영상은 실패할 수 있습니다.
- **조각 재조립**: 조각 경계가 클러스터 경계이고, 같은 카메라 영상의 샘플 테이블을 해석할 수 있으며, 다음 조각이 앞쪽 물리 영역에서 검색 창 안에 있는 경우를 대상으로 합니다. 카메라가 임의 순서로 클러스터를 할당한 경우 실패할 수 있습니다.
- **RAW/HEIC/MP3**: TIFF IFD 기반 RAW, ISO BMFF 기반 HEIC/AVIF, 프레임 파싱 기반 MP3 카빙을 구현했지만 실제 카메라 파일로 검증하지 못했습니다.
- **복구 임시 공간**: 시작 전에 카드 용량 + 최소 1GB(카드 용량의 5%, 최대 8GB) 작업 공간을 요구합니다. 가장 큰 영상 하나를 임시로 꺼내 디코딩하기 때문입니다.
- **암호**: UI 암호는 localhost HTTP 본문으로 서버에 전달되어 `sudo -S` 표준 입력으로만 전달됩니다. 디스크·메타데이터에는 저장하지 않습니다.
- **코드 서명**: ad-hoc 서명만 수행합니다. 다른 Mac으로 복사하면 Gatekeeper 경고가 나올 수 있습니다.

## 다음 사람이 먼저 할 일

1. GitHub에 push한 뒤 Actions의 `macOS Apple Silicon Build` 결과와 Summary 표를 확인합니다.
2. 실패한 단계가 있으면 `test-and-smoke-results` 아티팩트의 로그를 보고 코드나 워크플로를 고칩니다. 테스트 기준은 낮추지 않습니다.
3. 성공하면 `SD-Video-Rescue-macOS-arm64` 아티팩트의 zip을 Mac에서 풀어 실행하거나, 로컬에서 `bash scripts/build_app.sh`로 직접 빌드합니다.
4. 실제 테스트 SD 카드로 [TEST_CARD_CHECKLIST.md](TEST_CARD_CHECKLIST.md)를 따라 최종 확인합니다.
