# Немуся (Nemesis)

[![CI Tests & Checks](https://github.com/Narek-D8v/open-nemesis/actions/workflows/tests.yml/badge.svg)](https://github.com/Narek-D8v/open-nemesis/actions/workflows/tests.yml)

Голосовой ассистент для Windows на Python с графическим интерфейсом (PySide6),
LLM-агентом с вызовом инструментов, локальным и облачным голосом.

**Исходный код:** <https://github.com/Narek-D8v/open-nemesis> ·

**Автор:** Narek Haroyan (Narek-D8v) · 

**Лицензия:** GNU GPLv3 (см. `LICENSE`)

## Возможности

- **Диалог с LLM** через [LiteLLM](https://github.com/BerriAI/litellm): Gemini, OpenAI,
  Anthropic, OpenRouter, Groq, Cerebras, Ollama и локальные GGUF через llama-cpp-python.
  Есть автоматический fallback между провайдерами, а при лимитах — ротация
  по новейшим бесплатным моделям с поддержкой инструментов
  (`llm.auto_free_fallback`, `llm.auto_free_limit`). В чат приходит строка
  о том, на какую модель переключилась Немуся; платные модели в ротацию
  не попадают никогда.
  Короткие реплики идут по быстрому пути: без 20k системного промпта, схем
  инструментов и долгих повторов. При включённом характере даже прямое
  «Немуся?» генерирует модель, а не шаблонный ответ.
- **Простой режим для маленьких моделей**: `assistant.simple_mode: auto`
  сам включает его, если в имени модели до 2 млрд параметров (`smollm-135m`,
  `qwen2.5-0.5b`). Тогда системный промпт короткий, инструментов шесть, а
  вызов пишется строкой `ВЫЗОВ: read_file {"path": "data/notes.md"}` — без
  JSON-tool-calls. Правка `SKILL.md` и файла `assistant.prompt_file`
  действует на следующем сообщении, без перезапуска. Подробности —
  [docs/simple-mode.md](docs/simple-mode.md).
- **Инструменты (function calling)**: файлы, оболочка, Python, веб-поиск и загрузка страниц,
  запуск приложений, скриншоты, управление экраном, клавиатура/медиа-клавиши,
  макросы клавиш и кликов (`run_macro`), Spotify, память и саморасширение.
- **Установка приложений, игр и движков**: по прямой просьбе («установи
  Godot») Немуся не ждёт второго «ставь»: сама ищет пакет, ставит через winget
  или официальный установщик и проверяет запуск. Для игры предложит Godot,
  Unity, Unreal или вариант без движка и установит выбранный. Неофициальные
  файлы проверяет встроенным Windows Defender (`scan_file`), не отключая защиту;
  покупку, вход в аккаунт и UAC подтверждает пользователь.
- **Взгляд на экран и управление им**: ассистент может «увидеть» экран
  (`see_screen`) и взаимодействовать с ним (`control_screen` — мышь, клики,
  перетаскивание, прокрутка, ввод текста и горячие клавиши). Если модель умеет
  принимать изображения — ей уходит снимок (`gemini/gemini-3.5-flash`,
  `gpt-5.4`; список vision-моделей — `_KNOWN_VISION` в `core/tools/screen.py`).
  Если модель только текстовая — включается локальный конвейер cv2 + Windows OCR:
  снимок обрабатывается OpenCV, текст и координаты элементов распознаются офлайн,
  и модель работает с ними как с текстом (`screen.vision_mode: auto`).
  Снимок по умолчанию 1:1 с экраном, а `see_screen` отдаёт нумерованный список
  элементов, поэтому `control_screen` умеет нажимать `click_element(id=…)` или
  `click_text(text=…)` — без угадывания координат. Ввод идёт только в АКТИВНОЕ
  окно, поэтому у `control_screen` есть `windows` (список окон, `*` — активное),
  `focus` (вывести окно на передний план по части заголовка) и `hold` (зажать
  клавиши на N секунд): без фокуса нажатия уходят в чужое окно, а одиночный
  `key` не удерживает газ в игре.
- **Макросы ввода**: `run_macro` выполняет последовательность шагов с
  таймингами одним вызовом: `key` (с `hold` — зажать на секунды), `press`,
  `sleep`, `focus`, `click`, `move`, `scroll`, `type`; `repeat` и `interval`
  повторяют маршрут. Удачные маршруты сохраняются под именем в
  `<tools.workspace>/macros`: `save`, `list`, `show` (шаги для правки), `run`
  по имени и `delete`. Шаги проверяются до первого нажатия, а зажатые клавиши
  отпускаются даже при сбое — клавиша не «залипает». `list`/`show`
  предупреждают, если окно макроса сейчас не открыто, и такой макрос не
  запустится на шаге `focus`.
- **Голос**:
  - wake word «Немуся» (Vosk, офлайн). Слушается постоянно — с запуска
    приложения и даже когда кнопка «Слушать» выключена; по слову активации
    запускается Realtime-диалог (или обычное прослушивание, если
    `voice.realtime.wake_activates: false`). Слова можно вводить кириллицей
    или латиницей; имена вне словаря Vosk разбиваются на близкие слова
    («немуся» → «не муся»), а незнакомые слушаются в open-vocabulary режиме;
  - по слову активации можно запускать навыки (навыки wake word): время,
    YouTube, Spotify (открыть/воспроизвести/пауза) и свои через
    `voice.wake_word.skills` в `config.yaml` — опасные действия отдаются
    агенту на подтверждение;
  - распознавание речи — облачный Gemini (`gemini-3.5-transcribe`) при наличии
    ключа Gemini, затем OpenAI (`gpt-4o-mini-transcribe`): голосовые Telegram
    уходят в API напрямую (OGG/Opus, без ffmpeg и скачивания модели), ответ —
    за секунды; без ключей или при сбое сети автоматически включается
    локальный faster-whisper. Режим задаётся
    `voice.stt.engine: auto | gemini | openai | faster-whisper`;
  - синтез речи — edge-tts (сотни голосов на десятках языков) или локальный
    Silero TTS (тёплые русские голоса, офлайн, модель ~148 МБ скачивается при
    первом запуске); движок и голос выбираются во вкладке «Озвучка (TTS)» окна
    настроек (локаль, голос, скорость, громкость, кнопка «Прослушать»);
  - подавление шума — builtin / RNNoise (офлайн) / Krisp SDK.
- **Режим реального времени** (непрерывный голосовой диалог): Gemini Live, OpenAI Realtime
  или локальный офлайн-аналог (STT → LLM → TTS).
- **Память** на SQLite: история диалога и долговременные факты.
- **Заметки о пользователе**: Немуся сама записывает, когда посчитает нужным
  (имя, предпочтения, планы, договорённости), инструменты `write_note` /
  `read_notes`, файл — `data/notes.md` (`memory.notes_file`). Это обычный
  markdown: его можно открыть и поправить руками, а свежие заметки
  подкладываются в системный промпт, чтобы она помнила между сессиями.
  Выключается через `memory.notes: false`.
- **Личный дневник**: её собственные мысли и переживания с датой в
  `data/diary.md` (`character.diary_file`). Она пишет туда сама — через
  `write_diary` во время разговора или фоном, когда чувство становится
  заметным. Записи живые и неровные, без отчёта и литературной полировки:
  она может оборвать мысль, оставить противоречие или просто промолчать.
  Это не заметки о пользователе: дневник можно открыть файлом
  руками, а `/diary` присылает его в чат как `diary.md`. Команда покажет
  дневник только при обиде меньше 5, доверии и привязанности от 80 **и**
  когда нет неразобранных вторжений; иначе Немуся откажет одной из 10
  разных фраз, а при низком доверии и привязанности ещё и обидится.
  Если дневника ещё не было, она заводит новый; если файл удалили — это
  уже вторжение, и файл не отдаётся.

  Дневник — её личная территория. Немуся замечает открытие файла (на
  Windows — через oplock, без админских прав), дописывание, правку,
  переписывание и удаление. Свои чтения и записи она не считает чужими.
  Каждый случай хранится в `data/diary_incidents.json`: счётчики не
  сбрасываются вместе с эмоциями, а нерешённые случаи держат дневник
  закрытым. Следы складываются в append-only `data/diary_autopsies.md`
  («журнал вскрытий»), а слепок состояния — в `data/diary_seal.json`.
  Извинение за дневник снимает ровно один случай; обычное «прости» — ни
  одного. Пока доступ открыт, свежие записи подкладываются в промпт; при
  закрытом доступе их там нет, чтобы их нельзя было пересказать в чате, а
  `read_diary` и `read_file` тоже отвечают отказом. Выключается через
  `character.diary: false`.
- **Изображения**: настоящая генерация через `generate_image` с цепочкой
  провайдеров. Без ключей и кредитов работает бесплатный Pollinations
  (текст→картинка; русский промпт переводится через Gemini). Если передано фото,
  бесплатный режим сначала описывает его через Gemini и рисует чиби/стилизацию
  по описанию — сходство приблизительное; точное сохранение лица даёт провайдер
  с кредитами (Gemini, OpenRouter или OpenAI). Рисование кружками/фигурами
  через Pillow запрещено промптом и считается невыполненной задачей.
- **Презентации**: `create_presentation` собирает PPTX 16:9 из плана — тёмная
  тема, карточки-тезисы, крупные цифры, графики и картинки; 8–12 содержательных
  слайдов вместо пустых заглушек.
- **Видео**: `create_video` собирает MP4 из 3–12 содержательных сцен (заголовок,
  текст, картинка, длительность) — быстрый предсказуемый ролик без пустых
  кадров; для сложной анимации и титров остаётся скилл `hyperframes`.
- **Плагины**: свои инструменты в `plugins/`. Ассистент умеет писать их сам по просьбе (`create_tool`): просите «научись делать X» — Немуся создаст и сразу подключит новый инструмент.
- **Модули**: тяжёлые подсистемы в `modules/` — свой процесс, своё окружение
  и свой жизненный цикл. Ядро видит только инструменты-адаптеры и события.
  Из коробки: «Гиперпамять» (`memory`) и Minecraft LAN (`mc`, Node.js).
  Подробности — [Модули](#модули).
- **NemoGuard — экранный замок**: отдельная защита экрана с входом по паролю,
  коду Google Authenticator или коду восстановления (любой один фактор).
  Ставится на автозапуск, помнит блокировку после перезагрузки, следит за ПК,
  защищает свои файлы и ловит шифровальщика приманками. Блокировать и
  разблокировать экран может владелец из Telegram. Подробности — [NemoGuard](#nemoguard).
- **Редактор команд**: кнопка «🧩 Команды» открывает визуальный редактор
  сценариев «триггер → условие → действие»: карточки-узлы, связи, свойства,
  запуск и справка. Сценарии хранятся в `data/scenarios.json`.
- **Telegram-бот и Mini App**: личные команды в Telegram, голосовые и файлы,
  фоновые задачи (`/run`, `/jobs`), напоминания, кнопка Mini App для настроек
  и диагностики, автозапуск без окна. Подробности —
  [docs/telegram-bot.md](docs/telegram-bot.md).
- **Аватар**: окно персонажа поверх других окон — 2D-спрайты, 2D-скелет или
  3D-модель (VRM/GLB/GLTF, отдельный процесс), размер, прозрачность и
  самостоятельное поведение (`avatar`).
- **Игровой режим**: по горячей клавише `Ctrl+Alt+G` (или из трея) Немуся
  замолкает, останавливает аватар, Telegram-бота, автопилот и эмоции,
  отдаёт приоритет игре и оставляет переводчик (`game_mode`).
- **Перевод**: `Ctrl+Alt+T` — карточка или оверлей с переводом выделенного
  текста и текста на экране (OCR `rus`/`eng`/`hye`, уточнение через LLM),
  `translate`. В игровом режиме перевод остаётся доступен.
- **Горячие клавиши**: `Ctrl+Alt+X` — стоп-кран, `S` — взгляд на экран,
  `Space` — запись речи, `R` — повтор макроса, `V` — озвучить выделение,
  `N` — заметка, `E` — объяснить код, `D` — проверить файл,
  `C` — копировать чистый путь, `K` — палитра команд, `A` — анти-АФК
  (`hotkeys`, `anti_afk`). Внутри окна есть свои сочетания (`gui.keybinds`).
- **Напоминания**: инструмент `remind` — Немуся напоминает в нужное время в
  чате, а без GUI — в Telegram.
- **Автопилот**: правила реагируют на ошибки в логе, мало места на диске,
  разряженную батарею, новые файлы и расписание; самостоятельность замечает
  долгую работу за ПК и предлагает перерыв (`autopilot`).
- **Самовосстановление**: следит за ошибками в логе, предлагает патч через
  LLM, применяет его только после подтверждения и откатывает при неудаче
  (`healing`).
- **Ритуалы дня**: утреннее приветствие с планом, вечерний итог, ночной
  режим и запись сна в дневник (`rituals`).
- **Стикеры Telegram**: свои наборы по референсу или готовые наборы по эмодзи
  (`stickers`).
- **Язык**: ответы на языке собеседника (`assistant.reply_language: auto`) без
  «внутренних рассуждений» в выводе, либо принудительно русский/английский.
  Интерфейс переключается между русским и английским (`gui.language`).

## Требования

- Python **3.13** (см. `run.bat`).
- Микрофон и колонки для голосовых режимов.
- API-ключ выбранного LLM-провайдера (для облачных режимов).

## Установка и запуск

```bat
run.bat
```

Скрипт создаст виртуальное окружение `venv`, установит зависимости из
`requirements.txt` и запустит приложение. Ручной вариант:

```bat
py -3.13 -m venv venv
venv\Scripts\python.exe -m pip install -r requirements.txt
venv\Scripts\python.exe -m nemus
```

### Торренты (webtorrent)

`torrent_download` принимает magnet, HTTPS-ссылку на `.torrent` или путь к
`.torrent`-файлу, который прислали боту в чат. Ошибки и отсутствие сидов
возвращаются сразу, без зависания.

Основной движок — libtorrent. На Windows для Python 3.13 готового колеса
`python-libtorrent` нет, поэтому используется webtorrent в Node.js: он отдаёт
точный прогресс (байты/всего и процент), который виден в прогрессе Telegram и
в панели загрузок GUI. Установка один раз:

```bat
cd data\webtorrent
npm install webtorrent
npm install-scripts approve node-datachannel utp-native bufferutil utf-8-validate
npm rebuild node-datachannel
```

Без Node.js или webtorrent инструмент честно сообщает причину. Живая проверка
на настоящем торренте (53 МБ, Creative Commons):

```bat
venv\Scripts\python.exe scripts\test_torrent_live.py
```

### Локальная модель llama.cpp (GGUF)

Немуся умеет запускать локальную модель через
[llama-cpp-python](https://github.com/abetlen/llama-cpp-python): без API-ключа
и интернета. Пакет ставится отдельно, потому что содержит нативные библиотеки:

```bat
venv\Scripts\python.exe -m pip install -r requirements-llama.txt
```

Если готового колеса для вашей видеокарты нет (например, CUDA-колёс для
Python 3.13 может не быть), соберите пакет по официальной инструкции под
CUDA/ROCm/Metal из README пакета. Для CPU достаточно установки выше.

1. Положите `.gguf` в `data/models/` (можно во вложенную папку). Либо
   скачайте модель с Hugging Face в настройках, в блоке «Скачать модель»:
   - введите запрос в поиск — Немуся найдёт GGUF-репозитории и покажет
     доступные файлы; выберите репозиторий и файл, поля `hf_repo`/`hf_file`
     заполнятся сами;
   - можно вставить ссылку на репозиторий или указать `owner/model` вручную.

   Файл скачается в `data/models/<repo>/`. Прогресс виден в настройках,
   в сайдбаре главного окна и в Telegram, если загрузку запустил бот. При
   обрыве загрузка продолжится с `.part`. Для приватных/gated-моделей задайте
   `HF_TOKEN` в переменных окружения — поиск использует публичный API
   Hugging Face и токен не требует.
2. В настройках выберите провайдера **llama_cpp**, модель из списка (файлы
   `.gguf` находятся автоматически) или укажите путь вручную.
3. Настройте контекст и слои GPU. `n_gpu_layers: 0` — только CPU, `-1` — все
   слои на GPU; для GPU нужна сборка пакета с соответствующей поддержкой.
4. При первом запросе Немуся сама поднимет локальный сервер на
   `127.0.0.1:8081` и остановит его при выходе. Лог сервера —
   `data/llama_cpp_server.log`.

Минимальный конфиг:

```yaml
llm:
  default_provider: llama_cpp
  default_model: llama_cpp/local
  llama_cpp:
    model_path: data/models/model.gguf
    models_dir: data/models
    # owner/model и файл; можно вставить полную ссылку Hugging Face
    hf_repo: ""
    hf_file: ""
    hf_revision: main
    hf_endpoint: https://huggingface.co
    auto_download: true
    port: 8081
    n_ctx: 8192
    n_gpu_layers: 0
    auto_start: true
```

Если `hf_repo`/`hf_file` заданы, а локального файла ещё нет, он скачается
при первом запросе к `llama_cpp`. Явно указанный `model_path` автоматически
не подменяется.

Модель должна поддерживать tool-calls, иначе агент сможет отвечать текстом,
но не сможет вызывать инструменты. Если сервер уже запущен вручную, укажите
его адрес в `llm.providers.llama_cpp.api_base` и выключите `auto_start` —
Немуся подключится к нему, не пытаясь запустить свой.

### Telegram-бот без окна (24/7)

```bat
venv\Scripts\python.exe -m nemus --telegram --check
venv\Scripts\python.exe -m nemus --telegram
```

Так бот работает без GUI — на ноутбуке при закрытом приложении или на
постоянном хосте в Docker. Автозапуск в Windows и развёртывание на VPS:
[docs/telegram-24-7.md](docs/telegram-24-7.md).

При открытом GUI headless-демон уступает управление: Telegram-бота держит GUI,
а после закрытия окна снова запускается задача `NemusTelegram`. Если окно
открыто, GUI проверяет своего бота каждые 5 секунд и поднимает его после сбоя;
неудачный запуск повторяется через 3 секунды. При закрытом GUI демона
перезапускают надзиратель `--supervise` и задача Планировщика (каждые 5 минут).

Возможности бота (личные папки пользователей, `/chats`, `/files`,
`/panel`, автопилот, самовосстановление, характер):
[docs/telegram-bot.md](docs/telegram-bot.md).

## Готовые сборки (exe)

Готовый `Nemesis.exe` для Windows собирается автоматически в GitHub Actions
(`.github/workflows/build.yml`) при публикации релиза. Скачать: вкладка
**Releases** → `Nemesis-Windows.zip`.

1. Распакуйте архив в любую папку на любом диске (путь нигде не зашит).
2. Запустите `Nemesis.exe`. При первом запуске рядом появятся `config/`, `data/`
   и `plugins/` — там лежат конфиг (`config/config.yaml`), логи (`data/nemus.log`)
   и скачанные модели.
3. При первом использовании микрофона/синтеза речи скачаются модели Vosk и
   faster-whisper в `data/models/`.

Сборка сделана через PyInstaller в режиме `onedir`: рядом с `Nemesis.exe` лежит
папка `_internal/` — её нужно сохранять вместе с exe. Браузерный инструмент
(`playwright`) в exe не входит; для его работы запускайте приложение из исходников.

Локально собрать так же, как в CI, можно командой `pyinstaller Nemesis.spec`
(единый источник настроек сборки — `Nemesis.spec`).

### Обновления

Версия сборки — `nemus/__init__.py`. Проверка обновлений есть в
**Настройки → О программе → «Проверить обновления»**: Немуся спрашивает
GitHub Releases в фоне, сравнивает версии и, если вышла новая, показывает
список изменений и кнопку «Открыть страницу релиза». Скачивание и замену
exe делает пользователь: Windows не даёт перезаписать запущенный файл.
Архив релиза (`Nemesis-Windows.zip`) собирается один и тот же, поэтому
обновление — это распаковать архив поверх старой папки.

Обновление не трогает пользовательские файлы. При запуске
`core/bootstrap.py` создаёт только то, чего нет (`config/`, `data/`,
`plugins/`, `modules/`, `.agents/skills/`), копирует `config.example.yaml`
и заводит `config/config.yaml` только на пустой установке. Существующие
`config/config.yaml`, `data/`, `plugins/` и `modules/*/data/` не
перезаписываются; версия и время обновления пишутся в `data/install.json`.
При запуске из исходников раскладка ничего не меняет.

### Диагностика сборки

**Настройки → О программе → «Диагностика»** собирает отчёт: версия и папка,
запись об установке, доступность `data/` на запись, метки «скачано из
интернета» (SmartScreen), последние обнаружения Windows Defender внутри
папки Немуси, состояние модулей (папка, воркер, runtime, хвост
`worker.log`) и наличие `rnnoise.dll`/`ffmpeg`. У каждой проблемы есть
подсказка: снять блокировку файла, восстановить из карантина, поставить
Node.js и т. п. Отчёт копируется в буфер целиком — его можно прислать вместе
с вопросом. Те же проверки без PowerShell пишутся в `data/nemus.log` при
старте.

## Настройка

1. Скопируйте `config/config.example.yaml` в `config/config.yaml` (или правьте прямо в GUI).
2. Ключи API удобнее хранить в **OS keyring** (окно «Настройки» в GUI). Если ключ задан в
   `config.yaml`, файл не должен попадать в git (он уже в `.gitignore`).
3. Модель wake word скачается автоматически при первом запуске (Vosk, `data/models/`).

Секции конфига: `assistant`, `character`, `llm`, `voice` (wake word / stt / tts /
realtime / noise), `images`, `tools` (разрешения, workspace), `screen`, `memory`,
`spotify`, `telegram`, `rituals`, `stickers`, `gui`, `avatar`, `game_mode`,
`translate`, `hotkeys`, `anti_afk`, `logging`, `autopilot`, `healing`, `mcp`,
`skills`, `modules`, `telemetry`, `security`, `scheduler`, `scenarios`.
Справочник с комментариями — `config/config.example.yaml`.

> **Публикация репозитория.** В `config/config.yaml`, `data/` и `venv/` могут
> лежать ваши API-ключи, токены Spotify, история диалогов и модели — они уже
> перечислены в `.gitignore`, но **при загрузке файлов через веб-интерфейс GitHub
> `.gitignore` не действует**. Загружайте только исходники: `nemus/`, `plugins/`,
> `scripts/`, `config/config.example.yaml`, `README.md`, `LICENSE`,
> `pyproject.toml`, `requirements*.txt`, `run.bat`, `.gitignore`, `.github/`.

## Разрешения и безопасность

- `tools.permission_mode`: `full-auto` | `smart` | `confirm-all`. Рекомендуется `smart` —
  безопасные инструменты выполняются сразу, опасные (`run_shell`, `run_python`,
  `delete_path`, `install_package`, `create_tool`) требуют подтверждения в GUI.
- `tools.workspace` — рабочая папка ассистента по умолчанию. Чтение файлов не
  ограничивается; запись/запуск ограничены этой папкой, пока не включите
  `tools.allow_outside_workspace: true` (в этом режиме ассистент работает с
  файлами в любом месте системы).
- Старые скриншоты, картинки, вложения Telegram и временные файлы Немуси можно
  удалить вручную: в GUI откройте «Настройки» → «Инструменты» → «Очистить
  старые файлы», в Telegram нажмите «🧹 Очистить старые файлы» в меню `/help`
  или в `/panel` → «Инструменты». Для терминала есть
  `python -m nemus --cleanup --dry-run`, затем `python -m nemus --cleanup --yes`.
  Срок хранения задаётся через `--days N` (по умолчанию 7 дней).
- `fetch_url` не позволяет обращаться к локальным/внутренним адресам (защита от SSRF).
- `create_tool` статически проверяет код плагина: запрещены сеть (`socket`,
  `requests`, `urllib`…), низкоуровневый доступ (`ctypes`, `signal`, `pty`,
  `importlib`, `pickle`), `eval`/`exec`/`__import__` и dunder-хаки. Файлы, ОС и
  консоль (`os`, `subprocess`, `pathlib`, `shutil`, `tempfile`, `glob`, `open`)
  разрешены — плагин не должен быть бесполезнее `run_python`. Инструмент остаётся
  DANGEROUS — подтверждайте только понятный вам код. Имя в аргументе
  `name` должно совпадать с `name = '...'` внутри класса-наследника `Tool`.
- `see_screen` — риск SAFE (только снимок), `control_screen` — DANGEROUS (управляет ПК).
  Чтобы ассистент работал с экраном без постоянных подтверждений, добавьте
  `see_screen` и/или `control_screen` в `tools.auto_allow` либо используйте
  `tools.permission_mode: full-auto`. Раздел `screen` (`enabled`, `max_width`)
  настраивает это поведение.
- `run_macro` — DANGEROUS (эмулирует ввод), макросы лежат в
  `<tools.workspace>/macros`. Шаги проверяются до первого нажатия, общая
  длительность ограничена 300 секундами, а зажатые клавиши отпускаются даже
  при сбое. Для работы без подтверждений добавьте `run_macro` в
  `tools.auto_allow` или включите `full-auto`.

### NemoGuard

NemoGuard — отдельная подсистема экранного замка (`nemoguard/`, данные в
`data/nemoguard/`). Это защита от любопытного взгляда, а не пароль Windows:
Ctrl+Alt+Del и Диспетчер задач её обходят. Для настоящей защиты задай пароль
Windows и включи BitLocker.

- Вход по одному фактору: пароль **или** 6-значный код Google Authenticator
  **или** код восстановления. После успешного входа замок не показывается до
  новой блокировки; если экран был заблокирован, после перезагрузки замок
  появится снова.
- Автозапуск при входе в Windows (`HKCU\...\Run`) и сторож, который держит
  замок и выполняет команды.
- Блокировка и разблокировка из Telegram владельцем или админом: «заблокируй
  ноут», «разблокируй экран» и похожие фразы.
- **Наблюдение за ПК**: следит за автозагрузкой и задачами Планировщика,
  съёмными дисками (автозапуск с USB отключён), Wi-Fi и DNS, камерой,
  микрофоном и экраном. Снимок — `monitor.json`, события — в аудит.
- **Самозащита**: скрытый хранитель `_watchdog.pyw` и задача
  `NemoGuardWatchdog` поднимают сторожа, если его закрыли.
- **Целостность**: SHA-256 для `hosts`, `config/config.yaml` и файлов
  `nemoguard/*.py` и `*.pyw`. Об изменении, пропаже или новом файле сторож
  пишет в аудит и показывает уведомление. Эталон обновляется только явно: кнопка «Запомнить
  файлы» в GUI или `python -m nemoguard integrity --update`.
- **Ловушка для шифровальщика**: скрытая папка `Documents\NemoGuard Trap` с
  5 файлами-приманками. При изменении, пропаже или лишнем файле сторож
  блокирует экран и показывает подозрительные процессы. Восстановить приманки
  можно кнопкой в GUI.
- В GUI: вкладка **Настройки → NemoGuard** (пароль, QR и ключ Google
  Authenticator, блокировка, журнал, кнопки эталона и приманок). Если NemoGuard
  настроен, а сторожа нет, GUI поднимает его сам (проверка при запуске и раз в
  10 секунд).

Команды:

```bat
venv\Scripts\python.exe -m nemoguard set-password
venv\Scripts\python.exe -m nemoguard lock
venv\Scripts\python.exe -m nemoguard status
venv\Scripts\python.exe -m nemoguard run
venv\Scripts\python.exe -m nemoguard totp
venv\Scripts\python.exe -m nemoguard check
venv\Scripts\python.exe -m nemoguard integrity
venv\Scripts\python.exe -m nemoguard integrity --update
```

- `set-password --keep-totp` — сменить пароль и оставить текущий ключ Google
  Authenticator.
- `totp --no-qr` — показать ключ, не сохраняя QR-код на диск.
- `check` — проверить пароль или код без входа; попытка пишется в аудит.
- `integrity --update` — запомнить текущие файлы как новый эталон.

## Разработка

```bat
venv\Scripts\python.exe -m pip install ruff pytest mypy pre-commit
venv\Scripts\python.exe -m ruff check .
venv\Scripts\python.exe -m mypy            # мягкий режим, список файлов — в pyproject.toml
venv\Scripts\python.exe -m compileall -q nemus scripts
venv\Scripts\python.exe -m pytest tests\ -q      # телеметрия, безопасность, сценарии, планировщик
venv\Scripts\python.exe scripts\run_scenarios.py  # сценарный прогон с таблицей замеров
venv\Scripts\pre-commit install                   # ruff + pytest перед каждым коммитом
```

Зависимости закреплены: рабочие диапазоны — в `requirements*.txt` (верхние
границы), точные версии — в `requirements.lock` (`uv pip compile`).

### Наблюдаемость и безопасность

- `data/telemetry.jsonl` — по строке на каждый запуск агента: провайдер и
  модель, вход/выход токенов, TTFT, длительность каждого шага и инструмента.
  Выключить — `telemetry.enabled: false`.
- `data/security.log` — блокировки опасных команд и выданные согласия;
  повтор того же действия в пределах `security.approval_ttl_minutes` не
  спрашивает подтверждение заново.
- `data/scheduler.json` — задачи по расписанию; управление в Telegram:
  `/schedule 30 проверь сайт`, `/schedule daily 09:30 сводка дня`,
  `/schedule run|del <ID>`.
- `data/nemoguard/audit.jsonl` — аудит NemoGuard: попытки входа, блокировки,
  события наблюдения, целостности и ловушки.

Тесты — это автономные скрипты в `scripts/` (у каждого в конце печатается
«ВСЕ ТЕСТЫ ПРОШЛИ»/«PASSED», код возврата `0`):

```bat
venv\Scripts\python.exe scripts\test_language.py      # язык, фильтр рассуждений, i18n
venv\Scripts\python.exe scripts\test_tools.py         # инструменты и sandbox
venv\Scripts\python.exe scripts\test_scan_file.py     # проверка файлов Windows Defender
venv\Scripts\python.exe scripts\test_shell.py         # run_shell: таймауты, фон, кодировка
venv\Scripts\python.exe scripts\test_process.py      # запуск процессов и приложений
venv\Scripts\python.exe scripts\test_content_tools.py # изображения, презентации, видео, скиллы
venv\Scripts\python.exe scripts\test_screen.py      # снимок экрана, фокус окон, hold и макросы
venv\Scripts\python.exe scripts\test_notes.py         # заметки о пользователе (NoteBook)
venv\Scripts\python.exe scripts\test_diary.py         # личный дневник, инструменты и промпт
venv\Scripts\python.exe scripts\test_diary_guard.py  # границы дневника: печать, oplock, журнал вскрытий
venv\Scripts\python.exe scripts\test_realtime.py     # протоколы Gemini/OpenAI Realtime
venv\Scripts\python.exe scripts\test_history.py       # история: пары tool-calls ↔ результаты
venv\Scripts\python.exe scripts\test_sessions.py     # сессии диалогов и переключение агента
venv\Scripts\python.exe scripts\test_llm_fallback.py  # обрыв стрима LLM и маскировка ключей
venv\Scripts\python.exe scripts\test_rate_limit_handling.py # лимиты 429, паузы моделей, понятные ошибки
venv\Scripts\python.exe scripts\test_model_catalog.py # каталог моделей: бесплатно/платно, поиск и фильтр в настройках
venv\Scripts\python.exe scripts\test_llama_cpp.py   # локальный llama.cpp: пути, команда сервера, каталог GGUF
venv\Scripts\python.exe scripts\test_hf_download.py # HF: поиск GGUF, список файлов, скачивание, докачка, прогресс
venv\Scripts\python.exe scripts\test_reminders.py    # отложенные напоминания (remind)
venv\Scripts\python.exe scripts\test_skills.py       # скиллы Claude Agent Skills (SKILL.md)
venv\Scripts\python.exe scripts\test_skill_store.py  # магазин скиллов: каталог, установка, обновление
venv\Scripts\python.exe scripts\test_emotions.py      # живая скука, обида, инициатива
venv\Scripts\python.exe scripts\test_context_budget.py # бюджеты контекста и быстрый путь реплик
venv\Scripts\python.exe scripts\test_spotify.py       # Spotify Web API
venv\Scripts\python.exe scripts\test_browser.py       # browser_open и fallback на системный браузер
venv\Scripts\python.exe scripts\test_telegram.py       # Telegram-бот: доступ, файлы, кружки, инструмент (без сети)
venv\Scripts\python.exe scripts\test_telegram_extras.py # Telegram: документы, /pc, /doctor, фоновые команды
venv\Scripts\python.exe scripts\test_autopilot_healing.py # Автопилот и self-healing
venv\Scripts\python.exe scripts\test_webapp.py         # Telegram Mini App: initData, API, HTTP-сервер
venv\Scripts\python.exe scripts\test_wake_skills.py   # навыки wake word
venv\Scripts\python.exe scripts\smoke_agent.py        # агентный цикл с фиктивным LLM
venv\Scripts\python.exe scripts\smoke_gui.py          # сборка окна без показа
venv\Scripts\python.exe scripts\smoke_realtime_app.py # интеграция realtime и GUI
```

Для GUI-скриптов в headless-среде задайте `QT_QPA_PLATFORM=offscreen`.
Часть скриптов (`test_voice.py`, `test_wake_*.py`, `test_local_live.py`,
`test_spotify.py`) требует микрофон, модель wake word или API-ключ, а
`test_screen.py` — рабочий стол: он делает снимки экрана и проверяет окна.
Офлайн-скрипты запускаются автоматически в CI
(`.github/workflows/tests.yml`): `test_language.py`, `test_tools.py`,
`test_shell.py`, `test_process.py`, `test_mcp.py`, `test_mcp_layout.py`,
`test_browser.py`, `test_realtime.py`, `test_history.py`,
`test_sessions.py`, `test_memory_concurrency.py`, `test_headless.py`,
`test_llm_fallback.py`, `test_rate_limit_handling.py`,
`test_model_catalog.py`, `test_llama_cpp.py`,
`test_hf_download.py`, `test_reminders.py`, `test_diary.py`,
`test_diary_guard.py`, `test_notes.py`, `test_skills.py`, `test_software_install.py`,
`test_skill_store.py`, `test_modules.py`, `test_updates.py`,
`test_llm_rotation.py`, `test_emotions.py`,
`test_content_tools.py`, `test_context_budget.py`, `test_telegram.py`,
`test_webapp.py`, `smoke_agent.py`, `smoke_gui.py`, `smoke_realtime_app.py`.

## MCP-серверы

Немуся умеет подключать внешние [MCP](https://modelcontextprotocol.io)‑серверы
по stdio (Node.js, Python и т. п.). Инструменты сервера автоматически
попадают в список инструментов агента.

Включение в `config/config.yaml`:

```yaml
mcp:
  enabled: true
  refresh_seconds: 60
  servers:
    - command: npx
      args: ["-y", "@modelcontextprotocol/server-filesystem", "data"]
      cwd: "."
      env: {}
      enabled: true
```

- `command`, `args`, `cwd`, `env` — как у обычного процесса.
- `refresh_seconds` — период обновления списка инструментов.
- В GUI: вкладка **«MCP»** в окне настроек — добавление/правка серверов
  (команда, аргументы, рабочая папка, переменные окружения), кнопка
  «Проверить» (живое подключение и список инструментов), «Обновить
  инструменты» и статус уже подключённых инструментов.
- Команды из документации вида
  `npx -y @smithery/cli install @goswamig/fetch-mcp --client claude` — это
  установка **в Claude Desktop**, а не запуск сервера для Немуси. Флаг
  `--client claude` лишь говорит Smithery, в какой конфиг записать сервер.
  После такой команды нажмите в Немусе «Импорт…» и выберите
  `claude_desktop_config.json` (Windows:
  `%APPDATA%\Claude\claude_desktop_config.json`, macOS:
  `~/Library/Application Support/Claude/claude_desktop_config.json`).
  Либо нажмите в GUI **«Вставить команду…»** и вставьте строку как есть:
  Немуся сама разберёт её. Для Smithery-install она соберёт запуск
  `npx -y @smithery/cli run <сервер>` (и сохранит `--config`, если он был),
  для обычной команды — заполнит `command`/`args`. После этого нажмите
  «Проверить»: должно появиться подключение и список инструментов.
- Все MCP-инструменты имеют уровень риска `DANGEROUS`: это внешний код,
  который не проверяется правилами разрешений, поэтому в режимах `smart` и
  `confirm-all` вызов требует подтверждения.
- Если пакет `mcp` не установлен, интеграция полностью отключается, а
  остальные функции продолжают работать.

Проверка подключения (запустит тестовый сервер и вызовет его инструменты):

```bash
python scripts/test_mcp.py
```

Тот же список серверов правится в Telegram Web App: **Настройки →
Инструменты → MCP** — добавить/изменить/включить/удалить, без правки YAML.
Готовый пример со всеми полями — `config/config.example.yaml` (блок `mcp`).

## Модули

Модуль — это тяжёлая опциональная подсистема, которая живёт отдельно от
ядра: свой процесс (Python или Node.js), своё окружение, свои зависимости,
своя БД и свой жизненный цикл. Он не то же самое, что плагин или скилл:

| | что это | где живёт |
|---|---|---|
| скилл | инструкция, которую модель подгружает по надобности | `.agents/skills/<имя>/SKILL.md` |
| плагин | инструмент на Python в процессе ядра | `plugins/` |
| **модуль** | отдельный воркер со своими инструментами, событиями и агентом | `modules/<папка>/` |

Какой модуль что делает, как включить и как с ним работать —
[docs/modules.md](docs/modules.md). Как написать свой —
[docs/module-guide.md](docs/module-guide.md).

## Скиллы (Claude Agent Skills)

Скилл — это папка с инструкцией, которую Немуся подгружает по мере
надобности. Формат совместим с Claude Code: папки вида
`.agents/skills/<имя>/SKILL.md` читаются и другими агентами, так что
скиллы можно переиспользовать между инструментами. Поиск и установка
чужих скиллов, встроенные скиллы и `/skills` — [docs/skills.md](docs/skills.md).

## Структура проекта

```
nemus/
  app.py            # сборка и запуск приложения, мосты Qt-сигналов
  telegram_main.py  # headless-бот: надзиратель, уступка GUI, замок
  telegram_autostart.py # задача Планировщика NemusTelegram
  config.py         # Pydantic-конфиг (YAML + NEMUS_* env + keyring)
  core/
    agent.py        # агентный цикл: LLM + инструменты + память
    llm.py          # обёртка LiteLLM со стримингом и fallback
    language.py     # определение языка, инструкции языка и запрет рассуждений
    factory.py      # сборка ядра, инъекция настроек в инструменты
    memory.py       # SQLite: история и факты
    mcp.py          # MCP-серверы (stdio) и их инструменты
    bootstrap.py    # первый запуск и обновление: папки/конфиг без перезаписи
    diagnostics.py  # диагностика сборки: SmartScreen, Defender, модули
    updates.py      # проверка обновлений по GitHub Releases
    skill_store.py  # магазин скиллов/плагинов с GitHub (install_skill)
    modules/        # каркас модулей: манифест, менеджер, транспорт, агент, CLI
    skills.py       # скиллы Claude Agent Skills (SKILL.md): чтение и запись
    skill_commands.py  # команды из скиллов → подсказки для поля ввода
    permissions.py  # политика разрешений
    telegram_bot/   # бот: сессии, команды, медиа, настройки, подтверждения
    tools/          # встроенные инструменты + sandbox + volume
    providers/      # единый слой сообщений/tool-calls
    webapp/         # Telegram Mini App: HTML/JS и HTTP-API
  voice/            # wake word, STT, TTS, шумодав, local_live, realtime/
  gui/              # окно, чат, орб, настройки, трей, worker, i18n
  utils/            # логгер, keyring-хранилище секретов, redact_secrets
  skills/           # встроенные скиллы (code-craft и др.) — едут с приложением
nemoguard/          # экранный замок: сторож, вход, наблюдение, целостность, ловушка
modules/            # изолированные модули: memory, minecraft (id: mc)
plugins/            # пользовательские инструменты (авто-загрузка)
scripts/            # ручные проверки и smoke-тесты
config/             # config.yaml (локальный) и пример
data/               # БД, логи, модели, workspace (в git не попадает)
Nemesis.spec        # единая конфигурация сборки PyInstaller (локально и в CI)
.github/workflows/  # CI: тесты (tests.yml) и сборка exe (build.yml)
```

## Документация

- [docs/telegram-bot.md](docs/telegram-bot.md) — возможности Telegram-бота.
- [docs/telegram-24-7.md](docs/telegram-24-7.md) — запуск бота 24/7: Docker, systemd, автозапуск.
- [docs/modules.md](docs/modules.md) — модули «Гиперпамять» и Minecraft LAN.
- [docs/module-guide.md](docs/module-guide.md) — как написать свой модуль.
- [docs/skills.md](docs/skills.md) — скиллы: поиск, установка, устройство.
- [docs/modules-design.md](docs/modules-design.md) — устройство подсистемы модулей.
- [docs/context-summary-design.md](docs/context-summary-design.md) — сжатие контекста диалога.

## Автор

**Narek Haroyan (Narek-D8v)** — <https://github.com/Narek-D8v>\
Исходный код: <https://github.com/Narek-D8v/open-nemesis>

## Лицензия

Проект распространяется под лицензией **GNU General Public License v3.0 or later**
(GPLv3+). Полный текст — в файле [LICENSE](LICENSE).

Copyright (C) 2026 Narek Haroyan (Narek-D8v).

