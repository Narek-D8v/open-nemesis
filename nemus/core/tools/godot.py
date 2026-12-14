"""Инструмент Godot: платформер по описанию, проверка и запуск проекта.

Ручная генерация ``.tscn`` у модели регулярно выходила невидимой: спрайты
собирались из ``PlaceholderTexture2D`` — служебной пустой заглушки, поэтому
игра запускалась в пустом окне. Здесь сцена строится из ``ColorRect``:
проект видно сразу, а ``check`` ловит ошибки скриптов до показа окна.

Уровень не жёсткий шаблон: ``create`` принимает описание словами и/или
точный ``spec`` — тему и цвета, размер мира, физику и список платформ.
Без явного плана уровень собирается процедурно под сложность из описания,
но с гарантией проходимости: разрывы и ступени не выше прыжка.
"""

from __future__ import annotations

import glob
import os
import random
import re
import shutil
import subprocess
import time
import zlib
from pathlib import Path

from nemus.config import PROJECT_ROOT
from nemus.core.tools.base import RiskLevel, Tool, ToolResult
from nemus.core.tools.shell import run_capture

_PROJECT = """\
; Engine configuration file.
config_version=5

[application]

config/name="{name}"
run/main_scene="res://main.tscn"
config/features=PackedStringArray("4.2", "GL Compatibility")

[display]

window/size/viewport_width=960
window/size/viewport_height=540
window/stretch/mode="canvas_items"

[rendering]

renderer/rendering_method="gl_compatibility"
renderer/rendering_method.mobile="gl_compatibility"
environment/defaults/default_clear_color=Color({clear})
{physics}
"""

_PLAYER_TEMPLATE = """\
extends CharacterBody2D

const SPEED := @SPEED@
const JUMP_VELOCITY := @JUMP@
const COYOTE_TIME := 0.12
const JUMP_BUFFER := 0.12
const SPAWN := Vector2(@SPAWN_X@, @SPAWN_Y@)
const FALL_LIMIT := @FALL_LIMIT@

var _coyote := 0.0
var _buffer := 0.0


func _physics_process(delta: float) -> void:
\tif position.y > FALL_LIMIT:
\t\tposition = SPAWN
\t\tvelocity = Vector2.ZERO
\t\t_buffer = 0.0
\t\t_coyote = 0.0
\tif is_on_floor():
\t\t_coyote = COYOTE_TIME
\telse:
\t\t_coyote = maxf(_coyote - delta, 0.0)
\tif Input.is_action_just_pressed("ui_accept"):
\t\t_buffer = JUMP_BUFFER
\telse:
\t\t_buffer = maxf(_buffer - delta, 0.0)
\tif _buffer > 0.0 and _coyote > 0.0:
\t\tvelocity.y = JUMP_VELOCITY
\t\t_buffer = 0.0
\t\t_coyote = 0.0
\tif not is_on_floor():
\t\tvelocity.y += float(
\t\t\tProjectSettings.get_setting("physics/2d/default_gravity")
\t\t) * delta
\tvar direction := Input.get_axis("ui_left", "ui_right")
\tif direction:
\t\tvelocity.x = direction * SPEED
\telse:
\t\tvelocity.x = move_toward(velocity.x, 0, SPEED)
\tmove_and_slide()
"""

_FLOOR_HEIGHT = 40.0
_GROUND_Y = 580.0

