import codecs
import errno
import io

import pytest
from gavi_desktop.encoding import (
    CHUNK_LIMIT,
    SAMPLE_LIMIT,
    convert_replace,
    detect_encoding,
    export_encoded_copy,
    transcode_to_staging,
)


class Reader:
    def __init__(self, data):
        self.data = data
        self.revision = 0
        self.requests = []
        self.unchanged = True

    @property
    def size(self):
        return len(self.data)

    def read(self, offset, length):
        self.requests.append(length)
        return self.data[offset:offset + length]

    def check_unchanged(self):
        return self.unchanged


def test_bom_precedence_and_ascii_ambiguity():
    for name, bom in (("utf-8", codecs.BOM_UTF8), ("utf-16-le", codecs.BOM_UTF16_LE),
                      ("utf-16-be", codecs.BOM_UTF16_BE)):
        guess = detect_encoding(Reader(bom + "abc".encode(name)))
        assert (guess.encoding, guess.confidence, guess.bom) == (name, "bom", True)
    assert detect_encoding(Reader(codecs.BOM_UTF32_LE + b"a\x00\x00\x00")).confidence == "unsupported-bom"
    guess = detect_encoding(Reader(b"plain ascii"))
    assert guess.encoding == "ascii"
    assert guess.confidence == "ambiguous"
    assert {"utf-8", "cp949", "euc-kr"}.issubset(guess.candidates)


def test_korean_candidates_are_not_confused_with_certainty():
    common = detect_encoding(Reader("한글".encode("euc-kr")))
    assert {"euc-kr", "cp949"}.issubset(common.candidates)
    assert common.confidence == "ambiguous"
    extension = detect_encoding(Reader(b"\x81\x41"))
    assert extension.encoding == "cp949"
    assert "euc-kr" not in extension.candidates
    assert extension.confidence == "heuristic"
    assert detect_encoding(Reader(b"\xff")).encoding is None
    ambiguous = detect_encoding(Reader(b"\xc2\x81"))
    assert {"utf-8", "cp949"}.issubset(ambiguous.candidates)


def test_sample_limit_and_partial_utf8_sequence():
    reader = Reader(b"a" * (SAMPLE_LIMIT - 1) + "가".encode() + b"tail")
    guess = detect_encoding(reader)
    assert not guess.complete_sample
    assert "utf-8" in guess.candidates
    assert max(reader.requests) <= SAMPLE_LIMIT


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 7, 64])
def test_conversion_handles_codepoints_and_crlf_across_chunks(chunk_size):
    text = "한글😀\r\nsecond\rthird\n마지막"
    reader = Reader(codecs.BOM_UTF16_LE + text.encode("utf-16-le"))
    output = io.BytesIO()
    transcode_to_staging(reader, output, "utf-16-le", "utf-8", source_bom=True,
                         target_bom=True, newline="lf", chunk_size=chunk_size)
    assert output.getvalue() == codecs.BOM_UTF8 + "한글😀\nsecond\nthird\n마지막".encode()
    assert max(reader.requests) <= max(chunk_size, len(codecs.BOM_UTF16_LE))


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be", "cp949", "euc-kr", "ascii"])
def test_strict_roundtrip_and_preserved_newlines(encoding):
    text = "first\r\nsecond\rthird\n" if encoding == "ascii" else "가\r\n나\r다\n"
    original = text.encode(encoding)
    reader = Reader(original)
    output = io.BytesIO()
    transcode_to_staging(reader, output, encoding, encoding, chunk_size=2)
    assert output.getvalue() == original


def test_errors_cancel_and_external_revision_never_change_source():
    reader = Reader("abc😀".encode())
    original = reader.data
    with pytest.raises(UnicodeEncodeError):
        transcode_to_staging(reader, io.BytesIO(), "utf-8", "cp949", chunk_size=2)
    assert reader.data == original
    with pytest.raises(InterruptedError):
        transcode_to_staging(reader, io.BytesIO(), "utf-8", "utf-8", cancelled=lambda: True)
    output = io.BytesIO()

    def mutate(done, _total):
        if done:
            reader.revision += 1

    with pytest.raises(OSError, match="revision"):
        transcode_to_staging(reader, output, "utf-8", "utf-8", chunk_size=2, progress=mutate)
    assert reader.data == original


def test_convert_replace_commits_exact_encoding_and_line_endings(tmp_path):
    core = pytest.importorskip("gavi_core")
    path = tmp_path / "source.txt"
    path.write_bytes(b"old content")
    reader = Reader("한글\r\n둘\r셋\n".encode())
    convert_replace(reader, path, "utf-16-le", core.OverwriteTarget(path),
                    target_bom=True, newline="lf", expected_revision=reader.revision)
    assert path.read_bytes() == codecs.BOM_UTF16_LE + "한글\n둘\n셋\n".encode("utf-16-le")
    assert max(reader.requests) <= CHUNK_LIMIT
    assert not list(tmp_path.glob(".gavi-convert-*"))


