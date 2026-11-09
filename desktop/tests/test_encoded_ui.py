import codecs
import errno
import os
import sys
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

core = pytest.importorskip("gavi_core")
from gavi_desktop.app import EditorWindow


def wait_for(app, predicate):
    deadline = time.monotonic() + 5
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert predicate()


@pytest.mark.parametrize("encoding,bom", [
    ("utf-16-le", codecs.BOM_UTF16_LE), ("utf-16-be", codecs.BOM_UTF16_BE),
    ("cp949", b""), ("euc-kr", b""),
])
def test_open_and_seek_encoded_file(tmp_path, monkeypatch, encoding, bom):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "source.txt"
    raw = bom + "처음\r\n둘째\r끝\n".encode(encoding)
    path.write_bytes(raw)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        assert pane.viewer.lines == ("처음", "둘째", "끝")
        expected = len(bom + "처음\r\n".encode(encoding))
        pane.seek(expected)
        wait_for(app, lambda: pane.viewer.offset == expected)
        assert pane.viewer.lines[0] == "둘째"
        assert "BOM" in pane._encoding_label if bom else "추정" in pane._encoding_label
        assert path.read_bytes() == raw
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


def test_manual_reopen_and_modified_edit_protection(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "source.txt"
    path.write_bytes("한글\n".encode("cp949"))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        assert pane.viewer.lines == ("한글",)
        monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: ("EUC-KR", True))
        window.reopen_encoding_current()
        wait_for(app, lambda: pane.first_page and pane.reader.view_encoding == "euc-kr")
        assert pane.viewer.lines == ("한글",)
        assert "수동" in pane._encoding_label
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


@pytest.mark.parametrize("encoding,bom,manual", [
    ("utf-16-le", codecs.BOM_UTF16_LE, None),
    ("utf-16-be", codecs.BOM_UTF16_BE, None),
    ("cp949", b"", "CP949"),
    ("euc-kr", b"", "EUC-KR"),
])
def test_encoded_edit_save_undo_and_snapshot_cleanup(tmp_path, monkeypatch, encoding, bom, manual):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "encoded.txt"
    original = bom + "한글\r\n끝".encode(encoding)
    path.write_bytes(original)
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    controller = None
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        if manual:
            monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: (manual, True))
            window.reopen_encoding_current()
            wait_for(app, lambda: pane.first_page and pane.reader.view_encoding == encoding and pane.reader.manual_encoding)
        assert pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas is not None and pane.edit_canvas.isEnabled())
        assert not errors
        assert pane.edit_canvas.page.lines[0].text == "한글"
        assert encoding.upper() in pane._edit_encoding_label
        controller = pane.edit_controller
        snapshot_path = controller._session.document.snapshot.path
        pane._edit_command("insert", "추가")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert path.read_bytes() == original
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == bom + "추가한글\r\n끝".encode(encoding)
        window._edit_current("undo")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == original
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()
        if controller is not None:
            controller.wait()
            assert not snapshot_path.exists()


def test_encoded_edit_cancel_removes_temporary_file(tmp_path, monkeypatch):
    from gavi_desktop import encoded_snapshot

    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "utf16.txt"
    original = codecs.BOM_UTF16_LE + "한글".encode("utf-16-le")
    path.write_bytes(original)
    entered = threading.Event()
    convert = encoded_snapshot.prepare_encoded_snapshot

    def delayed(*args, **kwargs):
        entered.set()
        deadline = time.monotonic() + 5
        while not kwargs["cancelled"]() and time.monotonic() < deadline:
            time.sleep(0.005)
        kwargs["directory"] = tmp_path
        return convert(*args, **kwargs)

    monkeypatch.setattr(encoded_snapshot, "prepare_encoded_snapshot", delayed)
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        assert entered.wait(5)
        pane.edit_controller._open_control.cancel()
        wait_for(app, lambda: bool(errors) and pane.edit_controller is None)
        assert path.read_bytes() == original
        assert not list(tmp_path.glob("gavi-snapshot-*"))
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            for controller in pane._retired_edit_controllers:
                controller.wait()


