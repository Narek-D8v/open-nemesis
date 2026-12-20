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
        "html_url": "https://github.com/Narek-D8v/open-nemesis/releases/tag/v0.3.0",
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


def test_update_source_and_script() -> None:
    root = Path(tempfile.mkdtemp(prefix="nemus_git_"))
    (root / ".git").mkdir()
    (root / "requirements.txt").write_text("", encoding="utf-8")

    calls: list[list[str]] = []

    def fake_run(cmd, cwd, timeout=600.0):
        calls.append(cmd)
        if "rev-parse" in cmd:
            return 0, "true"
        if "pull" in cmd:
            return 0, "Updating\nAlready up to date."
        return 0, ""

    with patch.object(updates, "source_checkout", return_value=True), patch.object(
        updates.shutil, "which", return_value="git"
    ), patch.object(updates, "_run", side_effect=fake_run):
        up_to_date = updates.update_source(root)
    assert up_to_date.ok and not up_to_date.restart_needed, up_to_date

    def fake_pull(cmd, cwd, timeout=600.0):
        if "rev-parse" in cmd:
            return 0, "true"
        if "pull" in cmd:
            return 0, "Fast-forward\n файл | 1 +"
        return 0, ""

    with patch.object(updates.shutil, "which", return_value="git"), patch.object(
        updates, "_run", side_effect=fake_pull
    ):
        updated = updates.update_source(root)
    assert updated.ok and updated.restart_needed, updated

    staging = root / "staging"
    staging.mkdir()
    app_dir = root / "app"
    app_dir.mkdir()
    script = updates._write_update_script(
        staging, app_dir, app_dir / "Nemesis.exe"
    )
    text = script.read_text(encoding="utf-8")
    assert "robocopy" in text and str(staging) in text and str(app_dir) in text
    assert "Nemesis.exe" in text
    print("ok  обновление исходников и скрипт замены exe готовятся")


def test_model_recommendations() -> None:
    from nemus.core.providers.hf_catalog import HFModel
    from nemus.core.providers.hf_recommend import (
        HardwareProfile,
        estimate_params_b,
        filter_by_params,
        recommend_models,
        sort_models,
    )

    assert estimate_params_b("Qwen/Qwen2.5-7B-Instruct-GGUF") == 7.0
    assert estimate_params_b("bartowski/Llama-3.2-1B-Instruct-GGUF") == 1.0
    assert estimate_params_b("some/unknown") == 0.0

    models = [
        HFModel("a/1B-GGUF", downloads=10, likes=2),
        HFModel("b/7B-GGUF", downloads=50, likes=100),
        HFModel("c/14B-GGUF", downloads=5, likes=9),
    ]
    assert [m.repo_id for m in filter_by_params(models, "le2")] == ["a/1B-GGUF"]
    assert [m.repo_id for m in filter_by_params(models, "b6_10")] == ["b/7B-GGUF"]
    assert [m.repo_id for m in filter_by_params(models, "gt10")] == ["c/14B-GGUF"]
    assert sort_models(models, "likes")[0].repo_id == "b/7B-GGUF"
    assert sort_models(models, "downloads")[0].repo_id == "b/7B-GGUF"

    weak = recommend_models(HardwareProfile(ram_gb=8, vram_gb=0), limit=3)
    assert weak and all(item.approx_gb <= 4.0 for item in weak), weak
    strong = recommend_models(HardwareProfile(ram_gb=32, vram_gb=12), limit=2)
    assert strong and max(item.params_b for item in strong) >= 7.0, strong
    print("ok  рекомендации моделей подбираются под железо и фильтры работают")


def main() -> int:
    test_version_compare()
    test_release_parsing()
    test_release_errors_are_human()
    test_layout_first_run_and_update()
    test_layout_skips_dev()
    test_diagnostics_report()
    test_update_source_and_script()
    test_model_recommendations()
    print("\nUPDATE/DIAGNOSTICS TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
