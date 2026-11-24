"""Dialog for choosing the editor font; it only changes the display."""

from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFontComboBox,
    QFormLayout,
    QHBoxLayout,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from .font_settings import MAX_POINT_SIZE, MIN_POINT_SIZE
from .i18n import tr

# Sample text (not UI wording): Korean and Latin glyphs in both languages.
PREVIEW_TEXT = (
    "가나다라마바사 아자차카타파하 다람쥐 헌 쳇바퀴에 타고파\n"
    "The quick brown fox jumps over the lazy dog.\n"
    "0123456789 0O 1lI | {}[]() <>=!; :,.'\"`~@#$%^&*_+-\\/\n"
    "id,name,value\t탭\t구분"
)


class FontSettingsDialog(QDialog):
    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("글꼴 설정"))
        self.settings = settings
        self.candidate = settings.font()
        self.family = QFontComboBox(self)
        self.family.setEditable(False)
        self.monospace_only = QCheckBox(tr("고정폭 글꼴만 표시"), self)
        self.size = QSpinBox(self)
        self.size.setRange(MIN_POINT_SIZE, MAX_POINT_SIZE)
        self.size.setSuffix(" pt")
        self.smaller = QPushButton(tr("작게"), self)
        self.larger = QPushButton(tr("크게"), self)
        self.bold = QCheckBox(tr("굵게"), self)
        self.italic = QCheckBox(tr("기울임꼴"), self)
        self.preview = QPlainTextEdit(self)
        self.preview.setReadOnly(True)
        self.preview.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.preview.setPlainText(PREVIEW_TEXT)
        self.preview.setMinimumSize(520, 160)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Apply |
            QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.RestoreDefaults, self)
        for button, text in ((QDialogButtonBox.StandardButton.Ok, tr("확인")),
                             (QDialogButtonBox.StandardButton.Apply, tr("적용")),
                             (QDialogButtonBox.StandardButton.Cancel, tr("취소")),
                             (QDialogButtonBox.StandardButton.RestoreDefaults, tr("기본값 복원"))):
            self.buttons.button(button).setText(text)

        size_row = QHBoxLayout()
        size_row.addWidget(self.size, 1)
        size_row.addWidget(self.smaller)
        size_row.addWidget(self.larger)
        style_row = QHBoxLayout()
        style_row.addWidget(self.bold)
        style_row.addWidget(self.italic)
        style_row.addStretch(1)
        form = QFormLayout()
        form.addRow(tr("글꼴"), self.family)
        form.addRow("", self.monospace_only)
        form.addRow(tr("크기"), size_row)
        form.addRow(tr("스타일"), style_row)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.preview, 1)
        layout.addWidget(self.buttons)

        self._show_font(self.candidate)
        self.family.currentFontChanged.connect(self._family_changed)
        self.monospace_only.toggled.connect(self._filter_changed)
        self.size.valueChanged.connect(self._size_changed)
        self.smaller.clicked.connect(lambda: self.size.setValue(self.size.value() - 1))
        self.larger.clicked.connect(lambda: self.size.setValue(self.size.value() + 1))
        self.bold.toggled.connect(self._bold_changed)
        self.italic.toggled.connect(self._italic_changed)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        self.buttons.button(QDialogButtonBox.StandardButton.Apply).clicked.connect(self.apply)
        self.buttons.button(QDialogButtonBox.StandardButton.RestoreDefaults).clicked.connect(self.restore_defaults)

    def _show_font(self, font):
        """Load a font into the controls without treating it as user input."""
        widgets = (self.family, self.size, self.bold, self.italic)
        for widget in widgets:
            widget.blockSignals(True)
        try:
            self.family.setCurrentFont(font)
            self.size.setValue(font.pointSize())
            self.bold.setChecked(int(font.weight()) >= int(QFont.Weight.DemiBold))
            self.italic.setChecked(font.italic())
        finally:
            for widget in widgets:
                widget.blockSignals(False)
        self._update_preview()

    def _update_preview(self):
        self.preview.setFont(self.settings.normalized(self.candidate))

    def _family_changed(self, font):
        if font.family():
            self.candidate.setFamily(font.family())
            self._update_preview()

    def _filter_changed(self, monospace):
        self.family.blockSignals(True)
        try:
            self.family.setFontFilters(QFontComboBox.FontFilter.MonospacedFonts if monospace
                                       else QFontComboBox.FontFilter.AllFonts)
            self.family.setCurrentFont(self.candidate)
        finally:
            self.family.blockSignals(False)
        # The current family may be hidden by the filter; keep using it until
        # the user picks another one.

    def _size_changed(self, value):
        self.candidate.setPointSize(value)
        self._update_preview()

    def _bold_changed(self, checked):
        self.candidate.setWeight(QFont.Weight.Bold if checked else QFont.Weight.Normal)
        self._update_preview()

    def _italic_changed(self, checked):
        self.candidate.setItalic(checked)
        self._update_preview()

    def restore_defaults(self):
        self.candidate = self.settings.default()
        self._show_font(self.candidate)

    def apply(self):
        self.settings.set_font(self.candidate)
        if not self.settings.flush():
            QMessageBox.warning(self, tr("글꼴 설정"),
                                tr("글꼴은 적용했지만 설정 파일에 저장하지 못했습니다.\n{path}",
                                   path=self.settings.last_save_error))
            return False
        return True

    def accept(self):
        self.apply()
        super().accept()
