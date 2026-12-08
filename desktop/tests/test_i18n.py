import ast
import json
import os
import re
import string
import subprocess
import sys
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gavi_desktop import font_settings as fs
from gavi_desktop import i18n
from gavi_desktop.i18n_en import EN
from gavi_desktop.i18n_ko_errors import ERRORS_KO
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QLineEdit, QMessageBox

SOURCE = Path(__file__).resolve().parents[1] / "src" / "gavi_desktop"
CORE = Path(__file__).resolve().parents[2] / "core" / "src"
HANGUL = re.compile("[\uac00-\ud7a3]")
# Intentionally untranslated: glyph samples for the preview and layout metrics.
ALLOWED_UNWRAPPED = {("font_dialog.py", "PREVIEW_TEXT"), ("text_geometry.py", "_METRICS_SAMPLE"),
                     ("edit_canvas.py", "_WIDE_SAMPLE")}


def app():
    return QApplication.instance() or QApplication([])


def source_modules():
    for path in sorted(SOURCE.glob("*.py")):
        if not path.name.startswith("i18n"):
            yield path, ast.parse(path.read_text(encoding="utf-8-sig"))


def parents_of(tree):
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    return parents


def translation_keys():
    keys = {}
    for path, tree in source_modules():
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("tr", "N_")
                    and node.args and isinstance(node.args[0], ast.Constant)):
                keys.setdefault(node.args[0].value, path.name)
    return keys


def fields(text):
    return {name for _, name, _, _ in string.Formatter().parse(text) if name}


def test_every_source_string_has_english_text_with_same_placeholders():
    keys = translation_keys()
    missing = sorted(key for key in keys if key not in EN)
    assert not missing, missing
    for key in keys:
        assert fields(EN[key]) == fields(key), key
        assert not HANGUL.search(EN[key]), key


def test_catalog_has_no_unused_entries():
    assert not sorted(set(EN) - set(translation_keys()))


def test_korean_ui_text_is_never_hardcoded():
    found = []
    for path, tree in source_modules():
        parents = parents_of(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr) and any(
                    isinstance(v, ast.Constant) and HANGUL.search(str(v.value)) for v in node.values):
                found.append(f"{path.name}:{node.lineno} f-string")
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str) and HANGUL.search(node.value)):
                continue
            parent = parents.get(node)
            if isinstance(parent, (ast.Expr, ast.JoinedStr)):
                continue
            if isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name) and parent.func.id in ("tr", "N_"):
                continue
            if (isinstance(parent, ast.Assign) and len(parent.targets) == 1 and isinstance(parent.targets[0], ast.Name)
                    and (path.name, parent.targets[0].id) in ALLOWED_UNWRAPPED):
                continue
            found.append(f"{path.name}:{node.lineno}")
    assert not found


def test_known_engine_errors_still_exist_in_sources():
    text = "\n".join(path.read_text(encoding="utf-8-sig") for path in [*SOURCE.glob("*.py"), *CORE.glob("*.rs")]
                     if not path.name.startswith("i18n"))
    assert not sorted(message for message in ERRORS_KO if f'"{message}"' not in text)


def test_tr_and_error_text_follow_language(monkeypatch):
    assert i18n.tr("저장") == "저장"
    assert i18n.tr("{size}바이트", size="1,024") == "1,024바이트"
    assert i18n.tr("없는 문장") == "없는 문장"
    assert i18n.error_text(OSError("file changed during indexing")) == "인덱싱 중 파일이 외부에서 변경되었습니다."
    assert i18n.error_text("[WinError 5] something") == "[WinError 5] something"
    i18n.set_language("en")
    assert i18n.tr("저장") == "Save"
    assert i18n.tr("{size}바이트", size="1,024") == "1,024 bytes"
    assert i18n.tr("없는 문장") == "없는 문장"
    assert i18n.error_text("file changed during indexing") == "file changed during indexing"
    assert i18n.error_text("검색이 취소되었습니다.") == "Search was cancelled."
    assert (i18n.error_text("저장은 완료했지만 임시 파일을 정리하지 못했습니다: C:\\x.tmp: denied") ==
            "Saved, but the temporary file could not be cleaned up: C:\\x.tmp: denied")
    with pytest.raises(ValueError):
        i18n.set_language("fr")


def test_language_preference_persists_and_rejects_invalid_values():
    app()
    settings = fs.FontSettings()
    assert settings.language() == "ko"
    assert settings.set_language("en")
    assert settings.flush()
    assert fs.FontSettings().language() == "en"
    path = Path(os.environ[fs.CONFIG_DIR_ENV]) / "GaviEditor.ini"
    path.write_text("[view]\nlanguage=klingon\n", encoding="utf-8")
    broken = fs.FontSettings()
    assert broken.language() == "ko" and broken.load_problems == ("language",)


def test_korean_qt_strings_and_discard_wording():
    application = app()
    try:
        assert i18n.install_qt_translations(application, "ko")
        editor = QLineEdit()
        menu = editor.createStandardContextMenu()
        texts = [action.text().split("\t")[0] for action in menu.actions() if action.text()]
        assert any("잘라내기" in text for text in texts) and any("붙여넣기" in text for text in texts)
        menu.deleteLater()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Discard |
                                   QDialogButtonBox.StandardButton.Cancel)
        assert sorted(button.text() for button in buttons.buttons()) == sorted(["저장", "저장 안 함", "취소"])
        i18n.install_qt_translations(application, "en")
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Discard |
                                   QDialogButtonBox.StandardButton.Cancel)
        assert sorted(button.text() for button in buttons.buttons()) == sorted(["Save", "Don't Save", "Cancel"])
    finally:
        i18n.remove_qt_translations(application)


