//! Token colouring for small UTF-8 source files.
//!
//! The caller bounds the input size; the lexers make one forward pass and
//! never allocate per byte. Spans are byte ranges into the whole buffer,
//! sorted, non-overlapping and merged when adjacent spans share a kind.
//! Plain text is not stored. A span may cross line breaks (block comments).

pub const KEYWORD: u8 = 1;
pub const STRING: u8 = 2;
pub const COMMENT: u8 = 3;
pub const NUMBER: u8 = 4;
pub const FUNCTION: u8 = 5;
pub const TAG: u8 = 6;
pub const ATTRIBUTE: u8 = 7;
pub const HEADING: u8 = 8;
pub const EMPHASIS: u8 = 9;
pub const CODE: u8 = 10;
pub const LINK: u8 = 11;

const CHECK_INTERVAL: usize = 64 * 1024;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Language {
    JavaScript,
    TypeScript,
    Json,
    Html,
    Css,
    Markdown,
}

impl Language {
    pub fn from_name(name: &str) -> Option<Self> {
        match name.trim().to_ascii_lowercase().as_str() {
            "javascript" | "js" | "mjs" | "cjs" | "jsx" | "node" => Some(Self::JavaScript),
            "typescript" | "ts" | "tsx" | "mts" | "cts" => Some(Self::TypeScript),
            "json" | "jsonc" | "json5" => Some(Self::Json),
            "html" | "htm" | "xhtml" | "xml" | "svg" | "vue" => Some(Self::Html),
            "css" => Some(Self::Css),
            "markdown" | "md" => Some(Self::Markdown),
            _ => None,
        }
    }
}

#[derive(Debug, Default, PartialEq, Eq)]
pub struct Spans {
    pub starts: Vec<u32>,
    pub ends: Vec<u32>,
    pub kinds: Vec<u8>,
}

impl Spans {
    fn push(&mut self, start: usize, end: usize, kind: u8) {
        if start >= end {
            return;
        }
        let (start, end) = (start as u32, end as u32);
        if let (Some(&last_kind), Some(last_end)) = (self.kinds.last(), self.ends.last_mut()) {
            debug_assert!(*last_end <= start, "spans must be pushed in order");
            if last_kind == kind && *last_end == start {
                *last_end = end;
                return;
            }
        }
        self.starts.push(start);
        self.ends.push(end);
        self.kinds.push(kind);
    }

    pub fn len(&self) -> usize {
        self.kinds.len()
    }

    pub fn is_empty(&self) -> bool {
        self.kinds.is_empty()
    }
}

#[derive(Debug, PartialEq, Eq)]
pub struct Cancelled;

struct Cx<'a> {
    spans: Spans,
    cancel: &'a dyn Fn(usize) -> bool,
    next_check: usize,
}

impl Cx<'_> {
    #[inline]
    fn tick(&mut self, position: usize) -> Result<(), Cancelled> {
        if position >= self.next_check {
            self.next_check = position + CHECK_INTERVAL;
            if (self.cancel)(position) {
                return Err(Cancelled);
            }
        }
        Ok(())
    }

    #[inline]
    fn push(&mut self, start: usize, end: usize, kind: u8) {
        self.spans.push(start, end, kind);
    }
}

/// Colour `text`, which must be at most `u32::MAX` bytes. `cancel` receives
/// the current position roughly every 64 KiB and stops the pass when true.
pub fn highlight(
    text: &[u8],
    language: Language,
    cancel: &dyn Fn(usize) -> bool,
) -> Result<Spans, Cancelled> {
    assert!(text.len() <= u32::MAX as usize);
    let mut cx = Cx {
        spans: Spans::default(),
        cancel,
        next_check: 0,
    };
    let start = if text.starts_with(b"\xEF\xBB\xBF") {
        3
    } else {
        0
    };
    lex(&mut cx, text, start, text.len(), language, 0)?;
    Ok(cx.spans)
}

fn lex(
    cx: &mut Cx<'_>,
    t: &[u8],
    start: usize,
    end: usize,
    language: Language,
    depth: u8,
) -> Result<(), Cancelled> {
    match language {
        Language::JavaScript => lex_js(cx, t, start, end, JsFlavor::JavaScript),
        Language::TypeScript => lex_js(cx, t, start, end, JsFlavor::TypeScript),
        Language::Json => lex_js(cx, t, start, end, JsFlavor::Json),
        Language::Html => lex_html(cx, t, start, end),
        Language::Css => lex_css(cx, t, start, end),
        Language::Markdown => lex_markdown(cx, t, start, end, depth),
    }
}

// ---------------------------------------------------------------- helpers

#[inline]
fn at(t: &[u8], i: usize, end: usize) -> u8 {
    if i < end {
        t[i]
    } else {
        0
    }
}

#[inline]
fn is_newline(c: u8) -> bool {
    c == b'\n' || c == b'\r'
}

#[inline]
fn is_space(c: u8) -> bool {
    matches!(c, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c)
}

#[inline]
fn is_ident_start(c: u8) -> bool {
    c.is_ascii_alphabetic() || c == b'_' || c == b'$' || c >= 0x80
}

#[inline]
fn is_ident_char(c: u8) -> bool {
    c.is_ascii_alphanumeric() || c == b'_' || c == b'$' || c >= 0x80
}

fn line_end(t: &[u8], mut i: usize, end: usize) -> usize {
    while i < end && !is_newline(t[i]) {
        i += 1;
    }
    i
}

/// Position after the line break at `i` (which must be at a line end).
fn after_newline(t: &[u8], i: usize, end: usize) -> usize {
    if i >= end {
        end
    } else if t[i] == b'\r' && at(t, i + 1, end) == b'\n' {
        i + 2
    } else {
        i + 1
    }
}

fn find(t: &[u8], from: usize, end: usize, needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || end < needle.len() {
        return None;
    }
    let first = needle[0];
    let last = end - needle.len();
    let mut i = from;
    while i <= last {
        if t[i] == first && &t[i..i + needle.len()] == needle {
            return Some(i);
        }
        i += 1;
    }
    None
}

fn starts_with_ci(t: &[u8], i: usize, end: usize, needle: &[u8]) -> bool {
    i + needle.len() <= end && t[i..i + needle.len()].eq_ignore_ascii_case(needle)
}

fn find_ci(t: &[u8], from: usize, end: usize, needle: &[u8]) -> Option<usize> {
    let mut i = from;
    while i + needle.len() <= end {
        if t[i] == b'<' && starts_with_ci(t, i, end, needle) {
            return Some(i);
        }
        i += 1;
    }
    None
}

