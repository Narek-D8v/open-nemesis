# Модули

Ядро не импортирует код модуля. Оно читает манифест `module.yaml`, поднимает
воркер по stdio JSON-RPC и оборачивает его инструменты в адаптер
(`ModuleToolAdapter`: риск, таймаут, rate limit, проверка аргументов).
Падение воркера не роняет приложение: менеджер ставит состояние
`failed`/`degraded`, перезапускает по политике и пишет причину в лог.

Устройство модуля:

```
modules/memory/
  module.yaml     # id, runtime, transport, lifecycle, tools, settings, events, agent
  worker.py       # процесс: читает JSON-RPC из stdin, отвечает в stdout
  requirements.txt
  data/           # своя БД, worker.log, module.pid (в git не попадает)
```

Имя папки не обязано совпадать с `id` из манифеста: модуль Minecraft лежит
в `modules/minecraft`, а включается как `mc` (`modules.items.mc`). Менеджер
находит его по манифесту.

Что описывает манифест:

- `runtime` — `python_worker`, `node_worker`, `subprocess` или `in_process`,
  команда запуска, `install_command` и требования (версия Node.js, Python,
  пакеты);
- `transport` — `stdio-jsonrpc` и его таймауты (запрос, старт, остановка,
  максимальный кадр);
- `lifecycle` — `auto_start`, `lazy_start_on_tool`, `restart_policy`,
  `max_restarts`, backoff и период healthcheck;
- `tools` — имя, описание, JSON-схема аргументов, `risk`, `timeout`,
  `rate_limit`; именно эти инструменты видит модель;
- `settings` — декларативная форма для настроек (`bool`, `int`, `float`,
  `str`, `select`, `list`, `secret`), из неё GUI сам строит окно
  «Настроить…», так что модуль не пишет свой UI;
- `events` — что воркер присылает в `EventBus` и как часто (debounce,
  `max_per_minute`, `drop_self`);
- `agent` — встроенный агент модуля: какие события его будят, какие
  инструменты ему давать (по префиксу), каким инструментом отвечать
  (`reply_tool`), своя память, свой системный промпт, владелец и код
  подтверждения. Это отдельный маленький агент на той же LLM, а не
  основной чат.

Включение в `config/config.yaml`:

```yaml
modules:
  enabled: true
  dir: "modules"
  items:
    memory:
      enabled: true
      auto_start: true
      config:
        embedder: local          # local (fastembed) | hash
        sources: {chat: true, telegram: true, notes: true, diary: true}
        consolidation_hour: 4
    mc:
      enabled: false
      auto_start: true
      config:
        host: ""                 # пусто — найти LAN-мир через multicast
        port: 0
        username: "Nemusya"
        command_players: ["Assembly_1"]
        command_secret: ""       # код для !auth в игре
```

Переменные окружения работают как везде:
`NEMUS_MODULES__ITEMS__MC__ENABLED=true`.

Управление:

- в GUI — вкладка **«Модули»** в настройках: общий тумблер, галочки
  включения, кнопка «Настроить…» (форма из `settings`), версия и число
  инструментов; после сохранения модуль перезапускается с новым конфигом;
- из командной строки — `python -m nemus --modules <команда>`:

```bash
python -m nemus --modules list              # все модули и их состояние
python -m nemus --modules status mc         # подробно об одном
python -m nemus --modules check mc          # проверка окружения и манифеста
python -m nemus --modules install mc        # npm/pip-зависимости воркера
python -m nemus --modules enable mc         # записать в config.yaml
python -m nemus --modules start mc          # запустить в отдельном окне (Ctrl+C — стоп)
python -m nemus --modules stop mc
python -m nemus --modules restart mc
python -m nemus --modules logs mc --tail 80 # хвост worker.log
```

Что идёт в комплекте:

- **`memory` — «Гиперпамять».** Долгая память по чатам GUI, Telegram, заметкам
  и дневнику с ночной консолидацией. Читает БД ядра **только на чтение**,
  индекс держит у себя (`modules/memory/data/memory.db`). Инструменты:
  `memory_recall`, `memory_remember`, `memory_forget`, `memory_status`,
  `memory_consolidate`. Эмбеддер — `hash` (без зависимостей и сети) или
  `local` (fastembed, `intfloat/multilingual-e5-small`); поиск по словам
  работает в обоих режимах. Пароли, токены и карты не индексируются.
  Подробности — `modules/memory/README.md`.
- **`mc` — Minecraft LAN.** Node.js-воркер на mineflayer подключается
  к миру, открытому через «Открыть мир для Сети» (или к host/port из
  настроек). Инструменты `mc_*`: `mc_discover`, `mc_connect`, `mc_status`,
  `mc_equip`, `mc_door`, `mc_eat`, `mc_survival`, `mc_build`, `mc_roam`,
  `mc_collect`, `mc_craft`, `mc_attack_nearest`, `mc_goto`,
  `mc_follow_player`, `mc_give`, `mc_players`, `mc_request_resources`,
  `mc_send_chat`, `mc_stop`, `mc_resume`, `mc_disconnect`. События игрового
  чата и упоминаний будят встроенного агента — он отвечает в игре короткими репликами и сам вызывает
  инструменты. Команды из игры (`!home`, `!auth <код>`) принимаются только
  от игроков из `command_players`. Перед первым запуском —
  `python -m nemus --modules install mc`.

Как написать свой модуль — [docs/module-guide.md](docs/module-guide.md):
структура каталога, требования к `module.yaml`, протокол stdio JSON-RPC,
настройки и темы в GUI, агентский контур, чек-лист приёмки.
