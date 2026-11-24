# 테스트 데이터와 엔진 측정

Windows에서 sparse 파일을 사용하는 1 GiB 논리 크기 열기·끝 이동 검사는 `.\.venv\Scripts\python.exe benchmarks/sparse_open_windows.py`로 실행한다. 파일의 대부분은 sparse 구간이며 생성한 임시 파일은 실행 후 제거한다. 일반 저장장치 처리량이나 실제 화면 지연을 측정하는 도구는 아니다.

`.\.venv\Scripts\python.exe benchmarks/materialized_windows.py --size-mib 1024 --edit-save`는 크기를 명시해 반복 UTF-8 데이터로 실제 파일을 만들고 offscreen 열기·끝 이동과 수정 후 저장을 측정한다. sparse 속성과 Windows 파일 할당 크기를 기록하며 원본과 저장 임시 파일을 합쳐 약 2 GiB의 여유 공간이 필요하다. 입력과 임시 파일은 측정 종료 후 제거한다. 생성 직후 반복 데이터의 캐시·압축·시스템 부하는 통제하지 않으며 실제 화면이나 모든 저장장치의 성능을 뜻하지 않는다.

같은 도구의 `--multi-tab`은 1 GiB sparse 파일 세 개를 탭으로 열어 프로세스 최대 working set을 기록한다. `--edit-save`는 1 GiB 문서를 수정해 저장하므로 임시로 약 1 GiB를 실제로 기록한다. 충분한 여유 공간이 있을 때만 명시적으로 실행하며, 두 옵션은 동시에 사용할 수 없다.

`python benchmarks/materialized_windows.py --size-mib 128 --multi-tab`은 지정 크기의 실제 할당 파일 세 개를 생성해 서로 다른 내용과 탭별 스크롤 위치를 확인한다. 최소 세 파일 크기에 128 MiB를 더한 여유 공간이 필요하며 테스트가 끝나면 임시 파일을 정리한다. 인덱스 진행 상태와 프로세스 최대 working set을 기록한다.

`--multi-tab-edit-save`는 세 탭 중 첫 파일을 한 바이트 수정해 전체 저장하고 다른 두 파일의 앞부분·크기와 둘째 탭 위치를 검사한다. 저장 중 UI 타이머 실행 횟수도 기록한다. 저장 임시 파일까지 파일 크기 네 배에 128 MiB를 더한 여유 공간이 필요하다. 다른 파일의 전체 내용이나 실제 표시 지연을 검사하지는 않는다.

Python 3.12 이상과 빌드된 `gavi_core` Python 모듈을 사용한다. 생성기는 표준 라이브러리만 필요하다. 다음 명령은 저장소 루트에서 실행한다.

```powershell
python scripts/generate_data.py .\test-data
python scripts/generate_data.py .\test-data --size 1MB
python scripts/generate_data.py .\test-data --size 100MB
python scripts/generate_data.py .\test-data --size 1GB
python scripts/generate_data.py .\test-data --size 10GB
python benchmarks/measure_reader.py .\test-data\generated-1MB.txt --reads 100 --read-size 4096 --seed 0
```

기본 실행은 빈 파일, 줄바꿈 없는 UTF-8, 혼합 줄바꿈, 잘못된 UTF-8, 약 1MiB의 긴 줄만 만든다. 크기 옵션은 각각 1, 100, 1024, 10240 MiB를 명시적으로 생성하며 UTF-8과 혼합 줄바꿈을 포함한다. 기존 파일은 덮어쓰지 않으며 파일 생성 실패 시 부분 파일이 남을 수 있다. 충분한 디스크 공간을 확인한 뒤 별도 디렉터리를 지정한다.

측정은 별도 Python 프로세스에서 파일 열기, 첫 바이트 범위 읽기, 재현 가능한 난수 오프셋 읽기의 중앙값과 p95, 프로세스 최대 RSS(Windows에서는 peak working set)를 JSON으로 출력한다. 메모리에는 Python 및 모듈 자체가 포함된다. 이는 GUI 최초 표시 시간이나 전체 시스템 캐시 사용량이 아니다. OS 캐시, 저장장치, 백그라운드 부하에 따라 수치가 달라지므로 환경과 반복 조건을 함께 기록한다. 파일 크기, 읽기 길이와 횟수, seed가 결과에 포함된다.

