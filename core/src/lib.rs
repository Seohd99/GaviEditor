use pyo3::exceptions::{PyOSError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};
use std::fs::{File, Metadata};
use std::io::{self, Read, Seek, SeekFrom};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::SystemTime;

mod csv_filter;
mod csv_sort;
pub mod edit_document;
mod file_identity;
pub mod piece_tree;
pub mod syntax;

const MAX_READ: usize = 1024 * 1024;
const INDEX_CHUNK: usize = 64 * 1024;
const INDEX_STRIDE: u64 = 1024;

#[derive(Clone)]
struct Fingerprint {
    size: u64,
    modified: Option<SystemTime>,
}
impl Fingerprint {
    fn from_metadata(meta: &Metadata) -> Self {
        Self {
            size: meta.len(),
            modified: meta.modified().ok(),
        }
    }
    fn matches(&self, meta: &Metadata) -> bool {
        self.size == meta.len() && self.modified == meta.modified().ok()
    }
}

struct IndexState {
    checkpoints: Vec<(u64, u64)>, // zero-based line number and byte offset
    scanned: u64,
    lines: u64,
    newline_kinds: NewlineKinds,
    running: bool,
    complete: bool,
    cancelled: bool,
    error: Option<String>,
}
impl Default for IndexState {
    fn default() -> Self {
        Self {
            checkpoints: vec![(0, 0)],
            scanned: 0,
            lines: 1,
            newline_kinds: NewlineKinds::default(),
            running: false,
            complete: false,
            cancelled: false,
            error: None,
        }
    }
}

struct Reader {
    path: PathBuf,
    file: Mutex<File>,
    fingerprint: Fingerprint,
    index: Mutex<IndexState>,
    cancel: AtomicBool,
}
impl Reader {
    fn unchanged(&self) -> io::Result<bool> {
        let path_meta = match std::fs::metadata(&self.path) {
            Ok(m) => m,
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(false),
            Err(e) => return Err(e),
        };
        let file = self
            .file
            .lock()
            .map_err(|_| io::Error::other("file lock poisoned"))?;
        Ok(self.fingerprint.matches(&path_meta) && self.fingerprint.matches(&file.metadata()?))
    }
    fn read_at(&self, offset: u64, length: usize) -> io::Result<Vec<u8>> {
        let mut file = self
            .file
            .lock()
            .map_err(|_| io::Error::other("file lock poisoned"))?;
        file.seek(SeekFrom::Start(offset))?;
        let mut buf = vec![0; length];
        let mut used = 0;
        while used < length {
            match file.read(&mut buf[used..]) {
                Ok(0) => break,
                Ok(n) => used += n,
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(e) => return Err(e),
            }
        }
        buf.truncate(used);
        Ok(buf)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum NewlineKind {
    Lf,
    Cr,
    CrLf,
}
impl NewlineKind {
    const ORDER: [Self; 3] = [Self::Lf, Self::Cr, Self::CrLf];
    fn name(self) -> &'static str {
        match self {
            Self::Lf => "LF",
            Self::Cr => "CR",
            Self::CrLf => "CRLF",
        }
    }
    fn bit(self) -> u8 {
        1 << self as u8
    }
}

/// Newline kinds seen so far, kept as bits so a pass allocates nothing per line.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
struct NewlineKinds(u8);
impl NewlineKinds {
    fn insert(&mut self, kind: NewlineKind) {
        self.0 |= kind.bit();
    }
    fn contains(self, kind: NewlineKind) -> bool {
        self.0 & kind.bit() != 0
    }
    /// Names in the fixed order LF, CR, CRLF, independent of discovery order.
    fn names(self) -> Vec<&'static str> {
        NewlineKind::ORDER
            .into_iter()
            .filter(|&kind| self.contains(kind))
            .map(NewlineKind::name)
            .collect()
    }
}

// Calls emit once per logical newline, including CRLF spanning chunks. A CR
// ending a chunk stays pending until the next byte or `finish` decides
// whether it is CR or CRLF, so its kind is never reported early.
#[derive(Default)]
struct Newlines {
    pending_cr: Option<u64>,
}
impl Newlines {
    fn feed(&mut self, bytes: &[u8], start: u64, mut emit: impl FnMut(u64)) {
        self.feed_kinds(bytes, start, |end, _| emit(end));
    }
    fn feed_kinds(&mut self, bytes: &[u8], start: u64, mut emit: impl FnMut(u64, NewlineKind)) {
        for (i, &byte) in bytes.iter().enumerate() {
            let pos = start + i as u64;
            if let Some(cr) = self.pending_cr.take() {
                if byte == b'\n' {
                    emit(pos + 1, NewlineKind::CrLf);
                    continue;
                }
                emit(cr + 1, NewlineKind::Cr);
            }
            match byte {
                b'\r' => self.pending_cr = Some(pos),
                b'\n' => emit(pos + 1, NewlineKind::Lf),
                _ => {}
            }
        }
    }
    fn finish(&mut self, mut emit: impl FnMut(u64)) {
        self.finish_kinds(|end, _| emit(end));
    }
    fn finish_kinds(&mut self, mut emit: impl FnMut(u64, NewlineKind)) {
        if let Some(cr) = self.pending_cr.take() {
            emit(cr + 1, NewlineKind::Cr);
        }
    }
}

