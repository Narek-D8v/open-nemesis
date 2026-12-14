(() => {
  const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
  if (tg) { try { tg.ready(); tg.expand(); } catch (_) {} }

  const darkMq = window.matchMedia('(prefers-color-scheme: dark)');
  const applyTheme = () => {
    document.documentElement.dataset.theme =
      (tg && tg.colorScheme) || (darkMq.matches ? 'dark' : 'light');
  };
  applyTheme();
  darkMq.addEventListener('change', applyTheme);

  const query = new URLSearchParams(location.search);
  let adminKey = (query.get('key') || sessionStorage.getItem('nemus_admin_key') || '').trim();
  if (adminKey) sessionStorage.setItem('nemus_admin_key', adminKey);
  // Личная ссылка из команды /files: своя папка без админского ключа.
  let filesToken = (query.get('u') || sessionStorage.getItem('nemus_files_token') || '').trim();
  if (filesToken) sessionStorage.setItem('nemus_files_token', filesToken);

  const $ = (id) => document.getElementById(id);
  const el = {
    disk: $('disk'), refresh: $('refresh'), drop: $('drop'), picker: $('picker'),
    dropSub: $('drop-sub'), queue: $('queue'), outbox: $('outbox'), incoming: $('incoming'),
    gate: $('gate'), gateForm: $('gate-form'), gateKey: $('gate-key'), gateError: $('gate-error'),
    toast: $('toast'),
    hUpload: $('h-upload'), hOutbox: $('h-outbox'), hIncoming: $('h-incoming'),
    hintUpload: $('hint-upload'), hintOutbox: $('hint-outbox'), hintIncoming: $('hint-incoming'),
  };

  // Кусок 8 МБ: при обрыве теряется максимум он, а не весь файл.
  const CHUNK = 8 * 1024 * 1024;
  const API_TIMEOUT = 20000;
  const QUEUE_KEY = 'nemus_files_queue';
  const USER_KEY = 'nemus_files_user';

  const state = {
    user: 0, files: { incoming: [], outbox: [] },
    free: 0, total: 0, limit: 0, queue: [], seq: 0,
  };

  function withKey(url) {
    if (!url) return url;
    let out = url;
    if (adminKey && !/[?&]key=/.test(out)) {
      out += (out.includes('?') ? '&' : '?') + 'key=' + encodeURIComponent(adminKey);
    }
    if (filesToken && !/[?&]u=/.test(out)) {
      out += (out.includes('?') ? '&' : '?') + 'u=' + encodeURIComponent(filesToken);
    }
    return out;
  }

  // Гость кидает файлы владельцу — в его папку outbox. Админ — Немусе,
  // в incoming.
  const uploadBox = () => (filesToken ? 'outbox' : 'incoming');

  function headers(json = true) {
    const h = {};
    if (json) h['Content-Type'] = 'application/json';
    if (tg && tg.initData) h['X-Telegram-Init-Data'] = tg.initData;
    if (adminKey) h['X-Nemus-Admin-Key'] = adminKey;
    if (filesToken) h['X-Nemus-Files-Token'] = filesToken;
    return h;
  }

  class ApiError extends Error {
    constructor(message, status) { super(message); this.status = status; }
  }

  async function api(path, options = {}) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), options.timeout ?? API_TIMEOUT);
    let response;
    try {
      response = await fetch(path, {
        headers: headers(options.json !== false),
        ...options,
        signal: options.signal || controller.signal,
      });
    } catch (error) {
      if (error && error.name === 'AbortError') throw new ApiError('Сервер не ответил вовремя', 0);
      throw error;
    } finally {
      clearTimeout(timer);
    }
    let data = null;
    try { data = await response.json(); } catch (_) {}
    if (response.status === 403) {
      const message = (data && data.error) || 'Доступ закрыт';
      // Личная ссылка истекла — ключ тут не поможет, нужна новая /files.
      if (filesToken && !adminKey) throw new ApiError(message, 403);
      openGate((data && data.error) || 'Нужен админский ключ.');
      throw new ApiError(message, 403);
    }
    if (!response.ok || (data && data.ok === false)) {
      throw new ApiError(
        (data && (data.error || data.message)) || `Ошибка ${response.status}`,
        response.status,
      );
    }
    return data || {};
  }

  let toastTimer = null;
  function toast(text) {
    el.toast.textContent = text;
    el.toast.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.toast.classList.remove('show'), 3000);
  }

  function fmtSize(bytes) {
    const value = Number(bytes) || 0;
    if (value < 1024) return value + ' Б';
    const units = ['КБ', 'МБ', 'ГБ', 'ТБ'];
    let size = value / 1024;
    let index = 0;
    while (size >= 1024 && index < units.length - 1) { size /= 1024; index += 1; }
    return (size >= 100 ? size.toFixed(0) : size.toFixed(1)) + ' ' + units[index];
  }

  function fmtTime(ts) {
    if (!ts) return '';
    const date = new Date(Number(ts) * 1000);
    return date.toLocaleString('ru-RU', {
      day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit',
    });
  }

  function eta(seconds) {
    if (!Number.isFinite(seconds) || seconds <= 0) return '';
    const total = Math.round(seconds);
    if (total < 60) return 'осталось ' + total + ' с';
    const minutes = Math.round(total / 60);
    if (minutes < 60) return 'осталось ~' + minutes + ' мин';
    const hours = Math.floor(minutes / 60);
    return 'осталось ~' + hours + ' ч ' + (minutes % 60) + ' мин';
  }

  const icons = { image: '🖼', video: '🎬', audio: '🎵', archive: '🗜', document: '📄', file: '📎' };

  /* ------------------------------------------------------------- списки */
  function renderList(node, items, box) {
    node.innerHTML = '';
    if (!items.length) {
      const empty = document.createElement('li');
      empty.className = 'empty';
      empty.textContent = 'Пока пусто.';
      node.appendChild(empty);
      return;
    }
    for (const item of items) {
      const row = document.createElement('li');
      row.className = 'file-row';

      const icon = document.createElement('span');
      icon.className = 'file-ico';
      icon.textContent = icons[item.kind] || icons.file;

      const main = document.createElement('div');
      main.className = 'file-main';
      const name = document.createElement('div');
      name.className = 'file-name';
      name.textContent = item.name;
      name.title = item.name;
      const meta = document.createElement('div');
      meta.className = 'file-meta';
      meta.textContent = [fmtSize(item.size), fmtTime(item.mtime)].filter(Boolean).join(' · ');
      main.append(name, meta);

      const link = document.createElement('a');
      link.className = 'mini';
      link.href = withKey(item.url);
      link.textContent = 'Скачать';
      link.setAttribute('download', item.name);

      const remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'mini danger';
      remove.textContent = 'Удалить';
      remove.addEventListener('click', async () => {
        if (remove.dataset.armed !== '1') {
          remove.dataset.armed = '1';
          remove.textContent = 'Точно?';
          setTimeout(() => {
            if (remove.dataset.armed === '1') { remove.dataset.armed = ''; remove.textContent = 'Удалить'; }
          }, 4000);
          return;
        }
        remove.disabled = true;
        try {
          await api('/api/admin/files/delete', {
            method: 'POST',
            body: JSON.stringify({ user: state.user, box, name: item.name }),
          });
          toast('Удалено: ' + item.name);
          await loadFiles();
        } catch (error) {
          toast(error.message);
          remove.disabled = false;
        }
      });

      row.append(icon, main, link, remove);
      node.appendChild(row);
    }
  }

  function renderDisk() {
    if (!state.total) { el.disk.textContent = ''; return; }
    el.disk.textContent = 'свободно ' + fmtSize(state.free);
    el.dropSub.textContent =
      'Лимит ' + fmtSize(state.limit) + ' · свободно на диске ' + fmtSize(state.free);
  }

  async function loadFiles() {
    if (!state.user && !filesToken) return;
    const data = await api('/api/admin/files' + (state.user ? '?user=' + state.user : ''));
    if (Number(data.user) > 0) state.user = Number(data.user);
    state.files.incoming = data.incoming || [];
    state.files.outbox = data.outbox || [];
    state.free = data.free || 0;
    state.total = data.total || 0;
    state.limit = data.limit || 0;
    renderList(el.outbox, state.files.outbox, 'outbox');
    renderList(el.incoming, state.files.incoming, 'incoming');
    renderDisk();
  }

  /* ----------------------------------------------------------- очередь */
  function saveQueue() {
    try {
      const rows = state.queue
        .filter((item) => item.status !== 'done' && item.status !== 'canceled')
        .map((item) => ({ name: item.name, size: item.size, status: 'need-file' }));
      localStorage.setItem(QUEUE_KEY, JSON.stringify(rows));
    } catch (_) { /* приватный режим — обойдёмся без памяти */ }
  }

  function restoreQueue() {
    let rows = [];
    try { rows = JSON.parse(localStorage.getItem(QUEUE_KEY) || '[]'); } catch (_) { rows = []; }
    if (!Array.isArray(rows)) return;
    for (const row of rows) {
      if (!row || !row.name || !row.size) continue;
      state.queue.push({
        id: ++state.seq, name: String(row.name), size: Number(row.size),
        file: null, offset: 0, status: 'need-file', error: '',
        addedAt: Date.now(), speedAt: 0, speedBytes: 0, speed: 0, controller: null,
      });
    }
    renderQueue();
  }

  function uniqueName(name, size) {
    const target = state.files[uploadBox()] || [];
    const taken = new Set(target.map((item) => item.name));
    const same = target.find((item) => item.name === name && item.size === size);
    if (same) return null; // этот файл уже лежит у неё
    if (!taken.has(name)) return name;
    const dot = name.lastIndexOf('.');
    const base = dot > 0 ? name.slice(0, dot) : name;
    const ext = dot > 0 ? name.slice(dot) : '';
    for (let n = 2; n < 100; n += 1) {
      const candidate = base + ' (' + n + ')' + ext;
      if (!taken.has(candidate)) return candidate;
    }
    return name;
  }

  function addFiles(files) {
    if (!state.user) { toast('Нет папки пользователя — некуда загружать.'); return; }
    for (const file of files) {
      if (!file) continue;
      if (file.size > state.limit) {
        toast(file.name + ': ' + fmtSize(file.size) + ' больше лимита ' + fmtSize(state.limit));
        continue;
      }
      const name = uniqueName(file.name, file.size);
      if (name === null) { toast(file.name + ' уже загружен.'); continue; }
      if (state.free && file.size > state.free) {
        toast(file.name + ': на диске не хватит места.');
        continue;
      }
      const item = {
        id: ++state.seq, name, size: file.size, file, offset: 0,
        status: 'pending', error: '', addedAt: Date.now(),
        speedAt: Date.now(), speedBytes: 0, speed: 0, controller: null,
      };
      state.queue.push(item);
      renderQueue();
      runItem(item);
    }
    saveQueue();
  }

  function itemById(id) {
    return state.queue.find((item) => item.id === id) || null;
  }

  function paintItem(item) {
    const node = el.queue.querySelector('[data-id="' + item.id + '"]');
    if (!node) return;
    const percent = item.size ? Math.min(100, Math.round((item.offset / item.size) * 100)) : 0;
    node.querySelector('.bar > i').style.width = percent + '%';
    const speed = item.status === 'upload' && item.speed ? fmtSize(item.speed) + '/с' : '';
    const left = item.status === 'upload' && item.speed
      ? eta((item.size - item.offset) / item.speed) : '';
    const stateNode = node.querySelector('.item-state');
    const labels = {
      pending: 'ждёт', upload: percent + '%', paused: 'пауза',
      'need-file': 'выбери файл снова', done: 'готово', error: 'ошибка', canceled: 'отменено',
    };
    stateNode.textContent = labels[item.status] || '';
    stateNode.className = 'item-state' + (item.status === 'done' ? ' done'
      : (item.status === 'error' ? ' error' : ''));
    node.querySelector('.item-bottom .grow').textContent =
      [fmtSize(item.size), speed, left, item.error].filter(Boolean).join(' · ');
  }

  function renderQueue() {
    el.queue.innerHTML = '';
    for (const item of state.queue) {
      const node = document.createElement('li');
      node.className = 'item';
      node.dataset.id = String(item.id);

      const top = document.createElement('div');
      top.className = 'item-top';
      const name = document.createElement('span');
      name.className = 'item-name';
      name.textContent = item.name;
      name.title = item.name;
      const size = document.createElement('span');
      size.className = 'item-size';
      size.textContent = fmtSize(item.size);
      const status = document.createElement('span');
      status.className = 'item-state';
      top.append(name, size, status);

      const bar = document.createElement('div');
      bar.className = 'bar';
      bar.appendChild(document.createElement('i'));

      const bottom = document.createElement('div');
      bottom.className = 'item-bottom';
      const grow = document.createElement('span');
      grow.className = 'grow';
      bottom.appendChild(grow);

      const actions = document.createElement('span');
      actions.style.display = 'inline-flex';
      actions.style.gap = '6px';
      const pause = document.createElement('button');
      pause.type = 'button';
      pause.className = 'mini';
      pause.textContent = 'Пауза';
      pause.addEventListener('click', () => {
        if (item.status === 'upload') {
          item.status = 'paused';
          if (item.controller) item.controller.abort();
        } else if (item.file) {
          runItem(item);
        } else {
          el.picker.click();
          toast('Выбери «' + item.name + '» — загрузка продолжится.');
        }
        paintItem(item); saveQueue();
      });
      const cancel = document.createElement('button');
      cancel.type = 'button';
      cancel.className = 'mini danger';
      cancel.textContent = 'Убрать';
      cancel.addEventListener('click', () => {
        item.status = 'canceled';
        if (item.controller) item.controller.abort();
        state.queue = state.queue.filter((row) => row.id !== item.id);
        renderQueue(); saveQueue();
      });
      actions.append(pause, cancel);
      bottom.appendChild(actions);

      node.append(top, bar, bottom);
      el.queue.appendChild(node);
      paintItem(item);
    }
  }

  async function runItem(item) {
    if (!item.file || !state.user) return;
    item.status = 'upload';
    item.error = '';
    item.controller = new AbortController();
    item.speedAt = Date.now();
    item.speedBytes = item.offset;
    paintItem(item);
    try {
      const base = '/api/admin/upload?user=' + state.user
        + '&box=' + uploadBox() + '&name=' + encodeURIComponent(item.name);
      const status = await api(base, { timeout: 8000 });
      if (status.done) {
        item.offset = item.size;
        item.status = 'done';
        item.file = null;
        paintItem(item); saveQueue(); await loadFiles();
        return;
      }
      item.offset = Number(status.offset) || 0;
      if (item.offset) toast('Продолжаю с ' + fmtSize(item.offset));

      while (item.offset < item.size) {
        if (item.status !== 'upload') return;
        const end = Math.min(item.offset + CHUNK, item.size);
        const blob = item.file.slice(item.offset, end);
        const response = await fetch(base + '&offset=' + item.offset, {
          method: 'PUT',
          headers: headers(false),
          body: blob,
          signal: item.controller.signal,
        });
        const data = await response.json().catch(() => ({}));
        if (response.status === 409) {
          item.offset = Number(data.offset) || 0;
          continue;
        }
        if (response.status === 403) {
          if (filesToken && !adminKey) {
            item.status = 'error';
            item.error = (data && data.error) || 'Ссылка истекла';
            paintItem(item); saveQueue(); return;
          }
          openGate((data && data.error) || 'Нужен админский ключ.');
          item.status = 'paused';
          paintItem(item); return;
        }
        if (!response.ok || data.ok === false) {
          throw new Error((data && data.error) || ('Ошибка ' + response.status));
        }
        item.offset = Number(data.offset ?? end) || end;

        const now = Date.now();
        const elapsed = (now - item.speedAt) / 1000;
        if (elapsed >= 1) {
          item.speed = (item.offset - item.speedBytes) / elapsed;
          item.speedAt = now;
          item.speedBytes = item.offset;
        }
        paintItem(item);
      }

      await api('/api/admin/upload/finish', {
        method: 'POST',
        body: JSON.stringify({
          user: state.user, box: uploadBox(), name: item.name, size: item.size,
        }),
      });
      item.status = 'done';
      item.file = null;
      item.speed = 0;
      paintItem(item);
      saveQueue();
      toast('Отправлено: ' + item.name);
      await loadFiles();
    } catch (error) {
      if (item.status === 'paused' || item.status === 'canceled') { paintItem(item); return; }
      if (error && error.name === 'AbortError') { paintItem(item); return; }
      item.status = 'error';
      item.error = error.message;
      paintItem(item); saveQueue();
      toast('Не удалось: ' + error.message);
    }
  }

  /* -------------------------------------------------------------- ключ */
  function openGate(message) {
    el.gateError.textContent = message || '';
    el.gateError.hidden = !message;
    el.gate.hidden = false;
    el.gateKey.focus();
  }

  el.gateForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    const key = el.gateKey.value.trim();
    if (!key) return;
    adminKey = key;
    sessionStorage.setItem('nemus_admin_key', key);
    try {
      await api('/api/admin/session', {
        method: 'POST',
        body: JSON.stringify({ key, initData: (tg && tg.initData) || '' }),
      });
      el.gate.hidden = true;
      el.gateKey.value = '';
      await boot();
    } catch (error) {
      el.gateError.textContent = error.message;
      el.gateError.hidden = false;
    }
  });

  /* ----------------------------------------------------------- события */
  el.picker.addEventListener('change', () => {
    const files = Array.from(el.picker.files || []);
    el.picker.value = '';
    if (!files.length) return;
    // Файл выбрали снова после перезагрузки — сопоставляем по имени и размеру.
    const rest = [];
    for (const file of files) {
      const waiting = state.queue.find(
        (item) => item.status === 'need-file' && item.name === file.name && item.size === file.size,
      );
      if (waiting) {
        waiting.file = file;
        runItem(waiting);
      } else {
        rest.push(file);
      }
    }
    if (rest.length) addFiles(rest);
  });

  el.drop.addEventListener('dragover', (event) => {
    event.preventDefault();
    el.drop.classList.add('over');
  });
  el.drop.addEventListener('dragleave', () => el.drop.classList.remove('over'));
  el.drop.addEventListener('drop', (event) => {
    event.preventDefault();
    el.drop.classList.remove('over');
    const files = Array.from((event.dataTransfer && event.dataTransfer.files) || []);
    if (files.length) addFiles(files);
  });

  el.refresh.addEventListener('click', async () => {
    try { await loadFiles(); toast('Обновлено'); } catch (error) { toast(error.message); }
  });

  window.addEventListener('beforeunload', () => {
    for (const item of state.queue) {
      if (item.status === 'upload') item.status = 'need-file';
    }
    saveQueue();
  });

  /* ------------------------------------------------------------ запуск */
  function applyScope() {
    if (!filesToken) return;
    // Личная страница: она кидает файлы владельцу, а не Немусе.
    el.hUpload.textContent = 'Кинуть владельцу';
    el.hintUpload.textContent =
      'Файл идёт напрямую на его компьютер, поэтому размер любой — 4 ГБ и больше. ' +
      'Загрузка идёт кусками: если сеть оборвётся или закроешь вкладку, выбери тот же ' +
      'файл снова — она продолжится с того же места.';
    el.hOutbox.textContent = 'Что я уже отправил';
    el.hintOutbox.textContent = 'Эти файлы ждут его на компьютере.';
    el.hIncoming.textContent = 'Мне от владельца';
    el.hintIncoming.textContent = 'Файлы, которые он оставил для меня. Скачивание с докачкой.';
    el.gate.hidden = true;
    const chats = $('chats-link');
    if (chats) chats.hidden = true;
  }

  async function resolveUser() {
    if (filesToken) { state.user = 0; return; }
    const fromQuery = Number(query.get('user') || 0);
    if (fromQuery > 0) { state.user = fromQuery; return; }
    const saved = Number(localStorage.getItem(USER_KEY) || 0);
    if (saved > 0) { state.user = saved; return; }
    const data = await api('/api/admin/chats');
    const chats = data.chats || [];
    state.user = chats.length ? Number(chats[0].id) : 0;
  }

  async function boot() {
    applyScope();
    await resolveUser();
    if (!state.user && !filesToken) {
      toast('Нет папок пользователей в data/users — загружать некуда.');
      return;
    }
    if (state.user) localStorage.setItem(USER_KEY, String(state.user));
    if (adminKey && !filesToken) {
      try {
        await api('/api/admin/session', {
          method: 'POST',
          body: JSON.stringify({ key: adminKey, initData: (tg && tg.initData) || '' }),
        });
      } catch (_) { /* ключ проверится на первом запросе файлов */ }
    }
    if ((query.get('key') || query.get('u')) && history.replaceState) {
      // Ключи не должны оставаться в адресной строке и истории браузера.
      query.delete('key');
      query.delete('u');
      const tail = query.toString();
      history.replaceState(null, '', location.pathname + (tail ? '?' + tail : ''));
    }
    await loadFiles();
  }

  restoreQueue();
  boot().catch((error) => {
    if (error.status === 403) {
      toast(filesToken ? error.message : 'Нужен админский ключ.');
      return;
    }
    toast(error.message);
  });
})();
