# Модули Немуси: тяжёлые опциональные подсистемы

## Проблема

Сейчас всё, что умеет Немуся, живёт в одном процессе и одном окружении:

- скиллы (`nemus/skills/<name>/SKILL.md`, `.agents/skills`) — это только
  инструкции и сценарии;
- плагины (`plugins/*.py`) — лёгкие инструменты, которые грузятся прямо в
  `ToolRegistry` через `register(registry)` или подклассы `Tool`;
- всё остальное — встроенные инструменты в `nemus/core/tools/`.

Этого достаточно для файлов, shell, экрана, браузера и Spotify: у них либо
нет внешних зависимостей, либо они уже в `requirements-core.txt`. Но есть
класс возможностей, которые в эту модель не помещаются:

- нужен отдельный процесс (игровой клиент, Node.js-мост, чужой рантайм);
- нужны тяжёлые или конфликтующие зависимости (нельзя тащить в
  `requirements-core.txt` и `Nemesis.spec`);
- нужен управляемый жизненный цикл: старт по требованию, healthcheck,
  перезапуск с backoff, аккуратное завершение;
- нужен двусторонний поток: события среды внутрь агента и инструменты агента
  наружу;
- нужна изоляция сбоев: падение внешнего процесса не должно ронять GUI,
  `AgentWorker` или polling Telegram.

Пример из задания — «Немуся в Minecraft как отдельный игрок»: подключение к
миру, чтение чата, реплики и голос, простые действия. Это не скилл (нужен
исполняемый мост), не плагин (нужен отдельный процесс и Node/mineflayer) и не
встроенный инструмент (нельзя раздувать ядро).

## Цель

Ввести **модули** — тяжёлые опциональные подсистемы с манифестом,
изолированным окружением, управляемым жизненным циклом и двусторонним мостом.
При этом:

- базовое ядро, `requirements-core.txt` и `Nemesis.spec` не растут;
- `Agent` и `TelegramBot` не получают монолитный код конкретного модуля;
- регистрация модулей и их инструментов живёт в **одном** вспомогательном
  шаге, который вызывают и `build_core()`, и `Core.reload()`;
- сбой или зависание модуля не блокирует главный поток Qt, `AgentWorker` и
  event loop бота;
- все активные действия наружу остаются обычными `Tool` с `RiskLevel` и
  проходят через `PermissionManager.check()`.

## Модуль, плагин, скилл: границы

| | Скилл | Плагин | Модуль |
|---|---|---|---|
| Что это | инструкция и сценарий | лёгкий инструмент | подсистема с процессом |
| Где лежит | `nemus/skills/<name>/` | `plugins/*.py` | `modules/<id>/` |
| Зависимости | нет | уже в ядре | своё окружение |
| Жизненный цикл | нет | живёт с процессом | старт/стоп/рестарт/health |
| Связь с ядром | текст в промпте | `registry.register()` | JSON-RPC + события |
| Сбой | не применимо | ловится в `registry.execute` | изолирован процессом |
| Пример | «как ставить Godot» | `echo_tool` | `minecraft` |

Правило выбора: если возможность можно выразить инструкцией — это скилл; если
это один вызов в текущем процессе — плагин; если нужен отдельный рантайм,
сеть, игра или тяжёлая зависимость — модуль.

## Расположение кода

```
nemus/core/modules/          # каркас, не зависит от конкретных модулей
    __init__.py
    manifest.py              # Pydantic-модели module.yaml
    manager.py               # ModuleManager: discovery, lifecycle, реестр
    transport.py             # stdio-jsonrpc / in-process, конверт JSON-RPC,
                             #   ModuleRpcError, коды ошибок
    adapter.py               # ModuleToolAdapter(Tool)
    events.py                # шина событий, фильтры, дебаунс
    cli.py                   # команды --modules, включая install/check

modules/<module_id>/         # сами модули, вне пакета nemus
    module.yaml
    entry.py                 # адаптер ядра (тонкий, использует каркас)
    worker/                  # изолированный код среды
    data/                    # логи и состояние (в .gitignore)
    .venv/                   # опциональное окружение (в .gitignore)
```