/// Quoted string from the opening quote at `i`; stops before an unescaped
/// line break when `multiline` is false. Returns the end position.
fn quoted(t: &[u8], i: usize, end: usize, multiline: bool) -> usize {
    let quote = t[i];
    let mut j = i + 1;
    while j < end {
        let c = t[j];
        if c == b'\\' {
            j = (j + 2).min(end);
            if j <= end && j >= 1 && t[j - 1] == b'\r' && at(t, j, end) == b'\n' {
                j += 1;
            }
            continue;
        }
        if c == quote {
            return j + 1;
        }
        if !multiline && is_newline(c) {
            return j;
        }
        j += 1;
    }
    end
}

/// HTML character reference such as `&amp;` or `&#x1F600;`.
fn entity(t: &[u8], i: usize, end: usize) -> Option<usize> {
    let mut j = i + 1;
    let numeric = at(t, j, end) == b'#';
    if numeric {
        j += 1;
        if matches!(at(t, j, end), b'x' | b'X') {
            j += 1;
        }
    }
    let body = j;
    while j < end && j - i < 40 && t[j].is_ascii_alphanumeric() {
        j += 1;
    }
    (j > body && at(t, j, end) == b';').then_some(j + 1)
}

// ------------------------------------------------------------- JavaScript

#[derive(Clone, Copy, PartialEq, Eq)]
enum JsFlavor {
    JavaScript,
    TypeScript,
    Json,
}

const JS_KEYWORDS: &[&[u8]] = &[
    b"as",
    b"async",
    b"await",
    b"break",
    b"case",
    b"catch",
    b"class",
    b"const",
    b"continue",
    b"debugger",
    b"default",
    b"delete",
    b"do",
    b"else",
    b"export",
    b"extends",
    b"false",
    b"finally",
    b"for",
    b"from",
    b"function",
    b"if",
    b"import",
    b"in",
    b"instanceof",
    b"let",
    b"new",
    b"null",
    b"of",
    b"return",
    b"static",
    b"super",
    b"switch",
    b"this",
    b"throw",
    b"true",
    b"try",
    b"typeof",
    b"undefined",
    b"var",
    b"void",
    b"while",
    b"with",
    b"yield",
];

const TS_KEYWORDS: &[&[u8]] = &[
    b"abstract",
    b"declare",
    b"enum",
    b"implements",
    b"interface",
    b"is",
    b"keyof",
    b"namespace",
    b"private",
    b"protected",
    b"public",
    b"readonly",
    b"satisfies",
    b"type",
];

const JSON_KEYWORDS: &[&[u8]] = &[b"true", b"false", b"null"];

// After these words a `/` starts a regular expression, not a division.
const REGEX_AFTER: &[&[u8]] = &[
    b"await",
    b"case",
    b"delete",
    b"do",
    b"else",
    b"in",
    b"instanceof",
    b"new",
    b"of",
    b"return",
    b"throw",
    b"typeof",
    b"void",
    b"yield",
];

fn js_keyword(word: &[u8], flavor: JsFlavor) -> bool {
    match flavor {
        JsFlavor::Json => JSON_KEYWORDS.contains(&word),
        JsFlavor::JavaScript => JS_KEYWORDS.contains(&word),
        JsFlavor::TypeScript => JS_KEYWORDS.contains(&word) || TS_KEYWORDS.contains(&word),
    }
}

fn js_number(t: &[u8], i: usize, end: usize) -> usize {
    let hex = t[i] == b'0' && matches!(at(t, i + 1, end), b'x' | b'X');
    let mut j = i + 1;
    while j < end {
        let c = t[j];
        let exponent_sign = (c == b'+' || c == b'-') && !hex && matches!(t[j - 1], b'e' | b'E');
        if !(c.is_ascii_alphanumeric() || c == b'_' || c == b'.' || exponent_sign) {
            break;
        }
        j += 1;
    }
    j
}

/// Regular expression literal at `i` (a `/`), or None when the line ends first.
fn js_regex(t: &[u8], i: usize, end: usize) -> Option<usize> {
    let mut j = i + 1;
    let mut class = false;
    while j < end {
        match t[j] {
            b'\\' if is_newline(at(t, j + 1, end)) => return None,
            b'\\' => j += 2,
            b'\n' | b'\r' => return None,
            b'[' => {
                class = true;
                j += 1;
            }
            b']' => {
                class = false;
                j += 1;
            }
            b'/' if !class => {
                j += 1;
                while j < end && t[j].is_ascii_alphabetic() {
                    j += 1;
                }
                return Some(j);
            }
            _ => j += 1,
        }
    }
    None
}

/// Template literal text from `i` until the closing backtick (returns
/// `(end, false)`) or after a `${` (returns `(position, true)`).
fn js_template(t: &[u8], mut i: usize, end: usize) -> (usize, bool) {
    while i < end {
        match t[i] {
            b'\\' => i += 2,
            b'`' => return (i + 1, false),
            b'$' if at(t, i + 1, end) == b'{' => return (i + 2, true),
            _ => i += 1,
        }
    }
    (end, false)
}