# Тема -> (фон, пол, игрок, платформы). Значения уже в 0..1 для Color().
_PALETTES: dict[str, tuple[str, tuple[float, float, float], ...]] = {
    "default": (
        "тёмная",
        (0.09, 0.11, 0.16),
        (0.35, 0.62, 0.42),
        (1.0, 0.78, 0.35),
        (0.45, 0.75, 0.55),
    ),
    "forest": (
        "лес",
        (0.06, 0.12, 0.09),
        (0.27, 0.50, 0.30),
        (0.95, 0.75, 0.30),
        (0.38, 0.66, 0.40),
    ),
    "night": (
        "ночь",
        (0.04, 0.06, 0.14),
        (0.22, 0.28, 0.48),
        (0.95, 0.85, 0.55),
        (0.32, 0.42, 0.66),
    ),
    "neon": (
        "неон",
        (0.08, 0.02, 0.14),
        (0.20, 0.75, 0.85),
        (1.0, 0.30, 0.75),
        (0.55, 0.35, 0.95),
    ),
    "ice": (
        "лёд",
        (0.10, 0.16, 0.24),
        (0.65, 0.85, 0.95),
        (0.30, 0.55, 0.85),
        (0.75, 0.92, 1.0),
    ),
    "desert": (
        "пустыня",
        (0.20, 0.14, 0.09),
        (0.85, 0.66, 0.35),
        (0.95, 0.40, 0.25),
        (0.95, 0.80, 0.50),
    ),
    "lava": (
        "лава",
        (0.12, 0.03, 0.03),
        (0.75, 0.25, 0.12),
        (1.0, 0.85, 0.35),
        (0.95, 0.45, 0.15),
    ),
    "candy": (
        "сладости",
        (0.18, 0.08, 0.16),
        (0.95, 0.55, 0.75),
        (1.0, 0.90, 0.45),
        (1.0, 0.70, 0.85),
    ),
    "water": (
        "подводный мир",
        (0.03, 0.10, 0.17),
        (0.20, 0.55, 0.60),
        (0.95, 0.80, 0.40),
        (0.30, 0.70, 0.72),
    ),
}

_THEME_WORDS: dict[str, tuple[str, ...]] = {
    "forest": ("лес", "дерев", "природ", "трав", "джунгл", "зелен", "парк"),
    "night": ("ночь", "ночн", "луна", "звезд", "космос", "темн", "сумерк"),
    "neon": ("неон", "кибер", "cyber", "ретро", "пурпур", "synth", "вегас"),
    "ice": ("лёд", "лед", "снег", "снеж", "зим", "мороз", "холод", "арктик"),
    "desert": ("пустын", "песок", "песч", "жар", "солнц", "дюн"),
    "lava": ("лава", "огон", "огн", "ад", "вулкан", "пламя"),
    "candy": ("конфет", "сладк", "розов", "candy", "пряник"),
    "water": ("вод", "подвод", "океан", "мор", "риф"),
}

_COUNT_WORDS = {
    "один": 1,
    "одну": 1,
    "две": 2,
    "два": 2,
    "три": 3,
    "четыре": 4,
    "пять": 5,
    "шесть": 6,
    "семь": 7,
    "восемь": 8,
    "девять": 9,
    "десять": 10,
}


def _num(value: float) -> str:
    """Компактная запись числа для .tscn (960, а не 960.0)."""
    return f"{value:g}"


def _color_key(rgb: tuple[float, float, float]) -> str:
    return ", ".join(f"{channel:.2f}" for channel in rgb) + ", 1"


def _detect_theme(text: str) -> str:
    """Тема по самому раннему упоминанию: «снежный лес» — лёд, «ночной лес» — ночь."""
    low = text.lower()
    best: tuple[int, str] | None = None
    for theme, words in _THEME_WORDS.items():
        hits = [low.find(word) for word in words if word in low]
        if not hits:
            continue
        position = min(hits)
        if best is None or position < best[0]:
            best = (position, theme)
    return best[1] if best else "default"


def _difficulty(text: str) -> str:
    low = text.lower()
    if any(word in low for word in ("слож", "хард", "hard", "испытан", "жёст")):
        return "hard"
    if any(word in low for word in ("легк", "прост", "easy", "спокой", "прогулк")):
        return "easy"
    return "normal"


def _platform_count(text: str, difficulty: str) -> int:
    low = text.lower()
    match = re.search(r"(\d+)\s*(?:платформ|уровн|препятств)", low)
    if match:
        return max(2, min(24, int(match.group(1))))
    for word, number in _COUNT_WORDS.items():
        if re.search(rf"\b{word}\s*(?:платформ|уровн|препятств)", low):
            return number
    return {"easy": 4, "normal": 7, "hard": 10}[difficulty]


