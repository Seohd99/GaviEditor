"""Capture real offscreen application screenshots for README.md."""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DESKTOP_SRC = ROOT / "desktop" / "src"
OUT_DIR = ROOT / "docs" / "images"

SAMPLE_TS = """\
// gaviEditor 대용량 파일 리더 설정 예시
import { openChunkedReader, type ReadBudget } from "./chunk_reader";

export interface EditorViewport {
  readonly offsetBytes: number;
  readonly visibleLines: number;
  readonly encoding: "utf-8" | "utf-16le" | "cp949";
}

const DEFAULT_BUDGET: ReadBudget = {
  maxChunkBytes: 1024 * 1024, // 최대 1 MiB 청크 읽기
  sparseStepLines: 1024,
};

export async function previewRegion(
  filePath: string,
  viewport: EditorViewport,
): Promise<string[]> {
  const reader = await openChunkedReader(filePath, DEFAULT_BUDGET);
  try {
    const lines = await reader.readLines(
      viewport.offsetBytes,
      viewport.visibleLines,
      viewport.encoding,
    );
    return lines.map((line, index) => `${index + 1}: ${line}`);
  } finally {
    await reader.close();
  }
}
"""

SAMPLE_MD = """\
# gaviEditor v0.1 릴리스 노트

Windows에서 수 기가바이트 규모의 텍스트·로그·CSV 파일을
빠르게 열고 편집하기 위한 경량 데스크톱 에디터입니다.

> 파일을 통째로 메모리에 올리지 않고 **64비트 오프셋**과
> **1 MiB 상한 청크** 단위로 읽고 그립니다.

## 주요 기능 요약

- **편집 및 안전 저장**: Rust `piece tree` 편집, Undo/Redo,
  임시 파일 교체 저장 및 3초 주기 자동 백업
- **인코딩 & 줄바꿈**: UTF-8(BOM), UTF-16 LE/BE, CP949,
  EUC-KR, ASCII 및 LF/CRLF/CR 변환
- **가상 CSV/TSV 표**: 따옴표·복수 줄 레코드, 열 필터링,
  디스크 병합 정렬, Excel 호환 복사

## 지원 모드 비교

| 모드 | 대상 크기 | 주요 용도 |
|---|---|---|
| 텍스트 읽기/편집 | 대용량 파일 중심 | 오프셋 탐색, 구문 강조(≤ 4 MiB) |
| 표 보기 (CSV/TSV) | 다중 행·열 데이터 | 열 필터, 정렬, 셀 단위 수정 |
| Markdown 미리보기 | ≤ 1 MiB 문서 | 서식 적용된 읽기 전용 문서 확인 |

```json
{
  "editor": "gaviEditor",
  "chunkLimitMiB": 1,
  "themes": ["teal", "warm", "cobalt", "dark"]
}
```
"""

SAMPLE_CSV = """\
주문번호,지역,카테고리,상품명,수량,상태
ORD-2026-0001,서울,개발도구,"gaviEditor Pro 라이선스 (오픈소스 후원)",2,완료
ORD-2026-0002,부산,스토리지,NVMe SSD 2TB 대용량 작업용,1,배송중
ORD-2026-0003,대전,주변기기,저소음 기계식 키보드 (한글 각인),3,완료
ORD-2026-0004,인천,모니터,"32인치 4K IPS 고해상도 디스플레이",1,검수중
ORD-2026-0005,대구,네트워크,10GbE 유선 랜 어댑터,4,완료
ORD-2026-0006,광주,주변기기,정밀 스크롤 무선 마우스,2,완료
ORD-2026-0007,수원,도서,"대용량 데이터 처리와 시스템 프로그래밍",5,배송중
ORD-2026-0008,제주,스토리지,외장형 SSD 4TB (USB-C),1,완료
ORD-2026-0009,성남,개발도구,Rust 크로스 컴파일 가이드북,2,완료
ORD-2026-0010,창원,주변기기,알루미늄 모니터 스탠드,1,대기
ORD-2026-0011,청주,네트워크,Wi-Fi 7 듀얼밴드 공유기,2,완료
ORD-2026-0012,전주,모니터,27인치 QHD 서브 모니터,1,완료
ORD-2026-0013,서울,소프트웨어,"UTF-8 / CP949 로그 분석 스크립트 팩",3,완료
ORD-2026-0014,용인,스토리지,엔터프라이즈 HDD 16TB,2,배송중
ORD-2026-0015,고양,주변기기,인체공학 팜레스트,4,완료
ORD-2026-0016,천안,개발도구,PySide6 UI 아키텍처 레퍼런스,1,완료
ORD-2026-0017,김해,네트워크,CAT.8 차폐 패치 케이블 3m,6,완료
ORD-2026-0018,포항,스토리지,M.2 방열판 알루미늄 히트싱크,3,대기
ORD-2026-0019,춘천,모니터,모니터 암 싱글 가스 스프링,2,완료
ORD-2026-0020,세종,소프트웨어,대용량 CSV 검증 유틸리티,1,완료
"""

