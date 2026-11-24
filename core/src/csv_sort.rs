use crate::csv_filter::{invalid, Condition, Parser, Projection, CHUNK, MAX_FIELDS};
use pyo3::prelude::*;
use std::cmp::Ordering;
use std::collections::{binary_heap::PeekMut, BinaryHeap};
use std::fs::{self, File};
use std::io::{self, BufReader, BufWriter, Read, Write};
use std::path::PathBuf;

const BATCH_BYTES: usize = 8 * 1024 * 1024;
const KEY_BYTES: usize = 1024 * 1024;
const MERGE_FAN_IN: usize = 32;
const MERGE_ROWS: usize = 65_536;
const MERGE_BYTES: usize = 4 * 1024 * 1024;
const BUFFER: usize = 64 * 1024;

enum Key {
    Integer(i64),
    Text(Vec<u8>),
    Missing,
}

struct Entry {
    offset: u64,
    key: Key,
}

impl Entry {
    fn order(&self, other: &Self, descending: bool) -> Ordering {
        let keys = match (&self.key, &other.key) {
            (Key::Missing, Key::Missing) => Ordering::Equal,
            (Key::Missing, _) => return Ordering::Greater,
            (_, Key::Missing) => return Ordering::Less,
            (Key::Integer(left), Key::Integer(right)) => left.cmp(right),
            (Key::Text(left), Key::Text(right)) => left.cmp(right),
            _ => unreachable!("entries from different sort modes"),
        };
        let keys = if descending { keys.reverse() } else { keys };
        keys.then_with(|| self.offset.cmp(&other.offset))
    }

    fn heap_bytes(&self) -> usize {
        size_of::<Self>()
            + match &self.key {
                Key::Text(text) => text.capacity(),
                _ => 0,
            }
    }

    fn write(&self, out: &mut impl Write) -> io::Result<usize> {
        out.write_all(&self.offset.to_le_bytes())?;
        match &self.key {
            Key::Missing => {
                out.write_all(&u32::MAX.to_le_bytes())?;
                Ok(12)
            }
            Key::Integer(value) => {
                // A batch has a single key mode. This marker is outside the text length range.
                out.write_all(&(u32::MAX - 1).to_le_bytes())?;
                out.write_all(&value.to_le_bytes())?;
                Ok(20)
            }
            Key::Text(text) => {
                out.write_all(&(text.len() as u32).to_le_bytes())?;
                out.write_all(text)?;
                Ok(12 + text.len())
            }
        }
    }

    fn read(input: &mut impl Read) -> io::Result<Self> {
        let mut head = [0; 12];
        input.read_exact(&mut head)?;
        let offset = u64::from_le_bytes(head[..8].try_into().unwrap());
        let length = u32::from_le_bytes(head[8..].try_into().unwrap());
        let key = match length {
            u32::MAX => Key::Missing,
            n if n == u32::MAX - 1 => {
                let mut bytes = [0; 8];
                input.read_exact(&mut bytes)?;
                Key::Integer(i64::from_le_bytes(bytes))
            }
            n if n as usize <= KEY_BYTES => {
                let mut bytes = vec![0; n as usize];
                input.read_exact(&mut bytes)?;
                Key::Text(bytes)
            }
            _ => return Err(invalid("invalid CSV sort index")),
        };
        Ok(Self { offset, key })
    }
}

struct Run {
    path: PathBuf,
    count: u64,
    bytes: u64,
}

struct Input {
    path: PathBuf,
    reader: BufReader<File>,
    remaining: u64,
}

impl Input {
    fn next(&mut self) -> io::Result<Option<Entry>> {
        if self.remaining == 0 {
            return Ok(None);
        }
        self.remaining -= 1;
        Entry::read(&mut self.reader).map(Some)
    }

    fn remove(self) {
        drop(self.reader);
        // The owning scratch directory also removes runs if deletion is delayed.
        let _ = fs::remove_file(self.path);
    }
}

struct Head {
    entry: Entry,
    input: usize,
    descending: bool,
}

impl Ord for Head {
    fn cmp(&self, other: &Self) -> Ordering {
        other.entry.order(&self.entry, self.descending)
    }
}