@pytest.mark.parametrize("failure", ["encoding", "cancel", "target", "revision"])
def test_convert_replace_failure_preserves_destination(tmp_path, failure):
    core = pytest.importorskip("gavi_core")
    path = tmp_path / "source.txt"
    path.write_bytes(b"old content")
    reader = Reader("한글😀".encode())
    target = core.OverwriteTarget(path)
    changed = False

    def progress(done, _total):
        nonlocal changed
        if not done or changed:
            return
        changed = True
        if failure == "target":
            path.write_bytes(b"external")
        elif failure == "revision":
            reader.revision += 1

    with pytest.raises((UnicodeError, InterruptedError, OSError)):
        convert_replace(reader, path, "cp949" if failure == "encoding" else "utf-8", target,
                        cancelled=lambda: failure == "cancel", progress=progress,
                        expected_revision=reader.revision)
    assert path.read_bytes() == (b"external" if failure == "target" else b"old content")
    assert not list(tmp_path.glob(".gavi-convert-*"))


@pytest.mark.parametrize("failure", ["write", "sync"])
def test_convert_replace_disk_full_never_commits(tmp_path, monkeypatch, failure):
    from gavi_desktop import encoding

    core = pytest.importorskip("gavi_core")
    path = tmp_path / "source.txt"
    original = b"original"
    path.write_bytes(original)
    reader = Reader(original)
    token = core.OverwriteTarget(path)

    def fail_write(_reader, output, *_args, **_kwargs):
        output.write(b"partial")
        raise OSError(errno.ENOSPC, "simulated disk full")

    def fail_sync(_fd):
        raise OSError(errno.ENOSPC, "simulated disk full")

    with monkeypatch.context() as patch:
        if failure == "write":
            patch.setattr(encoding, "transcode_to_staging", fail_write)
        else:
            patch.setattr(encoding.os, "fsync", fail_sync)
        with pytest.raises(OSError) as error:
            convert_replace(reader, path, "utf-16-le", token)
    assert error.value.errno == errno.ENOSPC
    assert path.read_bytes() == original
    assert not list(tmp_path.glob(".gavi-convert-*"))


def test_wrong_bom_partial_writes_and_limits():
    with pytest.raises(ValueError, match="BOM"):
        transcode_to_staging(Reader(b"abc"), io.BytesIO(), "utf-8", "utf-8", source_bom=True)

    class PartialWriter(io.BytesIO):
        def write(self, value):
            return super().write(value[:2])

    output = PartialWriter()
    transcode_to_staging(Reader(b"abc\n"), output, "utf-8", "utf-16-be", target_bom=True)
    assert output.getvalue() == codecs.BOM_UTF16_BE + "abc\n".encode("utf-16-be")
    with pytest.raises(ValueError):
        transcode_to_staging(Reader(b"a"), io.BytesIO(), "utf-8", "utf-8", chunk_size=CHUNK_LIMIT + 1)


def test_export_creates_encoded_copy_and_refuses_existing(tmp_path):
    reader = Reader("한글\r\n끝".encode())
    path = tmp_path / "copy.txt"
    export_encoded_copy(reader, path, "utf-16-be", target_bom=True, newline="lf")
    assert path.read_bytes() == codecs.BOM_UTF16_BE + "한글\n끝".encode("utf-16-be")
    with pytest.raises(FileExistsError):
        export_encoded_copy(reader, path, "utf-8")
    assert path.read_bytes() == codecs.BOM_UTF16_BE + "한글\n끝".encode("utf-16-be")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["copy.txt"]


def test_export_cleanup_failure_reports_success_and_remaining_path(tmp_path, monkeypatch):
    import os

    original_unlink = os.unlink

    def fail_staging_cleanup(path, *args, **kwargs):
        if str(path).split(os.sep)[-1].startswith(".gavi-export-"):
            raise PermissionError("simulated cleanup failure")
        return original_unlink(path, *args, **kwargs)

    target = tmp_path / "copy.txt"
    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", fail_staging_cleanup)
        warning = export_encoded_copy(Reader("한글".encode()), target, "utf-16-le", target_bom=True)
    assert "simulated cleanup failure" in warning
    assert target.read_bytes() == codecs.BOM_UTF16_LE + "한글".encode("utf-16-le")
    assert len(list(tmp_path.glob(".gavi-export-*"))) == 1


