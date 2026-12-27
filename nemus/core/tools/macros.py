"""Инструмент макросов: последовательности ввода с таймингами.

Зачем отдельный инструмент: раньше «проехать по трассе» приходилось писать
скрипт на pyautogui через run_python. Модель при этом не видела, куда уходит
ввод, не могла зажать клавишу без сна в коде, а после ошибки клавиша могла
остаться зажатой. Здесь макрос — это данные (список шагов), а не код: шаги
выполняются одним вызовом, тайминги явные, фокус окна указывается первой
строкой, а все зажатые клавиши отпускаются в `finally`.
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import Any

from nemus.core.tools import screen
from nemus.core.tools.base import RiskLevel, Tool, ToolResult

#: сколько шагов разрешаем в одном макросе
MAX_STEPS = 200
#: сколько раз повторять макрос
MAX_REPEAT = 50
#: общий дедлайн макроса (секунды), чтобы «вечный» макрос не занял процесс
MAX_DURATION = 300.0
#: клавиши pyautogui — строчные имена вида 'w', 'shift', 'space'
_KEY_RE = re.compile(r"^[a-z0-9_]+$")
#: имя макроса: буквы/цифры/пробел/дефис/подчёркивание, без слэшей и точек
_NAME_RE = re.compile(r"^[\w \-]{1,60}$", re.UNICODE)


def _load_pyautogui() -> Any:
    """Подключается лениво и отдельной функцией — так тесты подменяют ввод."""
    import pyautogui

    return pyautogui


def _stop_requested() -> bool:
    try:
        from nemus.core import shortcut_actions

        return shortcut_actions.stop_requested()
    except Exception:  # noqa: BLE001
        return False


def _sleep(seconds: float) -> None:
    """Спит короткими шагами: стоп-кран прерывает макрос сразу."""
    deadline = time.monotonic() + max(0.0, float(seconds or 0.0))
    while True:
        if _stop_requested():
            raise RuntimeError("остановлено пользователем")
        left = deadline - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(0.05, left))


class RunMacroTool(Tool):
    name = "run_macro"
    description = (
        "Макросы: клавиши, клики и паузы одним вызовом — удержания, повторы, "
        "маршруты, без run_python.\n"
        "action: 'run' (по умолчанию — steps или name), 'save' (steps под "
        "name), 'list', 'show' (шаги name), 'delete'; правка = show → save.\n"
        "Шаги steps, у каждого 'do': {'do':'focus','window':'Roblox'}; "
        "{'do':'key','keys':['w','shift'],'hold':2}; {'do':'press','key':"
        "'space'}; {'do':'sleep','seconds':1}; {'do':'click','x':800,'y':450}; "
        "{'do':'move','x':800,'y':450}; {'do':'scroll','amount':-3}; "
        "{'do':'type','text':'привет'}. repeat (до 50), interval (0.2 с), "
        "window (focus для всего макроса). Клавиши отпускаются в конце даже "
        "при сбое; удачный маршрут сохраняй."
    )
    parameters = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["run", "save", "list", "show", "delete"],
                "description": "Что сделать (по умолчанию 'run').",
            },
            "name": {
                "type": "string",
                "description": "Имя макроса (для save и run).",
            },
            "steps": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Шаги — объекты с 'do' (формат в описании).",
            },
            "repeat": {
                "type": "integer",
                "description": "Повторов всего (до 50, по умолчанию 1).",
            },
            "interval": {
                "type": "number",
                "description": "Пауза между повторами, с (0.2).",
            },
            "window": {
                "type": "string",
                "description": "Часть заголовка окна — focus перед макросом.",
            },
            "description": {
                "type": "string",
                "description": "Описание макроса для save.",
            },
        },
        "required": [],
    }
    risk = RiskLevel.DANGEROUS

    #: подставляется фабрикой — рабочая папка (макросы хранятся в workspace/macros)
    workspace: str | Path = "data/workspace"

    # ------------------------------------------------------------- вход
    def execute(
        self,
        action: str = "run",
        name: str = "",
        steps: list[dict[str, Any]] | None = None,
        repeat: int | None = None,
        interval: float = 0.2,
        window: str = "",
        description: str = "",
        **_: object,
    ) -> ToolResult:
        action = (action or "run").strip().lower()
        if action == "list":
            return self._list()
        if action == "save":
            return self._save(name, steps, repeat, window, description)
        if action == "show":
            return self._show(name)
        if action == "delete":
            return self._delete(name)
        if action not in {"run", "play"}:
            return ToolResult.failure(
                f"Неизвестное действие «{action}». Доступно: run, save, list, "
                "show, delete."
            )

        saved: dict[str, Any] = {}
        if name.strip():
            loaded = self._load(name)
            if isinstance(loaded, ToolResult):
                return loaded
            saved = loaded
        if not steps:
            steps = saved.get("steps") or []
        if not steps:
            return ToolResult.failure(
                "Нужны steps (список шагов) или name сохранённого макроса."
            )
        if repeat is None:
            repeat = int(saved.get("repeat") or 1)
        if not window:
            window = str(saved.get("window") or "")

        try:
            normalized = self._normalize_steps(steps)
        except ValueError as exc:
            return ToolResult.failure(f"Макрос не запущен: {exc}")
        return self._run(normalized, name, repeat, interval, window)

    # ------------------------------------------------------------- выполнение
    def _run(
        self,
        steps: list[dict[str, Any]],
        name: str,
        repeat: int,
        interval: float,
        window: str,
    ) -> ToolResult:
        try:
            pg = _load_pyautogui()
        except Exception as exc:  # noqa: BLE001
            return ToolResult.failure(f"pyautogui недоступен: {exc}")

        try:
            repeat = max(1, min(int(repeat or 1), MAX_REPEAT))
        except (TypeError, ValueError):
            repeat = 1
        try:
            interval = max(0.0, min(float(interval or 0), 30.0))
        except (TypeError, ValueError):
            interval = 0.2

        estimate = self._estimate_duration(steps) * repeat
        if estimate > MAX_DURATION:
            return ToolResult.failure(
                f"Слишком длинный макрос: ~{estimate:.0f} с при пределе "
                f"{MAX_DURATION:.0f} с. Уменьши hold/repeat или разбей на части."
            )

        title = f"«{name}»" if name.strip() else "без имени"
        if name.strip():
            self._remember(name)
        active_before = screen._active_window_title()
        if window.strip():
            focused = self._focus(window)
            if focused is not None:
                return focused
            active_before = screen._active_window_title()

        pressed: list[str] = []
        started = time.monotonic()
        step_no = 0
        try:
            for loop in range(repeat):
                for index, step in enumerate(steps, 1):
                    step_no = index
                    if _stop_requested():
                        raise RuntimeError("остановлено пользователем")
                    if time.monotonic() - started > MAX_DURATION:
                        return ToolResult.failure(
                            f"Макрос {title} остановлен: превышен предел "
                            f"{MAX_DURATION:.0f} с на шаге {index}."
                        )
                    self._apply(pg, step, pressed)
                if interval and loop + 1 < repeat:
                    _sleep(interval)
        except Exception as exc:  # noqa: BLE001
            return ToolResult.failure(
                f"Макрос {title} сорвался на шаге {step_no} "
                f"({steps[step_no - 1]['do']}): {exc}. Зажатые клавиши отпущены."
            )
        finally:
            # Клавиша не должна «залипнуть»: иначе машина поедет сама.
            for key in reversed(pressed):
                try:
                    pg.keyUp(key)
                except Exception:  # noqa: BLE001
                    pass
            pressed.clear()

        elapsed = time.monotonic() - started
        return ToolResult.success(
            f"Макрос {title}: {len(steps)} шагов × {repeat}, выполнено за "
            f"{elapsed:.1f} с. Активное окно: «{screen._active_window_title()}».",
            data={
                "steps": len(steps),
                "repeat": repeat,
                "elapsed": round(elapsed, 2),
                "active_before": active_before,
            },
        )

    def _apply(self, pg: Any, step: dict[str, Any], pressed: list[str]) -> None:
        do = step["do"]
        if do == "sleep":
            _sleep(step["seconds"])
            return
        if do == "key":
            keys = step["keys"]
            for key in keys:
                pg.keyDown(key)
                pressed.append(key)
            _sleep(step["hold"])
            for key in reversed(keys):
                pg.keyUp(key)
                if key in pressed:
                    pressed.remove(key)
            return
        if do == "focus":
            result = self._focus(step["window"])
            if result is not None:
                raise RuntimeError(result.content)
            return
        if do == "click":
            pg.click(
                x=step["x"],
                y=step["y"],
                clicks=step["clicks"],
                interval=0.12,
                button=step["button"],
            )
            return
        if do == "move":
            pg.moveTo(step["x"], step["y"], duration=0.15)
            return
        if do == "scroll":
            if step.get("x") is not None and step.get("y") is not None:
                pg.moveTo(step["x"], step["y"], duration=0.1)
            pg.scroll(step["amount"])
            return
        if do == "type":
            text = step["text"]
            if text.isascii():
                pg.write(text, interval=0.02)
                return
            if not screen.paste_text(pg, text):
                raise RuntimeError("буфер обмена недоступен — текст не введён")
            return
        raise RuntimeError(f"неизвестный шаг «{do}»")

    def _focus(self, window: str) -> ToolResult | None:
        """Выводит окно вперёд. None — успех, ToolResult — ошибка."""

        found = screen._find_window(window)
        if found is None:
            return ToolResult.failure(
                f"Окно с заголовком, содержащим «{window}», не найдено. "
                "Посмотри control_screen(action='windows')."
            )
        ok, active = screen._focus_window(found["hwnd"])
        if not ok:
            return ToolResult.failure(
                f"Не удалось вывести окно «{found['title']}» на передний план — "
                f"активно «{active}»."
            )
        return None

    # ------------------------------------------------------------- разбор шагов
    def _normalize_steps(self, steps: Any) -> list[dict[str, Any]]:
        if not isinstance(steps, list) or not steps:
            raise ValueError("steps пуст: нужен список шагов")
        if len(steps) > MAX_STEPS:
            raise ValueError(f"шагов больше {MAX_STEPS} — разбей макрос на части")
        return [self._normalize_step(raw, index) for index, raw in enumerate(steps, 1)]

    def _normalize_step(self, raw: Any, index: int) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise ValueError(f"шаг {index}: ожидается объект, а не {type(raw).__name__}")
        do = str(raw.get("do") or raw.get("action") or "").strip().lower()
        if not do:
            raise ValueError(f"шаг {index}: не указано do (key / sleep / click / …)")

        if do in {"key", "press", "keys", "hold"}:
            keys = self._keys(raw.get("keys") or raw.get("key"), index)
            default = 0.1 if do in {"key", "hold"} else 0.05
            hold = self._number(raw.get("hold", raw.get("duration")), default, index)
            return {"do": "key", "keys": keys, "hold": max(0.01, min(hold, 30.0))}

        if do in {"sleep", "wait", "delay"}:
            seconds = self._number(
                raw.get("seconds", raw.get("duration", raw.get("wait"))), 0.0, index
            )
            if seconds <= 0:
                raise ValueError(f"шаг {index}: sleep без seconds (> 0)")
            return {"do": "sleep", "seconds": min(seconds, 60.0)}

        if do == "focus":
            window = str(raw.get("window") or raw.get("title") or "").strip()
            if not window:
                raise ValueError(f"шаг {index}: focus без window (часть заголовка)")
            return {"do": "focus", "window": window}

        if do in {"click", "double_click", "right_click"}:
            x = self._int(raw.get("x"), index, "x")
            y = self._int(raw.get("y"), index, "y")
            button = str(raw.get("button") or ("right" if do == "right_click" else "left"))
            if button not in {"left", "right", "middle"}:
                raise ValueError(f"шаг {index}: кнопка мыши «{button}» неизвестна")
            clicks = 2 if do == "double_click" else max(1, self._int(raw.get("clicks") or 1, index, "clicks"))
            return {"do": "click", "x": x, "y": y, "button": button, "clicks": clicks}

        if do == "move":
            return {
                "do": "move",
                "x": self._int(raw.get("x"), index, "x"),
                "y": self._int(raw.get("y"), index, "y"),
            }

        if do == "scroll":
            amount = self._int(raw.get("amount"), index, "amount")
            if amount == 0:
                raise ValueError(f"шаг {index}: scroll без amount (ненулевой)")
            step: dict[str, Any] = {"do": "scroll", "amount": amount}
            if raw.get("x") is not None and raw.get("y") is not None:
                step["x"] = self._int(raw.get("x"), index, "x")
                step["y"] = self._int(raw.get("y"), index, "y")
            return step

        if do == "type":
            text = str(raw.get("text") or "")
            if not text:
                raise ValueError(f"шаг {index}: type без text")
            return {"do": "type", "text": text}

        raise ValueError(
            f"шаг {index}: неизвестное действие «{do}» "
            "(key, press, sleep, focus, click, move, scroll, type)"
        )

    def _keys(self, value: Any, index: int) -> list[str]:
        if isinstance(value, str):
            keys = [k for k in value.replace("+", " ").split() if k]
        elif isinstance(value, list):
            keys = [str(k).strip() for k in value if str(k).strip()]
        else:
            keys = []
        if not keys:
            raise ValueError(f"шаг {index}: key/keys пуст")
        lowered = [key.lower() for key in keys]
        bad = [key for key in lowered if not _KEY_RE.match(key)]
        if bad:
            raise ValueError(
                f"шаг {index}: клавиши {bad} записаны неверно — нужны имена "
                "pyautogui: 'w', 'a', 'shift', 'space', 'left', 'ctrl'"
            )
        return lowered

    @staticmethod
    def _number(value: Any, default: float, index: int) -> float:
        if value is None:
            return default
        try:
            return float(value)
        except (TypeError, ValueError):
            raise ValueError(f"шаг {index}: ожидается число, получено {value!r}") from None

    @staticmethod
    def _int(value: Any, index: int, field: str) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            raise ValueError(f"шаг {index}: {field} должен быть числом") from None

    @staticmethod
    def _estimate_duration(steps: list[dict[str, Any]]) -> float:
        total = 0.0
        for step in steps:
            if step["do"] == "key":
                total += step["hold"]
            elif step["do"] == "sleep":
                total += step["seconds"]
            else:
                total += 0.15
        return total

    # ------------------------------------------------------------- хранение
    def _macro_dir(self) -> Path:
        base = Path(self.workspace).expanduser()
        try:
            base = base.resolve()
        except OSError:
            pass
        folder = base / "macros"
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def _path(self, name: str) -> Path:
        return self._macro_dir() / f"{name.strip()}.json"

    def _remember(self, name: str) -> None:
        """Запоминает последний запущенный/сохранённый макрос для хоткея повтора."""
        name = (name or "").strip()
        if not name:
            return
        try:
            base = self._macro_dir().parent
            (base / "last_macro.txt").write_text(name, encoding="utf-8")
        except OSError:
            pass

    def _save(
        self,
        name: str,
        steps: Any,
        repeat: int | None,
        window: str,
        description: str,
    ) -> ToolResult:
        name = (name or "").strip()
        if not name:
            return ToolResult.failure("Для save нужно name — как назвать макрос.")
        if not _NAME_RE.match(name) or name in {".", ".."}:
            return ToolResult.failure(
                "Имя макроса может содержать буквы, цифры, пробел, дефис и "
                "подчёркивание (до 60 символов), без слэшей и точек."
            )
        try:
            normalized = self._normalize_steps(steps)
        except ValueError as exc:
            return ToolResult.failure(f"Макрос не сохранён: {exc}")
        try:
            repeat = max(1, min(int(repeat or 1), MAX_REPEAT))
        except (TypeError, ValueError):
            repeat = 1
        payload = {
            "name": name,
            "description": (description or "").strip(),
            "steps": normalized,
            "repeat": repeat,
            "window": (window or "").strip(),
        }
        path = self._path(name)
        try:
            path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError as exc:
            return ToolResult.failure(f"Не удалось сохранить макрос: {exc}")
        self._remember(name)
        return ToolResult.success(
            f"Макрос «{name}» сохранён: {len(normalized)} шагов, повтор {repeat}. "
            f"Запуск: action='run', name='{name}'.",
            data={"path": str(path), "steps": len(normalized)},
        )

    def _load(self, name: str) -> dict[str, Any] | ToolResult:
        name = (name or "").strip()
        path = self._path(name)
        if not path.is_file():
            saved = self._names()
            hint = f" Сохранены: {', '.join(saved)}." if saved else ""
            return ToolResult.failure(f"Макрос «{name}» не найден.{hint}")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return ToolResult.failure(f"Макрос «{name}» не читается: {exc}")
        if not isinstance(payload, dict) or not isinstance(payload.get("steps"), list):
            return ToolResult.failure(f"Файл макроса «{name}» повреждён — сохрани заново.")
        return payload

    def _names(self) -> list[str]:
        try:
            return sorted(path.stem for path in self._macro_dir().glob("*.json"))
        except OSError:
            return []

    def _show(self, name: str) -> ToolResult:
        name = (name or "").strip()
        if not name:
            return ToolResult.failure("Для show нужно name — какой макрос показать.")
        payload = self._load(name)
        if isinstance(payload, ToolResult):
            return payload
        steps = [step for step in payload.get("steps") or [] if isinstance(step, dict)]
        lines = [
            f"Макрос «{name}»: {len(steps)} шагов × {payload.get('repeat') or 1}",
        ]
        if payload.get("description"):
            lines[0] += f" — {payload['description']}"
        if payload.get("window"):
            lines[0] += f" (окно: {payload['window']})"
        lines.extend(self._window_warnings(payload))
        for index, step in enumerate(steps, 1):
            lines.append(f"{index}. {self._describe_step(step)}")
        lines.append(
            "Чтобы поправить: возьми steps ниже, измени нужные шаги и сохрани "
            f"через action='save', name='{name}' (перезапишет)."
        )
        lines.append(
            "steps: " + json.dumps(steps, ensure_ascii=False, separators=(",", ":"))
        )
        return ToolResult.success("\n".join(lines), data=payload)

    @staticmethod
    def _describe_step(step: dict[str, Any]) -> str:
        """Один шаг макроса человеческим языком."""
        do = step.get("do")
        if do == "key":
            keys = "+".join(step.get("keys") or [])
            return f"key {keys} — держать {step.get('hold', 0):g} с"
        if do == "sleep":
            return f"пауза {step.get('seconds', 0):g} с"
        if do == "focus":
            return f"focus → окно «{step.get('window')}»"
        if do == "click":
            return (
                f"клик ({step.get('x')}, {step.get('y')}) "
                f"{step.get('button', 'left')} ×{step.get('clicks', 1)}"
            )
        if do == "move":
            return f"курсор → ({step.get('x')}, {step.get('y')})"
        if do == "scroll":
            return f"прокрутка {step.get('amount')}"
        if do == "type":
            text = str(step.get("text") or "")
            short = text if len(text) <= 40 else text[:40] + "…"
            return f"набрать «{short}»"
        return json.dumps(step, ensure_ascii=False)

    def _window_warnings(self, payload: dict[str, Any]) -> list[str]:
        """Предупреждает, если окна, которое ищет макрос, сейчас нет на экране."""
        if sys.platform != "win32":
            return []
        targets: list[str] = []
        window = str(payload.get("window") or "").strip()
        if window:
            targets.append(window)
        for step in payload.get("steps") or []:
            if not isinstance(step, dict) or step.get("do") != "focus":
                continue
            target = str(step.get("window") or "").strip()
            if target and target not in targets:
                targets.append(target)
        warnings: list[str] = []
        for target in targets:
            try:
                found = screen._find_window(target)
            except Exception:  # noqa: BLE001 — проверка не должна ронять список
                return []
            if found is None:
                warnings.append(
                    f"⚠️ окно «{target}» не найдено — макрос не запустится "
                    "(остановится на шаге focus)"
                )
        return warnings

    def _delete(self, name: str) -> ToolResult:
        name = (name or "").strip()
        if not name:
            return ToolResult.failure("Для delete нужно name — какой макрос удалить.")
        if not _NAME_RE.match(name) or name in {".", ".."}:
            return ToolResult.failure(
                "Имя макроса может содержать буквы, цифры, пробел, дефис и "
                "подчёркивание (до 60 символов), без слэшей и точек."
            )
        path = self._path(name)
        if not path.is_file():
            saved = self._names()
            hint = f" Сохранены: {', '.join(saved)}." if saved else ""
            return ToolResult.failure(f"Макрос «{name}» не найден.{hint}")
        try:
            path.unlink()
        except OSError as exc:
            return ToolResult.failure(f"Не удалось удалить макрос: {exc}")
        return ToolResult.success(f"Макрос «{name}» удалён (файл {path.name}).")

    def _list(self) -> ToolResult:
        names = self._names()
        if not names:
            return ToolResult.success(
                "Сохранённых макросов пока нет. Сделай action='save' с name и steps."
            )
        lines: list[str] = []
        for name in names:
            try:
                payload = json.loads(self._path(name).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                lines.append(f"• {name} — файл повреждён")
                continue
            steps = payload.get("steps") or []
            repeat = payload.get("repeat") or 1
            note = payload.get("description") or ""
            lines.append(
                f"• {name} — {len(steps)} шагов × {repeat}"
                + (f": {note}" if note else "")
            )
            lines.extend(f"  {warning}" for warning in self._window_warnings(payload))
        return ToolResult.success(
            "Сохранённые макросы:\n"
            + "\n".join(lines)
            + "\nЗапуск: action='run', name='…'. Шаги для правки: action='show', "
            "name='…'. Удалить: action='delete', name='…'."
        )


def macro_tools() -> list[Tool]:
    return [RunMacroTool()]
