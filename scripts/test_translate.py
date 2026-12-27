"""Проверки переводчика без сети и без реального экрана.

Запуск::

    QT_QPA_PLATFORM=offscreen python scripts/test_translate.py
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nemus.core import live_translate, opus_mt, translator  # noqa: E402


def _wait(app, cond, timeout: float = 3.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(cond())


def test_placeholder_protection() -> None:
    text = (
        r"Open C:\Games\save.json and /usr/bin/run --force, "
        r"see https://example.com/a and %APPDATA%\my_file.py"
    )
    masked, tokens = translator._protect(text)
    assert "__KEEP_0__" in masked, masked
    assert "C:\\Games\\save.json" not in masked
    assert "%APPDATA%" not in masked
    assert "--force" not in masked
    again = translator._restore(masked.replace("__KEEP_", "__keep_"), tokens)
    for token in tokens:
        assert token in again, (token, again)
    # потерянный маркер определяется в refine
    assert translator._protect("press Settings")[1] == []


def test_opus_placeholders_and_targets() -> None:
    assert opus_mt._pair_for("Hello", "ru") == "en-ru"
    assert opus_mt._pair_for("Привет", "en") == "ru-en"
    assert opus_mt._pair_for("Բարև", "ru") == ""
    assert translator.pick_target("Բարև") == "ru"
    assert translator.pick_target("Привет") == "en"
    assert translator.pick_target("Hello") == "ru"
    if (ROOT / "data/models/opus-mt/en-ru/model.bin").is_file():
        out = opus_mt.translate_pair(
            r"Open C:\Games\save.json and press %APPDATA%", "ru"
        )
        assert out, "OPUS не перевёл"
        assert r"C:\Games\save.json" in out, out
        assert "%APPDATA%" in out, out


def test_strict_mode_split() -> None:
    calls = {"ocr": 0, "publish": 0, "blocks": 0}

    class _GM:
        @staticmethod
        def is_active() -> bool:
            return True

    class _OCR:
        @staticmethod
        def hwnd_at_cursor() -> int:
            return 1

        @staticmethod
        def window_blocks_and_sig(hwnd, langs=None):
            calls["ocr"] += 1
            return ([{"text": "Settings", "rect": [10, 10, 100, 30]}], b"x")

    old_selected = translator.selected_or_clipboard_text
    old_ocr = sys.modules.get("nemus.core.ocr")
    old_gm = sys.modules.get("nemus.core.game_mode")
    old_pub = live_translate.publish
    old_pub_blocks = live_translate.publish_blocks
    try:
        sys.modules["nemus.core.ocr"] = _OCR
        sys.modules["nemus.core.game_mode"] = _GM
        live_translate.publish = lambda *a, **k: calls.__setitem__(
            "publish", calls["publish"] + 1
        )
        live_translate.publish_blocks = lambda *a, **k: calls.__setitem__(
            "blocks", calls["blocks"] + 1
        )
        # есть выделение — OCR окна не запускается
        translator.selected_or_clipboard_text = lambda: "Hello"
        assert translator.translate_selection_or_window("auto") is True
        assert calls == {"ocr": 0, "publish": 1, "blocks": 0}, calls
        # пустое выделение — только блоки окна
        translator.selected_or_clipboard_text = lambda: ""
        assert translator.translate_selection_or_window("auto") is True
        assert calls == {"ocr": 1, "publish": 1, "blocks": 1}, calls
    finally:
        translator.selected_or_clipboard_text = old_selected
        live_translate.publish = old_pub
        live_translate.publish_blocks = old_pub_blocks
        if old_ocr is not None:
            sys.modules["nemus.core.ocr"] = old_ocr
        else:
            sys.modules.pop("nemus.core.ocr", None)
        if old_gm is not None:
            sys.modules["nemus.core.game_mode"] = old_gm
        else:
            sys.modules.pop("nemus.core.game_mode", None)


def _test_gui() -> None:
    from PySide6.QtWidgets import QApplication

    from nemus.gui import translator as gui
    from nemus.gui.translator import GameOverlayManager, _Popup

    app = QApplication.instance() or QApplication([])

    old_translate = translator.translate
    old_refine = translator.refine_translation
    old_can = translator.can_refine
    translator.translate = lambda text, target="auto": (
        f"[{target}] {text}",
        "en" if target == "ru" else "ru",
    )
    translator.refine_translation = (
        lambda source, draft, lang, budget=12.0, style="normal": (
            f"REFINED-{style}: {draft}"
        )
    )
    translator.can_refine = lambda text: True
    popup = _Popup("", "auto", live=True)
    popup._live_timer.stop()
    popup._outside_timer.stop()
    popup._refresh_timer.stop()
    card = popup.card
    try:
        # один экземпляр карточки переиспользуется
        card.show_text("Hello", "auto")
        assert _wait(app, lambda: card._done)
        first_widget = card
        assert "Hello" in card._draft
        card.show_text("Second text", "auto")
        assert card is first_widget
        assert _wait(app, lambda: card._done)
        assert "Second text" in card._draft

        # устаревший request_id не перезаписывает карточку
        old_gen = card.current_request() - 1
        card.apply_draft("STALE", "ru", old_gen)
        card.apply_refined("STALE REFINED", old_gen)
        assert "STALE" not in card._draft
        assert "STALE" not in card._final

        # карточка одна, высота ограничена, скролл есть
        area = QApplication.primaryScreen().availableGeometry()
        assert card.maximumHeight() <= int(area.height() * 0.45) + 1
        long_text = "Long sentence. " * 80
        card.show_text(long_text, "auto")
        assert _wait(app, lambda: card._done)
        assert card.scroll.maximumHeight() > 0

        # смена языка не закрывает карточку и переводит заново
        card.show_text("Hello", "auto")
        assert _wait(app, lambda: card._done)
        card._choose_lang("en")
        assert card.isVisible()
        assert card._target == "en"
        assert _wait(app, lambda: card._done and "[en]" in card._draft)

        # копируется только перевод
        QApplication.clipboard().setText("")
        card._copy()
        assert QApplication.clipboard().text() == card._final, (
            QApplication.clipboard().text(),
            card._final,
        )

        # уточнение подменяет текст в том же виджете
        assert _wait(app, lambda: card._refined)
        assert card._final.startswith("REFINED-normal:")

        # смена стиля запускает новое уточнение с тем же request_id-контролем
        card._choose_style("short")
        assert _wait(app, lambda: card._final.startswith("REFINED-short:"))
        card._choose_style("slang")
        assert _wait(app, lambda: card._final.startswith("REFINED-slang:"))

        # слой блоков: merge пересечений >30% и diff/очистка
        merged = gui.merge_blocks(
            [
                {"text": "A", "rect": [0, 0, 100, 20]},
                {"text": "B", "rect": [10, 0, 100, 20]},
                {"text": "C", "rect": [0, 100, 100, 120]},
            ]
        )
        assert len(merged) == 2, merged
        assert "A" in merged[0]["text"] and "B" in merged[0]["text"]

        manager = GameOverlayManager()
        seen: list[tuple[str, str]] = []
        manager.needTranslate.connect(lambda k, t: seen.append((k, t)))
        manager.sync(
            [
                {"text": "One", "rect": [10, 10, 110, 30]},
                {"text": "Two", "rect": [10, 60, 110, 80]},
            ]
        )
        assert len(manager) == 2 and len(seen) == 2
        first = next(i for i in manager.items() if i["key"] == "one")
        old_widget = first["widget"]
        manager.sync(
            [
                {"text": "One", "rect": [11, 10, 111, 30]},
            ]
        )
        assert len(manager) == 1
        only = manager.items()[0]
        assert only["widget"] is old_widget, "виджет пересоздан при сдвиге"
        manager.clear()
        assert len(manager) == 0

        # режимы разделены: блоки прячут карточку, новый текст чистит оверлей
        card.show_text("Hello", "auto")
        assert card.isVisible()
        popup._show_blocks(
            [{"text": "Settings", "rect": [10, 10, 110, 30]}], 0, None
        )
        assert not card.isVisible()
        assert len(popup.overlay) == 1
        popup.card.show_text("Hello again", "auto")
        popup._stop_blocks()
        assert len(popup.overlay) == 0
        popup.card.dismiss()
        assert not card.isVisible()
    finally:
        popup.shutdown()
        translator.translate = old_translate
        translator.refine_translation = old_refine
        translator.can_refine = old_can


def main() -> int:
    tests = [
        ("защита плейсхолдеров", test_placeholder_protection),
        ("OPUS-MT и цели", test_opus_placeholders_and_targets),
        ("разделение режимов", test_strict_mode_split),
        ("GUI оффлайн", _test_gui),
    ]
    failed = 0
    for name, func in tests:
        try:
            func()
            print(f"OK  {name}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {exc}")
            import traceback

            traceback.print_exc()
    print("failed:", failed)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
