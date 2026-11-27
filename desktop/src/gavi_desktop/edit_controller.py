"""Serialize edit operations and bounded viewport reads off the GUI thread."""

from bisect import bisect_left
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from threading import Event, RLock

from PySide6.QtCore import QObject, Signal

from .csv_records import MAX_PAGE_ROWS, CsvPageStore, detect_separator
from .edit_page import (
    MAX_COLUMNS,
    PAGE_BYTES,
    caret_row,
    previous_display_row,
    read_edit_page,
)
from .editing import EditingSession, is_boundary, preferred_newline
from .encoding import detect_encoding, export_encoded_copy
from .i18n import N_, error_text, tr
from .model import ScrollCancelled, read_viewport

_NO_PUBLISH = object()
# Publish so that a caret just off screen scrolls only the rows it needs
# (keyboard movement and typing); other jumps start the page at the target.
_NEARBY = object()
_SCANNING_COMMANDS = frozenset(("word_left", "word_right", "paragraph_up", "paragraph_down",
                                "delete_word_left", "delete_word_right", "select_word"))
# replace_finished count when the user cancelled before anything was replaced.
REPLACE_CANCELLED = -1


class EditController(QObject):
    # Python objects keep 64-bit document sizes intact; Signal(int) truncates them.
    updated = Signal(object, object, bool, object)
    copied = Signal(str)
    failed = Signal(str)
    cleanup_warning = Signal(str)
    settled = Signal()
    status = Signal(bool, object)
    save_finished = Signal(object, object)
    encoding_detected = Signal(object)
    export_finished = Signal(object, object)
    csv_ready = Signal(int, object)
    csv_config_failed = Signal(int, str)
    csv_page_ready = Signal(object, object)
    csv_page_failed = Signal(object, str)
    csv_filter_progress = Signal(object, object, object)
    csv_edited = Signal(int)
    csv_edit_failed = Signal(str)
    csv_cell_page_ready = Signal(object, object, object)
    search_finished = Signal(object, object, object, bool)
    select_all_finished = Signal(str, int, object, object, object)
    replace_finished = Signal(int, object, object)
    position_ready = Signal(object, object, object, object)
    viewport_line_ready = Signal(object, object, object, object)
    newline_ready = Signal(object, object, object)
    format_promoted = Signal()
    format_changed = Signal(str, bool)
    # (revision or None, manifest path or None, error text or None) after a crash backup.
    backup_finished = Signal(object, object, object)

    def __init__(self, factory, path=None, parent=None, *, manual_utf8=False,
                 view_encoding="utf-8", manual_encoding=False, open_control=None,
                 expected_source=None, scratch_dir=None, restore=None):
        super().__init__(parent)
        # Where encoded snapshots go (the factory places the added file), and
        # a backup.read_manifest() spec to rebuild the document from instead
        # of opening path.
        self._scratch_dir = scratch_dir
        self._restore = restore
        self._manifest = None
        self._keep_files = False
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gavi-edit")
        self._position_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gavi-position")
        self._lock = RLock()
        self._active = set()
        self._closed = False
        self._session = None
        self._top = 0
        self._display_page = None
        self._display_page_top = None
        self._display_revision = None
        self._display_size = None
        # (revision, first row offset) of the last page sent to the UI.
        self._published_top = None
        self._previous_display_rows = OrderedDict()
        self._rows = 30
        self._factory = factory
        self._path = path
        self._manual_utf8 = manual_utf8
        self._view_encoding = view_encoding
        self._manual_encoding = manual_encoding
        self._open_control = open_control
        self._expected_source = expected_source
        self._started = False
        self._wheel_lines = 0
        self._wheel_queued = False
        self._scroll_generation = 0
        self._csv_store = None
        self._csv_generation = 0
        self._csv_cancel = Event()
        self._search_cancel = Event()
        self._position_cancel = Event()
        self._position_future = None
        self._position_pending = None
        self._newline_cache = None
        self._newline_scanner = None
        self._selected_all_matches = None
        self._rejected_selection_revision = None
        from .position import PositionIndex

        self._position_index = PositionIndex()

    def start(self):
        if self._started:
            raise RuntimeError("controller already started")
        self._started = True
        self._submit(self._open, self._factory, self._path)

    def _submit(self, operation, *args):
        return self._enqueue(self._run, operation, args)

    def _enqueue(self, run, *args):
        with self._lock:
            if self._closed:
                return False
            future = self._pool.submit(run, *args)
            self._active.add(future)
            future.add_done_callback(self._forget)
            return True

    def _forget(self, future):
        with self._lock:
            self._active.discard(future)

    def idle(self):
        with self._lock:
            return not self._active and self._position_future is None

    def document(self):
        """The open document for read-only background work, or None.

        Native document methods lock internally; callers must not edit it.
        """
        with self._lock:
            session = self._session
            return None if self._closed or session is None else session.document

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._csv_cancel.set()
            self._search_cancel.set()
            self._position_cancel.set()
            self._position_pending = None
            self._position_pool.shutdown(wait=False, cancel_futures=True)
            if self._open_control is not None:
                self._open_control.cancel()
            future = self._pool.submit(self._dispose)
            self._active.add(future)
            future.add_done_callback(self._forget)
            self._pool.shutdown(wait=False, cancel_futures=False)

    def _dispose(self):
        self._position_pool.shutdown(wait=True, cancel_futures=True)
        self._close_csv_store()
        session, self._session = self._session, None
        if not self._keep_files and self._manifest is not None:
            # Closed normally: its backup is no longer needed.
            with suppress(OSError):
                self._manifest.unlink(missing_ok=True)
        if session is not None:
            from .encoded_document import EncodedDocument

            if isinstance(session.document, EncodedDocument):
                if self._keep_files:
                    session.document.snapshot.close = lambda: None
                session.document.close()

    def _submit_backup_work(self, operation, *args):
        with self._lock:
            if self._closed:
                return None
            future = self._pool.submit(operation, *args)
            self._active.add(future)
            future.add_done_callback(self._forget)
            return future

    def backup(self, meta):
        """Queue a crash backup after pending edits; returns a Future, or None when closed.

        meta carries the document path and title; the manifest goes next to
        the added file. backup_finished reports the result on the GUI thread.
        """
        return self._submit_backup_work(self._backup, dict(meta))

    def _backup(self, meta):
        try:
            revision, manifest = self._write_backup(meta)
        except Exception as exc:  # a failed backup must not interrupt editing
            self.backup_finished.emit(None, None, error_text(exc))
            raise
        self.backup_finished.emit(revision, manifest, None)
        return revision, manifest

    def _write_backup(self, meta):
        from .backup import (
            BACKUP_COPY_LIMIT,
            manifest_from_state,
            manifest_path,
            write_json,
        )
        from .encoded_document import EncodedDocument
        from .encoded_snapshot import EncodedSnapshot

        session = self._session
        if session is None:
            raise RuntimeError("document is not open")
        document = session.document
        meta["skip_bom"] = self._position_index.skip_bom
        meta.setdefault("kind", "utf8" if meta.get("path") else "new")
        if isinstance(document, EncodedDocument):
            snapshot = document.snapshot
            if not isinstance(snapshot, EncodedSnapshot):
                raise TypeError("documents converted from UTF-8 cannot be backed up")
            identity, size, mtime = document.source._fingerprint
            meta.update(kind="encoded", snapshot=snapshot.path.name, source_encoding=snapshot.source_encoding,
                        source_bom=snapshot.source_bom, model_may_have_bom=document.model_may_have_bom,
                        source_fingerprint=[list(identity) if identity else None, size, mtime])
        state = document.backup_state(BACKUP_COPY_LIMIT)
        manifest = manifest_path(state["added_path"])
        if meta["kind"] == "encoded" and Path(snapshot.path).parent != manifest.parent:
            raise ValueError("snapshot is outside the backup directory")
        if not write_json(manifest, manifest_from_state(state, meta)):
            raise OSError(tr("백업을 기록하지 못했습니다."))
        self._manifest = manifest
        return state["revision"], manifest

    def keep_backup(self, keep=True):
        """Keep (or again delete) the added file, snapshot and manifest when this document closes."""
        return self._submit_backup_work(self._keep_backup, keep)

    def _keep_backup(self, keep):
        session = self._session
        if session is None or (keep and self._manifest is None):
            raise RuntimeError("no backup to keep")
        session.document.keep_scratch(keep)
        self._keep_files = keep

    def discard_backup(self):
        """Remove this document's manifest, e.g. after it became unmodified."""
        return self._submit_backup_work(self._discard_backup)

    def _discard_backup(self):
        manifest, self._manifest = self._manifest, None
        if manifest is not None:
            manifest.unlink(missing_ok=True)

    def wait(self):
        self._pool.shutdown(wait=True, cancel_futures=False)
        self._position_pool.shutdown(wait=True, cancel_futures=True)

    def locate(self, revision, caret, top, top_position=None):
        with self._lock:
            if self._closed or self._session is None:
                return
            self._position_cancel.set()
            cancellation = Event()
            self._position_cancel = cancellation
            request = (self._session.document, revision, caret, top, top_position, cancellation)
            if self._position_future is not None:
                self._position_pending = request
            else:
                self._start_position(request)

    def _start_position(self, request):
        future = self._position_pool.submit(self._position_work, *request)
        self._position_future = future
        future.add_done_callback(self._position_done)

    def _position_done(self, _future):
        with self._lock:
            self._position_future = None
            request, self._position_pending = self._position_pending, None
            if request is not None and not self._closed:
                self._start_position(request)

    def _unchanged_prefix(self, old, new):
        session = self._session
        return None if session is None else session.unchanged_prefix(old, new)

    def _position_work(self, document, revision, caret, top, top_position, cancellation):
        origin = None if top_position is None else (top, *top_position)
        try:
            line, column = self._position_index.locate(document, revision, caret, cancellation.is_set,
                                                       origin=origin, unchanged=self._unchanged_prefix)
        except InterruptedError:
            return
        except Exception:  # noqa: BLE001 - unavailable positions must not interrupt editing
            if not cancellation.is_set():
                self.position_ready.emit(revision, caret, None, None)
            return
        if cancellation.is_set():
            return
        self.position_ready.emit(revision, caret, line, column)
        if top_position is None:
            try:
                top_line, top_column = self._position_index.locate(document, revision, top, cancellation.is_set,
                                                                   unchanged=self._unchanged_prefix)
            except InterruptedError:
                return
            except Exception:  # noqa: BLE001 - unavailable line numbers must not interrupt editing
                top_line = top_column = None
            if not cancellation.is_set():
                self.viewport_line_ready.emit(revision, top, top_line, top_column)
        complete = True
        try:
            from .position import sample_newlines

            if self._newline_cache is not None and self._newline_cache[0] == revision:
                _, newline, complete = self._newline_cache
            else:
                newline, complete = sample_newlines(document, revision, cancellation.is_set)
                if newline == N_("혼합"):
                    complete = True
                self._newline_cache = (revision, newline, complete)
            if not cancellation.is_set():
                self.newline_ready.emit(revision, newline, complete)
        except InterruptedError:
            return
        except Exception:  # noqa: BLE001 - unavailable newline information is nonfatal
            if not cancellation.is_set():
                self.newline_ready.emit(revision, None, False)
        if cancellation.is_set() or complete:
            return
        try:
            from .newline_scan import NewlineScanner

            if self._newline_scanner is None or self._newline_scanner.revision != revision:
                self._newline_scanner = NewlineScanner(document, revision=revision)
            newline = self._newline_scanner.scan(cancellation.is_set)
            if not cancellation.is_set():
                self._newline_cache = (revision, newline, True)
                self.newline_ready.emit(revision, newline, True)
        except InterruptedError:
            return
        except Exception:  # noqa: BLE001 - preserve the labelled sample on scan failure
            return

    def _run(self, operation, args):
        try:
            result = operation(*args)
            if self._session is not None and result is not _NO_PUBLISH:
                self._publish(result is not False, nearby=result is _NEARBY)
        except Exception as exc:  # noqa: BLE001 - worker errors must reach the UI
            self.failed.emit(error_text(exc))
        finally:
            if self._session is not None:
                self.status.emit(self._session.document.modified, self._session.document.size)
            self.settled.emit()

    def _open(self, factory, path):
        if self._restore is not None:
            self._open_backup(self._restore)
            return
        if path is not None and self._view_encoding != "utf-8":
            from .encoded_document import EncodedDocument
            from .encoded_save import TrackedSource
            from .encoded_snapshot import prepare_encoded_snapshot

            source = TrackedSource(path)
            snapshot = None
            try:
                if self._expected_source is not None and source._fingerprint != self._expected_source:
                    raise OSError(tr("파일이 열린 뒤 외부에서 변경되었습니다. 다시 여세요."))
                guess = detect_encoding(source)
                if (not self._manual_encoding and guess.confidence == "ambiguous" and
                        guess.encoding != "ascii"):
                    raise ValueError(tr("인코딩이 모호합니다. 원본 인코딩을 수동으로 선택한 뒤 편집하세요."))
                if self._open_control is None:
                    raise RuntimeError(tr("인코딩 변환 진행 상태를 사용할 수 없습니다."))
                snapshot = prepare_encoded_snapshot(source, self._view_encoding, source_bom=guess.bom,
                                                    directory=self._scratch_dir,
                                                    cancelled=self._open_control.is_cancelled,
                                                    progress=self._open_control.update)
                source.close_read()
                if self._open_control.is_cancelled() or not source.check_unchanged():
                    raise InterruptedError(tr("편집 준비가 취소되었거나 원본이 변경되었습니다."))
                document = EncodedDocument(factory(snapshot.path), source, snapshot)
            except BaseException:
                source.close_read()
                if snapshot is not None:
                    snapshot.close()
                raise
            self._session = EditingSession(document)
            self.encoding_detected.emit(guess)
            return
        document = factory(path)
        guess = detect_encoding(document)
        if guess.encoding not in ("utf-8", "ascii"):
            raise ValueError(tr("UTF-8이 아닌 인코딩이 감지되었거나 인코딩을 판별할 수 없어 편집을 열지 않았습니다."))
        if (guess.encoding == "utf-8" and not guess.bom and not self._manual_utf8 and
                any(candidate in guess.candidates for candidate in ("cp949", "euc-kr"))):
            raise ValueError(tr("UTF-8과 한국어 인코딩이 모두 가능한 표본이라 편집을 열지 않았습니다."))
        self._position_index.skip_bom = bool(guess.bom and guess.encoding == "utf-8")
        self._session = EditingSession(document, start_offset=3 if self._position_index.skip_bom else 0)
        self.encoding_detected.emit(guess)

    def _open_backup(self, spec):
        """Rebuild the document from a backup manifest (see backup.read_manifest)."""
        from types import SimpleNamespace

        from gavi_core import EditableDocument

        native = EditableDocument.restore(str(spec.added_path), spec.added_len, spec.pieces, spec.base,
                                          track_base=spec.kind != "new")
        document = native
        if spec.kind == "encoded":
            from .encoded_document import EncodedDocument
            from .encoded_save import TrackedSource
            from .encoded_snapshot import EncodedSnapshot

            source = TrackedSource(spec.path)
            try:
                if source._fingerprint != spec.source_fingerprint:
                    # Changed since the backup: keep the recorded identity so
                    # saving over it is refused like any external change.
                    source._fingerprint = spec.source_fingerprint
            finally:
                source.close_read()
            snapshot = EncodedSnapshot(Path(spec.snapshot_path), spec.source_encoding, spec.source_bom)
            document = EncodedDocument(native, source, snapshot, model_may_have_bom=spec.model_may_have_bom)
        self._manifest = Path(spec.manifest)
        self._position_index.skip_bom = spec.skip_bom
        self._session = EditingSession(document, start_offset=3 if spec.skip_bom else 0)
        self.encoding_detected.emit(SimpleNamespace(encoding=spec.encoding, bom=spec.bom, confidence="certain",
                                                    candidates=()))

    def _publish(self, ensure_caret=True, nearby=False):
        document = self._session.document
        caret = self._session.selection.caret
        self._top = min(self._top, document.size)
        if not is_boundary(document, self._top):
            self._top = caret
        page = read_edit_page(document, self._top, self._rows, skip_bom=self._position_index.skip_bom)
        if (self._top and page.at_end and document.size <= PAGE_BYTES and
                self._display_revision != document.revision):
            first = read_edit_page(document, 0, self._rows, skip_bom=self._position_index.skip_bom)
            if first.at_end and len(first.lines) + int(first.trailing_empty_unshown) <= self._rows:
                self._top, page = 0, first
        visible = any(line.offsets[0] <= caret <= line.offsets[-1] for line in page.lines)
        if ensure_caret and not visible:
            self._top = (self._reveal_top(document, caret, page) if nearby else
                         self._context_start(document, caret))
            page = read_edit_page(document, self._top, self._rows, skip_bom=self._position_index.skip_bom)
            if caret_row(page.lines, caret) is None:
                # A distant target deep inside a long line: start at its row.
                self._top = self._row_start(document, caret)
                page = read_edit_page(document, self._top, self._rows, skip_bom=self._position_index.skip_bom)
        last_edit = self._session.last_replacement
        previous_revision = self._display_revision
        if (previous_revision is not None and page.revision != previous_revision and
                last_edit is not None and last_edit[:2] == (previous_revision, page.revision)):
            if self._display_size is not None:
                page = replace(page, edit=(previous_revision, last_edit[2], document.size - self._display_size))
            start = page.lines[0].offsets[0]
            # An LF inserted at a standalone CR boundary can turn it into CRLF.
            edit_start = last_edit[2]
            if edit_start > start or (edit_start == start and start > 0 and
                                       document.read(start - 1, 1) != b"\r"):
                page = replace(page, stable_start_revision=previous_revision)
        self._remember_display_page(page)
        self._display_size = document.size
        page = self._with_top_shift(document, page, last_edit)
        if not ensure_caret:
            page = replace(page, follow_caret=False)
        self.updated.emit(page, self._session.selection, document.modified, document.size)

    def _with_top_shift(self, document, page, last_edit):
        """Attach how the first row moved since the last published page.

        Valid when the bytes up to both rows are the same in both revisions:
        no edit, or one replacement starting at or after both rows (Enter on
        the last row scrolls the view down one row).
        """
        top = page.lines[0].offsets[0]
        previous, self._published_top = self._published_top, (page.revision, top)
        if previous is None or previous[1] == top:
            return page
        revision, old_top = previous
        if revision != page.revision and not (
                last_edit is not None and last_edit[:2] == (revision, page.revision) and
                last_edit[2] >= max(old_top, top)):
            return page
        from .position import TopShift, measure_shift

        first = 3 if self._position_index.skip_bom else 0
        try:
            measured = measure_shift(document, old_top, top, first=first)
        except (OSError, ValueError):
            measured = None  # line numbers fall back to the background index
        if measured is None:
            return page
        return replace(page, top_shift=TopShift(revision, old_top, *measured))

    def _reveal_top(self, document, caret, page):
        """Top that shows caret, scrolling only the needed rows when it is near.

        A caret just past either edge of the page (arrow keys, Enter, typing,
        a short paste) keeps the rest of the screen as context. A distant
        target keeps the established jump: its logical line starts the page.
        """
        lines = page.lines
        rows = self._rows
        skip_bom = self._position_index.skip_bom
        if lines and caret > lines[-1].offsets[-1]:
            following = read_edit_page(document, self._top, rows * 2, skip_bom=skip_bom)
            row = caret_row(following.lines, caret)
            if row is not None:
                index = max(0, row - rows + 1)
                return following.lines[index].offsets[0] if index else self._top
        elif lines and caret < lines[0].offsets[0]:
            top = self._row_above(document, self._top, caret)
            if top is not None:
                return top
        return self._context_start(document, caret)

    def _row_above(self, document, top, caret):
        """The nearest row start at or before caret within one screen above top, or None."""
        rows = self._rows
        if top - caret > rows * (MAX_COLUMNS * 4 + 2):
            return None
        raw = document.read(caret, top - caret)
        if raw.count(b"\n") + raw.count(b"\r") - raw.count(b"\r\n") >= rows:
            return None
        known = self._previous_display_rows if self._display_revision == document.revision else {}
        for _ in range(rows):
            previous = known.get(top)
            if previous is None:
                previous = previous_display_row(document, top, skip_bom=self._position_index.skip_bom)
            if previous >= top:
                return None
            top = previous
            if top <= caret:
                return top
        return None

    def _row_start(self, document, caret):
        """Start of a display row showing caret, from two bounded reads."""
        skip_bom = self._position_index.skip_bom
        start = previous_display_row(document, caret, skip_bom=skip_bom) if caret else 0
        page = read_edit_page(document, start, 2, skip_bom=skip_bom)
        row = caret_row(page.lines, caret)
        if row is None:
            return caret
        return page.lines[row].offsets[0] if row else start

    def _remember_display_page(self, page):
        if self._display_revision != page.revision:
            self._previous_display_rows.clear()
            self._display_revision = page.revision
        self._display_page = page
        self._display_page_top = self._top
        self._remember_rows([self._top, *(line.offsets[0] for line in page.lines[1:])])

    def _remember_rows(self, starts):
        for previous, current in pairwise(starts):
            self._previous_display_rows[current] = previous
            self._previous_display_rows.move_to_end(current)
        while len(self._previous_display_rows) > 4096:
            self._previous_display_rows.popitem(last=False)

    def command(self, command, value=None):
        self._search_cancel.set()
        self._position_cancel.set()
        if command == "wheel":
            return self._queue_wheel(value)
        with self._lock:
            self._scroll_generation += 1
            self._wheel_lines = 0
        return self._submit(self._command, command, value)

    def _queue_wheel(self, lines):
        if not lines:
            return False
        with self._lock:
            if self._closed:
                return False
            self._wheel_lines = max(-10000, min(10000, self._wheel_lines + lines))
            if self._wheel_queued:
                return False
            self._wheel_queued = True
            return self._submit(self._drain_wheel)

    def _drain_wheel(self):
        completed = False
        try:
            while True:
                with self._lock:
                    lines = self._wheel_lines
                    self._wheel_lines = 0
                    generation = self._scroll_generation
                    if not lines:
                        self._wheel_queued = False
                        completed = True
                        return False
                original_top = self._top
                try:
                    self._move_display_rows(lines, generation)
                except ScrollCancelled:
                    self._top = original_top
                    continue
                self._publish(False)
        finally:
            if not completed:
                with self._lock:
                    self._wheel_queued = False

    def _move_display_rows(self, lines, generation):
        document = self._session.document
        cancelled = lambda: generation != self._scroll_generation
        while lines:
            if cancelled():
                raise ScrollCancelled()
            if lines < 0:
                if self._top == 0:
                    return
                previous = self._previous_display_rows.get(self._top)
                if previous is None:
                    try:
                        previous = previous_display_row(document, self._top,
                                                        skip_bom=self._position_index.skip_bom,
                                                        cancelled=cancelled)
                    except InterruptedError as exc:
                        raise ScrollCancelled() from exc
                if previous >= self._top:
                    return
                self._top = previous
                lines += 1
                continue
            if (self._display_page_top != self._top or
                    (len(self._display_page.lines) < 2 and not self._display_page.at_end)):
                page = read_edit_page(document, self._top, max(2, self._rows), skip_bom=self._position_index.skip_bom)
                self._remember_display_page(page)
            page = self._display_page
            if len(page.lines) < 2:
                return
            step = min(lines, len(page.lines) - 1)
            self._top = page.lines[step].offsets[0]
            lines -= step

    def _vertical_display(self, direction, extend=False, cancelled=lambda: False):
        """Move by visible fragments without scanning an entire logical line."""
        if direction not in (-1, 1):
            raise ValueError("invalid vertical direction")
        if cancelled():
            raise InterruptedError("vertical movement cancelled")
        session = self._session
        document = session.document
        caret = session.selection.caret
        page, top = self._display_page, self._display_page_top
        if page is None or page.revision != document.revision or not any(
                line.offsets[0] <= caret <= line.offsets[-1] for line in page.lines):
            top = self._context_start(document, caret)
            page = read_edit_page(document, top, max(32, self._rows),
                                  skip_bom=self._position_index.skip_bom)
        current = None
        for index, line in enumerate(page.lines):
            if line.offsets[0] <= caret <= line.offsets[-1]:
                if line.continued and caret == line.offsets[-1]:
                    if index + 1 < len(page.lines) and page.lines[index + 1].offsets[0] == caret:
                        continue
                    page = read_edit_page(document, caret, 2, skip_bom=self._position_index.skip_bom)
                    top = caret
                    current = 0
                    break
                current = index
                break
        if current is None:
            raise OSError("caret is outside the bounded edit page")
        line = page.lines[current]
        column = session._preferred_column
        if column is None:
            column = bisect_left(line.offsets, caret)
        if direction > 0:
            if current + 1 < len(page.lines):
                target = page.lines[current + 1]
            elif page.at_end:
                return
            else:
                following = read_edit_page(document, line.offsets[0], 2,
                                           skip_bom=self._position_index.skip_bom)
                if len(following.lines) < 2:
                    return
                target = following.lines[1]
        elif current:
            target = page.lines[current - 1]
        else:
            if top == 0:
                return
            previous = self._previous_display_rows.get(top)
            if previous is None:
                previous = previous_display_row(document, top,
                                                skip_bom=self._position_index.skip_bom,
                                                cancelled=cancelled)
            if previous >= top:
                return
            target = read_edit_page(document, previous, 1,
                                    skip_bom=self._position_index.skip_bom).lines[0]
        if cancelled():
            raise InterruptedError("vertical movement cancelled")
        # A continued row's last offset is also the next row's first offset.
        # The canvas assigns that shared position to the next row, so do not
        # target it when moving to this row; otherwise Up can get stuck.
        last_column = len(target.offsets) - 1 - int(target.continued and len(target.offsets) > 1)
        session.move(target.offsets[min(column, last_column)], extend)
        session._preferred_column = column

    def _page_display(self, direction, extend=False):
        """PageUp/PageDown: move the view and the caret one screen of display rows.

        One row of the previous screen stays visible; the caret keeps its
        screen row and preferred column. The last page stays full and the
        first page starts at the document start. Reads are bounded pages
        around the view, so no index or whole-line scan is needed.
        """
        session = self._session
        document = session.document
        skip_bom = self._position_index.skip_bom
        rows = self._rows
        step = max(1, rows - 1)
        caret = session.selection.caret
        page = self._display_page
        if page is None or page.revision != document.revision or self._display_page_top != self._top:
            page = read_edit_page(document, self._top, rows, skip_bom=skip_bom)
            self._remember_display_page(page)
        row = caret_row(page.lines, caret)
        if row is None:
            # The caret was scrolled out of view: page from its own row.
            self._top = self._row_start(document, caret)
            page = read_edit_page(document, self._top, rows, skip_bom=skip_bom)
            self._remember_display_page(page)
            row = caret_row(page.lines, caret) or 0
        line = page.lines[row]
        column = session._preferred_column
        if column is None:
            column = bisect_left(line.offsets, caret)
        top = self._top
        if direction > 0:
            starts, complete = self._display_row_starts(top, step + rows)
            moved = min(step, len(starts) - 1)
            if complete:
                moved = min(moved, max(0, len(starts) - rows))
            top = starts[moved]
        else:
            moved = 0
            while moved < step and top > 0:
                previous = self._previous_display_rows.get(top)
                if previous is None:
                    previous = previous_display_row(document, top, skip_bom=skip_bom)
                if previous >= top:
                    break
                top = previous
                moved += 1
        self._top = top
        page = read_edit_page(document, top, rows, skip_bom=skip_bom)
        self._remember_display_page(page)
        target = page.lines[max(0, min(len(page.lines) - 1, row + direction * (step - moved)))]
        last_column = len(target.offsets) - 1 - int(target.continued and len(target.offsets) > 1)
        session.move(target.offsets[min(column, last_column)], extend)
        session._preferred_column = column

    def _display_row_starts(self, top, count):
        """Starts of up to count display rows from top, and whether the document ends among them."""
        document = self._session.document
        starts = []
        offset = top
        while True:
            page = read_edit_page(document, offset, max(2, count - len(starts)),
                                  skip_bom=self._position_index.skip_bom)
            found = [offset, *(line.offsets[0] for line in page.lines[1:])]
            if page.at_end and not page.trailing_empty_unshown:
                starts.extend(found)
                complete = len(starts) <= count
                break
            if len(starts) + len(found) >= count or len(found) < 2:
                starts.extend(found)
                complete = False
                break
            # The last row may be cut by the page size; read on from its start.
            starts.extend(found[:-1])
            offset = found[-1]
        starts = starts[:count]
        self._remember_rows(starts)
        return starts, complete

    def _show_document_end(self):
        """Ctrl+End shows a full last page, as the scrollbar end does, unless the end is in view."""
        document = self._session.document
        page = self._display_page
        if (page is not None and page.revision == document.revision and self._display_page_top == self._top
                and caret_row(page.lines, self._session.selection.caret) is not None):
            return
        self._seek(document.size)

    def select(self, anchor, caret, revision):
        self._search_cancel.set()
        self._position_cancel.set()
        return self._submit(self._select, anchor, caret, revision)

    def clear_selected_matches(self):
        with self._lock:
            self._selected_all_matches = None

    def search(self, text, *, from_start=False, case_sensitive=True, backward=False, from_end=False):
        self._position_cancel.set()
        with self._lock:
            self._search_cancel.set()
            self._search_cancel = Event()
            cancellation = self._search_cancel
        return self._submit(self._search, text, cancellation, from_start, case_sensitive, backward, from_end)

    def _search(self, text, cancellation, from_start, case_sensitive, backward=False, from_end=False):
        from .search import find_previous_utf8, find_utf8

        try:
            self._selected_all_matches = None
            session = self._session
            if backward:
                end = session.document.size if from_end else max(session.start_offset, session.selection.bounds[0])
                found = find_previous_utf8(session.document, text, end, cancellation.is_set,
                                           start=session.start_offset, case_sensitive=case_sensitive)
                can_wrap = not from_end and end < session.document.size
            else:
                start = session.start_offset if from_start else max(session.start_offset, session.selection.bounds[1])
                found = find_utf8(session.document, text, start, cancellation.is_set, case_sensitive=case_sensitive)
                can_wrap = not from_start and start > session.start_offset
            if cancellation.is_set():
                return _NO_PUBLISH
            if found is not None:
                self._session.select(*found)
            self.search_finished.emit(found, None, cancellation, can_wrap)
            if found is None:
                return _NO_PUBLISH
        except InterruptedError:
            return _NO_PUBLISH
        except Exception as exc:  # noqa: BLE001 - report search failures to the UI
            self.search_finished.emit(None, error_text(exc), cancellation, False)
            return _NO_PUBLISH

    def select_all_matches(self, text, *, case_sensitive=True):
        self._position_cancel.set()
        with self._lock:
            self._search_cancel.set()
            self._search_cancel = Event()
            cancellation = self._search_cancel
        return self._submit(self._select_all_matches, text, cancellation, case_sensitive)

    def _select_all_matches(self, text, cancellation, case_sensitive):
        from .search import count_utf8

        try:
            document = self._session.document
            count, first = count_utf8(document, text, self._session.start_offset, cancellation.is_set,
                                      case_sensitive=case_sensitive)
            if cancellation.is_set():
                return _NO_PUBLISH
            if first is not None:
                self._session.select(*first)
                self._selected_all_matches = (document.revision, text, count, case_sensitive)
                self._publish(True)
            else:
                self._selected_all_matches = None
            self.select_all_finished.emit(text, count, first, None, cancellation)
            return _NO_PUBLISH
        except InterruptedError:
            return _NO_PUBLISH
        except Exception as exc:  # noqa: BLE001 - report search failures to the UI
            self.select_all_finished.emit(text, 0, None, error_text(exc), cancellation)
            return _NO_PUBLISH

    def replace_one(self, find_text, replace_text, *, case_sensitive=True):
        self._position_cancel.set()
        with self._lock:
            self._search_cancel.set()
            self._search_cancel = Event()
            cancellation = self._search_cancel
            self._scroll_generation += 1
            self._wheel_lines = 0
        return self._submit(self._replace_one, find_text, replace_text, cancellation, case_sensitive)

    def _replace_one(self, find_text, replace_text, cancellation, case_sensitive=True):
        from .search import MAX_PATTERN, find_utf8

        try:
            needle = find_text.encode("utf-8", errors="strict")
            if not needle or len(needle) > MAX_PATTERN:
                raise ValueError(tr("검색어는 UTF-8 기준 1~4096바이트여야 합니다."))
            replacement = replace_text.encode("utf-8", errors="strict")
            if len(replacement) > MAX_PATTERN:
                raise ValueError(tr("바꿀 텍스트는 UTF-8 기준 4096바이트 이하여야 합니다."))
            session = self._session
            document = session.document
            self._selected_all_matches = None
            start, end = session.selection.bounds
            start = max(session.start_offset, start)
            if end - start == len(needle) and document.read(start, len(needle)) == needle:
                target = (start, end)
            else:
                target = find_utf8(document, find_text, start, cancellation.is_set, case_sensitive=case_sensitive)
                if cancellation.is_set():
                    self.replace_finished.emit(REPLACE_CANCELLED, None, None)
                    return _NO_PUBLISH
            if target is None:
                self.replace_finished.emit(0, None, None)
                return _NO_PUBLISH
            session.select(*target)
            warning = session.replace(replace_text)
            if warning:
                self.cleanup_warning.emit(warning)
            # The replacement is already applied: a cancelled look-ahead must
            # still publish the new page and report the replacement.
            try:
                next_found = find_utf8(document, find_text, session.selection.bounds[1], cancellation.is_set,
                                       case_sensitive=case_sensitive)
            except InterruptedError:
                next_found = None
            if not cancellation.is_set() and next_found is not None:
                session.select(*next_found)
            self._publish(True)
            self.replace_finished.emit(1, next_found, None)
            return _NO_PUBLISH
        except InterruptedError:
            self.replace_finished.emit(REPLACE_CANCELLED, None, None)
            return _NO_PUBLISH
        except Exception as exc:  # noqa: BLE001 - report replace failures to the UI
            self.replace_finished.emit(0, None, error_text(exc))
            return _NO_PUBLISH

    def replace_all(self, find_text, replace_text, conversion_control=None, edit_control=None, *, case_sensitive=True):
        self._position_cancel.set()
        with self._lock:
            self._search_cancel.set()
            self._scroll_generation += 1
            self._wheel_lines = 0
        return self._submit(self._replace_all, find_text, replace_text, conversion_control, edit_control, case_sensitive)

    def _replace_all(self, find_text, replace_text, conversion_control, edit_control, case_sensitive):
        import os
        import tempfile

        from .encoding import ExportProgress
        from .search import replace_all_utf8

        if conversion_control is None:
            conversion_control = ExportProgress()
        if edit_control is None:
            try:
                from gavi_core import SaveControl

                edit_control = SaveControl()
            except (ImportError, AttributeError):
                edit_control = None
        path = None
        try:
            self._selected_all_matches = None
            document = self._session.document
            revision = document.revision
            fd, path = tempfile.mkstemp(prefix="gavi-replace-", suffix=".tmp")
            with os.fdopen(fd, "wb") as output:
                count = replace_all_utf8(
                    document, find_text, replace_text, output,
                    start=self._session.start_offset,
                    cancelled=conversion_control.is_cancelled,
                    progress=conversion_control.update,
                    expected_revision=revision, case_sensitive=case_sensitive,
                )
            if conversion_control.is_cancelled():
                raise InterruptedError("conversion cancelled")
            if count == 0:
                self.replace_finished.emit(0, None, None)
                return _NO_PUBLISH
            self._session.replace_all_from_file(path, revision, edit_control)
            self._top = min(self._top, self._session.document.size)
            self._publish(True)
        except InterruptedError:
            self.replace_finished.emit(REPLACE_CANCELLED, None, None)
            return _NO_PUBLISH
        except Exception as exc:  # noqa: BLE001 - report replace failures to the UI
            self.replace_finished.emit(0, None, error_text(exc))
            return _NO_PUBLISH
        finally:
            if path is not None:
                try:
                    os.unlink(path)
                except OSError as exc:
                    self.failed.emit(tr("임시 파일을 삭제하지 못했습니다: {path}: {error}", path=path, error=error_text(exc)))
        self.replace_finished.emit(count, None, None)
        return _NO_PUBLISH

    def set_rows(self, rows):
        return self._submit(self._set_rows, rows)

    def seek(self, offset):
        self._search_cancel.set()
        self._position_cancel.set()
        with self._lock:
            self._scroll_generation += 1
            self._wheel_lines = 0
        return self._submit(self._seek, offset)

    def _seek(self, offset):
        document = self._session.document
        offset = max(0, min(offset, document.size))
        if offset == document.size and offset:
            self._top = read_viewport(document, offset, self._rows).offset
        else:
            self._top = self._context_start(document, offset)
        while self._top and not is_boundary(document, self._top):
            self._top -= 1
        return False

    @staticmethod
    def _context_start(document, offset):
        start = max(0, offset - 65536)
        raw = document.read(start, offset - start)
        if len(raw) != offset - start:
            raise OSError("document read truncated")
        newline = max(raw.rfind(b"\n"), raw.rfind(b"\r"))
        result = start + newline + 1 if newline >= 0 else start
        while result and not is_boundary(document, result):
            result -= 1
        return result

    def save(self, path, control, transaction=None):
        return self._submit(self._save, path, control, transaction)

    def save_with_encoding(self, path, target, bom, control, transaction):
        self._position_cancel.set()
        self._search_cancel.set()
        return self._submit(self._save_with_encoding, path, target, bom, control, transaction)

    def export(self, path, target, bom, newline, control):
        return self._submit(self._export, path, target, bom, newline, control)

    def normalize_newlines(self, newline, conversion_control, edit_control):
        self._position_cancel.set()
        self._search_cancel.set()
        return self._submit(self._normalize_newlines, newline, conversion_control, edit_control)

    def csv_configure(self, separator, generation, query=None, sort=None):
        with self._lock:
            self._csv_cancel.set()
            self._csv_cancel = Event()
            return self._submit(self._csv_configure, separator, generation, query, sort, self._csv_cancel)

    def csv_page(self, start, token, count=MAX_PAGE_ROWS):
        return self._submit(self._csv_page, start, token, count, self._csv_cancel)

    def csv_filter_step(self, token):
        return self._enqueue(self._csv_filter_step, token, self._csv_cancel)

    def csv_edit(self, row, column, value, revision):
        return self._submit(self._csv_edit, row, column, value, revision)

    def csv_cell_page(self, start, end, cursor, revision, token):
        return self._submit(self._csv_cell_page, start, end, cursor, revision, token)

    def _csv_cell_page(self, start, end, cursor, revision, token):
        try:
            from .csv_records import read_cell_page

            page = read_cell_page(self._session.document, start, end, cursor, revision)
        except Exception as exc:  # noqa: BLE001 - report worker failures to the dialog
            self.csv_cell_page_ready.emit(token, None, error_text(exc))
            return _NO_PUBLISH
        self.csv_cell_page_ready.emit(token, page, None)
        return _NO_PUBLISH

    def csv_cancel(self):
        with self._lock:
            self._csv_cancel.set()
            self._enqueue(self._close_csv_store)

    def _close_csv_store(self):
        store, self._csv_store = self._csv_store, None
        if store is not None:
            store.close()

    def _csv_configure(self, separator, generation, query, sort, cancellation):
        if cancellation.is_set():
            return _NO_PUBLISH
        try:
            self._close_csv_store()
            if separator == b"auto":
                separator = detect_separator(self._session.document)
            if cancellation.is_set():
                return _NO_PUBLISH
            self._csv_store = CsvPageStore(self._session, separator, query, sort)
        except Exception as exc:  # noqa: BLE001 - keep the text view available
            self.csv_config_failed.emit(generation, error_text(exc))
            return _NO_PUBLISH
        self._csv_generation = generation
        self.csv_ready.emit(generation, separator)
        return _NO_PUBLISH

    def _csv_page(self, start, token, count, cancellation):
        try:
            if self._csv_store is None or token[0] != self._csv_generation:
                return _NO_PUBLISH
            page = self._csv_store.page(start, count, cancelled=cancellation.is_set)
        except Exception as exc:  # noqa: BLE001 - report asynchronous page errors to the model
            self.csv_page_failed.emit(token, error_text(exc))
            return _NO_PUBLISH
        self.csv_page_ready.emit(token, page)
        return _NO_PUBLISH

    def _csv_filter_step(self, token, cancellation):
        if cancellation.is_set() or self._csv_store is None or token[0] != self._csv_generation:
            return
        try:
            progress = self._csv_store.advance_filter(cancellation.is_set)
        except Exception as exc:  # noqa: BLE001 - report native, disk and CSV errors to the pane
            if self._csv_store.sort is not None:
                with suppress(OSError):
                    self._csv_store.close()
            if not cancellation.is_set():
                self.csv_filter_progress.emit(token, None, error_text(exc))
            return
        if not cancellation.is_set():
            self.csv_filter_progress.emit(token, progress, None)

    def _csv_edit(self, row, column, value, revision):
        try:
            if self._csv_store is None or self._session.document.revision != revision:
                raise ValueError(tr("문서가 변경되어 셀 편집을 적용하지 않았습니다."))
            self._csv_store.replace_cell(row, column, value)
        except Exception as exc:  # noqa: BLE001 - report asynchronous edit errors to the model
            self.csv_edit_failed.emit(error_text(exc))
            return _NO_PUBLISH
        self.csv_edited.emit(self._session.document.revision)

    def _set_rows(self, rows):
        rows = max(1, min(200, rows))
        document = self._session.document if self._session is not None else None
        if document is not None and rows > self._rows and self._top and document.size <= PAGE_BYTES:
            first = read_edit_page(document, 0, rows, skip_bom=self._position_index.skip_bom)
            if first.at_end and len(first.lines) + int(first.trailing_empty_unshown) <= rows:
                self._top = 0
        self._rows = rows
        return False

    def _select(self, anchor, caret, revision):
        """Apply offsets the UI read from the page it showed at ``revision``.

        The UI page lags behind queued edits (an IME commit just before a
        click, fast typing on a long line). Such offsets are mapped through
        this session's own replacements; anything else is rejected. ``anchor``
        None keeps the current anchor (drag and Shift+click).
        """
        self._selected_all_matches = None
        session = self._session
        mapped = self._selection_offsets((caret,) if anchor is None else (anchor, caret), revision)
        if mapped is None:
            return _NO_PUBLISH
        session.select(session.selection.anchor if anchor is None else mapped[0], mapped[-1])

    def _selection_offsets(self, offsets, revision):
        mapped = self._session.map_offsets(offsets, revision)
        if mapped is not None:
            self._rejected_selection_revision = None
        elif revision != self._rejected_selection_revision:
            # One warning per stale page, including a drag or a double-click.
            self._rejected_selection_revision = revision
            raise ValueError(tr("문서가 변경되어 선택을 적용하지 않았습니다."))
        return mapped

    def _select_word(self, offset, revision, preedit_suffix="", *, cancelled=None):
        session = self._session
        mapped = self._selection_offsets((offset,), revision)
        if mapped is None:
            return _NO_PUBLISH
        target = mapped[0]
        if preedit_suffix:
            # An input method can confirm a different candidate from the
            # preview. Apply a hit inside the preview only if its bytes match.
            suffix = preedit_suffix.encode("utf-8")
            target -= len(suffix)
            if target < session.start_offset or session.document.read(target, len(suffix)) != suffix:
                return False
        if cancelled is None:
            session.select_word(target)
        else:
            session.select_word(target, cancelled)
        # The word was double-clicked where it is shown: keep the page.
        return False

    def _save(self, path, control, transaction):
        try:
            if transaction is None:
                warning = self._session.document.save(path, control)
            else:
                warning = transaction(self._session.document, path, control)
        except Exception as exc:
            self.save_finished.emit(path, error_text(exc))
            raise
        self.save_finished.emit(path, None)
        if warning:
            self.cleanup_warning.emit(warning)

    def _save_with_encoding(self, path, target, bom, control, transaction):
        from .encoded_document import EncodedDocument, promote_utf8_document

        try:
            document = self._session.document
            if not isinstance(document, EncodedDocument):
                document = promote_utf8_document(document, path, model_has_bom=self._position_index.skip_bom)
                self._session.document = document
                self.format_promoted.emit()
            warning = transaction(document, path, target, bom, control)
        except Exception as exc:
            self.save_finished.emit(path, error_text(exc))
            raise
        self.format_changed.emit(target, bom)
        self.save_finished.emit(path, None)
        if warning:
            self.cleanup_warning.emit(warning)

    def _export(self, path, target, bom, newline, control):
        try:
            document = self._session.document
            revision, prefix = document.read_versioned(0, min(3, document.size))
            from .encoded_document import EncodedDocument

            model_has_signature = (document.model_may_have_bom if isinstance(document, EncodedDocument)
                                   else self._position_index.skip_bom)
            source_bom = model_has_signature and prefix == b"\xef\xbb\xbf"
            warning = export_encoded_copy(document, path, target, source_bom=source_bom,
                                          target_bom=bom, newline=newline,
                                          cancelled=control.is_cancelled, progress=control.update,
                                          expected_revision=revision)
        except Exception as exc:
            self.export_finished.emit(path, error_text(exc))
            raise
        self.export_finished.emit(path, None)
        if warning:
            self.cleanup_warning.emit(warning)

    def _normalize_newlines(self, newline, conversion_control, edit_control):
        import os
        import tempfile

        from .encoding import transcode_to_staging

        path = None
        try:
            document = self._session.document
            revision = document.revision
            fd, path = tempfile.mkstemp(prefix="gavi-newlines-", suffix=".tmp")
            with os.fdopen(fd, "wb") as output:
                transcode_to_staging(document, output, "utf-8", "utf-8", newline=newline,
                                     cancelled=conversion_control.is_cancelled,
                                     progress=conversion_control.update, expected_revision=revision)
            if conversion_control.is_cancelled():
                raise InterruptedError("conversion cancelled")
            self._session.replace_all_from_file(path, revision, edit_control)
            self._top = 0
        except Exception as exc:
            self.export_finished.emit(None, error_text(exc))
            raise
        finally:
            if path is not None:
                try:
                    os.unlink(path)
                except OSError as exc:
                    self.failed.emit(tr("임시 파일을 삭제하지 못했습니다: {path}: {error}", path=path, error=error_text(exc)))
        self.export_finished.emit(None, None)

    def _scan_cancelled(self):
        return self._closed

    def _scanning_command(self, session, command, value):
        """Word and paragraph keys, which may read a very long run or line.

        Each read checks for close() and for a changed document, and a stopped
        scan applies no selection or deletion.
        """
        cancelled = self._scan_cancelled
        try:
            if command in ("word_left", "word_right"):
                getattr(session, command)(bool(value), cancelled)
            elif command in ("paragraph_up", "paragraph_down"):
                session.paragraph(-1 if command == "paragraph_up" else 1, bool(value), cancelled)
            elif command in ("delete_word_left", "delete_word_right"):
                getattr(session, command)(cancelled)
            else:
                return self._select_word(*value, cancelled=cancelled)
        except InterruptedError:
            return _NO_PUBLISH
        return _NEARBY

    def _command(self, command, value):
        session = self._session
        if session is None:
            raise RuntimeError(tr("문서를 열지 못했습니다."))
        if (command == "copy" and self._selected_all_matches is not None and
                self._selected_all_matches[0] == session.document.revision):
            from .editing import MAX_CLIPBOARD_BYTES

            revision, pattern, count, case_sensitive = self._selected_all_matches
            if not case_sensitive:
                from io import BytesIO

                from .search import iter_insensitive_matches

                document = session.document
                output = BytesIO()
                for start, end in iter_insensitive_matches(document, pattern, session.start_offset, lambda: False,
                                                           expected_revision=revision):
                    separator = b"\n" if output.tell() else b""
                    if output.tell() + len(separator) + end - start > MAX_CLIPBOARD_BYTES:
                        raise ValueError(tr("클립보드 복사는 64 MiB까지 지원합니다."))
                    output.write(separator)
                    output.write(document.read(start, end - start))
                self.copied.emit(output.getvalue().decode("utf-8"))
                return _NO_PUBLISH
            total_bytes = len(pattern.encode("utf-8")) * count + max(0, count - 1)
            if total_bytes > MAX_CLIPBOARD_BYTES:
                raise ValueError(tr("클립보드 복사는 64 MiB까지 지원합니다."))
            self.copied.emit("\n".join([pattern] * count))
            return _NO_PUBLISH
        self._selected_all_matches = None
        if command == "ime_replace":
            session.ime_replace(*value)
        elif command == "newline":
            document = session.document
            cached = self._newline_cache
            styles = {"LF": "\n", "CRLF": "\r\n", "CR": "\r"}
            if cached is not None and cached[0] == document.revision and cached[2] and cached[1] in styles:
                newline = styles[cached[1]]
            else:
                newline = preferred_newline(document, session.selection.bounds[0])
            session.replace(newline)
        elif command == "insert" or command == "paste":
            warning = session.replace(value)
            if warning:
                self.cleanup_warning.emit(warning)
        elif command in _SCANNING_COMMANDS:
            return self._scanning_command(session, command, value)
        elif command in ("left", "right", "home", "end"):
            getattr(session, command)(bool(value))
        elif command in ("up", "down"):
            self._vertical_display(-1 if command == "up" else 1, bool(value))
        elif command in ("page_up", "page_down"):
            self._page_display(-1 if command == "page_up" else 1, bool(value))
        elif command == "select_all":
            session.select_all()
            # Selecting everything must not scroll the view to the caret.
            return False
        elif command in ("backspace", "delete", "undo", "redo"):
            getattr(session, command)()
        elif command == "document_home":
            session.move(0, bool(value))
        elif command == "document_end":
            session.move(session.document.size, bool(value))
            self._show_document_end()
        elif command == "goto":
            session.move(value)
            return None
        elif command in ("copy", "cut"):
            self.copied.emit(getattr(session, command)())
            if command == "copy":
                # Copying changes neither text nor caret: keep the view (Ctrl+A, Ctrl+C).
                return False
        else:
            raise ValueError(tr("지원하지 않는 편집 명령입니다."))
        return _NEARBY
