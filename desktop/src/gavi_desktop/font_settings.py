"""Per-user display preferences (font, line numbers) shared by every view.

The preferences change only how text is drawn. They never touch document
bytes, encodings or CSV data.
"""

import math
import os
import time
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QObject, QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QFontDatabase

from .i18n import DEFAULT_LANGUAGE, LANGUAGES

MIN_POINT_SIZE = 6
MAX_POINT_SIZE = 72
FALLBACK_POINT_SIZE = 10
SETTINGS_ORGANIZATION = "GaviEditor"
SETTINGS_APPLICATION = "GaviEditor"
CONFIG_DIR_ENV = "GAVI_EDITOR_CONFIG_DIR"
SAVE_DELAY_MS = 500
_GROUP = "font"
_VIEW_GROUP = "view"
_MAX_FAMILY_LENGTH = 256
_WEIGHTS = tuple(QFont.Weight(value) for value in range(100, 1000, 100))


def clamp_point_size(size):
    return max(MIN_POINT_SIZE, min(MAX_POINT_SIZE, int(size)))


def default_font():
    """Return the font Gavi Editor used before the preference existed."""
    font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
    size = font.pointSizeF()
    font.setPointSize(clamp_point_size(round(size)) if size > 0 else FALLBACK_POINT_SIZE)
    return font


def _nearest_weight(value):
    return min(_WEIGHTS, key=lambda weight: abs(int(weight) - value))


def _parse_family(value):
    if not isinstance(value, str):
        return None
    family = value.strip()
    if not family or len(family) > _MAX_FAMILY_LENGTH or not family.isprintable():
        return None
    installed = QFontDatabase.families()
    # Some platforms (offscreen) expose no font list; Qt substitutes then.
    if installed and family not in installed:
        return None
    return family


def _parse_size(value):
    if isinstance(value, bool):
        return None
    try:
        size = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(size) or not MIN_POINT_SIZE <= size <= MAX_POINT_SIZE:
        return None
    return clamp_point_size(round(size))


def _parse_weight(value):
    if isinstance(value, bool):
        return None
    try:
        weight = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    if not 1 <= weight <= 1000:
        return None
    return _nearest_weight(weight)


def _parse_bool(value):
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower() if isinstance(value, (str, int)) else None
    if text in ("true", "1"):
        return True
    if text in ("false", "0"):
        return False
    return None


class WheelZoom:
    """Convert Ctrl+wheel deltas into at most one bounded size step per input.

    High-resolution wheels report fractions of a 120-unit notch, so partial
    deltas accumulate. Free-spinning wheels can report many notches quickly;
    a step is applied at most every ``MIN_STEP_INTERVAL`` seconds and extra
    notches beyond one pending step are discarded instead of queued.
    """

    UNITS_PER_STEP = 120
    MIN_STEP_INTERVAL = 0.04
    IDLE_RESET = 0.5

    def __init__(self):
        self.reset()

    def reset(self):
        self._units = 0
        self._last_input = None
        self._last_step = None

    def feed(self, angle_delta, pixel_delta, now):
        # angleDelta is in 1/8 degree units (120 per notch). Pixel deltas are
        # only used when a device reports no angle, with the same scale.
        delta = int(angle_delta) or int(pixel_delta)
        if not delta:
            return 0
        idle = self._last_input is None or now - self._last_input > self.IDLE_RESET
        reversed_direction = self._units and (delta > 0) != (self._units > 0)
        if idle or reversed_direction:
            self._units = 0
        self._last_input = now
        limit = self.UNITS_PER_STEP
        self._units = max(-limit, min(limit, self._units + delta))
        if abs(self._units) < limit:
            return 0
        if self._last_step is not None and now - self._last_step < self.MIN_STEP_INTERVAL:
            return 0
        self._last_step = now
        step = 1 if self._units > 0 else -1
        self._units = 0
        return step