def test_encoded_edit_rejects_file_changed_after_view_opened(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "utf16.txt"
    path.write_bytes(codecs.BOM_UTF16_LE + "한글".encode("utf-16-le"))
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        changed = codecs.BOM_UTF16_LE + "변경".encode("utf-16-le")
        path.write_bytes(changed)
        pane.begin_edit()
        wait_for(app, lambda: bool(errors) and pane.edit_controller is None)
        assert path.read_bytes() == changed
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            for controller in pane._retired_edit_controllers:
                controller.wait()


def test_cp949_edit_unencodable_text_does_not_overwrite_original(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "source.txt"
    original = "한글".encode("cp949")
    path.write_bytes(original)
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: ("CP949", True))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        window.reopen_encoding_current()
        wait_for(app, lambda: pane.first_page and pane.reader.manual_encoding)
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane._edit_command("insert", "😀")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: bool(errors) and pane.edit_pending == 0)
        assert pane.edit_dirty
        assert path.read_bytes() == original
        assert not list(tmp_path.glob(".gavi-encoded-save-*"))
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_encoded_save_as_then_save_tracks_new_path(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    original_path = tmp_path / "source.txt"
    destination = tmp_path / "copy.txt"
    original = codecs.BOM_UTF16_BE + "한글".encode("utf-16-be")
    original_path.write_bytes(original)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    monkeypatch.setattr("gavi_desktop.app.QFileDialog.getSaveFileName", lambda *args: (str(destination), ""))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(original_path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane._edit_command("insert", "앞")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current(True)
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert original_path.read_bytes() == original
        assert destination.read_bytes() == codecs.BOM_UTF16_BE + "앞한글".encode("utf-16-be")
        pane._edit_command("insert", "뒤")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert destination.read_bytes() == codecs.BOM_UTF16_BE + "앞뒤한글".encode("utf-16-be")
        assert original_path.read_bytes() == original
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_utf16_long_line_accepts_rapid_input_and_saves(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "long.txt"
    content = "가" * 350000
    path.write_bytes(codecs.BOM_UTF16_LE + content.encode("utf-16-le"))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        for _ in range(30):
            pane._edit_command("insert", "x")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == codecs.BOM_UTF16_LE + ("x" * 30 + content).encode("utf-16-le")
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_reopen_is_refused_when_edit_session_active(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "source.txt"
    path.write_bytes(b"original")
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane._edit_command("insert", "changed")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        window.reopen_same_encoding()
        assert errors
        assert pane.edit_dirty
        assert path.read_bytes() == b"original"
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_manual_utf8_selection_allows_ambiguous_file_edit_and_save(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "ambiguous.txt"
    original = "é\n".encode()
    path.write_bytes(original)
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: ("UTF-8", True))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: bool(errors) and pane.edit_controller is None)
        assert path.read_bytes() == original
        window.reopen_encoding_current()
        wait_for(app, lambda: pane.first_page and pane.reader.manual_utf8)
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        assert "수동" in pane._edit_encoding_label
        pane._edit_command("insert", "A")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == b"A" + original
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_manual_utf8_does_not_override_other_bom(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "utf16.txt"
    original = codecs.BOM_UTF16_LE + "abc".encode("utf-16-le")
    path.write_bytes(original)
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: ("UTF-8", True))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        window.reopen_encoding_current()
        wait_for(app, lambda: pane.first_page and pane.reader.manual_utf8)
        pane.begin_edit()
        wait_for(app, lambda: bool(errors) and pane.edit_controller is None)
        assert path.read_bytes() == original
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


@pytest.mark.parametrize("source,bom", [("utf-16-le", codecs.BOM_UTF16_LE), ("cp949", b"")])
def test_readonly_encoded_copy_uses_selected_source_and_preserves_original(tmp_path, monkeypatch, source, bom):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    original_path = tmp_path / "original.txt"
    copy_path = tmp_path / "copy.txt"
    original = bom + "한글\r\n끝".encode(source)
    original_path.write_bytes(original)
    choices = iter([("UTF-8", True), ("LF", True)])
    monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: next(choices))
    monkeypatch.setattr("gavi_desktop.app.QFileDialog.getSaveFileName", lambda *args: (str(copy_path), ""))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(original_path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        assert pane.edit_controller is None
        assert window.export_current()
        wait_for(app, lambda: pane.edit_pending == 0)
        assert not errors
        assert copy_path.read_bytes() == "한글\n끝".encode()
        assert original_path.read_bytes() == original
        assert pane.edit_controller is None
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


def test_readonly_export_rejects_mismatched_bom_and_existing_destination(tmp_path, monkeypatch):
    from gavi_desktop.encoding import ExportProgress

    monkeypatch.setitem(sys.modules, "gavi_core", core)
    source = tmp_path / "original.txt"
    original = codecs.BOM_UTF16_LE + "한글".encode("utf-16-le")
    source.write_bytes(original)
    destination = tmp_path / "copy.txt"
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: ("UTF-8", True))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(source)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        window.reopen_encoding_current()
        wait_for(app, lambda: pane.first_page and pane.reader.manual_utf8)
        assert pane.export_readonly(destination, "utf-8", False, None, ExportProgress())
        wait_for(app, lambda: pane.edit_pending == 0 and bool(errors))
        assert "BOM" in errors[-1][2]
        assert not destination.exists()
        assert source.read_bytes() == original
        pane.open_file(source, "utf-16-le")
        wait_for(app, lambda: pane.first_page and pane.reader.view_encoding == "utf-16-le")
        destination.write_bytes(b"existing")
        assert pane.export_readonly(destination, "utf-8", False, None, ExportProgress())
        wait_for(app, lambda: pane.edit_pending == 0 and len(errors) == 2)
        assert destination.read_bytes() == b"existing"
        assert source.read_bytes() == original
        assert sorted(p.name for p in tmp_path.iterdir()) == ["copy.txt", "original.txt"]
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


def test_convert_current_readonly_reopens_with_selected_encoding(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    source = tmp_path / "source.txt"
    source.write_bytes(codecs.BOM_UTF16_LE + "한글\r\n끝".encode("utf-16-le"))
    choices = iter([("UTF-8", True), ("LF", True)])
    errors = []
    monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: next(choices))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
                        if args[1] == "현재 파일 변환" else QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(source)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        assert window.export_current(True)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.first_page and
                 pane.reader.view_encoding == "utf-8")
        assert source.read_bytes() == "한글\n끝".encode()
        assert not errors
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        assert pane.edit_canvas is not None
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_convert_current_does_not_remove_reused_staging_path(tmp_path, monkeypatch):
    from gavi_desktop import encoded_save

    monkeypatch.setitem(sys.modules, "gavi_core", core)
    source = tmp_path / "source.txt"
    source.write_bytes(codecs.BOM_UTF16_LE + "한글".encode("utf-16-le"))
    choices = iter([("UTF-8", True), ("LF", True)])
    messages = []
    monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: next(choices))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
                        if args[1] == "현재 파일 변환" else QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: messages.append((args[1], args[2])))
    original_replace = encoded_save._replace_current
    reused = []

    def reuse_staging_path(destination, temporary):
        original_replace(destination, temporary)
        Path(temporary).write_bytes(b"other process")
        reused.append(Path(temporary))

    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(source)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        with monkeypatch.context() as patch:
            patch.setattr(encoded_save, "_replace_current", reuse_staging_path)
            assert window.export_current(True)
            wait_for(app, lambda: pane.edit_pending == 0 and reused and pane.first_page and
                     pane.reader.view_encoding == "utf-8")
        assert not messages
        assert reused[0].read_bytes() == b"other process"
        assert source.read_bytes() == "한글".encode()
        assert next(iter(window.registry)).path == source.resolve()
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


