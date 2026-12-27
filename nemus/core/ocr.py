"""OCR экрана: Tesseract (армянский, русский, английский) + Windows.Media.Ocr.

Нужен переводчику: читает текст, который нельзя скопировать (например,
выделенный мышкой синий текст в игре или в окне без копирования).
"""

from __future__ import annotations

import asyncio
import io
import os
import platform
import re
import subprocess
from pathlib import Path
from typing import Any

_WINDOWS = platform.system() == "Windows"
_MAX_SIDE = 2400
_TESS_CACHE: dict[str, Any] = {"checked": False, "setup": None}


def _clean(text: str) -> str:
    """Убирает лишние пробелы и пустые строки."""
    lines = [" ".join(line.split()) for line in (text or "").splitlines()]
    return " ".join(line for line in lines if line).strip()


def _enable_dpi_awareness() -> None:
    """Чтобы координаты курсора/окон совпадали с пикселями снимка экрана."""
    if not _WINDOWS:
        return
    try:
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:  # noqa: BLE001
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:  # noqa: BLE001
        pass


def _grab() -> Any:
    from PIL import ImageGrab

    _enable_dpi_awareness()
    return ImageGrab.grab(all_screens=True)


def _cursor_point() -> tuple[int, int] | None:
    """Курсор в координатах снимка экрана (виртуальный экран)."""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        point = wintypes.POINT()
        if not user32.GetCursorPos(ctypes.byref(point)):
            return None
        vx = user32.GetSystemMetrics(76)
        vy = user32.GetSystemMetrics(77)
        return (point.x - vx, point.y - vy)
    except Exception:  # noqa: BLE001
        return None


