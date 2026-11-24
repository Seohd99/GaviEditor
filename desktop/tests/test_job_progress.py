"""The progress dialog shared by Replace All and newline conversion."""

import os
import sys
import time

import pytest
from gavi_desktop import app as app_module
from PySide6.QtCore import SIGNAL, QEvent, QObject, QTimer, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QWidget,
)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPLACED = SIGNAL("replaced(int,PyObject,PyObject)")
EXPORTED = SIGNAL("exported(PyObject,PyObject)")


class Jobs(QObject):
    replaced = Signal(int, object, object)
    exported = Signal(object, object)


class Control:
    def __init__(self):
        self.total = self.done = self.cancelled = 0

    def cancel(self):
        self.cancelled += 1


@pytest.fixture
def qt_app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def parent(qt_app):
    widget = QWidget()
    yield widget
    widget.deleteLater()
    flush_deletes(qt_app)


def flush_deletes(app):
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def poll_timers(dialog):
    return [timer for timer in dialog.findChildren(QTimer) if timer.interval() == 100]


def run(parent, signal, start, conversion, edit):
    return app_module._run_with_progress(
        parent, "working", signal, start, (conversion, edit),
        lambda: app_module._two_stage_progress(conversion, edit))


def test_refused_start_leaves_no_dialog_or_connection(qt_app, parent):
    jobs, conversion, edit = Jobs(), Control(), Control()
    assert run(parent, jobs.replaced, lambda: False, conversion, edit) is False
    assert jobs.receivers(REPLACED) == 0
    flush_deletes(qt_app)
    assert parent.findChildren(QProgressDialog) == []


def test_completion_polls_two_stages_then_closes_and_disconnects(qt_app, parent):
    jobs, conversion, edit = Jobs(), Control(), Control()
    assert run(parent, jobs.replaced, lambda: True, conversion, edit) is True
    dialog, = parent.findChildren(QProgressDialog)
    timer, = poll_timers(dialog)
    assert timer.isActive() and jobs.receivers(REPLACED) == 1
    assert dialog.minimum() == 0 and dialog.maximum() == 1000
    for (converted, converting, edited, editing), expected in [
            ((0, 0, 0, 0), 0), ((100, 400, 0, 0), 125), ((400, 400, 0, 0), 500),
            ((400, 400, 4, 10), 700), ((400, 400, 10, 10), 1000), ((400, 400, 12, 10), 1000)]:
        conversion.done, conversion.total, edit.done, edit.total = converted, converting, edited, editing
        timer.timeout.emit()
        assert dialog.value() == expected
    jobs.replaced.emit(3, None, None)
    assert not timer.isActive() and dialog.isHidden()
    assert jobs.receivers(REPLACED) == 0
    flush_deletes(qt_app)
    assert parent.findChildren(QProgressDialog) == []
    # A later job of the same kind is not mistaken for this one.
    jobs.replaced.emit(1, None, None)


def test_cancel_reaches_both_controls_until_the_job_reports(qt_app, parent):
    jobs, conversion, edit = Jobs(), Control(), Control()
    assert run(parent, jobs.exported, lambda: True, conversion, edit)
    dialog, = parent.findChildren(QProgressDialog)
    dialog.findChild(QPushButton).click()
    assert (conversion.cancelled, edit.cancelled) == (1, 1)
    # The dialog waits for the job to finish cancelling.
    assert jobs.receivers(EXPORTED) == 1 and poll_timers(dialog)[0].isActive()
    jobs.exported.emit(None, "cancelled")
    assert jobs.receivers(EXPORTED) == 0
    flush_deletes(qt_app)
    assert parent.findChildren(QProgressDialog) == []


@pytest.mark.parametrize("accepted", [True, False])
def test_job_finishing_inside_start_never_starts_polling(qt_app, parent, accepted):
    jobs, conversion, edit = Jobs(), Control(), Control()

    def start():
        jobs.exported.emit("path", None)
        return accepted

    assert run(parent, jobs.exported, start, conversion, edit) is accepted
    dialog, = parent.findChildren(QProgressDialog)
    assert not poll_timers(dialog)[0].isActive() and dialog.isHidden()
    assert jobs.receivers(EXPORTED) == 0
    flush_deletes(qt_app)
    assert parent.findChildren(QProgressDialog) == []


def wait_for(app, predicate):
    deadline = time.monotonic() + 5
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert predicate()


def test_replace_all_and_newline_conversion_use_their_own_signals(qt_app, monkeypatch):
    core = pytest.importorskip("gavi_core")
    if not hasattr(core, "EditableDocument"):
        pytest.skip("editable native extension not built")
    from gavi_desktop.app import EditorWindow

    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))
    monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: ("CRLF", True))
    started = []
    helper = app_module._run_with_progress

    def recording(parent, label, finished, start, controls, value):
        started.append((label, finished))
        return helper(parent, label, finished, start, controls, value)

    monkeypatch.setattr(app_module, "_run_with_progress", recording)
    window = EditorWindow()
    window.show()
    try:
        pane = window.new_document()
        wait_for(qt_app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        QTest.keyClicks(pane.edit_canvas, "foo foo")
        wait_for(qt_app, lambda: pane.edit_pending == 0 and pane.edit_canvas.caret == 7)
        replaced = []
        pane.edit_replaced.connect(lambda *args: replaced.append(args))

        assert window.replace_all_current("foo", "x")
        assert started[-1][0] == app_module.tr("모두 바꾸는 중…")
        assert len(window.findChildren(QProgressDialog)) == 1
        wait_for(qt_app, lambda: replaced and pane.edit_pending == 0 and not pane.edit_saving)
        assert replaced[-1][0] == 2
        flush_deletes(qt_app)
        assert window.findChildren(QProgressDialog) == []
        assert pane.edit_controller._session.document.read(0, 20) == b"x x"

        assert window.normalize_current_newlines()
        assert started[-1][0] == app_module.tr("줄바꿈 변환 중…")
        wait_for(qt_app, lambda: pane.edit_pending == 0 and not pane.edit_saving)
        flush_deletes(qt_app)
        assert window.findChildren(QProgressDialog) == []
        assert not warnings
        assert len(started) == 2
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()