`nemus/core/modules/` — часть ядра и попадает в сборку. `modules/<id>/` —
внешние данные: в `.gitignore` только `modules/*/data/` и
`modules/*/.venv/`, сами манифесты и код коммитятся, но **не** бандлятся в
exe (см. раздел «Сборка»).

## Манифест `module.yaml`

Манифест валидируется Pydantic-моделью в `nemus/core/modules/manifest.py`.
Невалидный манифест не регистрируется и пишет предупреждение в лог — как
сейчас делает `ToolRegistry.load_plugins()`.

```python
# nemus/core/modules/manifest.py (эскиз)
from typing import Any, Literal
from pydantic import BaseModel, Field
from nemus.core.tools.base import RiskLevel

class ModuleRuntime(BaseModel):
    type: Literal["subprocess", "python_worker", "node_worker", "in_process"]
    command: list[str] = Field(default_factory=list)   # ["node", "worker/index.js"]
    cwd: str = ""                                      # относительно modules/<id>
    env: dict[str, str] = Field(default_factory=dict)  # без секретов ядра
    python: str = ""                                   # путь к venv/python модуля
    install_command: list[str] | None = None
    requires: list[str] = Field(default_factory=list)  # для проверки/подсказки

class ModuleTransport(BaseModel):
    type: Literal["stdio-jsonrpc", "tcp-socket", "in-process"]
    address: str = ""              # host:port для tcp
    request_timeout: float = 30.0
    startup_timeout: float = 20.0
    shutdown_timeout: float = 10.0
    max_frame_bytes: int = 1_000_000

class ModuleLifecycle(BaseModel):
    auto_start: bool = False                    # тяжёлые модули — по умолчанию нет
    lazy_start_on_tool: bool = True             # старт при первом вызове инструмента
    restart_policy: Literal["none", "on_failure"] = "on_failure"
    max_restarts: int = 3
    backoff_seconds: float = 2.0
    backoff_max_seconds: float = 60.0
    healthcheck_interval: float = 30.0

class ModuleToolSpec(BaseModel):
    name: str                                   # обязан начинаться с "<id>_"
    description: str
    parameters: dict[str, Any] = {"type": "object", "properties": {}}
    risk: RiskLevel = RiskLevel.DANGEROUS       # по умолчанию активные действия
    timeout: float = 30.0
    rate_limit: int = 0                         # вызовов за window_seconds, 0 — без лимита
    window_seconds: float = 60.0

class ModuleEventSpec(BaseModel):
    name: str
    debounce_ms: int = 0
    min_interval_ms: int = 0
    max_per_minute: int = 60
    drop_self: bool = True                      # не эхо собственных сообщений

class ModuleManifest(BaseModel):
    id: str                                     # ^[a-z][a-z0-9_]{1,31}$
    name: str
    version: str
    description: str = ""
    runtime: ModuleRuntime
    transport: ModuleTransport
    lifecycle: ModuleLifecycle = Field(default_factory=ModuleLifecycle)
    tools: list[ModuleToolSpec] = Field(default_factory=list)
    events: list[ModuleEventSpec] = Field(default_factory=list)
```

Пример для Minecraft (сокращённо):