def _generate_platforms(text: str, difficulty: str) -> tuple[list[tuple[float, float, float, float]], float]:
    """Процедурный уровень: пол с разрывами и платформы над ним.

    Разрывы и высоты ограничены так, чтобы их брал обычный прыжок
    (``JUMP_VELOCITY`` 560 при gravity 980 — подъём ~160 px, полёт ~1.1 с).
    """
    seed = zlib.crc32(text.lower().encode("utf-8")) or 1
    rnd = random.Random(seed)
    easy = difficulty == "easy"
    hard = difficulty == "hard"
    gap_low, gap_high = (105, 145) if easy else (180, 225) if hard else (135, 185)
    seg_low, seg_high = (660, 840) if easy else (450, 600) if hard else (520, 700)
    tier_ys = (455.0, 355.0, 265.0) if hard else (450.0, 350.0)
    target = _platform_count(text, difficulty)

    platforms: list[tuple[float, float, float, float]] = []
    floating = 0
    x = 0.0
    first = True
    while True:
        width = (760.0 if first else rnd.uniform(seg_low, seg_high))
        start, end = x, x + width
        platforms.append((x + width / 2, _GROUND_Y, width, _FLOOR_HEIGHT))
        remaining = target - floating
        if remaining <= 0:
            chain = 0
        elif first:
            chain = 1
        else:
            chain = min(remaining, rnd.randint(2, 3))
        px = rnd.uniform(start + 90.0, end - 90.0)
        for level in range(chain):
            p_width = rnd.uniform(140.0, 200.0)
            px = min(
                max(px, start + p_width / 2 + 50.0),
                end - p_width / 2 - 50.0,
            )
            tier = tier_ys[min(level, len(tier_ys) - 1)]
            platforms.append((px, tier, p_width, 24.0))
            floating += 1
            # Следующая ступень рядом: и по высоте, и по горизонтали
            # в пределах прыжка, иначе верхние платформы недостижимы.
            px += rnd.uniform(-130.0, 130.0)
        first = False
        x = end + rnd.uniform(gap_low, gap_high)
        if floating >= target and x > 1900.0:
            break
        if floating >= target:
            continue
        if x > 9000.0:  # noqa: PLR2004 - предохранитель от бесконечного уровня
            break
    return platforms, x + 240.0


def _spec_platforms(raw: object) -> list[tuple[float, float, float, float]]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("spec.platforms должен быть непустым списком.")
    platforms: list[tuple[float, float, float, float]] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Платформа №{index} должна быть объектом с x, y, width, height.")
        try:
            x = float(item["x"])
            y = float(item["y"])
            width = float(item.get("width", 180))
            height = float(item.get("height", 24))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                f"У платформы №{index} нужны числа x, y, width (height по желанию)."
            ) from exc
        if width < 20 or height < 8:
            raise ValueError(f"Платформа №{index}: ширина ≥ 20 и высота ≥ 8.")
        platforms.append((x, y, width, height))
    return platforms


def _spec_color(raw: object) -> tuple[float, float, float]:
    if not isinstance(raw, (list, tuple)) or len(raw) < 3:
        raise ValueError("Цвет задаётся списком из трёх чисел 0..1.")
    try:
        rgb = tuple(float(channel) for channel in raw[:3])
    except (TypeError, ValueError) as exc:
        raise ValueError("Цвет задаётся тремя числами 0..1.") from exc
    return tuple(min(1.0, max(0.0, channel)) for channel in rgb)  # type: ignore[return-value]


