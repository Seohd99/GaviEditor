# gaviEditor 기여 가이드

gaviEditor에 관심을 가져 주셔서 감사합니다. 버그 제보, 문서 개선, 기능 제안 및 Pull Request를 환영합니다.

## 이슈 제보

문제를 제보할 때 아래 정보를 함께 적어 주시면 원인 파악이 빠릅니다.

- 운영체제 및 실행 방식 (소스 실행 또는 Portable 빌드, Python/Rust 버전)
- 대상 파일 크기, 인코딩, 줄바꿈 형식(민감한 파일 내용 대신 재현용 샘플/생성 스크립트 권장)
- 재현 절차, 기대 동작과 실제 동작(오류 메시지 또는 스크린샷)

## 개발 환경 준비

Windows x64에서 Python 3.12 이상, Rust stable/Cargo 및 MSVC 빌드 도구를 권장합니다.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install PySide6 pytest ruff maturin
python -m pip install -e .\desktop
maturin develop --manifest-path core/Cargo.toml --features extension-module
```

## 설계 및 구현 원칙

- **대용량 안전성**: 파일 전체를 문자열, Qt 위젯, 메모리 버퍼에 올리지 않습니다. 64비트 바이트 오프셋과 상한이 있는 청크(기본 1 MiB)를 유지하고, 장시간 I/O·인덱싱은 백그라운드 작업으로 취소·오류를 처리합니다.
- **원본 보호**: 원본 파일은 읽기 전용으로 열고, 저장이나 변환은 임시 파일에 기록·동기화한 뒤 외부 변경 검사를 거쳐 교체합니다.
- **설정 격리**: 테스트, 벤치마크, 스크린샷 생성 도구는 반드시 `GAVI_EDITOR_CONFIG_DIR` 환경 변수로 임시 설정 폴더를 지정해 사용자 설정을 건드리지 않도록 합니다.
- **다국어(i18n) 규칙**: 화면에 보이는 한국어 문자열은 `gavi_desktop.i18n.tr()`(또는 라벨 저장용 `N_()`)로 감싸고, `desktop/src/gavi_desktop/i18n_en.py`에 영어 번역을 함께 추가합니다. 사용자에게 노출될 수 있는 내부/엔진 영어 오류는 `i18n_ko_errors.py`에 등록하고 `error_text(exc)`로 변환합니다. `desktop/tests/test_i18n.py`가 누락 여부를 자동 검사합니다.
- **식별자 및 문서 언어**: 코드와 식별자는 영어를 사용하고, 사용자 문서와 설계 기록은 한국어를 기본으로 합니다. 외부 라이브러리를 추가할 때는 라이선스 호환성을 확인합니다.

## Pull Request 전 확인

변경 내용에 해당하는 검사를 실행하고 통과 여부를 PR에 함께 적어 주세요.

```powershell
cargo test --manifest-path core/Cargo.toml
cargo fmt --manifest-path core/Cargo.toml --check
cargo clippy --manifest-path core/Cargo.toml --all-targets
python -m pytest desktop/tests
ruff check desktop scripts benchmarks
```

스크롤·렌더링 성능을 변경했다면 `benchmarks/scroll_latency.py`로 동일 조건 전후 수치를 비교하고, offscreen 측정과 실제 장치 확인 여부를 구분해 기록해 주세요.