```yaml
id: minecraft
name: Немуся в Minecraft
version: 0.1.0
description: Подключается к серверу отдельным игроком, читает чат и действует.
runtime:
  type: node_worker
  command: ["node", "worker/index.js"]
  cwd: "worker"
  install_command: ["npm", "ci", "--omit=dev"]
  requires: ["node >= 20"]
transport:
  type: stdio-jsonrpc
  request_timeout: 20
lifecycle:
  auto_start: false
  lazy_start_on_tool: true
  restart_policy: on_failure
  max_restarts: 3
  healthcheck_interval: 30
tools:
  - name: mc_status
    description: Показывает, подключена ли Немуся к серверу и где она находится.
    risk: safe
    timeout: 5
  - name: mc_send_chat
    description: Отправляет сообщение в игровой чат от имени Немуси.
    risk: medium
    timeout: 10
    rate_limit: 6
    window_seconds: 60
    parameters:
      type: object
      properties:
        text: { type: string, maxLength: 256 }
      required: [text]
  - name: mc_follow_player
    description: Идёт за указанным игроком и держит дистанцию.
    risk: dangerous
    timeout: 120
  - name: mc_disconnect
    description: Отключается от сервера.
    risk: medium
events:
  - name: chat_message
    debounce_ms: 200
    max_per_minute: 120
  - name: player_mention
    min_interval_ms: 5000
  - name: connection_status
  - name: world_event
    max_per_minute: 30
```

## Конфигурация

Добавляется секция `modules` в `nemus/config.py` (Pydantic) и пример в
`config/config.example.yaml`:

```python
class ModuleItemConfig(BaseModel):
    enabled: bool = False
    auto_start: bool | None = None      # None — как в манифесте
    config: dict[str, Any] = Field(default_factory=dict)

class ModulesConfig(BaseModel):
    enabled: bool = True
    dir: str = "modules"
    items: dict[str, ModuleItemConfig] = Field(default_factory=dict)
```

```yaml
modules:
  enabled: true
  dir: "modules"
  items:
    minecraft:
      enabled: false
      auto_start: false
      config:
        host: "127.0.0.1"
        port: 25565
        username: "Nemusya"
        chat_prefix: ""
```

- `modules.items.<id>.config` — словарь значений, который передаётся воркеру
  при `initialize`. Ядро не знает семантику полей: схему для GUI и defaults
  объявляет сам модуль (см. «Настройки модуля в GUI»).
- Переменные окружения работают через существующий `_env_overrides`
  (`NEMUS_MODULES__ITEMS__MINECRAFT__ENABLED=true`,
  `NEMUS_MODULES__DIR=modules`) — отдельный механизм не нужен.
- `("modules", "dir")` добавляется в `PATH_FIELDS`, чтобы `save_config()`
  хранил путь относительным.
- Секреты модулей (токены игровых серверов) не кладутся в `config.yaml`:
  либо в keyring как `module/<id>/<key>`, либо в `modules/<id>/data/` с
  правами пользователя.

## Настройки модуля в GUI

Раньше GUI умел только включать модуль. Теперь модуль объявляет в манифесте
блок ``settings``, и форма настроек строится из него — без знания GUI о
полях конкретной подсистемы.

```yaml
settings:
  - key: sources.chat        # путь в modules.items.<id>.config
    label: Чат GUI
    type: bool
    default: true
    description: Индексировать историю из data/nemus.db.
  - key: embedder
    label: Эмбеддер
    type: select
    default: hash
    options:
      - value: hash
        label: Hash — без зависимостей
      - value: local
        label: FastEmbed — локальная модель
```

Поддерживаемые типы: ``bool``, ``int``, ``float``, ``str``, ``text``,
``select``, ``list``; у числа есть ``min``/``max``/``step``, у ``str`` —
``secret`` (ввод скрыт) и ``placeholder``. ``key`` с точкой создаёт вложенный
словарь: ``sources.chat`` → ``config["sources"]["chat"]``.

Что это меняет в архитектуре:

- ``ModuleManifest.settings`` — единственный источник правды о том, какие
  настройки показывать и какие у них defaults; ``ModuleManifest.default_config()``
  и ``effective_config(raw)`` собирают их, а ``ModuleManager`` передаёт
  воркеру уже объединённый конфиг (явные значения важнее defaults).
- ``settings`` входят в ``fingerprint()``: изменение схемы/defaults
  перезапускает модуль так же, как изменение runtime.
- GUI (``nemus/gui/module_settings.py``) рисует виджеты по типу и пишет
  значения обратно в ``modules.items.<id>.config``; кнопка «Настроить…»
  открывается из вкладки «Модули». Сохранение — общее, через основную
  кнопку «Сохранить», после чего ядро перезапускает модуль.
