# gaviEditor

Windows x64를 우선 지원하는 오픈소스 대용량 텍스트 에디터입니다. Phase 2 편집 기능을 개발 중입니다. PySide6 화면은 제한된 청크에서 표시할 부분만 그립니다. Rust 확장이 없을 때는 Python 읽기 엔진을 사용합니다.

완료 조건별 테스트 근거와 남은 검증은 [Phase 2 점검표](docs/phase2-audit.md)에서 확인할 수 있습니다.

## 준비 및 실행

현재 프로젝트에 준비된 가상환경이 있으면 `실행.cmd`를 더블 클릭해 시작합니다. 다른 환경에서 설치하려면 Windows용 Python 3.12 이상을 준비하고 다음 명령을 실행합니다. Rust 확장 빌드는 선택 사항이며 Rust stable, Cargo 및 Windows 빌드 도구(MSVC)가 필요합니다.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install PySide6 pytest
python -m pip install -e .\desktop
gavi-editor
```

Rust 확장을 사용하려면 가상환경에서 `python -m pip install maturin` 후 `maturin develop --manifest-path core/Cargo.toml --features extension-module`을 실행합니다. Rust 확장이 없으면 Python 대체 엔진이 자동 선택됩니다.

## Windows Portable 빌드

Windows x64의 Python 3.12 이상, Rust stable/Cargo와 MSVC 빌드 도구가 필요합니다. 프로젝트 루트에서 다음을 실행합니다.

```powershell
python -m pip install maturin PyInstaller PySide6
./scripts/build-portable.ps1 -Python python
```

빌드 스크립트는 Rust 확장을 새로 빌드해 PySide6와 함께 포함하고 `dist/gaviEditor/gaviEditor.exe`와 필요한 런타임을 생성합니다. **`dist/gaviEditor` 폴더 전체**를 복사하면 Python이나 Rust 설치 없이 실행하는 것을 목표로 합니다. 같은 경로에 기존 출력이 있으면 삭제하거나 덮어쓰지 않고 중단합니다. 완성된 프로그램에서 파일 열기 대화상자나 창으로 여러 파일을 끌어다 놓을 수 있습니다. 탐색기에서 여러 파일을 선택해 실행 파일 또는 실행 파일의 바로가기에 끌어 놓는 방법도 지원합니다.

빌드 후에는 일반 환경과 별도 작업 디렉터리의 제한된 PATH 환경에서 offscreen smoke test를 실행합니다. 제한된 환경에서는 Python 관련 환경 변수를 제거하고 Python DLL, Rust 확장 및 PySide6가 번들 안에서 로드되는지도 확인합니다. 이는 다른 PC에서의 실행을 대신하지 않습니다.

빌드 폴더에는 프로젝트 `LICENSE.txt`, 수집된 제3자 라이선스 정보 `THIRD_PARTY.md`, `licenses/`, 번들 DLL·확장 해시 목록 `BUNDLED_BINARIES.sha256`도 포함됩니다. 해시 목록은 SBOM이 아닙니다. Qt와 Python 바이너리에 들어간 제3자 구성 요소의 고지와 소스 제공은 공개 배포 전 추가 확인이 필요합니다.

Windows에서 Phase 2 중간 빌드를 별도 이름으로 생성하고, 실행 파일의 offscreen 읽기 줄 번호·줄바꿈 형식, CSV 열기·셀 상세 보기·편집·저장, UTF-16 편집·저장·덮어쓰기, 읽기 화면의 현재 파일 인코딩·줄바꿈 변환 및 편집 문서 줄바꿈·인코딩 변환과 Undo·Redo·저장, UTF-8 BOM 편집, 큰 텍스트 편집·복사·Undo, 줄바꿈 삽입과 합성 IME 조합·교체 smoke test를 통과했습니다. 빌드 폴더는 `dist/gaviEditorPhase2-binary-inventory-20261106`입니다. 실제 Windows 창에서 새 문서에 합성 입력 후 Undo·Redo와 다른 이름 저장을 실행하고 저장 바이트를 확인했습니다. 별도 ASCII 테스트 파일도 편집·저장했습니다. 물리 키보드 입력은 검증하지 않았습니다. 이 검사는 Phase 2 전체 기능 검증을 뜻하지 않습니다. 다른 PC에서의 실행과 [Windows 패키징 워크플로](.github/workflows/portable.yml)의 실행 결과도 아직 확인하지 못했습니다.

글꼴 설정과 줄 번호 표시 전환을 포함한 최신 빌드는 `dist/gaviEditorView-20261109`입니다. 일반·제한된 PATH smoke test에 Ctrl+휠 확대와 임시 폴더 설정 저장 검사가 추가되었고 둘 다 통과했습니다. 실제 Windows 창에서 저장된 설정(Consolas 20pt, 줄 번호 끔)을 읽어 표시하고 정상 종료하는 것을 확인했습니다. 실제 마우스 휠과 키보드 입력은 검증하지 않았습니다.

파일 메뉴 또는 `Ctrl+O`로 여러 파일을 탭으로 열고 `Ctrl+W`, `Ctrl+Tab`, `Ctrl+Shift+Tab`으로 탭을 닫거나 전환합니다. 같은 파일을 다시 열면 다른 창을 포함해 기존 탭으로 이동합니다. `Ctrl+Shift+N`으로 새 창을 엽니다. Rust 편집 확장이 있으면 `Ctrl+N`으로 편집 가능한 빈 문서를 만들고, 기존 파일은 `Ctrl+E`로 편집 모드에 들어갑니다. `Ctrl+S`와 `Ctrl+Shift+S`로 저장합니다. `Ctrl+Home`, `Ctrl+End`, `Ctrl+G`로 처음, 끝, 바이트 오프셋에 이동합니다. 자세한 화면 설명은 [desktop 안내](desktop/README.md)를 참고하세요.

서식 메뉴의 `글꼴 설정…`에서 글꼴, 크기(6~72pt), 굵게·기울임꼴을 미리 보고 적용·취소하거나 기본값으로 되돌릴 수 있습니다. `Ctrl+마우스 휠`, `Ctrl++`(또는 `Ctrl+=`, 키패드 `+`), `Ctrl+-`로 글자 크기를 1pt씩 바꾸고 `Ctrl+0`으로 기본 크기(Windows 기본 Courier New 9pt)로 되돌립니다. 글꼴은 열린 모든 탭과 창, 새 문서와 새로 여는 파일에 함께 적용되며 파일 내용은 바꾸지 않습니다. 보기 메뉴의 `줄 번호 표시`로 읽기·편집 화면의 줄 번호를 켜고 끌 수 있으며, 모든 탭과 창에 함께 적용됩니다. 설정은 사용자별 `%APPDATA%\GaviEditor\GaviEditor.ini`에 저장되고, 파일이 없거나 손상되면 기본값(글꼴은 기존 글꼴, 줄 번호는 표시)을 사용합니다. 개발·테스트에서는 환경 변수 `GAVI_EDITOR_CONFIG_DIR`로 설정 폴더를 바꿀 수 있습니다.

`F12`를 누르면 개발자용 성능 표시가 켜지거나 꺼집니다. Paint count는 최근 1초 동안 Qt의 paint 이벤트 횟수이며 실제 모니터 FPS가 아닙니다. 편집 모드에서 측정하지 않는 조회·캐시 항목은 미측정으로 표시합니다.

## 검증 및 측정

```powershell
cargo test --manifest-path core/Cargo.toml
cargo fmt --manifest-path core/Cargo.toml --check
cargo clippy --manifest-path core/Cargo.toml --all-targets
python -m pytest desktop/tests
ruff check desktop scripts benchmarks
python scripts/generate_data.py .\test-data --size 1MB
python benchmarks/measure_reader.py .\test-data\generated-1MB.txt
```

큰 파일은 명시적으로 요청할 때만 생성합니다. 생성기와 벤치마크의 옵션 및 측정 범위는 [벤치마크 안내](benchmarks/README.md)를 참고하세요. [Windows CI](.github/workflows/ci.yml)는 Rust 테스트와 Python 테스트를 수행하도록 구성했으나 이 환경에서 실행 여부는 확인하지 못했습니다.

## 현재 제약

- 읽기 모드는 UTF-8, UTF-16 LE/BE, CP949, EUC-KR, ASCII를 지원하며 보기 메뉴에서 인코딩을 수동으로 바꾸어 다시 열 수 있습니다. 자동 감지는 표본 기반 추정이므로 상태 표시줄의 결과를 확인해야 합니다. 매우 긴 CP949/EUC-KR 줄에서는 주변의 안전한 문자 또는 백그라운드 희소 체크포인트로 경계를 보정합니다. 체크포인트가 아직 없거나 너무 먼 위치에서는 상태 표시줄에 `문자 경계 미확인`이 표시되며 일부 문자가 잘못 보일 수 있습니다.
- 편집은 Rust 확장이 필요합니다. UTF-16 LE/BE, CP949, EUC-KR 및 ASCII는 편집 시작 시 파일을 UTF-8 임시 파일로 전체 변환해 원본 바이트로 정확히 복원되는지 확인한 뒤 편집하며, 같은 인코딩과 BOM으로 저장합니다. 변환은 취소할 수 있지만 시간이 걸리고 임시 디스크 공간이 필요합니다. 한국어 인코딩 등 감지가 모호한 경우 보기 메뉴에서 원본 인코딩을 수동 선택해야 합니다. UTF-8과 한국어 인코딩이 모두 가능한 비ASCII 표본도 수동 UTF-8 선택이 필요합니다. 저장할 수 없는 문자나 잘못된 입력은 오류를 표시하고 원본 교체를 중단합니다. 상태 표시줄의 편집 바이트 위치는 변환된 UTF-8 기준입니다. 다른 인코딩·BOM·줄바꿈의 새 사본도 저장할 수 있습니다. 다른 이름 저장에서 기존 파일을 선택하면 확인 후 덮어쓰며, 확인한 대상이 저장 전에 바뀌거나 다른 문서에서 열려 있으면 중단합니다. 최종 확인 후 교체 사이의 경합은 완전히 차단하지 못합니다.
- 읽기 화면에서는 도구 메뉴에서 현재 파일의 인코딩·BOM·줄바꿈을 확인 후 변환할 수 있습니다. 임시 파일에 변환을 완료한 후 원본 변경 여부를 검사하고 교체하며, 성공하면 지정한 인코딩으로 다시 엽니다. 편집 화면에서는 별도 메뉴로 현재 편집 내용을 선택한 인코딩과 BOM으로 저장하고 기존 Undo/Redo를 유지합니다. 줄바꿈 변환은 도구 메뉴에서 별도로 적용합니다. 아직 경로가 없는 새 문서는 먼저 저장해야 합니다.
- 파일 저장이 진행 중이면 새 파일 열기는 파일 소유권 확인을 위해 저장 완료까지 기다릴 수 있습니다. 이미 열린 다른 문서로 전환할 수 있으며, 열기를 기다리는 빈 창은 닫을 수 있습니다. 저장 중인 문서의 탭은 작업이 끝난 뒤 닫을 수 있습니다.
- 편집 중에는 도구 메뉴에서 줄바꿈을 LF, CRLF 또는 CR로 변환할 수 있습니다. 변환 결과는 저장 전 편집 내용이며 하나의 Undo/Redo로 되돌릴 수 있습니다. 변환 후 커서와 선택은 문서 처음으로 이동합니다. 전체 문서를 UTF-8 임시 파일과 편집 추가 저장소에 순차적으로 기록하므로 디스크 공간과 시간이 필요합니다. 잘못된 UTF-8은 변환하지 않습니다.
- Enter는 전체 줄바꿈 형식이 확정된 경우 그 형식을 사용합니다. 혼합 형식이거나 아직 확인되지 않았을 때는 커서 주변 최대 약 128 KiB에서 가장 가까운 줄바꿈을 따르며, 주변에 없으면 CRLF를 사용합니다.
- 보기 메뉴에서 CSV/TSV 표 보기와 구분자 자동 감지를 사용할 수 있습니다. 첫 레코드는 머리글로 취급하며 셀 변경은 편집 이력에 반영됩니다. 1 MiB를 넘는 논리 레코드는 앞부분을 표시하고 수정하지 않으며 선택한 셀 전체는 페이지별로 볼 수 있습니다. 레코드당 4,096개 필드가 상한입니다. 행은 순차적으로 불러오므로 아직 읽지 않은 끝 위치로 스크롤바를 즉시 이동할 수 없습니다.
- 편집 모드의 스크롤·긴 줄·IME 입력과 실제 화면 성능은 추가 검증이 필요합니다. 문자 이동은 grapheme cluster가 아니라 Unicode scalar 단위입니다. 큰 붙여넣기는 임시 디스크 공간이 필요하며 클립보드 텍스트 자체는 메모리에 들어옵니다. 붙여넣기 완료 후 임시 파일을 정리하지 못하면 편집과 Undo를 유지하고 경로와 함께 경고합니다. 텍스트 복사는 UTF-8 기준 64 MiB까지 지원합니다.
- IME의 주변 텍스트 조회와 제한된 교체 요청을 지원합니다. 교체의 상대 시작과 길이는 각각 UTF-16 코드 단위 4,096개 이내이며 읽어 온 주변 범위를 벗어나거나 오래된 revision, 문자·CRLF 중간 경계 및 잘못된 UTF-8 주변은 거부합니다. 주변 텍스트 조회는 현재 화면 줄 일부에 한정됩니다. preedit의 텍스트 서식과 커서를 표시하지만 조합 표시는 최대 4,096자이고 여러 화면 줄에 걸친 선택의 미리보기는 완전하게 합치지 않습니다. 실제 Windows IME 조합은 검증하지 않았습니다.
- 읽기와 편집 화면의 줄 번호 및 편집 커서 줄·열은 백그라운드에서 계산하므로 큰 파일의 먼 위치에서는 표시가 늦어질 수 있습니다. 줄바꿈 형식도 백그라운드에서 전체 문서를 확인하며, 확인이 끝나기 전에는 진행 중 또는 표본임을 표시합니다.
- 매우 긴 줄은 제한된 범위만 표시하며, 스크롤은 정확한 줄 번호가 아닌 바이트 기준입니다.
- 편집 문서는 가능한 경우 파일 ID와 크기·수정 시각을 확인하지만, 마지막 검사 직후의 경합이나 동일 파일의 시각을 복원한 변경을 모두 감지하지는 못합니다. 네트워크 파일 시스템의 동작은 검증하지 않았습니다.
- Python 대체 엔진은 대용량 인덱싱이 느릴 수 있습니다. 1 GiB sparse 파일의 열기와 끝 이동은 offscreen에서 확인했으나 일반 대용량 파일 및 10GB 성능 목표는 검증되지 않았습니다. [설계](docs/architecture.md), [성능](docs/performance.md), [로드맵](docs/roadmap.md)을 참고하세요.

라이선스는 [MIT](LICENSE)입니다.