def test_convert_current_encoding_failure_keeps_original(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    source = tmp_path / "source.txt"
    original = codecs.BOM_UTF8 + "😀\r\n".encode()
    source.write_bytes(original)
    choices = iter([("CP949", True), ("LF", True)])
    errors = []
    monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: next(choices))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(source)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        assert window.export_current(True)
        wait_for(app, lambda: pane.edit_pending == 0 and bool(errors) and pane.first_page)
        assert source.read_bytes() == original
        assert not list(tmp_path.glob(".gavi-convert-*"))
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


def test_convert_current_source_inspection_does_not_block_ui(tmp_path, monkeypatch):
    from gavi_desktop import encoded_save

    monkeypatch.setitem(sys.modules, "gavi_core", core)
    source = tmp_path / "source.txt"
    source.write_bytes(b"original")
    choices = iter([("UTF-8", True), ("LF", True)])
    monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: next(choices))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
                        if args[1] == "현재 파일 변환" else QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: None)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    entered, release = threading.Event(), threading.Event()
    original = encoded_save._fingerprint

    def delayed(info):
        entered.set()
        if not release.wait(5):
            raise TimeoutError("source inspection did not resume")
        return original(info)

    window.show()
    try:
        window.open_file(source)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        monkeypatch.setattr(encoded_save, "_fingerprint", delayed)
        assert window.export_current(True)
        wait_for(app, entered.is_set)
        ticks = []
        QTimer.singleShot(10, lambda: ticks.append(True))
        wait_for(app, lambda: bool(ticks))
        assert pane.edit_saving and source.read_bytes() == b"original"
        release.set()
        wait_for(app, lambda: not pane.edit_saving and pane.first_page)
        assert source.read_bytes() == b"original"
    finally:
        release.set()
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