def visible_texts(window):
    texts = [action.text() for action in window.findChildren(QAction) if action.text()]
    texts += [action.text() for action in window.menuBar().actions()]
    return texts


@pytest.mark.parametrize(
    ("language", "menu_text", "about_text"),
    [
        (
            "ko",
            "gaviEditor 정보",
            (
                "gaviEditor\n"
                "대용량 텍스트 편집기\n\n"
                "라이선스: MIT License (개인·기업·상업적 사용 가능)\n"
                "GUI: PySide6 / Qt (LGPL-3.0, 동적 링크)\n"
                "제3자 라이선스 정보는 설치 폴더의 THIRD_PARTY.md 및 licenses/를 참고하세요."
            ),
        ),
        (
            "en",
            "About gaviEditor",
            (
                "gaviEditor\n"
                "Large text editor\n\n"
                "License: MIT License (free for personal and commercial use)\n"
                "GUI: PySide6 / Qt (LGPL-3.0, dynamically linked)\n"
                "See THIRD_PARTY.md and licenses/ in the application folder for third-party notices."
            ),
        ),
    ],
)
def test_product_name_in_window_and_about(language, menu_text, about_text, monkeypatch):
    app()
    from gavi_desktop.app import EditorWindow

    i18n.set_language(language)
    dialogs = []
    monkeypatch.setattr(QMessageBox, "about", lambda *args: dialogs.append(args[1:]))
    window = EditorWindow()
    try:
        assert window.windowTitle() == "gaviEditor"
        assert menu_text in visible_texts(window)
        window.show_about()
        assert dialogs == [("gaviEditor", about_text)]
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)


def test_english_mode_builds_english_menus_and_status(tmp_path):
    application = app()
    from gavi_desktop.app import EditorWindow

    i18n.set_language("en")
    path = tmp_path / "english.txt"
    path.write_bytes(b"alpha\nbeta\n")
    window = EditorWindow()
    window.show()
    try:
        texts = visible_texts(window)
        assert "File" in texts and "Format" in texts and "Show Line Numbers" in texts
        assert [text for text in texts if HANGUL.search(text)] == [i18n.LANGUAGES["ko"]]
        window.open_file(path)
        deadline = time.monotonic() + 5
        pane = None
        while time.monotonic() < deadline:
            application.processEvents()
            pane = window.tabs.currentWidget()
            if pane is not None and pane.first_page and "indexed" in pane.statusBar().currentMessage():
                break
            time.sleep(0.005)
        message = pane.statusBar().currentMessage()
        assert "bytes" in message and "lines indexed" in message
        assert not HANGUL.search(message)
        assert not HANGUL.search(pane._view_newline_label.text())
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


def test_korean_mode_status_has_no_english_words(tmp_path):
    application = app()
    from gavi_desktop.app import EditorWindow

    path = tmp_path / "korean.txt"
    path.write_bytes(b"alpha\nbeta\n")
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        deadline = time.monotonic() + 5
        pane = None
        while time.monotonic() < deadline:
            application.processEvents()
            pane = window.tabs.currentWidget()
            if pane is not None and pane.first_page and "인덱싱 완료" in pane.statusBar().currentMessage():
                break
            time.sleep(0.005)
        message = pane.statusBar().currentMessage()
        assert "바이트" in message and "인덱싱 완료" in message
        assert "bytes" not in message and "indexed" not in message
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


def test_language_menu_saves_choice_and_asks_for_restart(monkeypatch):
    app()
    from gavi_desktop.app import EditorWindow

    notices = []
    monkeypatch.setattr(QMessageBox, "information", lambda *args: notices.append(args[2]))
    window = EditorWindow()
    try:
        assert window.language_actions["ko"].isChecked()
        window.language_actions["en"].trigger()
        assert fs.font_settings().language() == "en"
        assert fs.FontSettings().language() == "en"
        assert notices == [i18n.RESTART_NOTICE]
        assert window.language_actions["en"].isChecked()
        assert i18n.language() == "ko"
        window.language_actions["ko"].trigger()
        assert len(notices) == 1
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)


def test_saved_language_applies_on_next_start(tmp_path):
    config = Path(os.environ[fs.CONFIG_DIR_ENV])
    config.mkdir(parents=True, exist_ok=True)
    (config / "GaviEditor.ini").write_text("[view]\nlanguage=en\n", encoding="utf-8")
    script = r'''
import json
import sys
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QLineEdit
from gavi_desktop import app

original = app.EditorWindow
class TestWindow(original):
    def show(self):
        super().show()
        QTimer.singleShot(50, self.report)

    def report(self):
        try:
            editor = QLineEdit()
            menu = editor.createStandardContextMenu()
            print(json.dumps({"menus": [a.text() for a in self.menuBar().actions()],
                              "context": [a.text() for a in menu.actions() if a.text()]}), flush=True)
        finally:
            self.close()

app.EditorWindow = TestWindow
sys.exit(app.main())
'''
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(SOURCE.parent), env.get("PYTHONPATH"))))
    for language, expected_menu, expected_context in (("en", "File", "Cu&t"), ("ko", "파일", "잘라내기")):
        (config / "GaviEditor.ini").write_text(f"[view]\nlanguage={language}\n", encoding="utf-8")
        result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True,
                                text=True, encoding="utf-8", timeout=30, check=False)
        assert result.returncode == 0, result.stderr
        report = json.loads(result.stdout.strip().splitlines()[-1])
        assert report["menus"][0] == expected_menu
        assert any(expected_context in text for text in report["context"]), report["context"]