def _taskbar_bbox() -> tuple[int, int, int, int] | None:
    """Прямоугольник панели задач в координатах виртуального экрана."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    hwnd = user32.FindWindowW("Shell_TrayWnd", None)
    if not hwnd:
        return None
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    vx = user32.GetSystemMetrics(76)
    vy = user32.GetSystemMetrics(77)
    return (rect.left - vx, rect.top - vy, rect.right - vx, rect.bottom - vy)


def blue_selection_bbox(
    img: Any, near: tuple[int, int] | None = None
) -> tuple[int, int, int, int] | None:
    """Находит на снимке экрана синее выделение текста (x1,y1,x2,y2).

    Если задан ``near`` (точка курсора), берётся только выделение рядом с ней:
    так синие кнопки в других окнах не принимаются за выделение.
    """
    import cv2
    import numpy as np

    arr = np.asarray(img.convert("RGB"), dtype=np.int16)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    mask = ((b - r) > 30) & ((b - g) > 12) & (b > 95) & (r < 210)
    if not mask.any():
        return None
    tray = _taskbar_bbox()
    if tray is not None:
        tx1, ty1, tx2, ty2 = tray
        mask[max(0, ty1) : max(0, ty2), max(0, tx1) : max(0, tx2)] = False
    count, _labels, stats, _ = cv2.connectedComponentsWithStats(
        mask.astype("uint8"), connectivity=8
    )
    h, w = mask.shape
    comps: list[tuple[tuple[int, int, int, int], int, tuple[float, float, float]]] = []
    for i in range(1, count):
        x, y, cw, ch, area = (int(v) for v in stats[i])
        if area < 200 or cw < 16 or ch < 10:
            continue
        if cw > w * 0.98 and ch > h * 0.9:
            continue
        if area / float(cw * ch) < 0.55:  # выделение — плотный прямоугольник
            continue
        # выделение залито одним цветом (с точностью до текста и сглаживания)
        patch = arr[y : y + ch, x : x + cw]
        pmask = mask[y : y + ch, x : x + cw]
        pixels = patch[pmask]
        if pixels.size == 0:
            continue
        # выделение залито одним цветом (с точностью до текста и сглаживания)
        median = np.median(pixels, axis=0)
        close = (np.abs(pixels - median) <= 30).all(axis=1).mean()
        if float(close) < 0.85:
            continue
        mean = tuple(float(v) for v in median)
        comps.append(((x, y, x + cw, y + ch), area, mean))
    if not comps:
        return None

    # Выделение из нескольких строк — это несколько прямоугольников одного
    # цвета, стоящих друг под другом (или рядом). Склеиваем их в один блок.
    def _near(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
        ax1, ay1, ax2, ay2 = a
        bx1, by1, bx2, by2 = b
        overlap = min(ax2, bx2) - max(ax1, bx1)
        min_w = max(1, min(ax2 - ax1, bx2 - bx1))
        vgap = max(ay1, by1) - min(ay2, by2)
        hgap = max(ax1, bx1) - min(ax2, bx2)
        same_line = (
            min(ay2, by2) - max(ay1, by1) > 0 and hgap <= 30
        )
        next_line = (
            overlap >= min_w * 0.4 and -4 <= vgap <= 28
        )
        return same_line or next_line

    def _same_color(a: tuple[float, float, float], b: tuple[float, float, float]) -> bool:
        return max(abs(a[0] - b[0]), abs(a[1] - b[1]), abs(a[2] - b[2])) <= 40.0

    parent = list(range(len(comps)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(comps)):
        for j in range(i + 1, len(comps)):
            if _same_color(comps[i][2], comps[j][2]) and _near(
                comps[i][0], comps[j][0]
            ):
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri

    groups: dict[int, list[int]] = {}
    for i in range(len(comps)):
        groups.setdefault(find(i), []).append(i)
    best_group: list[int] | None = None
    best_area = -1
    for ids in groups.values():
        total = sum(comps[i][1] for i in ids)
        if total <= best_area:
            continue
        xs1 = min(comps[i][0][0] for i in ids)
        ys1 = min(comps[i][0][1] for i in ids)
        xs2 = max(comps[i][0][2] for i in ids)
        ys2 = max(comps[i][0][3] for i in ids)
        if near is not None:
            nx, ny = near
            if not (xs1 - 100 <= nx <= xs2 + 100 and ys1 - 60 <= ny <= ys2 + 120):
                continue
        best_area = total
        best_group = ids
    if not best_group:
        return None
    xs1 = min(comps[i][0][0] for i in best_group)
    ys1 = min(comps[i][0][1] for i in best_group)
    xs2 = max(comps[i][0][2] for i in best_group)
    ys2 = max(comps[i][0][3] for i in best_group)
    return (xs1, ys1, xs2, ys2)


def _window_bbox_at_cursor() -> tuple[int, int, int, int] | None:
    """Прямоугольник окна под курсором в координатах виртуального экрана."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    point = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(point)):
        return None
    hwnd = user32.WindowFromPoint(point)
    if not hwnd:
        return None
    root = user32.GetAncestor(hwnd, 2)  # GA_ROOT
    if root:
        hwnd = root
    class_name = ctypes.create_unicode_buffer(128)
    user32.GetClassNameW(hwnd, class_name, 128)
    if class_name.value in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
        return None
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    vx = user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
    vy = user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
    vw = user32.GetSystemMetrics(78)
    vh = user32.GetSystemMetrics(79)
    x1 = max(0, rect.left - vx)
    y1 = max(0, rect.top - vy)
    x2 = min(vw, rect.right - vx)
    y2 = min(vh, rect.bottom - vy)
    if x2 - x1 < 40 or y2 - y1 < 20:
        return None
    return (x1, y1, x2, y2)


