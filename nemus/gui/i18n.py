"""Язык интерфейса Немуси (ru / en).

Строки читаются через :func:`tr` при сборке виджетов; смена языка применяется
при следующем запуске (после ``set_language`` из конфига).
"""

from __future__ import annotations

from typing import Any

#: доступные языки интерфейса: (код, подпись для выпадающего списка)
LANGUAGES: list[tuple[str, str]] = [
    ("ru", "Русский"),
    ("en", "English"),
]

_STRINGS: dict[str, dict[str, str]] = {
    "ru": {
        # сайдбар / окно
        "sidebar.sub": "ГОЛОСОВОЙ АССИСТЕНТ",
        "btn.listen": "🎤 Слушать",
        "btn.listen_stop": "⏹️ Стоп",
        "btn.realtime": "⚡ Realtime",
        "btn.realtime_stop": "⏹️ Остановить",
        "btn.clear": "🗑️ Очистить",
        "btn.settings": "⚙️ Настройки",
        "btn.restart": "🔄 Перезапустить",
        "btn.theme": "🎨 Тема",
        "btn.theme_tip": "Выбрать тему (Ctrl+Shift+T — следующая)",
        "btn.send_tip": "Отправить сообщение",
        "attach.count": "📎 Изображений: {n} · клик, чтобы убрать",
        "attach.tip": "Нажмите, чтобы очистить приложенные изображения",
        "status.title": "СТАТУС",
        "status.tokens": "токены {prompt} + {completion}",
        "status.speed": "TTFT {ttft} мс · {duration} с",
        "status.no_data": "прогонов пока нет",
        "status.plan": "план {done}/{total}",
        "status.no_plan": "план · —",
        "status.files": "изменено: {list}",
        "status.no_files": "файлы не менялись",
        "status.meta": "MCP {mcp} · v{version}",
        "theme.busy": "Тема меняется после завершения задачи.",
        "theme.applied": "Тема: {name}",
        "theme.window": "Выбор темы",
        "theme.picker_title": "Тема оформления",
        "theme.picker_hint": "Клик по карточке применяет тему сразу.",
        "theme.wallpaper_none": "Обои: нет",
        "theme.wallpaper_on": "Обои: заданы",
        "theme.wallpaper_choose": "Обои…",
        "theme.wallpaper_clear": "Убрать",
        "theme.wallpaper_title": "Выбрать обои для темы",
        "theme.wallpaper_filter": "Изображения (*.png *.jpg *.jpeg *.webp *.bmp)",
        "theme.wallpaper_applied": "Обои для темы обновлены.",
        "theme.wallpaper_removed": "Обои для темы убраны.",
        "theme.opacity": "Прозрачность фона",
        "theme.opacity_value": "Прозрачность фона: {value}%",
        "details.full": "Карточки инструментов раскрыты полностью.",
        "details.compact": "Карточки инструментов свернуты в строки.",
        "undo.empty": "Отменять нечего — в диалоге нет ходов.",
        "undo.done": "Ход отменён (удалено сообщений: {n}). Ctrl+Alt+Shift+Z — повторить.",
        "redo.empty": "Нет отменённого хода для повтора.",
        "redo.running": "Повторяю отменённый запрос…",
        "fork.suffix": "форк",
        "fork.done": "Создан форк диалога (сообщений: {n}).",
        "timeline.window": "Таймлайн диалога",
        "timeline.title": "ИСТОРИЯ",
        "timeline.hint": "Двойной клик по реплике — откат диалога к этому месту.",
        "timeline.empty": "В диалоге пока нет реплик.",
        "timeline.rewind": "Откатиться сюда",
        "timeline.close": "Закрыть",
        "timeline.confirm": "Удалить выбранную реплику и всё, что было после неё?",
        "timeline.done": "Диалог откатан к выбранной реплике (удалено: {n}).",
        "palette.window": "Палитра команд",
        "palette.title": "Команды",
        "palette.placeholder": "Что сделать? Начните вводить название…",
        "palette.hint": "↑ ↓ — выбор · Enter — выполнить · Esc — закрыть",
        "palette.new": "Новый диалог",
        "palette.sessions": "Список диалогов",
        "palette.rename": "Переименовать диалог",
        "palette.undo": "Отменить последний ход",
        "palette.redo": "Повторить отменённый ход",
        "palette.fork": "Создать форк диалога",
        "palette.timeline": "Таймлайн диалога",
        "palette.details": "Карточки инструментов: компактно/полностью",
        "palette.settings": "Настройки",
        "palette.store": "Магазин скиллов",
        "palette.clear": "Очистить диалог",
        "palette.restart": "Перезапустить приложение",
        "palette.commands": "Редактор команд (сценариев)",
        "palette.theme": "Тема: {name}",
        "restart.confirm": "Перезапустить Немусю? Окно закроется и откроется заново.",
        "restart.failed": "Не удалось перезапустить: {msg}",
        "chat.header": "Диалог",
        "chat.placeholder": "Напишите сообщение или команду…",
        "chat.welcome": (
            "Немуся готова к работе! 🚀\n"
            "Напишите сообщение или нажмите **Слушать** для голосового ввода."
        ),
        "chat.cleared": "Диалог очищен.",
        "chat.no_core": "Ядро ассистента не подключено.",
        # брейншторм: кликабельные варианты A/B/C/D
        "bm.title": "БРЕЙНШТОРМ · ВЫБЕРИТЕ ВАРИАНТЫ",
        "bm.hint": "клик по варианту выбирает его; можно ответить и текстом: «1A, 2B»",
        "bm.recommended": "рекомендую",
        "bm.custom": "Свой вариант",
        "bm.custom_empty": "Свой вариант: нажмите, чтобы ввести",
        "bm.custom_title": "Свой вариант",
        "bm.custom_hint": "Введите свой вариант для этого пункта:",
        "bm.send": "Отправить выбор",
        "bm.send_default": "Отправить рекомендованное",
        "bm.sent": "Выбор отправлен",
        "bm.frozen": "Выбор не отправлен — диалог продолжен",
        # справка по скиллу: команда «/имя» без задачи
        "help.title": "СПРАВКА · {name}",
        "help.files": "вспомогательные файлы: {n}",
        "help.hint": "Напиши «{cmd} <задача>» — и я возьмусь за работу по этому скиллу.",
        "help.unknown": "Скилла {cmd} нет.",
        "help.available": "Доступные команды: {list}",
        # диалоги (сессии)
        "sessions.button": "🗂 {title}",
        "sessions.window": "Диалоги",
        "sessions.count": "{n} сообщений · {date}",
        "sessions.hint": "Открыть список диалогов",
        "sessions.disabled": "История выключена",
        "sessions.new": "＋ Новый диалог",
        "sessions.new_short": "＋ Новый",
        "sessions.rename": "Переименовать диалог",
        "sessions.rename_one": "✏️ Переименовать…",
        "sessions.rename_prompt": "Название диалога:",
        "sessions.renamed": "Диалог переименован: {title}",
        "sessions.delete": "Удалить диалог",
        "sessions.delete_one": "🗑 Удалить…",
        "sessions.confirm_delete": (
            "Удалить диалог «{title}»? Все его сообщения будут потеряны."
        ),
        "sessions.deleted": "Диалог удалён.",
        "sessions.showing": "Диалог: {title}",
        "sessions.busy": "Дождитесь ответа — потом переключим диалог.",
        "model.prefix": "модель: {model}",
        "model.demo": "демо-режим",
        "download.starting": "⬇️ Скачиваю {name}",
        "download.progress": "⬇️ {name}: {percent}% ({done} / {total})",
        "download.file_progress": "{name}: {percent}% ({done} / {total})",
        "download.progress_unknown": "⬇️ {name}: {done}",
        "download.done": "✅ Модель скачана: {name}",
        "download.failed": "⚠️ Загрузка модели: {msg}",
        "download.cancelled": "⏹ Загрузка модели отменена",
        "download.file_failed": "{name}: ошибка — {msg}",
        "download.file_cancelled": "{name}: отменено",
        "remind.fired": "⏰ Напоминание: {text}",
        # состояния
        "state.idle": "Готова",
        "state.listening": "Слушаю…",
        "state.thinking": "Думаю…",
        "state.speaking": "Говорю…",
        "state.error": "Ошибка",
        # карточки чата
        "role.you": "ВЫ",
        "role.you_letter": "В",
        "role.system": "СИСТЕМА",
        "role.error": "ОШИБКА",
        "role.tool": "ИНСТРУМЕНТ",
        "role.thought": "Мысли · просто думаю, это не ответ",
        # ОС в настройках (подсказка агенту)
        "llm.os_group": "Система (ОС)",
        "os.family": "ОС",
        "os.opt.auto": "Определить автоматически",
        "os.opt.windows": "Windows",
        "os.opt.linux": "Linux",
        "os.opt.macos": "macOS",
        "os.details": "Дистрибутив / версия",
        "os.tip": (
            "Подсказка агенту: какой системы вы работаете. Для Linux укажите "
            "дистрибутив (Ubuntu 24.04, Fedora 40…), для Windows — версию "
            "(Windows 11 Pro). Пусто = определить автоматически."
        ),
        "tool.result": "Результат **{name}**: {status}",
        "tool.ok": "✅ ок",
        "tool.fail": "❌ ошибка",
        # трей
        "tray.tooltip": "Немуся — ассистент",
        "tray.show": "Показать",
        "tray.quit": "Выход",
        # приложение
        "app.local_mode": "Локальный режим диалога (офлайн).",
        "app.local_failed": "Не удалось запустить локальный режим диалога.",
        "app.local_no_net": "Нет связи с облаком — локальный режим диалога.",
        "app.realtime_off_local": (
            "Realtime недоступен (нет интернета или ключа), локальный режим "
            "отключён."
        ),
        "app.voice_error": "Голосовой модуль недоступен: {exc}",
        "app.listen_failed": (
            "Не удалось запустить голосовой ввод (нет wake word модели/микрофона)."
        ),
        "app.realtime_state": "Realtime: {msg}",
        "app.realtime_start_failed": (
            "Не удалось перезапустить голосовой режим: {msg}. Текстовый режим "
            "работает как прежде."
        ),
        "app.settings_failed": (
            "Не удалось полностью применить настройки: {msg}. Остальные "
            "параметры сохранены."
        ),
        "app.lang_restart": "Язык интерфейса изменён — перезапустите приложение.",
        # настройки
        "set.title": "Настройки",
        "set.sub": "ПРОВАЙДЕР · ГОЛОС · ИНСТРУМЕНТЫ",
        "set.window": "Немуся — настройки",
        "tab.llm": "LLM",
        "tab.voice": "Голос",
        "tab.character": "Характер",
        "tab.avatar": "Аватар",
        "avatar.intro": (
            "Окно персонажа поверх других окон. Уровень 1 — готовые спрайты, "
            "уровень 2 — встроенный 2D-скелет (дыхание, моргание, губы), "
            "уровень 3 — 3D-персонаж в отдельном процессе."
        ),
        "avatar.enabled": "Показывать персонажа",
        "avatar.mode": "Уровень",
        "avatar.mode.sprites": "2D-спрайты (PNG/WebP/APNG)",
        "avatar.mode.skeleton": "2D-скелет (без SDK)",
        "avatar.mode.model3d": "3D (VRM/glTF, отдельный процесс)",
        "avatar.size": "Размер окна, px",
        "avatar.opacity": "Прозрачность",
        "avatar.model": "Файл модели (VRM/GLB/GLTF)",
        "avatar.model_hint": "По умолчанию — модель Немуси (data/avatar/models/Nemesis.vrm).",
        "avatar.sprites": "Папка спрайтов",
        "avatar.sprites_hint": (
            "Файлы idle, listening, thinking, speaking, alert, locked с "
            "расширением .png, .webp или .apng. Пусто — встроенный персонаж."
        ),
        "tab.tts": "Озвучка (TTS)",
        "character.intro": (
            "Черты задают склонности, а базовые чувства — точка, к которой "
            "Немуся возвращается. Настроение и теплота меняются от общения и "
            "времени; их видно ниже и командой /emotions в Telegram."
        ),
        "character.enabled": "Характер и чувства включены",
        "character.mode": "Режим",
        "character.mode.basic": "Базовый",
        "character.mode.advanced": "Расширенный",
        "character.advanced_intro": (
            "Расширенный режим: опиши характер Немуси свободным текстом. "
            "Это дополняет ползунки с чертами."
        ),
        "character.advanced_placeholder": (
            "Например: говори мягко, но не сюсюкай; люби ироничные "
            "замечания; не называй меня «пользователь»..."
        ),
        "character.advanced_hint": (
            "Текст попадает в системный промпт, когда выбран расширенный "
            "режим. Ползунки и чувства продолжают работать."
        ),
        "character.rhythm": (
            "Ритм не настраивается: скука растёт сама, а если долго не "
            "отвечать на её сообщение — копится обида."
        ),
        "character.traits": "Черты характера",
        "character.feelings": "Базовые чувства",
        "character.proactive": "Собственная инициатива",
        "character.playfulness": "Игривость",
        "character.sensitivity": "Обидчивость",
        "character.attachment": "Привязанность",
        "character.independence": "Самостоятельность",
        "character.curiosity": "Любопытство",
        "character.mood": "Настроение",
        "character.energy": "Энергия",
        "character.trust": "Доверие",
        "character.hurt": "Обида",
        "character.proactive_enabled": "Может написать первой, если соскучится",
        "character.quiet": "Тихие часы",
        "character.state": "Текущее состояние",
        "character.refresh": "Обновить",
        "character.reset": "Сбросить чувства",
        "character.reset_confirm": (
            "Вернуть настроение, энергию, доверие, обиду, теплоту и "
            "привязанность к спокойным значениям?"
        ),
        "character.reset_done": "Чувства сброшены к спокойным значениям.",
        "character.hint": (
            "Чем выше привязанность и ниже самостоятельность, тем быстрее "
            "появляется скука. Теплота меняется от общения сама, а ползунок "
            "привязанности задаёт её базу. Тихие часы не дают писать ночью."
        ),
        "tab.mcp": "MCP",
        "tab.spotify": "Spotify",
        "tab.telegram": "Telegram",
        "tab.tools": "Инструменты",
        "tab.about": "О программе",
        "tab.skills": "Скиллы",
        "tab.modules": "Модули",
        "tab.guard": "NemoGuard",
        "guard.intro": (
            "Экранный замок NemoGuard. Это защита от любопытного взгляда, а не "
            "пароль Windows: Ctrl+Alt+Del и Диспетчер задач его обходят. "
            "NemoGuard сам запускается при входе в Windows и снова показывает замок, "
            "если экран был заблокирован. Для настоящей защиты задай пароль Windows "
            "и включи BitLocker."
        ),
        "guard.status_configured": "Пароль задан",
        "guard.status_not_configured": "Пароль не задан",
        "guard.status_locked": "Экран заблокирован",
        "guard.status_unlocked": "Экран не заблокирован",
        "guard.status_daemon_on": "Сторож работает (PID {pid})",
        "guard.status_daemon_off": "Сторож не запущен",
        "guard.status_error": "Состояние недоступно: {msg}",
        "guard.password_box": "Пароль NemoGuard",
        "guard.new_password": "Новый пароль",
        "guard.repeat_password": "Повтори пароль",
        "guard.password_placeholder": "Минимум 4 символа",
        "guard.set_password": "Задать пароль",
        "guard.err_short": "Пароль слишком короткий: нужно минимум 4 символа.",
        "guard.err_mismatch": "Пароли не совпадают.",
        "guard.err_set": "Не получилось сохранить пароль: {msg}",
        "guard.replace_confirm": (
            "Пароль уже задан. Заменить его? Ключ Google Authenticator "
            "останется прежним, а код восстановления станет новым."
        ),
        "guard.saved_ok": (
            "Пароль сохранён. Сохрани код восстановления и ключ Google Authenticator — "
            "они показываются один раз."
        ),
        "guard.confirm_totp": "Подтвердить код",
        "guard.confirm_step": (
            "Отсканируй QR-код, введи 6-значный код из Google Authenticator в поле "
            "«6-значный код» и нажми «Подтвердить код». Без этого пароль не сохранится."
        ),
        "guard.confirm_step_keep": (
            "Ключ Google Authenticator не меняется: введи текущий 6-значный код "
            "из приложения в поле «6-значный код» и нажми «Подтвердить код»."
        ),
        "guard.err_code": "Код не подошёл: {msg}",
        "guard.totp_confirmed": "Код верный — Google Authenticator подключён, пароль сохранён.",
        "guard.recovery": "Код восстановления (показывается один раз): {code}",
        "guard.totp": "Google Authenticator (обязательно)",
        "guard.totp_hint": (
            "Отсканируй QR-код: Google Authenticator → «+» → «Сканировать QR-код». "
            "Если камера не читает, добавь ключ вручную: «+» → «Ввести ключ настройки». "
            "На экране блокировки введи пароль или 6-значный код из приложения (любой один)."
        ),
        "guard.show_totp": "Показать QR и ключ",
        "guard.totp_key": "Ключ для ручного ввода: {secret}",
        "guard.totp_now": "Код сейчас: {code} (меняется каждые 30 с)",
        "guard.totp_left": "обновится через {seconds} с",
        "guard.qr_error": "Не получилось нарисовать QR-код: {msg}",
        "guard.totp_missing": (
            "Для этого пароля Google Authenticator не задан. Задай пароль заново."
        ),
        "guard.code_placeholder": "Код: 123-456",
        "guard.check_code": "Проверить код",
        "guard.code_ok": "Код верный — приложение настроено.",
        "guard.code_bad": "Код не подошёл. Проверь время на телефоне и ключ.",
        "guard.lock_now": "Заблокировать экран сейчас",
        "guard.lock_title": "NemoGuard",
        "guard.lock_confirm": (
            "Заблокировать экран сейчас? Для входа понадобится пароль или код Google "
            "Authenticator (или код восстановления)."
        ),
        "guard.note": (
            "Код восстановления показывается только один раз при задании пароля и не "
            "хранится в настройках (в файле лежит только его хеш) — повторно посмотреть "
            "его нельзя; чтобы получить новый, задай пароль заново. Забыл пароль — войди "
            "по коду Google Authenticator или коду восстановления. Если потерял всё — "
            "удали data/nemoguard/secret.bin из консоли. Это может сделать любой, у кого "
            "есть доступ к твоей учётной записи Windows."
        ),
        "guard.watch_box": "Наблюдение за ПК",
        "guard.watch_hint": (
            "Сторож следит за автозагрузкой и задачами планировщика, съёмными дисками, "
            "Wi-Fi и DNS, камерой, микрофоном и экраном. Автозапуск с USB отключён. "
            "Данные обновляет сторож; если он не запущен, список может быть старым."
        ),
        "guard.watch_refresh": "Обновить журнал",
        "guard.watch_baseline": "Запомнить файлы",
        "guard.watch_trap_reset": "Восстановить приманки",
        "guard.watch_trap_confirm": (
            "Пересоздать файлы-приманки? Старые файлы будут заменены новыми."
        ),
        "guard.watch.trap_reset_ok": "Приманки восстановлены: {count} файлов.",
        "guard.watch.baseline_ok": "Эталон файлов обновлён: {count} файлов.",
        "guard.watch.selfdefense_on": "Самозащита: хранитель сторожа работает",
        "guard.watch.selfdefense_off": "Самозащита: хранитель сторожа не запущен",
        "guard.watch.honeypot_ready": "Ловушка для шифровальщика: готова ({count} файлов)",
        "guard.watch.honeypot_triggered": "Ловушка для шифровальщика: сработала",
        "guard.watch.honeypot_none": "Ловушка для шифровальщика: не создана",
        "guard.watch.integrity": "Эталон целостности: {count} файлов",
        "guard.watch.integrity_none": "Эталон целостности: не задан",
        "guard.watch.reason_changed": "изменён",
        "guard.watch.reason_missing": "пропал",
        "guard.watch.reason_extra": "лишний файл",
        "guard.watch.suspects_none": "не определены",
        "guard.watch.empty": "Событий безопасности пока нет.",
        "guard.watch.autostart": "Автозагрузка: {count}",
        "guard.watch.tasks": "Задачи планировщика: {count}",
        "guard.watch.drives": "Съёмные диски: {drives}",
        "guard.watch.drives_none": "нет",
        "guard.watch.network": "Wi-Fi: {ssid}; DNS: {dns}",
        "guard.watch.network_none": "Wi-Fi: нет; DNS: нет",
        "guard.watch.access": "Сейчас используют: {items}",
        "guard.watch.access_none": "Камера, микрофон и экран не используются.",
        "guard.watch.kind_camera": "камера",
        "guard.watch.kind_microphone": "микрофон",
        "guard.watch.kind_screen": "экран",
        "guard.watch.ev.autostart_added": "Новая автозагрузка: {name} ({source})",
        "guard.watch.ev.autostart_changed": "Изменена автозагрузка: {name} ({source})",
        "guard.watch.ev.autostart_removed": "Удалена автозагрузка: {name} ({source})",
        "guard.watch.ev.scheduled_task_added": "Новая задача планировщика: {name}",
        "guard.watch.ev.scheduled_task_removed": "Удалена задача планировщика: {name}",
        "guard.watch.ev.usb_connected": "Подключён съёмный диск: {drive} {label}",
        "guard.watch.ev.usb_disconnected": "Отключён съёмный диск: {drive} {label}",
        "guard.watch.ev.usb_autorun_blocked": "Автозапуск с USB отключён",
        "guard.watch.ev.wifi_connected": "Подключение к Wi-Fi: {ssid} (было: {previous})",
        "guard.watch.ev.wifi_disconnected": "Wi-Fi отключён (было: {previous})",
        "guard.watch.ev.dns_changed": "Сменились DNS: {servers} (было: {previous})",
        "guard.watch.ev.access_started": "{kind}: {app} — используется",
        "guard.watch.ev.access_stopped": "{kind}: {app} — больше не используется",
        "guard.watch.ev.monitor_error": "Ошибка наблюдения ({check}): {error}",
        "guard.watch.ev.file_changed": "Изменён файл: {file}",
        "guard.watch.ev.file_missing": "Пропал файл: {file}",
        "guard.watch.ev.file_added": "Появился новый файл: {file}",
        "guard.watch.ev.file_restored": "Файл восстановлен: {file}",
        "guard.watch.ev.integrity_baseline_created": (
            "Создан эталон целостности: {count} файлов"
        ),
        "guard.watch.ev.integrity_baseline_updated": (
            "Эталон целостности обновлён: {count} файлов"
        ),
        "guard.watch.ev.honeypot_created": (
            "Создана ловушка для шифровальщика: {count} файлов"
        ),
        "guard.watch.ev.honeypot_reset": (
            "Приманки ловушки восстановлены: {count} файлов"
        ),
        "guard.watch.ev.ransomware_detected": (
            "Ловушка сработала: {reason} — {file}. Экран заблокирован. "
            "Процессы: {suspects}"
        ),
        "guard.watch.ev.selfdefense_task_installed": (
            "Самозащита: задача планировщика создана"
        ),
        "guard.watch.ev.selfdefense_failed": (
            "Самозащита: не удалось создать задачу ({error})"
        ),
        "guard.watch.ev.watchdog_started": "Хранитель сторожа запущен",
        "guard.watch.ev.watchdog_error": "Ошибка хранителя: {error}",
        "guard.watch.ev.unlock_request": "Запрошена разблокировка: {source}",
        "guard.watch.ev.remote_unlock": "Экран разблокирован удалённо: {source} {reason}",
        "guard.watch.ev.remote_unlock_failed": (
            "Удалённая разблокировка не удалась: {source}"
        ),
        "guard.watch.ev.unlock_request_ignored": (
            "Заявка на разблокировку отклонена: {reason}"
        ),
        "guard.watch.ev.unlock_denied": (
            "Разблокировка запрещена: {source} ({reason})"
        ),
        "guard.watch.ev.unlock_rejected": (
            "Разблокировка отклонена: {source} ({reason})"
        ),
        "guard.watch.ev.unlock_rate_limited": (
            "Разблокировка: слишком часто ({source})"
        ),
        "modules.enable": "Включить модули",
        "modules.enable_tip": (
            "Тяжёлые подсистемы в отдельных процессах: воркер и свой агент."
        ),
        "modules.hint": (
            "Модуль получает свои инструменты агенту, может присылать события "
            "и работает в отдельном процессе со своей памятью."
        ),
        "modules.empty": "Модулей нет в папке modules.",
        "modules.settings": "Настроить…",
        "modules.settings_tip": "Параметры модуля из его module.yaml.",
        "modules.settings_title": "Модуль: {name}",
        "modules.settings_sub": (
            "Изменения сохранятся вместе с общими настройками; модуль "
            "перезапустится и применит их."
        ),
        "modules.enabled": "Модуль включён",
        "modules.auto_start": "Автозапуск",
        "modules.auto_default": "Как в манифесте",
        "modules.auto_yes": "Запускать вместе с ядром",
        "modules.auto_no": "Только вручную",
        "modules.auto_hint": "Автозапуск поднимает воркер сразу после старта ядра.",
        "modules.reset": "Сбросить настройки",
        "modules.group_main": "Основные",
        "modules.no_settings": (
            "У этого модуля нет объявленных настроек — только включение "
            "и автозапуск."
        ),
        "modules.list_placeholder": "значения через запятую",
        "modules.browse": "Обзор…",
        "modules.files_add": "Добавить схемы…",
        "modules.files_empty": (
            "Схем пока нет. Нажмите «Добавить схемы», чтобы выбрать файлы."
        ),
        "modules.files_remove": "Убрать схему",
        "modules.files_clear": "Очистить список",
        "modules.files_count": "Файлов: {count}",
        # Telegram-бот
        "tg.enable": "Включить Telegram-бота",
        "tg.enable_tip": (
            "Писать Немусе в Telegram и получать ответы и файлы прямо в чат"
        ),
        "tg.hint": (
            "Бот выполняет команды на этом компьютере, поэтому слушает только "
            "указанные ID: случайный человек не получит доступ к ноутбуку. "
            "Свой ID можно узнать у @userinfobot. Без токена и хотя бы одного ID "
            "бот не запустится."
        ),
        "tg.token": "Токен бота",
        "tg.users": "ID пользователей",
        "tg.admin": "ID администратора",
        "tg.admin_tip": (
            "Главный ID: только он может смотреть чаты других пользователей "
            "командой /chats. Это поле есть только в GUI, не в WebApp."
        ),
        "tg.users_tip": (
            "Кому разрешено писать боту — через запятую. Другим бот ответит «Доступ запрещён»."
        ),
        "tg.allow_groups": "Отвечать в группах",
        "tg.transcribe": "Распознавать голосовые сообщения",
        "tg.hints": "Показывать подсказки и примеры",
        "tg.hints_tip": (
            "Примеры задач, первая подсказка и кнопки действий под вложениями. "
            "/help остаётся доступной всегда."
        ),
        "tg.advanced_ui": "Живой ответ и rich-сообщения",
        "tg.advanced_ui_tip": (
            "Нативный стрим ответа с кнопкой «Стоп», rich-сообщения и "
            "ephemeral-ответы в группах. При любой ошибке Bot API бот сам "
            "вернётся к обычному прогрессу."
        ),
        "tg.max_file": "Максимальный файл",
        "tg.mb": "МБ",
        "tg.check": "Проверить токен",
        "tg.botfather": "Открыть @BotFather",
        "tg.checking": "Проверяю токен…",
        "tg.check_ok": "Токен верный: @{username}",
        "tg.check_fail": "Токен не подошёл: {msg}",
        "tg.need_token": "Сначала вставьте токен от @BotFather.",
        "tg.status_running": "Бот @{username} слушает Telegram.",
        "tg.status_error": "Бот не запустился: {msg}",
        "tg.status_off": "Бот выключен — включите галочку и сохраните настройки.",
        "tg.autostart_group": "Демон без окна",
        "tg.autostart": "Запускать Telegram-бота при входе в Windows",
        "tg.autostart_tip": (
            "В автозагрузке Windows появится ярлык «Немуся Telegram». Он "
            "запускает бота после входа в систему даже с закрытым "
            "приложением; надзиратель в задаче NemusTelegram сам поднимает "
            "бота после сбоя и возвращает его после закрытия GUI."
        ),
        "tg.daemon_start": "Запустить демона «Немуся Telegram» сейчас",
        "tg.daemon_start_ok": (
            "Задача запущена: пока открыто GUI, бота держит приложение, "
            "а после закрытия подхватит демон."
        ),
        "tg.daemon_start_fail": "Не удалось запустить демона: {msg}",
        "tg.autostart_on": (
            "Автозапуск включён: ярлык «Немуся Telegram» и задача "
            "NemusTelegram активны."
        ),
        "tg.autostart_off": "Автозапуск выключен.",
        "tg.autostart_pending_on": "Автозапуск включится после сохранения настроек.",
        "tg.autostart_pending_off": "Автозапуск выключится после сохранения настроек.",
        "tg.autostart_fail": "Не удалось изменить автозапуск: {msg}",
        "tg.autostart_unsupported": "Автозапуск доступен только в Windows.",
        "tg.howto": (
            "Напишите боту текст, пришлите файл, фото или голосовое — задача "
            "выполнится здесь, а результат и готовые файлы бот пришлёт в чат. "
            "Видео можно попросить превратить в круг: «сделай из этого видео кружок»."
        ),
        # скиллы (формат Claude Agent Skills)
        "skills.enable": "Включить скиллы",
        "skills.enable_tip": (
            "Скиллы в формате Claude Agent Skills: модель видит названия и "
            "описания, а полный текст подгружает сама."
        ),
        "skills.toggle_tip": "Включить или выключить скилл {name}",
        "skills.refresh": "Обновить",
        "skills.open_folder": "Открыть папку",
        "skills.open_folder_tip": "Где лежат скиллы на диске",
        "skills.hint": (
            "Скилл — папка с файлом SKILL.md: название, описание и пошаговая "
            "инструкция (плюс свои скрипты рядом). Модель видит в промпте только "
            "названия и описания, а полный текст подгружает сама, когда задача "
            "подходит под описание. Формат совместим с Claude Code — те же папки "
            "читают и другие агенты. Свой скилл модель создаёт инструментом "
            "create_skill."
        ),
        "skills.folder": "Папка",
        "skills.empty": (
            "Скиллов нет. Создайте папку .agents/skills/<имя>/ с файлом SKILL.md "
            "(шапка из name и description между «---») или попросите Немусю "
            "сохранить навык через create_skill."
        ),
        "skills.no_desc": "без описания",
        "skills.more": "Нажмите на описание — будет подробнее",
        "skills.in_instruction": "В инструкции:",
        "skills.tools": "Инструменты:",
        "skills.path": "Путь:",
        "skills.count": "Найдено скиллов: {n}. Снятие галочки прячет скилл от модели.",
        "skills.count_filtered": "Показано: {shown} из {total}. Снятие галочки прячет скилл от модели.",
        "skills.search": "Поиск по названию или описанию…",
        # магазин скиллов
        "btn.store": "Магазин",
        "store.button_tip": "Магазин: готовые скиллы, плагины и локальные модели в один клик",
        # редактор команд (сценариев)
        "btn.commands": "🧩 Команды",
        "btn.commands_tip": "Команды: визуальные сценарии «триггер → условие → действие»",
        "commands.window": "Редактор команд",
        "commands.title": "Команды",
        "commands.properties": "СВОЙСТВА УЗЛА",
        "commands.new": "＋ Команда",
        "commands.delete": "Удалить",
        "commands.add_node": "＋ Узел",
        "commands.auto_layout": "Авто-раскладка",
        "commands.run": "▶ Запустить",
        "commands.ungrouped": "Без группы",
        "commands.empty": "Выберите команду слева или создайте новую.",
        "commands.new_prompt": "Название команды:",
        "commands.delete_confirm": "Удалить команду «{name}»?",
        "commands.running": "Выполняю «{name}»…",
        "commands.busy": "Команда «{name}» уже выполняется.",
        "commands.select_node": "Кликните по узлу, чтобы настроить его. Потяните от кружка справа к другому узлу — это связь. Delete удаляет выбранное.",
        "commands.node_delete": "Удалить узел",
        "commands.selection_delete": "Удалить выбранное",
        "commands.multi_selected": "Выбрано блоков: {nodes} · связей: {edges}. Удалить — кнопка ниже или Delete.",
        "commands.canvas_empty_hint": (
            "Команда пустая. Нажми «＋ Узел» сверху или нажми правой кнопкой по холсту. "
            "Связь: тащи кружок справа от блока к другому блоку."
        ),
        "commands.saved": "Изменения сохранены.",
        "commands.item_tip": "Триггеров: {triggers} · действий: {actions}",
        "commands.save_failed": "Не удалось сохранить команду: {error}",
        "commands.undo": "↶ Отменить",
        "commands.undo_tip": "Отменить последнее действие (Ctrl+Z)",
        "commands.redo": "↷ Повторить",
        "commands.redo_tip": "Повторить отменённое действие (Ctrl+Y)",
        "commands.undo_empty": "Отменять нечего.",
        "commands.undo_done": "Действие отменено.",
        "commands.redo_empty": "Повторять нечего.",
        "commands.redo_done": "Действие повторено.",
        "commands.zoom_out": "−",
        "commands.zoom_out_tip": "Уменьшить масштаб (Ctrl+колесо мыши)",
        "commands.zoom_in": "＋",
        "commands.zoom_in_tip": "Увеличить масштаб (Ctrl+колесо мыши)",
        "commands.zoom_reset_tip": "Сбросить масштаб до 100%",
        "commands.zoom_fit": "Вписать",
        "commands.zoom_fit_tip": "Показать всю схему целиком",
        "commands.search": "Поиск команд…",
        "commands.search_empty": "По запросу «{query}» ничего не найдено.",
        "commands.rename_btn": "✎",
        "commands.rename_tip": "Переименовать команду и сменить группу (двойной клик по списку)",
        "commands.rename_title": "Свойства команды",
        "commands.rename_name": "Название",
        "commands.rename_group": "Группа",
        "commands.group_placeholder": "Необязательно",
        "commands.renamed": "Команда сохранена.",
        "commands.copied": "Скопировано узлов: {count}",
        "commands.ctx_duplicate": "Дублировать (Ctrl+D)",
        "commands.ctx_disconnect": "Отсоединить",
        "commands.ctx_delete": "Удалить узел (Delete)",
        "commands.ctx_delete_edge": "Удалить связь",
        "commands.ctx_paste": "Вставить сюда (Ctrl+V)",
        "commands.vars_hint": (
            "Подсказка: в текстах и аргументах можно писать {last} — итог прошлого "
            "шага, и {имя} — переменную из узла «Задать переменную»."
        ),
        "commands.json_placeholder": "Например: {\"action\": \"play_pause\"}",
        "commands.canvas_tip": (
            "Узлы двигаются перетаскиванием мышью. Холст: зажми среднюю кнопку мыши "
            "или Space + левую кнопку. Масштаб: Ctrl+колесо. Правая кнопка — меню."
        ),
        "commands.port_tip_out": "Потяните от этого кружка к другому узлу, чтобы создать связь",
        "commands.port_tip_in": "Сюда приходит связь",
        "commands.yes": "да",
        "commands.no": "нет",
        "commands.run_blocked_title": "Команда не готова",
        "commands.run_blocked": "Исправь ошибки перед запуском:\n{errors}",
        "commands.cat.trigger": "Триггеры",
        "commands.cat.flow": "Поток",
        "commands.cat.action": "Действия",
        "commands.node.trigger_phrase": "Фраза",
        "commands.node.trigger_hotkey": "Горячая клавиша",
        "commands.node.trigger_schedule": "Расписание",
        "commands.node.trigger_manual": "Вручную",
        "commands.node.trigger_startup": "При запуске",
        "commands.node.condition": "Условие",
        "commands.node.delay": "Задержка",
        "commands.node.note": "Заметка",
        "commands.node.action_open_url": "Открыть URL",
        "commands.node.action_notify": "Уведомление",
        "commands.node.action_speak": "Сказать вслух",
        "commands.node.action_type_text": "Напечатать текст",
        "commands.node.action_run_tool": "Инструмент",
        "commands.node.action_set_variable": "Задать переменную",
        "commands.node.action_press_key": "Нажать клавиши",
        "commands.node.action_run_scenario": "Запустить команду",
        "commands.node.action_open_path": "Открыть файл/папку",
        "commands.node.condition_group": "Группа условий",
        "commands.node.switch": "Выбор варианта",
        "commands.node.loop": "Цикл",
        "commands.node.try_catch": "Попытка / Перехват",
        "commands.node.action_stop": "Остановить команду",
        "commands.node.action_append_file": "Запись в файл",
        "commands.field.action_append_file.path": "Файл",
        "commands.field.action_append_file.text": "Текст",
        "commands.sum.append_file": "записать в {path}",
        "commands.err.stale_edge": "Связь в вариант «{port}» больше не существует — удали её или поправь варианты.",
        "commands.export": "Экспорт",
        "commands.export_tip": "Сохранить эту команду в JSON-файл",
        "commands.export_title": "Экспорт команды",
        "commands.exported": "Команда экспортирована: {path}",
        "commands.export_failed": "Не удалось сохранить файл: {error}",
        "commands.import": "Импорт",
        "commands.import_tip": "Загрузить команду из JSON-файла (с проверкой)",
        "commands.import_title": "Импорт команды",
        "commands.import_failed": "Не удалось импортировать: {error}",
        "commands.import_blocked": "Импорт отклонён:\n{details}",
        "commands.import_blocked_tool": "Инструмент «{tool}» запрещён: {reason}",
        "commands.imported": "Команда «{name}» импортирована.",
        "commands.step_running": "Выполняю: {node}",
        "commands.step_done": "{node} — готово ({ms} мс)",
        "commands.step_error": "Ошибка в «{node}»: {error} ({ms} мс)",
        "commands.ms": "мс",
        "commands.field.condition_group.op": "Режим",
        "commands.field.condition_group.rules": "Правила",
        "commands.field.switch.value": "Значение",
        "commands.field.switch.cases": "Варианты (через |)",
        "commands.field.loop.times": "Повторов",
        "commands.field.loop.interval": "Пауза между, с",
        "commands.field.concurrency": "Повторный запуск",
        "commands.field.max_steps": "Макс. шагов",
        "commands.field.timeout_sec": "Лимит времени",
        "commands.seconds_short": "с",
        "commands.opt.op.all": "Все (И)",
        "commands.opt.op.any": "Хотя бы одно (ИЛИ)",
        "commands.opt.groupop.all": "Все (И)",
        "commands.opt.groupop.any": "Хотя бы одно (ИЛИ)",
        "commands.opt.concurrency.skip": "Пропустить",
        "commands.opt.concurrency.queue": "В очередь",
        "commands.opt.concurrency.replace": "Заменить прошлый",
        "commands.stop": "■ Стоп",
        "commands.stop_tip": "Остановить выполняющуюся команду",
        "commands.stopping": "Останавливаю «{name}»…",
        "commands.cmd_settings": "Настройки команды",
        "commands.cmd_settings_hint": (
            "Повторный запуск: пропустить (если уже идёт), поставить в очередь или "
            "заменить прошлый. Лимит времени 0 — без ограничения."
        ),
        "commands.rules_add": "＋ Правило",
        "commands.rules_add_group": "＋ Группа",
        "commands.rules_not": "НЕ",
        "commands.rules_remove": "Удалить правило",
        "commands.rules_remove_group": "Удалить группу",
        "commands.port.true": "да",
        "commands.port.false": "нет",
        "commands.port.default": "иначе",
        "commands.port.body": "тело",
        "commands.port.done": "после",
        "commands.port.try": "попытка",
        "commands.port.catch": "перехват",
        "commands.sum.cond_group": "правил: {n} ({op})",
        "commands.sum.switch": "выбор: {value}",
        "commands.sum.loop": "повторить {n} раз",
        "commands.sum.try_catch": "попытка / перехват",
        "commands.sum.stop": "остановить команду",
        "commands.err.no_rules": "В группе условий нет ни одного правила.",
        "commands.err.rules_depth": "Слишком глубокая вложенность групп условий.",
        "commands.err.bad_times": "Число повторов должно быть от 1 до 100.",
        "commands.field.trigger_phrase.text": "Фраза",
        "commands.field.trigger_phrase.mode": "Совпадение",
        "commands.field.trigger_hotkey.keys": "Клавиши",
        "commands.field.trigger_schedule.schedule": "Тип",
        "commands.field.trigger_schedule.at": "Время (ЧЧ:ММ)",
        "commands.field.trigger_schedule.every_minutes": "Каждые, мин",
        "commands.field.trigger_schedule.days": "Дни",
        "commands.field.condition.check": "Проверка",
        "commands.field.condition.value": "Значение",
        "commands.field.condition.expected": "Ожидаемое",
        "commands.field.condition.start": "С (ЧЧ:ММ)",
        "commands.field.condition.end": "По (ЧЧ:ММ)",
        "commands.field.delay.seconds": "Секунд",
        "commands.field.note.text": "Текст заметки",
        "commands.field.action_open_url.url": "Адрес",
        "commands.field.action_notify.text": "Текст",
        "commands.field.action_speak.text": "Текст",
        "commands.field.action_type_text.text": "Текст",
        "commands.field.action_run_tool.tool": "Имя инструмента",
        "commands.field.action_run_tool.args": "Аргументы (JSON)",
        "commands.field.action_set_variable.name": "Имя",
        "commands.field.action_set_variable.value": "Значение",
        "commands.field.action_press_key.keys": "Клавиши",
        "commands.field.action_run_scenario.scenario": "Команда",
        "commands.field.action_open_path.path": "Путь",
        "commands.opt.mode.contains": "Содержит фразу",
        "commands.opt.mode.exact": "Точное совпадение",
        "commands.opt.mode.starts_with": "Начинается с",
        "commands.opt.mode.regex": "Шаблон (regex)",
        "commands.opt.schedule.daily": "Каждый день",
        "commands.opt.schedule.interval": "Каждые N минут",
        "commands.opt.days.every_day": "Каждый день",
        "commands.opt.days.weekdays": "Будни",
        "commands.opt.days.weekend": "Выходные",
        "commands.opt.check.process_running": "Запущен процесс",
        "commands.opt.check.file_exists": "Существует файл",
        "commands.opt.check.time_between": "Время между",
        "commands.opt.check.weekday": "День недели",
        "commands.opt.check.window_title": "Заголовок окна",
        "commands.opt.check.variable_equals": "Переменная равна",
        "commands.opt.check.file_contains": "Файл содержит",
        "commands.sum.phrase": "«{text}»",
        "commands.sum.schedule_interval": "каждые {n} мин",
        "commands.sum.schedule_daily": "ежедневно в {at}",
        "commands.sum.manual": "запуск кнопкой",
        "commands.sum.startup": "при запуске Немуси",
        "commands.sum.cond_process": "процесс: {value}",
        "commands.sum.cond_file": "файл: {value}",
        "commands.sum.cond_file_contains": "файл {value} содержит {expected}",
        "commands.sum.cond_time": "время {start}–{end}",
        "commands.sum.cond_weekday": "день недели: {value}",
        "commands.sum.cond_window": "окно: {value}",
        "commands.sum.cond_var": "{value} = {expected}",
        "commands.sum.delay": "подождать {n} с",
        "commands.sum.set_var": "{name} = {value}",
        "commands.sum.run_scenario": "запустить «{name}»",
        "commands.err.invalid": "Команда повреждена.",
        "commands.err.no_trigger": "В команде нет ни одного триггера.",
        "commands.err.empty_field": "Не заполнено поле «{field}» у узла «{node}».",
        "commands.err.bad_regex": "Неверный шаблон regex: {value}",
        "commands.err.bad_interval": "Интервал должен быть больше нуля.",
        "commands.err.bad_time": "Неверное время «{value}» в поле «{field}» (нужно ЧЧ:ММ).",
        "commands.err.bad_weekday": "Неверные дни недели «{value}» (нужны числа 1–7, например 1,2,3,4,5).",
        "commands.err.bad_json": "Неверный JSON в поле «{field}»: {value}",
        "commands.err.unknown_scenario": "Команда «{value}» не найдена.",
        "commands.err.cycle": "В схеме есть кольцо связей — часть шагов может не выполниться.",
        "commands.err.unreachable": "Узел «{node}» ни к чему не подключён и не выполнится.",
        "scenario.triggered": "▶ Команда: {names}",
        "scenario.cooldown": "⏳ Команда «{names}» уже выполнялась — подожди пару секунд.",
        "scenario.confirm_title": "Команда просит подтверждение",
        "scenario.confirm_body": "Выполнить инструмент {tool}?\n{args}",
        "store.title": "Магазин",
        "store.command": "Установить командой",
        "store.command_tip": (
            "Вставить команду Claude/npx: npx -y skills add owner/repo --skill имя"
        ),
        "store.command_title": "Установка скилла или плагина командой",
        "store.command_label": (
            "Команда установки (Claude/npx):\n"
            "например, npx -y skills add owner/repo --skill имя"
        ),
        "store.command_running": "Устанавливаем по команде с GitHub…",
        "store.command_fail": "Не удалось установить по команде: {msg}",
        "store.section.skills": "Скиллы",
        "store.section.plugins": "Плагины",
        "store.section.models": "Модели",
        "store.models.hardware_loading": "Определяю железо ноутбука…",
        "store.models.hardware": (
            "Железо: {summary}. Комфортно пойдут модели до ~{budget} GB."
        ),
        "store.models.hint": (
            "Локальные GGUF-модели с Hugging Face. В поиске можно фильтровать "
            "по размеру модели и сортировать по звёздам (лайкам) или скачиваниям."
        ),
        "store.models.search_placeholder": (
            "Поиск GGUF-моделей: qwen, llama, gemma…"
        ),
        "store.models.sort_likes": "Сначала по звёздам",
        "store.models.sort_downloads": "Сначала по скачиваниям",
        "store.models.sort_name": "По названию",
        "store.models.size.all": "Любой размер",
        "store.models.size.le2": "до 2B",
        "store.models.size.b3_5": "2–5B",
        "store.models.size.b6_10": "5–10B",
        "store.models.size.gt10": "больше 10B",
        "store.models.loading": "Ищу модели на Hugging Face…",
        "store.models.found": "Найдено: {n}",
        "store.models.search_failed": "Не удалось выполнить поиск",
        "store.models.search_hint": (
            "Введи запрос или оставь поле пустым, чтобы увидеть популярные модели."
        ),
        "store.models.empty_filter": (
            "Под этот фильтр ничего не подошло. Попробуй другой размер."
        ),
        "store.models.gated": "нужен доступ",
        "store.models.files": "Файлы",
        "store.models.files_title": "Файлы модели: {repo}",
        "store.models.files_caption": (
            "Выбери файл для скачивания. Разбитые на части файлы склеятся автоматически."
        ),
        "store.models.cancel": "Отмена",
        "store.models.download": "Скачать",
        "store.models.rec_desc": (
            "Подходит под железо ноутбука. Квантование Q4_K_M — хороший баланс "
            "качества и размера."
        ),
        "store.models.rec_empty": "Нет рекомендаций",
        "store.models.fetching_files": "Загружаю список файлов {repo}…",
        "store.models.downloading": "Скачиваю {name}: {progress}",
        "store.models.download_done": (
            "Модель скачана и появилась во вкладке «Скачанные»."
        ),
        "store.models.download_failed": "Не удалось скачать модель: {msg}",
        "store.models.installed_failed": (
            "Не удалось прочитать папку моделей: {msg}"
        ),
        "store.models.installed_empty": "Скачанных моделей пока нет.",
        "store.models.active": "Активная",
        "store.models.card_meta": "{size} · {path}",
        "store.models.use": "Сделать активной",
        "store.models.remove": "Удалить",
        "store.models.remove_title": "Удаление модели",
        "store.models.remove_ask": "Удалить модель {name}?",
        "store.models.activate_failed": "Не удалось выбрать модель: {msg}",
        "store.models.activated": "Модель {name} стала активной.",
        "store.models.remove_failed": "Не удалось удалить модель: {msg}",
        "store.models.removed": "Модель {name} удалена.",
        "store.plugin_hint": (
            "Плагины Claude Code целиком: скиллы, команды и агенты внутри. "
            "Скиллы работают как обычные, а команды вызываются так: «/плагин:команда»."
        ),
        "store.plugin_search_placeholder": "Поиск плагинов на GitHub: review, git, tests…",
        "store.plugin_loading": "Загружаем плагины с GitHub…",
        "store.plugin_rec_empty": (
            "Не удалось загрузить плагины. Проверьте интернет и нажмите «Обновить»."
        ),
        "store.plugin_installed_empty": (
            "Плагинов пока нет. Выберите подходящий в «Рекомендуемых» или найдите поиском."
        ),
        "store.plugin_parts": "скиллов: {skills} · команд: {commands} · агентов: {agents}",
        "store.version": "v{version}",
        "store.plugin_install": "Установить плагин «{name}» целиком",
        "store.plugin_installing": "Скачиваем плагин «{name}»…",
        "store.plugin_installed_status": (
            "Плагин «{name}» установлен: его скиллы и команды уже доступны."
        ),
        "store.plugin_install_fail": "Не удалось установить плагин «{name}»: {msg}",
        "store.plugin_update_tip": "Обновить плагин «{name}» с GitHub",
        "store.plugin_remove_tip": "Удалить плагин «{name}» целиком",
        "store.plugin_member": "в составе плагина «{name}»",
        "store.pack_member": "в составе набора «{name}»",
        "store.plugin_local_zip": "Из .zip",
        "store.plugin_local_folder": "Из папки",
        "store.plugin_local_zip_tip": (
            "Поставить плагин, скилл-пак или мега-пак из архива целиком"
        ),
        "store.plugin_local_folder_tip": (
            "Поставить плагин, скилл-пак или мега-пак из папки на диске"
        ),
        "store.plugin_local_zip_title": "Выберите архив с плагинами или скиллами",
        "store.plugin_local_folder_title": "Выберите папку с плагинами или скиллами",
        "store.plugin_local_filter": "Архивы плагинов (*.zip)",
        "store.plugin_local_fail": "Плагин из файла не установлен: {msg}",
        "store.local_source": "источник: {path}",
        "store.source_manual": "источник: поставлен вручную",
        "store.source_repo": "источник: {repo}",
        "store.source_repo_path": "источник: {repo} · {path}",
        "store.skill_local_zip_tip": (
            "Поставить скилл, скилл-пак или мега-пак из скачанного архива"
        ),
        "store.skill_local_folder_tip": (
            "Поставить скилл, скилл-пак или мега-пак из папки на диске"
        ),
        "store.skill_local_zip_title": "Выберите архив со скиллами или плагинами",
        "store.skill_local_folder_title": "Выберите папку со скиллами или плагинами",
        "store.skill_local_filter": "Архивы скиллов (*.zip)",
        "store.skill_local_fail": "Скилл из файла не установлен: {msg}",
        "store.hint": (
            "Готовые скиллы с GitHub: нажмите «+», и скилл встанет в вашу папку "
            "скиллов — Немуся увидит его со следующего запроса, без перезапуска."
        ),
        "store.search_placeholder": "Поиск на GitHub: pdf, excel, видео, дизайн…",
        "store.find": "Найти",
        "store.refresh": "Обновить",
        "store.refresh_tip": "Пересобрать витрину со случайной подборкой",
        "store.tab.recommended": "Рекомендуемые",
        "store.tab.search": "Поиск",
        "store.tab.installed": "Скачанные",
        "store.tab.installed_count": "Скачанные ({n})",
        "store.loading": "Загружаем с GitHub…",
        "store.search_hint": "Введите запрос — найдём скиллы в репозиториях GitHub.",
        "store.search_empty": "По запросу «{query}» ничего не нашлось. Попробуйте другое слово.",
        "store.rec_empty": "Не удалось загрузить витрину. Проверьте интернет и нажмите «Обновить».",
        "store.rec_end": "Это все скиллы, что нашлись, — остальное ищите через поиск.",
        "store.rec_loading": "Догружаем витрину с GitHub…",
        "store.filter_tip": "Показать скиллы только одного репозитория",
        "store.filter_all": "Все репозитории ({n})",
        "store.sort_tip": "Порядок витрины: по звёздам или по свежести репозитория",
        "store.sort.stars": "По звёздам",
        "store.sort.new": "По новизне",
        "store.fresh": "обновлён {date}",
        "store.search_loading": "Догружаем результаты с GitHub…",
        "store.search_end": "Это все результаты — уточните запрос, чтобы найти больше.",
        "store.files": "файлов: {n}",
        "store.plugin": "плагин {name}",
        "store.install": "Установить скилл «{name}»",
        "store.installing": "Скачиваем «{name}»…",
        "store.installed": "установлен",
        "store.installed_status": "Скилл «{name}» установлен — он уже в папке скиллов.",
        "store.install_fail": "Не удалось установить «{name}»: {msg}",
        "store.load_fail": "Не удалось прочитать папку скиллов: {msg}",
        "store.installed_empty": (
            "Пока ничего не скачано. Откройте «Рекомендуемые» или «Поиск» и "
            "нажмите «+» у подходящего скилла."
        ),
        "store.group.standalone": "Самостоятельные скиллы ({n})",
        "store.group.plugin_members": "В составе плагинов ({n})",
        "store.group.pack_members": "В составе наборов ({n})",
        "store.path": "Папка: {path}",
        "store.update_tip": "Обновить скилл «{name}» с GitHub",
        "store.updating": "Обновляем «{name}» с GitHub…",
        "store.update_done": "Скилл «{name}» обновлён до свежей версии с GitHub.",
        "store.update_fresh": "Скилл «{name}» уже свежий — менять нечего.",
        "store.update_fail": "Не удалось обновить «{name}»: {msg}",
        "store.updated_chat": "Скилл «{name}» обновлён с GitHub.",
        "store.remove_tip": "Удалить скилл «{name}»",
        "store.remove_title": "Удаление скилла",
        "store.remove_ask": (
            "Удалить скилл «{name}»? Папка скилла со всеми файлами будет удалена."
        ),
        "store.remove_done": "Скилл «{name}» удалён.",
        "store.remove_fail": "Не удалось удалить «{name}»: файлы заняты или нет прав.",
        "store.removed_chat": "«{name}» удалён из папки скиллов.",
        "store.installed_chat": (
            "«{name}» из магазина установлен — он уже в папке скиллов и "
            "доступен модели со следующего запроса."
        ),
        "store.enabled_chat": (
            "Скиллы были выключены — включил их, чтобы модель видела новые навыки."
        ),
        "skills.load_fail": "Не удалось прочитать скиллы: {msg}",
        "skills.open_fail": "Не удалось открыть папку: {msg}",
        "btn.cancel": "Отмена",
        "btn.save": "Сохранить",
        "llm.name": "Имя ассистента",
        "llm.provider": "Провайдер по умолчанию",
        "llm.model": "Модель по умолчанию",
        "llm.model_tip": (
            "Выберите модель из списка (бесплатные сверху) или впишите своё "
            "название — оно сохранится как есть. У бесплатных моделей есть "
            "лимиты запросов и суточные квоты — на долгих задачах они кончаются "
            "быстрее, чем кажется."
        ),
        "llm.free": "бесплатно",
        "llm.paid": "платно",
        "llm.search_ph": "Поиск модели…",
        "llm.filter_all": "Все",
        "llm.filter_free": "Бесплатные",
        "llm.filter_paid": "Платные",
        "llm.model_count": "{n} шт.",
        "llm.temp": "Температура",
        "llm.max_tokens": "Max tokens",
        "llm.keys": "API-ключи (хранятся в OS keyring)",
        "llm.key_for": "Ключ для {name}",
        "llm.local_group": "llama.cpp (локально, GGUF)",
        "llm.local_path": "Файл модели",
        "llm.local_browse": "Выбрать…",
        "llm.local_host": "Адрес сервера",
        "llm.local_port": "Порт",
        "llm.local_ctx": "Контекст (токенов)",
        "llm.local_gpu": "Слоёв на GPU",
        "llm.local_gpu_tip": (
            "0 — только CPU; -1 — все слои на GPU. Для CUDA/ROCm нужна сборка "
            "llama-cpp-python с поддержкой GPU."
        ),
        "llm.local_threads": "Потоков CPU (0 — авто)",
        "llm.local_autostart": "Запускать локальный сервер автоматически",
        "llm.local_advanced": "Параметры сервера",
        "llm.local_tip": (
            "Нужен пакет llama-cpp-python[server]. Модель .gguf работает без "
            "API-ключа и интернета; выберите её в списке моделей или укажите "
            "файл здесь."
        ),
        "llm.local_pkg": "Пакет",
        "llm.local_pkg_ok": "llama-cpp-python[server] установлен",
        "llm.local_pkg_broken": (
            "Установка llama-cpp-python[server] повреждена — нажмите "
            "«Переустановить»."
        ),
        "llm.local_reinstall": "Переустановить",
        "llm.local_pkg_missing": (
            "llama-cpp-python[server] не установлен — локальная модель "
            "не запустится."
        ),
        "llm.local_pkg_manual": (
            "llama-cpp-python[server] не установлен. Во встроенной сборке "
            "установите его в окружение вручную."
        ),
        "llm.local_install": "Установить",
        "llm.local_install_cancel": "Отменить",
        "llm.local_install_starting": "Готовлю установку…",
        "llm.local_install_resolve": "Получаю список файлов…",
        "llm.local_install_collect": "Скачиваю пакет…",
        "llm.local_install_download": "Скачиваю пакеты…",
        "llm.local_install_progress": "Скачиваю: {percent}% · {done} / {total}",
        "llm.local_install_downloaded": "Скачиваю: {done}",
        "llm.local_install_build": "Собираю пакет…",
        "llm.local_install_installing": "Устанавливаю…",
        "llm.local_install_finishing": "Завершаю установку…",
        "llm.local_install_done": "Готово — пакет установлен.",
        "llm.local_install_failed": "Не удалось установить: {msg}",
        "llm.local_install_cancelled": "Установка отменена.",
        "llm.local_install_cancelling": "Отменяю установку…",
        "llm.local_install_retry": "Повторить",
        "llm.local_install_wait": "Дождитесь окончания установки пакета.",
        "llm.local_models_hint": (
            "Скачать другие GGUF-модели можно в магазине: «Настройки → "
            "Магазин → Модели» — там поиск, рекомендации под железо и установка."
        ),
        "lang.group": "Язык",
        "lang.reply": "Язык ответов",
        "lang.ui": "Язык интерфейса",
        "lang.reply_tip": "Авто — отвечать на языке собеседника.",
        "lang.ui_tip": "Применяется после перезапуска приложения.",
        "lang.opt.auto": "Авто (язык собеседника)",
        "lang.opt.ru": "Русский",
        "lang.opt.en": "English",
        "voice.wake_enable": "Включить активацию по слову",
        "voice.wake": "Wake word",
        "voice.engine": "Движок",
        "voice.words": "Слова (через запятую)",
        "voice.words_tip": (
            "Можно кириллицей или латиницей: nemusya станет «немуся». "
            "Имена, которых нет в словаре Vosk, разбиваются на похожие слова "
            "(«немуся» → «не муся»), а совсем незнакомые слушаются в "
            "open-vocabulary режиме."
        ),
        "voice.rt_group": "Режим реального времени",
        "voice.rt_group_tip": (
            "Непрерывный голосовой диалог: Gemini Live или OpenAI Realtime, "
            "локальный офлайн-режим как запасной."
        ),
        "voice.rt_enable": "Доступен (кнопка Realtime в окне)",
        "voice.rt_provider": "Провайдер (local — офлайн)",
        "voice.rt_gemini": "Модель Gemini Live",
        "voice.rt_openai": "Модель OpenAI Realtime",
        "voice.rt_voice": "Голос OpenAI",
        "voice.rt_audio": "Передавать и воспроизводить аудио",
        "voice.rt_aec": "Эхоподавление (AEC)",
        "voice.rt_aec_tip": (
            "Вычитает голос ассистента из микрофона — можно говорить через динамики."
        ),
        "voice.rt_wake": "Запускать по слову активации (Немуся)",
        "voice.rt_fallback": "Офлайн без интернета и ключа",
        "voice.barge_in": "Прерывать голосом (barge-in)",
        "voice.barge_in_tip": "Иначе микрофон молчит, пока говорит ассистент.",
        "voice.stt_group": "Распознавание речи",
        "voice.stt_engine": "Движок распознавания",
        "voice.stt_auto": "Авто (облако, если есть ключ; запасной — локальный)",
        "voice.stt_gemini": "Gemini (облако, быстро и точно)",
        "voice.stt_openai": "OpenAI (облако)",
        "voice.stt_local": "Локальный Whisper (без интернета)",
        "voice.voiceid_group": "Мой голос (Voice ID)",
        "voice.voiceid_group_tip": (
            "Запомнить ваш голос и пускать к командам только его: чужой голос "
            "(телевизор, видео, другой человек) не уйдёт в распознавание."
        ),
        "voice.voiceid_enable": "Реагировать только на мой голос",
        "voice.voiceid_status": "Профиль",
        "voice.voiceid_none": "Голос ещё не записан — нажмите «Записать голос».",
        "voice.voiceid_ok": "Голос записан: {n} фраз, порог {thr:.2f}.",
        "voice.voiceid_ok_thr": "Голос записан (порог {thr:.2f}).",
        "voice.voiceid_no_model": "Нет модели Voice ID (data/models/voiceid).",
        "voice.voiceid_record": "🎤 Записать голос",
        "voice.voiceid_cancel": "⏹ Остановить запись",
        "voice.voiceid_retry": "↻ Повторить фразу",
        "voice.voiceid_remove": "Удалить профиль",
        "voice.voiceid_phrase": "Фраза {n}/{total}: «{text}» — говорите громко и чётко…",
        "voice.voiceid_done": "Готово: голос записан, профиль сохранён.",
        "voice.voiceid_silence": "Тишина в записи — проверьте микрофон.",
        "voice.voiceid_cancelled": "Запись отменена.",
        "voice.voiceid_removed": "Профиль голоса удалён.",
        "voice.voiceid_badge_ok": "Настроен",
        "voice.voiceid_badge_none": "Не настроен",
        "voice.voiceid_badge_no_model": "Нет модели",
        "voice.voiceid_step_idle": "Профиль голоса",
        "voice.voiceid_step": "Фраза {n} из {total}",
        "voice.voiceid_step_processing": "Обработка",
        "voice.voiceid_step_stopped": "Запись остановлена",
        "voice.voiceid_idle_phrase": (
            "Нажмите «Записать голос» и повторите 8 коротких фраз — так Немуся запомнит ваш тембр."
        ),
        "voice.voiceid_idle_hint": (
            "8 фраз · около 35 секунд · говорите спокойно, близко к микрофону"
        ),
        "voice.voiceid_enrolled_phrase": "Голос сохранён ✓",
        "voice.voiceid_enrolled_hint": (
            "{n} фраз · среднее сходство {sim:.2f} · порог {thr:.2f}. "
            "Запишите заново, если сменился микрофон."
        ),
        "voice.voiceid_no_model_phrase": "Модель Voice ID не найдена",
        "voice.voiceid_no_model_hint": (
            "Положите файл модели в data/models/voiceid — после этого можно записать голос."
        ),
        "voice.voiceid_preparing": "Приготовьтесь…",
        "voice.voiceid_mic_check": "Сейчас начнётся запись. Проверьте, что микрофон включён.",
        "voice.voiceid_get_ready": "Приготовьтесь… Сейчас появится подсказка «Говорите!»",
        "voice.voiceid_say_now": "🎙 Говорите!",
        "voice.voiceid_phrase_saved": "✓ Записано",
        "voice.voiceid_processing_phrase": "Создаю отпечаток голоса…",
        "voice.voiceid_processing_hint": "Это займёт пару секунд — не закрывайте окно.",
        "voice.voiceid_try_again": "Нажмите «Записать голос», чтобы попробовать снова.",
        "voice.voiceid_all_words": "Все слова распознаны ✓ — записываю…",
        "tab.game": "Игровой режим",
        "game.intro": (
            "Игровой режим освобождает компьютер для игры: выключает прослушку "
            "микрофона, аватар и фоновые службы, понижает приоритет Немуси и "
            "повышает приоритет игры. Включить и выключить можно горячей "
            "клавишей, из меню в трее или голосом."
        ),
        "game.toggle_hotkey": "Клавиши вкл/выкл игрового режима",
        "game.translate_hotkey": "Клавиши перевода выделенного",
        "game.hotkey_hint": (
            "Например: ctrl+alt+g. Новые клавиши заработают после перезапуска Немуси."
        ),
        "game.status": "Сейчас",
        "game.state_on": "включён",
        "game.state_off": "выключен",
        "game.lang_ru": "Русский",
        "game.lang_en": "Английский",
        "game.translate_to": "Язык перевода",
        "game.translate_auto": "Авто (русский ↔ английский)",
        "game.boost": "Повышать приоритет игры и понижать приоритет Немуси",
        "game.stop_avatar": "Останавливать аватар в игровом режиме",
        "game.live_translate": "Сразу переводить выделенный мышкой текст",
        "game.ai_refine": (
            "Уточнять перевод моделью Немуси (точнее, на пару секунд позже)"
        ),
        "tray.game_mode": "Игровой режим",
        "tray.game_mode_on": "Игровой режим включён",
        "tray.game_mode_off": "Игровой режим выключен",
        "tray.game_mode_on_msg": (
            "Микрофон, аватар и фоновые службы на паузе. Переводчик — {hotkey}."
        ),
        "tray.game_mode_off_msg": "Всё снова работает как обычно.",
        # озвучка (TTS)
        "tts.engine": "Движок синтеза",
        "tts.engine_edge_tts": "Edge TTS (облачный, бесплатный)",
        "tts.engine_silero": "Silero TTS (локальный, офлайн)",
        "tts.engine_openai": "OpenAI TTS (нужен API-ключ)",
        "tts.engine_system": "Системный (Windows, офлайн)",
        "tts.lang": "Язык (локаль)",
        "tts.all_langs": "Все языки",
        "tts.voice": "Голос",
        "tts.rate": "Скорость речи",
        "tts.volume": "Громкость",
        "tts.hint": (
            "Edge TTS — сотни голосов на десятках языков (нужен интернет). "
            "Silero TTS — тёплые русские голоса с живой интонацией, офлайн; "
            "модель (~148 МБ) скачивается при первом прослушивании. "
            "OpenAI TTS — естественная речь, требует API-ключ openai. "
            "Системный — офлайн-синтез Windows, работает без интернета."
        ),
        "tts.silero_download": (
            "Первый запуск Silero: скачиваю модель (~148 МБ), это займёт минуту…"
        ),
        "tts.load": "Обновить список голосов",
        "tts.preview": "Прослушать",
        "tts.preview_text": "Привет, я Немуся!",
        "tts.loading": "Загружаю список голосов…",
        "tts.loaded": "Загружено голосов: {n}.",
        "tts.load_failed": (
            "Не удалось загрузить список голосов (нет интернета или доступа?) — "
            "показан базовый набор."
        ),
        "tts.preview_failed": "Прослушивание не удалось: {msg}",
        # MCP
        "mcp.enable": "Включить MCP-серверы",
        "mcp.refresh": "Обновлять инструменты каждые",
        "mcp.unit_s": "{n} с",
        "mcp.unit_min": "{n} мин",
        "mcp.unit_h": "{n} ч",
        "mcp.unit_day": "{n} д",
        "mcp.refresh_tip_period": (
            "Как часто фоново перечитывать инструменты работающих серверов."
        ),
        "mcp.hint": (
            "Внешние серверы (Node.js/Python) добавляют Немусе сторонние "
            "инструменты. Команда вида «npx … install … --client claude» ставит "
            "сервер в Claude Desktop: импортируйте его JSON кнопкой «Импорт…» "
            "или нажмите «Вставить команду…» — она сама соберёт карточку. "
            "Изменения применяются после «Сохранить»."
        ),
        "mcp.help": (
            "MCP (Model Context Protocol) — внешние серверы с дополнительными "
            "инструментами для Немуси: работа с файлами, интернетом, базами данных "
            "и т. д.\n\n"
            "Команды из документации часто выглядят так: npx -y @smithery/cli "
            "install @автор/сервер --client claude. Флаг --client claude означает "
            "запись в конфиг Claude Desktop, а не запуск сервера для Немуси.\n\n"
            "Два пути:\n"
            "1. Выполните команду (нужен Node.js), затем «Импорт…» и выберите "
            "claude_desktop_config.json — на Windows это "
            "%APPDATA%\\Claude\\claude_desktop_config.json.\n"
            "2. Заполните карточку вручную: команда npx, аргументы — команда "
            "запуска из README сервера (часто просто -y и имя пакета). Затем "
            "«Проверить» и «Сохранить».\n\n"
            "Готовые серверы: https://github.com/modelcontextprotocol/servers"
        ),
        "mcp.presets": "Примеры:",
        "mcp.presets_tip": (
            "Готовые серверы от Model Context Protocol: "
            "github.com/modelcontextprotocol/servers"
        ),
        "mcp.preset_add": "Добавить",
        "mcp.preset_add_tip": "Добавить выбранный пример в список серверов",
        "mcp.import": "Импорт…",
        "mcp.import_tip": (
            "Импортировать серверы из claude_desktop_config.json (формат Claude "
            "Desktop), обычно %APPDATA%\\Claude\\claude_desktop_config.json"
        ),
        "mcp.import_done": "Импортировано серверов: {n}.",
        "mcp.import_none": "В файле нет серверов (секция mcpServers пуста).",
        "mcp.import_fail": "Не удалось прочитать файл: {msg}",
        "mcp.tools_count": "{n} инстр.",
        "mcp.preset.filesystem": "Файлы и папки",
        "mcp.preset.everything": "Тестовый набор",
        "mcp.preset.memory": "Память ассистента",
        "mcp.preset.fetch": "Чтение веб-страниц",
        "mcp.preset.git": "Работа с git",
        "mcp.preset.github": "GitHub (нужен токен)",
        "mcp.preset.time": "Дата и время",
        "mcp.empty": (
            "Серверов пока нет. Выберите готовый пример сверху или добавьте "
            "пустую карточку и заполните её вручную."
        ),
        "mcp.name": "Название",
        "mcp.nameless": "Без названия",
        "mcp.name_hint": "Например: Файлы и папки",
        "mcp.cmd": "Команда",
        "mcp.cmd_ph": "npx / uvx / node / python",
        "mcp.cmd_empty": "команда не задана",
        "mcp.cmd_tip": "Чем запускать: npx (Node.js), uvx (Python), node, python…",
        "mcp.args": "Аргументы",
        "mcp.args_ph": "-y @modelcontextprotocol/server-filesystem <путь>",
        "mcp.cwd": "Рабочая папка",
        "mcp.env": "Переменные окружения",
        "mcp.env_hint": "Каждая переменная с новой строки: KEY=значение",
        "mcp.server_enable": "Сервер включён",
        "mcp.server_enable_tip": (
            "Выключенный сервер остаётся в списке, но не запускается."
        ),
        "mcp.add": "Добавить сервер",
        "mcp.add_tip": "Добавить пустую карточку и заполнить поля вручную",
        "mcp.paste": "Вставить команду…",
        "mcp.paste_tip": (
            "Вставьте команду запуска или установки — включая Smithery с "
            "«--client claude»: Немуся сама соберёт карточку сервера."
        ),
        "mcp.paste_title": "Команда MCP-сервера",
        "mcp.paste_prompt": (
            "Вставьте команду из документации:\n"
            "npx -y @smithery/cli install @автор/сервер --client claude"
        ),
        "mcp.paste_done": (
            "Сервер «{name}» добавлен. Проверьте его кнопкой «Проверить» и "
            "сохраните настройки."
        ),
        "mcp.paste_fail": "Не удалось разобрать команду: {msg}",
        "mcp.delete": "Удалить",
        "mcp.delete_tip": "Удалить этот сервер из списка",
        "mcp.expand_tip": "Показать или скрыть настройки сервера",
        "mcp.probe": "Проверить",
        "mcp.probe_tip": (
            "Запустить сервер, прочитать его инструменты и отключиться. "
            "Ничего не сохраняет."
        ),
        "mcp.refresh_tools": "Обновить",
        "mcp.refresh_tip": (
            "Перечитать инструменты уже работающих серверов (после правок "
            "сначала нажмите «Сохранить»)."
        ),
        "mcp.need_cmd": "Укажите команду запуска сервера.",
        "mcp.probe_running": "Проверяю подключение к серверу…",
        "mcp.probe_ok": "Ок. Инструменты: {tools}",
        "mcp.probe_fail": "Ошибка подключения: {msg}",
        "mcp.tools_tip": "Инструменты: {tools}",
        "mcp.fail_tip": "Ошибка: {msg}",
        "mcp.need_pkg": (
            "Пакет «mcp» не установлен — интеграция отключена (pip install mcp)."
        ),
        "mcp.status_no_core": "MCP-менеджер не инициализирован.",
        "mcp.status_on": "Активных MCP-инструментов: {n}.",
        "mcp.status_off": "MCP выключен или серверы не заданы.",
        "mcp.no_tools": "(серверы отвечают, инструментов нет)",
        "mcp.refresh_running": "Перечитываю инструменты серверов…",
        "mcp.refresh_done": "Обновлено. Инструменты: {tools}",
        "spotify.enable": "Включить управление Spotify",
        "spotify.info": (
            "Создайте приложение на developer.spotify.com/dashboard. В разделе "
            "Redirect URIs добавьте ровно адрес из поля ниже (кнопка «Копировать»), "
            "нажмите Add, затем Save. ВАЖНО: Spotify запрещает «localhost» — нужен "
            "именно 127.0.0.1, без завершающего слеша. Потом вставьте Client ID и "
            "Client Secret и нажмите «Войти в Spotify». Для управления "
            "воспроизведением нужен Spotify Premium."
        ),
        "spotify.device_hint": "напр. «Мой компьютер»",
        "spotify.copy": "Копировать",
        "spotify.signin": "Войти в Spotify (откроется браузер)",
        "spotify.device": "Устройство по умолчанию",
        "spotify.check_uri": "Проверьте Redirect URI: ",
        "spotify.need_ids": "Сначала введите Client ID и Client Secret.",
        "spotify.opening": (
            "Открываю браузер… Войдите в Spotify и подтвердите доступ."
        ),
        "spotify.copied": (
            "Скопировано: {text} — вставьте это в Redirect URIs на Spotify "
            "Dashboard, нажмите Add и Save."
        ),
        "spotify.ok": "Готово! Вход выполнен, токен сохранён. Нажмите «Сохранить».",
        "spotify.fail": "Не удалось: {msg}",
        "tools.perm_mode": "Режим разрешений",
        "tools.auto_allow": "Авто-разрешать",
        "tools.workspace": "Рабочая папка",
        "tools.workspace_hint": "Папка для собственных скриптов и файлов ассистента.",
        "tools.cleanup_group": "Старые файлы",
        "tools.cleanup_days": "Хранить",
        "tools.cleanup_days_suffix": " дн.",
        "tools.cleanup_button": "Очистить старые файлы",
        "tools.cleanup_hint": (
            "Удаляет из рабочей папки старые скриншоты, картинки, вложения "
            "Telegram и временные остатки Немуси. Свежие файлы, базы и модели "
            "не трогает."
        ),
        "tools.cleanup_title": "Очистка старых файлов",
        "tools.cleanup_nothing": "Файлов старше {days} дн. не найдено.",
        "tools.cleanup_confirm": (
            "Удалить файлы старше {days} дн. ({count} шт.)?\n"
            "Освободится около {size}."
        ),
        "tools.cleanup_done": "Удалено файлов: {count}, освобождено {size}.",
        "tools.cleanup_failed": (
            "Не удалось удалить файлов: {count} — возможно, они заняты "
            "другой программой."
        ),
        "tools.limits_group": "Лимиты агента",
        "tools.max_steps": "Макс. шагов за запрос",
        "tools.time_budget": "Время на запрос",
        "tools.limits_hint": (
            "Сколько шагов (вызовов инструментов) и сколько времени максимум "
            "тратится на одно сообщение. Больше — длинные задачи (установка "
            "движков, рендер видео) доводятся до конца."
        ),
        "about.text": (
            "<b>Немуся (Nemesis)</b> — голосовой ИИ-ассистент для Windows.<br>"
            "Версия {version} · Python 3.13 · GUI PySide6<br><br>"
            "<b>Возможности</b><br>"
            "• Диалог с LLM через LiteLLM: Gemini, OpenAI, Anthropic, OpenRouter, Groq, Cerebras, Ollama<br>"
            "• Инструменты: файлы, оболочка, Python, веб-поиск, запуск приложений,<br>"
            "  скриншоты и управление экраном (cv2 + Windows OCR), Spotify,<br>"
            "  память на SQLite, плагины и саморасширение<br>"
            "• Голос: wake word «Немуся» (Vosk), распознавание faster-whisper,<br>"
            "  синтез речи edge-tts, подавление шума (RNNoise/Krisp)<br>"
            "• Режим реального времени: Gemini Live, OpenAI Realtime<br>"
            "  или локальный офлайн-конвейер STT → LLM → TTS<br><br>"
            "Лицензия: GNU GPLv3+<br>"
            "Автор: <a href=\"https://github.com/Narek-D8v\">Narek Haroyan (Narek-D8v)</a><br>"
            "Исходный код: <a href=\"https://github.com/Narek-D8v/open-nemesis\">"
            "github.com/Narek-D8v/open-nemesis</a>"
        ),
        # обновления и диагностика
        "llm.auto_free": "Пробовать новые бесплатные модели при лимитах",
        "llm.auto_free_tip": (
            "Когда выбранная модель упёрлась в лимит, Немуся перейдёт на "
            "новейшие бесплатные модели того же или соседнего провайдера "
            "(только с поддержкой инструментов) и напишет в чат, на какую. "
            "Платные модели не берутся никогда."
        ),
        "about.check_updates": "Проверить обновления",
        "about.install_update": "Обновить с GitHub",
        "about.install_update_tip": "Скачать и установить свежую версию с GitHub",
        "about.checking": "Проверяю GitHub…",
        "about.update_found": "Вышла версия {version}",
        "about.update_open": "Открыть страницу релиза",
        "about.update_later": "Позже",
        "about.update_install_now": "Обновить сейчас",
        "about.installing": "Скачиваю обновление…",
        "about.installing_percent": "Скачиваю обновление… {percent}%",
        "about.update_apply_failed": "Не удалось установить обновление: {msg}",
        "about.update_ready": "Обновление установлено",
        "about.update_restart_ask": "Обновление установлено. Перезапустить Немусю сейчас?",
        "about.restart_now": "Перезапустить",
        "about.up_to_date": "Обновлений нет",
        "about.update_failed": "Не удалось проверить обновления",
        "about.diagnostics": "Диагностика",
        "about.diag_title": "Диагностика Немуси",
        "about.diag_running": "Собираю диагноз…",
        "about.diag_copy": "Скопировать отчёт",
        "about.diag_copied": "Отчёт скопирован в буфер обмена",
        "about.diag_open_data": "Открыть папку данных",
        "about.diag_close": "Закрыть",
        # подтверждение
        "confirm.window": "Немуся — запрос разрешения",
        "confirm.title": "Требуется подтверждение",
        "confirm.tool": "Инструмент: <b>{name}</b>",
        "confirm.risk": "●  Уровень риска: {risk}",
        "confirm.params": "ПАРАМЕТРЫ",
        "confirm.allow": "Разрешить",
        "confirm.deny": "Отклонить",
        "confirm.always": "Разрешить всегда",
        "confirm.allowed": "✓ Разрешено",
        "confirm.allowed_always": "✓ Разрешено · запомним на 2 часа",
        "confirm.denied": "✗ Отклонено",
        "tool.show_all": "показать всё ({n} симв.)",
        "tool.result_short": "РЕЗУЛЬТАТ",
        "risk.safe": "Безопасно",
        "risk.medium": "Внимание",
        "risk.dangerous": "Опасно",
    },
    "en": {
        "sidebar.sub": "VOICE ASSISTANT",
        "btn.listen": "🎤 Listen",
        "btn.listen_stop": "⏹️ Stop",
        "btn.realtime": "⚡ Realtime",
        "btn.realtime_stop": "⏹️ Stop",
        "btn.clear": "🗑️ Clear",
        "btn.settings": "⚙️ Settings",
        "btn.restart": "🔄 Restart",
        "btn.theme": "🎨 Theme",
        "btn.theme_tip": "Pick a theme (Ctrl+Shift+T — next)",
        "btn.send_tip": "Send message",
        "attach.count": "📎 Images: {n} · click to remove",
        "attach.tip": "Click to clear attached images",
        "status.title": "STATUS",
        "status.tokens": "tokens {prompt} + {completion}",
        "status.speed": "TTFT {ttft} ms · {duration} s",
        "status.no_data": "no runs yet",
        "status.plan": "plan {done}/{total}",
        "status.no_plan": "plan · —",
        "status.files": "changed: {list}",
        "status.no_files": "no files changed",
        "status.meta": "MCP {mcp} · v{version}",
        "theme.busy": "Theme can change after the current task finishes.",
        "theme.applied": "Theme: {name}",
        "theme.window": "Theme picker",
        "theme.picker_title": "Appearance theme",
        "theme.picker_hint": "Click a card to apply the theme.",
        "theme.wallpaper_none": "Wallpaper: none",
        "theme.wallpaper_on": "Wallpaper: set",
        "theme.wallpaper_choose": "Wallpaper…",
        "theme.wallpaper_clear": "Remove",
        "theme.wallpaper_title": "Choose a wallpaper for this theme",
        "theme.wallpaper_filter": "Images (*.png *.jpg *.jpeg *.webp *.bmp)",
        "theme.wallpaper_applied": "Theme wallpaper updated.",
        "theme.wallpaper_removed": "Theme wallpaper removed.",
        "theme.opacity": "Background transparency",
        "theme.opacity_value": "Background transparency: {value}%",
        "details.full": "Tool cards expanded.",
        "details.compact": "Tool cards collapsed to one line.",
        "undo.empty": "Nothing to undo — the session has no turns.",
        "undo.done": "Turn undone ({n} messages removed). Ctrl+Alt+Shift+Z to redo.",
        "redo.empty": "No undone turn to redo.",
        "redo.running": "Replaying the undone prompt…",
        "fork.suffix": "fork",
        "fork.done": "Session forked ({n} messages).",
        "timeline.window": "Session timeline",
        "timeline.title": "HISTORY",
        "timeline.hint": "Double-click a message to rewind the session to it.",
        "timeline.empty": "No messages yet.",
        "timeline.rewind": "Rewind here",
        "timeline.close": "Close",
        "timeline.confirm": "Delete the selected message and everything after it?",
        "timeline.done": "Session rewound ({n} messages removed).",
        "palette.window": "Command palette",
        "palette.title": "Commands",
        "palette.placeholder": "What should I do? Type a command…",
        "palette.hint": "↑ ↓ — select · Enter — run · Esc — close",
        "palette.new": "New session",
        "palette.sessions": "Session list",
        "palette.rename": "Rename session",
        "palette.undo": "Undo last turn",
        "palette.redo": "Redo undone turn",
        "palette.fork": "Fork session",
        "palette.timeline": "Session timeline",
        "palette.details": "Tool cards: compact/full",
        "palette.settings": "Settings",
        "palette.store": "Skill store",
        "palette.clear": "Clear session",
        "palette.restart": "Restart application",
        "palette.commands": "Command editor (scenarios)",
        "palette.theme": "Theme: {name}",
        "restart.confirm": "Restart Nemusya? The window will close and open again.",
        "restart.failed": "Could not restart: {msg}",
        "chat.header": "Chat",
        "chat.placeholder": "Type a message or command…",
        "chat.welcome": (
            "Немуся is ready to go! 🚀\n"
            "Type a message or press **Listen** for voice input."
        ),
        "chat.cleared": "Chat cleared.",
        "chat.no_core": "Assistant core is not connected.",
        # brainstorm: clickable A/B/C/D options
        "bm.title": "BRAINSTORM · PICK OPTIONS",
        "bm.hint": "click an option to pick it; you can also answer in text: \"1A, 2B\"",
        "bm.recommended": "recommended",
        "bm.custom": "Custom",
        "bm.custom_empty": "Custom: click to type",
        "bm.custom_title": "Custom option",
        "bm.custom_hint": "Type your own option for this question:",
        "bm.send": "Send selection",
        "bm.send_default": "Send recommended",
        "bm.sent": "Selection sent",
        "bm.frozen": "Selection not sent — the dialog moved on",
        # skill help: "/name" command without a task
        "help.title": "HELP · {name}",
        "help.files": "helper files: {n}",
        "help.hint": "Type «{cmd} <task>» and I will work on it with this skill.",
        "help.unknown": "There is no {cmd} skill.",
        "help.available": "Available commands: {list}",
        # chats (sessions)
        "sessions.button": "🗂 {title}",
        "sessions.window": "Chats",
        "sessions.count": "{n} messages · {date}",
        "sessions.hint": "Open the chat list",
        "sessions.disabled": "History is off",
        "sessions.new": "＋ New chat",
        "sessions.new_short": "＋ New",
        "sessions.rename": "Rename chat",
        "sessions.rename_one": "✏️ Rename…",
        "sessions.rename_prompt": "Chat name:",
        "sessions.renamed": "Chat renamed: {title}",
        "sessions.delete": "Delete chat",
        "sessions.delete_one": "🗑 Delete…",
        "sessions.confirm_delete": (
            "Delete chat \"{title}\"? All of its messages will be lost."
        ),
        "sessions.deleted": "Chat deleted.",
        "sessions.showing": "Chat: {title}",
        "sessions.busy": "Wait for the reply before switching chats.",
        "model.prefix": "model: {model}",
        "remind.fired": "⏰ Reminder: {text}",
        "model.demo": "demo mode",
        "download.starting": "⬇️ Downloading {name}",
        "download.progress": "⬇️ {name}: {percent}% ({done} / {total})",
        "download.file_progress": "{name}: {percent}% ({done} / {total})",
        "download.progress_unknown": "⬇️ {name}: {done}",
        "download.done": "✅ Model downloaded: {name}",
        "download.failed": "⚠️ Model download: {msg}",
        "download.cancelled": "⏹ Model download cancelled",
        "download.file_failed": "{name}: error — {msg}",
        "download.file_cancelled": "{name}: cancelled",
        "state.idle": "Ready",
        "state.listening": "Listening…",
        "state.thinking": "Thinking…",
        "state.speaking": "Speaking…",
        "state.error": "Error",
        "role.you": "YOU",
        "role.you_letter": "Y",
        "role.system": "SYSTEM",
        "role.error": "ERROR",
        "role.tool": "TOOL",
        "role.thought": "Thoughts · just thinking, not an answer",
        # OS in settings (hint for the agent)
        "llm.os_group": "System (OS)",
        "os.family": "OS",
        "os.opt.auto": "Detect automatically",
        "os.opt.windows": "Windows",
        "os.opt.linux": "Linux",
        "os.opt.macos": "macOS",
        "os.details": "Distro / version",
        "os.tip": (
            "Hint for the agent: which system you run. For Linux name the distro "
            "(Ubuntu 24.04, Fedora 40…), for Windows the version (Windows 11 Pro). "
            "Empty = detect automatically."
        ),
        "tool.result": "Result **{name}**: {status}",
        "tool.ok": "✅ ok",
        "tool.fail": "❌ error",
        "tray.tooltip": "Немуся — assistant",
        "tray.show": "Show",
        "tray.quit": "Quit",
        "app.local_mode": "Offline local dialog mode.",
        "app.local_failed": "Failed to start the local dialog mode.",
        "app.local_no_net": "Cloud unreachable — local dialog mode.",
        "app.realtime_off_local": (
            "Realtime unavailable (no internet or API key), local mode disabled."
        ),
        "app.voice_error": "Voice module unavailable: {exc}",
        "app.listen_failed": (
            "Failed to start voice input (no wake word model / microphone)."
        ),
        "app.realtime_state": "Realtime: {msg}",
        "app.realtime_start_failed": (
            "Failed to restart the voice mode: {msg}. Text mode works as usual."
        ),
        "app.settings_failed": (
            "Could not fully apply the settings: {msg}. The rest were saved."
        ),
        "app.lang_restart": "UI language changed — restart the app.",
        "set.title": "Settings",
        "set.sub": "PROVIDER · VOICE · TOOLS",
        "set.window": "Немуся — settings",
        "tab.llm": "LLM",
        "tab.voice": "Voice",
        "tab.character": "Character",
        "tab.avatar": "Avatar",
        "avatar.intro": (
            "Character window above other windows. Level 1 — ready-made sprites, "
            "level 2 — built-in 2D skeleton (breathing, blinking, lips), "
            "level 3 — 3D character in a separate process."
        ),
        "avatar.enabled": "Show character",
        "avatar.mode": "Level",
        "avatar.mode.sprites": "2D sprites (PNG/WebP/APNG)",
        "avatar.mode.skeleton": "2D skeleton (no SDK)",
        "avatar.mode.model3d": "3D (VRM/glTF, separate process)",
        "avatar.size": "Window size, px",
        "avatar.opacity": "Opacity",
        "avatar.model": "Model file (VRM/GLB/GLTF)",
        "avatar.model_hint": "Default — Nemusya model (data/avatar/models/Nemesis.vrm).",
        "avatar.sprites": "Sprites folder",
        "avatar.sprites_hint": (
            "Files idle, listening, thinking, speaking, alert, locked with "
            ".png, .webp or .apng extension. Empty — built-in character."
        ),
        "tab.tts": "Voice (TTS)",
        "character.intro": (
            "Traits set her tendencies; baseline feelings are where she returns. "
            "Mood and warmth change with conversation and time; see them below "
            "and with /emotions in Telegram."
        ),
        "character.enabled": "Character and feelings enabled",
        "character.mode": "Mode",
        "character.mode.basic": "Basic",
        "character.mode.advanced": "Advanced",
        "character.advanced_intro": (
            "Advanced mode: describe her character in free form. "
            "This adds to the trait sliders."
        ),
        "character.advanced_placeholder": (
            "For example: speak softly without baby talk; enjoy dry jokes; "
            "never call me 'user'..."
        ),
        "character.advanced_hint": (
            "The text goes into the system prompt when advanced mode is on. "
            "The trait sliders and feelings keep working."
        ),
        "character.rhythm": (
            "No schedule: loneliness grows on its own, and silence after her "
            "message slowly turns into resentment."
        ),
        "character.traits": "Character traits",
        "character.feelings": "Baseline feelings",
        "character.proactive": "Her own initiative",
        "character.playfulness": "Playfulness",
        "character.sensitivity": "Touchiness",
        "character.attachment": "Attachment",
        "character.independence": "Independence",
        "character.curiosity": "Curiosity",
        "character.mood": "Mood",
        "character.energy": "Energy",
        "character.trust": "Trust",
        "character.hurt": "Hurt",
        "character.proactive_enabled": "May message first when she misses you",
        "character.quiet": "Quiet hours",
        "character.state": "Current state",
        "character.refresh": "Refresh",
        "character.reset": "Reset feelings",
        "character.reset_confirm": (
            "Return mood, energy, trust, hurt, warmth and attachment to "
            "their calm values?"
        ),
        "character.reset_done": "Feelings reset to calm values.",
        "character.hint": (
            "Higher attachment and lower independence make loneliness grow "
            "faster. Warmth changes through conversation on its own, while "
            "the attachment slider sets its baseline. Quiet hours prevent "
            "nighttime messages."
        ),
        "tab.mcp": "MCP",
        "tab.spotify": "Spotify",
        "tab.telegram": "Telegram",
        "tab.tools": "Tools",
        "tab.about": "About",
        "tab.skills": "Skills",
        "tab.modules": "Modules",
        "tab.guard": "NemoGuard",
        "guard.intro": (
            "NemoGuard screen lock. This keeps a curious glance away, it is not a "
            "Windows password: Ctrl+Alt+Del and Task Manager bypass it. "
            "NemoGuard starts on its own at Windows sign-in and shows the lock again "
            "if the screen was locked. For real protection set a Windows password "
            "and enable BitLocker."
        ),
        "guard.status_configured": "Password set",
        "guard.status_not_configured": "Password not set",
        "guard.status_locked": "Screen locked",
        "guard.status_unlocked": "Screen unlocked",
        "guard.status_daemon_on": "Watcher is running (PID {pid})",
        "guard.status_daemon_off": "Watcher is not running",
        "guard.status_error": "Status unavailable: {msg}",
        "guard.password_box": "NemoGuard password",
        "guard.new_password": "New password",
        "guard.repeat_password": "Repeat password",
        "guard.password_placeholder": "At least 4 characters",
        "guard.set_password": "Set password",
        "guard.err_short": "Password is too short: at least 4 characters are needed.",
        "guard.err_mismatch": "Passwords do not match.",
        "guard.err_set": "Could not save the password: {msg}",
        "guard.replace_confirm": (
            "A password is already set. Replace it? The Google Authenticator key "
            "stays the same, and the recovery code will be new."
        ),
        "guard.saved_ok": (
            "Password saved. Keep the recovery code and the Google Authenticator key — "
            "they are shown only once."
        ),
        "guard.confirm_totp": "Confirm code",
        "guard.confirm_step": (
            "Scan the QR code, enter the 6-digit Google Authenticator code into the "
            "“6-digit code” field and press “Confirm code”. The password is not saved "
            "until the code matches."
        ),
        "guard.confirm_step_keep": (
            "The Google Authenticator key stays the same: enter your current 6-digit "
            "code into the “6-digit code” field and press “Confirm code”."
        ),
        "guard.err_code": "Code did not match: {msg}",
        "guard.totp_confirmed": "Code is correct — Google Authenticator is connected, password saved.",
        "guard.recovery": "Recovery code (shown only once): {code}",
        "guard.totp": "Google Authenticator (required)",
        "guard.totp_hint": (
            "Scan the QR code: Google Authenticator → “+” → “Scan a QR code”. "
            "If the camera cannot read it, add the key manually: “+” → “Enter a setup key”. "
            "On the lock screen enter the password or the 6-digit code from the app (any one)."
        ),
        "guard.show_totp": "Show QR and key",
        "guard.totp_key": "Key for manual entry: {secret}",
        "guard.totp_now": "Current code: {code} (changes every 30 s)",
        "guard.totp_left": "refreshes in {seconds} s",
        "guard.qr_error": "Could not draw the QR code: {msg}",
        "guard.totp_missing": (
            "Google Authenticator is not set for this password. Set the password again."
        ),
        "guard.code_placeholder": "Code: 123-456",
        "guard.check_code": "Check code",
        "guard.code_ok": "Code is correct — the app is set up.",
        "guard.code_bad": "Code did not match. Check the phone time and the key.",
        "guard.lock_now": "Lock the screen now",
        "guard.lock_title": "NemoGuard",
        "guard.lock_confirm": (
            "Lock the screen now? To unlock you need the password or a Google "
            "Authenticator code (or the recovery code)."
        ),
        "guard.note": (
            "The recovery code is shown only once when you set the password and is not "
            "stored in settings (only its hash is kept) — it cannot be shown again; set "
            "a new password to get a new code. Forgot the password — unlock with a Google "
            "Authenticator code or the recovery code. If you lost everything, delete "
            "data/nemoguard/secret.bin in a terminal. Anyone with access to your Windows "
            "account can do the same."
        ),
        "guard.watch_box": "PC monitoring",
        "guard.watch_hint": (
            "The watcher tracks autostart and scheduled tasks, removable drives, "
            "Wi-Fi and DNS, camera, microphone and screen. USB autorun is disabled. "
            "The watcher updates the data; if it is not running, the list may be stale."
        ),
        "guard.watch_refresh": "Refresh log",
        "guard.watch_baseline": "Remember files",
        "guard.watch_trap_reset": "Restore decoys",
        "guard.watch_trap_confirm": (
            "Recreate the decoy files? The old files will be replaced with new ones."
        ),
        "guard.watch.trap_reset_ok": "Decoys restored: {count} files.",
        "guard.watch.baseline_ok": "File baseline updated: {count} files.",
        "guard.watch.selfdefense_on": "Self-defense: the watchdog is running",
        "guard.watch.selfdefense_off": "Self-defense: the watchdog is not running",
        "guard.watch.honeypot_ready": "Ransomware trap: ready ({count} files)",
        "guard.watch.honeypot_triggered": "Ransomware trap: triggered",
        "guard.watch.honeypot_none": "Ransomware trap: not created",
        "guard.watch.integrity": "Integrity baseline: {count} files",
        "guard.watch.integrity_none": "Integrity baseline: not set",
        "guard.watch.reason_changed": "changed",
        "guard.watch.reason_missing": "missing",
        "guard.watch.reason_extra": "extra file",
        "guard.watch.suspects_none": "not identified",
        "guard.watch.empty": "No security events yet.",
        "guard.watch.autostart": "Autostart: {count}",
        "guard.watch.tasks": "Scheduled tasks: {count}",
        "guard.watch.drives": "Removable drives: {drives}",
        "guard.watch.drives_none": "none",
        "guard.watch.network": "Wi-Fi: {ssid}; DNS: {dns}",
        "guard.watch.network_none": "Wi-Fi: none; DNS: none",
        "guard.watch.access": "In use now: {items}",
        "guard.watch.access_none": "Camera, microphone and screen are not in use.",
        "guard.watch.kind_camera": "camera",
        "guard.watch.kind_microphone": "microphone",
        "guard.watch.kind_screen": "screen",
        "guard.watch.ev.autostart_added": "New autostart entry: {name} ({source})",
        "guard.watch.ev.autostart_changed": "Autostart entry changed: {name} ({source})",
        "guard.watch.ev.autostart_removed": "Autostart entry removed: {name} ({source})",
        "guard.watch.ev.scheduled_task_added": "New scheduled task: {name}",
        "guard.watch.ev.scheduled_task_removed": "Scheduled task removed: {name}",
        "guard.watch.ev.usb_connected": "Removable drive connected: {drive} {label}",
        "guard.watch.ev.usb_disconnected": "Removable drive disconnected: {drive} {label}",
        "guard.watch.ev.usb_autorun_blocked": "USB autorun is disabled",
        "guard.watch.ev.wifi_connected": "Wi-Fi connected: {ssid} (was: {previous})",
        "guard.watch.ev.wifi_disconnected": "Wi-Fi disconnected (was: {previous})",
        "guard.watch.ev.dns_changed": "DNS changed: {servers} (was: {previous})",
        "guard.watch.ev.access_started": "{kind}: {app} — in use",
        "guard.watch.ev.access_stopped": "{kind}: {app} — no longer in use",
        "guard.watch.ev.monitor_error": "Monitoring error ({check}): {error}",
        "guard.watch.ev.file_changed": "File changed: {file}",
        "guard.watch.ev.file_missing": "File missing: {file}",
        "guard.watch.ev.file_added": "New file: {file}",
        "guard.watch.ev.file_restored": "File restored: {file}",
        "guard.watch.ev.integrity_baseline_created": (
            "Integrity baseline created: {count} files"
        ),
        "guard.watch.ev.integrity_baseline_updated": (
            "Integrity baseline updated: {count} files"
        ),
        "guard.watch.ev.honeypot_created": (
            "Ransomware trap created: {count} files"
        ),
        "guard.watch.ev.honeypot_reset": (
            "Trap decoys restored: {count} files"
        ),
        "guard.watch.ev.ransomware_detected": (
            "Trap triggered: {reason} — {file}. The screen is locked. "
            "Processes: {suspects}"
        ),
        "guard.watch.ev.selfdefense_task_installed": (
            "Self-defense: scheduled task created"
        ),
        "guard.watch.ev.selfdefense_failed": (
            "Self-defense: could not create the task ({error})"
        ),
        "guard.watch.ev.watchdog_started": "Watcher watchdog started",
        "guard.watch.ev.watchdog_error": "Watchdog error: {error}",
        "guard.watch.ev.unlock_request": "Unlock requested: {source}",
        "guard.watch.ev.remote_unlock": "Screen unlocked remotely: {source} {reason}",
        "guard.watch.ev.remote_unlock_failed": (
            "Remote unlock failed: {source}"
        ),
        "guard.watch.ev.unlock_request_ignored": (
            "Unlock request ignored: {reason}"
        ),
        "guard.watch.ev.unlock_denied": (
            "Unlock denied: {source} ({reason})"
        ),
        "guard.watch.ev.unlock_rejected": (
            "Unlock rejected: {source} ({reason})"
        ),
        "guard.watch.ev.unlock_rate_limited": (
            "Unlock: too often ({source})"
        ),
        "modules.enable": "Enable modules",
        "modules.enable_tip": (
            "Heavy optional subsystems in separate processes: a worker and its own agent."
        ),
        "modules.hint": (
            "A module exposes its tools to the agent, sends environment events, "
            "and runs in a separate process with its own memory."
        ),
        "modules.empty": "No modules found in the modules folder.",
        "modules.settings": "Configure…",
        "modules.settings_tip": "Module options declared in its module.yaml.",
        "modules.settings_title": "Module: {name}",
        "modules.settings_sub": (
            "Changes are saved with the main settings; the module restarts "
            "and applies them."
        ),
        "modules.enabled": "Module enabled",
        "modules.auto_start": "Auto-start",
        "modules.auto_default": "As in the manifest",
        "modules.auto_yes": "Start with the core",
        "modules.auto_no": "Manually only",
        "modules.auto_hint": "Auto-start launches the worker right after the core starts.",
        "modules.reset": "Reset settings",
        "modules.group_main": "General",
        "modules.no_settings": (
            "This module declares no settings — only enabling and auto-start."
        ),
        "modules.list_placeholder": "comma-separated values",
        "modules.browse": "Browse…",
        "modules.files_add": "Add schematics…",
        "modules.files_empty": (
            "No schematics yet. Click \u201cAdd schematics\u201d to pick files."
        ),
        "modules.files_remove": "Remove schematic",
        "modules.files_clear": "Clear list",
        "modules.files_count": "Files: {count}",
        # Telegram bot
        "tg.enable": "Enable the Telegram bot",
        "tg.enable_tip": "Message Nemusya in Telegram and get answers and files in the chat",
        "tg.hint": (
            "The bot runs commands on this computer, so it only listens to the "
            "listed IDs: a random person cannot reach the laptop. Find your ID "
            "via @userinfobot. Without a token and at least one ID the bot will "
            "not start."
        ),
        "tg.token": "Bot token",
        "tg.users": "User IDs",
        "tg.admin": "Admin user ID",
        "tg.admin_tip": (
            "Main ID: only this user can browse other users' chats with /chats. "
            "This field is available in the desktop GUI only, not in the WebApp."
        ),
        "tg.users_tip": (
            "Who may message the bot — comma separated. Others get “Access denied”."
        ),
        "tg.allow_groups": "Reply in groups",
        "tg.transcribe": "Transcribe voice messages",
        "tg.hints": "Show hints and examples",
        "tg.hints_tip": (
            "Task examples, a first-run hint and action buttons under attachments. "
            "/help always remains available."
        ),
        "tg.advanced_ui": "Live answer and rich messages",
        "tg.advanced_ui_tip": (
            "Native answer streaming with a Stop button, rich messages and "
            "ephemeral replies in groups. On any Bot API error the bot falls "
            "back to the usual progress message."
        ),
        "tg.max_file": "Maximum file",
        "tg.mb": "MB",
        "tg.check": "Check token",
        "tg.botfather": "Open @BotFather",
        "tg.checking": "Checking the token…",
        "tg.check_ok": "Token is valid: @{username}",
        "tg.check_fail": "Token rejected: {msg}",
        "tg.need_token": "Paste a token from @BotFather first.",
        "tg.status_running": "Bot @{username} is listening to Telegram.",
        "tg.status_error": "The bot did not start: {msg}",
        "tg.status_off": "The bot is off — enable it and save the settings.",
        "tg.autostart_group": "Headless daemon",
        "tg.autostart": "Start the Telegram bot at Windows sign-in",
        "tg.autostart_tip": (
            "A “Немуся Telegram” shortcut appears in Windows Startup. It starts "
            "the bot after sign-in even when the app is closed; the supervisor "
            "in the NemusTelegram task restarts the bot after a crash and takes "
            "it back when the GUI closes."
        ),
        "tg.daemon_start": "Start the “Немуся Telegram” daemon now",
        "tg.daemon_start_ok": (
            "Task started: while the GUI is open the app holds the bot, and "
            "the daemon takes over after the GUI closes."
        ),
        "tg.daemon_start_fail": "Could not start the daemon: {msg}",
        "tg.autostart_on": (
            "Autostart is on: the “Немуся Telegram” shortcut and the "
            "NemusTelegram task are active."
        ),
        "tg.autostart_off": "Autostart is off.",
        "tg.autostart_pending_on": "Autostart will be enabled after saving.",
        "tg.autostart_pending_off": "Autostart will be disabled after saving.",
        "tg.autostart_fail": "Could not change autostart: {msg}",
        "tg.autostart_unsupported": "Autostart is available on Windows only.",
        "tg.howto": (
            "Send the bot text, a file, a photo or a voice message — the task "
            "runs here and the result and files come back to the chat. You can "
            "ask it to turn a video into a round video note."
        ),
        # skills (Claude Agent Skills format)
        "skills.enable": "Enable skills",
        "skills.enable_tip": (
            "Skills in Claude Agent Skills format: the model sees names and "
            "descriptions and loads the full text itself."
        ),
        "skills.toggle_tip": "Turn the skill {name} on or off",
        "skills.refresh": "Refresh",
        "skills.open_folder": "Open folder",
        "skills.open_folder_tip": "Where skills live on disk",
        "skills.hint": (
            "A skill is a folder with a SKILL.md file: name, description and a "
            "step-by-step instruction (plus your own scripts alongside). The model "
            "sees only names and descriptions in the prompt and loads the full text "
            "itself when a task matches. The format is compatible with Claude Code "
            "— other agents read the same folders. The assistant saves its own "
            "skills with the create_skill tool."
        ),
        "skills.folder": "Folder",
        "skills.empty": (
            "No skills yet. Create .agents/skills/<name>/ with a SKILL.md file "
            "(frontmatter with name and description between «---»), or ask Немуся "
            "to save a skill with create_skill."
        ),
        "skills.no_desc": "no description",
        "skills.more": "Click the description for details",
        "skills.in_instruction": "In the instructions:",
        "skills.tools": "Tools:",
        "skills.path": "Path:",
        "skills.count": "Skills found: {n}. Unchecking one hides it from the model.",
        "skills.count_filtered": "Shown: {shown} of {total}. Unchecking one hides it from the model.",
        "skills.search": "Search by name or description…",
        # skill store
        "btn.store": "Store",
        "store.button_tip": "Store: ready-made skills, plugins and local models in one click",
        # command editor (scenarios)
        "btn.commands": "🧩 Commands",
        "btn.commands_tip": "Commands: visual scenarios trigger → condition → action",
        "commands.window": "Command editor",
        "commands.title": "Commands",
        "commands.properties": "NODE PROPERTIES",
        "commands.new": "＋ Command",
        "commands.delete": "Delete",
        "commands.add_node": "＋ Node",
        "commands.auto_layout": "Auto layout",
        "commands.run": "▶ Run",
        "commands.ungrouped": "Ungrouped",
        "commands.empty": "Pick a command on the left or create a new one.",
        "commands.new_prompt": "Command name:",
        "commands.delete_confirm": "Delete command “{name}”?",
        "commands.running": "Running “{name}”…",
        "commands.busy": "Command “{name}” is already running.",
        "commands.select_node": "Click a node to edit it. Drag from a circle on the right to another node to connect them. Delete removes the selection.",
        "commands.node_delete": "Delete node",
        "commands.selection_delete": "Delete selection",
        "commands.multi_selected": "Selected: {nodes} nodes · {edges} connections. Use the button below or Delete.",
        "commands.canvas_empty_hint": (
            "This command is empty. Click “＋ Node” above or right-click the canvas. "
            "To connect: drag the circle on the right of a node to another node."
        ),
        "commands.saved": "Changes saved.",
        "commands.item_tip": "Triggers: {triggers} · actions: {actions}",
        "commands.save_failed": "Could not save the command: {error}",
        "commands.undo": "↶ Undo",
        "commands.undo_tip": "Undo the last action (Ctrl+Z)",
        "commands.redo": "↷ Redo",
        "commands.redo_tip": "Redo the undone action (Ctrl+Y)",
        "commands.undo_empty": "Nothing to undo.",
        "commands.undo_done": "Action undone.",
        "commands.redo_empty": "Nothing to redo.",
        "commands.redo_done": "Action redone.",
        "commands.zoom_out": "−",
        "commands.zoom_out_tip": "Zoom out (Ctrl+mouse wheel)",
        "commands.zoom_in": "＋",
        "commands.zoom_in_tip": "Zoom in (Ctrl+mouse wheel)",
        "commands.zoom_reset_tip": "Reset zoom to 100%",
        "commands.zoom_fit": "Fit",
        "commands.zoom_fit_tip": "Fit the whole scheme in the view",
        "commands.search": "Search commands…",
        "commands.search_empty": "Nothing found for “{query}”.",
        "commands.rename_btn": "✎",
        "commands.rename_tip": "Rename the command and change its group (double-click in the list)",
        "commands.rename_title": "Command properties",
        "commands.rename_name": "Name",
        "commands.rename_group": "Group",
        "commands.group_placeholder": "Optional",
        "commands.renamed": "Command saved.",
        "commands.copied": "Nodes copied: {count}",
        "commands.ctx_duplicate": "Duplicate (Ctrl+D)",
        "commands.ctx_disconnect": "Disconnect",
        "commands.ctx_delete": "Delete node (Delete)",
        "commands.ctx_delete_edge": "Delete connection",
        "commands.ctx_paste": "Paste here (Ctrl+V)",
        "commands.vars_hint": (
            "Tip: in texts and arguments you can write {last} for the previous step "
            "result and {name} for a variable from the “Set variable” node."
        ),
        "commands.json_placeholder": "For example: {\"action\": \"play_pause\"}",
        "commands.canvas_tip": (
            "Drag nodes with the mouse. To move the canvas, hold the middle mouse "
            "button or Space + left button. Zoom: Ctrl+wheel. Right click opens a menu."
        ),
        "commands.port_tip_out": "Drag from this circle to another node to connect them",
        "commands.port_tip_in": "Connections come here",
        "commands.yes": "yes",
        "commands.no": "no",
        "commands.run_blocked_title": "Command is not ready",
        "commands.run_blocked": "Fix the errors before running:\n{errors}",
        "commands.cat.trigger": "Triggers",
        "commands.cat.flow": "Flow",
        "commands.cat.action": "Actions",
        "commands.node.trigger_phrase": "Phrase",
        "commands.node.trigger_hotkey": "Hotkey",
        "commands.node.trigger_schedule": "Schedule",
        "commands.node.trigger_manual": "Manual",
        "commands.node.trigger_startup": "On startup",
        "commands.node.condition": "Condition",
        "commands.node.delay": "Delay",
        "commands.node.note": "Note",
        "commands.node.action_open_url": "Open URL",
        "commands.node.action_notify": "Notification",
        "commands.node.action_speak": "Speak aloud",
        "commands.node.action_type_text": "Type text",
        "commands.node.action_run_tool": "Tool",
        "commands.node.action_set_variable": "Set variable",
        "commands.node.action_press_key": "Press keys",
        "commands.node.action_run_scenario": "Run command",
        "commands.node.action_open_path": "Open file/folder",
        "commands.node.condition_group": "Condition group",
        "commands.node.switch": "Switch",
        "commands.node.loop": "Loop",
        "commands.node.try_catch": "Try / Catch",
        "commands.node.action_stop": "Stop command",
        "commands.node.action_append_file": "Write to file",
        "commands.field.action_append_file.path": "File",
        "commands.field.action_append_file.text": "Text",
        "commands.sum.append_file": "write to {path}",
        "commands.err.stale_edge": "The connection to case “{port}” no longer exists — delete it or fix the cases.",
        "commands.export": "Export",
        "commands.export_tip": "Save this command to a JSON file",
        "commands.export_title": "Export command",
        "commands.exported": "Command exported: {path}",
        "commands.export_failed": "Could not save the file: {error}",
        "commands.import": "Import",
        "commands.import_tip": "Load a command from a JSON file (with checks)",
        "commands.import_title": "Import command",
        "commands.import_failed": "Could not import: {error}",
        "commands.import_blocked": "Import blocked:\n{details}",
        "commands.import_blocked_tool": "Tool “{tool}” is blocked: {reason}",
        "commands.imported": "Command “{name}” imported.",
        "commands.step_running": "Running: {node}",
        "commands.step_done": "{node} — done ({ms} ms)",
        "commands.step_error": "Error in “{node}”: {error} ({ms} ms)",
        "commands.ms": "ms",
        "commands.field.condition_group.op": "Mode",
        "commands.field.condition_group.rules": "Rules",
        "commands.field.switch.value": "Value",
        "commands.field.switch.cases": "Cases (separated by |)",
        "commands.field.loop.times": "Repeat count",
        "commands.field.loop.interval": "Pause between, s",
        "commands.field.concurrency": "Repeat launch",
        "commands.field.max_steps": "Max steps",
        "commands.field.timeout_sec": "Time limit",
        "commands.seconds_short": "s",
        "commands.opt.op.all": "All (AND)",
        "commands.opt.op.any": "At least one (OR)",
        "commands.opt.groupop.all": "All (AND)",
        "commands.opt.groupop.any": "At least one (OR)",
        "commands.opt.concurrency.skip": "Skip",
        "commands.opt.concurrency.queue": "Queue",
        "commands.opt.concurrency.replace": "Replace the previous",
        "commands.stop": "■ Stop",
        "commands.stop_tip": "Stop the running command",
        "commands.stopping": "Stopping “{name}”…",
        "commands.cmd_settings": "Command settings",
        "commands.cmd_settings_hint": (
            "Repeat launch: skip (if already running), queue, or replace the previous "
            "run. Time limit 0 means no limit."
        ),
        "commands.rules_add": "＋ Rule",
        "commands.rules_add_group": "＋ Group",
        "commands.rules_not": "NOT",
        "commands.rules_remove": "Delete rule",
        "commands.rules_remove_group": "Delete group",
        "commands.port.true": "yes",
        "commands.port.false": "no",
        "commands.port.default": "else",
        "commands.port.body": "body",
        "commands.port.done": "done",
        "commands.port.try": "try",
        "commands.port.catch": "catch",
        "commands.sum.cond_group": "rules: {n} ({op})",
        "commands.sum.switch": "switch: {value}",
        "commands.sum.loop": "repeat {n} times",
        "commands.sum.try_catch": "try / catch",
        "commands.sum.stop": "stop the command",
        "commands.err.no_rules": "The condition group has no rules.",
        "commands.err.rules_depth": "Condition groups are nested too deeply.",
        "commands.err.bad_times": "Repeat count must be from 1 to 100.",
        "commands.field.trigger_phrase.text": "Phrase",
        "commands.field.trigger_phrase.mode": "Match",
        "commands.field.trigger_hotkey.keys": "Keys",
        "commands.field.trigger_schedule.schedule": "Type",
        "commands.field.trigger_schedule.at": "Time (HH:MM)",
        "commands.field.trigger_schedule.every_minutes": "Every, min",
        "commands.field.trigger_schedule.days": "Days",
        "commands.field.condition.check": "Check",
        "commands.field.condition.value": "Value",
        "commands.field.condition.expected": "Expected",
        "commands.field.condition.start": "From (HH:MM)",
        "commands.field.condition.end": "To (HH:MM)",
        "commands.field.delay.seconds": "Seconds",
        "commands.field.note.text": "Note text",
        "commands.field.action_open_url.url": "Address",
        "commands.field.action_notify.text": "Text",
        "commands.field.action_speak.text": "Text",
        "commands.field.action_type_text.text": "Text",
        "commands.field.action_run_tool.tool": "Tool name",
        "commands.field.action_run_tool.args": "Arguments (JSON)",
        "commands.field.action_set_variable.name": "Name",
        "commands.field.action_set_variable.value": "Value",
        "commands.field.action_press_key.keys": "Keys",
        "commands.field.action_run_scenario.scenario": "Command",
        "commands.field.action_open_path.path": "Path",
        "commands.opt.mode.contains": "Contains phrase",
        "commands.opt.mode.exact": "Exact match",
        "commands.opt.mode.starts_with": "Starts with",
        "commands.opt.mode.regex": "Pattern (regex)",
        "commands.opt.schedule.daily": "Every day",
        "commands.opt.schedule.interval": "Every N minutes",
        "commands.opt.days.every_day": "Every day",
        "commands.opt.days.weekdays": "Weekdays",
        "commands.opt.days.weekend": "Weekends",
        "commands.opt.check.process_running": "Process is running",
        "commands.opt.check.file_exists": "File exists",
        "commands.opt.check.time_between": "Time between",
        "commands.opt.check.weekday": "Day of week",
        "commands.opt.check.window_title": "Window title",
        "commands.opt.check.variable_equals": "Variable equals",
        "commands.opt.check.file_contains": "File contains",
        "commands.sum.phrase": "“{text}”",
        "commands.sum.schedule_interval": "every {n} min",
        "commands.sum.schedule_daily": "daily at {at}",
        "commands.sum.manual": "started by button",
        "commands.sum.startup": "when Nemusya starts",
        "commands.sum.cond_process": "process: {value}",
        "commands.sum.cond_file": "file: {value}",
        "commands.sum.cond_file_contains": "file {value} contains {expected}",
        "commands.sum.cond_time": "time {start}–{end}",
        "commands.sum.cond_weekday": "day of week: {value}",
        "commands.sum.cond_window": "window: {value}",
        "commands.sum.cond_var": "{value} = {expected}",
        "commands.sum.delay": "wait {n} s",
        "commands.sum.set_var": "{name} = {value}",
        "commands.sum.run_scenario": "run “{name}”",
        "commands.err.invalid": "The command is damaged.",
        "commands.err.no_trigger": "The command has no trigger.",
        "commands.err.empty_field": "The field “{field}” of node “{node}” is empty.",
        "commands.err.bad_regex": "Invalid regex pattern: {value}",
        "commands.err.bad_interval": "The interval must be greater than zero.",
        "commands.err.bad_time": "Invalid time “{value}” in field “{field}” (HH:MM is needed).",
        "commands.err.bad_weekday": "Invalid days of week “{value}” (use numbers 1–7, for example 1,2,3,4,5).",
        "commands.err.bad_json": "Invalid JSON in field “{field}”: {value}",
        "commands.err.unknown_scenario": "Command “{value}” was not found.",
        "commands.err.cycle": "The scheme has a loop of connections — some steps may not run.",
        "commands.err.unreachable": "Node “{node}” is not connected and will not run.",
        "scenario.triggered": "▶ Command: {names}",
        "scenario.cooldown": "⏳ Command \"{names}\" just ran — wait a moment.",
        "scenario.confirm_title": "A command asks for confirmation",
        "scenario.confirm_body": "Run tool {tool}?\n{args}",
        "store.title": "Store",
        "store.command": "Install by command",
        "store.command_tip": (
            "Paste a Claude/npx command: npx -y skills add owner/repo --skill name"
        ),
        "store.command_title": "Install a skill or plugin by command",
        "store.command_label": (
            "Install command (Claude/npx):\n"
            "for example, npx -y skills add owner/repo --skill name"
        ),
        "store.command_running": "Installing by command from GitHub…",
        "store.command_fail": "Could not install by command: {msg}",
        "store.section.skills": "Skills",
        "store.section.plugins": "Plugins",
        "store.section.models": "Models",
        "store.models.hardware_loading": "Detecting laptop hardware…",
        "store.models.hardware": (
            "Hardware: {summary}. Models up to ~{budget} GB should run comfortably."
        ),
        "store.models.hint": (
            "Local GGUF models from Hugging Face. Search results can be filtered "
            "by model size and sorted by stars (likes) or downloads."
        ),
        "store.models.search_placeholder": "Search GGUF models: qwen, llama, gemma…",
        "store.models.sort_likes": "Stars first",
        "store.models.sort_downloads": "Downloads first",
        "store.models.sort_name": "By name",
        "store.models.size.all": "Any size",
        "store.models.size.le2": "up to 2B",
        "store.models.size.b3_5": "2–5B",
        "store.models.size.b6_10": "5–10B",
        "store.models.size.gt10": "over 10B",
        "store.models.loading": "Searching Hugging Face…",
        "store.models.found": "Found: {n}",
        "store.models.search_failed": "Could not run the search",
        "store.models.search_hint": (
            "Type a query or leave the field empty to see popular models."
        ),
        "store.models.empty_filter": (
            "Nothing matches this filter. Try another size."
        ),
        "store.models.gated": "access required",
        "store.models.files": "Files",
        "store.models.files_title": "Model files: {repo}",
        "store.models.files_caption": (
            "Choose a file to download. Split files are merged automatically."
        ),
        "store.models.cancel": "Cancel",
        "store.models.download": "Download",
        "store.models.rec_desc": (
            "Fits this laptop. Q4_K_M is a good balance of quality and size."
        ),
        "store.models.rec_empty": "No recommendations",
        "store.models.fetching_files": "Loading the file list for {repo}…",
        "store.models.downloading": "Downloading {name}: {progress}",
        "store.models.download_done": (
            "Model downloaded. It is now in the «Downloaded» tab."
        ),
        "store.models.download_failed": "Could not download the model: {msg}",
        "store.models.installed_failed": "Could not read the models folder: {msg}",
        "store.models.installed_empty": "No downloaded models yet.",
        "store.models.active": "Active",
        "store.models.card_meta": "{size} · {path}",
        "store.models.use": "Make active",
        "store.models.remove": "Delete",
        "store.models.remove_title": "Delete model",
        "store.models.remove_ask": "Delete model {name}?",
        "store.models.activate_failed": "Could not select the model: {msg}",
        "store.models.activated": "Model {name} is now active.",
        "store.models.remove_failed": "Could not delete the model: {msg}",
        "store.models.removed": "Model {name} deleted.",
        "store.plugin_hint": (
            "Whole Claude Code plugins: skills, commands and agents inside. "
            "Skills work as usual, commands are called as «/plugin:command»."
        ),
        "store.plugin_search_placeholder": "Search plugins on GitHub: review, git, tests…",
        "store.plugin_loading": "Loading plugins from GitHub…",
        "store.plugin_rec_empty": (
            "Could not load plugins. Check the internet and press «Refresh»."
        ),
        "store.plugin_installed_empty": (
            "No plugins yet. Pick one in «Recommended» or search for it."
        ),
        "store.plugin_parts": "skills: {skills} · commands: {commands} · agents: {agents}",
        "store.version": "v{version}",
        "store.plugin_install": "Install plugin «{name}» as a whole",
        "store.plugin_installing": "Downloading plugin «{name}»…",
        "store.plugin_installed_status": (
            "Plugin «{name}» installed: its skills and commands are already available."
        ),
        "store.plugin_install_fail": "Could not install plugin «{name}»: {msg}",
        "store.plugin_update_tip": "Update plugin «{name}» from GitHub",
        "store.plugin_remove_tip": "Remove plugin «{name}» with all its files",
        "store.plugin_member": "part of plugin «{name}»",
        "store.pack_member": "part of pack «{name}»",
        "store.plugin_local_zip": "From .zip",
        "store.plugin_local_folder": "From folder",
        "store.plugin_local_zip_tip": (
            "Install a plugin, skill pack or mega pack from an archive"
        ),
        "store.plugin_local_folder_tip": (
            "Install a plugin, skill pack or mega pack from a folder on disk"
        ),
        "store.plugin_local_zip_title": "Choose an archive with plugins or skills",
        "store.plugin_local_folder_title": "Choose a folder with plugins or skills",
        "store.plugin_local_filter": "Plugin archives (*.zip)",
        "store.plugin_local_fail": "Plugin from file was not installed: {msg}",
        "store.local_source": "source: {path}",
        "store.source_manual": "source: installed manually",
        "store.source_repo": "source: {repo}",
        "store.source_repo_path": "source: {repo} · {path}",
        "store.skill_local_zip_tip": (
            "Install a skill, skill pack or mega pack from a downloaded archive"
        ),
        "store.skill_local_folder_tip": (
            "Install a skill, skill pack or mega pack from a folder on disk"
        ),
        "store.skill_local_zip_title": "Choose an archive with skills or plugins",
        "store.skill_local_folder_title": "Choose a folder with skills or plugins",
        "store.skill_local_filter": "Skill archives (*.zip)",
        "store.skill_local_fail": "Skill from file was not installed: {msg}",
        "store.hint": (
            "Ready-made skills from GitHub: press «+» and the skill lands in your "
            "skills folder — Nemusya sees it from the next request, no restart."
        ),
        "store.search_placeholder": "Search GitHub: pdf, excel, video, design…",
        "store.find": "Search",
        "store.refresh": "Refresh",
        "store.refresh_tip": "Rebuild the showcase with a new random selection",
        "store.tab.recommended": "Recommended",
        "store.tab.search": "Search",
        "store.tab.installed": "Downloaded",
        "store.tab.installed_count": "Downloaded ({n})",
        "store.loading": "Loading from GitHub…",
        "store.search_hint": "Type a query — we will look for skills in GitHub repositories.",
        "store.search_empty": "Nothing found for «{query}». Try another word.",
        "store.rec_empty": "Could not load the showcase. Check the internet and press «Refresh».",
        "store.rec_end": "That's every skill we found — search for the rest.",
        "store.rec_loading": "Loading more of the showcase from GitHub…",
        "store.filter_tip": "Show skills from a single repository only",
        "store.filter_all": "All repositories ({n})",
        "store.sort_tip": "Showcase order: by stars or by repository freshness",
        "store.sort.stars": "By stars",
        "store.sort.new": "By freshness",
        "store.fresh": "updated {date}",
        "store.search_loading": "Loading more results from GitHub…",
        "store.search_end": "That's every result — refine the query to find more.",
        "store.files": "files: {n}",
        "store.plugin": "plugin {name}",
        "store.install": "Install skill «{name}»",
        "store.installing": "Downloading «{name}»…",
        "store.installed": "installed",
        "store.installed_status": "Skill «{name}» installed — it is already in the skills folder.",
        "store.install_fail": "Could not install «{name}»: {msg}",
        "store.load_fail": "Could not read the skills folder: {msg}",
        "store.installed_empty": (
            "Nothing downloaded yet. Open «Recommended» or «Search» and press "
            "«+» on a skill you like."
        ),
        "store.group.standalone": "Standalone skills ({n})",
        "store.group.plugin_members": "Inside plugins ({n})",
        "store.group.pack_members": "Inside packs ({n})",
        "store.path": "Folder: {path}",
        "store.update_tip": "Update skill «{name}» from GitHub",
        "store.updating": "Updating «{name}» from GitHub…",
        "store.update_done": "Skill «{name}» updated to the latest GitHub version.",
        "store.update_fresh": "Skill «{name}» is already up to date.",
        "store.update_fail": "Could not update «{name}»: {msg}",
        "store.updated_chat": "Skill «{name}» was updated from GitHub.",
        "store.remove_tip": "Remove skill «{name}»",
        "store.remove_title": "Remove skill",
        "store.remove_ask": (
            "Remove skill «{name}»? The whole skill folder will be deleted."
        ),
        "store.remove_done": "Skill «{name}» removed.",
        "store.remove_fail": "Could not remove «{name}»: files are in use or access denied.",
        "store.removed_chat": "«{name}» was removed from the skills folder.",
        "store.installed_chat": (
            "«{name}» from the store is installed — it is in the skills folder "
            "and available to the model from the next request."
        ),
        "store.enabled_chat": (
            "Skills were off — I turned them on so the model can see the new skills."
        ),
        "skills.load_fail": "Failed to read skills: {msg}",
        "skills.open_fail": "Failed to open the folder: {msg}",
        "btn.cancel": "Cancel",
        "btn.save": "Save",
        "llm.name": "Assistant name",
        "llm.provider": "Default provider",
        "llm.model": "Default model",
        "llm.model_tip": (
            "Pick a model from the list (free ones first) or type your own — it "
            "will be saved as-is. Free models have request limits and daily "
            "quotas, which run out faster than you expect on long tasks."
        ),
        "llm.free": "free",
        "llm.paid": "paid",
        "llm.search_ph": "Search models…",
        "llm.filter_all": "All",
        "llm.filter_free": "Free",
        "llm.filter_paid": "Paid",
        "llm.model_count": "{n} shown",
        "llm.temp": "Temperature",
        "llm.max_tokens": "Max tokens",
        "llm.keys": "API keys (stored in the OS keyring)",
        "llm.key_for": "Key for {name}",
        "llm.local_group": "llama.cpp (local, GGUF)",
        "llm.local_path": "Model file",
        "llm.local_browse": "Browse…",
        "llm.local_host": "Server address",
        "llm.local_port": "Port",
        "llm.local_ctx": "Context (tokens)",
        "llm.local_gpu": "GPU layers",
        "llm.local_gpu_tip": (
            "0 — CPU only; -1 — all layers on GPU. A GPU-enabled "
            "llama-cpp-python build is required for CUDA/ROCm."
        ),
        "llm.local_threads": "CPU threads (0 — auto)",
        "llm.local_autostart": "Start the local server automatically",
        "llm.local_advanced": "Server settings",
        "llm.local_tip": (
            "Requires llama-cpp-python[server]. A .gguf model runs without an "
            "API key or internet; pick it from the model list or choose a file "
            "here."
        ),
        "llm.local_pkg": "Package",
        "llm.local_pkg_ok": "llama-cpp-python[server] is installed",
        "llm.local_pkg_broken": (
            "The llama-cpp-python[server] installation is damaged — click "
            "“Reinstall”."
        ),
        "llm.local_reinstall": "Reinstall",
        "llm.local_pkg_missing": (
            "llama-cpp-python[server] is not installed — the local model "
            "cannot start."
        ),
        "llm.local_pkg_manual": (
            "llama-cpp-python[server] is not installed. In a frozen build, "
            "install it into the environment manually."
        ),
        "llm.local_install": "Install",
        "llm.local_install_cancel": "Cancel",
        "llm.local_install_starting": "Preparing installation…",
        "llm.local_install_resolve": "Getting the file list…",
        "llm.local_install_collect": "Downloading the package…",
        "llm.local_install_download": "Downloading packages…",
        "llm.local_install_progress": "Downloading: {percent}% · {done} / {total}",
        "llm.local_install_downloaded": "Downloading: {done}",
        "llm.local_install_build": "Building the package…",
        "llm.local_install_installing": "Installing…",
        "llm.local_install_finishing": "Finishing installation…",
        "llm.local_install_done": "Done — the package is installed.",
        "llm.local_install_failed": "Installation failed: {msg}",
        "llm.local_install_cancelled": "Installation cancelled.",
        "llm.local_install_cancelling": "Cancelling installation…",
        "llm.local_install_retry": "Retry",
        "llm.local_install_wait": "Wait for the package installation to finish.",
        "llm.local_models_hint": (
            "Download other GGUF models in the store: Settings → Store → "
            "Models. It has search, hardware-based picks and installation."
        ),
        "lang.group": "Language",
        "lang.reply": "Reply language",
        "lang.ui": "Interface language",
        "lang.reply_tip": "Auto — answer in the user's language.",
        "lang.ui_tip": "Applied after the app is restarted.",
        "lang.opt.auto": "Auto (user's language)",
        "lang.opt.ru": "Russian",
        "lang.opt.en": "English",
        "voice.wake_enable": "Enable wake word activation",
        "voice.wake": "Wake word",
        "voice.engine": "Engine",
        "voice.words": "Words (comma separated)",
        "voice.words_tip": (
            "Cyrillic or Latin: nemusya becomes “немуся”. Names missing from "
            "the Vosk dictionary are split into similar words (“немуся” → "
            "“не муся”); unknown names use open-vocabulary recognition."
        ),
        "voice.rt_group": "Realtime mode",
        "voice.rt_group_tip": (
            "Continuous voice dialog: Gemini Live or OpenAI Realtime, with the "
            "local offline mode as a fallback."
        ),
        "voice.rt_enable": "Available (Realtime button in the window)",
        "voice.rt_provider": "Provider (local — offline)",
        "voice.rt_gemini": "Gemini Live model",
        "voice.rt_openai": "OpenAI Realtime model",
        "voice.rt_voice": "OpenAI voice",
        "voice.rt_audio": "Send and play audio",
        "voice.rt_aec": "Echo cancellation (AEC)",
        "voice.rt_aec_tip": (
            "Removes the assistant's voice from the microphone, so speakers can be used."
        ),
        "voice.rt_wake": "Start on the wake word (Немуся)",
        "voice.rt_fallback": "Offline without internet or key",
        "voice.barge_in": "Allow voice interruption (barge-in)",
        "voice.barge_in_tip": (
            "Otherwise the mic stays silent while the assistant speaks."
        ),
        "voice.stt_group": "Speech recognition",
        "voice.stt_engine": "Recognition engine",
        "voice.stt_auto": "Auto (cloud if a key is set; local fallback)",
        "voice.stt_gemini": "Gemini (cloud, fast and accurate)",
        "voice.stt_openai": "OpenAI (cloud)",
        "voice.stt_local": "Local Whisper (offline)",
        "voice.voiceid_group": "My voice (Voice ID)",
        "voice.voiceid_group_tip": (
            "Remember your voice and accept commands only from you: a foreign "
            "voice (TV, video, another person) is not sent to recognition."
        ),
        "voice.voiceid_enable": "React only to my voice",
        "voice.voiceid_status": "Profile",
        "voice.voiceid_none": "Voice is not recorded yet — click “Record voice”.",
        "voice.voiceid_ok": "Voice recorded: {n} phrases, threshold {thr:.2f}.",
        "voice.voiceid_ok_thr": "Voice recorded (threshold {thr:.2f}).",
        "voice.voiceid_no_model": "Voice ID model is missing (data/models/voiceid).",
        "voice.voiceid_record": "🎤 Record voice",
        "voice.voiceid_cancel": "⏹ Stop recording",
        "voice.voiceid_retry": "↻ Repeat phrase",
        "voice.voiceid_remove": "Delete profile",
        "voice.voiceid_phrase": "Phrase {n}/{total}: “{text}” — speak loudly and clearly…",
        "voice.voiceid_done": "Done: voice recorded and profile saved.",
        "voice.voiceid_silence": "Silence in the recording — check the microphone.",
        "voice.voiceid_cancelled": "Recording cancelled.",
        "voice.voiceid_removed": "Voice profile deleted.",
        "voice.voiceid_badge_ok": "Configured",
        "voice.voiceid_badge_none": "Not configured",
        "voice.voiceid_badge_no_model": "No model",
        "voice.voiceid_step_idle": "Voice profile",
        "voice.voiceid_step": "Phrase {n} of {total}",
        "voice.voiceid_step_processing": "Processing",
        "voice.voiceid_step_stopped": "Recording stopped",
        "voice.voiceid_idle_phrase": (
            "Click “Record voice” and repeat 8 short phrases — Nemusya will remember your voice."
        ),
        "voice.voiceid_idle_hint": (
            "8 phrases · about 35 seconds · speak calmly, close to the microphone"
        ),
        "voice.voiceid_enrolled_phrase": "Voice saved ✓",
        "voice.voiceid_enrolled_hint": (
            "{n} phrases · mean similarity {sim:.2f} · threshold {thr:.2f}. "
            "Record again if you changed the microphone."
        ),
        "voice.voiceid_no_model_phrase": "Voice ID model not found",
        "voice.voiceid_no_model_hint": (
            "Put the model file in data/models/voiceid — then you can record your voice."
        ),
        "voice.voiceid_preparing": "Get ready…",
        "voice.voiceid_mic_check": "Recording starts now. Make sure the microphone is on.",
        "voice.voiceid_get_ready": "Get ready… The “Speak now!” prompt comes next.",
        "voice.voiceid_say_now": "🎙 Speak now!",
        "voice.voiceid_phrase_saved": "✓ Recorded",
        "voice.voiceid_processing_phrase": "Building your voice fingerprint…",
        "voice.voiceid_processing_hint": "This takes a couple of seconds — keep the window open.",
        "voice.voiceid_try_again": "Click “Record voice” to try again.",
        "voice.voiceid_all_words": "All words recognized ✓ — recording…",
        "tab.game": "Game mode",
        "game.intro": (
            "Game mode frees the computer for a game: it turns off microphone "
            "listening, the avatar and background services, lowers Nemusya's "
            "priority and raises the game's priority. Toggle it with the hotkey, "
            "from the tray menu or by voice."
        ),
        "game.toggle_hotkey": "Game mode on/off hotkey",
        "game.translate_hotkey": "Translate selection hotkey",
        "game.hotkey_hint": (
            "For example: ctrl+alt+g. New hotkeys work after Nemusya restarts."
        ),
        "game.status": "Now",
        "game.state_on": "on",
        "game.state_off": "off",
        "game.lang_ru": "Russian",
        "game.lang_en": "English",
        "game.translate_to": "Translation language",
        "game.translate_auto": "Auto (Russian ↔ English)",
        "game.boost": "Raise the game's priority and lower Nemusya's priority",
        "game.stop_avatar": "Stop the avatar in game mode",
        "game.live_translate": "Translate mouse-selected text immediately",
        "game.ai_refine": "Refine translation with Nemusya's model (more accurate, a few seconds later)",
        "tray.game_mode": "Game mode",
        "tray.game_mode_on": "Game mode is on",
        "tray.game_mode_off": "Game mode is off",
        "tray.game_mode_on_msg": (
            "Microphone, avatar and background services are paused. Translator — {hotkey}."
        ),
        "tray.game_mode_off_msg": "Everything works as usual again.",
        # TTS
        "tts.engine": "Synthesis engine",
        "tts.engine_edge_tts": "Edge TTS (cloud, free)",
        "tts.engine_silero": "Silero TTS (local, offline)",
        "tts.engine_openai": "OpenAI TTS (needs an API key)",
        "tts.engine_system": "System (Windows, offline)",
        "tts.lang": "Language (locale)",
        "tts.all_langs": "All languages",
        "tts.voice": "Voice",
        "tts.rate": "Speech rate",
        "tts.volume": "Volume",
        "tts.hint": (
            "Edge TTS — hundreds of voices in dozens of languages (internet "
            "required). Silero TTS — warm Russian voices with lively intonation, "
            "offline; the model (~148 MB) downloads on the first preview. "
            "OpenAI TTS — natural "
            "speech, needs the openai API key. System — offline Windows "
            "synthesis, no internet needed."
        ),
        "tts.silero_download": (
            "First Silero run: downloading the model (~148 MB), about a minute…"
        ),
        "tts.load": "Refresh voice list",
        "tts.preview": "Preview",
        "tts.preview_text": "Hi, I am Nemus!",
        "tts.loading": "Loading the voice list…",
        "tts.loaded": "Voices loaded: {n}.",
        "tts.load_failed": (
            "Could not fetch the voice list (offline or no access?) — showing "
            "the default set."
        ),
        "tts.preview_failed": "Preview failed: {msg}",
        # MCP
        "mcp.enable": "Enable MCP servers",
        "mcp.refresh": "Refresh tools every",
        "mcp.unit_s": "{n} s",
        "mcp.unit_min": "{n} min",
        "mcp.unit_h": "{n} h",
        "mcp.unit_day": "{n} d",
        "mcp.refresh_tip_period": (
            "How often to re-read tools of the running servers in the background."
        ),
        "mcp.hint": (
            "External servers (Node.js/Python) give Nemus extra tools. A command "
            "like «npx … install … --client claude» installs into Claude Desktop: "
            "import its JSON with «Import…» or press «Paste command…» to build "
            "the card automatically. Changes apply after you press Save."
        ),
        "mcp.help": (
            "MCP (Model Context Protocol) — external servers that provide extra "
            "tools for Nemus: file access, the web, databases, and more.\n\n"
            "Documentation often shows commands like npx -y @smithery/cli install "
            "@author/server --client claude. The --client claude flag writes to the "
            "Claude Desktop config; it does not start a server for Nemus.\n\n"
            "Two ways:\n"
            "1. Run the command (Node.js required), then press «Import…» and pick "
            "claude_desktop_config.json — on Windows that is "
            "%APPDATA%\\Claude\\claude_desktop_config.json.\n"
            "2. Fill a card manually: command npx, arguments from the server README "
            "(often just -y and the package name). Then press «Test» and «Save».\n\n"
            "Ready-made servers: https://github.com/modelcontextprotocol/servers"
        ),
        "mcp.presets": "Presets:",
        "mcp.presets_tip": (
            "Ready-made servers from Model Context Protocol: "
            "github.com/modelcontextprotocol/servers"
        ),
        "mcp.preset_add": "Add",
        "mcp.preset_add_tip": "Add the selected preset to the server list",
        "mcp.import": "Import…",
        "mcp.import_tip": (
            "Import servers from claude_desktop_config.json (Claude Desktop "
            "format), usually %APPDATA%\\Claude\\claude_desktop_config.json"
        ),
        "mcp.import_done": "Imported servers: {n}.",
        "mcp.import_none": "No servers in the file (mcpServers is empty).",
        "mcp.import_fail": "Failed to read the file: {msg}",
        "mcp.tools_count": "{n} tools",
        "mcp.preset.filesystem": "Files & folders",
        "mcp.preset.everything": "Test suite",
        "mcp.preset.memory": "Assistant memory",
        "mcp.preset.fetch": "Web page reader",
        "mcp.preset.git": "Git repositories",
        "mcp.preset.github": "GitHub (token required)",
        "mcp.preset.time": "Date & time",
        "mcp.empty": (
            "No servers yet. Pick a preset above or add an empty card and fill "
            "it in yourself."
        ),
        "mcp.name": "Name",
        "mcp.nameless": "Untitled",
        "mcp.name_hint": "e.g. Files & folders",
        "mcp.cmd": "Command",
        "mcp.cmd_ph": "npx / uvx / node / python",
        "mcp.cmd_empty": "no command set",
        "mcp.cmd_tip": "What to launch with: npx (Node.js), uvx (Python), node, python…",
        "mcp.args": "Arguments",
        "mcp.args_ph": "-y @modelcontextprotocol/server-filesystem <path>",
        "mcp.cwd": "Working directory",
        "mcp.env": "Environment variables",
        "mcp.env_hint": "One variable per line: KEY=value",
        "mcp.server_enable": "Server enabled",
        "mcp.server_enable_tip": (
            "A disabled server stays in the list but is not launched."
        ),
        "mcp.add": "Add server",
        "mcp.add_tip": "Add an empty card and fill in the fields manually",
        "mcp.paste": "Paste command…",
        "mcp.paste_tip": (
            "Paste a run or install command — including Smithery with "
            "«--client claude»: Nemus turns it into a server card."
        ),
        "mcp.paste_title": "MCP server command",
        "mcp.paste_prompt": (
            "Paste a command from the docs:\n"
            "npx -y @smithery/cli install @author/server --client claude"
        ),
        "mcp.paste_done": (
            "Server «{name}» added. Check it with «Test» and save the settings."
        ),
        "mcp.paste_fail": "Could not parse the command: {msg}",
        "mcp.delete": "Delete",
        "mcp.delete_tip": "Remove this server from the list",
        "mcp.expand_tip": "Show or hide the server settings",
        "mcp.probe": "Test",
        "mcp.probe_tip": (
            "Launch the server, read its tools and disconnect. Saves nothing."
        ),
        "mcp.refresh_tools": "Refresh",
        "mcp.refresh_tip": (
            "Re-read tools of the running servers (press «Save» after edits "
            "first)."
        ),
        "mcp.need_cmd": "Set the server command.",
        "mcp.probe_running": "Testing the server connection…",
        "mcp.probe_ok": "OK. Tools: {tools}",
        "mcp.probe_fail": "Connection error: {msg}",
        "mcp.tools_tip": "Tools: {tools}",
        "mcp.fail_tip": "Error: {msg}",
        "mcp.need_pkg": (
            "The «mcp» package is not installed — integration disabled "
            "(pip install mcp)."
        ),
        "mcp.status_no_core": "MCP manager is not initialized.",
        "mcp.status_on": "Active MCP tools: {n}.",
        "mcp.status_off": "MCP is disabled or no servers configured.",
        "mcp.no_tools": "(servers respond, no tools)",
        "mcp.refresh_running": "Re-reading server tools…",
        "mcp.refresh_done": "Refreshed. Tools: {tools}",
        "spotify.enable": "Enable Spotify control",
        "spotify.info": (
            "Create an app at developer.spotify.com/dashboard. In the Redirect "
            "URIs section add exactly the address below (use the Copy button), "
            "press Add and then Save. IMPORTANT: Spotify forbids \"localhost\" — "
            "use 127.0.0.1 with no trailing slash. Then paste the Client ID and "
            "Client Secret and press Sign in. Playback control needs Spotify "
            "Premium."
        ),
        "spotify.device_hint": "e.g. “My PC”",
        "spotify.copy": "Copy",
        "spotify.signin": "Sign in to Spotify (browser opens)",
        "spotify.device": "Default device",
        "spotify.check_uri": "Check the Redirect URI: ",
        "spotify.need_ids": "Enter the Client ID and Client Secret first.",
        "spotify.opening": (
            "Opening the browser… Log in to Spotify and approve access."
        ),
        "spotify.copied": (
            "Copied: {text} — paste it into Redirect URIs on the Spotify "
            "Dashboard, then press Add and Save."
        ),
        "spotify.ok": "Done! Signed in and token saved. Press Save.",
        "spotify.fail": "Failed: {msg}",
        "tools.perm_mode": "Permission mode",
        "tools.auto_allow": "Auto-allow",
        "tools.workspace": "Workspace folder",
        "tools.workspace_hint": (
            "Folder for the assistant's own scripts and files."
        ),
        "tools.cleanup_group": "Old files",
        "tools.cleanup_days": "Keep",
        "tools.cleanup_days_suffix": " days",
        "tools.cleanup_button": "Clean old files",
        "tools.cleanup_hint": (
            "Removes old screenshots, images, Telegram attachments and Nemus "
            "temporary leftovers from the workspace. Recent files, databases "
            "and models are kept."
        ),
        "tools.cleanup_title": "Clean old files",
        "tools.cleanup_nothing": "No files older than {days} days.",
        "tools.cleanup_confirm": (
            "Delete files older than {days} days ({count} files)?\n"
            "About {size} will be freed."
        ),
        "tools.cleanup_done": "Removed files: {count}, freed {size}.",
        "tools.cleanup_failed": (
            "Could not remove files: {count} — they may be in use by another "
            "program."
        ),
        "tools.limits_group": "Agent limits",
        "tools.max_steps": "Max steps per request",
        "tools.time_budget": "Time per request",
        "tools.limits_hint": (
            "How many steps (tool calls) and how much time one message may take "
            "at most. Larger values let long tasks (engine installs, video "
            "renders) finish."
        ),
        "about.text": (
            "<b>Немуся (Nemesis)</b> — a voice AI assistant for Windows.<br>"
            "Version {version} · Python 3.13 · GUI PySide6<br><br>"
            "<b>Features</b><br>"
            "• LLM chat via LiteLLM: Gemini, OpenAI, Anthropic, OpenRouter, Groq, Cerebras, Ollama<br>"
            "• Tools: files, shell, Python, web search, app launching,<br>"
            "  screenshots &amp; screen control (cv2 + Windows OCR), Spotify,<br>"
            "  SQLite memory, plugins and self-extension<br>"
            "• Voice: “Nemyusya” wake word (Vosk), faster-whisper STT,<br>"
            "  edge-tts synthesis, noise suppression (RNNoise/Krisp)<br>"
            "• Realtime mode: Gemini Live, OpenAI Realtime<br>"
            "  or the local offline STT → LLM → TTS pipeline<br><br>"
            "License: GNU GPLv3+<br>"
            "Author: <a href=\"https://github.com/Narek-D8v\">Narek Haroyan (Narek-D8v)</a><br>"
            "Source code: <a href=\"https://github.com/Narek-D8v/open-nemesis\">"
            "github.com/Narek-D8v/open-nemesis</a>"
        ),
        # updates and diagnostics
        "llm.auto_free": "Try new free models when limits hit",
        "llm.auto_free_tip": (
            "When the selected model hits its limit, Nemusya switches to the "
            "newest free tool-capable models of the same or a nearby provider "
            "and posts which model answered in the chat. Paid models are never "
            "used automatically."
        ),
        "about.check_updates": "Check for updates",
        "about.install_update": "Update from GitHub",
        "about.install_update_tip": "Download and install the latest version from GitHub",
        "about.checking": "Checking GitHub…",
        "about.update_found": "Version {version} is out",
        "about.update_open": "Open release page",
        "about.update_later": "Later",
        "about.update_install_now": "Update now",
        "about.installing": "Downloading update…",
        "about.installing_percent": "Downloading update… {percent}%",
        "about.update_apply_failed": "Could not install the update: {msg}",
        "about.update_ready": "Update installed",
        "about.update_restart_ask": "Update installed. Restart Nemusya now?",
        "about.restart_now": "Restart now",
        "about.up_to_date": "No updates",
        "about.update_failed": "Could not check for updates",
        "about.diagnostics": "Diagnostics",
        "about.diag_title": "Nemusya diagnostics",
        "about.diag_running": "Collecting diagnostics…",
        "about.diag_copy": "Copy report",
        "about.diag_copied": "Report copied to clipboard",
        "about.diag_open_data": "Open data folder",
        "about.diag_close": "Close",
        "confirm.window": "Немуся — permission request",
        "confirm.title": "Confirmation required",
        "confirm.tool": "Tool: <b>{name}</b>",
        "confirm.risk": "●  Risk level: {risk}",
        "confirm.params": "PARAMETERS",
        "confirm.allow": "Allow",
        "confirm.deny": "Deny",
        "confirm.always": "Always allow",
        "confirm.allowed": "✓ Allowed",
        "confirm.allowed_always": "✓ Allowed · remembered for 2 hours",
        "confirm.denied": "✗ Denied",
        "tool.show_all": "show all ({n} chars)",
        "tool.result_short": "RESULT",
        "risk.safe": "Safe",
        "risk.medium": "Caution",
        "risk.dangerous": "Dangerous",
    },
}