fn lex_js(
    cx: &mut Cx<'_>,
    t: &[u8],
    mut i: usize,
    end: usize,
    flavor: JsFlavor,
) -> Result<(), Cancelled> {
    let json = flavor == JsFlavor::Json;
    // Brace depth at which each open template `${` expression started.
    let mut templates: Vec<usize> = Vec::new();
    let mut braces = 0usize;
    let mut regex_allowed = true;
    let mut after_dot = false;
    while i < end {
        cx.tick(i)?;
        let c = t[i];
        if is_space(c) {
            i += 1;
            continue;
        }
        let next = at(t, i + 1, end);
        match c {
            b'/' if next == b'/' => {
                let stop = line_end(t, i, end);
                cx.push(i, stop, COMMENT);
                i = stop;
            }
            b'/' if next == b'*' => {
                let stop = find(t, i + 2, end, b"*/").map_or(end, |p| p + 2);
                cx.push(i, stop, COMMENT);
                i = stop;
            }
            b'/' if regex_allowed && !json => match js_regex(t, i, end) {
                Some(stop) => {
                    cx.push(i, stop, STRING);
                    i = stop;
                    regex_allowed = false;
                }
                None => {
                    i += 1;
                    regex_allowed = true;
                }
            },
            b'"' | b'\'' => {
                let stop = quoted(t, i, end, false);
                let mut kind = STRING;
                if json {
                    let mut j = stop;
                    while j < end && is_space(t[j]) {
                        j += 1;
                    }
                    if at(t, j, end) == b':' {
                        kind = ATTRIBUTE;
                    }
                }
                cx.push(i, stop, kind);
                i = stop;
                regex_allowed = false;
                after_dot = false;
            }
            b'`' if !json => {
                let (stop, expression) = js_template(t, i + 1, end);
                cx.push(i, stop, STRING);
                i = stop;
                if expression {
                    templates.push(braces);
                    braces += 1;
                    regex_allowed = true;
                } else {
                    regex_allowed = false;
                }
                after_dot = false;
            }
            b'}' if templates.last() == Some(&(braces.saturating_sub(1))) && braces > 0 => {
                braces -= 1;
                templates.pop();
                let (stop, expression) = js_template(t, i + 1, end);
                cx.push(i, stop, STRING);
                i = stop;
                if expression {
                    templates.push(braces);
                    braces += 1;
                    regex_allowed = true;
                } else {
                    regex_allowed = false;
                }
            }
            b'0'..=b'9' => {
                let stop = js_number(t, i, end);
                cx.push(i, stop, NUMBER);
                i = stop;
                regex_allowed = false;
                after_dot = false;
            }
            b'.' if next.is_ascii_digit() => {
                let stop = js_number(t, i, end);
                cx.push(i, stop, NUMBER);
                i = stop;
                regex_allowed = false;
            }
            b'-' if json && next.is_ascii_digit() => {
                let stop = js_number(t, i + 1, end);
                cx.push(i, stop, NUMBER);
                i = stop;
            }
            _ if is_ident_start(c) => {
                let mut j = i + 1;
                while j < end && is_ident_char(t[j]) {
                    j += 1;
                }
                let word = &t[i..j];
                if !after_dot && js_keyword(word, flavor) {
                    cx.push(i, j, KEYWORD);
                    regex_allowed = REGEX_AFTER.contains(&word);
                } else {
                    let mut k = j;
                    while k < end && (t[k] == b' ' || t[k] == b'\t') {
                        k += 1;
                    }
                    if !json && at(t, k, end) == b'(' {
                        cx.push(i, j, FUNCTION);
                    }
                    regex_allowed = false;
                }
                after_dot = false;
                i = j;
            }
            _ => {
                // Punctuation and operators.
                match c {
                    b'{' => braces += 1,
                    b'}' => braces = braces.saturating_sub(1),
                    _ => {}
                }
                regex_allowed = !matches!(c, b')' | b']');
                after_dot = c == b'.' || (c == b'?' && next == b'.');
                i += if c == b'?' && next == b'.' { 2 } else { 1 };
            }
        }
    }
    Ok(())
}

// ------------------------------------------------------------------- HTML

#[inline]
fn is_tag_name_char(c: u8) -> bool {
    c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_' | b':' | b'.') || c >= 0x80
}

fn lex_html(cx: &mut Cx<'_>, t: &[u8], mut i: usize, end: usize) -> Result<(), Cancelled> {
    while i < end {
        cx.tick(i)?;
        match t[i] {
            b'<' => i = html_markup(cx, t, i, end)?,
            b'&' => match entity(t, i, end) {
                Some(stop) => {
                    cx.push(i, stop, NUMBER);
                    i = stop;
                }
                None => i += 1,
            },
            _ => {
                i += 1;
                while i < end && t[i] != b'<' && t[i] != b'&' {
                    i += 1;
                }
            }
        }
    }
    Ok(())
}

/// Markup starting with `<` at `i`; returns the position after it.
fn html_markup(cx: &mut Cx<'_>, t: &[u8], i: usize, end: usize) -> Result<usize, Cancelled> {
    let next = at(t, i + 1, end);
    if t[i..end].starts_with(b"<!--") {
        let stop = find(t, i + 4, end, b"-->").map_or(end, |p| p + 3);
        cx.push(i, stop, COMMENT);
        return Ok(stop);
    }
    if starts_with_ci(t, i, end, b"<![CDATA[") {
        let stop = find(t, i + 9, end, b"]]>").map_or(end, |p| p + 3);
        cx.push(i, stop, STRING);
        return Ok(stop);
    }
    if next == b'!' || next == b'?' {
        let stop = find(t, i + 2, end, b">").map_or(end, |p| p + 1);
        cx.push(i, stop, KEYWORD);
        return Ok(stop);
    }
    let closing = next == b'/';
    let name_start = if closing { i + 2 } else { i + 1 };
    let first = at(t, name_start, end);
    if !(first.is_ascii_alphabetic() || first >= 0x80) {
        return Ok(i + 1);
    }
    let mut j = name_start + 1;
    while j < end && is_tag_name_char(t[j]) {
        j += 1;
    }
    let name_end = j;
    cx.push(i, name_end, TAG);
    let mut self_closing = false;
    // Attributes until `>`.
    loop {
        while j < end && is_space(t[j]) {
            j += 1;
        }
        if j >= end {
            return Ok(end);
        }
        match t[j] {
            b'>' => {
                cx.push(j, j + 1, TAG);
                j += 1;
                break;
            }
            b'/' if at(t, j + 1, end) == b'>' => {
                cx.push(j, j + 2, TAG);
                j += 2;
                self_closing = true;
                break;
            }
            b'<' => break, // malformed: a new tag starts
            b'/' | b'"' | b'\'' | b'=' => j += 1,
            _ => {
                let attribute = j;
                while j < end
                    && !is_space(t[j])
                    && !matches!(t[j], b'>' | b'=' | b'<')
                    && !(t[j] == b'/' && at(t, j + 1, end) == b'>')
                {
                    j += 1;
                }
                cx.push(attribute, j, if closing { TAG } else { ATTRIBUTE });
                let mut k = j;
                while k < end && is_space(t[k]) {
                    k += 1;
                }
                if at(t, k, end) == b'=' {
                    k += 1;
                    while k < end && is_space(t[k]) {
                        k += 1;
                    }
                    if matches!(at(t, k, end), b'"' | b'\'') {
                        let stop = quoted_plain(t, k, end);
                        cx.push(k, stop, STRING);
                        j = stop;
                    } else {
                        let value = k;
                        while k < end && !is_space(t[k]) && t[k] != b'>' {
                            k += 1;
                        }
                        cx.push(value, k, STRING);
                        j = k;
                    }
                }
            }
        }
    }
    if closing || self_closing {
        return Ok(j);
    }
    let name = &t[name_start..name_end];
    if name.eq_ignore_ascii_case(b"script") || name.eq_ignore_ascii_case(b"style") {
        let close: &[u8] = if name.eq_ignore_ascii_case(b"script") {
            b"</script"
        } else {
            b"</style"
        };
        let stop = find_ci(t, j, end, close).unwrap_or(end);
        if name.eq_ignore_ascii_case(b"script") {
            lex_js(cx, t, j, stop, JsFlavor::JavaScript)?;
        } else {
            lex_css(cx, t, j, stop)?;
        }
        return Ok(stop);
    }
    Ok(j)
}