def _tesseract_setup() -> tuple[str, str, list[str]] | None:
    """Находит Tesseract и языковые файлы. Возвращает (exe, tessdata, языки)."""
    if _TESS_CACHE["checked"]:
        return _TESS_CACHE["setup"]
    _TESS_CACHE["checked"] = True
    try:
        from nemus.config import PROJECT_ROOT

        root = Path(PROJECT_ROOT)
    except Exception:  # noqa: BLE001
        root = Path.cwd()
    base = Path(
        os.environ.get("NEMUS_TESSERACT", str(root / "data" / "tools" / "tesseract"))
    )
    exe = base / "bin" / "tesseract.exe"
    data_dir = base / "tessdata"
    if not exe.exists():
        import shutil

        found = shutil.which("tesseract")
        if not found:
            return None
        exe = Path(found)
        data_dir = exe.parent / "tessdata"
    langs = [
        code
        for code in ("hye", "rus", "eng")
        if (data_dir / f"{code}.traineddata").exists()
    ]
    if not langs:
        return None
    _TESS_CACHE["setup"] = (str(exe), str(data_dir), langs)
    return _TESS_CACHE["setup"]


def _tesseract_recognize(img: Any) -> str:
    """Распознаёт текст Tesseract: пробует каждый язык и берёт лучший по уверенности."""
    setup = _tesseract_setup()
    if setup is None:
        return ""
    exe, data_dir, langs = setup
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG")
    png = buf.getvalue()
    best_text, best_conf = "", -1.0
    no_window: dict[str, Any] = {}
    if _WINDOWS:
        # без CREATE_NO_WINDOW каждый запуск tesseract показывает консоль
        no_window["creationflags"] = 0x08000000
    for lang in langs:
        try:
            result = subprocess.run(
                [
                    exe,
                    "stdin",
                    "stdout",
                    "-l",
                    lang,
                    "--tessdata-dir",
                    data_dir,
                    "--psm",
                    "6",
                    "-c",
                    "tessedit_create_tsv=1",
                ],
                input=png,
                capture_output=True,
                timeout=10,
                **no_window,
            )
        except Exception:  # noqa: BLE001
            continue
        if result.returncode != 0:
            continue
        out = result.stdout.decode("utf-8", "replace")
        words: list[str] = []
        confs: list[float] = []
        for row in out.splitlines()[1:]:
            cols = row.split("\t")
            if len(cols) < 12:
                continue
            word = cols[11].strip()
            if not word:
                continue
            try:
                conf = float(cols[10])
            except ValueError:
                continue
            if conf < 0:
                continue
            words.append(word)
            confs.append(conf)
        if not words:
            continue
        text = _clean(" ".join(words))
        mean_conf = sum(confs) / len(confs)
        if text and mean_conf > best_conf:
            best_conf = mean_conf
            best_text = text
    return best_text if best_conf >= 45.0 else ""


def _recognize(img: Any, langs: list[str]) -> str:
    """Распознаёт текст: сначала Tesseract, потом встроенный OCR Windows."""
    text = _tesseract_recognize(img)
    if text:
        return text
    return _recognize_winrt(img, langs)


