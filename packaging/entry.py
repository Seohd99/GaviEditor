"""Entry point for the portable application and its packaged smoke test."""
import sys

# A missing native engine must fail at startup, not select the Python fallback.
import gavi_core  # require the bundled native engine at startup


def main():
    if len(sys.argv) == 2 and sys.argv[1] == "--packaging-smoke-test":
        import ctypes
        import os
        import tempfile
        import time
        from ctypes import wintypes
        from pathlib import Path

        import PySide6
        from gavi_desktop.app import EditorWindow
        from gavi_desktop.editing import EditingSession
        from PySide6.QtCore import Qt, QTimer
        from PySide6.QtGui import QColor, QInputMethodEvent, QTextCharFormat
        from PySide6.QtWidgets import (
            QApplication,
            QFileDialog,
            QInputDialog,
            QMessageBox,
        )

        if not getattr(sys, "frozen", False):
            raise RuntimeError("Packaging smoke test must run from the bundled executable")
        bundle = Path(sys._MEIPASS).resolve()
        for module in (gavi_core, sys.modules["gavi_core.gavi_core"], PySide6):
            if not Path(module.__file__).resolve().is_relative_to(bundle):
                raise RuntimeError(f"Runtime module is outside the bundle: {module.__name__}")
        module_name = ctypes.windll.kernel32.GetModuleFileNameW
        module_name.argtypes = [wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
        module_name.restype = wintypes.DWORD
        dll_path = ctypes.create_unicode_buffer(32768)
        if not module_name(sys.dllhandle, dll_path, len(dll_path)) or not Path(dll_path.value).resolve().is_relative_to(bundle):
            raise RuntimeError("Python runtime DLL is outside the bundle")
        app = QApplication(sys.argv[:1])
        document = gavi_core.EditableDocument()
        document.replace(0, 0, b"old")
        session = EditingSession(document)
        session.select_all()
        large_text = "한글\n" * 150_000
        session.replace(large_text)
        session.select_all()
        if session.copy() != large_text or not session.undo() or document.read(0, 8) != b"old":
            raise RuntimeError("Packaged large clipboard edit failed")
        errors = []
        QMessageBox.warning = lambda *_args: errors.append(_args[2])
        QMessageBox.question = lambda *_args: QMessageBox.StandardButton.Discard
        with tempfile.TemporaryDirectory() as directory:
            from gavi_desktop.encoded_boundaries import BoundaryIndex
            from gavi_desktop.encoded_view import read_page
            from gavi_desktop.model import CachedReader

            legacy_path = Path(directory) / "legacy.txt"
            legacy_path.write_bytes(b"x" + "가".encode("cp949") * 700_000)
            legacy_reader = CachedReader(gavi_core.FileReader(str(legacy_path)))
            legacy_reader.boundary_index = BoundaryIndex(legacy_reader, "cp949")
            legacy_reader.boundary_index.build()
            legacy_page = read_page(legacy_reader, 1_000_000, 1, "cp949")
            if legacy_page.boundary_uncertain or legacy_page.offset != 999_999 or not legacy_page.lines[0].startswith("가가"):
                raise RuntimeError("Packaged legacy character boundary lookup failed")
            del legacy_reader.boundary_index
            del legacy_reader
            path = Path(directory) / "sample.csv"
            path.write_bytes(b"name,value\nold,text\n")
            # Never read or write the user's font preference from the smoke test.
            os.environ["GAVI_EDITOR_CONFIG_DIR"] = str(Path(directory) / "config")
            window = EditorWindow()
            window.show()
            selected = []

            def select_read_mode():
                dialog = QApplication.activeModalWidget()
                if isinstance(dialog, QMessageBox):
                    for button in dialog.buttons():
                        if button.text() == "읽기 모드":
                            selected.append(True)
                            button.click()
                            return
                    dialog.reject()

            def wait_for(predicate, description="editor update"):
                deadline = time.monotonic() + 10
                while not predicate() and time.monotonic() < deadline and not errors:
                    app.processEvents()
                    time.sleep(0.01)
                if errors:
                    raise RuntimeError(f"Packaged editor error: {errors[-1]}")
                if not predicate():
                    raise RuntimeError(f"Packaged smoke test timed out waiting for {description}")

            try:
                QTimer.singleShot(0, select_read_mode)
                if not window.open_paths([str(path)]) or not selected:
                    raise RuntimeError("Packaged file open mode dialog failed")
                wait_for(lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
                pane = window.tabs.currentWidget()
                wait_for(lambda: pane.viewer.top_line == 1)
                wait_for(lambda: pane._view_newline_label.text() == "줄바꿈 LF")
                from gavi_desktop.font_dialog import FontSettingsDialog
                from gavi_desktop.font_settings import font_settings
                from PySide6.QtCore import QPoint, QPointF
                from PySide6.QtGui import QWheelEvent

                fonts = font_settings()
                default_size = fonts.default_point_size()
                QApplication.sendEvent(pane.viewer.viewport(), QWheelEvent(
                    QPointF(5, 5), QPointF(5, 5), QPoint(), QPoint(0, 120), Qt.MouseButton.NoButton,
                    Qt.KeyboardModifier.ControlModifier, Qt.ScrollPhase.NoScrollPhase, False))
                if fonts.point_size() != default_size + 1 or pane.viewer.font().pointSize() != default_size + 1:
                    raise RuntimeError("Packaged Ctrl+wheel font zoom failed")
                FontSettingsDialog(fonts, window).deleteLater()
                if not fonts.flush() or not (Path(directory) / "config" / "GaviEditor.ini").is_file():
                    raise RuntimeError("Packaged font settings were not saved")
                fonts.reset_size()
                fonts.flush()
                from gavi_desktop.i18n import (
                    install_qt_translations,
                    remove_qt_translations,
                )
                from PySide6.QtWidgets import QDialogButtonBox

                if not install_qt_translations(app, "ko"):
                    raise RuntimeError("Packaged Korean Qt translations were not found")
                buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Discard)
                if buttons.buttons()[0].text() != "저장 안 함":
                    raise RuntimeError("Packaged Qt button translation mismatch")
                remove_qt_translations(app)
                pane.start_csv(b",")
                wait_for(lambda: pane.csv_model is not None and pane.csv_model.rowCount() == 1)
                table = pane.csv_model
                if table.data(table.index(0, 0)) != "old":
                    raise RuntimeError("Packaged CSV read failed")
                pane.csv_view.setCurrentIndex(table.index(0, 0))
                pane.show_csv_cell()
                dialog = pane._cell_dialog
                if dialog is None:
                    raise RuntimeError("Packaged cell detail did not open")
                wait_for(lambda: dialog.token is None and pane.edit_pending == 0)
                if dialog.text.toPlainText() != "old":
                    raise RuntimeError("Packaged cell detail read failed")
                dialog.close()
                if not table.setData(table.index(0, 1), 'new,"value"', Qt.ItemDataRole.EditRole):
                    raise RuntimeError("Packaged CSV edit failed")
                wait_for(lambda: pane.edit_pending == 0 and pane.edit_dirty)
                if not window.save_current():
                    raise RuntimeError("Packaged save did not start")
                wait_for(lambda: pane.edit_pending == 0 and not pane.edit_dirty)
                if path.read_bytes() != b'name,value\nold,"new,""value"""\n':
                    raise RuntimeError("Packaged CSV save failed")
                encoded_path = Path(directory) / "utf16.txt"
                encoded_path.write_bytes(b"\xff\xfe" + "한글".encode("utf-16-le"))
                fonts.set_open_mode("edit")
                if not fonts.flush() or not window.open_paths([str(encoded_path)]):
                    raise RuntimeError("Packaged remembered edit mode failed")
                fonts.set_open_mode("ask")
                fonts.flush()
                wait_for(lambda: window.tabs.count() == 2 and window.tabs.currentWidget().first_page)
                encoded_pane = window.tabs.currentWidget()
                wait_for(lambda: encoded_pane.edit_controller is not None and encoded_pane.edit_pending == 0 and
                         encoded_pane.edit_canvas.isEnabled())
                encoded_pane._edit_command("insert", "앞")
                wait_for(lambda: encoded_pane.edit_pending == 0 and encoded_pane.edit_dirty)
                if not window.save_current():
                    raise RuntimeError("Packaged UTF-16 save did not start")
                wait_for(lambda: encoded_pane.edit_pending == 0 and not encoded_pane.edit_dirty)
                if encoded_path.read_bytes() != b"\xff\xfe" + "앞한글".encode("utf-16-le"):
                    raise RuntimeError("Packaged UTF-16 save failed")
                wait_for(lambda: encoded_pane.edit_canvas.top_line == 1 and
                         "1줄 2열" in encoded_pane.statusBar().currentMessage() and
                         "줄바꿈 없음" in encoded_pane.statusBar().currentMessage())
                overwrite_path = Path(directory) / "overwrite.txt"
                overwrite_path.write_bytes(b"previous")
                QFileDialog.getSaveFileName = lambda *_args: (str(overwrite_path), "")
                QMessageBox.question = lambda *_args: (QMessageBox.StandardButton.Yes
                                                       if _args[1] == "덮어쓰기"
                                                       else QMessageBox.StandardButton.Discard)
                encoded_pane._edit_command("insert", "새")
                wait_for(lambda: encoded_pane.edit_pending == 0 and encoded_pane.edit_dirty)
                if not window.save_current(True):
                    raise RuntimeError("Packaged overwrite did not start")
                wait_for(lambda: encoded_pane.edit_pending == 0 and not encoded_pane.edit_dirty)
                if overwrite_path.read_bytes() != b"\xff\xfe" + "앞새한글".encode("utf-16-le"):
                    raise RuntimeError("Packaged overwrite content mismatch")
                conversion_path = Path(directory) / "convert.txt"
                conversion_path.write_bytes(b"\xff\xfe" + "가\r\n나".encode("utf-16-le"))
                window.open_file(str(conversion_path))
                wait_for(lambda: window.tabs.count() == 3 and window.tabs.currentWidget().first_page)
                conversion_pane = window.tabs.currentWidget()
                selections = iter((("UTF-8", True), ("LF", True)))
                QInputDialog.getItem = lambda *_args: next(selections)
                QMessageBox.question = lambda *_args: (QMessageBox.StandardButton.Yes
                                                       if _args[1] == "현재 파일 변환"
                                                       else QMessageBox.StandardButton.No)
                if not window.export_current(True):
                    raise RuntimeError("Packaged conversion did not start")
                wait_for(lambda: conversion_pane.edit_pending == 0 and conversion_pane.first_page and
                         conversion_pane.reader.view_encoding == "utf-8")
                if conversion_path.read_bytes() != "가\n나".encode():
                    raise RuntimeError("Packaged conversion content mismatch")
                conversion_pane.begin_edit()
                wait_for(lambda: conversion_pane.edit_pending == 0 and conversion_pane.edit_canvas.isEnabled())
                QInputDialog.getItem = lambda *_args: ("CRLF", True)
                if not window.normalize_current_newlines():
                    raise RuntimeError("Packaged edit newline conversion did not start")
                wait_for(lambda: conversion_pane.edit_pending == 0 and conversion_pane.edit_dirty)
                conversion_pane._edit_command("undo", None)
                wait_for(lambda: conversion_pane.edit_pending == 0 and not conversion_pane.edit_dirty)
                conversion_pane._edit_command("redo", None)
                wait_for(lambda: conversion_pane.edit_pending == 0 and conversion_pane.edit_dirty)
                if not window.save_current():
                    raise RuntimeError("Packaged converted edit save did not start")
                wait_for(lambda: conversion_pane.edit_pending == 0 and not conversion_pane.edit_dirty)
                if conversion_path.read_bytes() != "가\r\n나".encode():
                    raise RuntimeError("Packaged edit newline conversion mismatch")
                QInputDialog.getItem = lambda *_args: ("CP949", True)
                QMessageBox.question = lambda *_args: (QMessageBox.StandardButton.Yes
                                                       if _args[1] == "인코딩 변경 저장"
                                                       else QMessageBox.StandardButton.Discard)
                if not window.save_current_with_encoding():
                    raise RuntimeError("Packaged edit encoding conversion did not start")
                wait_for(lambda: conversion_pane.edit_pending == 0 and not conversion_pane.edit_saving)
                if conversion_path.read_bytes() != "가\r\n나".encode("cp949"):
                    raise RuntimeError("Packaged edit encoding conversion mismatch")
                conversion_pane._edit_command("undo", None)
                wait_for(lambda: conversion_pane.edit_pending == 0 and conversion_pane.edit_dirty)
                if not window.save_current():
                    raise RuntimeError("Packaged save after encoding conversion did not start")
                wait_for(lambda: conversion_pane.edit_pending == 0 and not conversion_pane.edit_dirty)
                if conversion_path.read_bytes() != "가\n나".encode("cp949"):
                    raise RuntimeError("Packaged save after encoding conversion mismatch")
                conversion_pane._edit_command("document_home", False)
                conversion_pane._edit_command("newline", None)
                wait_for(lambda: conversion_pane.edit_pending == 0 and conversion_pane.edit_dirty)
                if not window.save_current():
                    raise RuntimeError("Packaged newline save did not start")
                wait_for(lambda: conversion_pane.edit_pending == 0 and not conversion_pane.edit_dirty)
                if conversion_path.read_bytes() != "\n가\n나".encode("cp949"):
                    raise RuntimeError("Packaged newline format mismatch")
                bom_path = Path(directory) / "bom.txt"
                bom_path.write_bytes(b"\xef\xbb\xbfhello")
                window.open_file(str(bom_path))
                wait_for(lambda: window.tabs.count() == 4 and window.tabs.currentWidget().first_page)
                bom_pane = window.tabs.currentWidget()
                bom_pane.begin_edit()
                wait_for(lambda: bom_pane.edit_pending == 0 and bom_pane.edit_canvas.isEnabled())
                bom_pane._edit_command("insert", "X")
                wait_for(lambda: bom_pane.edit_pending == 0 and bom_pane.edit_dirty)
                if not window.save_current():
                    raise RuntimeError("Packaged BOM save did not start")
                wait_for(lambda: bom_pane.edit_pending == 0 and not bom_pane.edit_dirty)
                if bom_path.read_bytes() != b"\xef\xbb\xbfXhello":
                    raise RuntimeError("Packaged BOM edit moved the signature")
                fmt = QTextCharFormat()
                fmt.setForeground(QColor("red"))
                fmt.setFontUnderline(True)
                attributes = [QInputMethodEvent.Attribute(QInputMethodEvent.AttributeType.TextFormat, 0, 1, fmt),
                              QInputMethodEvent.Attribute(QInputMethodEvent.AttributeType.Cursor, 1, 1)]
                QApplication.sendEvent(bom_pane.edit_canvas, QInputMethodEvent("a", attributes))
                composition = bom_pane.edit_canvas._composition_layout()
                if composition is None or composition[1].text() != "Xahello" or not composition[1].formats():
                    raise RuntimeError("Packaged IME preedit layout mismatch")
                ime = QInputMethodEvent()
                ime.setCommitString("Z", -1, 1)
                QApplication.sendEvent(bom_pane.edit_canvas, ime)
                wait_for(lambda: bom_pane.edit_pending == 0 and bom_pane.edit_dirty)
                if not window.save_current():
                    raise RuntimeError("Packaged IME replacement save did not start")
                wait_for(lambda: bom_pane.edit_pending == 0 and not bom_pane.edit_dirty)
                if bom_path.read_bytes() != b"\xef\xbb\xbfZhello":
                    raise RuntimeError("Packaged IME replacement mismatch")

                from gavi_desktop.csv_filter import CsvFilterQuery
                from gavi_desktop.csv_sort import CsvSortQuery

                ordered_path = Path(directory) / "order.csv"
                original_csv = b"id,score,status\na,10,keep\nb,0,skip\nc,2,keep\n"
                ordered_path.write_bytes(original_csv)
                window.open_file(str(ordered_path))
                wait_for(lambda: window.tabs.count() == 5 and window.current_session().first_page, "CSV order file")
                ordered_pane = window.current_session()
                ordered_pane.start_csv(b",")
                wait_for(lambda: ordered_pane.csv_model is not None and ordered_pane.csv_model.rowCount() == 3,
                         "CSV order table")
                ordered_table = ordered_pane.csv_model

                def ordered_ids():
                    return [ordered_table.data(ordered_table.index(row, 0))
                            for row in range(ordered_table.rowCount())]

                ordered_pane._set_csv_filter(CsvFilterQuery(2, "keep", False))
                wait_for(lambda: ordered_table.complete and ordered_ids() == ["a", "c"], "CSV column filter")
                ordered_pane._set_csv_sort(CsvSortQuery(1, False, True))
                wait_for(lambda: ordered_table.complete and ordered_ids() == ["c", "a"], "CSV integer sort")
                ordered_pane._set_csv_filter(None)
                wait_for(lambda: ordered_table.complete and ordered_ids() == ["b", "c", "a"], "CSV filter reset")
                if ordered_path.read_bytes() != original_csv:
                    raise RuntimeError("Packaged CSV row ordering changed the source file")

                markdown_path = Path(directory) / "notes.md"
                markdown_path.write_bytes(b"# Smoke title\n\n**bold text**\n")
                window.open_file(str(markdown_path))
                wait_for(lambda: window.tabs.count() == 6 and window.current_session().first_page, "Markdown file")
                markdown_pane = window.current_session()
                wait_for(lambda: markdown_pane.viewer._syntax is not None and
                         markdown_pane.viewer._syntax.line_ranges(0, "# Smoke title"), "native Markdown highlighting")
                if not window.markdown_action.isEnabled():
                    raise RuntimeError("Packaged Markdown preview action is disabled")
                wait_for(lambda: markdown_pane._markdown_view is not None, "Markdown preview")
                if markdown_pane._markdown_view.toPlainText() != "Smoke title\nbold text":
                    raise RuntimeError("Packaged Markdown preview content mismatch")
                window.markdown_action.trigger()
                if markdown_pane.markdown_preview_active():
                    raise RuntimeError("Packaged Markdown preview did not return to the source view")
                window.markdown_action.trigger()
                wait_for(lambda: markdown_pane._markdown_view is not None, "Markdown preview toggle")
                window.markdown_action.trigger()
                if markdown_pane.markdown_preview_active():
                    raise RuntimeError("Packaged Markdown preview did not close after re-open")
            finally:
                window.close()
                window._registration_pool.shutdown(wait=True)
                for pane in window._retired:
                    pane.pool.shutdown(wait=True)
                    if pane.edit_controller is not None:
                        pane.edit_controller.wait()
                        pane.edit_controller._session = None
                    pane.reader = None
        app.quit()
        return 0

    from gavi_desktop.launcher import main as app_main

    return app_main()


if __name__ == "__main__":
    sys.exit(main())
