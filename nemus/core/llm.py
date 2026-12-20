"""Клиент LLM: единая точка доступа к провайдерам через LiteLLM.

Поддерживает OpenAI, Anthropic, Google Gemini, OpenRouter, Ollama и
локальные GGUF через llama-cpp-python. Реализует автоматический fallback
между моделями и стриминг.
"""

from __future__ import annotations

import json
import logging
import queue
import re
import threading
import time
from collections.abc import Callable
from collections.abc import Iterator as IteratorABC
from dataclasses import dataclass
from typing import Any, Iterator, Literal

from nemus.config import Config
from nemus.core.providers import (
    LLMResponse,
    Message,
    ProviderError,
    ToolCall,
    provider_kwargs,
)
from nemus.core.providers.llama_cpp import (
    LlamaCppError,
    ensure_llama_cpp_server,
    stop_llama_cpp_server,
)
from nemus.utils.logger import logger
from nemus.utils.redact import redact_payload, redact_secrets

StreamKind = Literal["content", "thought", "reset", "final"]

#: Сколько ждём первый чанк облачного стрима. Провайдер может принять
#: соединение и замолчать (так было 14.12.2026 с Gemini 503): без этого
#: лимита один запрос держал задачу до самого сторожа и фолбэк не начинался.
FIRST_CHUNK_TIMEOUT = 60.0
#: Сколько может молчать уже открытый стрим между чанками, сек
STREAM_IDLE_TIMEOUT = 60.0
#: Локальная модель загружается и считает на CPU долго — ждём дольше
LOCAL_FIRST_CHUNK_TIMEOUT = 300.0


class StalledResponse(RuntimeError):
    """Провайдер не прислал ни чанка за отведённое время.

    Это не временный сбой: повтор той же модели с большой вероятностью тоже
    зависнет, поэтому запрос сразу уходит к следующей модели в цепочке.
    """


#: попыток на локальном провайдере, прежде чем уйти в фолбэк. Для облака
#: в интерактиве действует ``INTERACTIVE_ATTEMPTS``: секундный обрыв связи —
#: не повод менять модель, но и десять минут ожидания недопустимы.
MAX_ATTEMPTS = 11
#: базовая пауза между попытками, сек (растёт с номером попытки)
RETRY_BACKOFF = 1.0
#: во сколько раз растёт пауза с каждой следующей попыткой
BACKOFF_GROWTH = 1.6
#: потолок паузы, сек — ждать одного провайдера дольше бессмысленно
MAX_BACKOFF = 5.0
#: суммарный бюджет времени на один провайдер, сек (от старта провайдера
#: до ухода в фолбэк). Быстрые ретраи (обрывы связи, 503) укладываются
#: в лестницу пауз ~35 с с огромным запасом; потолок нужен, чтобы зависший
#: на таймауте провайдер не держал диалог 11 × 120 с. Заниженный бюджет
#: (180 с) съедался одной медленной попыткой — и 503 уходил в фолбэк
#: без единого повтора, хотя повтор был бы успешен.
TARGET_BUDGET = 600.0
#: интерактивный режим: пользователь ждёт ответ, а не фоновую задачу.
#: Четыре попытки с общим бюджетом 2 минуты покрывают обрывы и 503, но
#: зависший провайдер больше не держит диалог десять минут. Локальная
#: модель — отдельный случай: ей нужен полный бюджет на prefill/генерацию.
INTERACTIVE_ATTEMPTS = 4
#: потолок одного сетевого запроса в интерактивном режиме. 120 с — это
#: ожидание фоновой задачи; для чата четыре таких таймаута подряд уже
#: воспринимаются как зависание.
INTERACTIVE_TIMEOUT = 45.0
#: общий бюджет остаётся запасным предохранителем; реальный потолок
#: задаёт связка «4 попытки × 45 с».
INTERACTIVE_BUDGET = TARGET_BUDGET
#: потолок на весь перебор моделей для одного ответа в чате, сек.
#: 14.12.2026 перебор 3.5-flash → gemma → 3.8 → 3.7 → 3.6-flash шёл больше
#: четырёх минут: каждая модель получала свои попытки и свой бюджет.
#: Пользователь всё это время видел только «мысли» и ни одного ответа.
INTERACTIVE_SWEEP_BUDGET = 150.0
#: сколько не дёргать модель, которая отвергла запрос из-за размера
#: (TPM меньше промпта Немуси). Такой модели хватит и получаса паузы:
#: промпт за это время не уменьшится.
TOO_LARGE_COOLDOWN = 1800.0

#: бесплатный резерв из каталога: одна попытка и короткий таймаут. Здесь
#: важнее быстро дойти до следующей модели, чем выжимать одну: 3.8-flash
#: под нагрузкой может отдавать 503 и задерживать ответ на минуты.
ROTATION_TIMEOUT = 30.0

#: причина ухода в фолбэк:
#: ``limit`` — лимиты исчерпаны (повторять на этом же провайдере бесполезно),
#: ``fatal`` — ошибка, которую повтор не лечит (ключ, модель, контекст),
#: ``transient`` — обрыв связи/таймаут/5xx — здесь повторы и помогают
ErrorKind = Literal["limit", "fatal", "transient"]

#: признаки исчерпанных лимитов в тексте ошибки (после lower())
_LIMIT_MARKERS = (
    "rate limit",
    "ratelimit",
    "rate_limit",
    "too many requests",
    "quota",
    "resource exhausted",
    "usage limit",
)
#: бесплатная модель OpenRouter делит upstream с другими пользователями:
#: такой 429 не лечится нашими повторами — нужен свой ключ или другая модель
_SHARED_POOL_MARKERS = (
    "upstream_provider_shared_pool",
    "add your own provider key",
)
#: 429 — слишком много запросов (число ищем как отдельное слово,
#: иначе «4030 токенов» совпало бы с кодом 403)
_LIMIT_CODE = re.compile(r"\b429\b")
#: лимиты, которые повтором не лечатся: кончились кредиты/деньги
_PERMANENT_LIMIT_MARKERS = (
    "no credits",
    "credit balance",
    "credit_balance_exhausted",
    "insufficient credits",
    "not enough credits",
    "out of credits",
    "insufficient_quota",
    "insufficient quota",
    "billing",
    "payment required",
)
#: подсказка «повторите через N с» (Gemini retryDelay, Retry-After)
_RETRY_AFTER = re.compile(
    r"(?:retry(?:delay|after)?)[^0-9]{0,24}?(\d+(?:\.\d+)?)\s*s", re.IGNORECASE
)
#: точное поле retryDelay важнее фразы «retry in 16h…»: в ней секунды
#: относятся к остатку минут, а дневная квота измеряется часами
_RETRY_DELAY_FIELD = re.compile(
    r"['\"]?retrydelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)\s*s",
    re.IGNORECASE,
)
#: потолок паузы из подсказки провайдера, сек
MAX_RETRY_HINT = 90.0
#: пауза после 429 без точного срока: пять минут переждать дешевле, чем
#: агентские 10/30/60-повторы снова и снова дёргают тот же пул
RATE_LIMIT_COOLDOWN = 300.0
#: потолок паузы по подсказке провайдера (суточная квота может просить ~19 ч)
MAX_COOLDOWN = 24 * 60 * 60
#: признаки неповторяемых ошибок: ключ, прав, модель, окно контекста
_FATAL_MARKERS = (
    "unauthorized",
    "invalid api key",
    "incorrect api key",
    # провайдер без ключа: 11 повторов не добавят кредов, только засыпят лог
    "missing credentials",
    "api_key client option must be set",
    "no api key",
    "authentication",
    "permission denied",
    "forbidden",
    "model not found",
    "context window",
    "context length",
    "prompt is too long",
    # Пустой ответ/стрим: повтор на той же слабой модели обычно даёт то же.
    # Сразу уходим в fallback/следующую модель.
    "empty response",
    "empty stream response",
)
#: 401/403 — неавторизован/доступ запрещён; 402 — нет денег;
#: 419 — протухшая сессия/запрос, повторять бессмысленно (иначе 11 попыток
#: впустую жгут лимиты)
_FATAL_CODE = re.compile(r"\b(?:401|402|403|419)\b")
#: классы исключений litellm, которых повтор не поможет
_FATAL_CLASSES = (
    "authentication",
    "permissiondenied",
    "notfound",
    "badrequest",
    "unprocessable",
    "invalidrequest",
    "contextwindow",
    "prompttoo",
    "contentpolicy",
)