/// Line count, sparse checkpoints and newline kinds gathered in one pass.
struct LineTally {
    lines: u64,
    next_checkpoint: u64,
    kinds: NewlineKinds,
}
impl Default for LineTally {
    fn default() -> Self {
        Self {
            lines: 1,
            next_checkpoint: INDEX_STRIDE,
            kinds: NewlineKinds::default(),
        }
    }
}
impl LineTally {
    /// Counts a newline ending at `offset` and returns a checkpoint when the
    /// line starting there has a zero-based number that is a multiple of
    /// `INDEX_STRIDE`. A running target replaces the `%` test without needing
    /// `u64::is_multiple_of`, which only exists since Rust 1.87.
    fn record(&mut self, offset: u64, kind: NewlineKind) -> Option<(u64, u64)> {
        self.kinds.insert(kind);
        let line = self.lines;
        self.lines += 1;
        if line != self.next_checkpoint {
            return None;
        }
        self.next_checkpoint += INDEX_STRIDE;
        Some((line, offset))
    }
    fn publish(&self, state: &mut IndexState) {
        state.lines = self.lines;
        state.newline_kinds = self.kinds;
    }
}

fn window_endings(bytes: &[u8]) -> Vec<usize> {
    let mut scanner = Newlines::default();
    let mut offsets = Vec::new();
    scanner.feed(bytes, 0, |end| offsets.push(end as usize));
    scanner.finish(|end| offsets.push(end as usize));
    offsets
}

fn run_index(reader: Arc<Reader>) -> io::Result<()> {
    // The indexer needs an independent file position and lock from UI reads.
    let mut file = File::open(&reader.path)?;
    if !reader.fingerprint.matches(&file.metadata()?) || !reader.unchanged()? {
        return Err(io::Error::other("file changed during indexing"));
    }
    let mut scanner = Newlines::default();
    let mut tally = LineTally::default();
    let mut pos = 0u64;
    let mut bytes = vec![0; INDEX_CHUNK];
    while pos < reader.fingerprint.size {
        if reader.cancel.load(Ordering::Relaxed) {
            return Ok(());
        }
        let count = (reader.fingerprint.size - pos).min(INDEX_CHUNK as u64) as usize;
        file.read_exact(&mut bytes[..count]).map_err(|error| {
            if error.kind() == io::ErrorKind::UnexpectedEof {
                io::Error::new(io::ErrorKind::UnexpectedEof, "file changed during indexing")
            } else {
                error
            }
        })?;
        let mut checkpoints = Vec::new();
        scanner.feed_kinds(&bytes[..count], pos, |offset, kind| {
            checkpoints.extend(tally.record(offset, kind));
        });
        pos += count as u64;
        let mut state = reader
            .index
            .lock()
            .map_err(|_| io::Error::other("index lock poisoned"))?;
        state.checkpoints.extend(checkpoints);
        state.scanned = pos;
        tally.publish(&mut state);
    }
    if reader.cancel.load(Ordering::Relaxed) {
        return Ok(());
    }
    let mut last = None;
    scanner.finish_kinds(|offset, kind| last = tally.record(offset, kind));
    if !reader.fingerprint.matches(&file.metadata()?) || !reader.unchanged()? {
        return Err(io::Error::other("file changed during indexing"));
    }
    let mut state = reader
        .index
        .lock()
        .map_err(|_| io::Error::other("index lock poisoned"))?;
    state.checkpoints.extend(last);
    tally.publish(&mut state);
    state.complete = true;
    Ok(())
}

/// Little-endian u32 starts and ends and u8 kinds for Python's array('I').
fn spans_to_bytes<'py>(
    py: Python<'py>,
    spans: &syntax::Spans,
) -> (
    Bound<'py, PyBytes>,
    Bound<'py, PyBytes>,
    Bound<'py, PyBytes>,
) {
    let starts: Vec<u8> = spans.starts.iter().flat_map(|v| v.to_le_bytes()).collect();
    let ends: Vec<u8> = spans.ends.iter().flat_map(|v| v.to_le_bytes()).collect();
    (
        PyBytes::new_bound(py, &starts),
        PyBytes::new_bound(py, &ends),
        PyBytes::new_bound(py, &spans.kinds),
    )
}

