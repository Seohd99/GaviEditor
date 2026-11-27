import os

import pytest
from gavi_desktop.csv_records import MAX_RECORD, Field, Record
from gavi_desktop.csv_table import CsvTableModel, CsvTableView
from PySide6.QtCore import QItemSelectionModel, Qt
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


@pytest.fixture
def table(app):
    model = CsvTableModel(1)
    model.revision = 7
    model.known, model.columns = 2, 3
    model.cache[0] = Record(1, 0, 12, (Field("a", 0, 1, True), Field("b", 2, 3, True), Field("c", 4, 5, True)))
    # A short record (no third field) and an invalid UTF-8 field.
    model.cache[1] = Record(2, 12, 20, (Field("d", 12, 13, True), Field("�", 14, 15, False)))
    view = CsvTableView()
    view.setModel(model)
    view.show()
    edits, errors = [], []
    model.request_edit.connect(lambda *args: edits.append(args))
    view.paste_error.connect(errors.append)
    yield model, view, edits, errors
    view.close()
    view.deleteLater()


def select_one(view, model, row, column):
    # Not setCurrentIndex(): Qt may still see Ctrl held from a previous Ctrl+V
    # key click and toggle the cell into the selection.
    view.selectionModel().setCurrentIndex(model.index(row, column),
                                          QItemSelectionModel.SelectionFlag.ClearAndSelect)


def paste_into(view, model, row, column):
    select_one(view, model, row, column)
    QTest.keyClick(view, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)


def test_paste_replaces_one_cell_and_drops_one_trailing_line_break(table, clipboard):
    model, view, edits, errors = table
    clipboard.setText('x,"y"\r\n')  # a spreadsheet's single-cell copy
    paste_into(view, model, 0, 1)
    assert errors == []
    assert edits == [(0, 1, 'x,"y"', 7)]
    assert model.data(model.index(0, 1)) == 'x,"y"'
    assert model.editing


def test_paste_waits_for_the_previous_edit(table, clipboard):
    model, view, edits, errors = table
    clipboard.setText("first")
    paste_into(view, model, 0, 0)
    clipboard.setText("second")
    paste_into(view, model, 0, 2)
    assert edits == [(0, 0, "first", 7)]
    assert len(errors) == 1 and "이전 셀 수정" in errors[0]


@pytest.mark.parametrize("text", ["a\tb", "a\nb", "a\r\nb\r\n", "a\rb", "a\n\n"])
def test_paste_rejects_blocks_and_multiple_lines(table, clipboard, text):
    model, view, edits, errors = table
    clipboard.setText(text)
    paste_into(view, model, 0, 0)
    assert edits == [] and len(errors) == 1 and "여러 줄" in errors[0]
    assert model.data(model.index(0, 0)) == "a"


def test_paste_rejects_multiple_selected_cells(table, clipboard):
    model, view, edits, errors = table
    clipboard.setText("value")
    select_one(view, model, 0, 0)
    view.selectionModel().select(model.index(0, 1), QItemSelectionModel.SelectionFlag.Select)
    QTest.keyClick(view, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
    assert edits == [] and len(errors) == 1 and "셀 하나" in errors[0]


def test_paste_rejects_oversized_text_before_the_worker(table, clipboard):
    model, view, edits, errors = table
    clipboard.setText("x" * (MAX_RECORD + 1))
    paste_into(view, model, 0, 0)
    assert edits == [] and len(errors) == 1 and "너무 큽니다" in errors[0]


def test_paste_rejects_unloaded_short_and_invalid_cells(table, clipboard):
    model, view, edits, errors = table
    clipboard.setText("value")
    requests = []
    model.request_page.connect(lambda start, token: requests.append(start))
    model.stale.add(0)
    paste_into(view, model, 0, 0)
    assert "불러온 후" in errors[-1] and requests == [0]
    model.stale.clear()
    paste_into(view, model, 1, 2)
    assert errors[-1] == "이 셀에는 붙여넣을 수 없습니다."
    paste_into(view, model, 1, 1)
    assert "UTF-8" in errors[-1]
    assert edits == [] and len(errors) == 3


def test_paste_ignores_empty_clipboard_and_unchanged_value(table, clipboard):
    model, view, edits, errors = table
    clipboard.setText("")
    paste_into(view, model, 0, 0)
    clipboard.setText("a\n")
    paste_into(view, model, 0, 0)
    assert edits == [] and errors == []
    clipboard.setText("\r\n")  # an empty spreadsheet cell clears the target
    paste_into(view, model, 0, 0)
    assert edits == [(0, 0, "", 7)] and errors == []
