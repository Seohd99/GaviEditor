use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use std::io;

pub(crate) const MAX_FIELDS: usize = 4096;
const MAX_QUERY: usize = 64 * 1024;
pub(crate) const CHUNK: usize = 256 * 1024;
const BOM: [u8; 3] = [0xef, 0xbb, 0xbf];

#[derive(Clone, Copy, PartialEq, Eq)]
enum Field {
    Start,
    Plain,
    Quoted,
    Closed,
}

struct Matcher {
    query: Vec<u8>,
    // Only substring search needs the prefix table.
    fallback: Option<Vec<usize>>,
    length: usize,
}

impl Matcher {
    fn new(query: &str, contains: bool) -> Self {
        let query = query.as_bytes().to_vec();
        let fallback = contains.then(|| {
            let mut prefix = vec![0; query.len()];
            for index in 1..query.len() {
                let mut matched = prefix[index - 1];
                while matched > 0 && query[matched] != query[index] {
                    matched = prefix[matched - 1];
                }
                prefix[index] = matched + usize::from(query[matched] == query[index]);
            }
            prefix
        });
        Self {
            query,
            fallback,
            length: 0,
        }
    }

    fn push(&mut self, byte: u8) {
        if let Some(prefix) = &self.fallback {
            if self.length == self.query.len() {
                return;
            }
            while self.length > 0 && self.query[self.length] != byte {
                self.length = prefix[self.length - 1];
            }
            self.length += usize::from(self.query[self.length] == byte);
        } else if self.query.get(self.length) == Some(&byte) {
            self.length += 1;
        } else {
            self.length = self.query.len() + 1;
        }
    }

    fn matched(&self) -> bool {
        self.length == self.query.len()
    }
}

pub(crate) struct Condition {
    pub(crate) column: usize,
    matcher: Matcher,
    matched: bool,
}

impl Condition {
    pub(crate) fn new(column: usize, query: &str, contains: bool) -> io::Result<Self> {
        if column >= MAX_FIELDS || query.len() > MAX_QUERY {
            return Err(invalid("invalid CSV filter column or query size"));
        }
        Ok(Self {
            column,
            matcher: Matcher::new(query, contains),
            matched: false,
        })
    }

    pub(crate) fn push(&mut self, byte: u8) {
        self.matcher.push(byte);
    }

    pub(crate) fn finish_field(&mut self) {
        self.matched = self.matcher.matched();
    }

    pub(crate) fn finish_row(&mut self) -> bool {
        self.matcher.length = 0;
        std::mem::take(&mut self.matched)
    }
}

pub(crate) fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

/// The parser tracks CSV framing. A projection receives only its requested fields.
pub(crate) trait Projection {
    fn captures(&self, column: usize) -> bool;
    fn push(&mut self, column: usize, byte: u8);
    fn finish_field(&mut self, column: usize);
    fn finish_row(&mut self, offset: u64) -> io::Result<()>;
}

pub(crate) struct Parser {
    separator: u8,
    field: Field,
    column: usize,
    capturing: bool,
    header: bool,
    skip_lf: bool,
    offset: u64,
    row_start: u64,
    prefix: [u8; 3],
    prefix_len: usize,
    finished: bool,
}

impl Parser {
    pub(crate) fn new(separator: u8) -> io::Result<Self> {
        if !separator.is_ascii() || matches!(separator, 0 | b'\r' | b'\n' | b'"') {
            return Err(invalid("separator must be one non-quote ASCII byte"));
        }
        Ok(Self {
            separator,
            field: Field::Start,
            column: 0,
            capturing: false,
            header: true,
            skip_lf: false,
            offset: 0,
            row_start: 0,
            prefix: [0; 3],
            prefix_len: 0,
            finished: false,
        })
    }

