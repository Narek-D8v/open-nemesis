# Модуль «Гиперпамять» (`memory`)

Дата: 01.12.2026. Статус: реализовано (этапы 1–3), см. «Реализация» в конце.

## Проблема

`Memory` в ядре хранит короткий диалог, заметки и дневник — этого хватает,
чтобы помнить последние недели, но не годы. Полноценная долгая память тянет
за собой модель эмбеддингов, индекс, ночную консолидацию и свою БД. Если
делать это в ядре, в `requirements.txt` появятся ONNX/torch, старт вырастет,
а любой сбой индексации начнёт ронять Telegram-бота.

Поэтому это модуль: отдельный процесс, своя БД, свой воркер, наружу — только
несколько инструментов.

## Что даёт

- «Помнишь, мы говорили про…» — поиск по всем чатам, заметкам и дневнику,
  а не по последним 20 сообщениям.
- Устойчивые факты: «Нарек не любит лук», «у неё аллергия на пыль» — с датой
  и источником, а не случайная цитата.
- Ночная консолидация: дедупликация, дневные и недельные выжимки, забывание
  мусора. Память не растёт бесконечно.
- Ответ с опорой на источник: дата, тип, фрагмент. Меньше выдумок.

## Границы

| Что | Где |
|---|---|
| Тяжёлая модель эмбеддингов | модуль, свой venv |
| Индекс и история | `modules/memory/data/memory.db` |
| Чтение чатов/заметок/дневника | read-only, по путям из конфига |
| Инструменты наружу | `memory_recall`, `memory_remember`, `memory_forget`, `memory_status`, `memory_consolidate` |
| Агентский контур | не нужен (`agent.enabled: false`) |

Ядро не получает ни модели, ни индекса: только 5 инструментов. Модуль не
пишет в БД ядра вообще — открывает их в режиме `mode=ro`.

## Манифест

```yaml
id: memory
name: Гиперпамять
version: 0.1.0
description: Долгая память по чатам, заметкам и дневнику.
runtime:
  type: python_worker
  command: [".venv/Scripts/python.exe", "worker.py"]   # POSIX: .venv/bin/python
  install_command: [".venv/Scripts/python.exe", "-m", "pip", "install", "-r", "requirements.txt"]
  requires: ["Python 3.11+", "~300 МБ на локальную модель"]
transport:
  type: stdio-jsonrpc
  request_timeout: 30
  startup_timeout: 45
lifecycle:
  auto_start: true
  lazy_start_on_tool: false
  restart_policy: on_failure
tools:
  - name: memory_recall
    risk: safe
    parameters: query, limit, since, kinds, deep
  - name: memory_remember
    risk: safe
    parameters: text, importance, source
  - name: memory_forget
    risk: dangerous
    parameters: query, id
  - name: memory_status
    risk: safe
  - name: memory_consolidate
    risk: medium
agent:
  enabled: false
```

`auto_start: true` и `lazy_start_on_tool: false`: индекс должен обновляться
сам, даже если инструменты не вызывают.

## Состав воркера

```
modules/memory/
  module.yaml
  worker.py            # stdio JSON-RPC, тот же протокол, что у Minecraft
  ingest.py            # адаптеры источников и watermark
  embedder.py          # local (fastembed) | openai | gemini
  store.py             # SQLite, FTS5, векторный поиск
  consolidate.py       # дедуп, факты, выжимки, забывание
  requirements.txt
  data/memory.db
```

Зависимости: `fastembed` (ONNX, без torch), `numpy`, `pyyaml`. Векторный
поиск — brute-force по float32-блобам: при 60–200 тыс. чанков это десятки
миллисекунд и не требует FAISS/sqlite-vec. Если упрёмся — добавим
`sqlite-vec` без смены контракта.

## Схема БД