## Offscreen 스크롤 계측

프로젝트 루트에서 PySide6가 설치된 Python으로 실행한다.

```powershell
.\.venv\Scripts\python.exe benchmarks/scroll_latency.py --events 100 --index complete
.\.venv\Scripts\python.exe benchmarks/scroll_latency.py --events 100 --index concurrent
```

임시 파일에 LF 포함 80바이트의 ASCII 줄 50,000개(4,000,000바이트)를 만들고 삭제한다. `--lines`, `--line-bytes`, `--events`, `--interval-ms`로 조건을 조절한다. `complete`는 인덱스 완료 후 시작하며 `concurrent`는 첫 paint 후 바로 시작하므로 실제 시작 시 인덱스가 이미 완료될 수 있다. JSON에 시작과 종료 시 인덱스 상태, 실제 엔진과 native 경로, viewport 및 최종 오프셋을 기록한다. 접근 가능한 build/portable-*/native, dist의 native 확장을 차례로 찾으며 없으면 Python fallback을 명시한다.

`wheel_send_event_handler_ms`는 동기 `sendEvent` 호출 시간이다. `paint_to_paint_interval_ms`는 실제 발생한 paint 사이의 간격으로 이벤트 간격, 비동기 처리와 마지막 이벤트 후 완료 대기 시간이 섞인다. paint는 이벤트마다 발생하지 않으며 이 두 지표는 입력부터 디스플레이 표시까지의 지연이 아니다. offscreen에서는 화면 표시와 compositor 성능을 측정하지 않으며 OS 캐시는 통제하지 않는다. 평균과 최근접 순위 P95/P99 및 표본 수를 출력하므로 같은 조건을 여러 번 실행하여 비교한다.

`paint_handler_ms`는 paint 이벤트 처리 시간이다. `oldest_input_to_next_paint_ms`는 마지막 paint 후 입력 중 가장 오래된 입력부터 다음 paint까지의 경과로, 각 입력이 실제로 반영된 시점이나 디스플레이 표시 지연은 아니다. `--native-path`로 사용할 확장을 지정할 수 있고, `--baseline-exe`는 이전 PyInstaller 실행 파일에서 앱 코드를 읽어 동일 계측기로 비교한다. 측정 결과와 조건은 [성능 문서](../docs/performance.md)에 기록한다.

2026-11-05 수정 전 단일 baseline: Windows 11, Python 3.12.15, PySide6 6.12.0, native Rust, viewport 984×659, 인덱스 완료, 20ms 간격 wheel 100회. 동기 이벤트 처리 평균 3.854ms, P95 15.931ms, P99 18.517ms; paint 42회 사이 41개 간격 평균 148.824ms, P95 249.084ms, P99 270.925ms. 이벤트 전달 총 5987ms, 최종 오프셋 24000. 단일 실행이며 시스템 부하와 캐시에 따라 변동한다.

### 합성 wheel 기준치 재현

```powershell
.\.venv\Scripts\python.exe benchmarks/scroll_latency.py --events 100 --interval-ms 20 --index complete --native-path dist/gaviEditor/_internal/gavi_core/gavi_core.pyd
.\.venv\Scripts\python.exe benchmarks/scroll_latency.py --events 100 --interval-ms 1 --index complete --native-path dist/gaviEditor/_internal/gavi_core/gavi_core.pyd
```

`baseline_slow.json`, `baseline_fast.json`은 2026-11-05 Windows offscreen 단일 실행 결과이며 앱·모델과 native 바이너리의 SHA-256을 포함한다. `_initial` 파일은 계측기 확장 전 1차 측정이다. `input_interval_ms`는 실제 합성 이벤트 전송 간격이며 요청한 QTimer 간격과 다를 수 있다. 마지막 입력 직후의 누적 줄과 진행 중 요청, 이후 대기 시간 및 paint 횟수를 기록한다. 대기 종료는 추적 중인 wheel 요청과 누적 줄이 없고 이벤트 루프를 한 번 처리했음을 뜻하며 화면 표시 완료를 뜻하지 않는다. 모두 합성 입력이므로 물리 마우스나 실제 디스플레이의 지연이 아니다. 각 입력에 대응하는 화면 표시 시점은 식별하지 못한다.

