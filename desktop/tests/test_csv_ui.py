import os
import sys
import time
from threading import Event
from unittest.mock import patch

import pytest
from PySide6.QtCore import (
    QCoreApplication,
    QEvent,
    QItemSelectionModel,
    QPoint,
    QPointF,
    Qt,
)
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QInputDialog, QLineEdit, QMenu, QMessageBox

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

core = pytest.importorskip("gavi_core")
if not hasattr(core, "EditableDocument"):
    pytest.skip("editable native extension not built", allow_module_level=True)

from gavi_desktop.app import EditorWindow
from gavi_desktop.csv_filter import CsvFilterIndex
from gavi_desktop.csv_table import FILTER_PAGE_ROWS


def wait_for(app, condition):
    deadline = time.monotonic() + 8
    while not condition() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert condition()


def close(window):
    app = QApplication.instance()
    with patch.object(QMessageBox, "warning"), patch.object(
        QMessageBox, "question", return_value=QMessageBox.StandardButton.Discard
    ):
        for index in range(window.tabs.count()):
            pane = window.tabs.widget(index)
            if pane.csv_view is not None:
                pane.show_text()
            if pane.edit_controller is not None:
                wait_for(app, lambda pane=pane: pane.edit_pending == 0)
        window.close()
    window._registration_pool.shutdown(wait=True)
    for pane in window._retired:
        pane.pool.shutdown(wait=True)
        if pane.edit_controller is not None:
            pane.edit_controller.wait()