SAMPLE_JSON = """\
{
  "application": "gaviEditor",
  "version": "0.1.0",
  "platform": "windows-x64",
  "engine": {
    "core": "rust-pyo3",
    "maxReadChunkBytes": 1048576,
    "sparseIndexIntervalLines": 1024,
    "backupIntervalSeconds": 3
  },
  "features": {
    "encodings": ["UTF-8", "UTF-16 LE", "UTF-16 BE", "CP949", "EUC-KR", "ASCII"],
    "syntaxHighlighting": ["js", "ts", "json", "html", "xml", "css", "markdown"],
    "themes": ["스위스 틸", "웜 알라바스터", "스위스 코발트", "그라파이트 다크"],
    "splitView": true,
    "csvVirtualTable": true,
    "markdownPreview": true
  },
  "status": "ready"
}
"""


def _pump(app, ms=120):
    deadline = time.monotonic() + ms / 1000.0
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.015)
    app.processEvents()


def _wait_until(app, predicate, timeout_s=8.0, description="condition"):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(0.02)
    raise TimeoutError(f"Timed out waiting for: {description}")


def _session_for_path(window, path):
    target = Path(path).resolve()
    for tabs in (window.tabs, window.split_tabs):
        for index in range(tabs.count()):
            session = tabs.widget(index)
            if session is not None and session.path is not None and Path(session.path).resolve() == target:
                return tabs, session
    return None, None


def _session_has_syntax(session):
    if session is None:
        return False
    widget = session.edit_canvas if session.edit_canvas is not None and not session.edit_canvas.isHidden() else session.viewer
    return widget is not None and getattr(widget, "_syntax", None) is not None


def _session_text_ready(session):
    if session is None:
        return False
    if session.edit_canvas is not None and not session.edit_canvas.isHidden():
        return session.edit_controller is not None and session._edit_loaded
    return session.reader is not None


