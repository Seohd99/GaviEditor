import pytest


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