def _recognize_winrt(img: Any, langs: list[str]) -> str:
    """Распознаёт текст на картинке через Windows.Media.Ocr."""
    import winrt.windows.globalization as glob
    import winrt.windows.graphics.imaging as imaging
    import winrt.windows.media.ocr as media_ocr
    import winrt.windows.storage.streams as streams

    if not langs:
        return ""
    if max(img.size) > _MAX_SIDE:
        scale = _MAX_SIDE / float(max(img.size))
        img = img.resize((max(1, int(img.width * scale)), max(1, int(img.height * scale))))
    # Windows OCR не читает картинки меньше 40 px по стороне — расширяем поля
    if min(img.size) < 48:
        from PIL import ImageOps

        corner = img.getpixel((0, 0))
        if isinstance(corner, tuple):
            corner = corner[:3]
        pad_w = max(0, (48 - img.width + 1) // 2 + 8)
        pad_h = max(0, (48 - img.height + 1) // 2 + 8)
        img = ImageOps.expand(img, border=(pad_w, pad_h, pad_w, pad_h), fill=corner)

    async def _run() -> str:
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="PNG")
        stream = streams.InMemoryRandomAccessStream()
        writer = streams.DataWriter(stream.get_output_stream_at(0))
        writer.write_bytes(buf.getvalue())
        await writer.store_async()
        await writer.flush_async()
        stream.seek(0)
        decoder = await imaging.BitmapDecoder.create_async(stream)
        bitmap = await decoder.get_software_bitmap_async()
        for tag in langs:
            try:
                engine = media_ocr.OcrEngine.try_create_from_language(glob.Language(tag))
            except Exception:  # noqa: BLE001
                engine = None
            if engine is None:
                continue
            result = await engine.recognize_async(bitmap)
            text = _clean(result.text or "")
            if text:
                return text
        return ""

    return asyncio.run(_run())


def _langs() -> list[str]:
    """Доступные языки распознавания: сначала русский, потом английский."""
    try:
        import winrt.windows.media.ocr as media_ocr

        available = {lang.language_tag for lang in media_ocr.OcrEngine.available_recognizer_languages}
    except Exception:  # noqa: BLE001
        return []
    order = ["ru", "ru-RU", "en-US", "en"]
    return [tag for tag in order if tag in available]


def _has_letters(text: str) -> bool:
    return any(ch.isalpha() for ch in text or "") and len(text.strip()) >= 2


def _word_ok(word: str) -> bool:
    """Слово из OCR — настоящее слово (или число), а не случайные символы."""
    word = word.strip()
    if not word:
        return False
    letters = sum(1 for ch in word if ch.isalpha())
    if letters == 0:
        # числа и проценты («2.5», «93%», «5») не теряем
        return bool(re.fullmatch(r"[\d.,%:/+-]+", word))
    chars = [ch for ch in word if not ch.isspace()]
    if not chars:
        return False
    digits = sum(1 for ch in word if ch.isdigit())
    if digits and letters:
        # «v2», «x64», «Win10» — нормальные подписи, не отбрасываем
        alnum = sum(1 for ch in chars if ch.isalnum())
        return alnum / len(chars) >= 0.6
    return letters / len(chars) >= 0.6


def _text_ok(text: str) -> bool:
    """Строка из OCR — обычный текст, а не мусор из символов."""
    letters = sum(1 for ch in text if ch.isalpha())
    if letters < 2:
        return False
    chars = [ch for ch in text if not ch.isspace()]
    if not chars:
        return False
    if letters / len(chars) < 0.55:
        return False
    runs = [len(r) for r in re.findall(r"[^\W\d_]+", text)]
    return bool(runs) and max(runs) >= 2


def selected_text() -> str:
    """Текст, выделенный мышкой на экране (синяя подсветка)."""
    if not _WINDOWS:
        return ""
    try:
        img = _grab()
        box = blue_selection_bbox(img, near=_cursor_point())
        if box is None:
            return ""
        x1, y1, x2, y2 = box
        x1, y1 = max(0, x1 - 4), max(0, y1 - 4)
        x2, y2 = min(img.width, x2 + 4), min(img.height, y2 + 4)
        text = _recognize(img.crop((x1, y1, x2, y2)), _langs())
        return text if _has_letters(text) else ""
    except Exception:  # noqa: BLE001
        return ""


def window_text() -> str:
    """Текст окна под курсором (для игр и окон без копирования)."""
    if not _WINDOWS:
        return ""
    try:
        img = _grab()
        box = _window_bbox_at_cursor()
        if box is None:
            return ""
        text = _recognize(img.crop(box), _langs())
        return text if _has_letters(text) else ""
    except Exception:  # noqa: BLE001
        return ""


def _cursor_hwnd() -> int:
    """Окно (верхнего уровня) под курсором."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    point = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(point)):
        return 0
    hwnd = user32.WindowFromPoint(point)
    if not hwnd:
        return 0
    root = user32.GetAncestor(hwnd, 2)  # GA_ROOT
    return int(root or hwnd)


def _hwnd_bbox(hwnd: int) -> tuple[int, int, int, int] | None:
    """Прямоугольник окна в координатах виртуального экрана."""
    import ctypes
    from ctypes import wintypes

    if not hwnd:
        return None
    user32 = ctypes.windll.user32
    class_name = ctypes.create_unicode_buffer(128)
    user32.GetClassNameW(int(hwnd), class_name, 128)
    if class_name.value in (
        "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"
    ):
        return None
    rect = wintypes.RECT()
    if not user32.GetWindowRect(int(hwnd), ctypes.byref(rect)):
        return None
    vx = user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
    vy = user32.GetSystemMetrics(77)
    vw = user32.GetSystemMetrics(78)
    vh = user32.GetSystemMetrics(79)
    x1 = max(0, rect.left - vx)
    y1 = max(0, rect.top - vy)
    x2 = min(vw, rect.right - vx)
    y2 = min(vh, rect.bottom - vy)
    if x2 - x1 < 40 or y2 - y1 < 20:
        return None
    return (x1, y1, x2, y2)


def hwnd_at_cursor() -> int:
    """Дескриптор окна под курсором (для перевода окна блоками)."""
    if not _WINDOWS:
        return 0
    try:
        return _cursor_hwnd()
    except Exception:  # noqa: BLE001
        return 0


def _client_bbox(hwnd: int) -> tuple[int, int, int, int] | None:
    """Клиентская область окна (без рамки/вкладок) на виртуальном экране."""
    import ctypes
    from ctypes import wintypes

    if not hwnd:
        return None
    try:
        user32 = ctypes.windll.user32
        rect = wintypes.RECT()
        if not user32.GetClientRect(int(hwnd), ctypes.byref(rect)):
            return None
        point = wintypes.POINT(0, 0)
        if not user32.ClientToScreen(int(hwnd), ctypes.byref(point)):
            return None
        cw, ch = rect.right - rect.left, rect.bottom - rect.top
        if cw < 40 or ch < 20:
            return None
        vx = user32.GetSystemMetrics(76)
        vy = user32.GetSystemMetrics(77)
        vw = user32.GetSystemMetrics(78)
        vh = user32.GetSystemMetrics(79)
        x1 = max(0, point.x - vx)
        y1 = max(0, point.y - vy)
        x2 = min(vw, point.x - vx + cw)
        y2 = min(vh, point.y - vy + ch)
        if x2 - x1 < 40 or y2 - y1 < 20:
            return None
        return (x1, y1, x2, y2)
    except Exception:  # noqa: BLE001
        return None


def grab_window_image(hwnd: int) -> tuple[Any, tuple[int, int]] | None:
    """Снимок окна: картинка и её левый верхний угол на экране."""
    if not _WINDOWS:
        return None
    try:
        box = _client_bbox(hwnd) or _hwnd_bbox(hwnd)
        if box is None:
            return None
        img = _grab()
        x1, y1, _x2, _y2 = box
        return img.crop(box), (x1, y1)
    except Exception:  # noqa: BLE001
        return None


def blocks_from_window_image(
    img: Any,
    origin: tuple[int, int] = (0, 0),
    max_blocks: int = 120,
    langs: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Находит в снимке окна отдельные текстовые блоки с координатами.

    Возвращает список ``{"text", "rect": [x1,y1,x2,y2], "conf"}`` в
    координатах экрана — по ним окно переводчика ставит перевод прямо
    поверх исходного текста.
    """
    setup = _tesseract_setup()
    if setup is None or img is None:
        return []
    exe, data_dir, installed = setup
    wanted = langs or ["rus", "eng", "hye"]
    lang_arg = "+".join(
        code for code in ("rus", "eng", "hye") if code in installed and code in wanted
    )
    if not lang_arg:
        return []
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG")
    png = buf.getvalue()
    no_window: dict[str, Any] = {}
    if _WINDOWS:
        no_window["creationflags"] = 0x08000000
    try:
        result = subprocess.run(
            [
                exe,
                "stdin",
                "stdout",
                "-l",
                lang_arg,
                "--tessdata-dir",
                data_dir,
                "--psm",
                "11",
                "-c",
                "tessedit_create_tsv=1",
            ],
            input=png,
            capture_output=True,
            timeout=15,
            **no_window,
        )
    except Exception:  # noqa: BLE001
        return []
    if result.returncode != 0:
        return []
    out = result.stdout.decode("utf-8", "replace")
    groups: dict[
        tuple[int, int], list[tuple[int, int, str, float, int, int, int, int]]
    ] = {}
    for row in out.splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12:
            continue
        word = cols[11].strip()
        if not word or not _word_ok(word):
            continue
        try:
            conf = float(cols[10])
            left, top, width, height = (int(cols[i]) for i in (6, 7, 8, 9))
            block_num, par_num, line_num = int(cols[2]), int(cols[3]), int(cols[4])
        except ValueError:
            continue
        if conf < 45.0:
            continue
        groups.setdefault((block_num, par_num), []).append(
            (line_num, left, word, conf, left, top, width, height)
        )
    ox, oy = int(origin[0]), int(origin[1])
    blocks: list[dict[str, Any]] = []
    for words in groups.values():
        words.sort(key=lambda w: (w[0], w[1]))
        line_words: list[str] = []
        lines: list[list[str]] = [line_words]
        last_line = words[0][0]
        for item in words:
            if item[0] != last_line:
                last_line = item[0]
                line_words = []
                lines.append(line_words)
            line_words.append(item[2])
        text = _clean("\n".join(" ".join(ln) for ln in lines if ln))
        if not _text_ok(text):
            continue
        conf = sum(w[3] for w in words) / len(words)
        if conf < 50.0:
            continue
        x1 = min(w[4] for w in words)
        y1 = min(w[5] for w in words)
        x2 = max(w[4] + w[6] for w in words)
        y2 = max(w[5] + w[7] for w in words)
        if x2 - x1 < 10 or y2 - y1 < 8:
            continue
        blocks.append(
            {
                "text": text.replace("\n", " ").strip(),
                "rect": [
                    max(0, x1 + ox - 2),
                    max(0, y1 + oy - 2),
                    x2 + ox + 2,
                    y2 + oy + 2,
                ],
                "conf": round(conf, 1),
            }
        )
    blocks.sort(key=lambda b: (b["rect"][1], b["rect"][0]))
    return blocks[:max_blocks]


def image_signature(img: Any) -> bytes | None:
    """Маленький отпечаток снимка: по нему видно, изменилось ли окно."""
    try:
        return img.convert("L").resize((96, 60)).tobytes()
    except Exception:  # noqa: BLE001
        return None


def window_blocks(
    hwnd: int | None = None, langs: list[str] | None = None
) -> list[dict[str, Any]]:
    """Текстовые блоки окна под курсором (или заданного окна)."""
    blocks: list[dict[str, Any]] = []
    if not _WINDOWS:
        return blocks
    if hwnd is None:
        hwnd = hwnd_at_cursor()
    grabbed = grab_window_image(int(hwnd or 0))
    if grabbed is None:
        return blocks
    img, origin = grabbed
    return blocks_from_window_image(img, origin, langs=langs)


def window_blocks_and_sig(
    hwnd: int | None = None, langs: list[str] | None = None
) -> tuple[list[dict[str, Any]], bytes | None]:
    """Блоки окна и отпечаток снимка (чтобы окно не OCR-ило то же дважды)."""
    if not _WINDOWS:
        return [], None
    if hwnd is None:
        hwnd = hwnd_at_cursor()
    grabbed = grab_window_image(int(hwnd or 0))
    if grabbed is None:
        return [], None
    img, origin = grabbed
    return blocks_from_window_image(img, origin, langs=langs), image_signature(img)


__all__ = [
    "blocks_from_window_image",
    "blue_selection_bbox",
    "grab_window_image",
    "hwnd_at_cursor",
    "image_signature",
    "selected_text",
    "window_blocks",
    "window_blocks_and_sig",
    "window_text",
]