```sql
sources(id, kind, ref, hash, mtime, watermark, indexed_at)
chunks(id, source_id, kind, ts, speaker, text, embedding BLOB,
       importance, use_count, last_used, dedup_key)
chunks_fts USING fts5(text, content='chunks', content_rowid='id')
facts(id, subject, predicate, object, confidence,
      valid_from, valid_to, source_chunk)
summaries(id, period, start_ts, end_ts, text, embedding)
jobs(id, kind, payload, attempts, run_after, done_at)
meta(key, value)
```

`kind`: `chat`, `note`, `diary`, `summary`, `fact`, `file`.
`watermark` — rowid/mtime последнего прочитанного сообщения, чтобы
инкрементальный проход не перечитывал всё.

## Индексация

1. **Источники (pull, read-only).** Пути берутся из конфига:
   `config.memory.database`, `telegram.db` рядом с ней, `notes_file`,
   `character.diary_file`. Открытие: `sqlite3.connect("file:...?mode=ro",
   uri=True)`, `PRAGMA query_only=1`, `busy_timeout=5000`. Схема проверяется
   по `meta.schema_version`; незнакомая — источник пропускается с warning,
   ядро не трогаем.
2. **Чанкинг.** Одно сообщение/запись — один чанк, но не длиннее 800
   символов (длинное режем с перекрытием 80). В чанк входят спикер и время.
   Служебные сообщения, команды `/…`, пустые и слишком короткие — пропуск.
3. **Секреты.** Перед записью — `redact_secrets`; совпадения с
   `privacy.skip_patterns` (пароли, токены, номера карт) не индексируются,
   а в `jobs` пишется счётчик пропусков без текста.
4. **Эмбеддинги.** Батчами по 32, нормализованные float32. Ошибка модели —
   чанк остаётся без вектора, job повторяется с backoff; текстовый поиск
   продолжает работать.
5. **Расписание.** Инкремент каждые 5 минут и при старте; ночная
   консолидация в `consolidation_hour` (по умолчанию 04:00).

## Консолидация

Порядок ночного прохода:

1. **Дедуп.** Косинус > 0.97 с существующим чанком → слияние: `use_count`,
   более ранний `ts`, `importance = max`.
2. **Факты.** LLM-проход по чанкам за сутки, строгий JSON:
   `{subject, predicate, object, confidence, source_chunk, valid_from}`.
   Факт с тем же `(subject, predicate)`, но другим `object`, закрывает
   старый: `valid_to = now`. Факты не удаляются забыванием.
3. **Выжимки.** День → неделя → месяц. Выжимка хранится как чанк
   `kind=summary` с высоким `importance`; исходные бытовые чанки после
   этого можно забывать быстрее.
4. **Забывание.** Оценка
   `score = importance * exp(-Δt / τ) + 0.15 * log(1 + use_count)`,
   `τ = forget_after_days`. Ниже порога — удаление, кроме фактов, выжимок и
   чанков, помеченных `memory_remember`.
5. **Потолок.** `max_chunks` (200 000). При переполнении первыми уходят
   самые низкие `score`, затем самые старые.
6. **Обслуживание.** `PRAGMA optimize`, `VACUUM` не чаще раза в неделю.

## Поиск

`memory_recall(query, limit=6, since=None, kinds=None, deep=False)`

1. Эмбеддинг запроса; косинус по всем векторам (numpy) → топ-40.
2. FTS5 BM25 по тем же фильтрам → топ-40.
3. Объединение и переранжирование:
   `0.55 * cos + 0.20 * bm25_norm + 0.15 * recency + 0.10 * importance`.
4. Дедуп по `dedup_key` и по источнику (не отдавать 5 кусков одного дня).
5. `deep=True` — LLM-реранк топ-20 и сжатие до бюджета 1200 символов.
6. Формат ответа: `[дата, kind] фрагмент`, до `limit` строк, плюс
   `confidence` для фактов. Никаких полных простыней в контекст.