편집 canvas를 측정하려면 편집 API를 포함해 새로 빌드한 native 확장을 지정한다.

```powershell
.\.venv\Scripts\python.exe benchmarks/scroll_latency.py --edit --events 100 --interval-ms 20 --index complete --native-path .venv/Lib/site-packages/gavi_core/gavi_core.pyd
```

`--edit`은 입력 전 읽기 인덱스를 기다린 뒤 편집 모드로 전환한다. 편집 canvas와 controller 및 페이지 코드의 SHA-256을 출력한다. 편집 모듈이 포함된 portable exe는 `--edit --baseline-exe 경로`로 이전 Python 코드를 비교할 수 있다. 이 경우 exe의 SHA-256을 기록하며 개별 Python 파일 해시는 출력하지 않는다. 편집 모듈이 없는 이전 exe는 사용할 수 없다.

`--edit --utf16`은 BOM이 있는 UTF-16 LE 합성 파일을 만든 뒤 임시 UTF-8 문서로 변환한 편집 화면을 측정한다. 측정은 변환 완료 후 시작하므로 변환 시간이나 임시 디스크 사용량은 포함하지 않는다. 결과의 편집 오프셋은 UTF-8 기준이다.

Windows에서 `python benchmarks/encoded_sparse_windows.py --size-mib 1024`는 1 GiB UTF-16 sparse 원본의 편집 준비와 전체 저장을 offscreen으로 측정한다. 크기는 반드시 명시해야 하며, 임시 스냅샷과 전체 저장 출력에 충분한 디스크 공간이 필요하다. sparse 원본과 통제하지 않은 캐시를 사용하므로 실제 파일이나 저장장치 성능을 대표하지 않는다.

같은 명령에 `--materialized --verify-full`을 추가하면 반복 한글을 포함한 실제 할당 UTF-16 LE 파일을 생성하고, 저장된 전체 파일의 SHA-256을 삽입 결과와 비교한다. 파일 크기의 네 배에 128 MiB를 더한 여유 공간을 미리 확인한다. 합성 데이터와 통제하지 않은 파일 캐시를 사용하며 타이머 실행 횟수는 실제 화면 지연을 뜻하지 않는다.

가상 CSV 표의 합성 휠은 `--csv`로 측정한다. `--csv-original-wheel`은 현재 표 모델에서 Qt 기본 휠 처리를 사용해 입력 누적 방식과 비교하는 옵션이며 과거 실행 파일을 재현하는 것은 아니다. 표의 최종 오프셋 단위는 바이트가 아니라 행이다.

`--cp949`는 한국어 CP949 합성 파일의 읽기 스크롤을 측정한다. `--baseline-exe`와 함께 이전 portable 코드와 비교할 수 있다.

`--edit --utf8-korean`은 반복 한글로 구성한 UTF-8 편집 스크롤을 측정한다. 이 옵션은 UTF-8을 수동 선택하며 `--lines`, `--line-bytes`, `--events`, `--interval-ms`와 함께 사용한다. 동일한 native 확장과 `--baseline-exe`를 지정해 이전 portable 코드와 비교할 수 있다.

`--csv` 측정은 스크롤이 가라앉은 뒤 최상단 행의 두 필드를 생성한 데이터와 대조하고, 알려진 행 수와 캐시 크기도 JSON에 기록한다. 행마다 같은 값을 생성하므로 이 검사는 행 위치의 정확성까지 보장하지 않는다.

`python benchmarks/csv_allocated_windows.py --size-mib 1024`는 실제 할당된 따옴표·복수 줄 CSV의 첫 셀을 표에서 수정해 저장하고 결과 전체 SHA-256을 대조한다. 크기는 명시해야 하고 원본과 임시 저장을 위한 디스크 공간이 필요하다. 저장 중 UI 타이머 간격을 기록하며 `--trace-stalls`는 진단용 스레드 스택을 출력한다. 반복 합성 데이터이므로 일반 CSV와 물리 입력 지연을 대표하지 않는다.

