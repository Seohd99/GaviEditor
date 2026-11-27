import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gavi_desktop import font_settings as fs
from PySide6.QtCore import QSettings
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication


def app():
    return QApplication.instance() or QApplication([])


def config_file():
    return Path(os.environ[fs.CONFIG_DIR_ENV]) / "GaviEditor.ini"


def write_config(text):
    path = config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def installed_family(monkeypatch):
    family = "Gavi Test Family"
    monkeypatch.setattr(fs.QFontDatabase, "families", lambda: [family])
    return family


def test_single_notch_steps_once_in_each_direction():
    zoom = fs.WheelZoom()
    assert zoom.feed(120, 0, 1.0) == 1
    assert zoom.feed(-120, 0, 2.0) == -1


def test_high_resolution_deltas_accumulate_to_one_step():
    zoom = fs.WheelZoom()
    steps = [zoom.feed(8, 0, 1.0 + i * 0.001) for i in range(15)]
    assert steps == [0] * 14 + [1]


def test_pixel_delta_is_used_only_without_angle_delta():
    zoom = fs.WheelZoom()
    assert zoom.feed(0, 60, 1.0) == 0
    assert zoom.feed(0, 60, 1.01) == 1
    assert zoom.feed(0, 0, 1.2) == 0


def test_multi_notch_event_changes_at_most_one_step():
    zoom = fs.WheelZoom()
    assert zoom.feed(360, 0, 1.0) == 1
    assert zoom.feed(0, 0, 1.1) == 0


def test_fast_free_spin_is_rate_limited_and_not_queued():
    zoom = fs.WheelZoom()
    # 100 notches in 0.5 s, as a free-spinning wheel can produce.
    steps = [zoom.feed(120, 0, 1.0 + i * 0.005) for i in range(100)]
    applied = sum(steps)
    assert 1 <= applied <= int(0.5 / fs.WheelZoom.MIN_STEP_INTERVAL) + 1
    # Nothing keeps zooming once the input stops.
    assert zoom.feed(0, 0, 2.0) == 0


def test_direction_change_and_idle_discard_partial_input():
    zoom = fs.WheelZoom()
    assert zoom.feed(90, 0, 1.0) == 0
    assert zoom.feed(-60, 0, 1.01) == 0
    assert zoom.feed(-60, 0, 1.02) == -1
    assert zoom.feed(60, 0, 2.0) == 0
    assert zoom.feed(60, 0, 3.0) == 0


def test_missing_settings_use_malgun_gothic_default():
    app()
    settings = fs.FontSettings()
    expected = fs.default_font()
    assert settings.load_problems == ()
    assert expected.family() == "Malgun Gothic"
    assert settings.font().family() == expected.family()
    assert settings.point_size() == expected.pointSize()
    assert not config_file().exists()


def test_existing_font_preference_remains_unchanged():
    app()
    write_config("[font]\nfont_family=Courier New\nfont_size=12\n"
                 "font_weight=400\nfont_italic=false\n")
    settings = fs.FontSettings()
    assert settings.default().family() == "Malgun Gothic"
    assert settings.font().family() == "Courier New"
    assert settings.point_size() == 12
    assert "font_family=Courier New" in config_file().read_text(encoding="utf-8")


def test_save_and_reload_all_supported_attributes(installed_family):
    app()
    settings = fs.FontSettings()
    font = settings.font()
    font.setFamily(installed_family)
    font.setPointSize(17)
    font.setWeight(QFont.Weight.Bold)
    font.setItalic(True)
    assert settings.set_font(font)
    assert settings.flush()
    restarted = fs.FontSettings()
    loaded = restarted.font()
    assert (loaded.family(), loaded.pointSize(), loaded.weight(), loaded.italic()) == (
        installed_family, 17, QFont.Weight.Bold, True)
    text = config_file().read_text(encoding="utf-8")
    for key in ("font_family", "font_size", "font_weight", "font_italic"):
        assert key in text


def test_changes_are_saved_after_a_delay_not_per_step():
    app()
    settings = fs.FontSettings()
    settings.step_size(1)
    settings.step_size(1)
    assert not config_file().exists()
    assert settings.flush()
    assert fs.FontSettings().point_size() == fs.default_font().pointSize() + 2


def test_invalid_values_fall_back_per_field(installed_family):
    app()
    write_config(f"[font]\nfont_family={installed_family}\nfont_size=abc\n"
                 "font_weight=heavy\nfont_italic=maybe\n")
    settings = fs.FontSettings()
    default = fs.default_font()
    assert settings.font().family() == installed_family
    assert settings.point_size() == default.pointSize()
    assert settings.font().weight() == default.weight()
    assert settings.font().italic() == default.italic()
    assert set(settings.load_problems) == {"font_size", "font_weight", "font_italic"}


def test_out_of_range_and_non_finite_sizes_use_default():
    app()
    for value in ("500", "1", "nan", "1e999", "-12"):
        write_config(f"[font]\nfont_size={value}\n")
        settings = fs.FontSettings()
        assert settings.point_size() == fs.default_font().pointSize(), value
        assert settings.load_problems == ("font_size",)