def _build_scene(
    platforms: list[tuple[float, float, float, float]],
    palette: tuple[tuple[float, float, float], ...],
    world_width: float,
    world_height: float,
    spawn: tuple[float, float],
) -> str:
    background, ground, player, accent = palette
    shapes: list[str] = []
    nodes: list[str] = []
    for index, (x, y, width, height) in enumerate(platforms):
        shape_id = f"RectangleShape2D_platform{index}"
        color = ground if height >= 30 else accent
        shapes.append(
            f'[sub_resource type="RectangleShape2D" id="{shape_id}"]\n'
            f"size = Vector2({_num(width)}, {_num(height)})\n"
        )
        nodes.append(
            f'[node name="Platform{index}" type="StaticBody2D" parent="."]\n'
            f"position = Vector2({_num(x)}, {_num(y)})\n\n"
            f'[node name="CollisionShape2D" type="CollisionShape2D" '
            f'parent="Platform{index}"]\n'
            f'shape = SubResource("{shape_id}")\n\n'
            f'[node name="Visual" type="ColorRect" parent="Platform{index}"]\n'
            f"offset_left = {-width / 2:.1f}\n"
            f"offset_top = {-height / 2:.1f}\n"
            f"offset_right = {width / 2:.1f}\n"
            f"offset_bottom = {height / 2:.1f}\n"
            f"color = Color({_color_key(color)})\n"
        )
    load_steps = len(platforms) + 3
    header = (
        f'[gd_scene load_steps={load_steps} format=3]\n\n'
        '[ext_resource type="Script" path="res://player.gd" id="1_player"]\n\n'
        '[sub_resource type="RectangleShape2D" id="RectangleShape2D_player"]\n'
        "size = Vector2(40, 48)\n\n"
    )
    body = (
        '[node name="Main" type="Node2D"]\n\n'
        '[node name="Background" type="ColorRect" parent="."]\n'
        f"offset_right = {_num(world_width)}.0\n"
        f"offset_bottom = {_num(world_height)}.0\n"
        f"color = Color({_color_key(background)})\n\n"
        + "".join(f"{chunk}\n" for chunk in nodes)
        + '[node name="Player" type="CharacterBody2D" parent="."]\n'
        f"position = Vector2({_num(spawn[0])}, {_num(spawn[1])})\n"
        'script = ExtResource("1_player")\n\n'
        '[node name="CollisionShape2D" type="CollisionShape2D" parent="Player"]\n'
        'shape = SubResource("RectangleShape2D_player")\n\n'
        '[node name="Visual" type="ColorRect" parent="Player"]\n'
        "offset_left = -20.0\noffset_top = -24.0\n"
        "offset_right = 20.0\noffset_bottom = 24.0\n"
        f"color = Color({_color_key(player)})\n\n"
        '[node name="Camera2D" type="Camera2D" parent="Player"]\n'
        "position_smoothing_enabled = true\n"
        "position_smoothing_speed = 6.0\n"
        "limit_left = 0\nlimit_top = 0\n"
        f"limit_right = {_num(world_width)}\n"
        f"limit_bottom = {_num(world_height)}\n"
    )
    return header + "".join(f"{chunk}\n" for chunk in shapes) + body


def find_godot() -> str | None:
    """Путь к установленному Godot: PATH, WinGet, стандартные папки."""
    override = os.environ.get("GODOT_BIN", "").strip()
    if override and Path(override).is_file():
        return override
    found = shutil.which("godot")
    if found:
        return found
    local = os.environ.get("LOCALAPPDATA", "")
    program_files = os.environ.get("ProgramFiles", "")
    candidates = [
        os.path.join(
            local,
            "Microsoft",
            "WinGet",
            "Packages",
            "GodotEngine.GodotEngine_*",
            "godot*.exe",
        ),
        os.path.join(local, "Programs", "Godot", "godot*.exe"),
        os.path.join(program_files, "Godot", "godot*.exe"),
        os.path.join(program_files, "Godot Engine", "godot*.exe"),
    ]
    for pattern in candidates:
        for match in sorted(glob.glob(pattern)):
            if "console" in Path(match).name.lower():
                continue
            return match
    return None