`since` понимает `7d`, `2026-11-01`, `today`. `kinds` — список типов.

## Инструменты

- `memory_recall` — основной. Возвращает короткие цитаты с датой и
  источником; пустой результат честно говорит «не помню», а не выдумывает.
- `memory_remember(text, importance=0.8)` — явное «запомни это». Пишет чанк
  с `importance` и не даёт забыть его год.
- `memory_forget(query|id)` — `dangerous`, требует подтверждения ядром.
  Удаляет чанки и, если попросили, связанные факты; выжимки остаются, но
  помечаются «забыто».
- `memory_status` — число чанков/фактов, размер БД, последняя индексация и
  консолидация, очередь ошибок. Нужен для «что ты обо мне помнишь?» и
  диагностики.
- `memory_consolidate` — запустить проход сейчас (после ручного импорта).

## События

Одно: `memory_indexed` (по завершении инкремента, `debounce_ms: 5000`,
`max_per_minute: 6`). GUI показывает «память обновлена: +N фрагментов»;
Telegram не будим. Агенту модуля события не нужны — контура нет.

## Приватность и границы

- Модуль читает только те файлы, что перечислены в его конфиге; запись в
  них запрещена (`query_only`). Это декларативная возможность, а не общий
  доступ к диску.
- Секреты вырезаются до эмбеддинга и до записи. Текст отклонённых чанков
  нигде не сохраняется.
- `sources.files` по умолчанию `false`: индексировать рабочие файлы можно
  только явно, с allow-list путей.
- Чужие личные данные (гости, переписка не с хозяином) не индексируются,
  если `privacy.only_owner: true` (по умолчанию): берутся только сообщения
  владельца и адресованные ему.
- Инструменты возвращают фрагменты, а не весь архив; `memory_status` не
  раскрывает содержимое.
- Никакой записи в БД ядра и никаких сетевых вызовов, кроме выбранного
  эмбеддера. При локальной модели сеть не нужна вообще.

## Конфиг

```yaml
modules:
  items:
    memory:
      enabled: true
      auto_start: true
      config:
        embedder: local            # local | openai | gemini
        model: intfloat/multilingual-e5-small
        db: data/memory.db
        sources:
          chat: true
          notes: true
          diary: true
          files: false
        only_owner: true
        consolidation_hour: 4
        max_chunks: 200000
        forget_after_days: 365
        recall_budget_chars: 1200
        privacy:
          skip_patterns: ["password", "api_key", "token", "card"]
```

## Почему не плагин

- Модель эмбеддингов и ONNX-runtime — сотни мегабайт, которых не должно
  быть в venv ядра.
- Ночная консолидация — долгий batch, а не обработчик сообщения.
- Своя БД и схема; ошибка индексации не должна ронять бота.
- Read-only доступ к БД ядра — отдельная декларативная возможность, которую
  проще ограничить в процессе модуля.

Плагин остаётся для мелкого: «сохрани цитату», «найди в заметках» —
это ядро уже умеет.

## Этапы

1. **Каркас:** воркер, БД, инкрементальный ingest чатов и заметок, локальный
   эмбеддер, `memory_status` и `memory_recall`. Уже даёт «помнишь?».
2. **Факты:** ночная консолидация, `memory_remember`, `memory_forget`,
   дедуп и забывание.
3. **Глубина:** дневник, гибридный реранк `deep`, недельные выжимки,
   `memory_brief` — короткая сводка «что я о тебе знаю» для системного
   промпта (отдельным решением, не в горячем пути).

## Тесты

- чанкинг режет по 800 символов с перекрытием и сохраняет спикера/время;
- watermark не перечитывает старые сообщения и переживает рестарт;
- БД ядра открыта read-only и не меняется после прохода;
- секреты и `skip_patterns` не попадают в `chunks`;
- повторный проход не создаёт дублей;
- противоречащий факт закрывает старый `valid_to`, а не плодит два активных;
- `memory_recall` находит известный факт и честно молчит на выдуманный;
- забывание не трогает факты, выжимки и `memory_remember`;
- падение эмбеддера не ломает текстовый поиск и повторяется с backoff;
- модуль не стартует, если схема источника неизвестна, но ядро живо.