#: сообщения litellm, которые дублируются в консоль на КАЖДЫЙ запрос
_LITELLM_NOISE_MARKERS = (
    # litellm логирует её каждый раз при temperature для Gemini 3+
    "DeprecationWarning: `temperature`, `top_p`, and `top_k`",
)


class _LiteLLMNoiseFilter(logging.Filter):
    """Гасит известный мусор litellm и только его (остальные записи идут)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        return not any(marker in message for marker in _LITELLM_NOISE_MARKERS)


_litellm_ready = False


#: параметры сэмплиинга, которые Gemini 3+ просит убрать из запроса
SAMPLING_KEYS = ("temperature", "top_p", "top_k")


def _import_litellm():
    """Импортирует litellm и один раз убирает его отладочный шум из вывода.

    Без этого на каждый запрос в консоль сыпалось:
    - ``LiteLLM:WARNING: ... DeprecationWarning: temperature ...`` (логгер
      ``LiteLLM`` со своим хендлером);
    - пустая строка + «Give Feedback / Get Help» + «LiteLLM.Info: ...» —
      печатается в stdout на каждую ошибку, пока не поднят ``suppress_debug_info``.
    """
    global _litellm_ready
    import litellm

    if not _litellm_ready:
        _litellm_ready = True
        litellm.suppress_debug_info = True
        logging.getLogger("LiteLLM").addFilter(_LiteLLMNoiseFilter())
    return litellm


def warm_up() -> float:
    """Заранее импортирует LiteLLM в фоне: первый запрос не ждёт 10 секунд.

    Импорт litellm на Windows занимает ~10 с (тяжёлые зависимости и
    инициализация провайдеров), а раньше он происходил прямо внутри первого
    обращения к модели. Пользователь видел «Немуся думает» на простейшей
    задаче. Прогрев запускается при старте приложения и headless-бота.

    Возвращает время прогрева в секундах (0 — уже был прогрет).
    """
    started = time.perf_counter()
    try:
        _import_litellm()
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось прогреть LiteLLM")
        return 0.0
    elapsed = time.perf_counter() - started
    if elapsed >= 0.5:
        logger.info(f"LiteLLM прогрет за {elapsed:.1f} с — первый запрос без задержки")
    return elapsed


def _is_gemini_3_plus(model: str) -> bool:
    """Модель семейства Gemini 3 и новее (там сэмплинг deprecated).

    Считаем так же, как litellm (``VertexGeminiConfig._is_gemini_3_or_newer``),
    чтобы не расходиться с его предупреждениями; если приватный API litellm
    переименуют — откатываемся на локальный разбор имени модели.
    """
    if not model:
        return False
    # сначала убеждаемся, что это вообще Gemini: litellm считает по части
    # имени, не проверяя провайдера, и для "gpt-4o-mini" вернул бы True
    name = model.split("/")[-1].lower()
    if not name.startswith("gemini"):
        return False
    try:
        from litellm.llms.vertex_ai.gemini import (
            vertex_and_google_ai_studio_gemini as _vertex_gemini,
        )

        return bool(_vertex_gemini.VertexGeminiConfig._is_gemini_3_or_newer(model))
    except Exception:  # noqa: BLE001
        if not name.startswith("gemini-"):
            return False
        # алиасы Google указывают на актуальное поколение (3.x)
        if name in ("gemini-flash-latest", "gemini-pro-latest"):
            return True
        major = name[len("gemini-") :].split(".", 1)[0]
        return major.isdigit() and int(major) >= 3


def _strip_sampling(model: str, kwargs: dict[str, Any]) -> None:
    """Убирает сэмплинг у Gemini 3+ — условно, старые модели не трогает.

    GPT-4o, Claude 3.5 и Gemini 1.5/2.0 получают ``temperature`` как раньше.
    Моделям Gemini 3+ litellm эти ключи всё равно применяет, но на каждый
    запрос в консоль сыпался DeprecationWarning, а temperature < 1.0 там
    снижает качество рассуждений (рекомендация litellm: сэмплинг переносить
    в system-инструкции) — поэтому до отправки ключи вырезаются.
    """
    if not _is_gemini_3_plus(model):
        return
    removed = [key for key in SAMPLING_KEYS if key in kwargs]
    for key in removed:
        kwargs.pop(key, None)
    if removed:
        logger.debug(
            f"{model}: параметры сэмплиинга отброшены ({', '.join(removed)})"
        )


def _retry_after_raw(text: str) -> float:
    """Сколько секунд провайдер просит подождать (без потолка, 0 — не сказал)."""
    match = _RETRY_DELAY_FIELD.search(text or "") or _RETRY_AFTER.search(text or "")
    if match is None:
        return 0.0
    try:
        return max(0.0, float(match.group(1)))
    except ValueError:
        return 0.0


def retry_after_seconds(text: str) -> float:
    """Пауза из подсказки провайдера, не больше ``MAX_RETRY_HINT``."""
    return min(_retry_after_raw(text), MAX_RETRY_HINT)


def rate_limit_cooldown(text: str) -> float:
    """Пауза для модели после исчерпания лимита.

    Суточная квота Gemini присылает ``retryDelay`` в секундах — её уважаем
    целиком (но не дольше суток). Короткий 429 без подсказки ставит модель
    на ``RATE_LIMIT_COOLDOWN``, чтобы повторы агента не били по тому же пулу.
    """
    hint = _retry_after_raw(text)
    if hint > MAX_RETRY_HINT:
        return min(hint, MAX_COOLDOWN)
    return RATE_LIMIT_COOLDOWN


def _is_rate_limit_message(text: str) -> bool:
    """Признак лимита в тексте ошибки — для паузы между запросами."""
    low = text.lower()
    return bool(_LIMIT_CODE.search(low)) or any(m in low for m in _LIMIT_MARKERS)


def _is_own_rate_limit(text: str, model: str) -> bool:
    """Лимит относится к самой модели, а не к чужой из обёртки litellm.

    ``MidStreamFallbackError`` иногда несёт текст предыдущей ошибки другой
    модели: по нему нельзя сажать текущую модель в суточную паузу.
    """
    if not _is_rate_limit_message(text):
        return False
    low = text.lower()
    short = model.split("/", 1)[-1].lower()
    if short in low:
        return True
    others = {
        name.lower()
        for name in re.findall(r"gemini-[\w.]+", text)
        if name.lower() != short
    }
    return not others


#: признаки того, что провайдер отверг сам запрос за размер
_TOO_LARGE_MARKERS = (
    "request too large",
    "reduce your message size",
    "tokens per minute",
    "context_length_exceeded",
    "maximum context length",
    "too many tokens",
)


def _request_too_large(text: str) -> bool:
    """Запрос больше лимита модели (TPM или окно контекста).

    Повторять такую модель бессмысленно: промпт Немуси (системный текст,
    схемы инструментов, история) не уменьшится к следующему шагу. Пример
    14.12.2026: Groq gpt-oss-120b, лимит 8000 токенов в минуту, запрос —
    27981 токенов; каждый шаг агента тратил на неё время впустую.
    """
    low = text.lower()
    return any(marker in low for marker in _TOO_LARGE_MARKERS)


def error_kind(exc: Exception) -> ErrorKind:
    """К какому типу относится ошибка провайдера.

    Класс исключения проверяется первым (litellm кидает ``RateLimitError``,
    ``AuthenticationError`` и т.п.), текст — запасной вариант для ошибок,
    пришедших обычным ``RuntimeError``/httpx.

    429/квота — это не всегда «навсегда»: Gemini free tier упирается в
    поминутный лимит и сам пишет ``retryDelay: 37s``. Такой лимит повторяем
    (``transient``): ждём указанное время и пробуем снова, а не уходим сразу
    в фолбэк. ``limit`` — только когда деньги/кредиты действительно кончились.
    """
    if isinstance(exc, StalledResponse):
        # такие ошибки не лечатся повтором: сразу следующая модель в цепочке
        return "fatal"
    name = type(exc).__name__.lower()
    text = redact_secrets(str(exc)).lower()
    if any(m in text for m in _PERMANENT_LIMIT_MARKERS):
        return "limit"
    if any(m in text for m in _SHARED_POOL_MARKERS):
        return "limit"
    if "ratelimit" in name or _LIMIT_CODE.search(text) or any(
        m in text for m in _LIMIT_MARKERS
    ):
        # Дневная квота просит ждать часами — это не лечится паузой, сразу
        # в фолбэк. Минутный лимит (30–60 с) и 429 без подсказки — временные:
        # повтор через бэкофф часто проходит.
        if _retry_after_raw(text) > MAX_RETRY_HINT:
            return "limit"
        return "transient"
    if name.startswith(_FATAL_CLASSES):
        return "fatal"
    if _FATAL_CODE.search(text) or any(m in text for m in _FATAL_MARKERS):
        return "fatal"
    return "transient"


def retry_delay(attempt: int) -> float:
    """Пауза после неудачной попытки ``attempt`` (сек)."""
    return min(RETRY_BACKOFF * (BACKOFF_GROWTH ** (attempt - 1)), MAX_BACKOFF)


def should_retry(
    kind: ErrorKind, attempt: int, max_attempts: int = MAX_ATTEMPTS
) -> bool:
    """Повторять ли запрос на том же провайдере после ошибки ``kind``.

    Лимиты и неповторяемые ошибки уходят в фолбэк сразу; всё остальное
    повторяем до ``max_attempts`` раз включительно.
    """
    if kind in ("limit", "fatal"):
        return False
    return attempt < max(1, max_attempts)


def next_delay(
    kind: ErrorKind,
    attempt: int,
    deadline: float,
    model: str,
    retry_after: float = 0.0,
    max_attempts: int = MAX_ATTEMPTS,
    total_budget: float = TARGET_BUDGET,
) -> float | None:
    """Пауза перед следующей попыткой, либо ``None`` — пора в фолбэк.

    ``deadline`` — момент (``time.monotonic``), после которого провайдер
    считается исчерпанным по времени, независимо от оставшихся попыток.
    ``retry_after`` — пауза, которую просит сам провайдер (например, Gemini
    при поминутном лимите); она важнее нашего бэкоффа.
    """
    if not should_retry(kind, attempt, max_attempts):
        return None
    delay = retry_delay(attempt)
    if retry_after > delay:
        delay = retry_after
    if time.monotonic() + delay > deadline:
        logger.warning(
            f"{model}: бюджет {total_budget:.0f} с на провайдер исчерпан — фолбэк"
        )
        return None
    return delay

def _run_with_deadline(
    func: Callable[[], Any], timeout: float, what: str
) -> Any:
    """Вызывает ``func`` в отдельном потоке и ждёт не дольше ``timeout``.

    Нужен там, где сетевой вызов может не вернуть управление: без него
    зависший запрос держал задачу до сторожа в Telegram-боте.
    """
    box: queue.Queue[tuple[bool, Any]] = queue.Queue()

    def worker() -> None:
        try:
            box.put((True, func()))
        except BaseException as exc:  # noqa: BLE001
            box.put((False, exc))

    threading.Thread(target=worker, daemon=True, name=f"llm-wait-{what}").start()
    try:
        ok, value = box.get(timeout=timeout)
    except queue.Empty:
        raise StalledResponse(
            f"{what}: нет ответа {timeout:.0f} с — перехожу к следующей модели"
        ) from None
    if not ok:
        raise value
    return value


def _iter_with_deadline(
    iterator: IteratorABC[Any], timeout: float, what: str
) -> Iterator[Any]:
    """Отдаёт чанки стрима; молчание дольше ``timeout`` — ошибка."""
    box: queue.Queue[tuple[bool | None, Any]] = queue.Queue()

    def worker() -> None:
        try:
            for chunk in iterator:
                box.put((True, chunk))
            box.put((None, None))
        except BaseException as exc:  # noqa: BLE001
            box.put((False, exc))

    threading.Thread(target=worker, daemon=True, name=f"llm-stream-{what}").start()
    while True:
        try:
            ok, value = box.get(timeout=timeout)
        except queue.Empty:
            raise StalledResponse(
                f"{what}: поток молчит {timeout:.0f} с — перехожу к следующей модели"
            ) from None
        if ok is None:
            return
        if not ok:
            raise value
        yield value


#: имена тегов, внутри которых модель прячет рассуждения
_THINK_NAMES = "think|thinking|thought|thoughts|reasoning|reasoning_content|analysis"
_THINK_BLOCK = re.compile(
    rf"<(?P<tag>{_THINK_NAMES})\b[^>]*>.*?</(?P=tag)\s*>", re.DOTALL | re.IGNORECASE
)
_THINK_OPEN = re.compile(rf"<\s*(?:{_THINK_NAMES})\b[^>]*>", re.IGNORECASE)
_THINK_CLOSE = re.compile(rf"<\s*/\s*(?:{_THINK_NAMES})\s*>", re.IGNORECASE)
_THINK_UNCLOSED = re.compile(
    rf"<(?P<tag>{_THINK_NAMES})\b[^>]*>.*\Z", re.DOTALL | re.IGNORECASE
)
_TAG_TAIL = re.compile(r"<[^>]*$")


def _coerce_text(value: Any) -> str:
    """Приводит content от провайдера к строке.

    LiteLLM обычно отдаёт str, но некоторые OpenAI-совместимые провайдеры
    (и малые модели через них) могут вернуть список блоков/словарь.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, dict):
                    text = text.get("value") or text.get("content") or text.get("text")
                if text:
                    parts.append(str(text))
                elif item.get("type") == "text" and item.get("content"):
                    parts.append(str(item["content"]))
            else:
                text = getattr(item, "text", None)
                if text:
                    parts.append(str(text))
        return "".join(parts)
    if isinstance(value, dict):
        text = value.get("text")
        if isinstance(text, dict):
            text = text.get("value") or text.get("content") or text.get("text")
        if not text:
            text = value.get("content") or value.get("value") or ""
        if isinstance(text, (list, dict)):
            return _coerce_text(text)
        return str(text) if text else ""
    return str(value)