- Ключи, которых нет в ``settings``, сохраняются как есть: схема может
  расширяться, не ломая уже записанный конфиг.

## Единая сборка и `Core.reload()`

Главное требование: **не дублировать регистрацию** в `build_core()` и
`Core.reload()`. Вводится один шаг синхронизации, который вызывают оба.

```python
# nemus/core/factory.py (эскиз)
def _sync_modules(
    registry: ToolRegistry,
    config: Config,
    manager: ModuleManager,
    *,
    restart: bool = False,
) -> None:
    """Приводит реестр и модули к состоянию, описанному конфигом.

    Идемпотентна: повторный вызов с тем же конфигом ничего не меняет.
    """
    manager.apply_config(config, restart=restart)
    # инструменты модулей живут под префиксом <id>_; менеджер сам решает,
    # какие адаптеры зарегистрировать, а какие снять
    for name in manager.registry_names():
        if name not in registry:
            registry.register(manager.tool_adapter(name))
    for name in list(manager.known_tool_names()):
        if name not in manager.registry_names():
            registry.unregister(name)
```

- `build_core()` создаёт `ModuleManager(config, registry)` **после** базовых
  инструментов, затем вызывает `_sync_modules(..., restart=False)`.
- `Core.reload()` переиспользует существующий `self.modules` (создаёт, если
  его нет), вызывает `_sync_modules(..., restart=True)` и только потом
  пересобирает агента.
- `Core` получает поле `modules: ModuleManager | None`.
- Менеджер владеет адаптерами и транспортом; фабрика не знает деталей
  конкретного модуля. Конкретный `entry.py` — тонкий: он лишь описывает
  маппинг «инструмент → вызов воркера», если декларации в манифесте мало.

Порядок в `build_core()`:

```
registry ← встроенные инструменты
registry ← плагины
manager  ← ModuleManager(config, registry)
_sync_modules(registry, config, manager)      # один шаг
llm, permissions, memory, agent ← как сейчас
```

Порядок в `Core.reload()`:

```
manager.apply_config(config, restart=True)    # остановить лишние, поднять нужные
_sync_modules(registry, config, manager)      # один и тот же шаг
llm, permissions, mcp, agent ← как сейчас
```

Так состояние модулей и реестра не расходится: любое изменение
`modules.items.*` применяется одной функцией.

## Жизненный цикл

```
        disabled
           │ enable
           ▼
      discovered ──install──▶ needs_install
           │                      │ install ok
           │ start                ▼
           ▼                  discovered
       starting ──fail──▶ failed ──backoff──▶ starting
           │ ok
           ▼
        running ──health fail──▶ degraded ──restart──▶ starting
           │ stop
           ▼
        stopping ──▶ stopped
```

Правила:

- `auto_start` берётся из конфига, иначе из манифеста; для тяжёлых модулей по
  умолчанию `false`.
- `lazy_start_on_tool`: первый вызов инструмента запускает модуль и ждёт
  `startup_timeout`; если не поднялся — `ToolResult.failure("модуль не
  запустился: …")`, агент получает понятную ошибку, ядро живёт дальше.
- `restart_policy: on_failure` — не больше `max_restarts` подряд, пауза
  `backoff_seconds` удваивается до `backoff_max_seconds`. Счётчик сбрасывается
  после успешного healthcheck.
- Healthcheck — `ping`/`health` по транспорту с интервалом
  `healthcheck_interval`; таймаут — `request_timeout`.
- `stop()` сначала шлёт `shutdown`, ждёт `shutdown_timeout`, затем
  принудительно завершает процесс. На Windows процесс запускается в Job
  Object, чтобы не оставался сиротой при падении GUI.
- Все переходы пишутся в лог `data/nemus.log` с префиксом
  `Модуль minecraft:`.

## Транспорт и протокол

