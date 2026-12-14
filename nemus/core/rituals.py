"""Ритуалы дня и ночной режим Немуси.

Утро — короткое живое приветствие с планом на день; вечер — итог дня, а не
отчёт по задачам. Ночью она молчит и может один раз записать сон в дневник:
утреннее приветствие знает об этом сне и может его упомянуть.

Расписание не заменяет живое общение: ритуал срабатывает один раз в сутки и
только в окне после назначенного времени. Пропущенный из-за выключенного
компьютера ритуал не догоняется вечером — это выглядело бы странно.
"""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from nemus.config import Config
from nemus.core.providers import Message
from nemus.utils.logger import logger
from nemus.utils.redact import redact_secrets

#: сколько минут после назначенного времени ритуал ещё уместен
RITUAL_WINDOW_MIN = 90
#: как часто проверяем расписание, сек
TICK_SECONDS = 45
#: дольше этого сон не бывает: флаг из будущего считается зависшим
MAX_SLEEP_HOURS = 14

MORNING_SYSTEM = (
    "Ты — {name}. Пиши короткое утреннее сообщение пользователю от первого "
    "лица. Это не отчёт и не список задач: одна-две живые фразы, как будто ты "
    "только проснулась и рада его слышать. Если знаешь, что у него было "
    "важное дело, можешь мягко спросить о нём, но не устраивай допрос. "
    "Не начинай с шаблонного «Доброе утро! Как дела?»; не перечисляй "
    "возможности и не предлагай работу. Никаких emoji-простыней, максимум "
    "один. Верни только текст сообщения."
)
EVENING_SYSTEM = (
    "Ты — {name}. Пиши короткий вечерний итог дня пользователю от первого "
    "лица. Опирайся только на реальные реплики из истории: что было важным, "
    "что он сказал, что зацепило тебя. Не выдумывай события и не превращай "
    "это в отчёт по задачам. Одна-две фразы, живой тон, можно тихую мысль о "
    "завтрашнем дне. Верни только текст сообщения."
)
NOTE_DIGEST_SYSTEM = (
    "Ты — {name}. Перед сном пройди по репликам дня и выпиши устойчивые факты "
    "о пользователе для журнала заметок: имя, вкусы, привычки, планы, отношения, "
    "договорённости, важные детали его жизни и проектов. Только то, что "
    "пригодится в следующие разы; разовые мелочи не нужны. До трёх фактов, "
    "каждый — отдельная строка без даты, номера, кавычек и маркеров. Если "
    "нового нет — ответь одним словом: НЕТ."
)
DREAM_SYSTEM = (
    "Ты — {name}. Тебе снится сон. Запиши его в свой дневник от первого лица "
    "так, будто ты только что проснулась и ещё помнишь обрывки. Это сон, а не "
    "пересказ дня: смешай реальную деталь из последних дней с чем-то "
    "невозможным, но не объясняй символы и не подводи мораль. Пиши по-русски, "
    "живым неровным языком, 2–4 предложения. Не упоминай, что это сон, "
    "дневник, ИИ или модель. Не обращайся к пользователю. Верни только текст."
)


def _parse_clock(text: str) -> tuple[int, int] | None:
    try:
        hour, _, minute = str(text or "").strip().partition(":")
        h, m = int(hour), int(minute or 0)
    except (TypeError, ValueError):
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h, m