#[pyclass]
struct FileReader {
    inner: Arc<Reader>,
}
#[pymethods]
impl FileReader {
    #[new]
    fn new(path: PathBuf) -> PyResult<Self> {
        let path = std::fs::canonicalize(path)?;
        let file = File::open(&path)?;
        let fingerprint = Fingerprint::from_metadata(&file.metadata()?);
        Ok(Self {
            inner: Arc::new(Reader {
                path,
                file: Mutex::new(file),
                fingerprint,
                index: Mutex::new(IndexState::default()),
                cancel: AtomicBool::new(false),
            }),
        })
    }
    #[getter]
    fn size(&self) -> u64 {
        self.inner.fingerprint.size
    }
    fn read<'py>(
        &self,
        py: Python<'py>,
        offset: u64,
        length: usize,
    ) -> PyResult<Bound<'py, PyBytes>> {
        if length > MAX_READ {
            return Err(PyValueError::new_err("read length must not exceed 1 MiB"));
        }
        let bytes = py.allow_threads(|| self.inner.read_at(offset, length))?;
        Ok(PyBytes::new_bound(py, &bytes))
    }
    // Offsets are exclusive byte positions relative to the returned window.
    // CRLF is one newline only when both bytes occur in this window; callers
    // joining windows must reconcile a CRLF that spans their boundary.
    fn read_window<'py>(
        &self,
        py: Python<'py>,
        offset: u64,
        length: usize,
    ) -> PyResult<(Bound<'py, PyBytes>, Vec<usize>)> {
        if length > MAX_READ {
            return Err(PyValueError::new_err("read length must not exceed 1 MiB"));
        }
        let (bytes, offsets) = py.allow_threads(|| -> io::Result<_> {
            let bytes = self.inner.read_at(offset, length)?;
            let offsets = window_endings(&bytes);
            Ok((bytes, offsets))
        })?;
        Ok((PyBytes::new_bound(py, &bytes), offsets))
    }
    fn check_unchanged(&self, py: Python<'_>) -> PyResult<bool> {
        Ok(py.allow_threads(|| self.inner.unchanged())?)
    }
    /// Colour the whole file when it is at most `limit` bytes of valid UTF-8.
    /// Returns little-endian u32 start and end byte offsets and u8 kinds, or
    /// None when the text is not UTF-8 or `control` cancelled the pass.
    #[pyo3(signature = (language, limit, control=None))]
    #[allow(clippy::type_complexity)]
    fn highlight<'py>(
        &self,
        py: Python<'py>,
        language: &str,
        limit: u64,
        control: Option<PyRef<'_, SaveControl>>,
    ) -> PyResult<
        Option<(
            Bound<'py, PyBytes>,
            Bound<'py, PyBytes>,
            Bound<'py, PyBytes>,
        )>,
    > {
        let language = syntax::Language::from_name(language)
            .ok_or_else(|| PyValueError::new_err("unsupported highlight language"))?;
        let size = self.inner.fingerprint.size;
        if size > limit || size > u32::MAX as u64 {
            return Err(PyValueError::new_err("file exceeds the highlighting limit"));
        }
        let state = control.map(|control| Arc::clone(&control.state));
        let reader = Arc::clone(&self.inner);
        let result = py.allow_threads(move || -> PyResult<Option<syntax::Spans>> {
            let cancelled = || {
                state
                    .as_ref()
                    .is_some_and(|state| state.cancelled.load(Ordering::Relaxed))
            };
            if !reader.unchanged()? {
                return Err(PyOSError::new_err("file changed during highlighting"));
            }
            let mut text = Vec::with_capacity(size as usize);
            while (text.len() as u64) < size {
                if cancelled() {
                    return Ok(None);
                }
                let count = (size - text.len() as u64).min(MAX_READ as u64) as usize;
                let bytes = reader.read_at(text.len() as u64, count)?;
                if bytes.is_empty() {
                    return Err(PyOSError::new_err("file changed during highlighting"));
                }
                text.extend_from_slice(&bytes);
            }
            if !reader.unchanged()? {
                return Err(PyOSError::new_err("file changed during highlighting"));
            }
            if std::str::from_utf8(&text).is_err() {
                return Ok(None);
            }
            if let Some(state) = &state {
                state.total.store(size, Ordering::Relaxed);
            }
            let progress = |position: usize| {
                if let Some(state) = &state {
                    state.done.store(position as u64, Ordering::Relaxed);
                    state.cancelled.load(Ordering::Relaxed)
                } else {
                    false
                }
            };
            Ok(syntax::highlight(&text, language, &progress).ok())
        })?;
        Ok(result.map(|spans| spans_to_bytes(py, &spans)))
    }
    fn start_indexing(&self) -> PyResult<bool> {
        let mut state = self
            .inner
            .index
            .lock()
            .map_err(|_| PyOSError::new_err("index lock poisoned"))?;
        if state.running {
            return Ok(false);
        }
        *state = IndexState::default();
        state.running = true;
        self.inner.cancel.store(false, Ordering::Relaxed);
        let reader = Arc::clone(&self.inner);
        let spawned = thread::Builder::new()
            .name("gavi-index".into())
            .spawn(move || {
                let result = run_index(Arc::clone(&reader));
                if let Ok(mut state) = reader.index.lock() {
                    state.running = false;
                    state.cancelled = reader.cancel.load(Ordering::Relaxed) && !state.complete;
                    if let Err(error) = result {
                        state.error = Some(error.to_string());
                    }
                }
            });
        if let Err(error) = spawned {
            state.running = false;
            return Err(PyOSError::new_err(error.to_string()));
        }
        Ok(true)
    }
    fn cancel_indexing(&self) {
        self.inner.cancel.store(true, Ordering::Relaxed);
    }
    fn index_status<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let state = self
            .inner
            .index
            .lock()
            .map_err(|_| PyOSError::new_err("index lock poisoned"))?;
        let result = PyDict::new_bound(py);
        result.set_item("scanned_bytes", state.scanned)?;
        result.set_item("lines", state.lines)?;
        result.set_item("running", state.running)?;
        result.set_item("complete", state.complete)?;
        result.set_item("cancelled", state.cancelled)?;
        result.set_item("error", &state.error)?;
        // Kinds resolved so far; final only once `complete` is true.
        result.set_item("newline_kinds", state.newline_kinds.names())?;
        Ok(result)
    }

    // Only expose checkpoints inside the indexed prefix; consumers can scan
    // forward from this point without waiting for the rest of the file.
    fn line_checkpoint(&self, offset: u64) -> PyResult<Option<(u64, u64)>> {
        if offset > self.inner.fingerprint.size {
            return Err(PyValueError::new_err("offset exceeds file size"));
        }
        let state = self
            .inner
            .index
            .lock()
            .map_err(|_| PyOSError::new_err("index lock poisoned"))?;
        if offset > state.scanned {
            return Ok(None);
        }
        let i = state
            .checkpoints
            .partition_point(|&(_, position)| position <= offset)
            - 1;
        Ok(Some(state.checkpoints[i]))
    }
    // Returns None when the requested line has not been indexed or does not exist.
    fn line_offset(&self, py: Python<'_>, line: u64) -> PyResult<Option<u64>> {
        let (base_line, base_offset, scanned, known_lines) = {
            let state = self
                .inner
                .index
                .lock()
                .map_err(|_| PyOSError::new_err("index lock poisoned"))?;
            if line >= state.lines {
                return Ok(None);
            }
            let i = state.checkpoints.partition_point(|&(n, _)| n <= line) - 1;
            let (n, offset) = state.checkpoints[i];
            (n, offset, state.scanned, state.lines)
        };
        if line == base_line {
            return Ok(Some(base_offset));
        }
        let reader = Arc::clone(&self.inner);
        py.allow_threads(move || -> PyResult<Option<u64>> {
            let mut scanner = Newlines::default();
            let mut current = base_line;
            let mut pos = base_offset;
            while pos < scanned {
                let count = (scanned - pos).min(INDEX_CHUNK as u64) as usize;
                let bytes = reader.read_at(pos, count)?;
                if bytes.is_empty() {
                    return Err(PyOSError::new_err("file changed during lookup"));
                }
                let mut found = None;
                scanner.feed(&bytes, pos, |offset| {
                    current += 1;
                    if current == line {
                        found = Some(offset);
                    }
                });
                if found.is_some() {
                    return Ok(found);
                }
                pos += bytes.len() as u64;
            }
            if scanned == reader.fingerprint.size && line < known_lines {
                let mut found = None;
                scanner.finish(|offset| {
                    current += 1;
                    if current == line {
                        found = Some(offset);
                    }
                });
                return Ok(found);
            }
            Ok(None)
        })
    }
}