Основной транспорт — **stdio JSON-RPC 2.0**, по одному JSON-объекту на строку.
Он же используется для `node_worker` и `python_worker`. `tcp-socket` — для
процессов, которые нельзя держать на stdin/stdout. `in-process` — для
тестов и лёгких адаптеров.

Конверт:

```json
{"jsonrpc": "2.0", "id": 17, "method": "invoke",
 "params": {"tool": "mc_send_chat", "args": {"text": "привет"}}}
{"jsonrpc": "2.0", "id": 17, "result": {"ok": true, "content": "отправлено"}}
{"jsonrpc": "2.0", "method": "event",
 "params": {"name": "chat_message", "data": {"player": "Narek", "text": "го"}}}
```

Методы ядро → воркер:

| Метод | Назначение |
|---|---|
| `initialize` | передать `config`, `module_id`, версию протокола |
| `ping` / `health` | healthcheck |
| `invoke` | выполнить инструмент, вернуть `ToolResult` |
| `shutdown` | корректно завершиться |

Уведомления воркер → ядро:

| Метод | Назначение |
|---|---|
| `event` | нормализованное событие среды |
| `log` | строка лога модуля |
| `status` | смена состояния подключения |

Требования к реализации `transport.py`:

- один поток-читатель на модуль; запись под блокировкой;
- `pending: dict[int, threading.Event]`, ожидание с таймаутом — тот же
  приём, что в `AgentWorker._request_confirmation()`;
- лимит `max_frame_bytes`: слишком большая строка отбрасывается, а не ест
  память;
- любое исключение чтения/парсинга — `degraded` и перезапуск по политике,
  а не падение менеджера;
- `ToolResult` из ответа валидируется: `content` — строка, `ok` — bool,
  иначе `failure`.

## Контур «среда → ядро»

1. Воркер подключается к среде и шлёт `event` с нормализованным именем из
   манифеста.
2. `events.ModuleEventBus` применяет фильтры из `ModuleEventSpec`:
   - `drop_self` — не пропускать эхо собственных сообщений;
   - `debounce_ms` — склеивать серию быстрых событий;
   - `min_interval_ms` / `max_per_minute` — антифлуд;
   - неизвестное имя события — в лог и отбросить.
3. Событие попадает в три возможных потребителя, **без прямого обращения к
   UI из фонового потока**:
   - **контекст агента** — `EventBuffer` (ограниченный deque) в менеджере;
     при следующем `Agent.run()` свежие события подмешиваются в промпт так
     же, как заметки (`_recent_notes_block`), и помечаются как «среда», а не
     как реплика пользователя;
   - **инициатива** — при `player_mention`/`world_event` менеджер может
     вызвать существующий `proactive.compose_proactive_message()` и отдать
     текст в колбэк фронтенда; характер и чувства берутся из
     `EmotionStore`, как сейчас;
   - **уведомление** — `on_module_event` колбэк, который фронтенд
     подключает сам.

Фронтенды:

- **GUI** (`nemus/app.py`): новый `ModuleBridge(QObject)` с `Signal(object)`,
  менеджер вызывает `bridge.event.emit(payload)`; слот в главном потоке
  добавляет реплику в чат/озвучивает. Никаких `QWidget` из потока модуля.
- **Telegram**: менеджер вызывает потокобезопасный колбэк бота, который
  кладёт сообщение в его очередь/`asyncio` контур; подтверждения — через
  существующий `ask`/`confirm` с `threading.Event`.
- **Realtime**: события идут в тот же буфер; realtime-сессия получает их как
  системную заметку, а не как голос пользователя.

Событийный буфер ограничен (например, 50 записей и 5 минут), чтобы ночной
флуд игрового чата не раздувал промпт.

## Контур «агент → среда»

Каждый инструмент из `module.yaml` превращается в `ModuleToolAdapter(Tool)`:

```python
class ModuleToolAdapter(Tool):
    def __init__(self, manager, module_id, spec: ModuleToolSpec) -> None:
        self.manager = manager
        self.module_id = module_id
        self.name = spec.name
        self.description = spec.description
        self.parameters = spec.parameters
        self.risk = spec.risk
        self.timeout = spec.timeout

    def execute(self, **kwargs):
        return self.manager.invoke(self.module_id, self.name, kwargs)
```