def strip_reasoning(text: str) -> str:
    """Убирает из ответа блоки рассуждений вида ``<thinking>…</thinking>``.

    Незакрытый блок в конце (обрыв по лимиту токенов / ошибка модели)
    тоже отрезается — иначе он утекает в ответ пользователю.
    """
    text = _coerce_text(text)
    if not text:
        return ""
    text = _THINK_BLOCK.sub("", text)
    text = _THINK_UNCLOSED.sub("", text)
    return text.strip()


def _fallback_visible_reasoning(text: str) -> str:
    """Достаёт текст из ответа, где модель оставила только рассуждения.

    Простые/малые модели иногда кладут весь ответ внутрь ``<think>`` или
    возвращают только reasoning_content без обычного content. Тогда после
    фильтрации видимый ответ пустой. Лучше показать очищенный текст, чем
    уйти в цикл пустых ретраев.
    """
    if not text:
        return ""
    # Сначала берём содержимое закрытых блоков рассуждений.
    parts: list[str] = []
    for match in re.finditer(
        rf"<(?P<tag>{_THINK_NAMES})\b[^>]*>(.*?)</(?P=tag)\s*>",
        text,
        re.DOTALL | re.IGNORECASE,
    ):
        parts.append(match.group(2))
    if not parts:
        # Незакрытый блок — частый случай при обрыве по max_tokens.
        match = re.search(
            rf"<(?:{_THINK_NAMES})\b[^>]*>(.*)\Z", text, re.DOTALL | re.IGNORECASE
        )
        if match:
            parts.append(match.group(1))
    cleaned = strip_reasoning(" ".join(parts) if parts else text)
    # Если это не размеченные теги, а сырой reasoning_content — просто
    # возвращаем сам текст.
    return cleaned.strip()


