# План: честные лимиты и параллельные чаты Telegram

**Дата:** 2026-11-29  
**Статус:** утверждённый дизайн → план реализации  
**Дизайн:** `docs/superpowers/specs/2026-11-29-telegram-concurrent-chats-design.md`  
**Порядок:** Stage 1 → рестарт `NemusTelegram` → Stage 2 → рестарт `NemusTelegram`.

## Ограничения

- Никаких `git add`, коммитов, пушей и PR: пользователь не просил.
- Не трогать чужие uncommitted-правки; не делать `git checkout`, `git restore`, `git clean`.
- Имя пользователя в тексте — только `Нарек` / `Нар`.
- Рестарт демона выполняется **сразу после каждого этапа**, не дожидаясь окончания активной задачи (разрешение Нарека получено).
- Каждый этап начинается с падающего регрессионного теста; если тест падает не по ожидаемой причине — сначала чиним тест/окружение, потом код.
- Фразы «это лимит отдельных маршрутов, а не поломка Немуси» и «быстрые ответы продолжают работать» — дословные ориентиры пользовательского текста, не лозунги.

## Stage 1 — честная формулировка лимитов и понятная очередь

### Шаг 1.1 — падающий тест на смешанный 429

Файл: `scripts/test_rate_limit_handling.py`.

Добавить тест `test_error_text_distinguishes_short_and_long_limits()` с вводом в формате, который реально видит пользователь:

```text
gemini/gemini-3.5-flash-lite: пауза после лимита ещё 13 с
gemini/gemini-3.5-flash: 429 RESOURCE_EXHAUSTED: "retryDelay": "49558s"
openrouter/google/gemma-4-31b-it:free: пауза после лимита ещё 150 с
```

Ожидаемые проверки:

- в результате есть `13 с`, `150 с`, `~13 ч`;
- отдельным вызовом `error_text("gemini/gemini-3.5-flash: пауза после лимита ещё 49558 с")` проверяется, что уже сжатый upstream-текст тоже даёт `~13 ч`, а не «неизвестная ошибка»;
- нет `повтор не поможет`, нет «ИИ не работает» и нет вывода, что квота кончилась у всех моделей;
- есть уточнение, что это лимит отдельных маршрутов, а не поломка Немуси;
- есть совет повторить после коротких пауз и отдельно — добавить ключ/другую модель для долгого лимита.

Сохранить существующий тест `test_error_text_does_not_advise_retry_on_limit()` для чистого `upstream_provider_shared_pool`: там по-прежнему не должно быть «Попробуй повторить», но должно остаться предложение ключа/другой модели.

**Критерий падения до кода:** новый тест падает на текущем `error_text()`, потому что он видит `лимит`/`квота` и выдаёт одну фразу «Лимит провайдера: повтор не поможет…», не различая 13 с / 150 с / ~13 ч.

### Шаг 1.2 — минимальная правка `telegram_ux.py`

Файл: `nemus/core/telegram_ux.py`.

- В `_short_reason()` добавить разбор уже сжатых форм:
  - `пауза после лимита ещё (\d+) с`;
  - `сброс через ~(\d+) ч` (не терять при повторном проходе);
  - существующий `"retryDelay": "(\d+)s"` оставить.
- Сохранить классификацию: `>= 3600 с` → `квота исчерпана, сброс через ~N ч`; `1..3599 с` → `лимит 429, повторить через N с`; `upstream_provider_shared_pool` → отдельная строка про общий пул и свой ключ.
- В `error_text()` собирать совет из всех трёх категорий, а не из одного флага `limited`:
  - короткие паузы → перечислить секунды и сказать, что повтор после них имеет смысл;
  - долгий лимит → назвать конкретный маршрут и примерное время сброса;
  - общий пул/постоянный лимит → ключ или другая модель;
  - добавить фразу, что Немуся работает через другие модели/быстрые ответы.
- Для не-лимитных ошибок оставить прежний совет «Попробуй повторить или сформулируй проще».
- Не менять `nemus/core/llm.py`: `per-model cooldown`, `retryable=False` и общий пул уже работают правильно.

### Шаг 1.3 — падающий тест на очередь

Файл: `scripts/test_telegram.py`, рядом с `test_last_tasks_set_inside_lock()` (строка ~3604).

Добавить `test_queue_notification_counts_waiting_tasks()`:

