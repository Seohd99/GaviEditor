import pytest
from gavi_desktop.edit_controller import EditController
from gavi_desktop.editing import EditingSession, Selection
from gavi_desktop.model import MAX_READ


class Document:
    revision = 0
    modified = False

    def __init__(self, data):
        self.data = data
        self.reads = []

    @property
    def size(self):
        return len(self.data)

    def read(self, offset, length):
        self.reads.append(length)
        return self.data[offset:offset + length]


@pytest.fixture
def controller():
    instance = EditController(lambda _: None)
    yield instance
    instance.close()
    instance.wait()


def setup_page(controller, data, position=0, rows=30):
    document = Document(data)
    controller._session = EditingSession(document)
    controller._session.move(position)
    controller._rows = rows
    controller._publish()
    document.reads.clear()
    return document


def test_vertical_moves_over_long_fragments_without_scanning_file(controller):
    document = setup_page(controller, b"x" * 2_000_000)
    controller._vertical_display(1)
    assert controller._session.selection == Selection(4096, 4096)
    controller._vertical_display(1, True)
    assert controller._session.selection == Selection(4096, 8192)
    controller._vertical_display(-1, True)
    assert controller._session.selection == Selection(4096, 4096)
    assert sum(document.reads) < 100_000
    assert max(document.reads) <= MAX_READ


def test_vertical_preserves_column_and_unicode_selection(controller):
    data = "가😀abcd\r\nx\n1234567".encode()
    setup_page(controller, data, len("가😀a".encode()))
    controller._vertical_display(1, True)
    assert controller._session.selection == Selection(len("가😀a".encode()), data.index(b"x") + 1)
    controller._vertical_display(1, True)
    assert controller._session.selection == Selection(len("가😀a".encode()), data.index(b"123") + 3)
    controller._vertical_display(-1)
    controller._vertical_display(-1)
    assert controller._session.selection == Selection(len("가😀a".encode()), len("가😀a".encode()))


def test_vertical_does_not_stick_at_continuation_boundary(controller):
    data = b"a" * 4096 + b"\n" + "가".encode() * 9000 + b"\n" + b"z" * 4100
    setup_page(controller, data, 4096)
    controller._vertical_display(1, True)
    assert controller._session.selection == Selection(4096, 4097 + 4095 * 3)
    controller._vertical_display(-1, True)
    assert controller._session.selection == Selection(4096, 4096)
    controller._vertical_display(1)
    controller._vertical_display(1)
    assert controller._session.selection.caret == 4097 + (4096 + 4095) * 3
    controller._vertical_display(-1)
    controller._vertical_display(-1)
    assert controller._session.selection.caret == 4096


def test_vertical_offscreen_and_cancelled_movement_is_bounded(controller):
    document = setup_page(controller, b"a" * 2_000_000, 1_000_000, rows=1)
    controller._top = 0
    controller._publish(False)
    document.reads.clear()
    before = controller._session.selection
    with pytest.raises(InterruptedError):
        controller._vertical_display(-1, cancelled=lambda: True)
    assert controller._session.selection == before
    checks = iter((False, True))
    with pytest.raises(InterruptedError):
        controller._vertical_display(1, cancelled=lambda: next(checks))
    assert controller._session.selection == before
    document.reads.clear()
    controller._vertical_display(-1)
    assert controller._session.selection.caret < before.caret
    assert sum(document.reads) < 400_000
    assert max(document.reads) <= MAX_READ