@pytest.mark.parametrize("replace_on_confirmation", [False, True])
def test_convert_current_rejects_same_size_timestamp_replacement(tmp_path, monkeypatch, replace_on_confirmation):
    from gavi_desktop.encoded_save import _replace_current

    monkeypatch.setitem(sys.modules, "gavi_core", core)
    source, replacement = tmp_path / "source.txt", tmp_path / "replacement.txt"
    source.write_bytes(b"original")
    replacement.write_bytes(b"external")
    choices = iter([("UTF-8", True), ("LF", True)])
    errors = []
    monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: next(choices))
    def question(*args):
        if args[1] == "현재 파일 변환":
            if replace_on_confirmation:
                _replace_current(source, replacement)
            return QMessageBox.StandardButton.Yes
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", question)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(source)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        original_stat = source.stat()
        os.utime(replacement, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        if not replace_on_confirmation:
            _replace_current(source, replacement)
        assert window.export_current(True)
        wait_for(app, lambda: bool(errors))
        assert source.read_bytes() == b"external"
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


def test_disk_full_during_encoded_save_keeps_dirty_and_allows_retry(tmp_path, monkeypatch):
    import gavi_desktop.encoded_save as saving

    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "source.txt"
    original = codecs.BOM_UTF16_LE + "한글".encode("utf-16-le")
    path.write_bytes(original)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane._edit_command("insert", "앞")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        original_transcode = saving.transcode_to_staging

        def fail_write(_reader, output, *_args, **_kwargs):
            output.write(b"partial")
            raise OSError(errno.ENOSPC, "simulated disk full")

        monkeypatch.setattr(saving, "transcode_to_staging", fail_write)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_saving and bool(errors))
        assert pane.edit_dirty
        assert pane.edit_canvas.isEnabled()
        assert path.read_bytes() == original
        assert not list(tmp_path.glob(".gavi-encoded-save-*"))
        errors.clear()
        monkeypatch.setattr(saving, "transcode_to_staging", original_transcode)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == codecs.BOM_UTF16_LE + "앞한글".encode("utf-16-le")
        assert not errors
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


@pytest.mark.parametrize("encoding", ["cp949", "euc-kr"])
def test_korean_long_line_seek_uses_safe_character_boundary(tmp_path, monkeypatch, encoding):
    from gavi_desktop import encoded_view

    monkeypatch.setitem(sys.modules, "gavi_core", core)
    original_read_page = encoded_view.read_page
    monkeypatch.setattr(encoded_view, "MAX_READ", 4096)
    monkeypatch.setattr(encoded_view, "read_page", lambda reader, offset, count, name:
                        original_read_page(reader, offset, count, name, limit=4096))
    path = tmp_path / "long.txt"
    path.write_bytes("가".encode(encoding) * 3000 + b" " + "가".encode(encoding) * 2010 + b"\nend")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.open_file(path, encoding)
        wait_for(app, lambda: pane.first_page and pane.reader.view_encoding == encoding)
        completed = []
        pane.bridge.seek_done.connect(lambda generation, request, page, error:
                                      completed.append((generation, request, page, error)))
        pane.seek(8000)
        requested = pane.request
        wait_for(app, lambda: any(item[1] == requested for item in completed))
        result = next(item for item in completed if item[1] == requested)
        assert result[3] is None
        assert pane.viewer.offset == 7999, (result[2].offset, result[0], pane.generation, requested, pane.request)
        assert pane.viewer.lines[0].startswith("가가")
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