def main():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    if sys.platform == "win32":
        win_dir = os.environ.get("SystemRoot", r"C:\Windows")
        os.environ.setdefault("QT_QPA_FONTDIR", str(Path(win_dir) / "Fonts"))

    if str(DESKTOP_SRC) not in sys.path:
        sys.path.insert(0, str(DESKTOP_SRC))

    OUT_DIR.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="gavi-screenshots-") as tmp_root:
        tmp = Path(tmp_root)
        cfg_dir = tmp / "config"
        cfg_dir.mkdir()
        os.environ["GAVI_EDITOR_CONFIG_DIR"] = str(cfg_dir)

        docs_dir = tmp / "samples"
        docs_dir.mkdir()
        ts_path = docs_dir / "server_config.ts"
        md_path = docs_dir / "release_notes.md"
        csv_path = docs_dir / "sales_2026.csv"
        json_path = docs_dir / "app_log.json"

        ts_path.write_text(SAMPLE_TS, encoding="utf-8")
        md_path.write_text(SAMPLE_MD, encoding="utf-8")
        csv_path.write_text(SAMPLE_CSV, encoding="utf-8")
        json_path.write_text(SAMPLE_JSON, encoding="utf-8")

        from gavi_desktop import app as editor_app
        from gavi_desktop.font_settings import font_settings
        from gavi_desktop.i18n import install_qt_translations, set_language
        from gavi_desktop.theme import apply_application_theme, get_theme
        from PySide6.QtGui import QFont
        from PySide6.QtWidgets import QApplication

        qt_app = QApplication.instance() or QApplication(sys.argv)
        set_language("ko")
        install_qt_translations(qt_app)

        settings = font_settings()
        settings.set_font(QFont("Malgun Gothic", 10))
        settings.set_line_numbers(True)
        settings.set_theme("teal")
        apply_application_theme(get_theme("teal"))

        workspace = editor_app.Workspace(standalone=False)
        window = editor_app.EditorWindow(workspace)
        window.resize(1180, 720)
        window.show()
        _pump(qt_app, 150)

        try:
            import gavi_core  # noqa: F401
            open_mode = "edit"
        except ImportError:
            open_mode = "read"

        # 1) Split view with TypeScript (left) and Markdown (right) + JSON tab
        for path in (ts_path, json_path, md_path):
            window.open_file(str(path), mode=open_mode)
            _wait_until(
                qt_app,
                lambda p=path: _session_text_ready(_session_for_path(window, p)[1]),
                description=f"open {path.name}",
            )

        _wait_until(
            qt_app,
            lambda: _session_has_syntax(_session_for_path(window, ts_path)[1])
            and _session_has_syntax(_session_for_path(window, md_path)[1]),
            description="syntax highlighting for ts and md",
        )

        window.set_split(True)
        window.equalize_split()
        tabs_ts, sess_ts = _session_for_path(window, ts_path)
        tabs_md, sess_md = _session_for_path(window, md_path)
        if tabs_ts is not window.tabs:
            window._move_session(sess_ts, window.tabs)
        if tabs_md is not window.split_tabs:
            window._move_session(sess_md, window.split_tabs)
        window.tabs.setCurrentWidget(sess_ts)
        window.split_tabs.setCurrentWidget(sess_md)
        window._set_active_tabs(window.tabs)
        _pump(qt_app, 250)
        window.grab().save(str(OUT_DIR / "overview-split.png"))

        # 2) CSV virtual table view
        window.set_split(False)
        window.open_file(str(csv_path), mode=open_mode)
        _wait_until(
            qt_app,
            lambda: _session_text_ready(_session_for_path(window, csv_path)[1]),
            description="open sales_2026.csv",
        )
        tabs_csv, sess_csv = _session_for_path(window, csv_path)
        tabs_csv.setCurrentWidget(sess_csv)
        window._set_active_tabs(tabs_csv)
        _pump(qt_app, 100)
        window._table_current(b"auto")
        _wait_until(
            qt_app,
            lambda: sess_csv.csv_view is not None
            and sess_csv.csv_model is not None
            and sess_csv.csv_model.rowCount() >= 20,
            description="csv table population",
        )
        sess_csv.csv_view.resizeColumnsToContents()
        for col in range(sess_csv.csv_model.columnCount()):
            w = sess_csv.csv_view.columnWidth(col)
            sess_csv.csv_view.setColumnWidth(col, min(max(w + 36, 110), 380))
        sess_csv.csv_view.horizontalHeader().setStretchLastSection(True)
        _pump(qt_app, 200)
        window.grab().save(str(OUT_DIR / "csv-table.png"))

        # 3) Markdown preview
        tabs_md, sess_md = _session_for_path(window, md_path)
        tabs_md.setCurrentWidget(sess_md)
        window._set_active_tabs(tabs_md)
        _pump(qt_app, 100)
        # Small Markdown files may already be in preview when the tab opens.
        if not sess_md.markdown_preview_active():
            window.toggle_markdown_current()
        _wait_until(
            qt_app,
            lambda: sess_md._markdown_view is not None and sess_md._markdown_view.isVisible(),
            description="markdown preview visible",
        )
        # Include the final code block without clipping the sample.
        previous_size = window.size()
        window.resize(window.width(), 840)
        _pump(qt_app, 250)
        window.grab().save(str(OUT_DIR / "markdown-preview.png"))
        window.resize(previous_size)

        # 4) Dark theme ("dark" / 그라파이트 다크) in split view
        window.toggle_markdown_current()
        _wait_until(
            qt_app,
            lambda: not sess_md.markdown_preview_active(),
            description="markdown preview closed",
        )
        window.choose_theme("dark")
        window.set_split(True)
        window.equalize_split()
        tabs_ts, sess_ts = _session_for_path(window, ts_path)
        tabs_json, sess_json = _session_for_path(window, json_path)
        if tabs_ts is not window.tabs:
            window._move_session(sess_ts, window.tabs)
        if tabs_json is not window.split_tabs:
            window._move_session(sess_json, window.split_tabs)
        window.tabs.setCurrentWidget(sess_ts)
        window.split_tabs.setCurrentWidget(sess_json)
        window._set_active_tabs(window.tabs)
        _wait_until(
            qt_app,
            lambda: _session_has_syntax(sess_ts) and _session_has_syntax(sess_json),
            description="syntax highlighting in dark theme",
        )
        _pump(qt_app, 250)
        window.grab().save(str(OUT_DIR / "theme-dark.png"))

        # Clean shutdown matching app.run()
        window.close()
        _pump(qt_app, 100)
        for editor in {window, *window.workspace.windows}:
            editor._registration_pool.shutdown(wait=True, cancel_futures=True)
            for session in editor._retired:
                session.pool.shutdown(wait=True, cancel_futures=True)
                if session.edit_controller is not None:
                    session.edit_controller.wait()
                for controller in session._retired_edit_controllers:
                    controller.wait()
        settings.discard_pending_save()

    print("Saved screenshots to:", OUT_DIR)


if __name__ == "__main__":
    main()