def test_failed_export_discards_partial_file(tmp_path):
    reader = Reader("good😀".encode())
    path = tmp_path / "copy.txt"
    with pytest.raises(UnicodeEncodeError):
        export_encoded_copy(reader, path, "cp949")
    assert not path.exists()
    assert not list(tmp_path.iterdir())
    with pytest.raises(InterruptedError):
        export_encoded_copy(reader, path, "utf-8", cancelled=lambda: True)
    assert not list(tmp_path.iterdir())


def test_export_detects_new_destination_during_write(tmp_path):
    path = tmp_path / "copy.txt"
    reader = Reader(b"a" * (CHUNK_LIMIT + 10))

    def create_competing_file(done, _total):
        if done and not path.exists():
            path.write_bytes(b"other process")

    with pytest.raises(FileExistsError):
        export_encoded_copy(reader, path, "utf-8", progress=create_competing_file)
    assert path.read_bytes() == b"other process"
    assert max(reader.requests) <= CHUNK_LIMIT
    assert sorted(p.name for p in tmp_path.iterdir()) == ["copy.txt"]


def test_export_rejects_stale_revision_before_creating_output(tmp_path):
    reader = Reader(b"data")
    reader.revision = 2
    with pytest.raises(OSError, match="revision"):
        export_encoded_copy(reader, tmp_path / "copy.txt", "utf-8", expected_revision=1)
    assert not list(tmp_path.iterdir())

@pytest.mark.parametrize(
    ("encoding", "data"),
    [("utf-8", b"ok\xe2\x82"), ("utf-16-le", b"o\x00\x00\xd8"),
     ("utf-16-be", b"\x00o\xd8\x00")],
)
def test_incomplete_multibyte_input_fails_at_final_decode(encoding, data):
    with pytest.raises(UnicodeDecodeError):
        transcode_to_staging(Reader(data), io.BytesIO(), encoding, "utf-8", chunk_size=1)


@pytest.mark.parametrize("newline, expected", [("lf", b"\n"), ("crlf", b"\r\n"), ("cr", b"\r")])
@pytest.mark.parametrize("data", [b"a\r\nb\r", b"a\rb\r"])
def test_cr_at_chunk_boundary_and_end_of_file(newline, expected, data):
    output = io.BytesIO()
    transcode_to_staging(Reader(data), output, "utf-8", "utf-8", newline=newline, chunk_size=2)
    assert output.getvalue() == b"a" + expected + b"b" + expected


class ShortReader(Reader):
    def read(self, offset, length):
        return super().read(offset, max(0, length - 1))


def test_detection_and_conversion_reject_short_reads():
    with pytest.raises(OSError, match="truncated"):
        detect_encoding(ShortReader(b"data"))
    with pytest.raises(OSError, match="truncated"):
        transcode_to_staging(ShortReader(b"data"), io.BytesIO(), "utf-8", "utf-8", chunk_size=2)


@pytest.mark.parametrize("result", [None, 0, -1, 100])
def test_conversion_rejects_writer_without_valid_progress(result):
    class StalledWriter:
        def write(self, _data):
            return result

    with pytest.raises(OSError, match="write did not complete"):
        transcode_to_staging(Reader(b"data"), StalledWriter(), "utf-8", "utf-8")


@pytest.mark.parametrize(
    ("failure", "error", "message"),
    [
        ("decode", UnicodeDecodeError, None),
        ("short_read", OSError, "document read truncated"),
        ("write", OSError, "staging write did not complete"),
    ],
)
def test_failed_export_preserves_source_and_existing_destination(
    tmp_path, monkeypatch, failure, error, message
):
    from gavi_desktop import encoding

    source = tmp_path / "source.txt"
    destination = tmp_path / "destination.txt"
    original = b"valid\xe2\x82" if failure == "decode" else b"valid data"
    source.write_bytes(original)
    destination.write_bytes(b"existing destination")
    class FileReader:
        revision = 0

        def __init__(self, path):
            self.path = path
            self.read_count = 0

        @property
        def size(self):
            return self.path.stat().st_size

        def read(self, offset, length):
            self.read_count += 1
            with self.path.open("rb") as file:
                file.seek(offset)
                return file.read(length - 1 if failure == "short_read" else length)

        def check_unchanged(self):
            return True

    reader = FileReader(source)

    if failure == "write":
        def fail_write(writer, data):
            if data:
                writer.write(data[:1])
                raise OSError("staging write did not complete")

        monkeypatch.setattr(encoding, "_write_all", fail_write)

    with pytest.raises(error, match=message):
        export_encoded_copy(reader, destination, "utf-8")
    assert reader.read_count > 0
    assert source.read_bytes() == original
    assert destination.read_bytes() == b"existing destination"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["destination.txt", "source.txt"]


def test_detection_rejects_incomplete_sequence_in_complete_sample():
    guess = detect_encoding(Reader(b"ascii\xe2\x82"))
    assert guess.complete_sample
    assert "utf-8" not in guess.candidates