def test_rust_column_filter_pages_edit_original_rows_and_clear(tmp_path, monkeypatch):
    if not hasattr(core, "CsvColumnScanner"):
        pytest.skip("native CSV filter extension not built")
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: pytest.fail(f"unexpected warning: {args}"))
    path = tmp_path / "filter.csv"
    original = b"id,status\r\n" + b"".join(
        f'{i},{"other" if i % 2 == 0 else "match"}\n'.encode() for i in range(2 * (FILTER_PAGE_ROWS + 2))
    )
    path.write_bytes(original)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.start_csv(b",")
        wait_for(app, lambda: pane.csv_model is not None and pane.csv_model.columnCount() == 2)
        model = pane.csv_model
        header = pane.csv_view.horizontalHeader()
        pane.csv_view.setColumnWidth(0, 150)

        def choose(label):
            header.customContextMenuRequested.emit(QPoint(header.sectionViewportPosition(1) + 3, header.height() // 2))
            menu = next(menu for menu in pane.csv_view.findChildren(QMenu) if menu.isVisible())
            action = next(action for action in menu.actions() if action.text() == label)
            assert action.isEnabled()
            action.trigger()
            menu.close()

        monkeypatch.setattr(QInputDialog, "getText", lambda *_: ("match", True))
        choose("이 열에서 정확히 일치…")
        wait_for(app, lambda: model.filter_progress is not None and model.complete)
        assert model.filter_progress.count == FILTER_PAGE_ROWS + 2
        assert model.rowCount() == FILTER_PAGE_ROWS
        assert pane.csv_view.columnWidth(0) == 150
        wait_for(app, lambda: model.data(model.index(0, 0)) == "1")

        choose("다음 필터 결과 페이지")
        target = 2 * FILTER_PAGE_ROWS + 1
        assert model.rowCount() == 2
        assert model.headerData(0, Qt.Orientation.Vertical) == FILTER_PAGE_ROWS + 1
        wait_for(app, lambda: model.data(model.index(0, 0)) == str(target))
        monkeypatch.setattr(QInputDialog, "getText", lambda *_: ("1", True))
        choose("필터 결과 페이지로 이동…")
        assert model.filter_start == 0
        choose("다음 필터 결과 페이지")
        wait_for(app, lambda: model.data(model.index(0, 0)) == str(target))
        assert model.setData(model.index(0, 1), "other")
        wait_for(app, lambda: model.filter_progress is not None and model.complete and
                 model.filter_progress.count == FILTER_PAGE_ROWS + 1)
        assert model.filter_start == 0
        document = pane.edit_controller.document()
        assert document.read(0, document.size) == original.replace(
            f"\n{target},match\n".encode(), f"\n{target},other\n".encode(), 1
        )
        assert path.read_bytes() == original

        choose("열 필터 해제")
        wait_for(app, lambda: model.filter_query is None and model.data(model.index(0, 0)) == "0")
        assert pane.csv_view.columnWidth(0) == 150

        entered = Event()
        active_index = []

        def wait_for_cancel(index, cancelled):
            active_index.append(index)
            entered.set()
            deadline = time.monotonic() + 5
            while not cancelled() and time.monotonic() < deadline:
                time.sleep(0.001)
            if not cancelled():
                raise TimeoutError("clearing the filter did not cancel the scan")
            raise InterruptedError()

        monkeypatch.setattr(CsvFilterIndex, "advance", wait_for_cancel)
        monkeypatch.setattr(QInputDialog, "getText", lambda *_: ("match", True))
        choose("이 열에서 정확히 일치…")
        wait_for(app, entered.is_set)
        choose("열 필터 해제")
        wait_for(app, lambda: active_index[0]._file.closed and model.data(model.index(0, 0)) == "0")
        assert model.filter_progress is None
    finally:
        close(window)


def test_header_sort_combines_with_filter_and_edits_original_record(tmp_path, monkeypatch):
    if not hasattr(core, "CsvColumnSorter"):
        pytest.skip("native CSV sort extension not built")
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: pytest.fail(f"unexpected warning: {args}"))
    path = tmp_path / "order.csv"
    original = b"id,value,status\na,10,keep\nb,11,skip\nc,2,keep\nd,0,skip\n"
    path.write_bytes(original)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.start_csv(b",")
        wait_for(app, lambda: pane.csv_model is not None and pane.csv_model.rowCount() == 4)
        model = pane.csv_model
        header = pane.csv_view.horizontalHeader()

        def choose(column, label, submenu=None):
            header.customContextMenuRequested.emit(QPoint(header.sectionViewportPosition(column) + 3, 6))
            menu = next(menu for menu in pane.csv_view.findChildren(QMenu) if menu.isVisible())
            actions = menu.actions()
            if submenu is not None:
                actions = next(action.menu() for action in actions if action.text() == submenu).actions()
            action = next(action for action in actions if action.text() == label)
            assert action.isEnabled()
            action.trigger()
            menu.close()

        def values():
            return [model.data(model.index(row, 0)) for row in range(model.rowCount())]

        choose(1, "정수 오름차순", submenu="이 열 정렬")
        wait_for(app, lambda: model.complete and values() == ["d", "c", "a", "b"])
        monkeypatch.setattr(QInputDialog, "getText", lambda *_: ("keep", True))
        choose(2, "이 열에서 정확히 일치…")
        wait_for(app, lambda: model.complete and values() == ["c", "a"])

        assert model.setData(model.index(0, 1), "20")
        wait_for(app, lambda: model.complete and values() == ["a", "c"])
        document = pane.edit_controller.document()
        assert document.read(0, document.size) == original.replace(b"c,2,keep", b"c,20,keep")
        assert path.read_bytes() == original

        choose(1, "정수 내림차순", submenu="이 열 정렬")
        wait_for(app, lambda: model.complete and values() == ["c", "a"])
        choose(1, "열 정렬 해제")
        wait_for(app, lambda: model.sort_query is None and model.complete and values() == ["a", "c"])
        assert model.filter_query is not None
    finally:
        close(window)


def test_csv_table_edits_shared_document_and_undo(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    path = tmp_path / "table.csv"
    original = b'head,value\r\n"a,b","old\r\nvalue"\nlast,field\n'
    path.write_bytes(original)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    window.activateWindow()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.start_csv(b",")
        wait_for(app, lambda: pane.csv_model is not None and pane.csv_model.rowCount() == 2)
        table = pane.csv_model
        assert table.headerData(0, Qt.Orientation.Horizontal) == "head"
        assert table.data(table.index(0, 0)) == "a,b"
        assert table.data(table.index(0, 1)) == "old\r\nvalue"
        assert table.setData(table.index(0, 1), 'new,"quoted"\nline')
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty and
                 table.rowCount() == 2 and table.data(table.index(0, 1)) == 'new,"quoted"\nline')
        assert path.read_bytes() == original
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == b'head,value\r\n"a,b","new,""quoted""\nline"\nlast,field\n'
        window._edit_current("undo")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty and
                 table.rowCount() == 2 and table.data(table.index(0, 1)) == "old\r\nvalue")
        pane.show_text()
        assert pane.csv_view is None
    finally:
        close(window)