_lang: str = "ru"


def available_languages() -> list[tuple[str, str]]:
    """Список языков интерфейса для выпадающего списка."""
    return list(LANGUAGES)


def current_language() -> str:
    """Текущий код языка интерфейса (``ru``/``en``)."""
    return _lang


def set_language(lang: str | None) -> None:
    """Переключает язык интерфейса (неизвестные значения игнорируются)."""
    global _lang
    code = (lang or "").strip().lower().split("-")[0]
    if code in _STRINGS:
        _lang = code


def normalize_language(lang: str | None) -> str:
    """Нормализует значение из конфига: ``ru``/``en`` (иначе ``ru``)."""
    code = (lang or "").strip().lower().split("-")[0]
    return code if code in _STRINGS else "ru"


def language_label(lang: str) -> str:
    """Подпись языка для интерфейса."""
    return dict(LANGUAGES).get(lang, lang)


def tr(key: str, **params: Any) -> str:
    """Возвращает строку текущего языка (fallback — русский, затем ключ)."""
    table = _STRINGS.get(_lang, _STRINGS["ru"])
    template = table.get(key) or _STRINGS["ru"].get(key) or key
    if not params:
        return template
    try:
        return template.format(**params)
    except (KeyError, IndexError, ValueError):
        return template


__all__ = [
    "LANGUAGES",
    "available_languages",
    "current_language",
    "set_language",
    "normalize_language",
    "language_label",
    "tr",
]