def test_unquoted_comma_family_is_rejected():
    app()
    write_config("[font]\nfont_family=Courier, New\nfont_size=12\n")
    settings = fs.FontSettings()
    assert settings.font().family() == fs.default_font().family()
    assert settings.point_size() == 12


def test_unparseable_file_uses_defaults_and_is_repaired_on_save():
    app()
    path = config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(range(256)) * 4 + b"\n[font\nfont_size=40\n")
    settings = fs.FontSettings()
    assert settings.load_problems == ("settings",)
    assert settings.point_size() == fs.default_font().pointSize()
    assert settings.step_size(3)
    assert settings.flush()
    repaired = fs.FontSettings()
    assert repaired.load_problems == ()
    assert repaired.point_size() == fs.default_font().pointSize() + 3


def test_unwritable_settings_report_error_and_keep_font():
    app()
    config_file().mkdir(parents=True)
    settings = fs.FontSettings()
    assert settings.step_size(1)
    assert not settings.flush()
    assert settings.last_save_error == settings.settings_path()
    assert settings.point_size() == fs.default_font().pointSize() + 1


def test_size_is_clamped_and_reset_and_restore_defaults():
    app()
    settings = fs.FontSettings()
    changes = []
    settings.changed.connect(lambda font: changes.append(font.pointSize()))
    for _ in range(100):
        settings.step_size(1)
    assert settings.point_size() == fs.MAX_POINT_SIZE
    assert not settings.step_size(1)
    for _ in range(100):
        settings.step_size(-1)
    assert settings.point_size() == fs.MIN_POINT_SIZE
    assert changes[-1] == fs.MIN_POINT_SIZE
    font = settings.font()
    font.setItalic(True)
    settings.set_font(font)
    assert settings.reset_size()
    assert settings.point_size() == fs.default_font().pointSize()
    assert settings.font().italic()
    assert settings.restore_defaults()
    assert not settings.font().italic()
    assert not settings.restore_defaults()


def test_line_numbers_default_on_and_persist():
    app()
    settings = fs.FontSettings()
    changes = []
    settings.line_numbers_changed.connect(changes.append)
    assert settings.line_numbers()
    assert settings.set_line_numbers(False)
    assert not settings.set_line_numbers(False)
    assert changes == [False]
    assert settings.flush()
    assert "show_line_numbers=false" in config_file().read_text(encoding="utf-8")
    restarted = fs.FontSettings()
    assert not restarted.line_numbers()
    assert restarted.point_size() == fs.default_font().pointSize()
    # The font dialog's restore defaults resets only the font.
    restarted.restore_defaults()
    assert not restarted.line_numbers()


def test_invalid_line_number_value_uses_default():
    app()
    write_config("[view]\nshow_line_numbers=sometimes\n[font]\nfont_size=14\n")
    settings = fs.FontSettings()
    assert settings.line_numbers()
    assert settings.point_size() == 14
    assert settings.load_problems == ("show_line_numbers",)


def test_default_settings_location_is_per_user_ini(monkeypatch):
    app()
    monkeypatch.delenv(fs.CONFIG_DIR_ENV)
    settings = QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope,
                         fs.SETTINGS_ORGANIZATION, fs.SETTINGS_APPLICATION)
    assert fs.FontSettings._settings().fileName() == settings.fileName()
    assert settings.fileName().endswith("GaviEditor/GaviEditor.ini")


def test_saving_writes_only_changed_keys_so_other_processes_keep_theirs():
    app()
    write_config("[font]\nfont_size=12\n")
    first = fs.FontSettings()
    second = fs.FontSettings()  # loaded before the first one saves, like another process
    assert first.set_theme("cobalt")
    assert first.set_tab_width(8)
    assert first.flush()
    assert second.step_size(2)
    assert second.set_open_mode("edit")
    assert second.flush()
    merged = fs.FontSettings()
    assert merged.theme() == "cobalt"
    assert merged.tab_width() == 8
    assert merged.point_size() == 14
    assert merged.open_mode() == "edit"


def test_open_target_defaults_to_tab_and_persists():
    app()
    settings = fs.FontSettings()
    assert settings.open_target() == "tab"
    changes = []
    settings.open_target_changed.connect(changes.append)
    assert settings.set_open_target("window")
    assert not settings.set_open_target("window")
    with pytest.raises(ValueError):
        settings.set_open_target("tabs")
    assert settings.flush()
    assert changes == ["window"]
    assert fs.FontSettings().open_target() == "window"
    write_config("[open]\ntarget=somewhere\n")
    invalid = fs.FontSettings()
    assert invalid.open_target() == "tab"
    assert invalid.load_problems == ("open_target",)


def test_startup_mode_defaults_to_restore_and_persists():
    app()
    settings = fs.FontSettings()
    assert settings.startup_mode() == "restore"
    assert settings.set_startup_mode("new")
    with pytest.raises(ValueError):
        settings.set_startup_mode("later")
    assert settings.flush()
    assert fs.FontSettings().startup_mode() == "new"
    write_config("[session]\nstartup=sometimes\n")
    invalid = fs.FontSettings()
    assert invalid.startup_mode() == "restore"
    assert invalid.load_problems == ("startup",)
