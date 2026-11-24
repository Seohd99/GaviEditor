"""Horizontal mouse-wheel scrolling shared by the text, CSV and preview views."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication


def horizontal_wheel_delta(event):
    """Return ``(angle, pixels)`` of a horizontal wheel event, or ``None``.

    Shift turns the vertical wheel into horizontal scrolling, as in common
    Windows editors. Tilt wheels and touchpads already report x deltas and
    are used as they are (macOS also moves Shift+wheel to the x axis itself).
    Positive values scroll toward the line start, like ``angleDelta().y()``
    scrolls toward the document start.
    """
    angle, pixels = event.angleDelta(), event.pixelDelta()
    if abs(angle.x()) > abs(angle.y()) or abs(pixels.x()) > abs(pixels.y()):
        delta = angle.x(), pixels.x()
    elif event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
        delta = angle.y(), pixels.y()
    else:
        return None
    return delta if any(delta) else None


class HorizontalWheel:
    """Move a horizontal scroll bar by wheel input, keeping fractional steps."""

    def __init__(self):
        self.remainder = 0.0

    def reset(self):
        self.remainder = 0.0

    def handle(self, event, bar, line_step, pixel_unit=1):
        """Scroll ``bar`` and accept ``event``; ``False`` for vertical input.

        One 120-unit notch moves ``wheelScrollLines() * line_step`` bar units,
        and a pixel delta moves one unit per ``pixel_unit`` pixels.
        """
        delta = horizontal_wheel_delta(event)
        if delta is None:
            return False
        angle, pixels = delta
        if pixels:
            self.remainder -= pixels / max(1, pixel_unit)
        else:
            self.remainder -= angle * max(1, QApplication.wheelScrollLines()) * max(1, line_step) / 120
        step = int(self.remainder)
        self.remainder -= step
        if step:
            bar.setValue(bar.value() + step)
        event.accept()
        return True
