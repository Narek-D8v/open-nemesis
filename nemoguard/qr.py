"""QR-код для ссылки ``otpauth://`` — на OpenCV из зависимостей проекта.

Новых библиотек не нужно. Приложение Google Authenticator читает QR сразу,
без ручного ввода ключа.
"""

from __future__ import annotations


def qr_png(text: str, *, scale: int = 8, border: int = 4) -> bytes:
    """PNG-картинка QR-кода для строки (чёрные модули на белом фоне)."""
    import cv2
    import numpy as np

    encoder = cv2.QRCodeEncoder_create()
    img = encoder.encode(text)
    if img is None or not getattr(img, "size", 0):
        raise RuntimeError("не удалось закодировать QR")
    if border > 0:
        img = np.pad(img, border, constant_values=255)
    if scale > 1:
        img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)
    ok, buf = cv2.imencode(".png", img)
    if not ok:
        raise RuntimeError("не удалось сохранить QR в PNG")
    return buf.tobytes()


def save_png(text: str, path: str, *, scale: int = 8, border: int = 4) -> str:
    """Сохраняет QR-код в файл и возвращает путь."""
    with open(path, "wb") as fh:
        fh.write(qr_png(text, scale=scale, border=border))
    return path


__all__ = ["qr_png", "save_png"]