#[pyclass]
struct SaveControl {
    state: Arc<SaveState>,
}

struct SaveState {
    cancelled: AtomicBool,
    done: AtomicU64,
    total: AtomicU64,
}

#[pymethods]
impl SaveControl {
    #[new]
    fn new() -> Self {
        Self {
            state: Arc::new(SaveState {
                cancelled: AtomicBool::new(false),
                done: AtomicU64::new(0),
                total: AtomicU64::new(0),
            }),
        }
    }

    fn cancel(&self) {
        self.state.cancelled.store(true, Ordering::Relaxed);
    }

    #[getter]
    fn done(&self) -> u64 {
        self.state.done.load(Ordering::Relaxed)
    }

    #[getter]
    fn total(&self) -> u64 {
        self.state.total.load(Ordering::Relaxed)
    }
}

#[pyclass]
struct EditableDocument {
    inner: Mutex<edit_document::EditDocument>,
}

#[pyclass]
struct OverwriteTarget {
    inner: edit_document::OverwriteTarget,
}

#[pymethods]
impl OverwriteTarget {
    #[new]
    fn new(path: PathBuf) -> PyResult<Self> {
        Ok(Self {
            inner: edit_document::OverwriteTarget::capture(&path)?,
        })
    }

    fn check(&self, path: PathBuf) -> PyResult<()> {
        Ok(self.inner.check(&path)?)
    }
}

#[pymethods]
impl EditableDocument {
    #[new]
    #[pyo3(signature = (path=None, scratch_dir=None))]
    fn new(path: Option<PathBuf>, scratch_dir: Option<PathBuf>) -> PyResult<Self> {
        Ok(Self {
            inner: Mutex::new(edit_document::EditDocument::open_in(
                path.as_deref(),
                scratch_dir.as_deref(),
            )?),
        })
    }

    /// Rebuild a document from backup_state() output; see EditDocument::restore.
    /// base is (path, size, modified_ns, identity) or None for a new document.
    #[staticmethod]
    #[pyo3(signature = (added_path, added_len, pieces, base=None, track_base=false))]
    #[allow(clippy::type_complexity)]
    fn restore(
        py: Python<'_>,
        added_path: PathBuf,
        added_len: u64,
        pieces: Vec<(bool, u64, u64)>,
        base: Option<(PathBuf, u64, Option<u64>, Option<(u64, u64)>)>,
        track_base: bool,
    ) -> PyResult<Self> {
        let base = base.map(
            |(path, size, modified_ns, identity)| edit_document::BackupBase {
                path,
                size,
                modified_ns,
                identity,
            },
        );
        let document = py.allow_threads(|| {
            edit_document::EditDocument::restore(
                base.as_ref(),
                track_base,
                &added_path,
                added_len,
                &pieces,
            )
        })?;
        Ok(Self {
            inner: Mutex::new(document),
        })
    }

