"""Скиллы и системный промпт подхватываются без перезапуска.

Бот живёт сутками: правка SKILL.md или файла промпта должна действовать
на следующем сообщении, а не после рестарта.
"""

from __future__ import annotations

import os
from pathlib import Path

from nemus.core.agent import Agent
from nemus.core.permissions import PermissionManager
from tests.test_scenarios import ScriptedLLM, Turn, make_config, make_registry


def _skill(folder: Path, name: str, description: str) -> None:
    path = folder / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\nИнструкция.\n",
        encoding="utf-8",
    )


def _agent(tmp_path: Path, config) -> Agent:
    return Agent(
        config,
        ScriptedLLM([Turn(content="ок")]),  # type: ignore[arg-type]
        make_registry(tmp_path),
        PermissionManager(config),
        memory=None,
    )


def test_new_skill_appears_without_restart(tmp_path):
    skills_dir = tmp_path / "skills"
    _skill(skills_dir, "alpha-guide", "первый скилл для проверки")
    config = make_config(tmp_path)
    config.skills.enabled = True
    config.skills.dir = str(skills_dir)
    agent = _agent(tmp_path, config)

    agent._refresh_system_prompt("привет")
    assert "alpha-guide" in agent._base_system
    assert "beta-guide" not in agent._base_system

    _skill(skills_dir, "beta-guide", "скилл, добавленный на ходу")
    agent._refresh_system_prompt("привет")
    assert "beta-guide" in agent._base_system


def test_edited_skill_body_is_read_fresh(tmp_path):
    """Текст SKILL.md читается при каждом вызове, а не кешируется навсегда."""
    from nemus.core.skills import load_skills

    skills_dir = tmp_path / "skills"
    _skill(skills_dir, "gamma-guide", "описание")
    skill_file = skills_dir / "gamma-guide" / "SKILL.md"
    skill_file.write_text(
        "---\nname: gamma-guide\ndescription: описание\n---\n\nСтарый текст.\n",
        encoding="utf-8",
    )
    assert "Старый текст" in load_skills(skills_dir, builtin=False)[0].body

    skill_file.write_text(
        "---\nname: gamma-guide\ndescription: описание\n---\n\nНовый текст.\n",
        encoding="utf-8",
    )
    assert "Новый текст" in load_skills(skills_dir, builtin=False)[0].body


def test_prompt_file_is_reread_on_each_request(tmp_path):
    prompt_path = tmp_path / "extra_prompt.md"
    prompt_path.write_text("СТИЛЬ: отвечай одной строкой", encoding="utf-8")
    config = make_config(tmp_path)
    config.assistant.prompt_file = str(prompt_path)
    agent = _agent(tmp_path, config)

    agent._refresh_system_prompt("привет")
    assert "отвечай одной строкой" in agent._base_system

    prompt_path.write_text("СТИЛЬ: отвечай двумя строками", encoding="utf-8")
    stat = prompt_path.stat()
    os.utime(prompt_path, (stat.st_atime + 1, stat.st_mtime + 1))
    agent._refresh_system_prompt("привет")
    assert "отвечай двумя строками" in agent._base_system
    assert "одной строкой" not in agent._base_system


def test_missing_prompt_file_is_ignored(tmp_path):
    config = make_config(tmp_path)
    config.assistant.prompt_file = str(tmp_path / "нет-такого.md")
    agent = _agent(tmp_path, config)
    agent._refresh_system_prompt("привет")
    assert agent._base_system
