//! Internal file-backed editing model. Not exposed to the UI yet.

use crate::piece_tree::{Fragment, Piece, PieceTree, Source};
use crate::{Fingerprint, IndexState, Reader, MAX_READ};
use std::fs::{File, OpenOptions};
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Mutex;

static SCRATCH_SEQUENCE: AtomicU64 = AtomicU64::new(0);

struct Scratch {
    file: Option<File>,
    path: PathBuf,
    remove_on_drop: bool,
}

impl Scratch {
    fn new() -> io::Result<Self> {
        Self::in_directory(&std::env::temp_dir())
    }

    fn in_directory(directory: &Path) -> io::Result<Self> {
        for _ in 0..128 {
            let sequence = SCRATCH_SEQUENCE.fetch_add(1, Ordering::Relaxed);
            let path = directory.join(format!(
                "gavi-edit-{}-{sequence}-{:?}.tmp",
                std::process::id(),
                std::thread::current().id()
            ));
            match OpenOptions::new()
                .read(true)
                .write(true)
                .create_new(true)
                .open(&path)
            {
                Ok(file) => {
                    return Ok(Self {
                        file: Some(file),
                        path,
                        remove_on_drop: true,
                    })
                }
                Err(error) if error.kind() == io::ErrorKind::AlreadyExists => continue,
                Err(error) => return Err(error),
            }
        }
        Err(io::Error::new(
            io::ErrorKind::AlreadyExists,
            "cannot allocate scratch file",
        ))
    }

    fn file(&mut self) -> &mut File {
        self.file.as_mut().expect("scratch file is open")
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        drop(self.file.take());
        if self.remove_on_drop {
            let _ = std::fs::remove_file(&self.path);
        }
    }
}

struct Undo {
    offset: u64,
    removed: Fragment,
    inserted_len: u64,
    before: u64,
    after: u64,
}

struct Redo {
    offset: u64,
    inserted: Fragment,
    removed_len: u64,
    before: u64,
    after: u64,
}

/// Snapshot of the specific existing file the user agreed to replace.
#[derive(Clone)]
pub struct OverwriteTarget {
    path: PathBuf,
    fingerprint: Fingerprint,
    identity: Option<(u64, u64)>,
}

impl OverwriteTarget {
    pub fn capture(path: &Path) -> io::Result<Self> {
        let name = path
            .file_name()
            .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "missing file name"))?;
        let parent = path
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or_else(|| Path::new("."));
        let path = std::fs::canonicalize(parent)?.join(name);
        let metadata = std::fs::symlink_metadata(&path)?;
        if !metadata.file_type().is_file() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "target is not a regular file",
            ));
        }
        let file = File::open(&path)?;
        let fingerprint = Fingerprint::from_metadata(&file.metadata()?);
        let target = Self {
            path,
            fingerprint,
            identity: crate::file_identity::identity(&file)?,
        };
        target.check(&target.path)?;
        Ok(target)
    }

    pub fn check(&self, path: &Path) -> io::Result<()> {
        let name = path
            .file_name()
            .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "missing file name"))?;
        let parent = path
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or_else(|| Path::new("."));
        let path = std::fs::canonicalize(parent)?.join(name);
        if self.path != path {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "overwrite target path changed",
            ));
        }
        let metadata = std::fs::symlink_metadata(&path)?;
        if !metadata.file_type().is_file() || !self.fingerprint.matches(&metadata) {
            return Err(io::Error::other("overwrite target changed"));
        }
        let file = File::open(&path)?;
        if !self.fingerprint.matches(&file.metadata()?)
            || (self.identity.is_some() && crate::file_identity::identity(&file)? != self.identity)
        {
            return Err(io::Error::other("overwrite target changed"));
        }
        Ok(())
    }
}

#[derive(Default)]
struct Utf8Validator {
    pending: Vec<u8>,
}

impl Utf8Validator {
    fn feed(&mut self, bytes: &[u8]) -> io::Result<()> {
        let mut combined = Vec::new();
        let data = if self.pending.is_empty() {
            bytes
        } else {
            combined.reserve(self.pending.len() + bytes.len());
            combined.extend_from_slice(&self.pending);
            combined.extend_from_slice(bytes);
            self.pending.clear();
            combined.as_slice()
        };
        match std::str::from_utf8(data) {
            Ok(_) => Ok(()),
            Err(error) if error.error_len().is_none() => {
                self.pending.extend_from_slice(&data[error.valid_up_to()..]);
                Ok(())
            }
            Err(_) => Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "document contains invalid UTF-8",
            )),
        }
    }

    fn finish(&self) -> io::Result<()> {
        if self.pending.is_empty() {
            Ok(())
        } else {
            Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "document ends in incomplete UTF-8",
            ))
        }
    }
}

pub struct EditDocument {
    original: Option<Reader>,
    current_path: Option<PathBuf>,
    current_fingerprint: Option<Fingerprint>,
    current_identity: Option<(u64, u64)>,
    added: Scratch,
    tree: PieceTree,
    undo: Vec<Undo>,
    redo: Vec<Redo>,
    revision: u64,
    next_revision: u64,
    saved_revision: u64,
}