class _ReasoningFilter:
    """Потоковый фильтр: подавляет текст внутри ``<thinking>…</thinking>``.

    Работает на дельтах стрима, удерживая незавершённые теги между чанками.
    Подавленный текст не выбрасывается, а копится в ``take_hidden`` — GUI
    показывает его отдельно как «мысли» модели.
    """

    def __init__(self) -> None:
        self._pending = ""
        self._inside = False
        self._hidden: list[str] = []

    def feed(self, text: str) -> str:
        data = self._pending + text
        self._pending = ""
        out: list[str] = []
        while data:
            if self._inside:
                match = _THINK_CLOSE.search(data)
                if match is None:
                    tail = _TAG_TAIL.search(data)
                    if tail:
                        self._hidden.append(data[: tail.start()])
                        self._pending = data[tail.start():]
                    else:
                        self._hidden.append(data)
                    break
                self._hidden.append(data[: match.start()])
                data = data[match.end():]
                self._inside = False
                continue
            match = _THINK_OPEN.search(data)
            if match is None:
                tail = _TAG_TAIL.search(data)
                if tail:
                    out.append(data[: tail.start()])
                    self._pending = data[tail.start():]
                else:
                    out.append(data)
                break
            out.append(data[: match.start()])
            data = data[match.end():]
            self._inside = True
        return "".join(out)

    def take_hidden(self) -> str:
        """Отдаёт накопленный скрытый текст рассуждений и очищает буфер."""
        text = "".join(self._hidden)
        self._hidden.clear()
        return text

    def flush(self) -> str:
        """Отдаёт оставшийся буфер (внутри блока рассуждений — в скрытые)."""
        text, self._pending = self._pending, ""
        if self._inside:
            if text:
                self._hidden.append(text)
            return ""
        return text


@dataclass
class StreamEvent:
    """Событие стрима: фрагмент, сброс черновика или финальный ответ."""

    kind: StreamKind
    text: str = ""
    response: LLMResponse | None = None


class _ToolCallAccumulator:
    """Собирает фрагменты tool-calls из стрима LiteLLM."""

    def __init__(self) -> None:
        self._buf: dict[int, dict[str, str]] = {}

    def add(self, deltas: list[Any]) -> None:
        for tc in deltas:
            idx = getattr(tc, "index", 0) or 0
            slot = self._buf.setdefault(idx, {"id": "", "name": "", "args": ""})
            if getattr(tc, "id", None):
                slot["id"] = tc.id
            fn = getattr(tc, "function", None)
            if fn is not None:
                if getattr(fn, "name", None):
                    slot["name"] = fn.name
                if getattr(fn, "arguments", None):
                    slot["args"] += fn.arguments

    def result(self) -> list[ToolCall]:
        calls: list[ToolCall] = []
        for idx in sorted(self._buf):
            slot = self._buf[idx]
            if not slot["name"]:
                continue
            try:
                args = json.loads(slot["args"]) if slot["args"] else {}
            except json.JSONDecodeError:
                args = {"_raw": slot["args"]}
            calls.append(
                ToolCall(id=slot["id"] or f"call_{idx}", name=slot["name"], arguments=args)
            )
        return calls


@dataclass
class ChatTarget:
    """Конкретная модель у конкретного провайдера."""

    provider: str
    model: str


#: провайдеры, у которых нет бесплатных моделей: автоматический фолбэк
#: на них приводит к 402 «нет кредитов» вместо ответа
_PAID_PROVIDERS = frozenset({"anthropic", "openai"})


def _is_paid_fallback(target: ChatTarget) -> bool:
    """Платная ли резервная модель (у OpenRouter бесплатные — с «:free»)."""
    if target.provider == "openrouter":
        return not target.model.lower().rstrip().endswith(":free")
    return target.provider in _PAID_PROVIDERS


#: провайдеры, которые пробуются после штатных, если у них есть ключ.
#: Порядок — общий для всех: ни Gemini, ни OpenRouter не получают приоритет
#: только потому, что они "главные" в старых настройках. Локальные серверы
#: сюда не входят: их поднимает только явная настройка/фолбэк.
_SPARE_ORDER = ("groq", "cerebras", "nvidia_nim", "openrouter", "gemini")

#: пауза для свободной модели, которая уже не ответила: без неё агент
#: каждым шагом заново тратит время на ту же сломанную/перегруженную модель
AUTO_FAIL_COOLDOWN = 120.0


