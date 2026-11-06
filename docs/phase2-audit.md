# Phase 2 완료 조건 점검

세부 설계는 [Phase 2 설계](phase2-design.md)를 따른다. 아래의 자동화 근거는 해당 시나리오가 통과했다는 뜻이며, 모든 파일과 사용자 환경에서의 정확성을 보장하지 않는다. 현재 최종 완료로 판정하지 않는다.

| 완료 조건 | 현재 근거 | 남은 확인·제한 |
|---|---|---|
| 여러 파일을 탭으로 열고 이동 | `desktop/tests/test_tabs.py`: 독립 탭, 중복 열기 및 읽기·편집 포커스의 탭 전환 | 실제 Windows 입력과 장시간 사용 검증 부족 |
| 새 문서 작성·편집 | `desktop/tests/test_edit_app.py`: 새 문서 편집, 닫기 취소 및 저장. Windows 창에서 합성 입력으로 새 문서 작성·수정 표시 확인 | 실제 창에서 새 문서의 다른 이름 저장은 대화상자 자동화 실패로 미검증 |
| 기존 파일 편집 | `test_edit_app.py`, `test_encoded_ui.py`: UTF-8 및 비 UTF-8 편집·저장. Windows 창에서 별도 ASCII 파일에 합성 입력 후 저장 바이트 확인. 실제 할당 1 GiB UTF-16 반복 파일의 offscreen 편집·저장 전체 SHA-256 확인 | 일반 대용량 비 UTF-8 문서와 물리 키보드 입력은 미검증 |
| Undo/Redo | `test_editing.py`, `test_editable_native.py`, `test_csv_ui.py`와 Rust `edit_document` 테스트 | 실제 IME 조합·복잡한 선택의 전체 경우는 미검증 |
| 안전한 저장 | `test_encoded_save.py`, `test_edit_app.py`, Rust 저장 테스트: 외부 변경, 취소, 쓰기 실패, 잠금, 임시 경로 재사용 | 최종 검사 후 외부 경합, Windows ACL·네트워크 파일 시스템의 보장은 제한됨 |
| 주요 인코딩 | `test_encoding.py`, `test_encoded_view.py`, `test_encoded_ui.py`: UTF-8/BOM, UTF-16 LE/BE, CP949, EUC-KR, ASCII | 추정 인코딩은 확정이 아니며 긴 한국어 줄의 일부 위치는 경계 미확인으로 표시 |
| 인코딩·줄바꿈 변경 | `test_encoding.py`, `test_edit_app.py`, `test_encoded_ui.py`: 변환, 실패 보존, Undo 및 저장 | 실장치 IME와 외부 변경 경합의 모든 조합은 미검증 |
| CSV/TSV 표 보기 | `test_csv_records.py`, `test_csv_ui.py`: 따옴표·복수 줄·구분자·가상 페이지 | 먼 행은 순차적으로 읽고, 1 MiB 초과 레코드는 미리보기로 제한 |
| 지원 범위의 CSV 셀 편집·저장 | `test_csv_ui.py`: 편집·Undo·원본 인코딩 저장 | 긴 레코드, 잘못된 UTF-8 셀 등은 수정 제한 |
| 여러 문서와 창 관리 | `test_tabs.py`, `test_documents.py`: 독립 창, 중복 경로·하드 링크, 닫기와 저장 예약 | 별도 프로세스 간 모든 저장 경합은 보장하지 않음 |
| 대용량 열기·스크롤 성능 | [성능 기록](performance.md): 1 GiB sparse와 실제 할당 합성 파일, 다중 탭·편집·저장, offscreen 휠 비교 | 단일 실행과 합성 데이터는 일반 파일·장치 성능을 대표하지 않음. 실제 모니터·물리 입력 미검증 |
| Windows exe 빌드 | `scripts/build-portable.ps1`과 `packaging/entry.py`의 offscreen smoke; 현재 중간 빌드에서 별도 ASCII 파일의 실제 창 편집·저장 확인 | 물리 입력, 다른 PC와 GitHub Actions 실행은 미검증 |

기능별 세부 제한과 현재 구현은 [설계 문서](phase2-design.md), 측정 명령과 조건은 [벤치마크 안내](../benchmarks/README.md)를 따른다. 실제 Windows IME와 물리 입력, 실제 창의 새 문서 다른 이름 저장 및 Undo·Redo, 다른 PC에서 포터블 폴더 실행과 일반 대용량 비 UTF-8/CSV 데이터 검증은 별도 근거가 필요하다.