    pub(crate) fn feed(
        &mut self,
        mut bytes: &[u8],
        end: bool,
        output: &mut impl Projection,
    ) -> io::Result<()> {
        if self.finished || bytes.len() > CHUNK {
            return Err(invalid("invalid CSV filter input chunk"));
        }
        if self.offset == 0 {
            let count = (BOM.len() - self.prefix_len).min(bytes.len());
            self.prefix[self.prefix_len..self.prefix_len + count].copy_from_slice(&bytes[..count]);
            self.prefix_len += count;
            bytes = &bytes[count..];
            if self.prefix_len < BOM.len() && !end {
                return Ok(());
            }
            if self.prefix_len == BOM.len() && self.prefix == BOM {
                self.offset = BOM.len() as u64;
                self.row_start = self.offset;
            } else {
                let prefix = self.prefix;
                self.consume(&prefix[..self.prefix_len], output)?;
            }
        }
        self.consume(bytes, output)?;
        if end {
            if self.field == Field::Quoted {
                return Err(invalid("unterminated quoted field"));
            }
            if self.row_start < self.offset {
                self.finish_row(self.offset, output)?;
            }
            self.finished = true;
        }
        Ok(())
    }

    fn consume(&mut self, bytes: &[u8], output: &mut impl Projection) -> io::Result<()> {
        let start = self.offset;
        for (index, &byte) in bytes.iter().enumerate() {
            if self.skip_lf {
                self.skip_lf = false;
                if byte == b'\n' {
                    self.row_start = start + index as u64 + 1;
                    continue;
                }
            }
            if self.field == Field::Quoted {
                if byte == b'"' {
                    self.field = Field::Closed;
                } else if self.capturing {
                    output.push(self.column, byte);
                }
                continue;
            }
            match byte {
                b'"' if self.field == Field::Start => self.field = Field::Quoted,
                b'"' if self.field == Field::Closed => {
                    if self.capturing {
                        output.push(self.column, byte);
                    }
                    self.field = Field::Quoted;
                }
                b'\r' | b'\n' => {
                    self.finish_row(start + index as u64 + 1, output)?;
                    self.skip_lf = byte == b'\r';
                }
                _ if byte == self.separator => {
                    self.finish_field(output);
                    self.column += 1;
                    if self.column >= MAX_FIELDS {
                        return Err(invalid("record has too many fields"));
                    }
                    self.capturing = !self.header && output.captures(self.column);
                    self.field = Field::Start;
                }
                b'"' => return Err(invalid("quote in an unquoted field")),
                _ if self.field == Field::Closed => {
                    return Err(invalid("unexpected byte after closing quote"));
                }
                _ => {
                    if self.capturing {
                        output.push(self.column, byte);
                    }
                    self.field = Field::Plain;
                }
            }
        }
        self.offset += bytes.len() as u64;
        Ok(())
    }

    fn finish_field(&self, output: &mut impl Projection) {
        if self.capturing {
            output.finish_field(self.column);
        }
    }

    fn finish_row(&mut self, next_start: u64, output: &mut impl Projection) -> io::Result<()> {
        self.finish_field(output);
        if !self.header {
            output.finish_row(self.row_start)?;
        }
        self.row_start = next_start;
        self.header = false;
        self.column = 0;
        self.capturing = output.captures(0);
        self.field = Field::Start;
        Ok(())
    }
}

struct FilterOffsets<'a> {
    condition: &'a mut Condition,
    offsets: Vec<u8>,
}

impl Projection for FilterOffsets<'_> {
    fn captures(&self, column: usize) -> bool {
        self.condition.column == column
    }
    fn push(&mut self, _column: usize, byte: u8) {
        self.condition.push(byte);
    }
    fn finish_field(&mut self, _column: usize) {
        self.condition.finish_field();
    }
    fn finish_row(&mut self, offset: u64) -> io::Result<()> {
        if self.condition.finish_row() {
            self.offsets.extend_from_slice(&offset.to_le_bytes());
        }
        Ok(())
    }
}

