# Phase 2 완료 조건 점검

세부 설계는 [Phase 2 설계](phase2-design.md)를 따른다. 아래의 자동화 근거는 해당 시나리오가 통과했다는 뜻이며, 모든 파일과 사용자 환경에서의 정확성을 보장하지 않는다. 현재 최종 완료로 판정하지 않는다.

| 완료 조건 | 현재 근거 | 남은 확인·제한 |
|---|---|---|
| 여러 파일을 탭으로 열고 이동 | `desktop/tests/test_tabs.py`: 독립 탭, 중복 열기, 읽기·편집 포커스의 탭 전환 및 별도 프로세스에서 한글·공백 경로 두 개로 시작해 각 내용을 읽는 검사. Windows 탐색기에서 테스트 파일 두 개를 선택해 portable exe 바로가기로 끌어 놓은 뒤 실제 창의 두 탭과 전환을 확인 | 합성 입력을 사용했으며 물리 입력과 장시간 사용은 검증 부족 |
| 새 문서 작성·편집 | `desktop/tests/test_edit_app.py`: 새 문서 편집, 닫기 취소 및 저장. Windows 창에서 합성 입력 후 다른 이름으로 저장하고 파일의 19바이트 내용을 확인 | 물리 키보드 입력은 미검증 |
| 기존 파일 편집 | `test_edit_app.py`, `test_encoded_ui.py`: UTF-8 및 비 UTF-8 편집·저장. Windows 창에서 별도 ASCII 파일에 합성 입력 후 저장 바이트 확인. 실제 할당 1 GiB UTF-16 반복 파일의 offscreen 편집·저장 전체 SHA-256 확인 | 일반 대용량 비 UTF-8 문서와 물리 키보드 입력은 미검증 |
| Undo/Redo | `test_editing.py`, `test_editable_native.py`, `test_csv_ui.py`와 Rust `edit_document` 테스트. Windows 창에서 합성 입력을 Ctrl+Z로 취소하고 Ctrl+Y로 복원한 뒤 저장 내용 확인 | 실제 IME 조합·복잡한 선택의 전체 경우는 미검증 |
| 안전한 저장 | `test_encoded_save.py`, `test_edit_app.py`, Rust 저장 테스트: 외부 변경, 취소, 쓰기 실패, 잠금, 임시 경로 재사용 | 최종 검사 후 외부 경합, Windows ACL·네트워크 파일 시스템의 보장은 제한됨 |
| 주요 인코딩 | `test_encoding.py`, `test_encoded_view.py`, `test_encoded_ui.py`: UTF-8/BOM, UTF-16 LE/BE, CP949, EUC-KR, ASCII. 한국어 인코딩의 긴 줄은 백그라운드 희소 체크포인트가 준비되면 문자 경계를 복구하고 다시 표시 | 추정 인코딩은 확정이 아니며 아직 스캔하지 않았거나 체크포인트 간격이 넓은 일부 위치는 경계 미확인으로 표시 |
| 인코딩·줄바꿈 변경 | `test_encoding.py`, `test_edit_app.py`, `test_encoded_ui.py`: 변환, 실패 보존, Undo 및 저장 | 실장치 IME와 외부 변경 경합의 모든 조합은 미검증 |
| CSV/TSV 표 보기 | `test_csv_records.py`, `test_csv_ui.py`: 따옴표·복수 줄·구분자·가상 페이지 | 먼 행은 순차적으로 읽고, 1 MiB 초과 레코드는 미리보기로 제한 |
| 지원 범위의 CSV 셀 편집·저장 | `test_csv_ui.py`: 편집·Undo·원본 인코딩 저장 | 긴 레코드, 잘못된 UTF-8 셀 등은 수정 제한 |
| 여러 문서와 창 관리 | `test_tabs.py`, `test_documents.py`: 독립 창, 중복 경로·하드 링크, 닫기와 저장 예약 | 별도 프로세스 간 모든 저장 경합은 보장하지 않음 |
| 대용량 열기·스크롤 성능 | [성능 기록](performance.md): 1 GiB sparse와 실제 할당 합성 파일, 줄바꿈 없는 1 GiB sparse 편집 끝 이동, 다중 탭·편집·저장, offscreen 휠 비교 | 단일 실행과 합성 데이터는 일반 파일·장치 성능을 대표하지 않음. 실제 모니터·물리 입력 미검증 |
| 글꼴 설정과 Ctrl+휠 확대·축소, 줄 번호 표시 전환 | `test_font_settings.py`(휠 누적·속도 제한, 글꼴·줄 번호 저장·재로드, 잘못된 값·읽을 수 없는 파일·쓰기 실패), `test_font_ui.py`(Ctrl+휠 비스크롤, 일반 휠 스크롤, 단축키·충돌, 모든 탭·새 탭·새 창 반영, 대화상자 적용·취소·기본값, 별도 프로세스 재실행 유지, 편집 화면 첫 줄·커서·바이트 유지, CSV 행 높이, 줄 번호 끄기 시 거터 미표시·재읽기 없음·메뉴 체크 동기화·편집 화면 클릭 위치 대응). `font_zoom_sparse_windows.py`로 1 GiB sparse 파일의 처음·긴 줄·끝에서 첫 표시 위치 유지와 재열기·재인덱싱 없음 확인. Windows 플랫폼(offscreen 아님)에서 Courier New 기본 글꼴, 확대 화면과 대화상자 렌더링 확인. 패키지 smoke test에 Ctrl+휠·설정 저장 포함 | Windows의 OS 수준 입력(SendInput)과 물리 휠(MX Master 3S 포함)은 미검증. Ctrl+Shift+=를 `Ctrl++`로 접는 동작은 실제 키 매퍼에서만 생겨 미검증. 사용자 정의 단축키 없음. 편집 화면의 200줄 상한으로 매우 작은 글꼴·높은 창에서 아래가 빌 수 있음 |
| 한국어 통일과 영어 모드 | `test_i18n.py`: 모든 `tr()`·`N_()` 원문의 영어 번역과 자리표시자 일치, 감싸지 않은 한국어 문자열 없음, 번역 대상 엔진 오류가 소스에 존재, 영어 모드 메뉴·상태 표시줄에 한글 없음, 한국어 모드 상태 표시줄에 bytes·indexed 없음, 한국어 Qt 우클릭 메뉴와 저장/저장 안 함/취소 버튼, 언어 선택 저장·재시작 안내, 별도 프로세스 재시작 시 저장된 언어 적용. 패키지 smoke test에 번들 `qtbase_ko.qm` 적용 확인 포함 | 언어 변경은 재시작 후 적용. 운영체제·Python 오류 문구와 목록에 없는 내부 오류는 원문 표시. 영어 번역 품질은 원어민 검토 없음. F12 지표 이름은 영어 |
| Windows exe 빌드 | `scripts/build-portable.ps1`과 `packaging/entry.py`의 일반·제한된 PATH offscreen smoke, 번들 내부 Python DLL·Rust 확장·PySide6 확인; 이전 중간 빌드에서 별도 ASCII 파일의 실제 창 편집·저장 확인 | 물리 입력, 다른 PC와 GitHub Actions 실행은 미검증 |