## Реализация

Сделано 01.12.2026, все три этапа сразу.

| Файл | Что делает |
|---|---|
| `modules/memory/module.yaml` | манифест: `python_worker`, 5 инструментов `memory_*`, событие `memory_indexed`, 16 настроек для GUI, без агентского контура |
| `modules/memory/store.py` | SQLite-схема: `chunks`, `chunks_fts`, `facts`, `summaries`, `sources`, `meta`; дедуп, FTS, brute-force векторы, `prune` |
| `modules/memory/embedder.py` | `LocalEmbedder` (fastembed) и `HashEmbedder`; автоматический откат на hash |
| `modules/memory/ingest.py` | инкрементальный ingest `nemus.db`/`telegram.db` (`mode=ro`, `query_only`), заметок и дневника; watermark |
| `modules/memory/consolidate.py` | правила фактов, необязательный LLM, дневные и недельные выжимки, дедуп, забывание |
| `modules/memory/recall.py` | гибридный поиск FTS + векторы, фильтры `since`/`kinds`, сборка цитат |
| `modules/memory/worker.py` | JSON-RPC-воркер, фоновый индексер, 5 инструментов, `memory_indexed` |
| `modules/memory/README.md` | включение, эмбеддеры, приватность, ограничения |
| `modules/memory/requirements.txt` | numpy; fastembed опционален |

Настройки модуля доступны в GUI: «Настройки → Модули → Настроить…»;
форма строится из блока `settings` в манифесте.

Конфиг добавлен в `config/config.example.yaml` и живой `config/config.yaml`
(`enabled: true`, `auto_start: true`, `embedder: hash`). БД модуля лежит в
`modules/memory/data/memory.db` и уже покрыта `.gitignore` (`data/`).

### Отклонения от проекта

- **Эмбеддеры.** В проекте были `local | openai | gemini`; реализованы
  `local | hash`. В venv нет `fastembed`, поэтому живой конфиг работает на
  hash: FTS5 + слабый вектор. API-эмбеддеры не добавлялись, чтобы не тащить
  ключи в модуль.
- **`memory_brief`.** Не делали: вместо отдельной сводки в системный промпт
  агент вызывает `memory_recall` по необходимости. Это дешевле и не раздувает
  каждый запрос.
- **`sources.files`.** Не индексируются: рабочие файлы слишком шумные, а
  заметки и дневник уже покрывают личный контекст.
- **Векторный поиск.** Brute-force numpy, без FAISS/sqlite-vec; рассчитан на
  100–200 тыс. фрагментов.
- **`only_owner`** реализован для `telegram.db`; чат GUI (`nemus.db`) —
  личный по определению.
- **Извлечение фактов** по умолчанию правилами; LLM включается только через
  `fact_model` + `fact_api_key` (litellm), чтобы не требовать сеть.

### Проверка

- `venv/Scripts/python.exe scripts/test_memory_module.py` — `MEMORY MODULE
  TESTS PASSED` (манифест, чанкинг, hash-эмбеддер, read-only ingest,
  watermark, recall, факты, противоречия, забывание, живой процесс воркера).
- `venv/Scripts/python.exe scripts/test_modules.py` — `MODULES TESTS PASSED`
  (старая изоляция Minecraft не сломана появлением второго модуля).
- `ruff check modules/memory scripts/test_memory_module.py` и
  `compileall` — чисто.
- Бот перезапущен: в логе `Модуль memory: запущен`, инструментов стало 86
  (было 81). На реальных данных проиндексировано 934 telegram-фрагмента,
  29 дневниковых, 3 заметки и 22 дневные выжимки.