impl EditDocument {
    pub fn open(path: Option<&Path>) -> io::Result<Self> {
        let original = if let Some(path) = path {
            let path = std::fs::canonicalize(path)?;
            let file = File::open(&path)?;
            let fingerprint = Fingerprint::from_metadata(&file.metadata()?);
            Some(Reader {
                path,
                file: Mutex::new(file),
                fingerprint,
                index: Mutex::new(IndexState::default()),
                cancel: AtomicBool::new(false),
            })
        } else {
            None
        };
        let size = original
            .as_ref()
            .map_or(0, |reader| reader.fingerprint.size);
        let current_path = original.as_ref().map(|reader| reader.path.clone());
        let current_fingerprint = original.as_ref().map(|reader| reader.fingerprint.clone());
        let current_identity = match &original {
            Some(reader) => {
                let file = reader
                    .file
                    .lock()
                    .map_err(|_| io::Error::other("file lock poisoned"))?;
                crate::file_identity::identity(&file)?
            }
            None => None,
        };
        Ok(Self {
            original,
            current_path,
            current_fingerprint,
            current_identity,
            added: Scratch::new()?,
            tree: PieceTree::new(size),
            undo: Vec::new(),
            redo: Vec::new(),
            revision: 0,
            next_revision: 1,
            saved_revision: 0,
        })
    }

    pub fn len(&self) -> u64 {
        self.tree.len()
    }

    pub fn is_empty(&self) -> bool {
        self.tree.is_empty()
    }

    pub fn modified(&self) -> bool {
        self.revision != self.saved_revision
    }

    pub fn revision(&self) -> u64 {
        self.revision
    }