다른 이름 저장의 대상 경로 조회는 백그라운드에서 실행하고, 조회 중 취소와 덮어쓰기 확인을 지원한다. 현재 파일 인코딩 변환의 원본 신원 확인도 작업 스레드에서 수행한다. 지연된 조회 중 UI 타이머가 실행되는지, 취소 시 파일을 만들지 않는지 자동 테스트했다. 비어 있던 대상이 조회 직후 새로 만들어진 경우 저장을 거부하고 새 파일·원본·미저장 편집을 보존하는 UI 회귀 테스트도 추가했다. 덮어쓰기 확인 전후 대상 변경과 다른 탭 충돌도 회귀 테스트로 확인한다. 실제 느린 네트워크 파일 시스템의 검증은 별도로 필요하다.

2026-11-06 전체 pytest는 두 차례 `385 passed` 출력 후 종료 코드 1을 반환했다. CSV 테스트가 닫은 최상위 Qt 위젯의 지연 삭제를 처리한 뒤 재현 조합과 전체 테스트 모두 종료 코드 0으로 통과했다. 라이선스 수집 검사를 포함한 전체 결과는 398개 통과, Qt API 사용 중단 경고 3개다.

현재 작업 트리에서 `cargo test` 29개와 `cargo fmt --check`, `cargo clippy --all-targets`, `ruff check desktop scripts benchmarks`도 확인했다. Clippy는 오류 없이 끝났으며 기존 나머지 연산 두 곳에 `manual_is_multiple_of` 권고 경고를 출력했다.

기존 portable 출력에는 프로젝트 및 의존성 라이선스 파일이 없었다. 빌드 시 프로젝트 MIT, Python 라이선스, LGPL/GPL 원문, Cargo 의존성 라이선스와 버전 목록을 수집하도록 보완했다. Qt·Python에 포함된 모든 제3자 구성 요소의 고지와 정확한 소스 제공 방식은 공개 배포 전에 추가 확인이 필요하다.

2026-11-06 빌드에는 `libcrypto-3-x64.dll`, `libssl-3-x64.dll`, `libffi-8.dll`, `pyexpat.pyd`, `opengl32sw.dll`, Qt Core/Gui/Network/Svg/Widgets 및 이미지·플랫폼 플러그인이 포함된다. OpenSSL DLL 두 개는 빌드 Python의 DLL과 SHA-256이 같고 Python은 OpenSSL 3.5.9를 보고했다. 빌드는 이 일치 조건에서 Apache-2.0 원문과 버전 정보를 수집하며, 동봉 바이너리의 경로·해시 목록도 만든다. 이 목록은 SBOM이 아니다. 해당 Qt wheel에는 SPDX 파일이 없어 Qt와 Python 바이너리의 정확한 제3자 구성·버전·고지와 소스 대응은 여전히 검증되지 않았다.

기능별 세부 제한과 현재 구현은 [설계 문서](phase2-design.md), 측정 명령과 조건은 [벤치마크 안내](../benchmarks/README.md)를 따른다. 실제 Windows IME와 물리 입력, 다른 PC에서 포터블 폴더 실행과 일반 대용량 비 UTF-8/CSV 데이터 검증은 별도 근거가 필요하다.