- `PermissionManager.check()` работает без изменений: `risk` из манифеста,
  `deny`/`auto_allow` — по имени инструмента. Активные действия в мире по
  умолчанию `DANGEROUS`, чтение — `SAFE`.
- Rate limit проверяется в менеджере до отправки; превышение —
  `ToolResult.failure("слишком часто")`, а не исключение.
- Таймаут вызова — `min(spec.timeout, transport.request_timeout)`; по
  таймауту воркер не убивается, но вызов возвращает ошибку, а модуль
  помечается `degraded`, если таймауты повторяются.
- `registry.execute()` уже ловит `Exception` и `SystemExit`; адаптер не
  добавляет вторую ветку обработки, а возвращает `ToolResult.failure`.
- Имена инструментов обязаны начинаться с `<id>_`: это защищает от коллизий
  с встроенными (`screenshot`, `run_shell`) и делает фильтрацию в
  `_sync_modules` однозначной.

## Агентский процесс модуля

Реплики среды не обрабатываются в процессе ядра. Для каждого модуля с
`agent.enabled` ядро поднимает отдельный процесс
`python -m nemus.core.modules.agent_worker` и говорит с ним по stdio JSON-RPC
(тот же транспорт, что у воркера, но с запросами в обе стороны).

- Ядро шлёт `initialize` (снимок конфига, `module_config`, объявленные
  инструменты и agent-политика) и `event`; процесс отвечает `reply` и просит
  `tool.invoke`.
- Всё, что относится к модулю — промпты, реакция на `!auth`, история, память,
  частота ответов — лежит в `module.yaml` (`agent:`) и исполняется в процессе
  модуля. В `nemus/` нет ни строки про Minecraft.
- Процессу доступны только инструменты с префиксом `agent.tool_prefix` и
  только объявленные в манифесте. `run_shell`, файлы и настройки недоступны
  даже при глобальном `full-auto`: неподходящее имя отклоняет хост.
- Своя БД памяти (`agent.memory`) и своя история: Telegram/GUI-диалог не
  попадает в среду модуля, а чужим участникам не отдаются заметки и статус
  хозяина.
- Падение агентского процесса не роняет ядро: следующий `event` поднимает
  его заново; при выключении/остановке модуля процесс гасится.

## Пример: `minecraft`

### Воркер

`modules/minecraft/worker.js` на `mineflayer` (Node.js, ставится через
`npm install` в `modules/minecraft`). Он:

- подключается к серверу из `initialize.config`;
- слушает `chat`, `playerJoined`, `playerLeft`, `death`, `kicked`,
  `end` и шлёт нормализованные `event`;
- выполняет `invoke`:
  - `mc_status` → позиция, здоровье, игроки рядом, соединение;
  - `mc_send_chat` → сообщение в чат (с антифлудом);
  - `mc_follow_player` → идти за игроком с дистанцией и таймаутом;
  - `mc_goto` → координаты/цель с проверкой достижимости;
  - `mc_interact` → открыть дверь/сундук/ударить по блоку в радиусе;
  - `mc_disconnect` → корректный выход.
- на `shutdown` отключается от сервера и завершает процесс.

### Почему это отдельный процесс

- Node.js и `mineflayer` несовместимы с `requirements-core.txt` и сборкой
  PyInstaller;
- падение моста (обрыв, краш нативного модуля) не должно уносить GUI;
- сервер Minecraft может быть недоступен — это штатная ситуация, а не
  ошибка ядра.

### Границы возможностей

**Базовый функционал (первый этап):**

- подключение/отключение, статус;
- чтение чата и упоминаний, ответы в чат;
- следование за игроком и подход к точке;
- простые действия: открыть/использовать блок в радиусе.

**Поэтапные задачи (второй этап, с явными ограничениями):**