impl PartialOrd for Head {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl PartialEq for Head {
    fn eq(&self, other: &Self) -> bool {
        self.cmp(other) == Ordering::Equal
    }
}

impl Eq for Head {}

struct Merge {
    inputs: Vec<Option<Input>>,
    heap: BinaryHeap<Head>,
    output: BufWriter<File>,
    result: Run,
    final_index: bool,
}

impl Merge {
    fn new(runs: Vec<Run>, path: PathBuf, final_index: bool, descending: bool) -> io::Result<Self> {
        let output = BufWriter::with_capacity(BUFFER, File::create_new(&path)?);
        let mut job = Self {
            inputs: Vec::new(),
            heap: BinaryHeap::new(),
            output,
            final_index,
            result: Run {
                path,
                count: 0,
                bytes: 0,
            },
        };
        for run in runs {
            let reader = BufReader::with_capacity(BUFFER, File::open(&run.path)?);
            let mut input = Input {
                path: run.path,
                reader,
                remaining: run.count,
            };
            if let Some(entry) = input.next()? {
                job.heap.push(Head {
                    entry,
                    input: job.inputs.len(),
                    descending,
                });
                job.inputs.push(Some(input));
            }
        }
        Ok(job)
    }

    fn advance(&mut self) -> io::Result<bool> {
        let mut used = 0;
        for _ in 0..MERGE_ROWS {
            let Some(mut head) = self.heap.peek_mut() else {
                break;
            };
            let input = head.input;
            used += head.entry.heap_bytes();
            let written = if self.final_index {
                self.output.write_all(&head.entry.offset.to_le_bytes())?;
                8
            } else {
                head.entry.write(&mut self.output)?
            };
            self.result.count += 1;
            self.result.bytes += written as u64;
            if let Some(next) = self.inputs[input].as_mut().unwrap().next()? {
                head.entry = next;
            } else {
                PeekMut::pop(head);
                self.inputs[input].take().unwrap().remove();
            }
            if used >= MERGE_BYTES {
                break;
            }
        }
        self.output.flush()?;
        Ok(self.heap.is_empty())
    }
}

struct SortRows {
    directory: PathBuf,
    column: usize,
    descending: bool,
    integers: bool,
    condition: Option<Condition>,
    key: Vec<u8>,
    present: bool,
    over_limit: bool,
    batch: Vec<Entry>,
    batch_bytes: usize,
    runs: Vec<Run>,
    next_run: u64,
}

impl SortRows {
    fn run_path(&mut self) -> PathBuf {
        let path = self.directory.join(format!("run-{}.bin", self.next_run));
        self.next_run += 1;
        path
    }

    fn sort_batch(&mut self) {
        self.batch
            .sort_unstable_by(|left, right| left.order(right, self.descending));
    }

    fn flush_batch(&mut self) -> io::Result<()> {
        if self.batch.is_empty() {
            return Ok(());
        }
        self.sort_batch();
        let path = self.run_path();
        let mut output = BufWriter::with_capacity(BUFFER, File::create_new(&path)?);
        let mut bytes = 0;
        for entry in &self.batch {
            bytes += entry.write(&mut output)? as u64;
        }
        output.flush()?;
        self.runs.push(Run {
            path,
            count: self.batch.len() as u64,
            bytes,
        });
        self.batch.clear();
        self.batch_bytes = 0;
        Ok(())
    }

    fn key(&mut self) -> Key {
        if !self.present {
            return Key::Missing;
        }
        if self.integers {
            return std::str::from_utf8(&self.key)
                .ok()
                .and_then(|value| value.trim().parse().ok())
                .map_or(Key::Missing, Key::Integer);
        }
        Key::Text(std::mem::take(&mut self.key))
    }
}

impl Projection for SortRows {
    fn captures(&self, column: usize) -> bool {
        self.column == column
            || self
                .condition
                .as_ref()
                .is_some_and(|filter| filter.column == column)
    }

    fn push(&mut self, column: usize, byte: u8) {
        if self.column == column {
            if self.key.len() < KEY_BYTES {
                self.key.push(byte);
            } else {
                self.over_limit = true;
            }
        }
        if let Some(filter) = self
            .condition
            .as_mut()
            .filter(|filter| filter.column == column)
        {
            filter.push(byte);
        }
    }

    fn finish_field(&mut self, column: usize) {
        self.present |= self.column == column;
        if let Some(filter) = self
            .condition
            .as_mut()
            .filter(|filter| filter.column == column)
        {
            filter.finish_field();
        }
    }