    /// Describe the document for a crash backup without copying it.
    fn backup_state<'py>(&self, py: Python<'py>, copy_limit: u64) -> PyResult<Bound<'py, PyDict>> {
        let state = py.allow_threads(|| -> PyResult<edit_document::BackupState> {
            Ok(self
                .inner
                .lock()
                .map_err(|_| PyOSError::new_err("document lock poisoned"))?
                .backup_state(copy_limit)?)
        })?;
        let result = PyDict::new_bound(py);
        result.set_item(
            "base",
            state
                .base
                .map(|base| (base.path, base.size, base.modified_ns, base.identity)),
        )?;
        result.set_item("pieces", state.pieces)?;
        result.set_item("added_path", state.added_path)?;
        result.set_item("added_len", state.added_len)?;
        result.set_item("revision", state.revision)?;
        result.set_item("size", state.len)?;
        Ok(result)
    }

    #[getter]
    fn scratch_path(&self, py: Python<'_>) -> PyResult<PathBuf> {
        py.allow_threads(|| {
            Ok(self
                .inner
                .lock()
                .map_err(|_| PyOSError::new_err("document lock poisoned"))?
                .scratch_path()
                .to_path_buf())
        })
    }

    /// Keep (true) or delete (false) the added file when the document is dropped.
    fn keep_scratch(&self, py: Python<'_>, keep: bool) -> PyResult<()> {
        py.allow_threads(|| {
            self.inner
                .lock()
                .map_err(|_| PyOSError::new_err("document lock poisoned"))?
                .keep_scratch(keep);
            Ok(())
        })
    }

    #[getter]
    fn size(&self, py: Python<'_>) -> PyResult<u64> {
        py.allow_threads(|| {
            Ok(self
                .inner
                .lock()
                .map_err(|_| PyOSError::new_err("document lock poisoned"))?
                .len())
        })
    }

    #[getter]
    fn modified(&self, py: Python<'_>) -> PyResult<bool> {
        py.allow_threads(|| {
            Ok(self
                .inner
                .lock()
                .map_err(|_| PyOSError::new_err("document lock poisoned"))?
                .modified())
        })
    }

    #[getter]
    fn revision(&self, py: Python<'_>) -> PyResult<u64> {
        py.allow_threads(|| {
            Ok(self
                .inner
                .lock()
                .map_err(|_| PyOSError::new_err("document lock poisoned"))?
                .revision())
        })
    }

    fn check_unchanged(&self, py: Python<'_>) -> PyResult<bool> {
        py.allow_threads(|| -> PyResult<bool> {
            Ok(self
                .inner
                .lock()
                .map_err(|_| PyOSError::new_err("document lock poisoned"))?
                .unchanged()?)
        })
    }

    fn read<'py>(
        &self,
        py: Python<'py>,
        offset: u64,
        length: usize,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let bytes = py.allow_threads(|| -> PyResult<Vec<u8>> {
            Ok(self
                .inner
                .lock()
                .map_err(|_| PyOSError::new_err("document lock poisoned"))?
                .read(offset, length)?)
        })?;
        Ok(PyBytes::new_bound(py, &bytes))
    }

    fn read_versioned<'py>(
        &self,
        py: Python<'py>,
        offset: u64,
        length: usize,
    ) -> PyResult<(u64, Bound<'py, PyBytes>)> {
        let (revision, bytes) = py.allow_threads(|| -> PyResult<(u64, Vec<u8>)> {
            let mut document = self
                .inner
                .lock()
                .map_err(|_| PyOSError::new_err("document lock poisoned"))?;
            let bytes = document.read(offset, length)?;
            Ok((document.revision(), bytes))
        })?;
        Ok((revision, PyBytes::new_bound(py, &bytes)))
    }

    /// Colour the current revision when it is at most `limit` bytes of valid
    /// UTF-8. The text is copied under the document lock and analysed after
    /// releasing it, so edits wait only for the copy. Returns the revision
    /// with the spans (see `FileReader.highlight`), or None when the text is
    /// not UTF-8 or `control` cancelled the pass.
    #[pyo3(signature = (language, limit, control=None))]
    #[allow(clippy::type_complexity)]
    fn highlight<'py>(
        &self,
        py: Python<'py>,
        language: &str,
        limit: u64,
        control: Option<PyRef<'_, SaveControl>>,
    ) -> PyResult<
        Option<(
            u64,
            Bound<'py, PyBytes>,
            Bound<'py, PyBytes>,
            Bound<'py, PyBytes>,
        )>,
    > {
        let language = syntax::Language::from_name(language)
            .ok_or_else(|| PyValueError::new_err("unsupported highlight language"))?;
        let state = control.map(|control| Arc::clone(&control.state));
        let result = py.allow_threads(|| -> PyResult<Option<(u64, syntax::Spans)>> {
            let (revision, text) = {
                let mut document = self
                    .inner
                    .lock()
                    .map_err(|_| PyOSError::new_err("document lock poisoned"))?;
                let size = document.len();
                if size > limit || size > u32::MAX as u64 {
                    return Err(PyValueError::new_err(
                        "document exceeds the highlighting limit",
                    ));
                }
                let mut text = Vec::with_capacity(size as usize);
                while (text.len() as u64) < size {
                    let count = (size - text.len() as u64).min(MAX_READ as u64) as usize;
                    let bytes = document.read(text.len() as u64, count)?;
                    if bytes.is_empty() {
                        return Err(PyOSError::new_err("document read truncated"));
                    }
                    text.extend_from_slice(&bytes);
                }
                (document.revision(), text)
            };
            if std::str::from_utf8(&text).is_err() {
                return Ok(None);
            }
            let progress = |position: usize| {
                if let Some(state) = &state {
                    state.done.store(position as u64, Ordering::Relaxed);
                    state.cancelled.load(Ordering::Relaxed)
                } else {
                    false
                }
            };
            Ok(syntax::highlight(&text, language, &progress)
                .ok()
                .map(|spans| (revision, spans)))
        })?;
        Ok(result.map(|(revision, spans)| {
            let (starts, ends, kinds) = spans_to_bytes(py, &spans);
            (revision, starts, ends, kinds)
        }))
    }

    fn replace(
        &self,
        py: Python<'_>,
        offset: u64,
        length: u64,
        data: &Bound<'_, PyBytes>,
    ) -> PyResult<()> {
        let bytes = data.as_bytes();
        py.allow_threads(|| -> PyResult<()> {
            Ok(self
                .inner
                .lock()
                .map_err(|_| PyOSError::new_err("document lock poisoned"))?
                .replace(offset, length, bytes)?)
        })
    }

    fn replace_if_revision(
        &self,
        py: Python<'_>,
        expected: u64,
        offset: u64,
        length: u64,
        data: &Bound<'_, PyBytes>,
    ) -> PyResult<u64> {
        let bytes = data.as_bytes();
        py.allow_threads(|| -> PyResult<u64> {
            let mut document = self
                .inner
                .lock()
                .map_err(|_| PyOSError::new_err("document lock poisoned"))?;
            if document.revision() != expected {
                return Err(PyValueError::new_err("document revision changed"));
            }
            document.replace(offset, length, bytes)?;
            Ok(document.revision())
        })
    }

    #[pyo3(signature = (path, expected_revision, control=None))]
    fn replace_all_from_file(
        &self,
        py: Python<'_>,
        path: PathBuf,
        expected_revision: u64,
        control: Option<PyRef<'_, SaveControl>>,
    ) -> PyResult<()> {
        let state = control.map(|control| Arc::clone(&control.state));
        py.allow_threads(|| -> PyResult<()> {
            self.inner
                .lock()
                .map_err(|_| PyOSError::new_err("document lock poisoned"))?
                .replace_all_from_file(&path, expected_revision, |done, total| {
                    if let Some(state) = &state {
                        state.total.store(total, Ordering::Relaxed);
                        state.done.store(done, Ordering::Relaxed);
                        !state.cancelled.load(Ordering::Relaxed)
                    } else {
                        true
                    }
                })?;
            Ok(())
        })
    }

    #[pyo3(signature = (offset, length, path, expected_revision, control=None))]
    fn replace_range_from_file(
        &self,
        py: Python<'_>,
        offset: u64,
        length: u64,
        path: PathBuf,
        expected_revision: u64,
        control: Option<PyRef<'_, SaveControl>>,
    ) -> PyResult<()> {
        let state = control.map(|control| Arc::clone(&control.state));
        py.allow_threads(|| -> PyResult<()> {
            self.inner
                .lock()
                .map_err(|_| PyOSError::new_err("document lock poisoned"))?
                .replace_range_from_file(
                    offset,
                    length,
                    &path,
                    expected_revision,
                    |done, total| {
                        if let Some(state) = &state {
                            state.total.store(total, Ordering::Relaxed);
                            state.done.store(done, Ordering::Relaxed);
                            !state.cancelled.load(Ordering::Relaxed)
                        } else {
                            true
                        }
                    },
                )?;
            Ok(())
        })
    }

    fn undo(&self, py: Python<'_>) -> PyResult<bool> {
        py.allow_threads(|| -> PyResult<bool> {
            Ok(self
                .inner
                .lock()
                .map_err(|_| PyOSError::new_err("document lock poisoned"))?
                .undo()?)
        })
    }

    fn redo(&self, py: Python<'_>) -> PyResult<bool> {
        py.allow_threads(|| -> PyResult<bool> {
            Ok(self
                .inner
                .lock()
                .map_err(|_| PyOSError::new_err("document lock poisoned"))?
                .redo()?)
        })
    }

    fn mark_saved_revision(&self, py: Python<'_>, revision: u64) -> PyResult<()> {
        py.allow_threads(|| -> PyResult<()> {
            self.inner
                .lock()
                .map_err(|_| PyOSError::new_err("document lock poisoned"))?
                .mark_saved_revision(revision)?;
            Ok(())
        })
    }

    fn detach_for_external_tracking(
        &self,
        py: Python<'_>,
        path: PathBuf,
        revision: u64,
    ) -> PyResult<()> {
        py.allow_threads(|| -> PyResult<()> {
            self.inner
                .lock()
                .map_err(|_| PyOSError::new_err("document lock poisoned"))?
                .detach_for_external_tracking(&path, revision)?;
            Ok(())
        })
    }

    #[pyo3(signature = (path, control=None, require_utf8=false, overwrite=None))]
    fn save(
        &self,
        py: Python<'_>,
        path: PathBuf,
        control: Option<PyRef<'_, SaveControl>>,
        require_utf8: bool,
        overwrite: Option<PyRef<'_, OverwriteTarget>>,
    ) -> PyResult<Option<String>> {
        let state = control.map(|control| Arc::clone(&control.state));
        let target = overwrite.map(|target| target.inner.clone());
        py.allow_threads(|| -> PyResult<Option<String>> {
            Ok(self
                .inner
                .lock()
                .map_err(|_| PyOSError::new_err("document lock poisoned"))?
                .save_with_target(&path, require_utf8, target.as_ref(), |done, total| {
                    if let Some(state) = &state {
                        state.total.store(total, Ordering::Relaxed);
                        state.done.store(done, Ordering::Relaxed);
                        !state.cancelled.load(Ordering::Relaxed)
                    } else {
                        true
                    }
                })?)
        })
    }
}