    /// Record a successful externally committed serialization without changing
    /// the piece tree or undo history. Callers must serialize access and must
    /// only call this after the destination has actually been committed.
    pub fn mark_saved_revision(&mut self, revision: u64) -> io::Result<()> {
        self.check_original()?;
        if self.revision != revision {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "document revision changed",
            ));
        }
        self.saved_revision = revision;
        Ok(())
    }

    /// Transfer path-change tracking to an external owner while retaining the
    /// original file handle and every piece/undo entry. The owner must check
    /// the same path's identity before and after this call and before edits.
    pub fn detach_for_external_tracking(&mut self, path: &Path, revision: u64) -> io::Result<()> {
        self.check_original()?;
        if self.revision != revision
            || self.current_path.as_deref() != Some(std::fs::canonicalize(path)?.as_path())
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "document path or revision changed",
            ));
        }
        self.current_path = None;
        self.current_fingerprint = None;
        self.current_identity = None;
        Ok(())
    }

    pub fn unchanged(&self) -> io::Result<bool> {
        if let Some(original) = &self.original {
            let file = original
                .file
                .lock()
                .map_err(|_| io::Error::other("file lock poisoned"))?;
            if !original.fingerprint.matches(&file.metadata()?) {
                return Ok(false);
            }
        }
        match (&self.current_path, &self.current_fingerprint) {
            (Some(path), Some(fingerprint)) => match File::open(path) {
                Ok(file) => Ok(fingerprint.matches(&file.metadata()?)
                    && (self.current_identity.is_none()
                        || self.current_identity == crate::file_identity::identity(&file)?)),
                Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
                Err(error) => Err(error),
            },
            (None, None) => Ok(true),
            _ => Err(io::Error::other("invalid document state")),
        }
    }

    fn check_original(&self) -> io::Result<()> {
        if !self.unchanged()? {
            return Err(io::Error::other("document file changed"));
        }
        Ok(())
    }

    pub fn read(&mut self, offset: u64, length: usize) -> io::Result<Vec<u8>> {
        if length > MAX_READ || offset > self.len() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid read range",
            ));
        }
        self.check_original()?;
        let length = (self.len() - offset).min(length as u64);
        let mut pieces = Vec::new();
        self.tree
            .visit(offset, length, |piece| pieces.push(piece))
            .map_err(io::Error::other)?;
        let mut result = Vec::with_capacity(length as usize);
        for piece in pieces {
            let amount = piece.len as usize;
            match piece.source {
                Source::Original => {
                    let original = self
                        .original
                        .as_ref()
                        .ok_or_else(|| io::Error::other("missing original"))?;
                    let bytes = original.read_at(piece.start, amount)?;
                    if bytes.len() != amount {
                        return Err(io::Error::new(
                            io::ErrorKind::UnexpectedEof,
                            "original read truncated",
                        ));
                    }
                    result.extend_from_slice(&bytes);
                }
                Source::Added => {
                    self.added.file().seek(SeekFrom::Start(piece.start))?;
                    let old_len = result.len();
                    result.resize(old_len + amount, 0);
                    self.added.file().read_exact(&mut result[old_len..])?;
                }
            }
        }
        self.check_original()?;
        Ok(result)
    }

    /// The caller is responsible for text encoding and character boundaries.
    /// One transaction is bounded to MAX_READ inserted bytes.
    pub fn replace(&mut self, offset: u64, removed_len: u64, data: &[u8]) -> io::Result<()> {
        let end = offset
            .checked_add(removed_len)
            .ok_or_else(|| io::Error::other("invalid edit range"))?;
        if end > self.len()
            || data.len() > MAX_READ
            || (self.len() - removed_len)
                .checked_add(data.len() as u64)
                .is_none()
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid edit range",
            ));
        }
        if removed_len == 0 && data.is_empty() {
            return Ok(());
        }
        self.check_original()?;
        let start = self.added.file().seek(SeekFrom::End(0))?;
        start
            .checked_add(data.len() as u64)
            .ok_or_else(|| io::Error::other("scratch file too large"))?;
        self.added.file().write_all(data)?;
        self.check_original()?;
        let next = self
            .next_revision
            .checked_add(1)
            .ok_or_else(|| io::Error::other("revision overflow"))?;
        let removed = self
            .tree
            .remove(offset, removed_len)
            .map_err(io::Error::other)?;
        self.tree
            .insert(
                offset,
                Piece {
                    source: Source::Added,
                    start,
                    len: data.len() as u64,
                },
            )
            .expect("prevalidated edit");
        self.undo.push(Undo {
            offset,
            removed,
            inserted_len: data.len() as u64,
            before: self.revision,
            after: self.next_revision,
        });
        self.revision = self.next_revision;
        self.next_revision = next;
        self.redo.clear();
        Ok(())
    }

    /// Replace the document from a UTF-8 staging file as one undoable edit.
    /// The piece tree is unchanged until all bytes are copied and validated.
    pub fn replace_all_from_file(
        &mut self,
        path: &Path,
        expected_revision: u64,
        progress: impl FnMut(u64, u64) -> bool,
    ) -> io::Result<()> {
        self.replace_range_from_file(0, self.len(), path, expected_revision, progress)
    }

    /// Stage a UTF-8 file and replace one range as a single undoable edit.
    pub fn replace_range_from_file(
        &mut self,
        offset: u64,
        removed_len: u64,
        path: &Path,
        expected_revision: u64,
        mut progress: impl FnMut(u64, u64) -> bool,
    ) -> io::Result<()> {
        self.check_original()?;
        if self.revision != expected_revision {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "document revision changed",
            ));
        }
        let mut input = File::open(path)?;
        let metadata = input.metadata()?;
        if !metadata.is_file() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "staging is not a regular file",
            ));
        }
        let fingerprint = Fingerprint::from_metadata(&metadata);
        let length = metadata.len();
        let end = offset
            .checked_add(removed_len)
            .ok_or_else(|| io::Error::other("invalid edit range"))?;
        if end > self.len() || (self.len() - removed_len).checked_add(length).is_none() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid edit range",
            ));
        }
        let start = self.added.file().seek(SeekFrom::End(0))?;
        start
            .checked_add(length)
            .ok_or_else(|| io::Error::other("scratch file too large"))?;
        let next = self
            .next_revision
            .checked_add(1)
            .ok_or_else(|| io::Error::other("revision overflow"))?;
        let staged = (|| -> io::Result<()> {
            if !progress(0, length) {
                return Err(io::Error::new(
                    io::ErrorKind::Interrupted,
                    "conversion cancelled",
                ));
            }
            let mut validator = Utf8Validator::default();
            let mut buffer = vec![0; MAX_READ];
            let mut copied = 0;
            while copied < length {
                self.check_original()?;
                let count = (length - copied).min(MAX_READ as u64) as usize;
                input.read_exact(&mut buffer[..count])?;
                validator.feed(&buffer[..count])?;
                self.added.file().write_all(&buffer[..count])?;
                copied += count as u64;
                if !progress(copied, length) {
                    return Err(io::Error::new(
                        io::ErrorKind::Interrupted,
                        "conversion cancelled",
                    ));
                }
            }
            validator.finish()?;
            if !fingerprint.matches(&input.metadata()?) {
                return Err(io::Error::other("staging file changed"));
            }
            self.check_original()?;
            Ok(())
        })();
        if let Err(error) = staged {
            if let Err(cleanup) = self.added.file().set_len(start) {
                return Err(io::Error::other(format!(
                    "{error}; scratch cleanup failed: {cleanup}"
                )));
            }
            return Err(error);
        }
        let removed = self
            .tree
            .remove(offset, removed_len)
            .map_err(io::Error::other)?;
        self.tree
            .insert(
                offset,
                Piece {
                    source: Source::Added,
                    start,
                    len: length,
                },
            )
            .expect("prevalidated edit");
        self.undo.push(Undo {
            offset,
            removed,
            inserted_len: length,
            before: self.revision,
            after: self.next_revision,
        });
        self.revision = self.next_revision;
        self.next_revision = next;
        self.redo.clear();
        Ok(())
    }

    pub fn undo(&mut self) -> io::Result<bool> {
        self.check_original()?;
        let Some(edit) = self.undo.pop() else {
            return Ok(false);
        };
        let removed_len = edit.removed.len();
        let inserted = self
            .tree
            .remove(edit.offset, edit.inserted_len)
            .expect("valid undo range");
        assert!(self.tree.restore(edit.offset, edit.removed).is_ok());
        self.revision = edit.before;
        self.redo.push(Redo {
            offset: edit.offset,
            inserted,
            removed_len,
            before: edit.before,
            after: edit.after,
        });
        Ok(true)
    }

    pub fn redo(&mut self) -> io::Result<bool> {
        self.check_original()?;
        let Some(edit) = self.redo.pop() else {
            return Ok(false);
        };
        let inserted_len = edit.inserted.len();
        let removed = self
            .tree
            .remove(edit.offset, edit.removed_len)
            .expect("valid redo range");
        assert!(self.tree.restore(edit.offset, edit.inserted).is_ok());
        self.revision = edit.after;
        self.undo.push(Undo {
            offset: edit.offset,
            removed,
            inserted_len,
            before: edit.before,
            after: edit.after,
        });
        Ok(true)
    }

    /// Writes a stable revision in bounded chunks. Existing destinations require
    /// the current path or a matching explicit overwrite target.
    /// Returning false from progress cancels before the commit point.
    pub fn save(
        &mut self,
        path: &Path,
        progress: impl FnMut(u64, u64) -> bool,
    ) -> io::Result<Option<String>> {
        self.save_with_validation(path, false, progress)
    }

    pub fn save_with_validation(
        &mut self,
        path: &Path,
        require_utf8: bool,
        progress: impl FnMut(u64, u64) -> bool,
    ) -> io::Result<Option<String>> {
        self.save_with_target(path, require_utf8, None, progress)
    }

    pub fn save_with_target(
        &mut self,
        path: &Path,
        require_utf8: bool,
        overwrite: Option<&OverwriteTarget>,
        progress: impl FnMut(u64, u64) -> bool,
    ) -> io::Result<Option<String>> {
        self.save_with_writer(path, require_utf8, overwrite, progress, |file, data| {
            file.write_all(data)
        })
    }

    fn save_with_writer(
        &mut self,
        path: &Path,
        require_utf8: bool,
        overwrite: Option<&OverwriteTarget>,
        progress: impl FnMut(u64, u64) -> bool,
        write: impl FnMut(&mut File, &[u8]) -> io::Result<()>,
    ) -> io::Result<Option<String>> {
        self.save_with_writer_and_cleanup(path, require_utf8, overwrite, progress, write, |path| {
            std::fs::remove_file(path)
        })
    }

    fn save_with_writer_and_cleanup(
        &mut self,
        path: &Path,
        require_utf8: bool,
        overwrite: Option<&OverwriteTarget>,
        mut progress: impl FnMut(u64, u64) -> bool,
        mut write: impl FnMut(&mut File, &[u8]) -> io::Result<()>,
        cleanup: impl FnOnce(&Path) -> io::Result<()>,
    ) -> io::Result<Option<String>> {
        let name = path
            .file_name()
            .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "missing file name"))?;
        let parent = path
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or_else(|| Path::new("."));
        let destination = std::fs::canonicalize(parent)?.join(name);
        let current = self.current_path.as_ref() == Some(&destination);
        self.check_original()?;
        let permissions = if current {
            let permissions = std::fs::metadata(&destination)?.permissions();
            if permissions.readonly() {
                return Err(io::Error::new(
                    io::ErrorKind::PermissionDenied,
                    "destination is read only",
                ));
            }
            Some(permissions)
        } else if let Some(target) = overwrite {
            target.check(&destination)?;
            let permissions = std::fs::metadata(&destination)?.permissions();
            if permissions.readonly() {
                return Err(io::Error::new(
                    io::ErrorKind::PermissionDenied,
                    "destination is read only",
                ));
            }
            Some(permissions)
        } else if destination.try_exists()? {
            return Err(io::Error::new(
                io::ErrorKind::AlreadyExists,
                "destination exists",
            ));
        } else {
            None
        };
        let mut temp = Scratch::in_directory(destination.parent().expect("canonical parent"))?;
        let total = self.len();
        if !progress(0, total) {
            return Err(io::Error::new(io::ErrorKind::Interrupted, "save cancelled"));
        }
        let mut offset = 0;
        let mut validator = Utf8Validator::default();
        while offset < total {
            let count = (total - offset).min(MAX_READ as u64) as usize;
            let data = self.read(offset, count)?;
            if data.len() != count {
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "document read truncated",
                ));
            }
            if require_utf8 {
                validator.feed(&data)?;
            }
            write(temp.file(), &data)?;
            offset += count as u64;
            if !progress(offset, total) {
                return Err(io::Error::new(io::ErrorKind::Interrupted, "save cancelled"));
            }
        }
        if require_utf8 {
            validator.finish()?;
        }
        if let Some(permissions) = permissions {
            temp.file().set_permissions(permissions)?;
        }
        temp.file().sync_all()?;
        let fingerprint = Fingerprint::from_metadata(&temp.file().metadata()?);
        let identity = crate::file_identity::identity(temp.file())?;
        if !progress(offset, total) {
            return Err(io::Error::new(io::ErrorKind::Interrupted, "save cancelled"));
        }
        self.check_original()?;
        if !current {
            if let Some(target) = overwrite {
                target.check(&destination)?;
            }
        }
        if (current || overwrite.is_some())
            && std::fs::metadata(&destination)?.permissions().readonly()
        {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "destination is read only",
            ));
        }
        // Close before rename so Windows does not depend on temp-file sharing.
        drop(temp.file.take());
        if current || overwrite.is_some() {
            std::fs::rename(&temp.path, &destination)?;
            // The path is now vacant and could be reused by another process.
            temp.remove_on_drop = false;
        } else {
            // Hard-link creation is atomic and fails if another process creates
            // the destination. Filesystems without this support return an error.
            std::fs::hard_link(&temp.path, &destination)?;
        }
        self.current_path = Some(destination);
        self.current_fingerprint = Some(fingerprint);
        self.current_identity = identity;
        self.saved_revision = self.revision;
        let warning = if current || overwrite.is_some() {
            None
        } else {
            let result = cleanup(&temp.path);
            temp.remove_on_drop = false;
            match result {
                Ok(()) => None,
                Err(error) if error.kind() == io::ErrorKind::NotFound => None,
                Err(error) => Some(format!(
                    "저장은 완료했지만 임시 파일을 정리하지 못했습니다: {}: {error}",
                    temp.path.display()
                )),
            }
        };
        Ok(warning)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(windows)]
    #[test]
    fn save_as_reports_actual_delete_sharing_failure_after_commit() {
        use std::os::windows::fs::OpenOptionsExt;

        let vacant = Scratch::new().unwrap();
        let path = vacant.path.clone();
        drop(vacant);
        let mut document = EditDocument::open(None).unwrap();
        document.replace(0, 0, b"original").unwrap();
        let mut held = None;
        let mut staging = None;
        let warning = document
            .save_with_writer_and_cleanup(
                &path,
                true,
                None,
                |_, _| true,
                |file, data| file.write_all(data),
                |temporary| {
                    staging = Some(temporary.to_path_buf());
                    held = Some(
                        OpenOptions::new()
                            .read(true)
                            .share_mode(3)
                            .open(temporary)?,
                    );
                    std::fs::remove_file(temporary)
                },
            )
            .unwrap()
            .expect("delete-sharing failure should be reported");
        assert!(warning.contains(&staging.as_ref().unwrap().display().to_string()));
        assert!(warning.contains("32"));
        assert_eq!(std::fs::read(&path).unwrap(), b"original");
        assert!(!document.modified());
        assert!(staging.as_ref().unwrap().exists());
        drop(held);
        std::fs::remove_file(staging.unwrap()).unwrap();
        assert!(document.undo().unwrap());
        assert!(document.modified());
        assert!(document.save(&path, |_, _| true).unwrap().is_none());
        assert_eq!(std::fs::read(&path).unwrap(), b"");
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn replacing_current_file_never_cleans_up_reusable_staging_path() {
        let mut original = Scratch::new().unwrap();
        original.file().write_all(b"before").unwrap();
        let mut document = EditDocument::open(Some(&original.path)).unwrap();
        document.replace(0, 6, b"after").unwrap();
        let result = document
            .save_with_writer_and_cleanup(
                &original.path,
                true,
                None,
                |_, _| true,
                |file, data| file.write_all(data),
                |_| panic!("a renamed staging path must not be cleaned up"),
            )
            .unwrap();
        assert!(result.is_none());
        assert_eq!(std::fs::read(&original.path).unwrap(), b"after");
    }

    #[test]
    fn partial_write_failure_preserves_original_edit_and_removes_staging() {
        let marker = Scratch::new().unwrap();
        let directory = marker.path.with_extension("test-dir");
        std::fs::create_dir(&directory).unwrap();
        let path = directory.join("source.txt");
        let original = vec![b'a'; MAX_READ + 100];
        std::fs::write(&path, &original).unwrap();
        let mut document = EditDocument::open(Some(&path)).unwrap();
        document.replace(0, 0, b"X").unwrap();
        let mut writes = 0;
        let result = document.save_with_writer(
            &path,
            true,
            None,
            |_, _| true,
            |output, data| {
                writes += 1;
                if writes == 2 {
                    output.write_all(&data[..data.len().min(5)])?;
                    return Err(io::Error::new(
                        io::ErrorKind::StorageFull,
                        "simulated disk full",
                    ));
                }
                output.write_all(data)
            },
        );
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::StorageFull);
        assert_eq!(std::fs::read(&path).unwrap(), original);
        assert!(document.modified());
        assert_eq!(document.read(0, 2).unwrap(), b"Xa");
        assert_eq!(std::fs::read_dir(&directory).unwrap().count(), 1);
        document.save(&path, |_, _| true).unwrap();
        assert!(!document.modified());
        assert!(document.undo().unwrap());
        assert!(document.modified());
        drop(document);
        std::fs::remove_file(&path).unwrap();
        std::fs::remove_dir(&directory).unwrap();
    }

    #[test]
    fn detach_preserves_edits_and_undo_and_rejects_wrong_path_or_revision() {
        let mut original = Scratch::new().unwrap();
        original.file().write_all(b"original").unwrap();
        let other = Scratch::new().unwrap();
        let mut document = EditDocument::open(Some(&original.path)).unwrap();
        document.replace(0, 0, b"X").unwrap();
        let revision = document.revision();
        assert!(document
            .detach_for_external_tracking(&other.path, revision)
            .is_err());
        assert!(document
            .detach_for_external_tracking(&original.path, revision + 1)
            .is_err());
        assert!(document.unchanged().unwrap());
        document
            .detach_for_external_tracking(&original.path, revision)
            .unwrap();
        assert_eq!(document.read(0, 20).unwrap(), b"Xoriginal");
        assert!(document.undo().unwrap());
        assert_eq!(document.read(0, 20).unwrap(), b"original");
        assert!(document.redo().unwrap());
        assert_eq!(document.read(0, 20).unwrap(), b"Xoriginal");
    }

    #[test]
    fn staged_replace_is_one_undoable_transaction_and_rejects_failure() {
        let mut original = Scratch::new().unwrap();
        original.file().write_all(b"old\r\ntext").unwrap();
        let mut staged = Scratch::new().unwrap();
        let converted = "한글\n".repeat(300_000);
        staged.file().write_all(converted.as_bytes()).unwrap();
        let mut document = EditDocument::open(Some(&original.path)).unwrap();
        document.replace(0, 0, b"!").unwrap();
        let revision = document.revision();
        let scratch_size = document.added.file().metadata().unwrap().len();
        let result = document.replace_all_from_file(&staged.path, revision, |done, _| done == 0);
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::Interrupted);
        assert_eq!(
            document.added.file().metadata().unwrap().len(),
            scratch_size
        );
        assert_eq!(document.revision(), revision);
        assert_eq!(document.read(0, 100).unwrap(), b"!old\r\ntext");
        assert!(document
            .replace_all_from_file(&staged.path, revision + 1, |_, _| true)
            .is_err());
        document
            .replace_all_from_file(&staged.path, revision, |_, _| true)
            .unwrap();
        assert_eq!(document.len(), converted.len() as u64);
        assert_eq!(document.read(0, 7).unwrap(), "한글\n".as_bytes());
        assert!(document.undo().unwrap());
        assert_eq!(document.read(0, 100).unwrap(), b"!old\r\ntext");
        assert!(document.undo().unwrap());
        assert_eq!(document.read(0, 100).unwrap(), b"old\r\ntext");
        assert!(document.redo().unwrap());
        assert!(document.redo().unwrap());
        assert_eq!(document.len(), converted.len() as u64);

        let mut invalid = Scratch::new().unwrap();
        invalid.file().write_all(b"\xff").unwrap();
        let revision = document.revision();
        assert!(document
            .replace_all_from_file(&invalid.path, revision, |_, _| true)
            .is_err());
        assert_eq!(document.revision(), revision);
        assert_eq!(document.len(), converted.len() as u64);
    }

    #[test]
    fn staged_range_preserves_neighbors_and_rolls_back_partial_copy() {
        let mut staged = Scratch::new().unwrap();
        staged.file().write_all(&vec![b'a'; MAX_READ - 1]).unwrap();
        staged.file().write_all("가끝".as_bytes()).unwrap();
        let mut document = EditDocument::open(None).unwrap();
        document.replace(0, 0, b"prefix-removed-suffix").unwrap();
        let revision = document.revision();
        let scratch_size = document.added.file().metadata().unwrap().len();
        let result =
            document.replace_range_from_file(7, 7, &staged.path, revision, |done, _| done == 0);
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::Interrupted);
        assert_eq!(
            document.added.file().metadata().unwrap().len(),
            scratch_size
        );
        assert_eq!(document.revision(), revision);
        assert_eq!(document.read(0, 40).unwrap(), b"prefix-removed-suffix");
        assert!(document
            .replace_range_from_file(u64::MAX, 2, &staged.path, revision, |_, _| true)
            .is_err());
        document
            .replace_range_from_file(7, 7, &staged.path, revision, |_, _| true)
            .unwrap();
        assert_eq!(document.read(0, 8).unwrap(), b"prefix-a");
        assert_eq!(
            document.read(document.len() - 13, 13).unwrap(),
            "가끝-suffix".as_bytes()
        );
        assert!(document.undo().unwrap());
        assert_eq!(document.read(0, 40).unwrap(), b"prefix-removed-suffix");
        assert!(document.redo().unwrap());
        assert_eq!(
            document.read(document.len() - 13, 13).unwrap(),
            "가끝-suffix".as_bytes()
        );
    }

    #[test]
    fn overwrite_requires_unchanged_confirmed_target_and_keeps_undo() {
        let mut original = Scratch::new().unwrap();
        original.file().write_all(b"original").unwrap();
        let mut destination = Scratch::new().unwrap();
        destination.file().write_all(b"previous").unwrap();
        let mut document = EditDocument::open(Some(&original.path)).unwrap();
        document.replace(0, 0, b"edited ").unwrap();
        let target = OverwriteTarget::capture(&destination.path).unwrap();
        let result =
            document.save_with_target(&destination.path, true, Some(&target), |done, _| done == 0);
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::Interrupted);
        assert_eq!(std::fs::read(&destination.path).unwrap(), b"previous");
        assert!(document.modified());

        destination.file().write_all(b"changed").unwrap();
        assert!(document
            .save_with_target(&destination.path, true, Some(&target), |_, _| true)
            .is_err());
        assert_eq!(
            std::fs::read(&destination.path).unwrap(),
            b"previouschanged"
        );
        let target = OverwriteTarget::capture(&destination.path).unwrap();
        document
            .save_with_target(&destination.path, true, Some(&target), |_, _| true)
            .unwrap();
        assert_eq!(
            std::fs::read(&destination.path).unwrap(),
            b"edited original"
        );
        assert!(!document.modified());
        assert!(document.undo().unwrap());
        assert!(document.modified());
        document.save(&destination.path, |_, _| true).unwrap();
        assert_eq!(std::fs::read(&destination.path).unwrap(), b"original");
        assert_eq!(std::fs::read(&original.path).unwrap(), b"original");
    }

    #[test]
    fn overwrite_detects_replaced_target_during_staging_even_with_same_time_and_size() {
        let mut original = Scratch::new().unwrap();
        original.file().write_all(b"original").unwrap();
        let mut destination = Scratch::new().unwrap();
        destination.file().write_all(b"previous").unwrap();
        let modified = destination.file().metadata().unwrap().modified().unwrap();
        let mut replacement = Scratch::new().unwrap();
        replacement.file().write_all(b"external").unwrap();
        replacement
            .file()
            .set_times(std::fs::FileTimes::new().set_modified(modified))
            .unwrap();
        let mut document = EditDocument::open(Some(&original.path)).unwrap();
        document.replace(0, 0, b"edited ").unwrap();
        let target = OverwriteTarget::capture(&destination.path).unwrap();
        let mut changed = false;
        let result =
            document.save_with_target(&destination.path, true, Some(&target), |done, _| {
                if done > 0 && !changed {
                    std::fs::rename(&replacement.path, &destination.path).unwrap();
                    changed = true;
                }
                true
            });
        assert!(result.is_err());
        assert_eq!(std::fs::read(&destination.path).unwrap(), b"external");
        assert!(document.modified());
    }

    #[test]
    fn file_backed_edits_undo_redo_and_cleanup() {
        let mut source = Scratch::new().unwrap();
        source.file().write_all(b"abc\r\ndef\xff").unwrap();
        let mut document = EditDocument::open(Some(&source.path)).unwrap();
        let scratch_path = document.added.path.clone();
        assert_eq!(document.read(0, 100).unwrap(), b"abc\r\ndef\xff");
        document.replace(3, 2, b"\nXYZ").unwrap();
        assert!(document.modified());
        assert_eq!(document.read(0, 100).unwrap(), b"abc\nXYZdef\xff");
        assert!(document.undo().unwrap());
        assert!(!document.modified());
        assert_eq!(document.read(0, 100).unwrap(), b"abc\r\ndef\xff");
        assert!(document.redo().unwrap());
        assert_eq!(document.read(3, 4).unwrap(), b"\nXYZ");
        assert!(document.undo().unwrap());
        document.replace(0, 1, b"!").unwrap();
        assert!(!document.redo().unwrap());
        drop(document);
        assert!(!scratch_path.exists());
        source.file().seek(SeekFrom::Start(0)).unwrap();
        let mut bytes = Vec::new();
        source.file().read_to_end(&mut bytes).unwrap();
        assert_eq!(bytes, b"abc\r\ndef\xff");
    }

    #[test]
    fn modified_original_and_invalid_operations_fail_without_editing() {
        let mut source = Scratch::new().unwrap();
        source.file().write_all(b"original").unwrap();
        let mut document = EditDocument::open(Some(&source.path)).unwrap();
        assert!(document.replace(10, 0, b"x").is_err());
        assert!(document.read(0, MAX_READ + 1).is_err());
        assert!(!document.modified());
        source.file().seek(SeekFrom::End(0)).unwrap();
        source.file().write_all(b"changed").unwrap();
        assert!(document.read(0, 1).is_err());
        assert!(document.replace(0, 1, b"!").is_err());
        assert!(!document.modified());
    }

    #[test]
    fn empty_document_and_large_edits_are_bounded() {
        let mut document = EditDocument::open(None).unwrap();
        assert!(document.is_empty());
        assert!(document.replace(0, 0, &vec![0; MAX_READ + 1]).is_err());
        document.replace(0, 0, "한글".as_bytes()).unwrap();
        assert_eq!(document.read(0, 100).unwrap(), "한글".as_bytes());
        assert!(document.undo().unwrap());
        assert!(document.is_empty());
    }

    #[test]
    fn mark_saved_revision_checks_staleness_and_preserves_undo() {
        let mut document = EditDocument::open(None).unwrap();
        document.replace(0, 0, b"one").unwrap();
        let saved = document.revision();
        document.replace(3, 0, b"two").unwrap();
        assert!(document.mark_saved_revision(saved).is_err());
        assert!(document.modified());
        let current = document.revision();
        document.mark_saved_revision(current).unwrap();
        assert!(!document.modified());
        assert!(document.undo().unwrap());
        assert!(document.modified());
        assert!(document.redo().unwrap());
        assert!(!document.modified());
        assert_eq!(document.read(0, 6).unwrap(), b"onetwo");
    }

    #[test]
    fn save_current_preserves_undo_and_can_save_again() {
        let mut source = Scratch::new().unwrap();
        source.file().write_all(b"original\r\n").unwrap();
        let mut document = EditDocument::open(Some(&source.path)).unwrap();
        document.replace(0, 8, b"updated").unwrap();
        document.save(&source.path, |_, _| true).unwrap();
        assert_eq!(std::fs::read(&source.path).unwrap(), b"updated\r\n");
        assert!(!document.modified());
        assert!(document.undo().unwrap());
        assert!(document.modified());
        assert_eq!(document.read(0, 100).unwrap(), b"original\r\n");
        document.save(&source.path, |_, _| true).unwrap();
        assert_eq!(std::fs::read(&source.path).unwrap(), b"original\r\n");
        assert!(document.redo().unwrap());
        assert!(document.modified());
        assert_eq!(document.read(0, 100).unwrap(), b"updated\r\n");
    }

    #[test]
    fn cancel_and_external_change_preserve_destination() {
        let mut source = Scratch::new().unwrap();
        source.file().write_all(b"original").unwrap();
        let mut document = EditDocument::open(Some(&source.path)).unwrap();
        document.replace(0, 0, b"edit").unwrap();
        assert_eq!(
            document
                .save(&source.path, |_, _| false)
                .unwrap_err()
                .kind(),
            io::ErrorKind::Interrupted
        );
        assert_eq!(std::fs::read(&source.path).unwrap(), b"original");
        let mut changed = false;
        let path = source.path.clone();
        let result = document.save(&path, |done, _| {
            if done > 0 && !changed {
                source.file().seek(SeekFrom::End(0)).unwrap();
                source.file().write_all(b"external").unwrap();
                changed = true;
            }
            true
        });
        assert!(result.is_err());
        assert_eq!(std::fs::read(&source.path).unwrap(), b"originalexternal");
        assert!(document.modified());
    }

    #[cfg(any(windows, unix))]
    #[test]
    fn replacement_with_same_size_and_timestamp_is_not_overwritten() {
        let mut source = Scratch::new().unwrap();
        source.file().write_all(b"original").unwrap();
        source.file().sync_all().unwrap();
        drop(source.file.take());
        let modified = std::fs::metadata(&source.path).unwrap().modified().unwrap();
        let mut document = EditDocument::open(Some(&source.path)).unwrap();
        assert!(document.current_identity.is_some());
        document.replace(0, 0, b"edit").unwrap();

        let mut replacement = Scratch::new().unwrap();
        replacement.file().write_all(b"external").unwrap();
        replacement.file().sync_all().unwrap();
        replacement
            .file()
            .set_times(std::fs::FileTimes::new().set_modified(modified))
            .unwrap();
        drop(replacement.file.take());
        assert_eq!(
            std::fs::metadata(&replacement.path)
                .unwrap()
                .modified()
                .unwrap(),
            modified
        );
        std::fs::rename(&replacement.path, &source.path).unwrap();

        assert!(!document.unchanged().unwrap());
        assert!(document.save(&source.path, |_, _| true).is_err());
        assert_eq!(std::fs::read(&source.path).unwrap(), b"external");
        assert!(document.modified());
    }

    #[test]
    fn save_as_refuses_existing_and_tracks_new_destination() {
        let existing = Scratch::new().unwrap();
        let vacant = Scratch::new().unwrap();
        let path = vacant.path.clone();
        drop(vacant);
        let mut document = EditDocument::open(None).unwrap();
        document.replace(0, 0, b"new").unwrap();
        assert_eq!(
            document
                .save(&existing.path, |_, _| true)
                .unwrap_err()
                .kind(),
            io::ErrorKind::AlreadyExists
        );
        assert!(document.modified());
        document.save(&path, |_, _| true).unwrap();
        assert_eq!(std::fs::read(&path).unwrap(), b"new");
        assert!(!document.modified());
        document.replace(3, 0, b"!").unwrap();
        document.save(&path, |_, _| true).unwrap();
        assert_eq!(std::fs::read(&path).unwrap(), b"new!");
        drop(document);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn multi_chunk_save_cancellation_and_destination_race() {
        let vacant = Scratch::new().unwrap();
        let path = vacant.path.clone();
        drop(vacant);
        let mut document = EditDocument::open(None).unwrap();
        document.replace(0, 0, &vec![b'x'; MAX_READ]).unwrap();
        document.replace(MAX_READ as u64, 0, b"tail").unwrap();
        let mut calls = Vec::new();
        let error = document
            .save(&path, |done, total| {
                calls.push((done, total));
                done < MAX_READ as u64
            })
            .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::Interrupted);
        assert!(!path.exists());
        assert_eq!(
            calls,
            vec![
                (0, MAX_READ as u64 + 4),
                (MAX_READ as u64, MAX_READ as u64 + 4)
            ]
        );
        let mut created = false;
        let result = document.save(&path, |done, total| {
            if done == total && !created {
                std::fs::write(&path, b"external").unwrap();
                created = true;
            }
            true
        });
        assert!(result.is_err());
        assert_eq!(std::fs::read(&path).unwrap(), b"external");
        assert!(document.modified());
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn readonly_current_file_is_not_replaced() {
        let mut source = Scratch::new().unwrap();
        source.file().write_all(b"original").unwrap();
        let mut document = EditDocument::open(Some(&source.path)).unwrap();
        document.replace(0, 0, b"edit").unwrap();
        let original_permissions = std::fs::metadata(&source.path).unwrap().permissions();
        let mut readonly = original_permissions.clone();
        readonly.set_readonly(true);
        std::fs::set_permissions(&source.path, readonly).unwrap();
        let result = document.save(&source.path, |_, _| true);
        std::fs::set_permissions(&source.path, original_permissions).unwrap();
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::PermissionDenied);
        assert_eq!(std::fs::read(&source.path).unwrap(), b"original");
        assert!(document.modified());
    }

    #[test]
    fn validated_save_rejects_invalid_tail_without_replacing_original() {
        let mut source = Scratch::new().unwrap();
        let mut original = vec![b'a'; MAX_READ + 17];
        original.extend_from_slice(b"\xff");
        source.file().write_all(&original).unwrap();
        let mut document = EditDocument::open(Some(&source.path)).unwrap();
        document.replace(0, 0, b"x").unwrap();
        let error = document
            .save_with_validation(&source.path, true, |_, _| true)
            .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::InvalidData);
        assert_eq!(std::fs::read(&source.path).unwrap(), original);
        assert!(document.modified());
    }

    #[test]
    fn validated_save_accepts_utf8_split_across_write_chunks() {
        let mut source = Scratch::new().unwrap();
        let mut original = vec![b'a'; MAX_READ - 2];
        original.extend_from_slice("😀".as_bytes());
        source.file().write_all(&original).unwrap();
        let mut document = EditDocument::open(Some(&source.path)).unwrap();
        document
            .save_with_validation(&source.path, true, |_, _| true)
            .unwrap();
        assert_eq!(std::fs::read(&source.path).unwrap(), original);
    }
}