def test_ctrl_v_pastes_one_cell_through_shared_edit_history(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))
    path = tmp_path / "paste.csv"
    original = b'head,value\r\n"a,b","old\r\nvalue"\nlast,field\n'
    path.write_bytes(original)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    window.activateWindow()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.start_csv(b",")
        wait_for(app, lambda: pane.csv_model is not None and pane.csv_model.rowCount() == 2)
        model, view = pane.csv_model, pane.csv_view
        select = QItemSelectionModel.SelectionFlag.ClearAndSelect
        QApplication.clipboard().setText('new,"quoted"\r\n')
        view.selectionModel().setCurrentIndex(model.index(0, 1), select)
        QTest.keyClick(view, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty and
                 model.data(model.index(0, 1)) == 'new,"quoted"')
        # A two-row block is rejected instead of becoming one multi-line cell.
        QApplication.clipboard().setText("x\ny")
        view.selectionModel().setCurrentIndex(model.index(1, 1), select)
        QTest.keyClick(view, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
        assert len(warnings) == 1 and "여러 줄" in warnings[0][2] and pane.edit_pending == 0
        assert path.read_bytes() == original
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == b'head,value\r\n"a,b","new,""quoted"""\nlast,field\n'
        window._edit_current("undo")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty and
                 model.rowCount() == 2 and model.data(model.index(0, 1)) == "old\r\nvalue")
    finally:
        close(window)


def test_cp949_csv_cell_edit_saves_in_original_encoding(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: ("CP949", True))
    path = tmp_path / "korean.csv"
    path.write_bytes("이름,내용\n하나,기존\n".encode("cp949"))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    window.activateWindow()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        window.reopen_encoding_current()
        wait_for(app, lambda: pane.first_page and pane.reader.manual_encoding)
        pane.start_csv(b",")
        wait_for(app, lambda: pane.csv_model is not None and pane.csv_model.rowCount() == 1)
        table = pane.csv_model
        assert table.data(table.index(0, 1)) == "기존"
        assert table.setData(table.index(0, 1), "새 값")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == "이름,내용\n하나,새 값\n".encode("cp949")
    finally:
        close(window)