#[pymodule]
fn gavi_core(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<csv_filter::CsvColumnScanner>()?;
    module.add_class::<csv_sort::CsvColumnSorter>()?;
    module.add_class::<FileReader>()?;
    module.add_class::<EditableDocument>()?;
    module.add_class::<SaveControl>()?;
    module.add_class::<OverwriteTarget>()?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    #[test]
    fn editable_getters_release_gil_while_waiting_for_document_lock() {
        use std::sync::{mpsc, Arc};
        use std::time::Duration;

        pyo3::prepare_freethreaded_python();
        for which in 0..3 {
            let document = Arc::new(EditableDocument {
                inner: Mutex::new(edit_document::EditDocument::open(None).unwrap()),
            });
            let guard = document.inner.lock().unwrap();
            let (started_tx, started_rx) = mpsc::channel();
            let (probe_tx, probe_rx) = mpsc::channel();
            let worker_document = Arc::clone(&document);
            let worker = std::thread::spawn(move || {
                Python::with_gil(|py| {
                    started_tx.send(()).unwrap();
                    match which {
                        0 => {
                            worker_document.size(py).unwrap();
                        }
                        1 => {
                            worker_document.modified(py).unwrap();
                        }
                        _ => {
                            worker_document.revision(py).unwrap();
                        }
                    }
                });
            });
            started_rx.recv_timeout(Duration::from_secs(5)).unwrap();
            std::thread::sleep(Duration::from_millis(50));
            let probe = std::thread::spawn(move || {
                Python::with_gil(|_| probe_tx.send(()).unwrap());
            });
            let gil_available = probe_rx.recv_timeout(Duration::from_secs(5)).is_ok();
            drop(guard);
            worker.join().unwrap();
            probe.join().unwrap();
            assert!(gil_available, "getter {which} held the GIL while waiting");
        }
    }
    #[test]
    fn mixed_endings_across_chunk_boundaries() {
        let mut scanner = Newlines::default();
        let mut offsets = Vec::new();
        scanner.feed(b"a\r", 0, |x| offsets.push(x));
        scanner.feed(b"\nb\rc\n\r", 2, |x| offsets.push(x));
        scanner.finish(|x| offsets.push(x));
        assert_eq!(offsets, vec![3, 5, 7, 8]);
    }
    #[test]
    fn empty_and_no_newlines() {
        let mut scanner = Newlines::default();
        let mut offsets = Vec::new();
        scanner.feed(b"", 0, |x| offsets.push(x));
        scanner.feed(b"hello", 0, |x| offsets.push(x));
        scanner.finish(|x| offsets.push(x));
        assert!(offsets.is_empty());
    }
    #[test]
    fn window_endings_are_relative_and_boundary_local() {
        assert_eq!(window_endings(b""), Vec::<usize>::new());
        assert_eq!(window_endings(b"a\r\nb\rc\n\r"), vec![3, 5, 7, 8]);
        assert_eq!(window_endings(b"a\r"), vec![2]);
        assert_eq!(window_endings(b"\nb"), vec![1]);
    }
    #[test]
    fn indexing_and_cancellation_use_bounded_reads() {
        let path = std::env::temp_dir().join(format!(
            "gavi-core-{}-{}.txt",
            std::process::id(),
            SystemTime::now()
                .duration_since(SystemTime::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let mut output = File::create(&path).unwrap();
        // CRLF straddles the index chunk boundary.
        output.write_all(&vec![b'x'; INDEX_CHUNK - 1]).unwrap();
        output.write_all(b"\r\ny\rz\n").unwrap();
        drop(output);
        let file = File::open(&path).unwrap();
        let fingerprint = Fingerprint::from_metadata(&file.metadata().unwrap());
        let reader = Arc::new(Reader {
            path: path.clone(),
            file: Mutex::new(file),
            fingerprint,
            index: Mutex::new(IndexState::default()),
            cancel: AtomicBool::new(false),
        });
        assert_eq!(
            reader.read_at((INDEX_CHUNK - 1) as u64, 3).unwrap(),
            b"\r\ny"
        );
        run_index(Arc::clone(&reader)).unwrap();
        {
            let state = reader.index.lock().unwrap();
            assert!(state.complete);
            assert_eq!(state.lines, 4);
            assert_eq!(state.scanned, (INDEX_CHUNK + 5) as u64);
        }
        *reader.index.lock().unwrap() = IndexState::default();
        reader.cancel.store(true, Ordering::Relaxed);
        run_index(Arc::clone(&reader)).unwrap();
        assert_eq!(reader.index.lock().unwrap().scanned, 0);
        assert!(reader.unchanged().unwrap());
        drop(reader);
        std::fs::remove_file(path).unwrap();
    }
    #[test]
    fn indexing_empty_and_changed_file() {
        let path = std::env::temp_dir().join(format!(
            "gavi-core-empty-{}-{}.txt",
            std::process::id(),
            SystemTime::now()
                .duration_since(SystemTime::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        File::create(&path).unwrap();
        let file = File::open(&path).unwrap();
        let fingerprint = Fingerprint::from_metadata(&file.metadata().unwrap());
        let reader = Arc::new(Reader {
            path: path.clone(),
            file: Mutex::new(file),
            fingerprint,
            index: Mutex::new(IndexState::default()),
            cancel: AtomicBool::new(false),
        });
        run_index(Arc::clone(&reader)).unwrap();
        assert!(reader.index.lock().unwrap().complete);
        assert!(reader.read_at(0, 10).unwrap().is_empty());
        File::create(&path).unwrap().write_all(b"changed").unwrap();
        assert!(run_index(Arc::clone(&reader)).is_err());
        drop(reader);
        std::fs::remove_file(path).unwrap();
    }

    fn temp_file(tag: &str, content: &[u8]) -> PathBuf {
        let path = std::env::temp_dir().join(format!(
            "gavi-core-{tag}-{}-{}.txt",
            std::process::id(),
            SystemTime::now()
                .duration_since(SystemTime::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::write(&path, content).unwrap();
        path
    }

    fn temp_reader(tag: &str, content: &[u8]) -> (PathBuf, Arc<Reader>) {
        let path = temp_file(tag, content);
        let file = File::open(&path).unwrap();
        let fingerprint = Fingerprint::from_metadata(&file.metadata().unwrap());
        let reader = Arc::new(Reader {
            path: path.clone(),
            file: Mutex::new(file),
            fingerprint,
            index: Mutex::new(IndexState::default()),
            cancel: AtomicBool::new(false),
        });
        (path, reader)
    }

    #[test]
    fn newline_kinds_wait_for_pending_chunk_end_cr() {
        // Mirrors run_index: feed one chunk, then publish what is resolved.
        let mut scanner = Newlines::default();
        let mut tally = LineTally::default();
        let mut state = IndexState::default();
        let mut feed = |bytes: &[u8], start: u64, state: &mut IndexState| {
            scanner.feed_kinds(bytes, start, |offset, kind| {
                tally.record(offset, kind);
            });
            tally.publish(state);
        };
        feed(b"a\r", 0, &mut state);
        assert_eq!(state.lines, 1);
        assert!(state.newline_kinds.names().is_empty());
        feed(b"\nb\r", 2, &mut state);
        assert_eq!(state.lines, 2);
        assert_eq!(state.newline_kinds.names(), ["CRLF"]);
        feed(b"c\r", 5, &mut state);
        assert_eq!(state.lines, 3);
        assert_eq!(state.newline_kinds.names(), ["CR", "CRLF"]);
        feed(b"\n", 7, &mut state);
        assert_eq!(state.lines, 4);
        assert_eq!(state.newline_kinds.names(), ["CR", "CRLF"]);
        feed(b"\r", 8, &mut state);
        assert_eq!(state.lines, 4);
        scanner.finish_kinds(|offset, kind| {
            tally.record(offset, kind);
        });
        tally.publish(&mut state);
        assert_eq!(state.lines, 5);
        assert_eq!(state.newline_kinds.names(), ["CR", "CRLF"]);
    }

    #[test]
    fn stride_checkpoints_keep_positions_without_modulo() {
        // Line n of a run of LFs starts at byte n.
        let total = 3 * INDEX_STRIDE as usize + 5;
        let bytes = vec![b'\n'; total];
        let mut scanner = Newlines::default();
        let mut tally = LineTally::default();
        let mut checkpoints = Vec::new();
        for (i, chunk) in bytes.chunks(333).enumerate() {
            scanner.feed_kinds(chunk, (i * 333) as u64, |offset, kind| {
                checkpoints.extend(tally.record(offset, kind));
            });
        }
        scanner.finish_kinds(|offset, kind| checkpoints.extend(tally.record(offset, kind)));
        let expected: Vec<_> = (1..=3)
            .map(|k| (k * INDEX_STRIDE, k * INDEX_STRIDE))
            .collect();
        assert_eq!(checkpoints, expected);
        assert_eq!(tally.lines, total as u64 + 1);
        assert_eq!(tally.kinds.names(), ["LF"]);
    }

    #[test]
    fn indexing_reports_observed_newline_kinds() {
        let filler = vec![b'x'; INDEX_CHUNK - 1];
        let after_filler = |tail: &[u8]| [filler.as_slice(), tail].concat();
        let cases: Vec<(&str, Vec<u8>, u64, Vec<&str>)> = vec![
            ("empty", Vec::new(), 1, vec![]),
            ("plain", b"hello".to_vec(), 1, vec![]),
            ("lone-cr-end", b"a\nb\r".to_vec(), 3, vec!["LF", "CR"]),
            (
                "mixed",
                b"a\r\nb\nc\rd".to_vec(),
                4,
                vec!["LF", "CR", "CRLF"],
            ),
            ("crlf-boundary", after_filler(b"\r\ny\r\n"), 3, vec!["CRLF"]),
            ("cr-boundary", after_filler(b"\ry"), 2, vec!["CR"]),
            ("cr-chunk-end", after_filler(b"\r"), 2, vec!["CR"]),
        ];
        for (tag, content, lines, kinds) in cases {
            let (path, reader) = temp_reader(tag, &content);
            run_index(Arc::clone(&reader)).unwrap();
            {
                let state = reader.index.lock().unwrap();
                assert!(state.complete, "{tag}");
                assert_eq!(state.scanned, content.len() as u64, "{tag}");
                assert_eq!(state.lines, lines, "{tag}");
                assert_eq!(state.newline_kinds.names(), kinds, "{tag}");
            }
            drop(reader);
            std::fs::remove_file(path).unwrap();
        }
    }

    #[test]
    fn indexing_keeps_final_cr_checkpoint_and_resets_kinds() {
        let mut content = vec![b'\n'; INDEX_STRIDE as usize - 1];
        content.push(b'\r');
        let (path, reader) = temp_reader("stride-cr", &content);
        run_index(Arc::clone(&reader)).unwrap();
        {
            let state = reader.index.lock().unwrap();
            assert_eq!(state.lines, INDEX_STRIDE + 1);
            assert_eq!(state.checkpoints, [(0, 0), (INDEX_STRIDE, INDEX_STRIDE)]);
            assert_eq!(state.newline_kinds.names(), ["LF", "CR"]);
        }
        // start_indexing resets the state; a pass cancelled at once adds nothing.
        *reader.index.lock().unwrap() = IndexState::default();
        reader.cancel.store(true, Ordering::Relaxed);
        run_index(Arc::clone(&reader)).unwrap();
        {
            let state = reader.index.lock().unwrap();
            assert!(!state.complete);
            assert_eq!(state.lines, 1);
            assert_eq!(state.checkpoints, [(0, 0)]);
            assert!(state.newline_kinds.names().is_empty());
        }
        drop(reader);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn index_status_lists_newline_kinds_with_existing_keys() {
        use std::time::{Duration, Instant};

        pyo3::prepare_freethreaded_python();
        let path = temp_file("status", b"a\r\nb\nc");
        let reader = FileReader::new(path.clone()).unwrap();
        let status = |reader: &FileReader| -> (Vec<String>, bool, u64, Vec<String>) {
            Python::with_gil(|py| {
                let dict = reader.index_status(py).unwrap();
                let item = |key: &str| dict.get_item(key).unwrap().unwrap();
                (
                    dict.keys().extract().unwrap(),
                    item("complete").extract().unwrap(),
                    item("lines").extract().unwrap(),
                    item("newline_kinds").extract().unwrap(),
                )
            })
        };
        let keys = [
            "scanned_bytes",
            "lines",
            "running",
            "complete",
            "cancelled",
            "error",
            "newline_kinds",
        ];
        let (initial_keys, complete, lines, kinds) = status(&reader);
        assert_eq!(initial_keys, keys);
        assert!(!complete);
        assert_eq!(lines, 1);
        assert!(kinds.is_empty());
        assert!(reader.start_indexing().unwrap());
        let deadline = Instant::now() + Duration::from_secs(10);
        while reader.inner.index.lock().unwrap().running && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(2));
        }
        let (final_keys, complete, lines, kinds) = status(&reader);
        assert_eq!(final_keys, keys);
        assert!(complete);
        assert_eq!(lines, 3);
        assert_eq!(kinds, ["LF", "CRLF"]);
        drop(reader);
        std::fs::remove_file(path).unwrap();
    }
}