#[pyclass]
pub(crate) struct CsvColumnScanner {
    parser: Parser,
    condition: Condition,
}

impl CsvColumnScanner {
    fn scan(&mut self, bytes: &[u8], end: bool) -> io::Result<Vec<u8>> {
        let mut output = FilterOffsets {
            condition: &mut self.condition,
            offsets: Vec::new(),
        };
        self.parser.feed(bytes, end, &mut output)?;
        Ok(output.offsets)
    }
}

#[pymethods]
impl CsvColumnScanner {
    #[classattr]
    const CHUNK_BYTES: usize = CHUNK;

    #[new]
    fn new(separator: u8, column: usize, query: &str, contains: bool) -> PyResult<Self> {
        let value_error = |err: io::Error| PyValueError::new_err(err.to_string());
        Ok(Self {
            parser: Parser::new(separator).map_err(value_error)?,
            condition: Condition::new(column, query, contains).map_err(value_error)?,
        })
    }

    fn feed<'py>(
        &mut self,
        py: Python<'py>,
        bytes: &[u8],
        end: bool,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let offsets = py
            .allow_threads(|| self.scan(bytes, end))
            .map_err(|err| PyValueError::new_err(err.to_string()))?;
        Ok(PyBytes::new_bound(py, &offsets))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn run(data: &[u8], width: usize, query: &str, contains: bool) -> Vec<u64> {
        let mut scanner = CsvColumnScanner::new(b',', 1, query, contains).unwrap();
        let mut result = Vec::new();
        for block in data.chunks(width) {
            result.extend(scanner.scan(block, false).unwrap());
        }
        result.extend(scanner.scan(b"", true).unwrap());
        let (offsets, remainder) = result.as_chunks::<8>();
        assert!(remainder.is_empty());
        offsets.iter().copied().map(u64::from_le_bytes).collect()
    }

    #[test]
    fn csv_filter_preserves_offsets_across_bom_quotes_and_mixed_endings() {
        let header = b"\xef\xbb\xbfa,b,c\r\n";
        let multiline = "x,\"한\"\"글,\r\n셀\",z\r".as_bytes();
        let missing = b"missing\r\n";
        let empty = b"x,\n";
        let last = b"x,\"\"";
        let data = [header.as_slice(), multiline, missing, empty, last].concat();
        let empty_offset = (header.len() + multiline.len() + missing.len()) as u64;
        for width in 1..=data.len() {
            assert_eq!(
                run(&data, width, "한\"글,\r\n셀", false),
                vec![header.len() as u64]
            );
            assert_eq!(
                run(&data, width, "글,\r\n", true),
                vec![header.len() as u64]
            );
            assert_eq!(
                run(&data, width, "", false),
                vec![empty_offset, empty_offset + empty.len() as u64]
            );
        }
    }

    #[test]
    fn csv_filter_matches_beyond_the_preview_without_accumulating_a_field() {
        let data = [
            b"a,b\nx,".as_slice(),
            &vec![b'a'; 5 * CHUNK],
            b"b\r\ny,aaab",
        ]
        .concat();
        let second_offset = (6 + 5 * CHUNK + 3) as u64;
        assert_eq!(run(&data, CHUNK, "aaab", true), vec![4, second_offset]);
        assert_eq!(run(&data, CHUNK, "aaab", false), vec![second_offset]);
    }

    #[test]
    fn csv_filter_handles_empty_input_and_rejects_malformed_rows() {
        assert!(run(b"", 1, "", false).is_empty());
        assert!(run(b"\xef\xbb\xbf", 1, "", false).is_empty());
        for data in [b"a,b\nx,\"open".as_slice(), b"a,b\nx,\"x\"z", b"a,b\nx,x\""] {
            let mut scanner = CsvColumnScanner::new(b',', 1, "", true).unwrap();
            assert!(scanner.scan(data, true).is_err());
        }
    }
}