`python benchmarks/csv_filter_windows.py --size-mib 1024`는 실제 할당 CSV를 열고 상태 열을 offscreen 표 보기에서 정확히 일치 조건으로 필터링한다. `3072`, `5120`으로 각각 3 GiB, 5 GiB를 측정한다. 최적화 빌드한 Rust 확장을 사용하며 첫 결과가 인덱스에 들어온 시간과 첫 셀 로딩 시간, 전체 필터 시간, 프로세스 최대 working set, 결과 위치 파일 크기를 기록한다. 헤더와 따옴표 안의 쉼표·줄바꿈이 포함된 합성 파일에서 결과 행 수와 끝쪽 원본 위치를 대조한다. 원본과 인덱스는 임시 디스크에 생성한다.

`python benchmarks/long_line_sparse_windows.py`는 Windows에서 줄바꿈이 없는 논리 크기 1 GiB sparse 파일을 열고 편집 모드의 끝 이동과 끝부분 입력을 확인한다. 저장은 하지 않으며 대부분이 sparse NUL인 합성 파일과 offscreen 측정은 실제 대용량 텍스트나 물리 입력 성능을 대표하지 않는다.

`python benchmarks/font_zoom_sparse_windows.py`는 Windows에서 논리 크기 1 GiB sparse 파일을 읽기 화면으로 열고, 처음·중간의 긴 NUL 줄·끝에서 Ctrl+휠 합성 입력으로 글꼴을 6단계 키웠다가 줄인다. 단계마다 첫 표시 오프셋과 첫 줄이 유지되는지, 다시 읽은 줄 수가 화면 높이와 맞는지 확인하고 파일 재열기와 인덱스 재시작이 없음을 검사한다. 글꼴 변경부터 다시 읽은 페이지 표시까지의 시간을 기록하며, 이는 화면 표시 지연이 아니다. 설정은 임시 폴더를 사용하고 sparse 파일은 측정 후 삭제한다.

`python benchmarks/syntax_preview_cost.py`는 아직 제공하지 않는 구문 강조와 Markdown 미리보기의 후보 방식을 크기별로 비교한다. 합성 JS·HTML·Markdown 파일을 임시 폴더에 만들고, 경우마다 별도 프로세스에서 Pygments 전체 분석, `QPlainTextEdit` 전체 로드(선택적으로 Python 정규식 `QSyntaxHighlighter`), `QTextBrowser`의 `setMarkdown` 배치, 화면 영역의 단색 `QStaticText`와 색 `QTextLayout` paint를 측정해 JSON으로 출력한다. 기본 크기는 `--sizes 0.25,1,4,16`(MiB), 반복은 `--repeat 3`이며 16 MiB Markdown 미리보기는 약 1.5 GiB working set을 사용한다. `--cases`로 측정 항목을 고른다. `full_spans`는 파일 전체의 줄별 색 구간 배열 생성을, `process_spans`는 같은 작업을 spawn한 프로세스에서 실행해 받아오기까지를 측정한다. `scroll_bg`는 `scroll_latency.py`의 읽기 화면 휠 스크롤을 백그라운드 분석 없음·같은 프로세스 스레드·별도 프로세스(`--scroll-modes`) 조건에서 비교하며 `--native-path`를 함께 지정한다. 설정은 임시 폴더를 사용한다.

`scroll_latency.py --syntax-js`는 같은 크기의 JavaScript 파일(`input.js`)을 열고, 네이티브 구문 강조가 끝난 뒤 스크롤을 측정한다. `--edit`과 함께 쓰면 편집 화면의 색이 현재 revision에 맞춰진 뒤 측정한다. 새 네이티브 모듈이 필요하므로 `--native-path .venv/Lib/site-packages/gavi_core/gavi_core.pyd`처럼 강조 기능이 있는 모듈을 지정한다. 결과의 `workload.syntax_js_spans`는 색 구간 수다.