- Использовать тот же лёгкий `_Bot`, который собирает `sent`;
- держать `bot._task_lock` захваченным;
- запланировать две задачи из чата `1` и одну из чата `2` через `bot._run_task_for(...)`;
- после `await asyncio.sleep(0.05)` проверить, что:
  - у первой queued-задачи в тексте есть `задача №2` и `в очереди: 1 задача`;
  - у второй — `задача №3` и `в очереди: 2 задачи`;
  - у задачи из чата `2` — `задача №1 в очереди (в очереди: 1 задача)` и фраза «отвечаю другому пользователю»;
  - старые `bot._last_tasks[1]` / `bot._last_task_ids[1]` не перетёрты, пока lock не отпущен.
- Отпустить lock и дождаться все задачи, чтобы тест не оставлял фон.

**Критерий падения до кода:** текущий код шлёт одно сообщение «⏳ Ещё выполняю предыдущую задачу — это сообщение в очереди.» без номеров и счётчиков; новый тест падает по отсутствию `№2`, `№3`, `1 задача`, `2 задачи`.

### Шаг 1.4 — минимальная правка `_run_task_for()`

Файл: `nemus/core/telegram_bot.py`, блок `5706..5717`.

- Добавить в `__init__` рядом с `_task_lock`: `self._waiting_total: int = 0` и `self._waiting_by_chat: dict[int, int] = {}`.
- До проверки `self._task_lock.locked()` увеличить оба счётчика; уменьшить в `finally`, гарантированно охватывающем и ветку «lock занят», и весь `async with self._task_lock`.
- В ветке «lock занят» отправлять:
  - тот же чат: `⏳ В этом чате выполняется задача №{текущая}; ваша задача №{новый номер} в очереди (в очереди: {n} задача/задачи/задач).`;
  - другой чат: `⏳ Сейчас отвечаю другому пользователю; ваша задача №{новый номер} в очереди (в очереди: {n} задача/задачи/задач).`.
- Номер задачи для уведомления брать как `self._task_seq.get(chat_id, 0) + self._waiting_by_chat[chat_id]` (счётчик уже увеличен на эту задачу); текущий номер — `self._current_task_id`, если он относится к этому чату.
- Склонение сделать маленькой локальной функцией (`1 задача`, `2 задачи`, `5 задач`).
- Не трогать порядок присваиваний `_task_seq`, `_last_tasks`, `_last_task_ids` внутри lock — это закреплено `test_last_tasks_set_inside_lock()`.
- Сообщение об ошибке отправки уведомления остаётся `logger.warning`, задача не теряется.

### Шаг 1.5 — проверка Stage 1 и рестарт

Команды (все из корня репозитория):

```bash
venv/Scripts/python.exe scripts/test_rate_limit_handling.py
venv/Scripts/python.exe scripts/test_telegram.py
venv/Scripts/python.exe -m ruff check .
```

Если зелёные — **сразу** перезапустить `NemusTelegram` (`schtasks /End /TN NemusTelegram` + `schtasks /Run /TN NemusTelegram` через доступный способ) и проверить:

```bash
venv/Scripts/python.exe -m nemus --telegram --health
```

В `data/nemus.log` свежая строка `Telegram: бот @nemodesktop_bot слушает сообщения.` и heartbeat после рестарта. Если рестарт/health недоступен — сообщить прямо, не выдавать этап за проверенный вживую.

**Контрольная точка Stage 1:** два новых теста зелёные, старые тесты не ослаблены, демон перезапущен, health получен. Код Stage 2 ещё не писать.

## Stage 2 — `ChatSession` на чат, параллельная работа чатов

Все тесты этого этапа пишутся до production-кода. Если какой-то тест требует слишком много инфраструктуры, допустим минимальный fake, но он обязан проверять именно изоляцию чатов, а не просто отсутствие исключения.

### Шаг 2.1 — тест двух параллельных задач

Файл: `scripts/test_telegram.py`, новый `test_two_chats_run_in_parallel()`.

- Создать два чата `1` и `2`.
- Подменить создание сессий/агентов так, чтобы `Agent.run()` чата `1` ждал `threading.Event`, выставляемый `Agent.run()` чата `2`; таймаут 5 с.
- Запустить `bot._run_task_for(...)` для обоих чатов одновременно.
- Проверить, что оба `run()` вошли в выполняемое состояние до снятия события: сегодня это невозможно из-за одного `self._task_lock` → тест должен упасть по таймауту/неполному списку.
- Проверить, что у чатов разные объекты `memory`, `agent`, `session_id` и разные истории (`_prepare_session` не переключает общий агент).

