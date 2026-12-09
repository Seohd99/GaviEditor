<div align="center">
  <img src="icon.png" alt="gaviEditor icon" width="88" />
  <h1>gaviEditor</h1>
  <p><strong>Windows를 위한 빠르고 가벼운 오픈소스 대용량 텍스트·CSV 에디터</strong></p>
  <p>A fast, lightweight, open-source large text &amp; CSV editor for Windows, built with Rust and PySide6.</p>
  <p>
    <a href="https://github.com/Seohd99/GaviEditor/releases">
      <img src="https://img.shields.io/github/v/release/Seohd99/GaviEditor?include_prereleases&amp;label=Windows%20Download&amp;color=0f766e&amp;style=for-the-badge" alt="Windows Download" />
    </a>
    <a href="https://github.com/Seohd99/GaviEditor/actions/workflows/ci.yml">
      <img src="https://github.com/Seohd99/GaviEditor/actions/workflows/ci.yml/badge.svg" alt="Windows CI" />
    </a>
    <a href="LICENSE">
      <img src="https://img.shields.io/badge/License-MIT-blue.svg" alt="MIT License" />
    </a>
  </p>
  <p>
    <code>Windows x64</code> ·
    <code>Python 3.12+</code> ·
    <code>Rust (PyO3)</code> ·
    <code>PySide6 (LGPL-3.0)</code> ·
    <code>개인·기업·상업적 사용 무료</code>
  </p>
</div>

![gaviEditor 분할 화면 및 구문 강조](docs/images/overview-split.png)

**gaviEditor**는 수 기가바이트 규모의 로그·텍스트·CSV 파일을 통째로 메모리에 올리지 않고 빠르게 열고 편집하기 위해 만든 Windows 우선 데스크톱 에디터입니다. Rust 코어 엔진(`gavi_core`)과 PySide6 UI를 분리해, 화면에 필요한 범위만 제한된 청크로 읽고 렌더링합니다.

> 현재 **Phase 2 편집 기능**을 개발·검증 중입니다. 세부 완료 근거와 남은 확인 항목은 [Phase 2 점검표](docs/phase2-audit.md)에서 확인할 수 있습니다.

---

## 주요 특징

- **대용량 파일 중심 설계**: 파일 전체를 문자열이나 위젯 버퍼로 읽지 않고 64비트 바이트 오프셋, 상한 청크(최대 1 MiB), 백그라운드 희소 줄 인덱스(1,024줄 간격), Rust `piece tree` 편집 엔진을 사용합니다.
- **안전한 저장과 자동 복구**: 임시 파일에 청크 단위로 기록·동기화한 뒤 교체 저장하며, 파일 ID·크기·수정 시각으로 외부 변경과 타 창 충돌을 감지합니다. 편집 내용은 3초마다 원본을 복사하지 않는 메타데이터 목록으로 백업해, 종료·비정상 종료 후에도 세션과 미저장 편집을 복원합니다.
- **다양한 인코딩 및 줄바꿈 변환**: UTF-8(BOM), UTF-16 LE/BE, CP949, EUC-KR, ASCII를 지원하며, 읽기/편집 화면 모두에서 인코딩 지정 재열기와 줄바꿈(`LF` · `CRLF` · `CR`)·인코딩 변환 저장/내보내기를 제공합니다.
- **CSV / TSV 가상 표 보기**: 따옴표·복수 줄 레코드와 구분자 자동 감지를 지원합니다. 셀 단위 편집과 공용 Undo/Redo, 열 필터링(`정확히 일치` · `포함`), 대용량 디스크 병합 정렬(텍스트·64비트 정수), Excel 호환 복사, 1 MiB 초과 셀 페이지 상세 보기를 제공합니다.
- **개발·문서 작업 편의**: Rust 백그라운드 구문 강조(JS/TS/JSON/HTML/XML/CSS/Markdown, ≤ 4 MiB), Markdown 미리보기(≤ 1 MiB), 좌우 5:5 분할 화면, 창 간 탭 드래그 이동 및 새 창 분리, 사용자 세션별 단일 인스턴스 실행을 지원합니다.
- **맞춤형 인터페이스**: 4가지 테마(`스위스 틸`, `웜 알라바스터`, `스위스 코발트`, `그라파이트 다크`), 한국어/English UI 전환, 글꼴 설정(`Ctrl+휠` 확대/축소), 줄 번호 표시, 탭 너비(2/4/8칸) 설정을 제공합니다.