class GodotTool(Tool):
    name = "godot"
    description = (
        "Godot Engine на этом компьютере. action='create' — играбельный "
        "2D-платформер по описанию; 'check' — проверить проект и вернуть "
        "ошибки; 'run' — запустить; 'find' — показать установленный Godot. "
        "Для игр — этот инструмент, а не рукописный .tscn: "
        "PlaceholderTexture2D даёт пустое окно."
    )
    parameters = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["create", "check", "run", "find"],
                "description": "Что сделать с проектом.",
            },
            "path": {
                "type": "string",
                "description": (
                    "Папка проекта (для create/check/run). Можно относительно "
                    "корня Немуси, например data/workspace/my_game."
                ),
            },
            "name": {
                "type": "string",
                "description": "Название игры для create (по умолчанию по папке).",
            },
            "description": {
                "type": "string",
                "description": (
                    "Описание игры и уровня словами: жанр, настроение, тема, "
                    "сложность, число платформ. Из него берутся цвета, "
                    "сложность и процедурная планировка."
                ),
            },
            "spec": {
                "type": "object",
                "description": (
                    "Точный план уровня, если описание нужно реализовать "
                    "буквально. Поля: world_width, world_height, gravity, "
                    "speed, jump, spawn [x, y], colors {background, ground, "
                    "player, accent} (RGB 0..1), platforms [{x, y, width, "
                    "height}] — центры и размеры в пикселях. Если platforms "
                    "не заданы, раскладка строится по description."
                ),
            },
        },
        "required": ["action"],
    }
    risk = RiskLevel.MEDIUM

    def execute(
        self,
        action: str = "",
        path: str = "",
        name: str = "",
        description: str = "",
        spec: object = None,
        **_: object,
    ) -> ToolResult:
        action = (action or "").strip().lower()
        if action == "find":
            return self._find()
        if action not in {"create", "check", "run"}:
            return ToolResult.failure(
                "Неизвестное действие. Доступно: create, check, run, find."
            )
        project = self._resolve(path)
        if project is None:
            return ToolResult.failure(
                "Не указана папка проекта. Передай path, например "
                "data/workspace/my_game."
            )
        if action == "create":
            return self._create(project, name, description, spec)
        if not (project / "project.godot").is_file():
            return ToolResult.failure(
                f"В «{project}» нет project.godot — это проект Godot."
            )
        if action == "check":
            return self._check(project)
        return self._run(project)

    @staticmethod
    def _resolve(path: str) -> Path | None:
        raw = (path or "").strip().strip('"')
        if not raw:
            return None
        project = Path(raw)
        if not project.is_absolute():
            project = PROJECT_ROOT / project
        return project.resolve()

    def _find(self) -> ToolResult:
        exe = find_godot()
        if not exe:
            return ToolResult.failure(
                "Godot не найден. Установи его: winget install "
                "GodotEngine.GodotEngine — или укажи путь в GODOT_BIN."
            )
        run = run_capture([exe, "--version"], timeout=30)
        version = (run.stdout or b"").decode("utf-8", "replace").strip()
        return ToolResult.success(
            f"Godot: {exe}\nВерсия: {version or 'не ответил на --version'}",
            data={"path": exe, "version": version},
        )

    def _create(
        self,
        project: Path,
        name: str,
        description: str,
        spec: object,
    ) -> ToolResult:
        text = (description or "").strip()
        plan = spec if isinstance(spec, dict) else {}
        if spec is not None and not isinstance(spec, dict):
            return ToolResult.failure("spec должен быть объектом, а не строкой.")
        theme = _detect_theme(f"{text} {plan.get('theme', '')}")
        theme_name, background, ground, player_color, accent = _PALETTES[theme]
        difficulty = _difficulty(f"{text} {plan.get('difficulty', '')}")

        try:
            if plan.get("platforms"):
                platforms = _spec_platforms(plan["platforms"])
            else:
                platforms, _ = _generate_platforms(text, difficulty)
            colors = plan.get("colors") or {}
            if isinstance(colors, dict):
                background = _spec_color(colors.get("background", background))
                ground = _spec_color(colors.get("ground", ground))
                player_color = _spec_color(colors.get("player", player_color))
                accent = _spec_color(colors.get("accent", accent))
            world_width = float(plan.get("world_width") or 0) or max(
                x + width / 2 for x, _, width, _ in platforms
            ) + 240.0
            world_height = float(plan.get("world_height") or 600)
            gravity = float(plan.get("gravity") or 980)
            speed = float(plan.get("speed") or 320)
            jump = float(plan.get("jump") or 560)
            spawn_raw = plan.get("spawn") or (120.0, _GROUND_Y - 80.0)
            if not isinstance(spawn_raw, (list, tuple)) or len(spawn_raw) < 2:
                raise ValueError("spec.spawn — список из двух чисел [x, y].")
            spawn = (float(spawn_raw[0]), float(spawn_raw[1]))
        except (TypeError, ValueError) as exc:
            return ToolResult.failure(f"Не поняла план уровня: {exc}")

        title = (name or "").strip() or project.name.replace("_", " ").title()
        physics = (
            f"\n[physics]\n\n2d/default_gravity={_num(gravity)}\n"
            if abs(gravity - 980) > 0.5
            else ""
        )
        try:
            project.mkdir(parents=True, exist_ok=True)
            (project / "project.godot").write_text(
                _PROJECT.format(
                    name=title,
                    clear=_color_key(background),
                    physics=physics,
                ),
                encoding="utf-8",
            )
            player = (
                _PLAYER_TEMPLATE.replace("@SPEED@", _num(speed))
                .replace("@JUMP@", _num(-jump))
                .replace("@SPAWN_X@", _num(spawn[0]))
                .replace("@SPAWN_Y@", _num(spawn[1]))
                .replace("@FALL_LIMIT@", _num(world_height + 400))
            )
            (project / "player.gd").write_text(player, encoding="utf-8")
            (project / "main.tscn").write_text(
                _build_scene(
                    platforms,
                    (background, ground, player_color, accent),
                    world_width,
                    world_height,
                    spawn,
                ),
                encoding="utf-8",
            )
        except OSError as exc:
            return ToolResult.failure(f"Не удалось создать проект: {exc}")
        checked = self._check(project)
        if checked.ok:
            floors = sum(1 for *_, height in platforms if height >= 30)
            floating = len(platforms) - floors
            return ToolResult.success(
                f"Проект «{title}» создан: {project}\n"
                f"Тема: {theme_name}; уровень: {floors} участк(ов) пола, "
                f"{floating} платформ(ы); мир {_num(world_width)}×"
                f"{_num(world_height)}; сложность: {difficulty}. "
                "В сцене видимый игрок, пол с разрывами и платформы над ним, "
                "камера плавно следует за игроком; стрелки — ходьба, "
                "пробел — прыжок. Проверка Godot прошла. Теперь запусти его: "
                f"action='run', path='{project.name}'."
            )
        return ToolResult.failure(
            f"Проект создан, но проверка Godot не прошла:\n{checked.content}"
        )

    def _check(self, project: Path) -> ToolResult:
        exe = find_godot()
        if not exe:
            return ToolResult.failure(
                "Godot не найден. Установи его через winget или задай GODOT_BIN."
            )
        run = run_capture(
            [exe, "--headless", "--quit-after", "120", "--path", str(project)],
            cwd=str(project),
            timeout=180,
        )
        out = (run.stdout or b"").decode("utf-8", "replace")
        err = (run.stderr or b"").decode("utf-8", "replace")
        body = "\n".join(part for part in (out.strip(), err.strip()) if part)
        problems = [
            line
            for line in body.splitlines()
            if "SCRIPT ERROR" in line or line.startswith("ERROR:")
        ]
        if run.timed_out:
            return ToolResult.failure(
                f"Godot не завершил проверку за 180 с. Вывод:\n{body[-2000:]}"
            )
        if run.returncode != 0 or problems:
            detail = "\n".join(problems[:8]) or body[-2000:]
            return ToolResult.failure(f"Ошибки проекта:\n{detail}")
        return ToolResult.success(
            "Проверка прошла: сцена загружается, скрипты без ошибок."
        )

    def _run(self, project: Path) -> ToolResult:
        exe = find_godot()
        if not exe:
            return ToolResult.failure(
                "Godot не найден. Установи его через winget или задай GODOT_BIN."
            )
        try:
            proc = subprocess.Popen(  # noqa: S603 - путь проверен find_godot
                [exe, "--path", str(project)],
                cwd=str(project),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        except OSError as exc:
            return ToolResult.failure(f"Не удалось запустить Godot: {exc}")
        time.sleep(3)
        if proc.poll() is not None:
            output = b""
            if proc.stdout is not None:
                output = proc.stdout.read() or b""
            return ToolResult.failure(
                "Игра сразу закрылась (код "
                f"{proc.returncode}):\n{output.decode('utf-8', 'replace')[-1500:]}"
            )
        return ToolResult.success(
            f"Игра запущена в отдельном окне (pid {proc.pid}). Управление: "
            "стрелки — ходьба, пробел — прыжок; камера следует за игроком, "
            "платформы выше — запрыгивай на них. Окно можно закрыть как "
            "обычное приложение."
        )


def godot_tools() -> list[Tool]:
    return [GodotTool()]
