"""Display image descriptions without loading files or trusting HTML dimensions."""

from PySide6.QtCore import QPointF, QRectF, QSizeF, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QPainter, QPyTextObject, QTextFormat

from .font_settings import current_theme


def register_image_handler(document):
    # Qt infers a missing height from the aspect ratio. With a blocked (null)
    # image, even <img width="88"> can put the next paragraph millions of
    # pixels outside the viewport. Override sizing as well as painting.
    document.documentLayout().registerHandler(
        QTextFormat.ObjectTypes.ImageObject.value, _ImageDescription(document)
    )


class _ImageDescription(QPyTextObject):
    @staticmethod
    def _label(document, fmt):
        metrics = QFontMetricsF(document.defaultFont())
        alt = fmt.stringProperty(QTextFormat.Property.ImageAltText)
        text = " ".join(alt[:256].split())
        return metrics, metrics.elidedText(text, Qt.TextElideMode.ElideRight, 220)

    def intrinsicSize(self, document, position, fmt):
        metrics, text = self._label(document, fmt)
        height = metrics.height()
        return QSizeF(height + metrics.horizontalAdvance(text), height)

    def drawObject(self, painter, rect, document, position, fmt):
        metrics, text = self._label(document, fmt)
        painter.save()
        painter.setPen(QColor(current_theme().muted))
        painter.setFont(document.defaultFont())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        height = rect.height()
        icon = QRectF(rect.x() + 1, rect.y() + height * .2, height * .74, height * .6)
        painter.drawRoundedRect(icon, 1.5, 1.5)
        painter.drawLine(icon.bottomLeft(), icon.center())
        painter.drawLine(icon.center(), icon.bottomRight())
        painter.drawText(rect.topLeft() + QPointF(height, metrics.ascent()), text)
        painter.restore()
