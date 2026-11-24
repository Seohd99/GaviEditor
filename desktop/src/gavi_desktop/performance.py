"""Bounded, opt-in performance samples and their independent overlay."""

import math
import threading
import time
from collections import deque

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from .i18n import tr

SAMPLE_LABELS = {
    "paint_ms": "Paint",
    "frame_interval_ms": "Frame interval",
    "wheel_ms": "Wheel",
    "rust_query_ms": "Rust query",
    "decode_ms": "Decode",
    "render_ms": "Render",
    "lines": "Lines",
}
COUNTER_LABELS = {
    "cache_hits": "Cache hits",
    "cache_misses": "Cache misses",
    "paint_count": "Paint count (last 1s)",
}


class PerformanceMonitor:
    """Collect explicitly supplied measurements; never infer missing values."""

    def __init__(self, capacity=512):
        if capacity < 1:
            raise ValueError("capacity must be positive")
        self.enabled = False
        self._lock = threading.Lock()
        self._samples = {name: deque(maxlen=capacity) for name in SAMPLE_LABELS}
        self._counts = {name: None for name in COUNTER_LABELS}
        self._paint_times = deque(maxlen=capacity)
        self._paint_overflow_at = None

    def set_enabled(self, enabled):
        with self._lock:
            self.enabled = bool(enabled)
            for samples in self._samples.values():
                samples.clear()
            self._counts = dict.fromkeys(COUNTER_LABELS)
            self._paint_times.clear()
            self._paint_overflow_at = None

    def record(self, name, value):
        if not self.enabled:
            return
        if name not in self._samples:
            raise ValueError(f"unknown sample: {name}")
        value = float(value)
        if not math.isfinite(value) or value < 0:
            raise ValueError("measurement must be finite and nonnegative")
        with self._lock:
            if self.enabled:
                self._samples[name].append(value)

    def increment(self, name, amount=1):
        if not self.enabled:
            return
        if name not in self._counts:
            raise ValueError(f"unknown counter: {name}")
        if not isinstance(amount, int) or amount < 0:
            raise ValueError("counter increment must be a nonnegative integer")
        with self._lock:
            if self.enabled:
                if name == "paint_count":
                    now = time.monotonic()
                    for _ in range(amount):
                        if len(self._paint_times) == self._paint_times.maxlen:
                            self._paint_overflow_at = self._paint_times[0]
                        self._paint_times.append(now)
                self._counts[name] = (self._counts[name] or 0) + amount

    def snapshot(self):
        with self._lock:
            samples = {name: tuple(values) for name, values in self._samples.items()}
            counts = self._counts.copy()
            cutoff = time.monotonic() - 1.0
            while self._paint_times and self._paint_times[0] <= cutoff:
                self._paint_times.popleft()
            if counts["paint_count"] is not None:
                if self._paint_overflow_at is not None and self._paint_overflow_at > cutoff:
                    counts["paint_count"] = None
                else:
                    counts["paint_count"] = len(self._paint_times)
        stats = {}
        for name, values in samples.items():
            if not values:
                stats[name] = None
                continue
            ordered = sorted(values)
            stats[name] = {
                "count": len(values),
                "latest": values[-1],
                "p95": ordered[math.ceil(len(ordered) * .95) - 1],
                "p99": ordered[math.ceil(len(ordered) * .99) - 1],
            }
        return {"samples": stats, "counts": counts}


class PerformanceOverlay(QWidget):
    """A passive overlay; the owner controls its position and lifetime."""

    def __init__(self, monitor, parent=None):
        super().__init__(parent)
        self.monitor = monitor
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self._apply_style("rgba(20, 20, 20, 220)", "rgba(255, 255, 255, 32)", "white")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        self.label = QLabel(self)
        layout.addWidget(self.label)
        self.timer = QTimer(self)
        self.timer.setInterval(250)
        self.timer.timeout.connect(self.refresh)
        self.hide()

    def _apply_style(self, bg, border, text):
        self.setStyleSheet(
            f"PerformanceOverlay {{ background: {bg}; border: 1px solid {border}; border-radius: 7px; }}"
            f"QLabel {{ color: {text}; font-family: 'Cascadia Mono', 'Consolas', monospace; }}"
        )

    def apply_theme(self, theme):
        self._apply_style(theme.hud_bg, theme.hud_border, theme.hud_text)

    def set_enabled(self, enabled):
        self.monitor.set_enabled(enabled)
        if enabled:
            self.refresh()
            self.adjustSize()
            self.show()
            self.raise_()
            self.timer.start()
        else:
            self.timer.stop()
            self.hide()

    def refresh(self):
        snapshot = self.monitor.snapshot()
        rows = []
        for name, label in SAMPLE_LABELS.items():
            stats = snapshot["samples"][name]
            if stats is None:
                rows.append(tr("{label}: 미측정", label=label))
            else:
                unit = " ms" if name.endswith("_ms") else ""
                rows.append(f"{label}: {stats['latest']:.2f}{unit}  "
                            f"P95 {stats['p95']:.2f}{unit}  P99 {stats['p99']:.2f}{unit}")
        for name, label in COUNTER_LABELS.items():
            value = snapshot["counts"][name]
            rows.append(f"{label}: {tr('미측정') if value is None else value}")
        hits = snapshot["counts"]["cache_hits"]
        misses = snapshot["counts"]["cache_misses"]
        rate = tr("미측정")
        if hits is not None and misses is not None and hits + misses:
            rate = f"{100 * hits / (hits + misses):.1f}%"
        rows.append(f"Cache hit rate: {rate}")
        self.label.setText("\n".join(rows))
        self.adjustSize()
