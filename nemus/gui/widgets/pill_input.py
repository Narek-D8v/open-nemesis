"""Поле ввода промпта с вставкой изображений из буфера обмена.

Текстовая строка Qt при вставке картинки молча теряет её. Здесь изображение
сохраняется как data URL и уходит модели настоящим vision-вложением
(``Agent.run(images=...)``), как в opencode с paste из буфера.
"""

from __future__ import annotations

import base64

from PySide6.QtCore import QBuffer, QIODevice, Qt, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QLineEdit

#: сколько изображений можно приложить к одному сообщению
MAX_IMAGES = 6


class PillInput(QLineEdit):
    """QLineEdit + приём изображений из буфера обмена."""

    images_changed = Signal()

    def __init__(self, parent=None) -> None:  # type: ignore[no-untyped-def]
        super().__init__(parent)
        self._images: list[str] = []

    # ------------------------------------------------------------------ images
    def image_count(self) -> int:
        return len(self._images)

    def has_images(self) -> bool:
        return bool(self._images)

    def images(self) -> list[str]:
        """Копия списка data URL приложенных изображений."""
        return list(self._images)

    def take_images(self) -> list[str]:
        """Отдаёт изображения наружу и очищает поле (после отправки)."""
        images = list(self._images)
        self._images.clear()
        self.images_changed.emit()
        return images

    def clear_images(self) -> None:
        if not self._images:
            return
        self._images.clear()
        self.images_changed.emit()

    def add_image(self, image: QImage) -> bool:
        """Добавляет QImage как PNG data URL (для тестов и drag&drop)."""
        if image.isNull() or len(self._images) >= MAX_IMAGES:
            return False
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        if not image.save(buffer, "PNG"):
            return False
        payload = base64.b64encode(bytes(buffer.data())).decode("ascii")
        self._images.append(f"data:image/png;base64,{payload}")
        self.images_changed.emit()
        return True

    # -------------------------------------------------------------- clipboard
    def insertFromMimeData(self, source) -> None:  # noqa: N802, ANN001
        """Вставка картинки перехватывается, текст идёт обычным путём."""
        if source is not None and source.hasImage():
            data = source.imageData()
            image: QImage | None = None
            if isinstance(data, QImage):
                image = data
            elif isinstance(data, QPixmap):
                image = data.toImage()
            if image is not None and self.add_image(image):
                return
        super().insertFromMimeData(source)

    def keyPressEvent(self, event) -> None:  # noqa: N802, ANN001
        """Backspace на пустом поле снимает последнее изображение."""
        if (
            event.key() == Qt.Key.Key_Backspace
            and not self.text()
            and self._images
        ):
            self._images.pop()
            self.images_changed.emit()
            return
        super().keyPressEvent(event)


__all__ = ["PillInput", "MAX_IMAGES"]