### Шаг 2.2 — тест маршрутизации инструментов

Файл: `scripts/test_telegram.py`, новый `test_tools_target_the_owning_chat_under_load()`.

- Пока «работает» чат `1`, инструмент из чата `2` (`send_telegram` / `react_telegram` / `create_poll`) должен адресоваться к чату `2`.
- Проверить через fake `bot.send_file`, `bot.react_current`, `bot.create_poll`, что `chat_id`/контекст `== 2`, а не `1`.
- Сегодня `nemus/core/tools/telegram.py` берёт активный чат из globals бота → тест падает.

### Шаг 2.3 — тесты `ask_user`, `/new`, Stop

Файл: `scripts/test_telegram.py`, новые тесты:

- `test_ask_user_routes_to_own_chat()`: два агента одновременно ждут ответа; future ключуется по `(chat_id, user_id, namespace)`, ответ в чате `2` не разблокирует вопрос чата `1`.
- `test_new_session_is_per_chat()`: `/new` в чате `2` разрешён, пока задача чата `1` в lock; в чате `1` по-прежнему запрещено, пока его собственная задача не закончилась.
- `test_inline_stop_does_not_stop_other_chat()`: inline Stop из чата `2` выставляет только `session[2].stop_event`; `session[1].stop_event` не тронут.
- Обновить `test_stop_cancels_running_task()` так, чтобы полный `bot.stop()` проходил по всем сессиям и посылал явное сообщение об отмене в чаты ожидающих задач. Сохранить исходный смысл: stop глушит polling и останавливает агентский поток.

### Шаг 2.4 — тесты download/WebApp/звонка

- `scripts/test_telegram.py`: `test_download_events_use_session_progress()` — два `DownloadEvent` с разными `task_id` рисуются в разных `active_progress`.
- `scripts/test_webapp.py`: `test_webapp_call_uses_user_session()` — WebApp-звонок пользователя A берёт `last_chat_id` из профиля и сессию A; сессия B не сдвигается.
- `scripts/test_telegram_features.py`: подтвердить, что `call_turn()` использует `session[chat].agent_lock`, а не глобальный `self._agent_lock`.

### Шаг 2.5 — структура `ChatSession`

Файл: `nemus/core/telegram_bot.py`.

- Добавить `@dataclass` `ChatSession` с полями из дизайна: `chat_id`, `memory`, `agent`, `session_id`, `inbox_lock`, `task_lock`, `pending`, `pending_asks`, `pending_attachments`, `brainstorm`, `settings_message`, `settings_pending`, `last_task`, `last_task_id`, `task_seq`, `task_sources`, `stop_event`, `current_task_id`, `current_task_chat`, `draft_id`, `draft_chat_id`, `active_progress`, `active_context`, `stop_note_task`, `agent_thread`, `agent_lock`, `hints_shown`, `hints_muted`, `download_rows`, `base_system_suffix`, `base_notes_file`.
- На боте оставить `self._sessions: dict[int, ChatSession]` и `self._download_chat_by_task: dict[str, int]`.
- `_session_for(chat_id)` создаёт сессию лениво: отдельный `Memory` на тот же `telegram.db` (WAL, `check_same_thread=False` уже есть), отдельный `Agent` с теми же `config`, `core.llm`, `core.registry`, `core.permissions`, `core.modules`; `ask`/`confirm` биндятся к `(chat_id, session)` через `functools.partial` или `contextvars`.
- `_prepare_session(chat_id)` и `_new_session_for_chat(chat_id)` работают с `session.memory` / `session.agent`; `core.agent` и GUI-агент не трогаются.
- TTL/LRU не добавлять: сессии живут до рестарта процесса (решение зафиксировано).

### Шаг 2.6 — перенести состояние и locks

Файл: `nemus/core/telegram_bot.py`.

