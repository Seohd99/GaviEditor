import gc
import os
import sys
from pathlib import Path

import pytest

windows_dir = os.environ.get("SystemRoot")
if sys.platform == "win32" and windows_dir and os.environ.get("QT_QPA_PLATFORM", "offscreen") == "offscreen":
    # Offscreen Qt needs an explicit font directory for Korean glyph and cursor geometry tests.
    os.environ.setdefault("QT_QPA_FONTDIR", str(Path(windows_dir) / "Fonts"))


@pytest.fixture(scope="module", autouse=True)
def shutdown_qt_application():
    """Release each test module's Qt objects while the application is alive."""
    yield
    from PySide6.QtCore import QCoreApplication, QEvent

    app = QCoreApplication.instance()
    if app is not None:
        gc.collect()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.shutdown()


@pytest.fixture(autouse=True)
def isolated_font_settings(tmp_path, monkeypatch):
    """Keep tests (and the app subprocesses they start) out of user settings."""
    from gavi_desktop import font_settings, i18n, theme

    monkeypatch.setenv(font_settings.CONFIG_DIR_ENV, str(tmp_path / "gavi-config"))
    monkeypatch.setattr(font_settings, "_instance", None)
    monkeypatch.setattr(i18n, "_language", i18n.DEFAULT_LANGUAGE)
    monkeypatch.setattr(theme, "_applied_theme_key", None)
    yield
    if font_settings._instance is not None:
        font_settings._instance.discard_pending_save()