---

## 화면 미리보기

| CSV / TSV 가상 표 보기 | Markdown 미리보기 |
|---|---|
| ![CSV 가상 표 보기](docs/images/csv-table.png) | ![Markdown 미리보기](docs/images/markdown-preview.png) |

| 그라파이트 다크 테마 & 분할 화면 |
|---|
| ![그라파이트 다크 테마 분할 화면](docs/images/theme-dark.png) |

---

## 빠른 시작

### 0. 실행 파일 다운로드 (Windows)

Python이나 Rust 설치 없이 바로 사용하려면 [GitHub Releases](https://github.com/Seohd99/GaviEditor/releases)에서 아래 두 가지 방식 중 하나를 내려받으세요.

- **설치 파일 (추천, `gaviEditor-*-win64-setup.exe`)**: 시작 메뉴 등록, 선택적 바탕화면 아이콘, 탐색기 우클릭 **`gaviEditor로 열기`** 메뉴를 함께 설정합니다.
- **포터블 버전 (`gaviEditor-*-win64-portable.zip`)**: 원하는 폴더에 압축을 푼 뒤 `gaviEditor.exe`를 바로 실행합니다.

**무결성(SHA-256) 및 빌드 출처 검증**

모든 공식 릴리스는 `SHA256SUMS.txt`와 **GitHub Build Provenance Attestation**을 함께 제공합니다. PowerShell에서 다운로드한 파일이 공식 GitHub Actions 빌드와 일치하는지 바로 검증할 수 있습니다.

```powershell
# 1) SHA-256 해시 확인 (SHA256SUMS.txt 값과 비교)
Get-FileHash .\gaviEditor-v0.1.0-alpha.4-win64-setup.exe -Algorithm SHA256

# 2) GitHub 공식 빌드 출처 증명 확인 (GitHub CLI 필요)
gh attestation verify .\gaviEditor-v0.1.0-alpha.4-win64-setup.exe --repo Seohd99/GaviEditor
```

- 현재 **Alpha 프리릴리스** 단계의 미서명 실행 파일이므로 최초 실행 시 Windows SmartScreen("Windows의 PC 보호") 경고가 나타날 수 있습니다(`추가 정보 → 실행`).
- 향후 `winget` 패키지 등록용 매니페스트는 [scripts/generate_winget_manifests.py](scripts/generate_winget_manifests.py)로 생성할 수 있습니다.

### 1. 소스에서 실행 (개발/테스트)

Windows용 **Python 3.12 이상**이 필요합니다. 프로젝트에 `.venv`가 이미 준비되어 있다면 루트의 `실행.cmd`를 더블 클릭해 실행할 수 있습니다.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install PySide6 pytest
python -m pip install -e .\desktop
gavi-editor
```

**Rust 편집 확장(`gavi_core`) 빌드** (선택 사항 — 편집 모드·구문 강조·고속 인덱싱 사용 시 필요):

Rust stable, Cargo 및 Windows 빌드 도구(MSVC)를 준비한 뒤 가상환경에서 실행합니다. 확장이 없으면 읽기 전용 Python 대체 엔진이 자동 선택됩니다.

```powershell
python -m pip install maturin
maturin develop --manifest-path core/Cargo.toml --features extension-module
```

### 2. Windows Portable 빌드

Python이나 Rust가 없는 PC에서 폴더 복사만으로 실행할 수 있는 포터블 실행 파일(`dist/gaviEditor/gaviEditor.exe`)을 생성합니다.

```powershell
python -m pip install maturin PyInstaller PySide6
./scripts/build-portable.ps1 -Python python
```

- 기존 `dist/gaviEditor` 폴더가 있으면 덮어쓰지 않고 중단합니다.
- **셸 주의사항**: Git Bash처럼 `PATH`에 Git의 `mingw64\bin`이 포함된 셸에서 빌드하면 PyInstaller가 Python 런타임 대신 해당 폴더의 `libcrypto-3-x64.dll`·`libssl-3-x64.dll`을 묶을 수 있습니다. PowerShell에서 실행하거나 `PATH`에서 `mingw64`·`usr`을 제외하고 빌드하세요.
- 빌드 후 스크립트는 일반 환경과 제한된 `PATH` 환경에서 offscreen smoke test를 수행하며, `LICENSE.txt`, `THIRD_PARTY.md`, `licenses/`, `BUNDLED_BINARIES.sha256`을 함께 생성합니다. (공개 배포 전 Qt/Python 바이너리에 포함된 제3자 고지 및 소스 제공 요건은 별도 확인이 필요합니다.)

---

## 주요 단축키 및 실행 옵션

| 기능 | 단축키 / 동작 | 비고 |
|---|---|---|
| 파일 열기 / 새 문서 / 새 창 | `Ctrl+O` / `Ctrl+N` / `Ctrl+Shift+N` | `Ctrl+N`은 Rust 확장 필요 |
| 편집 모드 전환 / 저장 / 다른 이름 저장 | `Ctrl+E` / `Ctrl+S` / `Ctrl+Shift+S` | 파일 열기 방식 설정 가능 |
| 찾기 / 바꾸기 / 다음 찾기 | `Ctrl+F` / `Ctrl+H` / `F3` | UTF-8 텍스트 기준 대소문자 구분 |
| 처음 / 끝 / 바이트 오프셋 이동 | `Ctrl+Home` / `Ctrl+End` / `Ctrl+G` | 64비트 오프셋 이동 |
| 좌우 분할 / Markdown 미리보기 | `Ctrl+\` / `Ctrl+Shift+M` | 분할 화면 간 탭 드래그 가능 |
| 글꼴 확대·축소·초기화 | `Ctrl+휠`, `Ctrl++` / `Ctrl+-` / `Ctrl+0` | 6~72pt |
| 가로 스크롤 | `Shift+휠` (또는 틸트 휠·터치패드) | 텍스트·CSV·미리보기 공통 |
| 개발자 성능 표시 토글 | `F12` | 최근 Paint/읽기/렌더 계측 |

**명령줄 옵션 & 데이터 위치**

- `gavi-editor --new-window [파일...]` : 실행 중인 gaviEditor에 새 창을 열어 파일을 추가합니다.
- `gavi-editor --new-instance [파일...]` : 실행 중인 프로세스와 분리된 독립 인스턴스를 띄웁니다(제목에 `(독립 실행)` 표시).
- `--` 뒤의 인자는 모두 파일 경로로 처리합니다.
- 사용자 설정은 `%APPDATA%\GaviEditor\GaviEditor.ini`, 세션과 자동 백업은 `%LOCALAPPDATA%\GaviEditor\workspace\`에 저장됩니다. `GAVI_EDITOR_CONFIG_DIR` 환경 변수로 경로를 격리할 수 있습니다.

---

## 아키텍처 및 문서

```text
PySide6 UI (desktop/)  ──▶  문서·세션·표 모델  ──▶  PyO3 FFI  ──▶  Rust 코어 (core/gavi_core)
  - EditorWindow / Viewer      - 백그라운드 작업 큐     - GIL 해제     - 제한 청크 FileReader
  - EditCanvas / CsvTable      - 인코딩/백업/세션       - 비동기 취소   - Piece Tree (EditableDocument)
  - MarkdownPreview            - 4종 테마 & i18n                     - CSV 스캐너·외부 정렬·구문 분석
```

- [데스크톱 UI 상세 안내](desktop/README.md) — 화면·메뉴·표·테마·언어 동작 상세
- [초기 아키텍처 설계](docs/architecture.md) · [Phase 2 설계](docs/phase2-design.md) · [창·인스턴스·작업영역 설계](docs/window-workspace-design.md)
- [Phase 2 완료 조건 점검표](docs/phase2-audit.md) · [성능 측정 기록](docs/performance.md) · [로드맵](docs/roadmap.md)
- [벤치마크 및 데이터 생성기 안내](benchmarks/README.md) · [스크린샷 생성 스크립트](scripts/capture_screenshots.py)

---

## 테스트 및 개발 검증

프로젝트 루트에서 다음 명령으로 Rust/Python 테스트와 린트를 실행할 수 있습니다.

```powershell
cargo test --manifest-path core/Cargo.toml
cargo fmt --manifest-path core/Cargo.toml --check
cargo clippy --manifest-path core/Cargo.toml --all-targets
python -m pytest desktop/tests
ruff check desktop scripts benchmarks
```

선택적 데이터 생성 및 리더 측정(큰 파일은 명시적으로 요청할 때만 생성):

```powershell
python scripts/generate_data.py .\test-data --size 1MB
python benchmarks/measure_reader.py .\test-data\generated-1MB.txt
```

GitHub Actions 워크플로([Windows CI](.github/workflows/ci.yml), [Windows Portable Package](.github/workflows/portable.yml))가 구성되어 있으며, 저장소 공개 후 CI 실행 환경에서 최종 확인을 권장합니다.

---

## 현재 상태 및 알려진 제약

- **미검증 영역**: 현재 자동화 테스트와 벤치마크는 주로 Windows offscreen 환경 및 합성 데이터를 대상으로 수행했습니다. 실제 물리 키보드/마우스 휠(예: 고해상도 휠), 실제 Windows IME 조합, 네트워크 파일 시스템, 다른 PC에서의 포터블 실행, 그리고 10 GB 실파일 성능 목표는 추가 검증이 필요합니다.
- **인코딩 처리**: 읽기 모드의 자동 감지는 제한된 표본 기반 추정입니다. 비 UTF-8 파일(UTF-16 LE/BE, CP949, EUC-KR, ASCII)은 편집 시작 시 UTF-8 임시 파일로 변환하고 왕복 인코딩 가능 여부를 확인하므로 변환 시간과 임시 디스크 공간이 필요합니다. 모호한 파일은 보기 메뉴에서 인코딩을 수동 선택해야 합니다.
- **CSV / 구문 강조 / 미리보기 상한**: CSV 표 보기에서 레코드당 4,096개 필드, 단일 레코드 표 편집 상한은 1 MiB이며, 아직 읽지 않은 끝 행으로 즉시 점프하지 않고 순차 로딩합니다. 구문 강조는 4 MiB 이하 UTF-8 파일, Markdown 미리보기는 1 MiB 이하 파일에서 동작합니다.
- **편집 및 스크롤 특성**: 문자 이동은 grapheme cluster가 아닌 Unicode scalar 단위이며, 매우 긴 단일 줄은 1 MiB 조각 단위로 표시하고 읽기 모드 스크롤은 줄 번호가 아닌 바이트 기준입니다. 자동 들여쓰기/포매터는 제공하지 않습니다.

---

## 기여 및 라이선스

버그 제보, 개선 제안, Pull Request를 환영합니다. 참여 전 [기여 가이드(CONTRIBUTING.md)](CONTRIBUTING.md)를 확인해 주세요.

- **개인·기업·상업적 사용 무료**: gaviEditor 소스 코드와 배포본은 [MIT License](LICENSE)를 따르므로 개인, 회사, 상업적 환경에서도 비용이나 별도 계약 없이 자유롭게 사용·수정·배포할 수 있습니다.
- **Qt / PySide6 (LGPL-3.0) 준수**: UI에 사용하는 Qt 모듈(`QtCore`, `QtGui`, `QtWidgets`, `QtNetwork`)은 모두 LGPL-3.0 대상이며, 포터블 빌드는 `--onedir` 동적 링크 방식을 유지해 `LICENSE.txt`, `THIRD_PARTY.md`, `licenses/` 원문과 소스 링크를 함께 동봉합니다.