    fn finish_row(&mut self, offset: u64) -> io::Result<()> {
        if self.condition.as_mut().is_none_or(Condition::finish_row) {
            if self.over_limit {
                return Err(invalid("CSV sort key exceeds 1 MiB"));
            }
            let entry = Entry {
                offset,
                key: self.key(),
            };
            self.batch_bytes += entry.heap_bytes();
            self.batch.push(entry);
            if self.batch_bytes >= BATCH_BYTES {
                self.flush_batch()?;
            }
        }
        self.key.clear();
        self.present = false;
        self.over_limit = false;
        Ok(())
    }
}

#[pyclass]
pub(crate) struct CsvColumnSorter {
    parser: Parser,
    rows: SortRows,
    merge: Option<Merge>,
    scanned: bool,
    complete: bool,
    available: u64,
}

impl CsvColumnSorter {
    fn scan(&mut self, bytes: &[u8], end: bool) -> io::Result<()> {
        if self.needs_merge() || self.complete {
            return Err(invalid("invalid CSV sort state"));
        }
        self.parser.feed(bytes, end, &mut self.rows)?;
        if end {
            self.scanned = true;
            if self.rows.runs.is_empty() {
                // A small table only needs the final offset index.
                self.rows.sort_batch();
                let mut out = BufWriter::with_capacity(
                    BUFFER,
                    File::create_new(self.rows.directory.join("offsets.bin"))?,
                );
                for entry in &self.rows.batch {
                    out.write_all(&entry.offset.to_le_bytes())?;
                }
                out.flush()?;
                self.available = self.rows.batch.len() as u64;
                self.rows.batch = Vec::new();
                self.complete = true;
            } else {
                self.rows.flush_batch()?;
                self.rows.batch = Vec::new();
            }
        }
        Ok(())
    }

    fn merge_step(&mut self) -> io::Result<()> {
        if !self.needs_merge() {
            return Err(invalid("invalid CSV sort state"));
        }
        if self.merge.is_none() {
            let final_index = self.scanned && self.rows.runs.len() <= MERGE_FAN_IN;
            let (runs, path) = if final_index {
                (
                    std::mem::take(&mut self.rows.runs),
                    self.rows.directory.join("offsets.bin"),
                )
            } else {
                // Repeated consolidation must not keep rewriting the largest runs.
                self.rows.runs.sort_unstable_by_key(|run| run.bytes);
                let runs = self.rows.runs.drain(..MERGE_FAN_IN).collect();
                (runs, self.rows.run_path())
            };
            self.merge = Some(Merge::new(runs, path, final_index, self.rows.descending)?);
        }
        let merge = self.merge.as_mut().unwrap();
        let finished = merge.advance()?;
        if merge.final_index {
            self.available = merge.result.count;
            self.complete = finished;
        }
        if finished {
            let merge = self.merge.take().unwrap();
            if !merge.final_index {
                self.rows.runs.push(merge.result);
            }
        }
        Ok(())
    }
}

#[pymethods]
impl CsvColumnSorter {
    #[classattr]
    const CHUNK_BYTES: usize = CHUNK;

    #[new]
    #[pyo3(signature = (directory, separator, column, descending, integers, condition=None))]
    fn new(
        directory: PathBuf,
        separator: u8,
        column: usize,
        descending: bool,
        integers: bool,
        condition: Option<(usize, String, bool)>,
    ) -> PyResult<Self> {
        if column >= MAX_FIELDS {
            return Err(invalid("invalid CSV sort column").into());
        }
        let condition = condition
            .map(|(column, text, contains)| Condition::new(column, &text, contains))
            .transpose()?;
        Ok(Self {
            parser: Parser::new(separator)?,
            merge: None,
            scanned: false,
            complete: false,
            available: 0,
            rows: SortRows {
                directory,
                column,
                descending,
                integers,
                condition,
                key: Vec::new(),
                present: false,
                over_limit: false,
                batch: Vec::new(),
                batch_bytes: 0,
                runs: Vec::new(),
                next_run: 0,
            },
        })
    }

    #[getter]
    fn needs_merge(&self) -> bool {
        !self.complete
            && (self.scanned || self.merge.is_some() || self.rows.runs.len() >= 2 * MERGE_FAN_IN)
    }

    #[getter]
    fn complete(&self) -> bool {
        self.complete
    }

    #[getter]
    fn available(&self) -> u64 {
        self.available
    }

    fn feed(&mut self, py: Python<'_>, bytes: &[u8], end: bool) -> PyResult<()> {
        Ok(py.allow_threads(|| self.scan(bytes, end))?)
    }

    fn merge_next(&mut self, py: Python<'_>) -> PyResult<()> {
        Ok(py.allow_threads(|| self.merge_step())?)
    }
}