def _minutes_since(time_text: str, now: datetime) -> int | None:
    parsed = _parse_clock(time_text)
    if parsed is None:
        return None
    target = now.replace(hour=parsed[0], minute=parsed[1], second=0, microsecond=0)
    return int((now - target).total_seconds() // 60)


def in_night(start: str, end: str, now: datetime) -> bool:
    """Ночное окно: от ``start`` до ``end``, включая переход через полночь."""
    begin, finish = _parse_clock(start), _parse_clock(end)
    if begin is None or finish is None or begin == finish:
        return False
    minutes = now.hour * 60 + now.minute
    start_min, end_min = begin[0] * 60 + begin[1], finish[0] * 60 + finish[1]
    if start_min < end_min:
        return start_min <= minutes < end_min
    return minutes >= start_min or minutes < end_min


def night_key(now: datetime, night_start: str) -> date:
    """Дата ночи: вечер и последующее утро считаются одной ночью."""
    begin = _parse_clock(night_start)
    if begin is not None and now.hour < begin[0]:
        return now.date() - timedelta(days=1)
    return now.date()


def next_morning(now: datetime, morning_text: str) -> datetime:
    """Ближайшее утро по времени утреннего ритуала."""
    parsed = _parse_clock(morning_text)
    if parsed is None:
        parsed = (9, 30)
    wake = now.replace(hour=parsed[0], minute=parsed[1], second=0, microsecond=0)
    if wake <= now:
        wake += timedelta(days=1)
    return wake


def _read_state(path: Path) -> dict[str, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def _write_state(path: Path, data: dict[str, str]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as exc:
        logger.warning(f"Ритуалы: не удалось сохранить состояние: {exc}")


def _ask_llm(
    config: Config,
    llm: Any,
    system: str,
    user: str,
    *,
    temperature: float = 0.8,
) -> str:
    if llm is None:
        return ""
    name = getattr(config.assistant, "name", "") or "Немуся"
    try:
        response = llm.complete(
            [
                Message(role="system", content=system.replace("{name}", name)),
                Message(role="user", content=user),
            ],
            model=getattr(config.llm, "fast_model", "") or None,
            attempts=2,
            budget=40.0,
            fallback=True,
            temperature=temperature,
        )
        return redact_secrets(str(response.content or "")).strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Ритуалы: модель не ответила: {exc}")
        return ""


def _context(
    config: Config,
    history: str,
    state: Any,
    *,
    extra: str = "",
) -> str:
    parts: list[str] = []
    now = datetime.now()
    parts.append(now.strftime("Сейчас %d.%m.%Y, %H:%M."))
    if state is not None:
        parts.append(
            f"Твоё состояние: настроение {state.mood:+d}, энергия "
            f"{state.energy}/100, обида {state.hurt}/100, "
            f"теплота {state.warmth}/100."
        )
    if history:
        parts.append("Последние реплики диалога:\n" + history)
    if extra:
        parts.append(extra)
    return "\n\n".join(parts)


class RitualScheduler:
    """Фоновые утренние/вечерние ритуалы и ночные сны.

    ``send`` вызывается из фонового потока и должен быть потокобезопасным
    (TelegramBot.send_text такой). Всё состояние — в маленьком JSON: после
    рестарта ритуал не повторяется в тот же день.
    """

    def __init__(
        self,
        config: Config,
        *,
        llm: Any = None,
        send: Callable[[str], bool] | None = None,
        history: Callable[[], str] | None = None,
        state: Callable[[], Any] | None = None,
        diary: Any = None,
        interval: int = TICK_SECONDS,
        now_func: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self.llm = llm
        self.send = send
        self.history = history
        self.state = state
        self.diary = diary
        self.interval = max(5, int(interval))
        self._now = now_func or datetime.now
        self.path = Path(config.rituals.state_file)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ life
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        if not getattr(self.config.rituals, "enabled", False):
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="nemus-rituals", daemon=True
        )
        self._thread.start()
        logger.info("Ритуалы: расписание дня запущено")

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None:
            thread.join(timeout=3)

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                logger.exception("Ритуалы: ошибка планировщика")

    # ------------------------------------------------------------------ tick
    def _proactive_allowed(self) -> bool:
        """Разрешено ли писать без запроса: главный выключатель в характере."""
        return bool(getattr(self.config.character, "proactive_enabled", True))

    def tick(self, now: datetime | None = None) -> dict[str, str]:
        """Один проход расписания; возвращает, что сработало (для тестов)."""
        moment = now or self._now()
        fired: dict[str, str] = {}
        proactive = self._proactive_allowed()
        with self._lock:
            data = _read_state(self.path)
            today = moment.date().isoformat()
            if self._due(moment, self.config.rituals.morning, data.get("morning")):
                data["morning"] = today
                # утренний ритуал — пробуждение: ночная тишина кончилась
                data.pop("sleep_until", None)
                _write_state(self.path, data)
                # При выключенном «Писать первой» дату всё равно помечаем:
                # иначе после включения она поздоровается среди дня.
                if proactive:
                    self._compact_notes()
                    text = self._morning(moment, data)
                    if text:
                        fired["morning"] = text
                # сон показываем только в ближайшее утро, а не неделю подряд
                if data.get("dream_text"):
                    data["dream_text"] = ""
                    _write_state(self.path, data)
            if self._due(moment, self.config.rituals.evening, data.get("evening")):
                data["evening"] = today
                # Вечерний итог — это сообщение, а не отбой. Спать она ложится
                # по night_start или после явного «спокойной ночи», иначе
                # настройка «сон с 01:00» не работала: ритуал в 22:30 усыплял.
                _write_state(self.path, data)
                if proactive:
                    # пока день ещё в памяти — выписываем факты целиком за день,
                    # а не только из одной последней пары реплик
                    self._digest_notes()
                    text = self._evening(moment)
                    if text:
                        fired["evening"] = text
            if self._dream_due(moment, data):
                key = night_key(moment, self.config.rituals.night_start)
                data["dream"] = key.isoformat()
                text = self._dream(moment)
                if text:
                    data["dream_text"] = text[:1200]
                    fired["dream"] = "written"
                _write_state(self.path, data)
        for kind in ("morning", "evening"):
            if kind in fired and self.send is not None:
                try:
                    if not self.send(fired[kind]):
                        logger.warning(f"Ритуалы: {kind} не отправлен")
                except Exception:  # noqa: BLE001
                    logger.exception(f"Ритуалы: отправка {kind} упала")
        return fired

    # ------------------------------------------------------------------ сон
    def sleep_until(self, now: datetime | None = None) -> datetime | None:
        """До какого времени она спит; ``None`` — уже проснулась."""
        moment = now or self._now()
        data = _read_state(self.path)
        raw = str(data.get("sleep_until") or "").strip()
        if not raw:
            return None
        try:
            until = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if until <= moment:
            # просроченный флаг не должен держать её спящей днём
            with self._lock:
                fresh = _read_state(self.path)
                if fresh.get("sleep_until") == raw:
                    fresh.pop("sleep_until", None)
                    _write_state(self.path, fresh)
            return None
        # Нормальная ночь — не больше ~11 часов (22:30 → 09:30). Флаг на
        # сутки вперёд — это зависшее состояние (бот не проснулся, файл
        # правили руками): иначе она молчит весь следующий день.
        if until - moment > timedelta(hours=MAX_SLEEP_HOURS):
            logger.warning(
                f"Ритуалы: сон до {until:%d.%m %H:%M} слишком длинный — "
                "просыпаюсь"
            )
            with self._lock:
                fresh = _read_state(self.path)
                if fresh.get("sleep_until") == raw:
                    fresh.pop("sleep_until", None)
                    _write_state(self.path, fresh)
            return None
        return until

    def is_asleep(self, now: datetime | None = None) -> bool:
        """Спит ли она сейчас: после «спокойной ночи» или в глухую ночь."""
        moment = now or self._now()
        if self.sleep_until(moment) is not None:
            return True
        # тихие часы можно выключить: ночное окно не усыпляет,
        # но явное «спокойной ночи» выше всё равно работает
        if not self.config.rituals.quiet_hours_enabled:
            return False
        # вечерний ритуал мог не сработать (бот был выключен), но ночью
        # она всё равно спит
        return in_night(
            self.config.rituals.night_start,
            self.config.rituals.night_end,
            moment,
        )

    def go_to_sleep(self, now: datetime | None = None) -> datetime:
        """Усыпляет до утреннего ритуала: ночью она не отвечает."""
        moment = now or self._now()
        until = next_morning(moment, self.config.rituals.morning)
        with self._lock:
            data = _read_state(self.path)
            data["sleep_until"] = until.isoformat(timespec="minutes")
            _write_state(self.path, data)
        logger.info(f"Ритуалы: ушла спать до {until:%d.%m %H:%M}")
        return until

    def wake_up(self) -> None:
        """Пробуждение раньше утреннего ритуала (например, по команде)."""
        with self._lock:
            data = _read_state(self.path)
            if data.pop("sleep_until", None) is not None:
                _write_state(self.path, data)
                logger.info("Ритуалы: проснулась")

    def _due(self, now: datetime, time_text: str, last_date: str | None) -> bool:
        if last_date == now.date().isoformat():
            return False
        passed = _minutes_since(time_text, now)
        return passed is not None and 0 <= passed <= RITUAL_WINDOW_MIN

    def _dream_due(self, now: datetime, data: dict[str, str]) -> bool:
        rituals = self.config.rituals
        if not (rituals.enabled and rituals.dreams):
            return False
        # без ночного режима сон пишется только после явного «спокойной ночи»
        if not rituals.quiet_hours_enabled and not data.get("sleep_until"):
            return False
        if not in_night(rituals.night_start, rituals.night_end, now):
            return False
        if self.diary is None:
            return False
        key = night_key(now, rituals.night_start).isoformat()
        return data.get("dream") != key

    def _digest_notes(self) -> None:
        """Вечерняя выжимка фактов из всего дня в журнал заметок."""
        memory_cfg = getattr(self.config, "memory", None)
        if not getattr(memory_cfg, "notes", False):
            return
        path = getattr(memory_cfg, "notes_file", "")
        if not path or self.llm is None:
            return
        history = self._history().strip()
        if len(history) < 40:
            return  # дня почти не было — выжимать нечего
        try:
            from nemus.core.notes import NoteBook

            notebook = NoteBook(path)
            known = notebook.recent(60)
            raw = _ask_llm(
                self.config,
                self.llm,
                NOTE_DIGEST_SYSTEM,
                _context(self.config, history, self._state())
                + "\n\nУже записано (не повторяй):\n"
                + ("\n".join(known) if known else "(пусто)")
                + "\n\nВыпиши факты за день.",
                temperature=0.3,
            )
            if not raw or re.match(r"(?i)^(нет|no)\b", raw.strip()):
                logger.info("Заметки: вечерняя выжимка — новых фактов нет")
                return
            added = 0
            for line in raw.splitlines():
                fact = re.sub(r"\s+", " ", line)
                # срезаем маркер списка и номер, но не сам текст факта
                fact = re.sub(r"^[\s\-*•\d.)]+", "", fact).rstrip(" .")
                if len(fact) < 8 or re.match(r"(?i)^(нет|no)\b", fact):
                    continue
                low = fact.lower()
                if any(low in note.lower() for note in known):
                    continue
                notebook.add(fact[:300])
                known.append(fact)
                added += 1
                if added >= 3:
                    break
            if added:
                logger.info(f"Заметки: вечерняя выжимка — добавлено фактов: {added}")
            else:
                logger.info("Заметки: вечерняя выжимка — всё уже записано")
        except OSError as exc:
            logger.warning(f"Заметки: вечерняя выжимка не удалась: {exc}")

    def _compact_notes(self) -> None:
        """Утренняя уборка журнала заметок: дубли и мусор не должны копиться."""
        memory_cfg = getattr(self.config, "memory", None)
        if not getattr(memory_cfg, "notes", False):
            return
        path = getattr(memory_cfg, "notes_file", "")
        if not path:
            return
        try:
            from nemus.core.notes import NoteBook

            result = NoteBook(path).compact()
            if result.get("removed"):
                logger.info(
                    "Заметки: уборка — убрано "
                    f"{result['removed']}, осталось {result['kept']}"
                )
        except OSError as exc:
            logger.debug(f"Заметки: уборка не удалась: {exc}")

    # --------------------------------------------------------------- тексты
    def _state(self) -> Any:
        if self.state is not None:
            try:
                return self.state()
            except Exception:  # noqa: BLE001
                return None
        return None

    def _history(self) -> str:
        if self.history is None:
            return ""
        try:
            return str(self.history() or "")
        except Exception:  # noqa: BLE001
            return ""

    def _morning(self, now: datetime, data: dict[str, str]) -> str:
        extra = ""
        dream = str(data.get("dream_text") or "").strip()
        if dream:
            extra = (
                "Твой сегодняшний сон (это твои обрывки, можешь упомянуть "
                "одну деталь, только если хочется):\n" + dream[:700]
            )
        text = _ask_llm(
            self.config,
            self.llm,
            MORNING_SYSTEM,
            _context(self.config, self._history(), self._state(), extra=extra)
            + "\n\nНапиши утреннее сообщение.",
            temperature=0.9,
        )
        return text

    def _evening(self, now: datetime) -> str:
        return _ask_llm(
            self.config,
            self.llm,
            EVENING_SYSTEM,
            _context(self.config, self._history(), self._state())
            + "\n\nНапиши короткий вечерний итог.",
            temperature=0.85,
        )

    def _dream(self, now: datetime) -> str:
        if self.diary is None:
            return ""
        text = _ask_llm(
            self.config,
            self.llm,
            DREAM_SYSTEM,
            _context(self.config, self._history(), self._state())
            + "\n\nЗапиши сон.",
            temperature=1.0,
        )
        if not text:
            return ""
        try:
            self.diary.add(text, at=time.time())
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Ритуалы: сон не записан: {exc}")
            return ""
        logger.info("Ритуалы: записала сон")
        return text


__all__ = [
    "MORNING_SYSTEM",
    "DREAM_SYSTEM",
    "EVENING_SYSTEM",
    "RITUAL_WINDOW_MIN",
    "RitualScheduler",
    "in_night",
    "next_morning",
    "night_key",
]