- навигация по сложному рельефу — с таймаутом и проверкой «дошёл/застрял»;
- бой и выживание — только по явной команде, с rate limit и подтверждением;
- крафт и инвентарь — отдельные инструменты с валидацией рецепта.

Сложная автономная игра не входит в первый этап: она требует планировщика,
проверки состояния и ограничений по времени, иначе агент будет «играть»
бесконечно и жечь лимиты.

### Голос

Голос остаётся в голосовом слое ядра: ответ агента озвучивается через
`TTSEngine`, а не через воркер. Воркер только доставляет текст в игру, если
это явно попросили (`mc_send_chat`). Так нет второго TTS-стека и расхождения
голосов между GUI и игрой.

## Безопасность и изоляция

- **Зависимости** модуля ставятся только его `install_command` в
  `modules/<id>/.venv` или `modules/<id>/worker/node_modules`; в
  `requirements-core.txt` ничего не добавляется.
- **Воркер среды не доверенный по умолчанию**: он получает только
  `modules.items.<id>.config` и переменные из `runtime.env`. Секреты ядра
  (ключи LLM, токен Telegram) в воркер не передаются.
- **Агент модуля** — процесс ядра, но изолированный: у него нет доступа к
  реестру инструментов напрямую, только RPC-прокси с белым списком
  `agent.tool_prefix`, и своя память. Это не даёт модулю вызвать `run_shell`
  или прочитать чужую историю, даже если он пришлёт такое имя инструмента.
- **Установка** — отдельная явная команда (`--modules install <id>`), а не
  автоматическая при старте. Запуск чужого `npm ci`/`pip install` без
  согласия пользователя недопустим.
- **Сеть** — только та, что нужна модулю; адреса из конфига.
- **Действия наружу** — всегда `Tool` с `RiskLevel`; `DANGEROUS` требует
  подтверждения в GUI/Telegram, `DENY` работает как для встроенных.
- **Флуд и циклы** — rate limit на инструменты и фильтры на события; агент
  уже ограничен `LOOP_REPEAT_LIMIT` и бюджетом времени.
- **Ресурсы** — лимит кадра, таймауты, ограниченный буфер событий, лимит
  рестартов. Зависший воркер не блокирует вызывающий поток дольше таймаута.
- **Завершение** — `shutdown`, затем kill; Job Object на Windows против
  сирот.

## Сборка и `Nemesis.spec`

- `nemus/core/modules/` — часть пакета, попадает в `_internal/` как обычный
  код.
- `modules/` **не** включается в exe: как `config/`, `data/` и `plugins/`,
  она создаётся/читается рядом с `Nemesis.exe`. В `Nemesis.spec` добавляется
  исключение, чтобы случайный `collect_submodules` не затащил воркеры.
- Тяжёлые зависимости модулей не попадают в `hiddenimports`.
- Если модуль не установлен, ядро работает как раньше: менеджер видит
  `modules/<id>/` без манифеста или с `needs_install` и просто не
  регистрирует инструменты.

## CLI и команды

Диспетчер `nemus/__main__.py` получает ветку `--modules` (по образцу
`--telegram` и `--cleanup`):

```
python -m nemus --modules list
python -m nemus --modules status [<id>]
python -m nemus --modules info <id>
python -m nemus --modules enable <id> | disable <id>
python -m nemus --modules install <id>        # явная установка зависимостей
python -m nemus --modules check <id>          # манифест и окружение
python -m nemus --modules start <id> | stop <id> | restart <id>
python -m nemus --modules logs <id> [--tail 100]
```

Вывод — человекочитаемый, с кодами возврата: `0` успех, `1` ошибка
выполнения, `2` ошибка конфигурации (как в `telegram_main.py`).

Telegram (в `telegram_commands.py`, без монолита в `telegram_bot.py`):

- `/modules` — список и статусы;
- `/module <id>` — карточка: версия, состояние, инструменты, последние
  события;
- `/module <id> on|off` — включение/выключение через `save_config()` и
  `Core.reload()`;
- `/module <id> start|stop` — управление жизненным циклом.