def test_large_quoted_record_is_previewed_without_blocking_later_rows(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "large.csv"
    original = b'h1,h2\n"' + b"x" * (2 * 1024 * 1024 + 20) + b'\nend",tail\nnext,ok\n'
    path.write_bytes(original)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    window.activateWindow()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.start_csv(b",")
        wait_for(app, lambda: pane.csv_model is not None and pane.csv_model.rowCount() >= 1)
        table = pane.csv_model
        first = table.index(0, 0)
        assert table.data(first).endswith("[앞부분만 표시]")
        assert not table.flags(first) & Qt.ItemFlag.ItemIsEditable
        table.fetchMore()
        wait_for(app, lambda: table.rowCount() == 2)
        wait_for(app, lambda: table.data(table.index(1, 0)) == "next")
        pane.csv_view.setCurrentIndex(first)
        pane.show_csv_cell()
        dialog = pane._cell_dialog
        wait_for(app, lambda: dialog.token is None)
        pieces = [dialog.text.toPlainText()]
        while dialog.next.isEnabled():
            dialog.next.click()
            wait_for(app, lambda: dialog.token is None)
            pieces.append(dialog.text.toPlainText())
        assert "".join(pieces) == "x" * (2 * 1024 * 1024 + 20) + "\nend"
        dialog.close()
        assert path.read_bytes() == original
    finally:
        close(window)


def test_cell_detail_pages_unescape_and_preserve_multibyte_boundaries(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "detail.csv"
    value = "x" * 65534 + '"한😀\n끝' + "y" * 70000
    raw = value.replace('"', '""').encode()
    path.write_bytes(b'h\n"' + raw + b'"\n')
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    window.activateWindow()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.start_csv(b",")
        wait_for(app, lambda: pane.csv_model is not None and pane.csv_model.rowCount() == 1)
        pane.csv_view.setCurrentIndex(pane.csv_model.index(0, 0))
        pane.show_csv_cell()
        dialog = pane._cell_dialog
        wait_for(app, lambda: dialog.token is None)
        pieces = [dialog.text.toPlainText()]
        first = pieces[0]
        while dialog.next.isEnabled():
            dialog.next.click()
            wait_for(app, lambda: dialog.token is None)
            pieces.append(dialog.text.toPlainText())
        assert "".join(pieces) == value
        assert dialog.previous.isEnabled()
        while dialog.previous.isEnabled():
            dialog.previous.click()
            wait_for(app, lambda: dialog.token is None)
        assert dialog.text.toPlainText() == first
        dialog.close()
    finally:
        close(window)


def test_tsv_virtual_fetches_incrementally(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "data.tsv"
    path.write_bytes(b"h1\th2\n" + b"".join(f"{i}\tvalue\n".encode() for i in range(300)))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    window.activateWindow()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.start_csv(b"\t")
        wait_for(app, lambda: pane.csv_model is not None and pane.csv_model.rowCount() >= 64)
        table = pane.csv_model
        assert table.headerData(1, Qt.Orientation.Horizontal) == "h2"
        assert table.rowCount() < 300
        table.fetchMore()
        wait_for(app, lambda: table.rowCount() >= 128)
        wait_for(app, lambda: table.data(table.index(100, 0)) == "100")
        assert len(table.cache) <= 128
    finally:
        close(window)


def test_auto_detect_table_mode(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "auto.tsv"
    path.write_bytes(b'first\tsecond\n"a,b"\tvalue\n')
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    window.activateWindow()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.start_csv(b"auto")
        wait_for(app, lambda: pane.csv_model is not None and pane.csv_model.rowCount() == 1)
        assert pane.csv_model.data(pane.csv_model.index(0, 0)) == "a,b"
        assert pane.csv_model.data(pane.csv_model.index(0, 1)) == "value"
    finally:
        close(window)


def test_table_toolbar_rejects_text_and_accepts_uppercase_tsv(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    normal = tmp_path / "notes.txt"
    table = tmp_path / "table.TSV"
    normal.write_bytes(b"line of text\n")
    table.write_bytes(b"head\tvalue\nfirst\tsecond\n")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        toolbar = window._toolbar
        text_btn = toolbar.widgetForAction(window._text_action)
        table_btn = toolbar.widgetForAction(window._table_action)
        preview_btn = toolbar.widgetForAction(window.markdown_action)
        window.open_file(normal)
        wait_for(app, lambda: window.current_session() is not None and window.current_session().first_page)
        text_pane = window.current_session()
        assert not window._table_action.isEnabled()
        assert not text_btn.isVisible() and not table_btn.isVisible() and not preview_btn.isVisible()
        window._table_action.trigger()
        assert text_pane.csv_view is None and text_pane.edit_controller is None
        assert window.current_session() is text_pane

        window.open_file(table)
        wait_for(app, lambda: window.current_session() is not text_pane and window._table_action.isEnabled())
        assert text_btn.isVisible() and table_btn.isVisible() and not preview_btn.isVisible()
        assert text_btn.property("segPos") == "left" and table_btn.property("segPos") == "right"
        table_pane = window.current_session()
        window._table_action.trigger()
        wait_for(app, lambda: table_pane.csv_model is not None and table_pane.csv_model.rowCount() == 1)
        assert table_pane.csv_model.data(table_pane.csv_model.index(0, 1)) == "second"
        window.tabs.setCurrentWidget(text_pane)
        assert not window._table_action.isEnabled()
        assert not text_btn.isVisible() and not table_btn.isVisible() and not preview_btn.isVisible()
    finally:
        close(window)


def test_active_cell_editor_commits_before_switching_to_text(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    path = tmp_path / "table.csv"
    path.write_bytes(b"head,value\nfirst,old\n")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    window.activateWindow()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.start_csv(b",")
        wait_for(app, lambda: pane.csv_model is not None and pane.csv_model.rowCount() == 1)
        view = pane.csv_view
        index = pane.csv_model.index(0, 1)
        view.setCurrentIndex(index)
        view.edit(index)
        wait_for(app, lambda: isinstance(app.focusWidget(), QLineEdit))
        app.focusWidget().setText("new,value")
        assert pane.show_text()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == b'head,value\nfirst,"new,value"\n'
    finally:
        close(window)


def test_table_copy_and_rapid_scroll_load_more_rows(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "rows.csv"
    path.write_bytes(b"h1,h2\n" + b"".join(f"{i},v{i}\n".encode() for i in range(1000)))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    window.activateWindow()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.start_csv(b",")
        wait_for(app, lambda: pane.csv_model is not None and pane.csv_model.rowCount() >= 64)
        model, view = pane.csv_model, pane.csv_view
        for column in (0, 1):
            view.selectionModel().select(model.index(0, column), QItemSelectionModel.SelectionFlag.Select)
        QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
        assert QApplication.clipboard().text() == "0\tv0"
        # A stale row (after an edit, before its reload) must not copy old values.
        warnings = []
        monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))
        QApplication.clipboard().setText("")
        model.stale.add(0)
        QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
        assert QApplication.clipboard().text() == "" and warnings
        wait_for(app, lambda: 0 not in model.stale)
        QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
        assert QApplication.clipboard().text() == "0\tv0"
        for _ in range(50):
            event = QWheelEvent(QPointF(20, 20), QPointF(20, 20), QPoint(), QPoint(0, -120),
                                Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                                Qt.ScrollPhase.NoScrollPhase, False)
            QApplication.sendEvent(view.viewport(), event)
        target = 50 * max(1, QApplication.wheelScrollLines())
        wait_for(app, lambda: view.pending_lines == 0 and view.verticalScrollBar().value() >= target)
        assert model.rowCount() >= target
        assert len(model.cache) <= 128
    finally:
        close(window)


def test_malformed_csv_reports_error_without_modifying_document(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    path = tmp_path / "malformed.csv"
    original = b'header,value\n"unterminated,cell'
    path.write_bytes(original)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    window.activateWindow()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.start_csv(b",")
        wait_for(app, lambda: bool(errors))
        assert path.read_bytes() == original
        assert not pane.edit_dirty
        assert pane.csv_view is None and pane.edit_canvas.isVisible()
    finally:
        close(window)


def test_invalid_utf8_cell_cannot_be_edited(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "invalid.csv"
    original = b"header\n" + b"x" * (64 * 1024) + b"\n\xff\n"
    path.write_bytes(original)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    window.activateWindow()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.start_csv(b",")
        wait_for(app, lambda: pane.csv_model is not None and pane.csv_model.rowCount() == 2)
        model = pane.csv_model
        index = model.index(1, 0)
        assert model.data(index) == "�"
        assert not model.flags(index) & Qt.ItemFlag.ItemIsEditable
        assert not model.setData(index, "replacement")
        assert path.read_bytes() == original
        assert not pane.edit_dirty
    finally:
        close(window)


def test_ctrl_z_in_cell_editor_does_not_undo_prior_document_edit(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    path = tmp_path / "undo.csv"
    path.write_bytes(b"h1,h2\nfirst,old\n")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    window.activateWindow()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.start_csv(b",")
        wait_for(app, lambda: pane.csv_model is not None and pane.csv_model.rowCount() == 1)
        model, view = pane.csv_model, pane.csv_view
        assert model.setData(model.index(0, 0), "changed")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty and model.rowCount() == 1)
        index = model.index(0, 1)
        view.setCurrentIndex(index)
        view.edit(index)
        wait_for(app, lambda: isinstance(app.focusWidget(), QLineEdit))
        editor = app.focusWidget()
        editor.selectAll()
        QTest.keyClicks(editor, "new")
        QTest.keyClick(editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        app.processEvents()
        assert editor.text() == "old"
        assert model.data(model.index(0, 0)) == "changed"
        assert pane.edit_dirty
        QTest.keyClick(editor, Qt.Key.Key_Escape)
        app.processEvents()
    finally:
        close(window)


def test_cell_focus_exit_and_edit_preserve_column_widths_without_blank_reset(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    path = tmp_path / "widths.csv"
    path.write_bytes(b"h1,h2\nfirst,second\nthird,fourth\n")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    window.activateWindow()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.start_csv(b",")
        wait_for(app, lambda: pane.csv_model is not None and pane.csv_model.rowCount() == 2)
        model, view = pane.csv_model, pane.csv_view
        view.setColumnWidth(0, 260)
        view.setColumnWidth(1, 320)
        assert (view.columnWidth(0), view.columnWidth(1)) == (260, 320)

        resets = []
        observed_counts = []
        observed_values = []
        model.modelReset.connect(lambda: resets.append(True))
        view.painted.connect(lambda: (
            observed_counts.append((model.rowCount(), model.columnCount())),
            observed_values.append(model.data(model.index(0, 0))),
        ))

        first = model.index(0, 0)
        second = model.index(0, 1)
        view.setCurrentIndex(first)
        view.edit(first)
        wait_for(app, lambda: isinstance(app.focusWidget(), QLineEdit))
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.visualRect(second).center())
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not pane.edit_dirty
        assert pane.edit_pending == 0
        assert (view.columnWidth(0), view.columnWidth(1)) == (260, 320)

        view.setCurrentIndex(first)
        view.edit(first)
        wait_for(app, lambda: isinstance(app.focusWidget(), QLineEdit))
        editor = app.focusWidget()
        editor.selectAll()
        QTest.keyClicks(editor, "updated")
        app.processEvents()
        observed_counts.clear()
        observed_values.clear()
        QTest.keyClick(editor, Qt.Key.Key_Return)
        app.processEvents()
        assert model.data(first) == "updated"
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty and first.row() not in model.stale)
        assert model.data(first) == "updated"
        assert (view.columnWidth(0), view.columnWidth(1)) == (260, 320)
        assert not resets
        assert all(counts == (2, 2) for counts in observed_counts)
        assert all(value == "updated" for value in observed_values)

        window._edit_current("undo")
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty and model.data(first) == "first")
        assert (view.columnWidth(0), view.columnWidth(1)) == (260, 320)
        assert not resets
    finally:
        close(window)


def test_csv_opens_in_text_view_by_default_in_edit_and_read_modes(tmp_path, monkeypatch):
    from gavi_desktop import font_settings as fs

    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "auto.csv"
    path.write_bytes(b"col1,col2\n1,2\n")
    app = QApplication.instance() or QApplication([])

    fs.font_settings().set_open_mode("edit")
    edit_win = EditorWindow()
    edit_win.show()
    try:
        edit_win.open_paths([str(path)])
        wait_for(app, lambda: edit_win.current_session() is not None
                 and edit_win.current_session().first_page
                 and edit_win.current_session()._edit_loaded)
        app.processEvents()
        edit_pane = edit_win.current_session()
        assert edit_pane.csv_view is None
        assert edit_win._toolbar.widgetForAction(edit_win._table_action).isVisible()
        assert edit_win._toolbar.widgetForAction(edit_win._text_action).property("segActive") is True
    finally:
        close(edit_win)

    fs.font_settings().set_open_mode("read")
    read_win = EditorWindow()
    read_win.show()
    try:
        read_win.open_paths([str(path)])
        wait_for(app, lambda: read_win.current_session() is not None and read_win.current_session().first_page)
        app.processEvents()
        read_pane = read_win.current_session()
        assert read_pane.csv_view is None
        assert read_win._toolbar.widgetForAction(read_win._table_action).isVisible()
        assert read_win._toolbar.widgetForAction(read_win._text_action).property("segActive") is True
    finally:
        close(read_win)