class FontSettings(QObject):
    """Own the display font, line-number visibility, persistence and zoom."""

    changed = Signal(QFont)
    line_numbers_changed = Signal(bool)
    language_changed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._default = default_font()
        self._font = QFont(self._default)
        self._line_numbers = True
        self._language = DEFAULT_LANGUAGE
        self.load_problems = ()
        self.last_save_error = None
        self.wheel = WheelZoom()
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(SAVE_DELAY_MS)
        self._save_timer.timeout.connect(self.save)
        self.load()

    @staticmethod
    def _settings():
        override = os.environ.get(CONFIG_DIR_ENV)
        if override:
            return QSettings(str(Path(override) / f"{SETTINGS_APPLICATION}.ini"), QSettings.Format.IniFormat)
        return QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope,
                         SETTINGS_ORGANIZATION, SETTINGS_APPLICATION)

    def settings_path(self):
        return str(Path(self._settings().fileName()))

    def font(self):
        return QFont(self._font)

    def default(self):
        return QFont(self._default)

    def default_point_size(self):
        return self._default.pointSize()

    def point_size(self):
        return self._font.pointSize()

    @staticmethod
    def _key(font):
        return font.family(), font.pointSize(), int(font.weight()), font.italic()

    def normalized(self, font):
        """Return a copy of the default font carrying the supported attributes."""
        result = QFont(self._default)
        family = font.family().strip()
        if family:
            result.setFamily(family)
        size = font.pointSizeF()
        result.setPointSize(clamp_point_size(round(size)) if size > 0 else self._default.pointSize())
        result.setWeight(_nearest_weight(int(font.weight())))
        result.setItalic(font.italic())
        return result

    def set_font(self, font):
        font = self.normalized(font)
        if self._key(font) == self._key(self._font):
            return False
        self._font = font
        self._save_timer.start()
        self.changed.emit(self.font())
        return True

    def step_size(self, steps):
        font = self.font()
        font.setPointSize(clamp_point_size(font.pointSize() + steps))
        return self.set_font(font)

    def reset_size(self):
        font = self.font()
        font.setPointSize(self._default.pointSize())
        return self.set_font(font)

    def restore_defaults(self):
        return self.set_font(self.default())

    def language(self):
        """The saved UI language; it applies from the next start."""
        return self._language

    def set_language(self, code):
        if code not in LANGUAGES:
            raise ValueError(f"unsupported language: {code}")
        if code == self._language:
            return False
        self._language = code
        self._save_timer.start()
        self.language_changed.emit(code)
        return True

    def line_numbers(self):
        return self._line_numbers

    def set_line_numbers(self, show):
        show = bool(show)
        if show == self._line_numbers:
            return False
        self._line_numbers = show
        self._save_timer.start()
        self.line_numbers_changed.emit(show)
        return True

    def handle_wheel(self, event):
        """Zoom on Ctrl+wheel. Returns True when the event was consumed."""
        if not event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            return False
        steps = self.wheel.feed(event.angleDelta().y(), event.pixelDelta().y(), time.monotonic())
        if steps:
            self.step_size(steps)
        event.accept()
        return True

    def load(self):
        settings = self._settings()
        font = QFont(self._default)
        line_numbers = True
        language = DEFAULT_LANGUAGE
        problems = []
        if settings.status() != QSettings.Status.NoError:
            problems.append("settings")
        else:
            value = settings.value(f"{_VIEW_GROUP}/show_line_numbers")
            if value is not None:
                parsed = _parse_bool(value)
                if parsed is None:
                    problems.append("show_line_numbers")
                else:
                    line_numbers = parsed
            value = settings.value(f"{_VIEW_GROUP}/language")
            if value is not None:
                if isinstance(value, str) and value.strip() in LANGUAGES:
                    language = value.strip()
                else:
                    problems.append("language")
            settings.beginGroup(_GROUP)
            values = {key: settings.value(key) for key in ("font_family", "font_size", "font_weight", "font_italic")}
            settings.endGroup()
            parsers = (("font_family", _parse_family, font.setFamily),
                       ("font_size", _parse_size, font.setPointSize),
                       ("font_weight", _parse_weight, font.setWeight),
                       ("font_italic", _parse_bool, font.setItalic))
            for key, parse, apply in parsers:
                if values[key] is None:
                    continue
                parsed = parse(values[key])
                if parsed is None:
                    problems.append(key)
                else:
                    apply(parsed)
        self.load_problems = tuple(problems)
        self._font = font
        self._line_numbers = line_numbers
        self._language = language
        return not problems

    def save(self):
        self._save_timer.stop()
        settings = self._settings()
        settings.beginGroup(_GROUP)
        settings.setValue("font_family", self._font.family())
        settings.setValue("font_size", self._font.pointSize())
        settings.setValue("font_weight", int(self._font.weight()))
        settings.setValue("font_italic", self._font.italic())
        settings.endGroup()
        settings.setValue(f"{_VIEW_GROUP}/show_line_numbers", self._line_numbers)
        settings.setValue(f"{_VIEW_GROUP}/language", self._language)
        settings.sync()
        # A malformed file is rewritten with valid values and still reports
        # FormatError from its initial read, so only access errors fail.
        if settings.status() == QSettings.Status.AccessError:
            self.last_save_error = self.settings_path()
            return False
        self.last_save_error = None
        self.load_problems = ()
        return True

    def flush(self):
        if self._save_timer.isActive():
            return self.save()
        return self.last_save_error is None

    def discard_pending_save(self):
        self._save_timer.stop()


_instance = None


def font_settings():
    """Return the process-wide preference, creating it after QApplication."""
    global _instance
    if _instance is None:
        _instance = FontSettings()
        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(_instance.flush)
    return _instance


def current_font():
    return font_settings().font()