class LLMClient:
    """Обёртка над LiteLLM с fallback-цепочкой."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._target = ChatTarget(
            config.llm.default_provider, config.llm.default_model
        )
        #: последние провайдер/модель, прочитанные из config: по нему
        #: понимаем, что настройки действительно поменялись, а не были
        #: выставлены вручную через set_model
        self._cfg_seen = (
            str(config.llm.default_provider),
            str(config.llm.default_model),
        )
        logger.info(
            "LLM: старт с провайдером "
            f"{self._target.provider} ({self._target.model})"
        )
        self._fallbacks: list[ChatTarget] = []
        #: модели, получившие 429/лимит: до этого времени их не дёргаем
        self._cooldowns: dict[str, float] = {}
        #: модели, которые вернули пустой/битый ответ: короткая пауза
        self._bad_until: dict[str, float] = {}
        #: здоровье модели в текущем процессе: успехи/пустые/ошибки
        self._health: dict[str, dict[str, float]] = {}
        #: последний автоматический переход на бесплатную модель:
        #: (с какой модели, на какую); агент показывает это в чате
        self.last_switch: tuple[str, str] | None = None
        #: последнее предупреждение о недоступном провайдере — не повторяем его
        #: на каждом запросе, иначе журнал превращается в спам
        self._unavailable: dict[str, str] = {}
        for fb in config.llm.fallback:
            target = ChatTarget(fb.provider, fb.model)
            if _is_paid_fallback(target):
                logger.warning(
                    f"Фолбэк {target.model} пропущен: платная модель не должна "
                    "подхватываться автоматически"
                )
                continue
            self._fallbacks.append(target)

        # Авария провайдера не переживается второй моделью того же
        # провайдера: 14.12.2026 Gemini отвечал 503 на 3.6-flash и 3.5-flash
        # подряд. Первый резерв — модель другого провайдера, если она есть.
        main_provider = self._target.provider
        if len(self._fallbacks) > 1 and self._fallbacks[0].provider == main_provider:
            other = next(
                (item for item in self._fallbacks if item.provider != main_provider),
                None,
            )
            if other is not None:
                self._fallbacks.remove(other)
                self._fallbacks.insert(0, other)
                logger.info(
                    "LLM: первый резерв — другой провайдер: "
                    f"{other.model} (был {self._fallbacks[1].model})"
                )

    # ------------------------------------------------------------ properties
    @property
    def model(self) -> str:
        return self._target.model

    @property
    def provider(self) -> str:
        return self._target.provider

    def set_model(self, provider: str, model: str) -> None:
        self._target = ChatTarget(provider, model)
        # смена модели/ключа — пользователь явно решил попробовать снова
        self._cooldowns.pop(model, None)

    def _default_model_for(self, provider: str) -> str:
        """Лучшая известная модель провайдера: бесплатная и с инструментами."""
        from nemus.core.providers.models import static_models

        for name, is_free in static_models(provider):
            if is_free:
                return name
        models = static_models(provider)
        return models[0][0] if models else ""

    def _model_for_provider(self, provider: str, model: str) -> str:
        """Модель, соответствующая выбранному провайдеру.

        ``llm.default_provider`` и ``llm.default_model`` — два отдельных поля,
        а имя модели уже содержит префикс провайдера. Если человек переключил
        провайдера в настройках, префикс остаётся от прежнего — и запрос уходит
        не туда. В этом случае берём модель нового провайдера.
        """
        from nemus.core.providers.registry import PROVIDER_SPECS

        name = (model or "").strip()
        if not name:
            return self._default_model_for(provider)
        if name.startswith(f"{provider}/"):
            return name
        foreign = next(
            (other for other in PROVIDER_SPECS if name.startswith(f"{other}/")),
            "",
        )
        if foreign:
            replacement = self._default_model_for(provider)
            if replacement:
                logger.warning(
                    f"LLM: модель {name} принадлежит провайдеру {foreign}, а "
                    f"выбран {provider} — беру {replacement}"
                )
                return replacement
            return name
        # имя без префикса — это модель выбранного провайдера
        return f"{provider}/{name}"

    def _sync_target(self) -> None:
        """Подхватывает провайдера и модель из config.yaml без перезапуска.

        Панель и веб-настройки пишут в тот же файл, а клиент живёт долго:
        без этой синхронизации бот продолжал ходить в старую модель, хотя
        в настройках уже выбран другой провайдер.
        """
        llm_cfg = self.config.llm
        provider = str(
            getattr(llm_cfg, "default_provider", "") or self._target.provider
        )
        model = str(
            getattr(llm_cfg, "default_model", "") or self._target.model
        )
        if (provider, model) == self._cfg_seen:
            return  # в настройках ничего нового
        self._cfg_seen = (provider, model)
        resolved = self._model_for_provider(provider, model)
        if (provider, resolved) != (self._target.provider, self._target.model):
            logger.info(
                f"LLM: настройки изменились — работаю через {provider} "
                f"({resolved})"
            )
            self._target = ChatTarget(provider, resolved)
            self._cooldowns.pop(resolved, None)

    def _provider_order(self) -> list[str]:
        """Провайдеры для фолбэка: выбранный, резервы из настроек, остальные.

        Штатные провайдеры берутся всегда (ключ может прийти из переменной
        окружения), а остальные — только если в настройках есть ключ. Groq
        и Cerebras в этом списке равны Gemini и OpenRouter, без отдельного
        приоритета.
        """
        order: list[str] = []

        def add(name: str) -> None:
            if name and name not in order and name not in _PAID_PROVIDERS:
                order.append(name)

        add(self._target.provider)
        for item in self._fallbacks:
            add(item.provider)
        for name in _SPARE_ORDER:
            if self._provider_has_key(name):
                add(name)
        return order

    def close(self) -> None:
        """Гасит локальный сервер llama.cpp, если он запускался нами."""
        stop_llama_cpp_server()

    # --------------------------------------------------------------- helpers
    def _prepare_target(self, target: ChatTarget) -> None:
        """Поднимает локальный сервер до запроса к нему."""
        if target.provider == "llama_cpp":
            ensure_llama_cpp_server(self.config, target.model)

    def _warn_not_ready(self, target: ChatTarget, message: str) -> None:
        """Пишет предупреждение один раз на модель и текст ошибки."""
        if self._unavailable.get(target.model) == message:
            logger.debug(f"Провайдер {target.model} всё ещё не готов: {message}")
            return
        self._unavailable[target.model] = message
        logger.warning(f"Провайдер {target.model} не готов: {message}")

    def _rotation_limit(self) -> int:
        """Сколько бесплатных моделей максимум пробовать за запрос."""
        if not getattr(self.config.llm, "auto_free_fallback", True):
            return 0
        try:
            return max(0, int(getattr(self.config.llm, "auto_free_limit", 3)))
        except (TypeError, ValueError):
            return 3

    def _health_of(self, model: str) -> dict[str, float]:
        return self._health.setdefault(
            model, {"ok": 0.0, "empty": 0.0, "error": 0.0, "latency": 0.0}
        )

    def _mark_success(self, model: str, started: float) -> None:
        h = self._health_of(model)
        h["ok"] += 1
        h["latency"] = max(0.0, time.monotonic() - started)
        self._bad_until.pop(model, None)
        self._unavailable.pop(model, None)

    def _mark_failure(self, model: str, kind: ErrorKind, message: str = "") -> None:
        h = self._health_of(model)
        h["error"] += 1
        low = (message or "").lower()
        # Пустой/битый ответ: короткая пауза, чтобы не крутить ту же слабую
        # модель в цикле; но не длинная квотная пауза.
        if "empty" in low or "пуст" in low:
            h["empty"] += 1
            self._bad_until[model] = time.monotonic() + 90.0

    def _score_target(self, target: ChatTarget, *, has_tools: bool) -> tuple[float, float, str]:
        h = self._health_of(target.model)
        score = 0.0
        if target.provider == self._target.provider:
            score += 1.5
        if has_tools and target.provider in ("groq", "cerebras", "nvidia_nim", "openrouter", "gemini", "openai", "anthropic"):
            score += 0.5
        # Предпочитаем модели, которые уже давали нормальный ответ.
        score += min(h.get("ok", 0.0), 5.0) * 0.4
        score -= min(h.get("empty", 0.0), 5.0) * 1.5
        score -= min(h.get("error", 0.0), 5.0) * 0.4
        # Меньше латентность — лучше для интерактива.
        latency = float(h.get("latency", 0.0) or 0.0)
        if latency > 0:
            score -= min(latency, 30.0) / 30.0
        # Явный configured fallback чуть приоритетнее случайной ротации.
        return (-score, latency, target.model)

    def _rotation_targets(
        self, tried: set[str], limit: int
    ) -> list[ChatTarget]:
        """Новейшие бесплатные модели провайдеров как резерв после лимита.

        Провайдеры перебираются в порядке настроек: текущий, резервы, затем
        остальные с ключом (Groq, Cerebras и т.д.). Платные (OpenAI/Anthropic)
        не берутся никогда, а модели без поддержки инструментов отсеивает
        каталог.
        """
        from nemus.core.providers.models import rotation_candidates

        found: list[ChatTarget] = []
        for provider in self._provider_order():
            if len(found) >= limit:
                break
            try:
                names = rotation_candidates(
                    provider,
                    self.config,
                    exclude=set(tried),
                    limit=limit - len(found),
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"Ротация: каталог {provider} недоступен: {exc}")
                continue
            for name in names:
                if len(found) >= limit:
                    break
                target = ChatTarget(provider, name)
                if target.model in tried:
                    continue
                until = self._cooldowns.get(target.model, 0.0)
                if until > time.monotonic():
                    continue
                found.append(target)
                tried.add(target.model)
        return found

    def _provider_has_key(self, provider: str) -> bool:
        """Можно ли вообще обращаться к провайдеру: есть ключ в настройках."""
        if provider in ("ollama", "llama_cpp"):
            return True
        try:
            pc = self.config.llm.providers.get(provider)
            return bool(pc and str(pc.api_key or "").strip())
        except Exception:  # noqa: BLE001
            return False

    def _spare_targets(self, tried: set[str], limit: int) -> list[ChatTarget]:
        """Запасные модели провайдеров с ключом — последняя линия обороны.

        ``rotation_candidates`` отдаёт только модели, помеченные бесплатными,
        а у Groq и Cerebras бесплатный tier есть у моделей из статического
        списка. Без этого 503 у Gemini обрывал задачу, хотя ключ Groq в
        настройках есть и он жив.
        """
        from nemus.core.providers.models import STATIC_MODELS

        # Сначала провайдеры, которые в этом запросе ещё не пробовали:
        # если у Gemini 503 на всех моделях, толку от ещё одной его модели
        # нет, а живой Groq как раз ждёт своей очереди.
        attempted = {name.split("/", 1)[0] for name in tried}
        providers = self._provider_order()
        providers = [p for p in providers if p not in attempted] + [
            p for p in providers if p in attempted
        ]

        found: list[ChatTarget] = []
        now = time.monotonic()
        for provider in providers:
            if len(found) >= limit:
                break
            if not self._provider_has_key(provider):
                continue
            names = [name for name, _free in STATIC_MODELS.get(provider, [])]
            if provider == "gemini":
                names = [
                    name
                    for name in names
                    if name.split("/", 1)[-1].startswith("gemini")
                ]
            for name in names:
                if len(found) >= limit:
                    break
                if name in tried:
                    continue
                until = max(
                    float(self._cooldowns.get(name, 0.0) or 0.0),
                    float(self._bad_until.get(name, 0.0) or 0.0),
                )
                if until > now:
                    continue
                found.append(ChatTarget(provider, name))
                tried.add(name)
        return found

    def _targets(self) -> list[ChatTarget]:
        seen: list[ChatTarget] = []
        for t in [self._target, *self._fallbacks]:
            if t not in seen:
                seen.append(t)
        return seen

    def _active_targets(
        self, targets: list[ChatTarget]
    ) -> tuple[list[ChatTarget], list[str]]:
        """Отсечь модели, которые уже получили 429/пустые ответы и в паузе."""
        if not self._cooldowns and not self._bad_until:
            return targets, []
        now = time.monotonic()
        active: list[ChatTarget] = []
        paused: list[str] = []
        for target in targets:
            until = max(
                float(self._cooldowns.get(target.model, 0.0) or 0.0),
                float(self._bad_until.get(target.model, 0.0) or 0.0),
            )
            if until > now:
                reason = "лимита" if self._cooldowns.get(target.model, 0.0) > now else "нестабильных ответов"
                paused.append(
                    f"{target.model}: пауза после {reason} ещё {int(until - now)} с"
                )
            else:
                active.append(target)
        return active, paused

    @staticmethod
    def _paused_error(paused: list[str]) -> ProviderError:
        """Все модели в паузе — отвечаем сразу, без агентских ретраев."""
        return ProviderError(
            "Все провайдеры на паузе после лимита:\n" + "\n".join(paused),
            retryable=False,
        )

    def _pause_rate_limited(self, target: ChatTarget, message: str) -> None:
        self._cooldowns[target.model] = time.monotonic() + rate_limit_cooldown(message)

    def _build_kwargs(self, target: ChatTarget, tools: list[dict] | None) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": target.model,
            "temperature": self.config.llm.temperature,
            "max_tokens": self.config.llm.max_tokens,
            "timeout": self.config.llm.request_timeout,
        }
        kwargs.update(provider_kwargs(target.provider, self.config))
        if target.provider == "llama_cpp":
            # llama-cpp-python отдаёт модель под алиасом из настроек; имя файла
            # остаётся в конфиге, но LiteLLM должен знать OpenAI-id сервера.
            alias = self.config.llm.llama_cpp.model_alias or "nemus-local"
            kwargs["model"] = f"openai/{alias}"
        # Gemini 3+ по умолчанию «думает» на полную и съедает max_tokens даже
        # на односложный ответ. Просим экономный режим: это в разы меньше
        # выходных токенов и расход лимитов.
        # Экономный режим нужен и gpt-oss: по умолчанию он рассуждает
        # дольше и тратит выходные токены на каждый шаг задачи.
        if _is_gemini_3_plus(target.model) or "gpt-oss" in target.model.lower():
            effort = getattr(self.config.llm, "reasoning_effort", "")
            if effort:
                kwargs["reasoning_effort"] = effort
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        # LiteLLM уберёт неподдерживаемые параметры/tools для конкретной модели,
        # а не упадёт. Это важно для простых/локальных/OpenAI-совместимых моделей.
        kwargs.setdefault("drop_params", True)
        return kwargs

    @staticmethod
    def _messages_payload(messages: list[Message]) -> list[dict[str, Any]]:
        return [m.to_dict() for m in messages]

    # -------------------------------------------------------------- complete
    def complete(
        self,
        messages: list[Message],
        tools: list[dict] | None = None,
        *,
        model: str | None = None,
        attempts: int | None = None,
        budget: float | None = None,
        fallback: bool = True,
        **overrides: Any,
    ) -> LLMResponse:
        """Синхронный запрос: повторы на провайдере, затем fallback.

        ``model`` — отдельная модель для этого запроса (быстрый путь).
        ``attempts``/``budget`` ограничивают повторы: короткая реплика не
        должна ждать многоминутный retry-цикл провайдера.
        ``fallback=False`` — не перебирать остальных провайдеров: короткая
        служебная реплика (быстрый ответ, реакция) не должна тратить время
        на всю цепочку, если выбранная модель не ответила.
        """
        litellm = _import_litellm()
        self._sync_target()

        payload = self._messages_payload(messages)
        # секреты, OTP и номера карт не уходят в облачную модель
        cloud_payload = redact_payload(payload)
        failures: dict[str, str] = {}
        kinds: list[ErrorKind] = []
        targets = self._targets()
        if model:
            provider = (
                model.split("/", 1)[0]
                if "/" in model
                else self.config.llm.default_provider
            )
            targets = [ChatTarget(provider, model)] + [
                t for t in targets if t.model != model
            ]
        if not fallback:
            targets = targets[:1]
        targets, paused = self._active_targets(targets)
        self.last_switch = None
        rotation_budget = self._rotation_limit() if fallback else 0
        auto_models: set[str] = set()
        if not targets and paused and rotation_budget > 0:
            # Все штатные модели в паузе — это ещё не повод сдаваться:
            # бесплатные резервы из каталога в паузе не были.
            rotation = self._rotation_targets(set(), rotation_budget)
            if rotation:
                targets = rotation
                auto_models.update(item.model for item in rotation)
                rotation_budget -= len(rotation)
                logger.info(
                    "Все штатные модели в паузе — пробую бесплатные: "
                    + ", ".join(item.model for item in rotation)
                )
        if not targets:
            raise self._paused_error(paused)

        # Умный порядок: сначала основной/самый здоровый, потом остальные.
        has_tools = bool(tools)
        if len(targets) > 1:
            head, tail = targets[:1], targets[1:]
            tail.sort(key=lambda t: self._score_target(t, has_tools=has_tools))
            targets = head + tail

        tried = {item.model for item in targets}
        index = 0
        spares_tried = False
        while True:
            if index >= len(targets):
                # Штатные модели кончились не по лимиту (503, перегрузка,
                # таймауты). Это не повод сдаваться: пробуем ключей у
                # запасных провайдеров — Groq, Cerebras и т.д.
                if spares_tried or rotation_budget <= 0:
                    break
                spares_tried = True
                added = self._spare_targets(tried, rotation_budget)
                if not added:
                    break
                auto_models.update(item.model for item in added)
                targets.extend(added)
                rotation_budget -= len(added)
                logger.info(
                    "Штатные модели не ответили — пробую запасные: "
                    + ", ".join(item.model for item in added)
                )
                continue
            target = targets[index]
            index += 1
            rate_limited = False
            last_message = ""
            try:
                self._prepare_target(target)
                kwargs = self._build_kwargs(target, tools)
            except Exception as exc:  # noqa: BLE001
                message = redact_secrets(str(exc))
                failures[target.model] = f"{target.model}: {message[:600]}"
                kinds.append("fatal" if isinstance(exc, LlamaCppError) else "transient")
                self._warn_not_ready(target, message)
                continue
            kwargs.update(overrides)
            _strip_sampling(target.model, kwargs)
            local = target.provider == "llama_cpp"
            if not local and "timeout" not in overrides:
                timeout_cap = (
                    ROTATION_TIMEOUT
                    if target.model in auto_models
                    else INTERACTIVE_TIMEOUT
                )
                current = float(kwargs.get("timeout") or timeout_cap)
                kwargs["timeout"] = min(current, timeout_cap)
            max_attempts = max(
                1,
                int(
                    attempts
                    or (MAX_ATTEMPTS if local else INTERACTIVE_ATTEMPTS)
                ),
            )
            total_budget = float(
                budget or (TARGET_BUDGET if local else INTERACTIVE_BUDGET)
            )
            if target.model in auto_models:
                max_attempts = 1
                total_budget = min(total_budget, ROTATION_TIMEOUT)
            deadline = time.monotonic() + total_budget
            for attempt in range(1, max_attempts + 1):
                logger.debug(
                    f"LLM → {target.model} (попытка {attempt}/{max_attempts})"
                )
                started = time.monotonic()
                try:
                    # Тот же жёсткий лимит, что и у стрима: запрос без ответа
                    # не должен съедать все повторы и блокировать фолбэк.
                    msg_payload = (
                        payload
                        if target.provider in ("ollama", "llama_cpp")
                        else cloud_payload
                    )
                    resp = _run_with_deadline(
                        lambda kwargs=kwargs: litellm.completion(messages=msg_payload, **kwargs),
                        LOCAL_FIRST_CHUNK_TIMEOUT
                        if local
                        else FIRST_CHUNK_TIMEOUT,
                        target.model,
                    )
                    parsed = self._parse_response(resp)
                    usage = parsed.usage or {}
                    if usage.get("total_tokens"):
                        logger.info(
                            f"LLM {target.model}: вход "
                            f"{usage.get('prompt_tokens', '?')}, выход "
                            f"{usage.get('completion_tokens', '?')}, всего "
                            f"{usage.get('total_tokens')} токенов"
                        )
                    if not (parsed.content or "").strip() and not parsed.tool_calls:
                        # Пустой ответ: не крутим ту же модель, быстрее уходим в fallback.
                        raise ProviderError("empty response", retryable=False)
                    self._mark_success(target.model, started)
                    return parsed
                except Exception as exc:  # noqa: BLE001
                    message = redact_secrets(str(exc))
                    failures[target.model] = (
                        f"{target.model}: {message[:600]} "
                        f"(попытка {attempt}/{max_attempts})"
                    )
                    last_message = message
                    if _is_own_rate_limit(message, target.model):
                        rate_limited = True
                    kind = error_kind(exc)
                    kinds.append(kind)
                    self._mark_failure(target.model, kind, message)
                    logger.warning(
                        f"Провайдер {target.model}, попытка "
                        f"{attempt}/{max_attempts} ({kind}): {message}"
                    )
                    delay = next_delay(
                        kind,
                        attempt,
                        deadline,
                        target.model,
                        retry_after=retry_after_seconds(message),
                        max_attempts=max_attempts,
                        total_budget=total_budget,
                    )
                    if delay is None:
                        break
                    time.sleep(delay)

            if rate_limited:
                self._pause_rate_limited(target, last_message)
                # Лимит — повод попробовать новые бесплатные модели, а не
                # сдаваться: качество держим новыми версиями и tool-calling.
                if rotation_budget > 0:
                    added = self._rotation_targets(tried, rotation_budget)
                    if added:
                        auto_models.update(item.model for item in added)
                        targets.extend(added)
                        rotation_budget -= len(added)
                        logger.info(
                            "Лимит у модели — добавляю бесплатные резервы: "
                            + ", ".join(item.model for item in added)
                        )
            elif target.model in auto_models:
                # Свободная модель не ответила и не по лимиту (таймаут,
                # 5xx, пустой ответ). Не тащим её снова каждый шаг задачи:
                # иначе агент тратит на неё время на каждом инструменте.
                self._cooldowns[target.model] = (
                    time.monotonic() + AUTO_FAIL_COOLDOWN
                )

        raise ProviderError(
            "Все провайдеры недоступны:\n" + "\n".join(failures.values()),
            retryable="transient" in kinds,
        )

    # ---------------------------------------------------------------- stream
    def stream(
        self,
        messages: list[Message],
        tools: list[dict] | None = None,
        **overrides: Any,
    ) -> Iterator[StreamEvent]:
        """Стриминг ответа. Отдаёт текстовые дельты и финальный ответ.

        Облачный провайдер в интерактиве пробуется до ``INTERACTIVE_ATTEMPTS``
        раз с таймаутом ``INTERACTIVE_TIMEOUT``; локальная модель — до
        ``MAX_ATTEMPTS``. Секундный обрыв связи не должен ронять диалог и
        переключать модель.
        Фолбэк сразу — только когда лимиты исчерпаны (429/квота) либо ошибка,
        которую повтор не лечит (ключ, модель, окно контекста). Всё вместе
        ограничено бюджетом ``TARGET_BUDGET`` на один провайдер — одной
        медленной попытке не следует съедать все повторы.
        """
        litellm = _import_litellm()
        self._sync_target()

        payload = self._messages_payload(messages)
        cloud_payload = redact_payload(payload)
        failures: dict[str, str] = {}
        kinds: list[ErrorKind] = []
        targets, paused = self._active_targets(self._targets())
        self.last_switch = None
        rotation_budget = self._rotation_limit()
        auto_models: set[str] = set()
        if not targets and paused and rotation_budget > 0:
            # Все штатные модели в паузе — пробуем бесплатные резервы,
            # иначе задача умирает, хотя свежие модели ещё доступны.
            rotation = self._rotation_targets(set(), rotation_budget)
            if rotation:
                targets = rotation
                auto_models.update(item.model for item in rotation)
                rotation_budget -= len(rotation)
                logger.info(
                    "Все штатные модели в паузе — пробую бесплатные: "
                    + ", ".join(item.model for item in rotation)
                )
        if not targets:
            raise self._paused_error(paused)

        has_tools = bool(tools)
        if len(targets) > 1:
            head, tail = targets[:1], targets[1:]
            tail.sort(key=lambda t: self._score_target(t, has_tools=has_tools))
            targets = head + tail

        tried = {item.model for item in targets}
        sweep_start = time.monotonic()
        index = 0
        spares_tried = False
        while True:
            if index >= len(targets):
                # Штатные модели кончились не по лимиту (503, перегрузка,
                # таймауты). Это не повод сдаваться: пробуем ключей у
                # запасных провайдеров — Groq, Cerebras и т.д.
                if spares_tried or rotation_budget <= 0:
                    break
                spares_tried = True
                added = self._spare_targets(tried, rotation_budget)
                if not added:
                    break
                auto_models.update(item.model for item in added)
                targets.extend(added)
                rotation_budget -= len(added)
                logger.info(
                    "Штатные модели не ответили — пробую запасные: "
                    + ", ".join(item.model for item in added)
                )
                continue
            target = targets[index]
            index += 1
            if (
                target.provider != "llama_cpp"
                and time.monotonic() - sweep_start > INTERACTIVE_SWEEP_BUDGET
            ):
                logger.warning(
                    "LLM: перебор моделей идёт дольше "
                    f"{INTERACTIVE_SWEEP_BUDGET:.0f} с — прекращаю, "
                    "отдаю ошибку пользователю"
                )
                break
            rate_limited = False
            last_message = ""
            try:
                self._prepare_target(target)
                kwargs = self._build_kwargs(target, tools)
            except Exception as exc:  # noqa: BLE001
                message = redact_secrets(str(exc))
                failures[target.model] = f"{target.model}: {message[:600]}"
                kinds.append("fatal" if isinstance(exc, LlamaCppError) else "transient")
                self._warn_not_ready(target, message)
                continue
            kwargs.update(overrides)
            kwargs["stream"] = True
            local = target.provider == "llama_cpp"
            if not local and "timeout" not in overrides:
                timeout_cap = (
                    ROTATION_TIMEOUT
                    if target.model in auto_models
                    else INTERACTIVE_TIMEOUT
                )
                current = float(kwargs.get("timeout") or timeout_cap)
                kwargs["timeout"] = min(current, timeout_cap)
            # просим провайдера прислать расход токенов последним чанком —
            # без этого в логе не видно, сколько съел каждый запрос
            if target.provider in ("gemini", "openai"):
                kwargs["stream_options"] = {"include_usage": True}
            _strip_sampling(target.model, kwargs)
            max_attempts = MAX_ATTEMPTS if local else INTERACTIVE_ATTEMPTS
            total_budget = TARGET_BUDGET if local else INTERACTIVE_BUDGET
            first_timeout = (
                LOCAL_FIRST_CHUNK_TIMEOUT if local else FIRST_CHUNK_TIMEOUT
            )
            idle_timeout = (
                LOCAL_FIRST_CHUNK_TIMEOUT if local else STREAM_IDLE_TIMEOUT
            )
            if target.model in auto_models:
                max_attempts = 1
                total_budget = min(total_budget, ROTATION_TIMEOUT)
            deadline = time.monotonic() + total_budget

            for attempt in range(1, max_attempts + 1):
                started = time.monotonic()
                try:
                    logger.debug(
                        f"LLM (stream) → {target.model} "
                        f"(попытка {attempt}/{max_attempts})"
                    )
                    msg_payload = (
                        payload
                        if target.provider in ("ollama", "llama_cpp")
                        else cloud_payload
                    )
                    stream = _run_with_deadline(
                        lambda kwargs=kwargs: litellm.completion(messages=msg_payload, **kwargs),
                        first_timeout,
                        target.model,
                    )
                except Exception as exc:  # noqa: BLE001
                    message = redact_secrets(str(exc))
                    failures[target.model] = (
                        f"{target.model}: {message[:600]} "
                        f"(попытка {attempt}/{max_attempts})"
                    )
                    last_message = message
                    if _is_own_rate_limit(message, target.model):
                        rate_limited = True
                    if _request_too_large(message):
                        self._cooldowns[target.model] = (
                            time.monotonic() + TOO_LARGE_COOLDOWN
                        )
                    kind = error_kind(exc)
                    kinds.append(kind)
                    self._mark_failure(target.model, kind, message)
                    logger.warning(
                        f"Стрим {target.model}, попытка {attempt}/{max_attempts} "
                        f"({kind}): {message}"
                    )
                    delay = next_delay(
                        kind,
                        attempt,
                        deadline,
                        target.model,
                        retry_after=retry_after_seconds(message),
                        max_attempts=max_attempts,
                        total_budget=total_budget,
                    )
                    if delay is None:
                        break
                    time.sleep(delay)
                    continue

                emitted = False
                saw_tool_call = False
                try:
                    for event in self._iter_stream(
                        stream, target.model, idle_timeout
                    ):
                        # «мысли» модели можно не сбрасывать, а вот видимый
                        # текст придётся очистить перед повтором, иначе
                        # пользователь увидит черновик дважды
                        if event.kind == "content":
                            emitted = True
                        if event.kind == "final" and event.response and event.response.tool_calls:
                            saw_tool_call = True
                        yield event
                    if not emitted and not saw_tool_call:
                        # Пустой стрим: не крутим ту же модель, быстрее уходим в fallback.
                        raise ProviderError("empty stream response", retryable=False)
                    self._mark_success(target.model, started)
                    if target.model in auto_models:
                        self.last_switch = (self._target.model, target.model)
                    return
                except Exception as exc:  # noqa: BLE001
                    # Ошибка уже открытого стрима. Если пользователь успел
                    # увидеть часть ответа, сначала просим интерфейс стереть
                    # черновик — и только потом повторяем запрос или уходим
                    # на резервную модель.
                    message = f"{target.model}: стрим прерван: {redact_secrets(str(exc))}"
                    logger.warning(message)
                    failures[target.model] = (
                        f"{message[:600]} (попытка {attempt}/{max_attempts})"
                    )
                    last_message = message
                    if _is_own_rate_limit(message, target.model):
                        rate_limited = True
                    if _request_too_large(message):
                        self._cooldowns[target.model] = (
                            time.monotonic() + TOO_LARGE_COOLDOWN
                        )
                    if emitted:
                        logger.info(
                            f"{target.model}: после частичного ответа сбрасываю "
                            "черновик перед повтором"
                        )
                        yield StreamEvent(kind="reset")
                        emitted = False
                    kind = error_kind(exc)
                    kinds.append(kind)
                    self._mark_failure(target.model, kind, message)
                    delay = next_delay(
                        kind,
                        attempt,
                        deadline,
                        target.model,
                        retry_after=retry_after_seconds(message),
                        max_attempts=max_attempts,
                        total_budget=total_budget,
                    )
                    if delay is None:
                        break
                    time.sleep(delay)

            if rate_limited:
                self._pause_rate_limited(target, last_message)
                # Лимит — повод попробовать новые бесплатные модели, а не
                # сдаваться: качество держим новыми версиями и tool-calling.
                if rotation_budget > 0:
                    added = self._rotation_targets(tried, rotation_budget)
                    if added:
                        auto_models.update(item.model for item in added)
                        targets.extend(added)
                        rotation_budget -= len(added)
                        logger.info(
                            "Лимит у модели — добавляю бесплатные резервы: "
                            + ", ".join(item.model for item in added)
                        )
            elif target.model in auto_models:
                # Свободная модель не ответила и не по лимиту (таймаут,
                # 5xx, пустой ответ). Не тащим её снова каждый шаг задачи:
                # иначе агент тратит на неё время на каждом инструменте.
                self._cooldowns[target.model] = (
                    time.monotonic() + AUTO_FAIL_COOLDOWN
                )

        raise ProviderError(
            "Все провайдеры недоступны:\n" + "\n".join(failures.values()),
            retryable="transient" in kinds,
        )

    def _iter_stream(
        self,
        stream: Any,
        model: str,
        idle_timeout: float = STREAM_IDLE_TIMEOUT,
    ) -> Iterator[StreamEvent]:
        """Проходит по чанкам стрима, собирая текст и tool-calls.

        Тексты рассуждений (``reasoning_content`` и теги ``<thinking>``) не
        попадают ни в дельты, ни в финальный ответ — они отдаются отдельным
        типом событий ``thought``, чтобы GUI показывал их иначе, чем ответ.
        """
        accumulator = _ToolCallAccumulator()
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        finish_reason = "stop"
        reasoning = _ReasoningFilter()
        usage: dict[str, Any] = {}

        for chunk in _iter_with_deadline(stream, idle_timeout, model):
            raw_usage = getattr(chunk, "usage", None)
            if raw_usage is not None:
                usage = {
                    "prompt_tokens": getattr(raw_usage, "prompt_tokens", 0),
                    "completion_tokens": getattr(raw_usage, "completion_tokens", 0),
                    "total_tokens": getattr(raw_usage, "total_tokens", 0),
                }
            choice = chunk.choices[0] if chunk.choices else None
            if choice is None:
                continue
            delta = choice.delta
            if choice.finish_reason:
                finish_reason = choice.finish_reason
            content = _coerce_text(getattr(delta, "content", None))
            # Reasoning может приходить отдельным полем, а может быть
            # размечен тегами <think> внутри обычного content.
            explicit_reasoning = _coerce_text(
                getattr(delta, "reasoning_content", None)
                or getattr(delta, "reasoning", None)
            )
            if explicit_reasoning:
                reasoning_parts.append(explicit_reasoning)
                yield StreamEvent(kind="thought", text=explicit_reasoning)
            if self._is_reasoning_delta(delta) and content and not explicit_reasoning:
                # Некоторые провайдеры кладут мысль в content, но помечают
                # дельту как reasoning — не теряем и не показываем как ответ.
                reasoning_parts.append(content)
                yield StreamEvent(kind="thought", text=content)
                content = None
            if content:
                content_parts.append(content)
                visible = reasoning.feed(content)
                if visible:
                    yield StreamEvent(kind="content", text=visible)
                hidden = reasoning.take_hidden()
                if hidden:
                    reasoning_parts.append(hidden)
                    yield StreamEvent(kind="thought", text=hidden)
            tool_deltas = getattr(delta, "tool_calls", None)
            if tool_deltas:
                accumulator.add(tool_deltas)

        tail = reasoning.flush()
        if tail:
            yield StreamEvent(kind="content", text=tail)
        hidden = reasoning.take_hidden()
        if hidden:
            reasoning_parts.append(hidden)
            yield StreamEvent(kind="thought", text=hidden)

        raw_content = "".join(content_parts)
        content = strip_reasoning(raw_content)
        tool_calls = accumulator.result()
        # Некоторые модели (особенно small/reasoning) кладут весь ответ в
        # reasoning/think и оставляют content пустым. Не теряем ответ.
        if not content and not tool_calls:
            fallback = _fallback_visible_reasoning(
                "".join(reasoning_parts) or raw_content
            )
            if fallback:
                logger.debug(
                    f"{model}: пустой content, использован текст из reasoning"
                )
                content = fallback
                # Чтобы ответ был виден не только в final, но и в потоковом UI.
                yield StreamEvent(kind="content", text=content)

        response = LLMResponse(
            content=content,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            model=model,
            usage=usage,
        )
        yield StreamEvent(kind="final", response=response)

    @staticmethod
    def _is_reasoning_delta(delta: Any) -> bool:
        """Дельта целиком относится к рассуждениям модели?"""
        for attr in ("reasoning_content", "reasoning"):
            if getattr(delta, attr, None):
                return True
        return False

    # ---------------------------------------------------------------- parsing
    @staticmethod
    def _parse_response(resp: Any) -> LLMResponse:
        choice = resp.choices[0]
        msg = choice.message
        tool_calls: list[ToolCall] = []
        for raw in (getattr(msg, "tool_calls", None) or []):
            try:
                tool_calls.append(ToolCall.from_litellm(raw))
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Не удалось разобрать tool_call: {exc}")

        usage: dict[str, Any] = {}
        if getattr(resp, "usage", None):
            usage = {
                "prompt_tokens": getattr(resp.usage, "prompt_tokens", 0),
                "completion_tokens": getattr(resp.usage, "completion_tokens", 0),
                "total_tokens": getattr(resp.usage, "total_tokens", 0),
            }

        raw_content = _coerce_text(getattr(msg, "content", "") or "")
        content = strip_reasoning(raw_content)
        if not content and not tool_calls:
            thought = _coerce_text(
                getattr(msg, "reasoning_content", None)
                or getattr(msg, "reasoning", None)
                or ""
            )
            fallback = _fallback_visible_reasoning(thought or raw_content)
            if fallback:
                content = fallback
        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            finish_reason=choice.finish_reason or "stop",
            model=getattr(resp, "model", ""),
            usage=usage,
            raw=resp,
        )
