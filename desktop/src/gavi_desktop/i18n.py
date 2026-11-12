"""User interface language.

Source strings are Korean. ``tr`` returns them unchanged in Korean mode and
looks up the English catalog in English mode, falling back to Korean when an
entry is missing. ``N_`` marks Korean labels that are stored as values and
translated with ``tr`` only when shown.

Internal and native engine errors are English. ``error_text`` shows the known
ones in Korean mode. The language is chosen once at startup; changing it takes
effect after a restart.
"""

from pathlib import Path

from .i18n_en import EN, ERROR_PREFIXES_EN
from .i18n_ko_errors import ERROR_PREFIXES_KO, ERRORS_KO

LANGUAGES = {"ko": "한국어", "en": "English"}
DEFAULT_LANGUAGE = "ko"
# Shown in both languages because the new language applies only after restart.
RESTART_NOTICE = "프로그램을 다시 시작하면 언어 설정이 적용됩니다.\nRestart Gavi Editor to apply the language setting."

_language = DEFAULT_LANGUAGE
_installed = []


def language():
    return _language


def set_language(code):
    global _language
    if code not in LANGUAGES:
        raise ValueError(f"unsupported language: {code}")
    _language = code


def N_(text):
    """Mark a Korean label that is translated with tr() when displayed."""
    return text


def tr(text, /, **values):
    if _language == "en":
        text = EN.get(text, text)
    return text.format(**values) if values else text


def error_text(error):
    """Return an exception or engine message in the current language."""
    message = str(error)
    if _language == "ko":
        translated = ERRORS_KO.get(message)
        if translated is not None:
            return translated
        prefixes = ERROR_PREFIXES_KO
    else:
        translated = EN.get(message)
        if translated is not None:
            return translated
        prefixes = ERROR_PREFIXES_EN
    for source, target in prefixes:
        if message.startswith(source):
            return target + message[len(source):]
    return message


# Common Windows wording instead of Qt's ("무시" / "Discard") for this button.
_BUTTON_TEXT = {
    "ko": {("QPlatformTheme", "Discard"): "저장 안 함"},
    "en": {("QPlatformTheme", "Discard"): "Don't Save"},
}


def _translations_paths():
    from PySide6.QtCore import QLibraryInfo

    yield QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
    import PySide6

    yield str(Path(PySide6.__file__).resolve().parent / "translations")


def install_qt_translations(app, code=None):
    """Install Qt's own strings (context menus, standard buttons) for a language.

    Returns False when the Korean Qt catalog cannot be found; Qt then shows
    its English defaults.
    """
    from PySide6.QtCore import QLocale, QTranslator

    class ButtonOverrides(QTranslator):
        def __init__(self, texts, parent=None):
            super().__init__(parent)
            self._texts = texts

        def translate(self, context, source_text, disambiguation=None, n=-1):
            return self._texts.get((context, source_text))

        def isEmpty(self):
            return False

    code = code or _language
    remove_qt_translations(app)
    loaded = True
    if code == "ko":
        translator = QTranslator(app)
        loaded = any(translator.load(QLocale(QLocale.Language.Korean), "qtbase", "_", path)
                     for path in _translations_paths())
        if loaded:
            app.installTranslator(translator)
            _installed.append(translator)
    overrides = ButtonOverrides(_BUTTON_TEXT[code], app)
    app.installTranslator(overrides)
    _installed.append(overrides)
    return loaded


def remove_qt_translations(app):
    for translator in _installed:
        app.removeTranslator(translator)
    _installed.clear()
