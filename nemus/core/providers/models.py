"""Списки моделей по провайдерам с пометкой «бесплатно/платно».

Для GUI (смена провайдера в настройках): модель не нужно помнить наизусть —
комбobox показывает известные модели выбранного провайдера, бесплатные сверху.

Источники:
- OpenRouter — публичный API ``/api/v1/models`` (без ключа), цены из ``pricing``;
  бесплатными считаются только модели с нулевой ценой и входа, и выхода;
- Gemini — список моделей по API-ключу; бесплатный tier есть у Flash и Gemma,
  Pro-модели платные (поэтому не выдаём их за бесплатные);
- Ollama — локальный ``localhost:11434/api/tags`` (модели уже скачаны, они бесплатны);
- llama.cpp — локальные ``.gguf`` из ``llm.llama_cpp.models_dir``;
- Groq и Cerebras — OpenAI-совместимый ``/models`` с ключом в заголовке;
  работают по бесплатному тарифу, поэтому модели помечаются бесплатными
  (для них и существует авто-ротация, когда у Gemini кончился лимит);
- Anthropic/OpenAI — публичных списков без ключа нет, всегда статический фолбэк.

При ошибке сети или пустом ответе возвращается ``STATIC_MODELS`` — приложение
не зависит от доступности внешних API.
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nemus.core.providers.registry import PROVIDER_SPECS
from nemus.utils.logger import logger

if TYPE_CHECKING:
    from nemus.config import Config

#: статический фолбэк: провайдер → [(полное имя модели для конфига, бесплатно?)]
#: имена пишутся так же, как в ``llm.default_model`` — уже с префиксом LiteLLM.
STATIC_MODELS: dict[str, list[tuple[str, bool]]] = {
    "gemini": [
        ("gemini/gemini-3.5-flash-lite", True),
        ("gemini/gemini-3.5-flash", True),
        ("gemini/gemini-3.1-flash-lite", True),
        ("gemini/gemini-3.1-pro-preview", False),
        ("gemini/gemini-flash-latest", True),
        ("gemini/gemini-pro-latest", False),
    ],
    "openrouter": [
        ("openrouter/google/gemma-4-31b-it:free", True),
        ("openrouter/google/gemma-4-26b-a4b-it:free", True),
        ("openrouter/nvidia/nemotron-3.5-super-vl:free", True),
        ("openrouter/cohere/north-mini-code:free", True),
        ("openrouter/nvidia/nemotron-3-ultra-550b-a55b:free", True),
        ("openrouter/anthropic/claude-sonnet-4.6", False),
        ("openrouter/openai/gpt-5-mini", False),
        ("openrouter/deepseek/deepseek-chat", False),
        ("openrouter/qwen/qwen3.7-plus", False),
        ("openrouter/meta-llama/llama-3.3-70b-instruct", False),
    ],
    "anthropic": [
        ("anthropic/claude-haiku-4-5", False),
        ("anthropic/claude-sonnet-4-5", False),
        ("anthropic/claude-opus-4-1", False),
    ],
    "openai": [
        ("gpt-5-mini", False),
        ("gpt-5.4-mini", False),
        ("gpt-5.4", False),
        ("gpt-5-pro", False),
    ],
    # Groq и Cerebras бесплатны в пределах своего лимита — это ровно тот
    # случай, когда авто-ротация полезна. Список ниже — живой каталог Groq
    # на конец 2026: прежние llama-3.x-versatile из API уже удалены.
    "groq": [
        ("groq/openai/gpt-oss-120b", True),
        ("groq/openai/gpt-oss-20b", True),
        ("groq/qwen/qwen3.8-27b", True),
    ],
    "cerebras": [
        ("cerebras/llama-3.3-70b", True),
        ("cerebras/llama3.1-8b", True),
        ("cerebras/qwen-3-32b", True),
    ],
    # NVIDIA NIM (integrate.api.nvidia.com): есть бесплатные лимиты/dev tier.
    # Имена моделей — как в NIM API; LiteLLM берёт провайдера по префиксу.
    "nvidia_nim": [
        ("nvidia_nim/meta/llama-3.3-70b-instruct", True),
        ("nvidia_nim/meta/llama-3.1-8b-instruct", True),
        ("nvidia_nim/nvidia/llama-3.1-nemotron-70b-instruct", True),
        ("nvidia_nim/qwen/qwen2.5-7b-instruct", True),
        ("nvidia_nim/deepseek-ai/deepseek-r1", False),
    ],
    "ollama": [
        ("ollama/llama3.2", True),
        ("ollama/qwen3", True),
        ("ollama/gemma3", True),
    ],
    "llama_cpp": [
        ("llama_cpp/local", True),
    ],
}


def sort_models(models: list[tuple[str, bool]]) -> list[tuple[str, bool]]:
    """Бесплатные сверху, внутри — по алфавиту; без дублей."""
    seen: set[str] = set()
    unique: list[tuple[str, bool]] = []
    for item in models:
        name = item[0]
        if not name or name in seen:
            continue
        seen.add(name)
        unique.append(item)
    return sorted(unique, key=lambda m: (not m[1], m[0].lower()))


def _http_json(
    url: str, timeout: float = 6.0, headers: dict[str, str] | None = None
) -> Any:
    request = urllib.request.Request(
        url, headers={"User-Agent": "nemus", **(headers or {})}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


# ------------------------------------------------------------------ парсеры
#: модели Gemini, которые не годятся для чата/агента (картинки, звук, OCR)
_GEMINI_SKIP = (
    "image",
    "tts",
    "audio",
    "transcribe",
    "live",
    "robotics",
    "computer-use",
    "deep-research",
    "antigravity",
    "lyria",
    "nano-banana",
    "embedding",
)


def _price(pricing: dict[str, Any], key: str) -> float | None:
    """Цена за токен как число; None — провайдер не сказал."""
    raw = pricing.get(key)
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def parse_openrouter(data: Any) -> list[tuple[str, bool]]:
    """Модели OpenRouter: только текстовые, бесплатные — с нулевой ценой.

    Раньше бесплатными считались любые модели с ``prompt <= 0``, поэтому
    роутеры вида ``openrouter/auto`` с ценой ``-1`` (цена неизвестна) и
    музыкальные модели попадали в «бесплатные» и тратили деньги. Теперь
    нужна нулевая цена и входа, и выхода, плюс текстовый вывод.
    """
    out: list[tuple[str, bool]] = []
    for item in (data or {}).get("data", []) or []:
        mid = str(item.get("id") or "").strip()
        if not mid:
            continue
        arch = item.get("architecture") or {}
        outputs = arch.get("output_modalities") or []
        if outputs and "text" not in outputs:
            continue  # картинки/музыка/аудио — не для чата
        if "audio" in outputs or any(
            marker in mid.lower() for marker in ("lyria", "music", "tts")
        ):
            continue  # музыкальные/озвучивающие модели не умеют быть агентом
        params = item.get("supported_parameters") or []
        if params and "tools" not in params:
            continue  # без tool-calling агент на такой модели не работает
        pricing = item.get("pricing") or {}
        prompt_price = _price(pricing, "prompt")
        completion_price = _price(pricing, "completion")
        free = (
            prompt_price == 0
            and completion_price == 0
            and not mid.startswith("openrouter/")
        )
        full = mid if mid.startswith("openrouter/") else f"openrouter/{mid}"
        out.append((full, free))
    return out


def parse_gemini(data: Any) -> list[tuple[str, bool]]:
    """Модели Gemini для чата; бесплатными считаем Flash и Gemma.

    Google даёт бесплатный tier не всем моделям: Pro-модели платные, а
    помечать их «бесплатно» — прямой путь к неожиданным лимитам и счетам.
    """
    out: list[tuple[str, bool]] = []
    for item in (data or {}).get("models", []) or []:
        methods = item.get("supportedGenerationMethods") or []
        if methods and "generateContent" not in methods:
            continue
        name = str(item.get("name") or "").removeprefix("models/").strip()
        if not name or name.startswith("models/"):
            continue
        lowered = name.lower()
        if any(marker in lowered for marker in _GEMINI_SKIP):
            continue
        free = "flash" in lowered or lowered.startswith(("gemma", "gemini-flash"))
        out.append((f"gemini/{name}", free))
    return out


#: минимальный контекст, с которым модель годится агенту: системный промпт
#: и схемы инструментов уже занимают ~19k токенов, поэтому модели вроде
#: allam-2-7b (4k) падают на первом же запросе
MIN_CONTEXT = 16384

#: служебные модели Groq/Cerebras, которые не годятся для чата и агента
_OPENAI_COMPAT_SKIP = (
    "whisper",
    "tts",
    "embedding",
    "embed-",
    "guard",
    "moderation",
    "rerank",
)


def parse_openai_compatible(
    data: Any, provider: str
) -> list[tuple[str, bool]]:
    """Список моделей OpenAI-совместимого ``/models`` (Groq, Cerebras).

    Идентификатор может содержать слэш (``openai/gpt-oss-120b``) — оставляем
    его как есть: LiteLLM берёт провайдера из первого сегмента, остальное
    для него — имя модели. Все модели бесплатные: у Groq и Cerebras работа
    идёт по бесплатному тарифу. Служебные (whisper/tts) и слишком короткие
    по контексту модели отсеиваются: агенту они не подходят.
    """
    out: list[tuple[str, bool]] = []
    for item in (data or {}).get("data", []) or []:
        mid = str(item.get("id") or "").strip()
        if not mid:
            continue
        lowered = mid.lower()
        if any(marker in lowered for marker in _OPENAI_COMPAT_SKIP):
            continue
        context = item.get("context_window") or item.get("context_length")
        try:
            if context and int(context) < MIN_CONTEXT:
                continue
        except (TypeError, ValueError):
            pass
        out.append((f"{provider}/{mid}", True))
    return out


def parse_ollama(data: Any) -> list[tuple[str, bool]]:
    """Локальные модели Ollama — работают офлайн, значит бесплатны."""
    return [
        (f"ollama/{str(item.get('name') or '').strip()}", True)
        for item in (data or {}).get("models", []) or []
        if str(item.get("name") or "").strip()
    ]


def parse_llama_cpp(models_dir: str | Path, model_path: str = "") -> list[tuple[str, bool]]:
    """GGUF-файлы из папки моделей и выбранный в конфиге файл.

    Имя модели — путь относительно корня проекта, чтобы его можно было
    сохранить в ``llm.default_model`` и перенести на другую машину.
    """
    from nemus.config import PROJECT_ROOT

    paths: list[Path] = []
    if model_path:
        paths.append(Path(model_path))
    root = Path(models_dir) if models_dir else None
    if root is not None and root.is_dir():
        paths.extend(
            p
            for p in root.rglob("*")
            if p.is_file() and p.suffix.lower() == ".gguf"
        )

    out: list[tuple[str, bool]] = []
    seen: set[str] = set()
    for path in paths:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        try:
            shown = resolved.relative_to(PROJECT_ROOT).as_posix()
        except ValueError:
            shown = resolved.as_posix()
        name = f"llama_cpp/{shown}"
        if name not in seen:
            seen.add(name)
            out.append((name, True))
    return out


# ------------------------------------------------------------------- живой список
def fetch_models(provider: str, cfg: "Config | None" = None) -> list[tuple[str, bool]]:
    """Живой список моделей провайдера. Бросает исключение при недоступности."""
    if provider == "openrouter":
        return parse_openrouter(_http_json("https://openrouter.ai/api/v1/models"))
    if provider == "gemini":
        key = ""
        if cfg is not None:
            pc = cfg.llm.providers.get("gemini")
            key = (pc.api_key if pc else "").strip()
        if not key:
            raise RuntimeError("нет ключа Gemini")
        return parse_gemini(
            _http_json(
                "https://generativelanguage.googleapis.com/v1beta/models"
                f"?key={key}&pageSize=200"
            )
        )
    if provider in ("groq", "cerebras", "nvidia_nim"):
        key = ""
        if cfg is not None:
            pc = cfg.llm.providers.get(provider)
            key = (pc.api_key if pc else "").strip()
        env_key = PROVIDER_SPECS[provider].env_key
        key = key or os.environ.get(env_key, "").strip()
        if not key:
            raise RuntimeError(f"нет ключа {PROVIDER_SPECS[provider].label or provider}")
        if provider == "groq":
            base = "https://api.groq.com/openai/v1"
        elif provider == "cerebras":
            base = "https://api.cerebras.ai/v1"
        else:
            base = "https://integrate.api.nvidia.com/v1"
        if cfg is not None:
            pc = cfg.llm.providers.get(provider)
            if pc and (pc.api_base or "").strip():
                base = pc.api_base.strip().rstrip("/")
        return parse_openai_compatible(
            _http_json(f"{base}/models", headers={"Authorization": f"Bearer {key}"}),
            provider,
        )
    if provider == "ollama":
        return parse_ollama(_http_json("http://localhost:11434/api/tags", timeout=2.0))
    if provider == "llama_cpp":
        if cfg is None:
            raise RuntimeError("для llama.cpp нужен конфиг с путями к моделям")
        return parse_llama_cpp(
            cfg.llm.llama_cpp.models_dir,
            cfg.llm.llama_cpp.model_path,
        )
    raise RuntimeError(f"для провайдера {provider} нет публичного списка моделей")


def list_models(
    provider: str, cfg: "Config | None" = None
) -> tuple[list[tuple[str, bool]], bool]:
    """Список ``(имя, бесплатно)`` для провайдера и флаг «живой источник».

    Сначала пробуем API провайдера, при любой ошибке — статический фолбэк.
    """
    if provider not in PROVIDER_SPECS:
        return [], False
    try:
        live = fetch_models(provider, cfg)
        if live:
            return sort_models(live), True
        logger.debug(f"Провайдер {provider} вернул пустой список моделей — фолбэк")
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"Список моделей {provider} недоступен ({exc}) — статический")
    return sort_models(STATIC_MODELS.get(provider, [])), False


def static_models(provider: str) -> list[tuple[str, bool]]:
    """Статический фолбэк для провайдера (без сети)."""
    return sort_models(STATIC_MODELS.get(provider, []))


#: сколько живёт кеш списка моделей для авто-ротации, сек
_ROTATION_TTL = 600.0
_rotation_cache: dict[str, tuple[float, list[str]]] = {}

#: признаки «облегчённой» модели: при равной версии она идёт после полной
_LITE_MARKERS = ("lite", "mini", "nano", "small", "flash-8b", "1.5b", "3b")


def _model_version(name: str) -> tuple[int, ...]:
    """Числовая версия из имени модели: gemini-3.5-flash → (3, 5)."""
    tail = str(name or "").split("/")[-1]
    found = re.findall(r"\d+(?:\.\d+)?", tail)
    numbers: list[int] = []
    for item in found:
        numbers.extend(int(part) for part in item.split("."))
    return tuple(numbers[:3])


def rotation_candidates(
    provider: str,
    cfg: "Config | None" = None,
    *,
    exclude: set[str] | tuple[str, ...] = (),
    limit: int = 3,
) -> list[str]:
    """Новейшие бесплатные модели провайдера, которые умеют инструменты.

    Список берётся из живого каталога (или статического фолбэка) и уже
    отфильтрован: только бесплатные и только с tool-calling (OpenRouter
    отдаёт это в ``supported_parameters``, Gemini — все чат-модели).
    Сортировка: сначала новые версии, при равной версии — не «lite».

    Нужна как резерв, когда штатные модели упёрлись в лимит: это не тихая
    подмена выбранной модели, а осознанный переход с сообщением в чат.
    """
    import time

    if provider in ("anthropic", "openai"):
        return []  # у них нет бесплатных моделей: только чужие кредиты
    now = time.monotonic()
    cached = _rotation_cache.get(provider)
    if cached is not None and now - cached[0] < _ROTATION_TTL:
        names = cached[1]
    else:
        models, _live = list_models(provider, cfg)
        free = [name for name, is_free in models if is_free]
        if provider == "gemini":
            # Gemma в Gemini API не умеет function calling: агенту без
            # инструментов она не подходит, поэтому только gemini-*.
            free = [
                name
                for name in free
                if name.split("/", 1)[-1].startswith("gemini")
            ]
        free.sort(
            key=lambda name: (
                _model_version(name),
                not any(marker in name.lower() for marker in _LITE_MARKERS),
            ),
            reverse=True,
        )
        names = free
        _rotation_cache[provider] = (now, names)
    banned = {str(item) for item in exclude}
    return [name for name in names if name not in banned][: max(0, int(limit))]


__all__ = [
    "STATIC_MODELS",
    "fetch_models",
    "list_models",
    "parse_gemini",
    "parse_openrouter",
    "parse_ollama",
    "parse_openai_compatible",
    "parse_llama_cpp",
    "rotation_candidates",
    "sort_models",
    "static_models",
]