/// HTML attribute values have no escapes and may span lines.
fn quoted_plain(t: &[u8], i: usize, end: usize) -> usize {
    let quote = t[i];
    let mut j = i + 1;
    while j < end && t[j] != quote {
        j += 1;
    }
    (j + 1).min(end)
}

// -------------------------------------------------------------------- CSS

#[inline]
fn is_css_ident_start(c: u8) -> bool {
    c.is_ascii_alphabetic() || c == b'_' || c == b'-' || c >= 0x80
}

#[inline]
fn is_css_ident_char(c: u8) -> bool {
    c.is_ascii_alphanumeric() || c == b'_' || c == b'-' || c >= 0x80
}

fn css_ident(t: &[u8], mut i: usize, end: usize) -> usize {
    while i < end {
        if is_css_ident_char(t[i]) {
            i += 1;
        } else if t[i] == b'\\' && i + 1 < end && !is_newline(t[i + 1]) {
            i += 2;
        } else {
            break;
        }
    }
    i
}

fn css_number(t: &[u8], i: usize, end: usize) -> usize {
    let mut j = i + 1;
    while j < end && (t[j].is_ascii_digit() || t[j] == b'.') {
        j += 1;
    }
    if matches!(at(t, j, end), b'e' | b'E') && at(t, j + 1, end).is_ascii_digit() {
        j += 2;
        while j < end && t[j].is_ascii_digit() {
            j += 1;
        }
    }
    if at(t, j, end) == b'%' {
        return j + 1;
    }
    while j < end && t[j].is_ascii_alphabetic() {
        j += 1;
    }
    j
}