def test_korean_long_line_shows_uncertain_boundary(tmp_path, monkeypatch):
    from gavi_desktop import encoded_view

    monkeypatch.setitem(sys.modules, "gavi_core", core)
    original_read_page = encoded_view.read_page
    monkeypatch.setattr(encoded_view, "MAX_READ", 4096)
    monkeypatch.setattr(encoded_view, "read_page", lambda reader, offset, count, name:
                        original_read_page(reader, offset, count, name, limit=4096))
    path = tmp_path / "long.txt"
    path.write_bytes("가".encode("cp949") * 5010 + b"\nend")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.open_file(path, "cp949")
        wait_for(app, lambda: pane.first_page and pane.reader.view_encoding == "cp949")
        completed = []
        pane.bridge.seek_done.connect(lambda generation, request, page, error:
                                      completed.append((generation, request, page, error)))
        pane.seek(8001)
        requested = pane.request
        wait_for(app, lambda: any(item[1] == requested for item in completed))
        result = next(item for item in completed if item[1] == requested)
        assert result[3] is None
        assert not pane._boundary_label.isHidden(), (result[2].offset, result[2].boundary_uncertain,
                                                     result[0], pane.generation, requested, pane.request)
        assert pane._boundary_label.text() == "문자 경계 미확인"
        pane.seek(0)
        wait_for(app, lambda: pane.viewer.offset == 0 and pane._boundary_label.isHidden())
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


