"""Тест обновлений, раскладки данных и диагностики сборки.

Проверяется то, что легко сломать и трудно заметить: сравнение версий,
разбор ответа GitHub, аккуратная раскладка без перезаписи конфига и отчёт
диагностики, который не падает без сети/модулей.

Запуск:  venv\\Scripts\\python.exe scripts\\test_updates.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import nemus.core.updates as updates  # noqa: E402
from nemus.core.bootstrap import STATE_NAME, ensure_layout  # noqa: E402
from nemus.core.diagnostics import build_report, has_zone_identifier  # noqa: E402


def test_version_compare() -> None:
    assert updates.parse_version("v1.2.3") == (1, 2, 3)
    assert updates.parse_version("0.10.0-beta") == (0, 10, 0)
    assert updates.is_newer("0.10.0", "0.9.9"), "0.10 должен быть новее 0.9"
    assert updates.is_newer("1.0", "0.99.99")
    assert not updates.is_newer("0.2.0", "0.2.0")
    assert not updates.is_newer("мусор", "0.2.0")
    print("ok  версии сравниваются по числам, а не по строкам")


def test_release_parsing() -> None:
    payload = {
        "tag_name": "v0.3.0",
        "html_url": "https://github.com/Narek-D8v/Nemesis-desktop/releases/tag/v0.3.0",
        "body": "Что нового: обновления",
        "published_at": "2026-12-01T10:00:00Z",
        "assets": [
            {"name": "README.txt", "browser_download_url": "https://example/readme"},
            {"name": "Nemesis-Windows.zip", "browser_download_url": "https://example/zip"},
        ],
    }

    class _Response:
        def __enter__(self) -> "_Response":
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(payload).encode("utf-8")

    with patch.object(updates.urllib.request, "urlopen", return_value=_Response()):
        result = updates.check_for_update(current="0.2.0")
    assert result.ok and result.newer, result
    assert result.release is not None
    assert result.release.version == "0.3.0"
    assert result.release.asset_name == "Nemesis-Windows.zip", result.release
    assert "0.3.0" in result.summary() and "0.2.0" in result.summary()
    print("ok  релиз GitHub разбирается: версия, ссылка, архив")


def test_release_errors_are_human() -> None:
    error = urllib.error.HTTPError(
        updates.API_URL, 403, "rate limited", hdrs=None, fp=None  # type: ignore[arg-type]
    )
    with patch.object(updates.urllib.request, "urlopen", side_effect=error):
        result = updates.check_for_update()
    assert not result.ok and not result.newer
    assert "GitHub" in result.error and "частоту" in result.error, result.error

    with patch.object(updates.urllib.request, "urlopen", side_effect=OSError("no net")):
        offline = updates.check_for_update()
    assert not offline.ok and "нет связи" in offline.error, offline.error
    assert "Не удалось проверить" in offline.summary()
    print("ok  ошибки сети и лимита GitHub объясняются словами")


def test_layout_first_run_and_update() -> None:
    root = Path(tempfile.mkdtemp(prefix="nemus_layout_"))
    sample = root / "config" / "config.example.yaml"
    sample.parent.mkdir(parents=True, exist_ok=True)
    sample.write_text("llm:\n  default_model: test/model\n", encoding="utf-8")

    first = ensure_layout(root, frozen_only=False)
    assert first.first_run, first
    config = root / "config" / "config.yaml"
    assert config.is_file(), "первый запуск должен создать config.yaml"
    assert (root / "data" / "workspace").is_dir()
    assert (root / ".agents" / "skills").is_dir()
    state = json.loads((root / "data" / STATE_NAME).read_text(encoding="utf-8"))
    assert state["app_version"], state

    # пользователь поправил конфиг и данные — обновление ничего не затирает
    config.write_text("llm:\n  default_model: mine/model\n", encoding="utf-8")
    user_note = root / "data" / "notes.md"
    user_note.write_text("мои заметки", encoding="utf-8")
    state_path = root / "data" / STATE_NAME
    state_path.write_text(
        json.dumps({"app_version": "0.0.1", "first_install": "2026-01-01"}),
        encoding="utf-8",
    )

    second = ensure_layout(root, frozen_only=False)
    assert not second.first_run
    assert second.previous_version == "0.0.1", second
    assert "mine/model" in config.read_text(encoding="utf-8"), "config.yaml перезаписан"
    assert user_note.read_text(encoding="utf-8") == "мои заметки"
    assert "обновление" in " ".join(second.notes), second.notes
    print("ok  раскладка создаёт файлы один раз и не трогает данные при обновлении")


def test_layout_skips_dev() -> None:
    root = Path(tempfile.mkdtemp(prefix="nemus_layout_dev_"))
    result = ensure_layout(root)
    assert not result.changed(), result
    assert not (root / "data").exists(), "из исходников папки не создаются"
    print("ok  запуск из исходников не трогает рабочие папки")


def test_diagnostics_report() -> None:
    root = Path(tempfile.mkdtemp(prefix="nemus_diag_"))
    (root / "data").mkdir()
    config = SimpleNamespace(
        modules=SimpleNamespace(enabled=True, dir=str(root / "modules"), items={}),
    )
    report = build_report(config, root=root, fast=True)
    text = report.render()
    assert "Немуся v" in text, text
    assert "Итог:" in text, text
    assert report.count("fail") <= 1, text
    assert not has_zone_identifier(root / "data"), "обычный файл не заблокирован"
    print("ok  отчёт диагностики собирается без сети и модулей")


def main() -> int:
    test_version_compare()
    test_release_parsing()
    test_release_errors_are_human()
    test_layout_first_run_and_update()
    test_layout_skips_dev()
    test_diagnostics_report()
    print("\nUPDATE/DIAGNOSTICS TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