- `self._task_lock` / `self._inbox_lock` заменить на `session.task_lock` / `session.inbox_lock` во всех путях, включая `/new`, `/retry`, `/btw`, status, inline-кнопки, `_run_task_for()`, `_record_user_message()`, `_history_excerpt()`.
- Per-task scalars (`_chat_id`, `_user_id`, `_message_id`, `_stop_event`, `_current_task_id`, `_current_task_chat`, `_draft_id`, `_draft_chat_id`, `_active_progress`, `_active_context`, `_agent_thread`, `_reaction_set`, `_stop_note_task`) читать/писать через текущую сессию. Старые поля бота допустимы только как зеркало для логов/совместимости тестов и **не используются для принятия решений**.
- В `finally` `_run_task_for()` чистить поля сессии, а не globals.
- `_notify_chat_id` инициализируется из конфига один раз и больше не перезаписывается каждой задачей (`self._notify_chat_id = chat_id` удалить). Автопилот и уведомления используют сессию `_notify_chat_id`; `notify_chat_id` property остаётся для reminder scheduler.
- Minecraft-агент получает отдельный `Memory`, а не курсор Telegram-сессии; `_mc_game_lock` оставить отдельным.

### Шаг 2.7 — явно передавать чат в инструменты

Файлы: `nemus/core/telegram_bot.py`, `nemus/core/tools/telegram.py`.

- Ввести `contextvars.ContextVar` для `chat_id`, `message_id`, `user_id`; выставлять их перед запуском агента, копировать контекст через `contextvars.copy_context()` и запускать агент в потоке через `ctx.run(...)`, чтобы инструменты в потоке видели свой чат; в `finally` контекст сбрасывается.
- `current_chat_id`, `_chat_target()` и публичные `send_file`, `react_current`, `create_poll` сначала читают contextvar, потом session-поля, и только в последнюю очередь `_notify_chat_id`.
- Инструменты в `nemus/core/tools/telegram.py` продолжают вызывать эти методы бота, но больше не зависят от «последнего тронутого чата»: конфликт двух агентов устраняется contextvar + session.
- `_update_download()` определяет чат по `task_id` через `_download_chat_by_task` и обновляет progress именно этой сессии.

### Шаг 2.8 — обновить старые тесты без ослабления смысла

Файлы:

- `scripts/test_context_summary.py:278-319` — серийная изоляция `ChatSession`, ожидаемое поведение то же.
- `scripts/test_telegram.py:340-354`, `2358-2395`, `3350-3370`, `3504-3545`, `3604-3674` — заменить обращения к globals на session/fake session там, где тест проверяет старое расположение состояния.
- `scripts/test_telegram_features.py`, `scripts/test_webapp.py`, `scripts/test_modules.py` — только если падают из-за переноса lock/состояния.

Запрещено удалять assertion ради зелёного цвета: если assertion проверял «Stop останавливает задачу», он должен проверять это для всех сессий.

### Шаг 2.9 — проверка Stage 2 и рестарт

Команды:

```bash
venv/Scripts/python.exe scripts/test_telegram.py
venv/Scripts/python.exe scripts/test_context_summary.py
venv/Scripts/python.exe scripts/test_telegram_features.py
venv/Scripts/python.exe scripts/test_webapp.py
venv/Scripts/python.exe scripts/test_modules.py
venv/Scripts/python.exe -m ruff check .
```

Затем **сразу же** перезапустить `NemusTelegram` и повторить:

```bash
venv/Scripts/python.exe -m nemus --telegram --health
```

Проверить свежую строку listens-сообщения в `data/nemus.log`. Про live-игру Minecraft ничего не обещать: `mc.enabled: false`, а LAN-адрес раньше давал `ETIMEDOUT`; если живая проверка недоступна — написать прямо.

## Что делать при падении

1. Воспроизвести конкретный тест и прочитать traceback; не чинить «на всякий случай».
2. Если падает несколько тестов — сначала восстановить зелёный Stage 1, потом двигать Stage 2.
3. После любого production-изменения в `telegram_bot.py` перезапуск демона делается только после прохождения всего набора этапа (или сразу, если этап уже зелёный), как просил Нарек.
4. Не коммитить и не пушить.

## Итоговый отчёт Нареку

- Реально запущенные команды и их результат.
- Что изменилось в пользовательском тексте про 429 (с доказательством из лога: 22:13/22:14/22:30).
- Что именно теперь работает параллельно: два чата, инструменты, `ask_user`, `/new`, Stop, download/WebApp.
- Состояние демона: перезапущен / health-ответ / свежая строка в логе.
- Явно: коммитов, пушей и PR нет; живая проверка Minecraft не выполнялась (если не выполнялась).
