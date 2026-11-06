import threading

import pytest
from gavi_desktop.performance import PerformanceMonitor, PerformanceOverlay
from PySide6.QtWidgets import QApplication


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def test_bounded_percentiles_and_disabled():
    monitor = PerformanceMonitor(capacity=4)
    monitor.record("paint_ms", 99)
    assert monitor.snapshot()["samples"]["paint_ms"] is None
    monitor.set_enabled(True)
    for value in (100, 1, 2, 3, 4):
        monitor.record("paint_ms", value)
    assert monitor.snapshot()["samples"]["paint_ms"] == {
        "count": 4, "latest": 4, "p95": 4, "p99": 4,
    }
    monitor.set_enabled(False)
    assert monitor.snapshot()["samples"]["paint_ms"] is None


def test_recent_paint_count_and_overflow(monkeypatch):
    now = [10.0]
    monkeypatch.setattr("gavi_desktop.performance.time.monotonic", lambda: now[0])
    monitor = PerformanceMonitor(capacity=2)
    monitor.set_enabled(True)
    assert monitor.snapshot()["counts"]["paint_count"] is None
    monitor.increment("paint_count")
    now[0] = 10.5
    monitor.increment("paint_count", 2)
    assert monitor.snapshot()["counts"]["paint_count"] is None
    now[0] = 11.0
    assert monitor.snapshot()["counts"]["paint_count"] == 2
    now[0] = 11.5
    assert monitor.snapshot()["counts"]["paint_count"] == 0


def test_concurrent_counts_and_snapshots():
    monitor = PerformanceMonitor()
    monitor.set_enabled(True)

    def work():
        for _ in range(1000):
            monitor.increment("cache_hits")
            monitor.record("decode_ms", 1)
            monitor.snapshot()

    threads = [threading.Thread(target=work) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert monitor.snapshot()["counts"]["cache_hits"] == 3000
    assert monitor.snapshot()["samples"]["decode_ms"]["count"] == 512


def test_overlay_unmeasured_and_timer(app):
    monitor = PerformanceMonitor()
    overlay = PerformanceOverlay(monitor)
    overlay.set_enabled(True)
    assert overlay.timer.isActive()
    assert overlay.timer.interval() == 250
    assert "Rust query: 미측정" in overlay.label.text()
    monitor.record("rust_query_ms", 2.5)
    overlay.refresh()
    assert "Rust query: 2.50 ms" in overlay.label.text()
    assert "P95 2.50 ms" in overlay.label.text()
    monitor.increment("cache_hits", 3)
    overlay.refresh()
    assert "Cache hit rate: 미측정" in overlay.label.text()
    monitor.increment("cache_misses")
    overlay.refresh()
    assert "Cache hit rate: 75.0%" in overlay.label.text()
    overlay.set_enabled(False)
    assert not overlay.timer.isActive()
    assert overlay.isHidden()
