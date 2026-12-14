# UI веб-чата Немуси

Интерфейс админского веб-чата (`/chats`) разделён на три файла. Правьте их
свободно — сервер читает файлы при каждом запросе, перезапуск бота не нужен.

| Файл | Что внутри |
| --- | --- |
| `chats.html` | Разметка: сайдбар, шапка, лента, composer, контекстное меню, drawer заметок |
| `chats.css` | Вся визуальная часть: темы, размеры, адаптив, скролл, safe-area |
| `chats.js` | Логика UI: рендер, опрос API, реплаи, реакции, редактирование, заметки |

Подключение:

```html
<link rel="stylesheet" href="/webapp/chats.css">
<script src="/webapp/chats.js" defer></script>
```

## Что можно менять

- Разметку, стили, анимации, расположение элементов.
- Внутренние имена CSS-классов — если обновляете и разметку, и JS.
- Тексты интерфейса, иконки, размеры, цвета (через CSS-переменные в `:root`).

## Что лучше не менять без согласования

- `id` элементов, которые ищет `chats.js` (`chat-list`, `messages`, `input`,
  `send`, `ctx`, `notes` и т.д.).
- Пути API и поля JSON-запросов.
- Формат сообщений, который приходит с сервера.

## API

Все запросы требуют админский доступ: `X-Telegram-Init-Data` (Telegram
WebApp), `X-Nemus-Admin-Key` / `?key=` / cookie `nemus_admin`.

| Метод | Путь | Тело / параметры | Ответ |
| --- | --- | --- | --- |
| GET | `/api/admin/chats` | — | `{ ok, chats: Chat[] }` |
| GET | `/api/admin/chat?user=<id>` | — | `{ ok, user, messages: Message[], notes }` |
| POST | `/api/admin/send` | `{ user, text, reply_to? }` | `{ ok, message: Message }` |
| POST | `/api/admin/edit` | `{ user, id, text }` | `{ ok, message: Message }` |
| POST | `/api/admin/delete` | `{ user, id }` | `{ ok, deleted: true }` |
| POST | `/api/admin/react` | `{ user, id, emoji }` | `{ ok, reactions: string[] }` |
| POST | `/api/admin/notes` | `{ user, text }` | `{ ok, notes }` |
| POST | `/api/admin/session` | `{ key? }` | `{ ok }` — ставит cookie |

`Chat`:

```json
{
  "id": 5457847440,
  "name": "Имя",
  "username": "nn_var",
  "avatar_url": "/api/admin/avatar?user=5457847440",
  "last_text": "последнее сообщение",
  "last_ts": 1795971432.27,
  "unread": 0
}
```

`Message`:

```json
{
  "id": 12,
  "role": "user | assistant",
  "text": "текст",
  "ts": 1795971432.27,
  "tg_id": 345,
  "reply_to": 11,
  "edited_at": null,
  "reactions": ["❤️"],
  "feedback": "👍",
  "files": [
    {
      "name": "photo.jpg",
      "url": "/api/admin/file?user=1&name=photo.jpg",
      "image": true,
      "kind": "image",
      "mime": "image/jpeg"
    }
  ]
}
```

`kind` бывает `image`, `voice`, `audio`, `video`, `video_note`,
`animation`, `document`. `feedback` — реакция пользователя на ответ бота
(не реакция бота, она в `reactions`).

`user`: `{ id, name, full_name, username, avatar_url }`.

## Поведение

- На одно сообщение — одна реакция. Новая заменяет старую, повторное нажатие
  снимает.
- Опрос: `/api/admin/chats` и `/api/admin/chat` раз в 2 секунды, только когда
  вкладка активна и не открыто контекстное меню.
- Если пользователь читает старые сообщения, автообновление не должно
  прокручивать ленту вниз.
- Реплай: `reply_to` — локальный `id` сообщения, сервер сам находит Telegram
  `message_id`.
- Мобильная версия: сайдбар уезжает, когда открыт чат (`body.chat-open`).
- Картинки, голосовые, аудио, видео, кружки и файлы открываются по URL с
  `?key=`, это добавляет `withKey()`.
- Файлы отдаются с поддержкой `Range`, чтобы работала перемотка аудио/видео.