/// Inside a block: a statement is a declaration unless `{` comes before
/// `;` or `}` (a nested rule).
fn css_is_declaration(t: &[u8], mut i: usize, end: usize) -> bool {
    let mut parens = 0usize;
    while i < end {
        match t[i] {
            b'"' | b'\'' => {
                i = quoted(t, i, end, false);
                continue;
            }
            b'/' if at(t, i + 1, end) == b'*' => {
                i = find(t, i + 2, end, b"*/").map_or(end, |p| p + 2);
                continue;
            }
            b'(' => parens += 1,
            b')' => parens = parens.saturating_sub(1),
            b'{' if parens == 0 => return false,
            b';' | b'}' if parens == 0 => return true,
            _ => {}
        }
        i += 1;
    }
    true
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum CssPart {
    Selector,
    AtRule,
    Property,
    Value,
}

fn lex_css(cx: &mut Cx<'_>, t: &[u8], mut i: usize, end: usize) -> Result<(), Cancelled> {
    let mut depth = 0usize;
    let mut part: Option<CssPart> = None;
    while i < end {
        cx.tick(i)?;
        let c = t[i];
        if is_space(c) {
            i += 1;
            continue;
        }
        let next = at(t, i + 1, end);
        if c == b'/' && next == b'*' {
            let stop = find(t, i + 2, end, b"*/").map_or(end, |p| p + 2);
            cx.push(i, stop, COMMENT);
            i = stop;
            continue;
        }
        if (c == b'<' && t[i..end].starts_with(b"<!--"))
            || (c == b'-' && t[i..end].starts_with(b"-->"))
        {
            i += if c == b'<' { 4 } else { 3 };
            continue;
        }
        match c {
            b'{' => {
                depth += 1;
                part = None;
                i += 1;
                continue;
            }
            b'}' => {
                depth = depth.saturating_sub(1);
                part = None;
                i += 1;
                continue;
            }
            b';' => {
                part = None;
                i += 1;
                continue;
            }
            _ => {}
        }
        // Classify once per statement; the look-ahead is linear in its length.
        let current = *part.get_or_insert_with(|| {
            if c == b'@' {
                CssPart::AtRule
            } else if depth > 0 && css_is_declaration(t, i, end) {
                CssPart::Property
            } else {
                CssPart::Selector
            }
        });
        match c {
            b'"' | b'\'' => {
                let stop = quoted(t, i, end, false);
                cx.push(i, stop, STRING);
                i = stop;
            }
            b'@' if is_css_ident_start(next) => {
                let stop = css_ident(t, i + 1, end);
                cx.push(i, stop, KEYWORD);
                i = stop;
            }
            b'!' if current == CssPart::Value => {
                let mut j = i + 1;
                while j < end && t[j] == b' ' {
                    j += 1;
                }
                let stop = css_ident(t, j, end);
                if t[j..stop].eq_ignore_ascii_case(b"important") {
                    cx.push(i, stop, KEYWORD);
                    i = stop;
                } else {
                    i += 1;
                }
            }
            b':' if current == CssPart::Property => {
                part = Some(CssPart::Value);
                i += 1;
            }
            b':' if current == CssPart::Selector => {
                let start = i;
                let mut j = i + 1;
                if at(t, j, end) == b':' {
                    j += 1;
                }
                let stop = css_ident(t, j, end);
                cx.push(start, stop, KEYWORD);
                i = stop.max(i + 1);
            }
            b'#' if current == CssPart::Value => {
                let stop = css_ident(t, i + 1, end);
                cx.push(i, stop, NUMBER);
                i = stop.max(i + 1);
            }
            b'#' | b'.' if current == CssPart::Selector && is_css_ident_start(next) => {
                let stop = css_ident(t, i + 1, end);
                cx.push(i, stop, ATTRIBUTE);
                i = stop;
            }
            b'[' if current == CssPart::Selector => {
                let stop = css_ident(t, i + 1, end);
                cx.push(i + 1, stop, ATTRIBUTE);
                i = stop.max(i + 1);
            }
            b'0'..=b'9' => {
                let stop = css_number(t, i, end);
                cx.push(i, stop, NUMBER);
                i = stop;
            }
            b'.' | b'+' | b'-' if current != CssPart::Selector && next.is_ascii_digit() => {
                let stop = css_number(t, i, end);
                cx.push(i, stop, NUMBER);
                i = stop;
            }
            _ if is_css_ident_start(c) => {
                let stop = css_ident(t, i, end);
                match current {
                    CssPart::Property => cx.push(i, stop, ATTRIBUTE),
                    CssPart::Selector => cx.push(i, stop, TAG),
                    CssPart::Value | CssPart::AtRule => {
                        if at(t, stop, end) == b'(' {
                            cx.push(i, stop, FUNCTION);
                            if t[i..stop].eq_ignore_ascii_case(b"url") {
                                let close = (stop + 1..end)
                                    .find(|&p| t[p] == b')' || is_newline(t[p]))
                                    .unwrap_or(end);
                                let mut value = stop + 1;
                                while value < close && t[value] == b' ' {
                                    value += 1;
                                }
                                if !matches!(at(t, value, end), b'"' | b'\'') {
                                    cx.push(value, close, STRING);
                                    i = close;
                                    continue;
                                }
                            }
                        }
                    }
                }
                i = stop;
            }
            _ => i += 1,
        }
    }
    Ok(())
}

// --------------------------------------------------------------- Markdown

struct Line {
    start: usize,
    end: usize,
    next: usize,
    indent: usize,
    content: usize,
}

fn md_line(t: &[u8], start: usize, end: usize) -> Line {
    let stop = line_end(t, start, end);
    let mut indent = 0;
    let mut content = start;
    while content < stop {
        match t[content] {
            b' ' => indent += 1,
            b'\t' => indent += 4 - indent % 4,
            _ => break,
        }
        content += 1;
    }
    Line {
        start,
        end: stop,
        next: after_newline(t, stop, end),
        indent,
        content,
    }
}

fn is_blank(line: &Line) -> bool {
    line.content == line.end
}

/// Run of `c` at `i` and the position after it.
fn run(t: &[u8], i: usize, end: usize, c: u8) -> usize {
    let mut j = i;
    while j < end && t[j] == c {
        j += 1;
    }
    j
}

fn only_space(t: &[u8], i: usize, end: usize) -> bool {
    t[i..end].iter().all(|&c| c == b' ' || c == b'\t')
}

fn setext_underline(t: &[u8], line: &Line) -> bool {
    if line.indent > 3 || is_blank(line) {
        return false;
    }
    let c = t[line.content];
    (c == b'=' || c == b'-') && only_space(t, run(t, line.content, line.end, c), line.end)
}

fn thematic_break(t: &[u8], line: &Line) -> bool {
    if line.indent > 3 || is_blank(line) {
        return false;
    }
    let c = t[line.content];
    if !matches!(c, b'*' | b'-' | b'_') {
        return false;
    }
    let mut count = 0;
    for &b in &t[line.content..line.end] {
        if b == c {
            count += 1;
        } else if b != b' ' && b != b'\t' {
            return false;
        }
    }
    count >= 3
}

fn atx_heading(t: &[u8], line: &Line) -> bool {
    if line.indent > 3 || at(t, line.content, line.end) != b'#' {
        return false;
    }
    let stop = run(t, line.content, line.end, b'#');
    stop - line.content <= 6 && (stop == line.end || matches!(t[stop], b' ' | b'\t'))
}

/// Opening fence: (character, length, info start).
fn fence(t: &[u8], line: &Line) -> Option<(u8, usize, usize)> {
    if line.indent > 3 {
        return None;
    }
    let c = at(t, line.content, line.end);
    if c != b'`' && c != b'~' {
        return None;
    }
    let stop = run(t, line.content, line.end, c);
    let length = stop - line.content;
    if length < 3 || (c == b'`' && t[stop..line.end].contains(&b'`')) {
        return None;
    }
    Some((c, length, stop))
}

/// List marker: position after the marker and its following space.
fn list_marker(t: &[u8], line: &Line) -> Option<usize> {
    let i = line.content;
    let c = at(t, i, line.end);
    let after = if matches!(c, b'-' | b'*' | b'+') {
        i + 1
    } else if c.is_ascii_digit() {
        let digits = (i..line.end).take_while(|&p| t[p].is_ascii_digit()).count();
        if digits > 9 || !matches!(at(t, i + digits, line.end), b'.' | b')') {
            return None;
        }
        i + digits + 1
    } else {
        return None;
    };
    (after == line.end || matches!(t[after], b' ' | b'\t')).then_some(after)
}

fn lex_markdown(
    cx: &mut Cx<'_>,
    t: &[u8],
    mut i: usize,
    end: usize,
    depth: u8,
) -> Result<(), Cancelled> {
    // YAML front matter.
    if depth == 0 {
        let first = md_line(t, i, end);
        if &t[first.start..first.end] == b"---" {
            let mut j = first.next;
            while j < end {
                let line = md_line(t, j, end);
                let text = &t[line.start..line.end];
                if text == b"---" || text == b"..." {
                    cx.push(first.start, line.end, COMMENT);
                    i = line.next;
                    break;
                }
                j = line.next;
            }
        }
    }
    let mut paragraph = false;
    while i < end {
        cx.tick(i)?;
        let line = md_line(t, i, end);
        if is_blank(&line) {
            paragraph = false;
            i = line.next;
            continue;
        }
        if let Some((c, length, info)) = fence(t, &line) {
            cx.push(line.content, line.end, CODE);
            let mut body_end = end;
            let mut after = end;
            let mut close_line = None;
            let mut j = line.next;
            while j < end {
                cx.tick(j)?;
                let candidate = md_line(t, j, end);
                if candidate.indent <= 3 {
                    let stop = run(t, candidate.content, candidate.end, c);
                    if stop - candidate.content >= length && only_space(t, stop, candidate.end) {
                        body_end = candidate.start;
                        after = candidate.next;
                        close_line = Some(candidate);
                        break;
                    }
                }
                j = candidate.next;
            }
            let mut name_start = info;
            while name_start < line.end && matches!(t[name_start], b' ' | b'\t') {
                name_start += 1;
            }
            let info_end = (name_start..line.end)
                .find(|&p| matches!(t[p], b' ' | b'\t' | b'{' | b','))
                .unwrap_or(line.end);
            let language = std::str::from_utf8(&t[name_start..info_end])
                .ok()
                .and_then(Language::from_name)
                .filter(|&language| language != Language::Markdown);
            let body = line.next.min(body_end);
            match language {
                Some(language) => lex(cx, t, body, body_end, language, depth + 1)?,
                None => cx.push(body, body_end, CODE),
            }
            if let Some(close) = close_line {
                cx.push(close.content, close.end, CODE);
            }
            paragraph = false;
            i = after;
            continue;
        }
        if atx_heading(t, &line) {
            cx.push(line.content, line.end, HEADING);
            paragraph = false;
            i = line.next;
            continue;
        }
        if line.indent <= 3 && t[line.content..line.end].starts_with(b"<!--") {
            let stop = find(t, line.content + 4, end, b"-->").map_or(end, |p| p + 3);
            cx.push(line.content, stop, COMMENT);
            let rest = md_line(t, stop, end);
            md_inline(cx, t, stop, rest.end);
            paragraph = false;
            i = rest.next;
            continue;
        }
        if paragraph && setext_underline(t, &line) {
            // Handled together with the paragraph line below; a lone
            // underline after an already coloured line is a heading too.
            cx.push(line.content, line.end, HEADING);
            paragraph = false;
            i = line.next;
            continue;
        }
        if thematic_break(t, &line) {
            cx.push(line.content, line.end, KEYWORD);
            paragraph = false;
            i = line.next;
            continue;
        }
        let mut content = line.content;
        let mut block_marker = false;
        if line.indent <= 3 {
            while at(t, content, line.end) == b'>' {
                let mut stop = content + 1;
                if at(t, stop, line.end) == b' ' {
                    stop += 1;
                }
                cx.push(content, stop, KEYWORD);
                content = stop;
                while content < line.end && t[content] == b' ' {
                    content += 1;
                }
                block_marker = true;
            }
            let rest = Line {
                start: line.start,
                end: line.end,
                next: line.next,
                indent: 0,
                content,
            };
            if let Some(after) = list_marker(t, &rest) {
                cx.push(content, after, KEYWORD);
                content = after;
                block_marker = true;
            } else if content < line.end && atx_heading(t, &rest) {
                cx.push(content, line.end, HEADING);
                paragraph = false;
                i = line.next;
                continue;
            }
        }
        if !block_marker && !paragraph && line.next < end {
            let next = md_line(t, line.next, end);
            if setext_underline(t, &next) && line.indent <= 3 {
                cx.push(line.content, line.end, HEADING);
                cx.push(next.content, next.end, HEADING);
                paragraph = false;
                i = next.next;
                continue;
            }
        }
        md_inline(cx, t, content, line.end);
        paragraph = !block_marker;
        i = line.next;
    }
    Ok(())
}

fn md_inline(cx: &mut Cx<'_>, t: &[u8], mut i: usize, end: usize) {
    while i < end {
        let c = t[i];
        match c {
            b'\\' => i += 2,
            b'`' => {
                let open_end = run(t, i, end, b'`');
                let length = open_end - i;
                let mut j = open_end;
                let mut found = None;
                while j < end {
                    if t[j] == b'`' {
                        let stop = run(t, j, end, b'`');
                        if stop - j == length {
                            found = Some(stop);
                            break;
                        }
                        j = stop;
                    } else {
                        j += 1;
                    }
                }
                match found {
                    Some(stop) => {
                        cx.push(i, stop, CODE);
                        i = stop;
                    }
                    None => i = open_end,
                }
            }
            b'*' | b'_' | b'~' => {
                let open_end = run(t, i, end, c);
                let length = open_end - i;
                let word_before = i > 0 && t[i - 1].is_ascii_alphanumeric();
                let opens = at(t, open_end, end) != 0
                    && !is_space(t[open_end])
                    && (c != b'_' || !word_before)
                    && (c != b'~' || length == 2)
                    && length <= 3;
                let close = if opens {
                    md_emphasis_close(t, open_end, end, c, length)
                } else {
                    None
                };
                match close {
                    Some(stop) => {
                        cx.push(i, stop, EMPHASIS);
                        i = stop;
                    }
                    None => i = open_end,
                }
            }
            b'!' if at(t, i + 1, end) == b'[' => i = md_link(cx, t, i, i + 1, end),
            b'[' => i = md_link(cx, t, i, i, end),
            b'<' => i = md_angle(cx, t, i, end),
            b'&' => match entity(t, i, end) {
                Some(stop) => {
                    cx.push(i, stop, NUMBER);
                    i = stop;
                }
                None => i += 1,
            },
            b'h' if (t[i..end].starts_with(b"https://") || t[i..end].starts_with(b"http://"))
                && (i == 0 || !t[i - 1].is_ascii_alphanumeric()) =>
            {
                let mut stop = i;
                while stop < end && !is_space(t[stop]) && t[stop] != b'<' {
                    stop += 1;
                }
                while stop > i
                    && matches!(t[stop - 1], b'.' | b',' | b')' | b';' | b':' | b'!' | b'?')
                {
                    stop -= 1;
                }
                cx.push(i, stop, LINK);
                i = stop;
            }
            _ => i += 1,
        }
    }
}

fn md_emphasis_close(t: &[u8], from: usize, end: usize, c: u8, length: usize) -> Option<usize> {
    let mut j = from;
    while j < end {
        match t[j] {
            b'\\' => j += 2,
            b'`' => {
                // Emphasis markers inside a code span do not close.
                let stop = run(t, j, end, b'`');
                let length = stop - j;
                let mut k = stop;
                while k < end {
                    if t[k] == b'`' {
                        let close = run(t, k, end, b'`');
                        if close - k == length {
                            break;
                        }
                        k = close;
                    } else {
                        k += 1;
                    }
                }
                j = if k < end { run(t, k, end, b'`') } else { stop };
            }
            x if x == c => {
                let stop = run(t, j, end, c);
                let closes = stop - j >= length
                    && !is_space(t[j - 1])
                    && (c != b'_' || at(t, stop, end) == 0 || !t[stop].is_ascii_alphanumeric());
                if closes {
                    return Some(j + length);
                }
                j = stop;
            }
            _ => j += 1,
        }
    }
    None
}

/// `[text](url)`, `[text][ref]`, `[ref]: url` or `![alt](src)`; `start` is
/// the first marker and `bracket` the `[`.
fn md_link(cx: &mut Cx<'_>, t: &[u8], start: usize, bracket: usize, end: usize) -> usize {
    let mut j = bracket + 1;
    let mut nested = 0usize;
    while j < end {
        match t[j] {
            b'\\' => j += 1,
            b'[' => nested += 1,
            b']' if nested == 0 => break,
            b']' => nested -= 1,
            _ => {}
        }
        j += 1;
    }
    if j >= end {
        return bracket + 1;
    }
    let label_end = j + 1;
    match at(t, label_end, end) {
        b'(' => {
            let mut k = label_end + 1;
            let mut parens = 0usize;
            while k < end {
                match t[k] {
                    b'\\' => k += 1,
                    b'(' => parens += 1,
                    b')' if parens == 0 => break,
                    b')' => parens -= 1,
                    _ => {}
                }
                k += 1;
            }
            if k >= end {
                return bracket + 1;
            }
            cx.push(start, label_end, LINK);
            cx.push(label_end, k + 1, STRING);
            k + 1
        }
        b'[' => match t[label_end..end].iter().position(|&b| b == b']') {
            Some(offset) => {
                let stop = label_end + offset + 1;
                cx.push(start, stop, LINK);
                stop
            }
            None => bracket + 1,
        },
        b':' if start == bracket => {
            cx.push(start, label_end, LINK);
            let mut k = label_end + 1;
            while k < end && t[k] == b' ' {
                k += 1;
            }
            cx.push(k, end, STRING);
            end
        }
        _ => bracket + 1,
    }
}

/// Autolink `<https://…>` or inline HTML such as `<br/>` and `<!-- … -->`.
fn md_angle(cx: &mut Cx<'_>, t: &[u8], i: usize, end: usize) -> usize {
    if t[i..end].starts_with(b"<!--") {
        let stop = find(t, i + 4, end, b"-->").map_or(end, |p| p + 3);
        cx.push(i, stop, COMMENT);
        return stop;
    }
    let close = match t[i..end].iter().position(|&b| b == b'>') {
        Some(offset) => i + offset,
        None => return i + 1,
    };
    let inner = &t[i + 1..close];
    if inner.is_empty() || inner.contains(&b'<') {
        return i + 1;
    }
    if (inner.contains(&b':') || inner.contains(&b'@')) && !inner.contains(&b' ') {
        cx.push(i, close + 1, LINK);
        return close + 1;
    }
    let first = if inner[0] == b'/' {
        inner.get(1).copied().unwrap_or(0)
    } else {
        inner[0]
    };
    if first.is_ascii_alphabetic() {
        cx.push(i, close + 1, TAG);
        return close + 1;
    }
    i + 1
}

#[cfg(test)]
mod tests {
    use super::*;

    fn spans(text: &str, language: Language) -> Vec<(String, u8)> {
        let result = highlight(text.as_bytes(), language, &|_| false).unwrap();
        result
            .starts
            .iter()
            .zip(&result.ends)
            .zip(&result.kinds)
            .map(|((&s, &e), &k)| (text[s as usize..e as usize].to_string(), k))
            .collect()
    }

    fn has(text: &str, language: Language, token: &str, kind: u8) -> bool {
        spans(text, language)
            .iter()
            .any(|(t, k)| t == token && *k == kind)
    }

    fn assert_sorted(text: &[u8], language: Language) {
        let result = highlight(text, language, &|_| false).unwrap();
        let mut previous = 0;
        for i in 0..result.len() {
            assert!(result.starts[i] >= previous, "unsorted at {i}");
            assert!(result.starts[i] < result.ends[i], "empty at {i}");
            assert!(result.ends[i] as usize <= text.len());
            previous = result.ends[i];
        }
    }

    #[test]
    fn javascript_tokens() {
        let text = "const x = 0x1F + 1e-3; // note\nfoo(\"a\\\"b\", 'c'); /* block\ncomment */ obj.return;";
        let result = spans(text, Language::JavaScript);
        assert!(result.contains(&("const".into(), KEYWORD)));
        assert!(result.contains(&("0x1F".into(), NUMBER)));
        assert!(result.contains(&("1e-3".into(), NUMBER)));
        assert!(result.contains(&("// note".into(), COMMENT)));
        assert!(result.contains(&("foo".into(), FUNCTION)));
        assert!(result.contains(&("\"a\\\"b\"".into(), STRING)));
        assert!(result.contains(&("/* block\ncomment */".into(), COMMENT)));
        // A property named like a keyword is not a keyword.
        assert!(!result.iter().any(|(t, _)| t == "return"));
    }

    #[test]
    fn javascript_regex_and_division() {
        assert!(has(
            "x = /a[/]b/gi.test(s)",
            Language::JavaScript,
            "/a[/]b/gi",
            STRING
        ));
        assert!(has("return /x/;", Language::JavaScript, "/x/", STRING));
        let division = spans("a = b / c / d;", Language::JavaScript);
        assert!(division.iter().all(|(_, k)| *k != STRING));
        // An unterminated regex candidate does not swallow the next line.
        assert!(has(
            "x = (1) /\n'next'",
            Language::JavaScript,
            "'next'",
            STRING
        ));
    }

    #[test]
    fn javascript_template_literals_nest() {
        let text = "`a ${b + `c ${d}`} e` + f(1)";
        let result = spans(text, Language::JavaScript);
        assert!(result.contains(&("`a ${".into(), STRING)));
        assert!(result.contains(&("`c ${".into(), STRING)));
        // Adjacent closing pieces of the inner and outer template merge.
        assert!(result.contains(&("}`} e`".into(), STRING)));
        assert!(result.contains(&("f".into(), FUNCTION)));
        assert!(result.contains(&("1".into(), NUMBER)));
        // Object braces inside an expression do not end it.
        let objects = spans("`${ {a: 1}.a }x`", Language::JavaScript);
        assert!(objects.contains(&("}x`".into(), STRING)));
    }

    #[test]
    fn typescript_adds_keywords() {
        assert!(has(
            "interface A {}",
            Language::TypeScript,
            "interface",
            KEYWORD
        ));
        assert!(!has(
            "interface A {}",
            Language::JavaScript,
            "interface",
            KEYWORD
        ));
    }

    #[test]
    fn json_keys_and_values() {
        let text = "{\"name\": \"x\", \"n\": -1.5e3, \"ok\": true, \"none\": null}";
        let result = spans(text, Language::Json);
        assert!(result.contains(&("\"name\"".into(), ATTRIBUTE)));
        assert!(result.contains(&("\"x\"".into(), STRING)));
        assert!(result.contains(&("-1.5e3".into(), NUMBER)));
        assert!(result.contains(&("true".into(), KEYWORD)));
        assert!(result.contains(&("null".into(), KEYWORD)));
    }

    #[test]
    fn html_tags_attributes_and_embedded_code() {
        let text =
            "<!DOCTYPE html>\n<!-- c\n -->\n<div class=\"a\" hidden data-x=1>&amp; t</div>\n\
                    <script>if (a < b) f('</div>');</script><style>p { color: #fff; }</style>";
        let result = spans(text, Language::Html);
        assert!(result.contains(&("<!DOCTYPE html>".into(), KEYWORD)));
        assert!(result.contains(&("<!-- c\n -->".into(), COMMENT)));
        assert!(result.contains(&("<div".into(), TAG)));
        assert!(result.contains(&("class".into(), ATTRIBUTE)));
        assert!(result.contains(&("\"a\"".into(), STRING)));
        assert!(result.contains(&("hidden".into(), ATTRIBUTE)));
        assert!(result.contains(&("1".into(), STRING)));
        assert!(result.contains(&("&amp;".into(), NUMBER)));
        assert!(result.contains(&("</div>".into(), TAG)));
        assert!(result.contains(&("if".into(), KEYWORD)));
        assert!(result.contains(&("'</div>'".into(), STRING)));
        assert!(result.contains(&("color".into(), ATTRIBUTE)));
        assert!(result.contains(&("#fff".into(), NUMBER)));
        assert!(result.contains(&("</style>".into(), TAG)));
    }

    #[test]
    fn css_selectors_properties_and_values() {
        let text = "@media (max-width: 600px) {\n  a.b:hover, #id > p::before { margin: -1.5em 0 !important; \
                    background: url(x.png) rgb(1, 2, 3); }\n}\n/* end */";
        let result = spans(text, Language::Css);
        assert!(result.contains(&("@media".into(), KEYWORD)));
        assert!(result.contains(&("600px".into(), NUMBER)));
        assert!(result.contains(&("a".into(), TAG)));
        assert!(result.contains(&(".b".into(), ATTRIBUTE)));
        assert!(result.contains(&(":hover".into(), KEYWORD)));
        assert!(result.contains(&("#id".into(), ATTRIBUTE)));
        assert!(result.contains(&("::before".into(), KEYWORD)));
        assert!(result.contains(&("margin".into(), ATTRIBUTE)));
        assert!(result.contains(&("-1.5em".into(), NUMBER)));
        assert!(result.contains(&("!important".into(), KEYWORD)));
        assert!(result.contains(&("x.png".into(), STRING)));
        assert!(result.contains(&("rgb".into(), FUNCTION)));
        assert!(result.contains(&("/* end */".into(), COMMENT)));
    }

    #[test]
    fn markdown_blocks() {
        let text = "---\ntitle: x\n---\n# Title\n\nSetext\n======\n\n- item `code` and **bold**\n\
                    > quote\n\n```js\nconst a = 1;\n```\n\n```\nplain *not emphasis*\n```\n***\n";
        let result = spans(text, Language::Markdown);
        assert!(result.contains(&("---\ntitle: x\n---".into(), COMMENT)));
        assert!(result.contains(&("# Title".into(), HEADING)));
        assert!(result.contains(&("Setext".into(), HEADING)));
        assert!(result.contains(&("======".into(), HEADING)));
        assert!(result.contains(&("-".into(), KEYWORD)));
        assert!(result.contains(&("`code`".into(), CODE)));
        assert!(result.contains(&("**bold**".into(), EMPHASIS)));
        assert!(result.contains(&("> ".into(), KEYWORD)));
        assert!(result.contains(&("const".into(), KEYWORD)));
        // The body and the closing fence are adjacent and merge into one span.
        assert!(result.contains(&("plain *not emphasis*\n```".into(), CODE)));
        assert!(result.contains(&("***".into(), KEYWORD)));
    }

    #[test]
    fn markdown_inline() {
        let text =
            "See [docs](https://x.y/a_(b)) or ![img](i.png), <https://a.b>, snake_case_name, \
                    _em_ ~~gone~~ &copy; <br/> https://plain.link/x.";
        let result = spans(text, Language::Markdown);
        assert!(result.contains(&("[docs]".into(), LINK)));
        assert!(result.contains(&("(https://x.y/a_(b))".into(), STRING)));
        assert!(result.contains(&("![img]".into(), LINK)));
        assert!(result.contains(&("<https://a.b>".into(), LINK)));
        assert!(result.contains(&("_em_".into(), EMPHASIS)));
        assert!(result.contains(&("~~gone~~".into(), EMPHASIS)));
        assert!(result.contains(&("&copy;".into(), NUMBER)));
        assert!(result.contains(&("<br/>".into(), TAG)));
        assert!(result.contains(&("https://plain.link/x".into(), LINK)));
        assert!(!result.iter().any(|(t, _)| t.contains("case")));
    }

    #[test]
    fn markdown_setext_rules() {
        // `---` after a paragraph is a heading underline, after a blank a break.
        let result = spans("Text\n---\n\n---\n", Language::Markdown);
        assert_eq!(
            result,
            vec![
                ("Text".into(), HEADING),
                ("---".into(), HEADING),
                ("---".into(), KEYWORD)
            ]
        );
    }

    #[test]
    fn bom_crlf_and_spans_are_ordered() {
        let text = "\u{feff}import x from 'y';\r\nlet s = `가${1}`;\r\n";
        let result = spans(text, Language::JavaScript);
        assert_eq!(result[0], ("import".into(), KEYWORD));
        assert!(result.contains(&("`가${".into(), STRING)));
        for language in [
            Language::JavaScript,
            Language::TypeScript,
            Language::Json,
            Language::Html,
            Language::Css,
            Language::Markdown,
        ] {
            assert_sorted(text.as_bytes(), language);
        }
    }

    #[test]
    fn unterminated_constructs_end_at_input_end() {
        for (text, language) in [
            ("/* open", Language::JavaScript),
            ("`open ${a", Language::JavaScript),
            ("'open\nnext", Language::JavaScript),
            ("<div class=\"open", Language::Html),
            ("<!-- open", Language::Html),
            ("<script>let a = 1", Language::Html),
            ("a { color: red", Language::Css),
            ("```js\nlet a", Language::Markdown),
            ("[open](x", Language::Markdown),
            ("\\", Language::Markdown),
            ("&", Language::Html),
        ] {
            assert_sorted(text.as_bytes(), language);
        }
    }

    #[test]
    fn arbitrary_bytes_never_panic_and_stay_sorted() {
        // Deterministic pseudo-random inputs biased to syntax characters.
        let alphabet = b"<>/*-_`'\"\\{}()[]$#.:;!&=@ \n\r\tax1e~|";
        let mut state = 0x2545F4914F6CDD1Du64;
        for length in [0, 1, 2, 3, 7, 64, 513] {
            for _ in 0..200 {
                let text: Vec<u8> = (0..length)
                    .map(|_| {
                        state ^= state << 13;
                        state ^= state >> 7;
                        state ^= state << 17;
                        alphabet[(state % alphabet.len() as u64) as usize]
                    })
                    .collect();
                for language in [
                    Language::JavaScript,
                    Language::Json,
                    Language::Html,
                    Language::Css,
                    Language::Markdown,
                ] {
                    assert_sorted(&text, language);
                }
            }
        }
    }

    #[test]
    fn cancellation_stops_the_pass() {
        let text = b"a ".repeat(2 * CHECK_INTERVAL);
        let calls = std::cell::Cell::new(0);
        let result = highlight(&text, Language::JavaScript, &|position| {
            calls.set(calls.get() + 1);
            position >= CHECK_INTERVAL
        });
        assert_eq!(result, Err(Cancelled));
        assert!(calls.get() >= 2);
    }

    #[test]
    fn language_names() {
        assert_eq!(Language::from_name("JS"), Some(Language::JavaScript));
        assert_eq!(Language::from_name("tsx"), Some(Language::TypeScript));
        assert_eq!(Language::from_name("svg"), Some(Language::Html));
        assert_eq!(Language::from_name("python"), None);
    }
}