Команды меняют конфиг и вызывают тот же `_sync_modules`, а не собственную
логику.

## Данные, логи, очистка

- `modules/<id>/data/` — состояние и логи модуля; в `.gitignore`.
- Логи модуля пишутся в `data/nemus.log` через `logger` с префиксом
  `Модуль <id>:`; объёмные логи воркера — в `modules/<id>/data/worker.log`
  с ротацией.
- `nemus --cleanup` при необходимости учитывает `modules/*/data` отдельным
  проходом с тем же сроком хранения; по умолчанию данные модулей не
  удаляются, чтобы не терять состояние игры.

## Тесты

Тесты — автономные скрипты в `scripts/` (без pytest), как остальной проект:

1. `test_modules_manifest.py` — валидация `module.yaml`, отказ при
   неверном `id`, префиксе инструментов и неизвестном `risk`.
2. `test_modules_manager.py` — discovery, `enable/disable`, идемпотентность
   `_sync_modules`, отсутствие двойной регистрации после `build_core` +
   `reload`.
3. `test_modules_transport.py` — фейковый `in-process` воркер: `invoke`,
   таймаут, битый JSON, превышение кадра, `shutdown`.
4. `test_modules_lifecycle.py` — lazy start, рестарт с backoff, лимит
   рестартов, переход в `failed`, отсутствие сирот (эмуляция).
5. `test_modules_permissions.py` — `safe`/`medium`/`dangerous` проходят
   `PermissionManager` так же, как встроенные; `deny` блокирует.
6. `test_modules_events.py` — дебаунс, антифлуд, `drop_self`, ограниченный
   буфер, отсутствие прямых вызовов UI.
7. `test_modules_config_reload.py` — `NEMUS_MODULES__*`, `save_config()`,
   `Core.reload()` без расхождения реестра.
8. `test_modules_minecraft_contract.py` — контракт протокола на фейковом
   воркере: `initialize`, `chat_message`, `mc_send_chat`, `shutdown`.

Существующие `test_agent_latency.py`, `test_telegram.py`, `test_history.py`
и `test_context_budget.py` должны остаться зелёными: модули не меняют
сигнатуры `Agent.run()` и `Tool`.

## Этапы внедрения

1. **Каркас**: `manifest.py`, `manager.py`, `adapter.py`, `transport.py`,
   `events.py`; один `in_process` модуль-эхо для тестов;
   `_sync_modules` в `build_core`/`reload`.
2. **Процессный транспорт**: `subprocess`/`python_worker`, lifecycle,
   healthcheck, логи, CLI.
3. **Minecraft**: Node-воркер, `mc_status`/`mc_send_chat`/`mc_follow_player`/
   `mc_disconnect`, события чата и подключения.
4. **Фронтенды**: `ModuleBridge` в GUI, команды Telegram, буфер контекста и
   инициатива; при необходимости — вкладка «Модули» в настройках.
5. **Поэтапная автономия**: навигация/бой/крафт с ограничениями и
   подтверждениями.

## Риски и ограничения

- **Сироты процессов** при аварийном завершении GUI — закрываются Job Object
  на Windows и `shutdown`-контрактом.
- **Флуд событий** из игры — фильтры и ограниченный буфер; без них промпт
  раздувается.
- **Блокировки**: любой вызов модуля ограничен таймаутом; иначе инструмент
  может держать `AgentWorker` дольше бюджета запроса.
- **Конфликт имён** инструментов — префикс `<id>_` и проверка в манифесте.
- **Гонка reload**: `_sync_modules` вызывается под блокировкой менеджера;
  агент пересобирается после синхронизации.
- **Недоверенный код** модуля — изоляция процессом и отсутствие секретов
  ядра; полноценная песочница (контейнер) не входит в первый этап.
- **Minecraft-автономия** ограничена: сложная навигация и бой — отдельные
  задачи с проверкой состояния, а не бесконечный цикл.
- В этом документе описано проектирование; реализация, реальный Node-мост и
  игровой сервер не проверялись.
