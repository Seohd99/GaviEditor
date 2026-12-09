"""Read-only Markdown preview for files within MARKDOWN_PREVIEW_LIMIT.

Qt lays out the whole document, so the caller limits the size. Parsing into
a document that is not yet shown is several times faster than parsing into
the visible browser, which lays out synchronously; after it is attached the
layout continues in idle steps.
"""

from PySide6.QtGui import QImage, QPalette, QTextDocument
from PySide6.QtWidgets import QFrame, QTextBrowser

from .font_settings import font_settings
from .wheel import HorizontalWheel


class MarkdownPreview(QTextBrowser):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("markdownPreview")
        self.setBackgroundRole(QPalette.ColorRole.Base)
        self._horizontal_wheel = HorizontalWheel()
        self.setFrameShape(QFrame.Shape.NoFrame)
        # Links are shown but never followed: no browser and no file access.
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)

    def set_markdown(self, text, font):
        self.setFont(font)
        document = QTextDocument(self)
        document.setDefaultFont(font)
        document.setDocumentMargin(16)
        document.setMarkdown(text)
        # QTextEdit deletes the default document it owned.
        self.setDocument(document)

    def apply_font(self, font):
        self.setFont(font)
        self.document().setDefaultFont(font)

    def loadResource(self, kind, name):
        # Returning a non-null value stops QTextDocument from reading local
        # image files itself; images are not shown in this preview.
        if kind == QTextDocument.ResourceType.ImageResource.value:
            return QImage()
        return ""

    def wheelEvent(self, event):
        # Ctrl+wheel changes the shared editor font like the text views.
        if font_settings().handle_wheel(event):
            return
        # Qt's default Shift+wheel pages vertically; scroll sideways instead.
        bar = self.horizontalScrollBar()
        if self._horizontal_wheel.handle(event, bar, bar.singleStep()):
            return
        super().wheelEvent(event)