def test_search_readonly_and_edit_selection(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "source.txt"
    path.write_bytes(b"first target\nsecond target\n")
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    monkeypatch.setattr("gavi_desktop.app.QInputDialog.getText", lambda *args, **kwargs: ("target", True))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        window.find_current()
        wait_for(app, lambda: pane._search_next == 12)
        window.find_next()
        wait_for(app, lambda: pane._search_next == 26)
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        window.find_current()
        wait_for(app, lambda: pane.edit_pending == 0 and (pane.edit_canvas.anchor, pane.edit_canvas.caret) == (6, 12))
        window.find_next()
        wait_for(app, lambda: pane.edit_pending == 0 and (pane.edit_canvas.anchor, pane.edit_canvas.caret) == (20, 26))
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_utf16_fast_scroll_and_end_viewport(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "lines.txt"
    lines = [f"가{i:04d}\r\n" for i in range(300)]
    path.write_bytes(codecs.BOM_UTF16_BE + "".join(lines).encode("utf-16-be"))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        for _ in range(4):
            pane.scroll_lines(3)
        expected = len(codecs.BOM_UTF16_BE + "".join(lines[:12]).encode("utf-16-be"))
        wait_for(app, lambda: pane.viewer.offset == expected and pane.wheel_request is None)
        assert pane.viewer.lines[0] == "가0012"
        pane.seek(pane.size)
        wait_for(app, lambda: pane.viewer.lines and pane.viewer.lines[-1] == "가0299")
        assert len(pane.viewer.lines) > 1
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


@pytest.mark.parametrize("encoding,bom", [
    ("utf-8", b""), ("utf-16-le", codecs.BOM_UTF16_LE),
    ("utf-16-be", codecs.BOM_UTF16_BE), ("cp949", b""),
])
def test_readonly_line_numbers_follow_seek(tmp_path, monkeypatch, encoding, bom):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "lines.txt"
    lines = [f"가{i:04d}\r\n".encode(encoding) for i in range(300)]
    path.write_bytes(bom + b"".join(lines))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        wait_for(app, lambda: pane.viewer.top_line == 1)
        pane.seek(len(bom) + sum(map(len, lines[:100])))
        wait_for(app, lambda: pane.viewer.top_line == 101)
        assert pane.viewer.lines[0] == "가0100"
        assert pane.viewer.visible_line_labels()[:3] == ("101", "102", "103")
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


@pytest.mark.parametrize("encoding", ["cp949", "euc-kr"])
def test_long_legacy_line_refreshes_after_boundary_index_catches_up(tmp_path, monkeypatch, encoding):
    from gavi_desktop.app import Window
    from gavi_desktop.encoded_boundaries import BoundaryIndex

    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "long.txt"
    path.write_bytes(b"x" + "가".encode(encoding) * 700_000)
    entered, release = threading.Event(), threading.Event()
    original = BoundaryIndex.build

    def delayed(self, *args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(BoundaryIndex, "build", delayed)
    app = QApplication.instance() or QApplication([])
    pane = Window()
    try:
        pane.open_file(path, encoding)
        wait_for(app, entered.is_set)
        wait_for(app, lambda: pane.reader is not None and pane.viewer.lines)
        pane.seek(1_000_000)
        wait_for(app, lambda: pane.viewer.boundary_uncertain and pane.viewer.offset == 1_000_000)
        release.set()
        wait_for(app, lambda: not pane.viewer.boundary_uncertain and pane.viewer.offset == 999_999)
        assert pane.viewer.lines[0].startswith("가가")
    finally:
        release.set()
        pane.close()
        pane.pool.shutdown(wait=True)


def test_reopen_cancels_stale_legacy_boundary_index(tmp_path, monkeypatch):
    from gavi_desktop.app import Window
    from gavi_desktop.encoded_boundaries import BoundaryIndex

    monkeypatch.setitem(sys.modules, "gavi_core", core)
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_bytes("가".encode("cp949") * 600_000)
    second.write_bytes(b"new file\n")
    entered, release, cancelled = threading.Event(), threading.Event(), threading.Event()
    original = BoundaryIndex.build
    calls = []

    def delayed(self, is_cancelled, progress):
        calls.append(self)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
            if is_cancelled():
                cancelled.set()
        return original(self, is_cancelled, progress)

    monkeypatch.setattr(BoundaryIndex, "build", delayed)
    app = QApplication.instance() or QApplication([])
    pane = Window()
    try:
        pane.open_file(first, "cp949")
        wait_for(app, entered.is_set)
        pane.open_file(second, "cp949")
        wait_for(app, lambda: pane.path == str(second) and pane.viewer.lines == ("new file",))
        release.set()
        wait_for(app, cancelled.is_set)
        wait_for(app, pane.pool.idle)
        assert pane.path == str(second) and pane.viewer.lines == ("new file",)
        assert not pane.viewer.boundary_uncertain
    finally:
        release.set()
        pane.close()
        pane.pool.shutdown(wait=True)


def test_readonly_line_lookup_discards_stale_results(tmp_path, monkeypatch):
    from gavi_desktop import view_line

    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "lines.txt"
    lines = [f"row{i:04d}\n".encode() for i in range(300)]
    path.write_bytes(b"".join(lines))
    entered = threading.Event()
    release = threading.Event()
    original = view_line.line_at

    def delayed(reader, offset, encoding, checkpoint, cancelled):
        if offset == 0:
            entered.set()
            assert release.wait(5)
        return original(reader, offset, encoding, checkpoint, cancelled)

    monkeypatch.setattr(view_line, "line_at", delayed)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        wait_for(app, entered.is_set)
        pane.seek(sum(map(len, lines[:100])))
        wait_for(app, lambda: pane.viewer.lines and pane.viewer.lines[0] == "row0100")
        release.set()
        wait_for(app, lambda: pane.viewer.top_line == 101)
        assert pane.viewer.visible_line_labels()[0] == "101"
    finally:
        release.set()
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


@pytest.mark.parametrize("encoding,bom", [
    ("utf-8", b""), ("utf-16-le", codecs.BOM_UTF16_LE), ("utf-16-be", codecs.BOM_UTF16_BE),
])
def test_readonly_newline_format_scans_past_sample(tmp_path, monkeypatch, encoding, bom):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "mixed.txt"
    path.write_bytes(bom + ("abc\r\n" * 15000 + "end\n").encode(encoding))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        wait_for(app, lambda: pane._view_newline_label.text() == "줄바꿈 혼합")
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
