import os

import pytest
from gavi_desktop.csv_records import Field, Record
from gavi_desktop.csv_table import CsvTableModel, CsvTableView
from PySide6.QtCore import QCoreApplication, QEvent, QItemSelectionModel, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def clipboard(monkeypatch):
    class Clipboard:
        value = ""

        def setText(self, value):
            self.value = value

        def text(self):
            return self.value

    fake = Clipboard()
    monkeypatch.setattr(QApplication, "clipboard", lambda *_args: fake)
    return fake


def test_copy_rejects_preview_and_invalid_utf8_without_changing_clipboard(app, clipboard):
    model = CsvTableModel(1)
    model.known, model.columns = 1, 3
    model.cache[0] = Record(1, 0, 20, (
        Field("complete", 0, 8, True),
        Field("prefix", 9, 15, False, True),
        Field("�", 16, 17, False),
    ))
    view = CsvTableView()
    view.setModel(model)
    view.show()
    errors = []
    view.copy_error.connect(errors.append)
    clipboard.setText("original clipboard")
    try:
        view.selectionModel().select(model.index(0, 0), QItemSelectionModel.SelectionFlag.Select)
        view.selectionModel().select(model.index(0, 1), QItemSelectionModel.SelectionFlag.Select)
        QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
        assert clipboard.text() == "original clipboard"
        assert errors and "셀 상세 보기" in errors[-1]

        view.selectionModel().clearSelection()
        view.selectionModel().select(model.index(0, 2), QItemSelectionModel.SelectionFlag.Select)
        QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
        assert clipboard.text() == "original clipboard"
        assert "UTF-8" in errors[-1]

        view.selectionModel().clearSelection()
        view.selectionModel().select(model.index(0, 0), QItemSelectionModel.SelectionFlag.Select)
        QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
        assert clipboard.text() == "complete"
    finally:
        view.close()
        view.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_copy_quotes_tsv_delimiters_quotes_and_newlines(app, clipboard):
    model = CsvTableModel(1)
    model.known, model.columns = 1, 2
    model.cache[0] = Record(1, 0, 20, (
        Field('a\tb\n"c"', 0, 10, True),
        Field("next", 11, 15, True),
    ))
    view = CsvTableView()
    view.setModel(model)
    view.show()
    try:
        view.selectAll()
        QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
        assert clipboard.text() == '"a\tb\n""c"""\tnext'
        view.selectionModel().clearSelection()
        view.selectionModel().select(model.index(0, 0), QItemSelectionModel.SelectionFlag.Select)
        QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
        assert clipboard.text() == 'a\tb\n"c"'
    finally:
        view.close()
        view.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
