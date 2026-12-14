(() => {
  const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
  if (tg) {
    try { tg.ready(); tg.expand(); } catch (_) {}
  }

  const darkMq = window.matchMedia('(prefers-color-scheme: dark)');
  const applyTheme = () => { document.documentElement.dataset.theme = (tg && tg.colorScheme) || (darkMq.matches ? 'dark' : 'light'); };
  applyTheme();
  darkMq.addEventListener('change', applyTheme);

  const REACTIONS = ['❤️','👍','🔥','🎉','😂','😢','🤔','😮','💔','👏','🤗','😍'];
  const query = new URLSearchParams(location.search);
  const adminKey = (query.get('key') || sessionStorage.getItem('nemus_admin_key') || '').trim();
  if (adminKey) sessionStorage.setItem('nemus_admin_key', adminKey);
  const $ = (id) => document.getElementById(id);
  const el = {
    list: $('chat-list'), search: $('search'), messages: $('messages'),
    headAva: $('head-ava'), headName: $('head-name'), headSub: $('head-sub'),
    composer: $('composer-wrap'), input: $('input'), send: $('send'),
    replyBanner: $('reply-banner'), replyText: $('reply-text'), replyCancel: $('reply-cancel'),
    editBanner: $('edit-banner'), editText: $('edit-text'), editCancel: $('edit-cancel'),
    ctx: $('ctx'), ctxReacts: $('ctx-reacts'), ctxReply: $('ctx-reply'),
    ctxEdit: $('ctx-edit'), ctxDelete: $('ctx-delete'),
    lightbox: $('lightbox'), lightboxImg: $('lightbox-img'),
    drawer: $('drawer'), notes: $('notes'), notesSave: $('notes-save'),
    notesCancel: $('notes-cancel'), drawerClose: $('drawer-close'),
    notesBtn: $('notes-btn'), refreshBtn: $('refresh-btn'), back: $('back'),
    contextsBtn: $('contexts-btn'), contextsDrawer: $('contexts-drawer'),
    contextsList: $('contexts-list'), contextsClose: $('contexts-close'),
    viewBanner: $('view-banner'), viewText: $('view-text'), viewClose: $('view-close'),
    toast: $('toast'), jump: $('jump'),
  };

  const state = {
    chats: [], active: null, messages: [], notes: '', user: {}, contexts: [],
    replyTo: null, editing: null, ctxMessage: null, timer: null,
    polling: false, chatsSig: '', chatSig: '', viewing: null, viewMessages: [],
  };

  // Опрос, а не push: сервер не держит WebSocket. Запрос обязан иметь жёсткий
  // таймаут, иначе один зависший fetch навсегда остановит обновление чата.
  const POLL_INTERVAL = 2000;
  const API_TIMEOUT = 10000;

  function withKey(url) {
    if (!url || !adminKey || /[?&]key=/.test(url)) return url;
    return url + (url.includes('?') ? '&' : '?') + 'key=' + encodeURIComponent(adminKey);
  }

  function headers() {
    const h = { 'Content-Type': 'application/json' };
    if (tg && tg.initData) h['X-Telegram-Init-Data'] = tg.initData;
    if (adminKey) h['X-Nemus-Admin-Key'] = adminKey;
    return h;
  }

  async function api(path, options = {}) {
    const timeout = options.timeout ?? API_TIMEOUT;
    const fetchOptions = { ...options };
    delete fetchOptions.timeout;
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), timeout);
    let response;
    try {
      response = await fetch(path, {
        headers: headers(), ...fetchOptions, signal: controller.signal,
      });
    } catch (error) {
      if (error && error.name === 'AbortError') {
        throw new Error('Сервер не ответил вовремя');
      }
      throw error;
    } finally {
      clearTimeout(timeoutId);
    }
    let data = null;
    try { data = await response.json(); } catch (_) {}
    if (!response.ok || (data && data.ok === false)) {
      throw new Error((data && (data.error || data.message)) || `Ошибка ${response.status}`);
    }
    return data || {};
  }

  let toastTimer = null;
  function toast(text) {
    el.toast.textContent = text;
    el.toast.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.toast.classList.remove('show'), 2600);
  }

  const esc = (value) => String(value ?? '');
  const initials = (name) => {
    const parts = esc(name).replace(/\(.*?\)/g, '').trim().split(/\s+/).filter(Boolean);
    return (parts[0]?.[0] || '?') + (parts[1]?.[0] || '');
  };
  const avatarColors = ['#e17076', '#faa774', '#a695e7', '#7bc862', '#6ec9cb', '#65aadd', '#ee7aae'];
  function escapeHtml(value) {
    return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
  }
  function renderRich(text) {
    let body = escapeHtml(text);
    const slots = [];
    body = body.replace(/```([^`]*?)```/gs, (_, code) => {
      slots.push('<pre><code>' + code.replace(/^\n|\n$/g, '') + '</code></pre>');
      return '\u0000' + (slots.length - 1) + '\u0000';
    });
    body = body.replace(/`([^`\n]+)`/g, (_, code) => {
      slots.push('<code>' + code + '</code>');
      return '\u0000' + (slots.length - 1) + '\u0000';
    });
    body = body.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
      '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    body = body.replace(/\*\*([^*\n]+)\*\*/g, '<b>$1</b>');
    body = body.replace(/~~([^~\n]+)~~/g, '<s>$1</s>');
    body = body.replace(/\|\|([^|\n]+)\|\|/g, '<span class="spoiler">$1</span>');
    body = body.replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>');
    body = body.replace(/\u0000(\d+)\u0000/g, (_, index) => slots[Number(index)] || '');
    return body;
  }
  function paintAvatar(node, name, url) {
    node.innerHTML = '';
    if (url) {
      const img = document.createElement('img');
      img.src = url; img.alt = '';
      img.onerror = () => { node.innerHTML = ''; node.textContent = initials(name); };
      node.appendChild(img);
      return;
    }
    let hash = 0;
    for (const ch of esc(name)) hash = (hash * 31 + ch.charCodeAt(0)) >>> 0;
    node.style.background = avatarColors[hash % avatarColors.length];
    node.textContent = initials(name);
  }

  const toDate = (ts) => new Date(ts < 1e12 ? ts * 1000 : ts);
  const sec = (ts) => (ts > 1e12 ? ts / 1000 : ts);

  function fmtTime(ts) {
    if (!ts) return '';
    const date = toDate(ts);
    if (Number.isNaN(date.getTime())) return '';
    return date.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' });
  }
  function fmtDay(ts) {
    const date = toDate(ts);
    if (Number.isNaN(date.getTime())) return '';
    const today = new Date();
    const same = date.toDateString() === today.toDateString();
    if (same) return 'Сегодня';
    const yesterday = new Date(today); yesterday.setDate(today.getDate() - 1);
    if (date.toDateString() === yesterday.toDateString()) return 'Вчера';
    return date.toLocaleDateString('ru-RU', { day: 'numeric', month: 'long', year: 'numeric' });
  }
  function fmtSide(ts) {
    if (!ts) return '';
    const date = toDate(ts);
    if (Number.isNaN(date.getTime())) return '';
    const today = new Date();
    if (date.toDateString() === today.toDateString()) return fmtTime(ts);
    return date.toLocaleDateString('ru-RU', { day: '2-digit', month: '2-digit' });
  }

  function renderSidebar() {
    const query = el.search.value.trim().toLowerCase();
    const items = state.chats.filter((chat) => !query
      || chat.name.toLowerCase().includes(query)
      || String(chat.id).includes(query)
      || (chat.username || '').toLowerCase().includes(query));
    el.list.innerHTML = '';
    if (!items.length) {
      const empty = document.createElement('div');
      empty.className = 'empty-list';
      empty.textContent = state.chats.length ? 'Ничего не найдено.' : 'Пока нет папок пользователей в data/users.';
      el.list.appendChild(empty);
      return;
    }
    for (const chat of items) {
      const button = document.createElement('button');
      button.className = 'chat-item' + (state.active === chat.id ? ' active' : '');
      button.dataset.id = chat.id;
      const ava = document.createElement('div');
      ava.className = 'avatar';
      paintAvatar(ava, chat.name, withKey(chat.avatar_url));
      const main = document.createElement('div');
      main.className = 'chat-main';
      const top = document.createElement('div');
      top.className = 'chat-top';
      const name = document.createElement('div');
      name.className = 'chat-name';
      name.textContent = chat.name;
      const time = document.createElement('div');
      time.className = 'chat-time';
      time.textContent = fmtSide(chat.last_ts);
      top.append(name, time);
      const sub = document.createElement('div');
      sub.className = 'chat-sub';
      const prefix = chat.last_text ? '' : 'Нет сообщений';
      sub.textContent = chat.last_text ? `${chat.last_text}` : prefix;
      const line = document.createElement('div');
      line.className = 'chat-line';
      line.append(sub);
      if (chat.unread) {
        const badge = document.createElement('span');
        badge.className = 'badge';
        badge.textContent = chat.unread > 99 ? '99+' : chat.unread;
        line.append(badge);
      }
      main.append(top, line);
      button.append(ava, main);
      button.addEventListener('click', () => openChat(chat.id));
      el.list.appendChild(button);
    }
  }

  function quoteFor(message) {
    if (!message.reply_to) return null;
    const target = state.messages.find((item) => item.id === message.reply_to);
    if (!target) return null;
    return target;
  }

  function renderMessages(scroll = true) {
    el.messages.innerHTML = '';
    if (!state.active) {
      el.messages.innerHTML = '<div class="empty-chat"><div>Выберите чат слева, чтобы прочитать переписку.</div></div>';
      return;
    }
    if (!state.messages.length) {
      el.messages.innerHTML = '<div class="empty-chat"><div>Здесь пока нет сообщений.</div></div>';
      return;
    }
    let lastDay = '';
    const list = state.messages;
    for (let idx = 0; idx < list.length; idx++) {
      const message = list[idx];
      const prev = list[idx - 1], next = list[idx + 1];
      const day = fmtDay(message.ts);
      const near = (a, b) => a && b && a.role === b.role && Math.abs(sec(b.ts) - sec(a.ts)) < 300 && fmtDay(a.ts) === fmtDay(b.ts);
      if (day && day !== lastDay) {
        lastDay = day;
        const label = document.createElement('div');
        label.className = 'day';
        label.textContent = day;
        el.messages.appendChild(label);
      }
      const row = document.createElement('div');
      row.className = 'msg-row ' + (message.role === 'assistant' ? 'out' : 'in')
        + (near(prev, message) ? ' cont' : '') + (near(message, next) ? '' : ' last');
      row.dataset.id = message.id;
      const msg = document.createElement('div');
      msg.className = 'msg';
      const bubble = document.createElement('div');
      bubble.className = 'bubble';
      bubble.dataset.id = message.id;

      const quote = quoteFor(message);
      if (quote) {
        const q = document.createElement('div');
        q.className = 'quote';
        const who = document.createElement('b');
        who.textContent = quote.role === 'assistant' ? 'Немуся' : 'Пользователь';
        q.appendChild(who);
        q.appendChild(document.createTextNode((quote.text || 'Вложение').slice(0, 240)));
        bubble.appendChild(q);
      }

      if (message.text) {
        const text = document.createElement('span');
        if (message.role === 'assistant') {
          text.innerHTML = renderRich(message.text);
        } else {
          text.textContent = message.text;
        }
        bubble.appendChild(text);
      }

      const media = message.files || [];
      const images = media.filter((file) => file.image || file.kind === 'image');
      const voices = media.filter((file) => file.kind === 'voice');
      const audios = media.filter((file) => file.kind === 'audio');
      const videos = media.filter((file) => file.kind === 'video');
      const animations = media.filter((file) => file.kind === 'animation');
      const videoNotes = media.filter((file) => file.kind === 'video_note');
      const known = new Set(['image', 'voice', 'audio', 'video', 'animation', 'video_note']);
      const docs = media.filter((file) => !known.has(file.kind) && !file.image);
      const fileName = (name) => String(name || '').replace(/^\d+_/, '');

      if (images.length) {
        const grid = document.createElement('div');
        grid.className = 'images';
        for (const file of images) {
          const img = document.createElement('img');
          img.src = withKey(file.url);
          img.alt = fileName(file.name);
          img.loading = 'lazy';
          img.addEventListener('click', (event) => {
            event.stopPropagation();
            el.lightboxImg.src = withKey(file.url);
            el.lightbox.classList.add('show');
          });
          grid.appendChild(img);
        }
        bubble.appendChild(grid);
      }

      if (voices.length || audios.length) {
        const box = document.createElement('div');
        box.className = 'audio-list';
        for (const file of [...voices, ...audios]) {
          const row = document.createElement('div');
          row.className = 'audio-item';
          const head = document.createElement('div');
          head.className = 'audio-head';
          const icon = document.createElement('span');
          icon.textContent = file.kind === 'voice' ? '🎤' : '🎵';
          const label = document.createElement('span');
          label.textContent = file.kind === 'voice' ? 'Голосовое' : fileName(file.name);
          const audio = document.createElement('audio');
          audio.controls = true;
          audio.preload = 'metadata';
          audio.src = withKey(file.url);
          head.append(icon, label);
          row.append(head, audio);
          box.appendChild(row);
        }
        bubble.appendChild(box);
      }

      for (const file of [...videoNotes, ...videos, ...animations]) {
        const video = document.createElement('video');
        video.className = file.kind === 'video_note' ? 'video-note'
          : (file.kind === 'animation' ? 'media-video animation' : 'media-video');
        video.src = withKey(file.url);
        video.controls = file.kind !== 'animation';
        video.playsInline = true;
        video.preload = 'metadata';
        if (file.kind === 'animation') {
          video.autoplay = true; video.loop = true; video.muted = true;
        }
        bubble.appendChild(video);
      }

      if (docs.length) {
        const files = document.createElement('div');
        files.className = 'files';
        for (const file of docs) {
          const link = document.createElement('a');
          link.className = 'file';
          link.href = withKey(file.url);
          link.download = fileName(file.name);
          const icon = document.createElement('span');
          icon.className = 'file-ico';
          icon.textContent = '📎';
          const label = document.createElement('span');
          label.className = 'file-name';
          label.textContent = fileName(file.name);
          link.append(icon, label);
          files.appendChild(link);
        }
        bubble.appendChild(files);
      }

      const meta = document.createElement('span');
      meta.className = 'msg-time';
      meta.textContent = fmtTime(message.ts) + (message.edited_at ? ' · изм.' : '');
      bubble.append(meta);

      if (message.feedback) {
        const feedback = document.createElement('span');
        feedback.className = 'feedback';
        feedback.title = 'Реакция пользователя на этот ответ';
        feedback.textContent = message.feedback;
        bubble.appendChild(feedback);
      }

      if (message.reactions && message.reactions.length) {
        const reactions = document.createElement('div');
        reactions.className = 'reactions';
        for (const emoji of message.reactions) {
          const chip = document.createElement('button');
          chip.className = 'reaction';
          chip.textContent = emoji;
          chip.title = 'Снять реакцию';
          chip.addEventListener('click', (event) => {
            event.stopPropagation();
            toggleReaction(message, emoji);
          });
          reactions.appendChild(chip);
        }
        bubble.appendChild(reactions);
      }

      bindLongPress(bubble, message);
      msg.appendChild(bubble);
      const tools = document.createElement('div');
      tools.className = 'tools';
      const tool = (label, title, fn) => {
        const b = document.createElement('button');
        b.type = 'button'; b.textContent = label; b.title = title; b.setAttribute('aria-label', title);
        b.addEventListener('click', (event) => { event.stopPropagation(); fn(b); });
        return b;
      };
      tools.append(
        tool('↩', 'Ответить', () => startReply(message)),
        tool('⋯', 'Реакция и другие действия', (b) => { const r = b.getBoundingClientRect(); showContext(message, r.left, r.bottom + 4); }),
      );
      if (message.role === 'assistant') row.append(tools, msg); else row.append(msg, tools);
      el.messages.appendChild(row);
    }
    if (scroll) el.messages.scrollTop = el.messages.scrollHeight;
  }

  function startReply(message) {
    state.replyTo = message.id;
    state.editing = null;
    hideContext();
    updateBanners();
    el.input.focus();
  }

  function bindLongPress(node, message) {
    let timer = null, fired = false;
    const touch = window.matchMedia('(hover: none)').matches;
    node.addEventListener('contextmenu', (event) => {
      event.preventDefault();
      showContext(message, event.clientX, event.clientY);
    });
    node.addEventListener('pointerdown', (event) => {
      if (event.pointerType === 'mouse') return; // на десктопе — правый клик и кнопка ⋯
      const x = event.clientX, y = event.clientY;
      timer = setTimeout(() => { fired = true; showContext(message, x, y); }, 480);
    });
    const cancel = () => { clearTimeout(timer); timer = null; };
    node.addEventListener('pointerup', cancel);
    node.addEventListener('pointermove', (event) => {
      if (timer && (Math.abs(event.movementX) > 4 || Math.abs(event.movementY) > 4)) cancel();
    });
    node.addEventListener('pointercancel', cancel);
    node.addEventListener('pointerleave', cancel);
    // Тап по сообщению на телефоне открывает меню; ссылки и картинки работают как раньше.
    node.addEventListener('click', (event) => {
      if (fired) { fired = false; event.stopPropagation(); return; }
      if (!touch || window.getSelection().toString() || event.target.closest('a, img, button, audio, video')) return;
      event.stopPropagation();
      showContext(message, event.clientX, event.clientY);
    });
  }

  function showContext(message, x, y) {
    state.ctxMessage = message;
    el.ctxReacts.innerHTML = '';
    for (const emoji of REACTIONS) {
      const button = document.createElement('button');
      button.textContent = emoji;
      button.title = message.reactions?.includes(emoji) ? 'Снять реакцию' : 'Поставить реакцию';
      button.addEventListener('click', () => toggleReaction(message, emoji));
      el.ctxReacts.appendChild(button);
    }
    el.ctxEdit.disabled = message.role !== 'assistant';
    el.ctxDelete.dataset.armed = '';
    el.ctxDelete.querySelector('span').textContent = 'Удалить';
    el.ctx.classList.add('show');
    const width = el.ctx.offsetWidth, height = el.ctx.offsetHeight;
    const left = Math.max(8, Math.min(x, window.innerWidth - width - 10));
    const top = Math.max(8, Math.min(y, window.innerHeight - height - 10));
    el.ctx.style.left = left + 'px';
    el.ctx.style.top = top + 'px';
  }
  function hideContext() { el.ctx.classList.remove('show'); state.ctxMessage = null; }

  async function toggleReaction(message, emoji) {
    hideContext();
    try {
      const result = await api('/api/admin/react', {
        method: 'POST',
        body: JSON.stringify({ user: state.active, id: message.id, emoji }),
      });
      message.reactions = result.reactions || [];
      renderMessages(false);
    } catch (error) { toast(error.message); }
  }

  function updateBanners() {
    el.replyBanner.classList.toggle('show', !!state.replyTo);
    el.editBanner.classList.toggle('show', !!state.editing);
    if (state.replyTo) {
      const source = state.messages.find((item) => item.id === state.replyTo);
      el.replyText.innerHTML = '';
      const who = document.createElement('b');
      who.textContent = (source?.role === 'assistant' ? 'Немуся' : 'Пользователь') + ': ';
      el.replyText.append(who, document.createTextNode(source?.text?.slice(0, 160) || ''));
    }
    if (state.editing) {
      el.editText.textContent = 'Редактирование сообщения Немуси';
    }
    el.input.placeholder = state.editing ? 'Новый текст сообщения…' : 'Написать от имени Немуси…';
  }

  function clearReply() { state.replyTo = null; updateBanners(); }
  function clearEdit() {
    state.editing = null;
    el.input.value = '';
    autosize();
    updateBanners();
  }

  function autosize() {
    el.input.style.height = 'auto';
    el.input.style.height = Math.min(el.input.scrollHeight, 160) + 'px';
  }

  async function sendMessage() {
    const text = el.input.value.trim();
    if (!text || !state.active) return;
    el.send.disabled = true;
    try {
      if (state.editing) {
        const result = await api('/api/admin/edit', {
          method: 'POST',
          body: JSON.stringify({ user: state.active, id: state.editing, text }),
        });
        const index = state.messages.findIndex((item) => item.id === state.editing);
        if (index >= 0) state.messages[index] = result.message;
        clearEdit();
        renderMessages(false);
        toast('Сообщение изменено');
      } else {
        const result = await api('/api/admin/send', {
          method: 'POST',
          body: JSON.stringify({ user: state.active, text, reply_to: state.replyTo }),
        });
        state.messages.push(result.message);
        el.input.value = '';
        autosize();
        clearReply();
        renderMessages(true);
        refreshChats();
      }
    } catch (error) {
      toast(error.message);
    } finally {
      el.send.disabled = false;
      el.input.focus();
    }
  }

  async function deleteMessage(message) {
    hideContext();
    try {
      await api('/api/admin/delete', {
        method: 'POST',
        body: JSON.stringify({ user: state.active, id: message.id }),
      });
      state.messages = state.messages.filter((item) => item.id !== message.id);
      if (state.replyTo === message.id) clearReply();
      if (state.editing === message.id) clearEdit();
      renderMessages(false);
      toast('Сообщение удалено');
      refreshChats();
    } catch (error) { toast(error.message); }
  }

  function updateHeader() {
    if (!state.active) return;
    const user = state.user || {};
    el.headName.textContent = user.name || ('ID ' + state.active);
    el.headSub.textContent = [
      user.username ? '@' + user.username : '',
      'ID ' + state.active,
    ].filter(Boolean).join(' · ');
    paintAvatar(el.headAva, user.name, withKey(user.avatar_url));
  }

  async function openChat(userId, push = true) {
    if (!userId) return;
    closeViewer(false);
    state.active = Number(userId);
    state.user = {};
    state.chatSig = '';
    state.replyTo = null;
    state.editing = null;
    el.input.value = '';
    autosize();
    updateBanners();
    document.body.classList.add('chat-open');
    if (push && history.replaceState) {
      const url = new URL(location.href);
      url.searchParams.set('user', state.active);
      history.replaceState(null, '', url.pathname + url.search);
    }
    el.messages.innerHTML = '<div class="empty-chat">Загружаю переписку…</div>';
    try {
      const data = await api('/api/admin/chat?user=' + state.active);
      if (state.active !== Number(userId)) return;
      state.messages = data.messages || [];
      state.notes = data.notes || '';
      state.user = data.user || {};
      state.chatSig = chatSignature(data);
      updateHeader();
      el.composer.hidden = false;
      renderMessages(true);
      renderSidebar();
      startPolling();
    } catch (error) {
      el.messages.innerHTML = '';
      const box = document.createElement('div');
      box.className = 'empty-chat';
      box.textContent = error.message;
      el.messages.appendChild(box);
      toast(error.message);
    }
  }

  function chatSignature(data) {
    return JSON.stringify([data.messages || [], data.notes || '', data.user || {}]);
  }

  async function refreshCurrent(scroll = false) {
    if (!state.active || state.viewing) return;
    try {
      const data = await api('/api/admin/chat?user=' + state.active);
      const signature = chatSignature(data);
      if (signature === state.chatSig) return;
      state.chatSig = signature;
      // Не дёргаем историю, если пользователь читает старые сообщения.
      const wasNearBottom = el.messages.scrollHeight - el.messages.scrollTop
        - el.messages.clientHeight < 40;
      const keepTop = el.messages.scrollTop;
      state.messages = data.messages || [];
      state.notes = data.notes || '';
      state.user = data.user || {};
      updateHeader();
      renderMessages(scroll || wasNearBottom);
      if (!scroll && !wasNearBottom) el.messages.scrollTop = keepTop;
    } catch (_) { /* тихо: следующий опрос повторит */ }
  }

  async function refreshChats() {
    try {
      const data = await api('/api/admin/chats');
      const next = data.chats || [];
      const signature = JSON.stringify(next);
      if (signature === state.chatsSig) return;
      state.chats = next;
      state.chatsSig = signature;
      const top = el.list.scrollTop;
      renderSidebar();
      el.list.scrollTop = top;
    } catch (error) {
      if (state.chats.length) return;
      el.list.innerHTML = '';
      const box = document.createElement('div');
      box.className = 'empty-list';
      box.textContent = error.message;
      el.list.appendChild(box);
    }
  }

  async function pollOnce() {
    if (state.polling) return; // список чатов обновляем и без открытого чата
    if (document.hidden || el.ctx.classList.contains('show')) return;
    state.polling = true;
    try {
      await refreshChats();
      await refreshCurrent(false);
    } finally {
      state.polling = false;
    }
  }

  function startPolling() {
    clearInterval(state.timer);
    state.timer = setInterval(pollOnce, POLL_INTERVAL);
  }

  function renderContexts() {
    if (!state.contexts.length) {
      el.contextsList.innerHTML = '<div class="empty-list">У этого пользователя пока нет контекстов.</div>';
      return;
    }
    el.contextsList.innerHTML = state.contexts.map((item) => {
      const date = item.updated_at ? new Date(item.updated_at) : null;
      const when = date && !Number.isNaN(date.getTime())
        ? date.toLocaleString('ru-RU', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' })
        : '';
      return '<article class="ctx-card' + (item.active ? ' active' : '') + '">'
        + '<div class="ctx-card-main"><b>#' + item.id + '</b><span>'
        + item.messages + ' сообщ.' + (when ? ' · ' + when : '') + '</span></div>'
        + (item.active ? '<span class="ctx-badge">открыт</span>' : '')
        + '<div class="ctx-actions">'
        + '<button class="ctx-view" data-id="' + item.id + '">Открыть</button>'
        + '<button class="ctx-del" data-id="' + item.id + '">Удалить</button>'
        + '</div>'
        + '</article>';
    }).join('');
  }

  function renderViewer() {
    el.messages.innerHTML = '';
    const list = state.viewMessages;
    if (!list.length) {
      el.messages.innerHTML = '<div class="empty-chat"><div>В этом контексте нет реплик.</div></div>';
      return;
    }
    for (const message of list) {
      const row = document.createElement('div');
      row.className = 'msg-row ' + (message.role === 'assistant' ? 'out' : 'in') + ' last';
      const msg = document.createElement('div');
      msg.className = 'msg';
      const bubble = document.createElement('div');
      bubble.className = 'bubble';
      const text = document.createElement('span');
      if (message.role === 'assistant') text.innerHTML = renderRich(message.text);
      else text.textContent = message.text;
      bubble.appendChild(text);
      msg.appendChild(bubble);
      row.appendChild(msg);
      el.messages.appendChild(row);
    }
  }

  async function viewContext(contextId) {
    if (!state.active) return toast('Сначала выберите чат');
    try {
      const data = await api(
        '/api/admin/context?user=' + state.active + '&id=' + contextId,
        { timeout: 20000 },
      );
      state.viewing = Number(contextId);
      state.viewMessages = data.messages || [];
      el.contextsDrawer.classList.remove('show');
      el.composer.hidden = true;
      hideContext();
      el.viewText.textContent = 'Контекст #' + contextId + ' · '
        + state.viewMessages.length + ' реплик · только чтение';
      el.viewBanner.classList.add('show');
      renderViewer();
      el.messages.scrollTop = el.messages.scrollHeight;
    } catch (error) { toast(error.message); }
  }

  function closeViewer(restore = true) {
    if (!state.viewing) return;
    state.viewing = null;
    state.viewMessages = [];
    el.viewBanner.classList.remove('show');
    if (!restore) return;
    el.composer.hidden = false;
    refreshCurrent(true);
  }

  async function openContexts() {
    if (!state.active) return toast('Сначала выберите чат');
    try {
      const data = await api('/api/admin/contexts?user=' + state.active);
      state.contexts = data.contexts || [];
    } catch (error) { return toast(error.message); }
    renderContexts();
    el.drawer.classList.remove('show');
    el.contextsDrawer.classList.add('show');
  }

  async function deleteContext(contextId) {
    if (!state.active) return;
    if (!window.confirm('Удалить контекст #' + contextId + ' вместе с сообщениями?')) return;
    try {
      await api('/api/admin/context/delete', {
        method: 'POST',
        timeout: 30000,
        body: JSON.stringify({ user: state.active, id: contextId }),
      });
      toast('Контекст #' + contextId + ' удалён');
      if (state.viewing === Number(contextId)) closeViewer(true);
      await openContexts();
      await refreshCurrent(true);
      await refreshChats();
    } catch (error) { toast(error.message); }
  }

  async function saveNotes() {
    if (!state.active) return;
    try {
      await api('/api/admin/notes', {
        method: 'POST',
        body: JSON.stringify({ user: state.active, text: el.notes.value }),
      });
      state.notes = el.notes.value;
      el.drawer.classList.remove('show');
      toast('notes.md сохранён');
    } catch (error) { toast(error.message); }
  }

  /* --------------------------------------------------------- события */
  el.search.addEventListener('input', renderSidebar);
  el.send.addEventListener('click', sendMessage);
  el.input.addEventListener('input', autosize);
  el.input.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      sendMessage();
    }
  });
  el.input.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      if (state.editing) clearEdit(); else if (state.replyTo) clearReply();
    } else if (event.key === 'ArrowUp' && !el.input.value && !state.editing) {
      const last = [...state.messages].reverse().find((m) => m.role === 'assistant' && m.text);
      if (!last) return;
      event.preventDefault();
      state.editing = last.id; state.replyTo = null;
      el.input.value = last.text;
      updateBanners(); autosize();
    }
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === '/' && !/INPUT|TEXTAREA/.test(document.activeElement.tagName)) {
      event.preventDefault(); el.search.focus();
    }
  });
  el.jump.addEventListener('click', () => el.messages.scrollTo({ top: el.messages.scrollHeight, behavior: 'smooth' }));
  el.replyCancel.addEventListener('click', clearReply);
  el.editCancel.addEventListener('click', clearEdit);
  el.ctxReply.addEventListener('click', () => {
    if (!state.ctxMessage) return;
    state.replyTo = state.ctxMessage.id;
    state.editing = null;
    hideContext();
    updateBanners();
    el.input.focus();
  });
  el.ctxEdit.addEventListener('click', () => {
    if (!state.ctxMessage || state.ctxMessage.role !== 'assistant') return;
    state.editing = state.ctxMessage.id;
    state.replyTo = null;
    el.input.value = state.ctxMessage.text;
    hideContext();
    updateBanners();
    autosize();
    el.input.focus();
  });
  el.ctxDelete.addEventListener('click', () => {
    if (!state.ctxMessage) return;
    if (el.ctxDelete.dataset.armed !== '1') {
      el.ctxDelete.dataset.armed = '1';
      el.ctxDelete.querySelector('span').textContent = 'Нажмите ещё раз, чтобы удалить';
      return;
    }
    deleteMessage(state.ctxMessage);
  });
  document.addEventListener('click', (event) => {
    if (!el.ctx.contains(event.target)) hideContext();
  });
  window.addEventListener('resize', hideContext);
  el.messages.addEventListener('scroll', () => {
    hideContext();
    const gap = el.messages.scrollHeight - el.messages.scrollTop - el.messages.clientHeight;
    el.jump.classList.toggle('show', gap > 240);
  }, { passive: true });

  el.lightbox.addEventListener('click', () => el.lightbox.classList.remove('show'));
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      hideContext();
      el.lightbox.classList.remove('show');
      el.drawer.classList.remove('show');
      el.contextsDrawer.classList.remove('show');
    }
  });

  el.contextsBtn.addEventListener('click', openContexts);
  el.contextsClose.addEventListener('click', () => el.contextsDrawer.classList.remove('show'));
  el.contextsList.addEventListener('click', (event) => {
    const remove = event.target.closest('.ctx-del');
    if (remove) { deleteContext(Number(remove.dataset.id)); return; }
    const open = event.target.closest('.ctx-view');
    if (open) viewContext(Number(open.dataset.id));
  });
  el.viewClose.addEventListener('click', () => closeViewer(true));
  el.notesBtn.addEventListener('click', async () => {
    if (!state.active) return toast('Сначала выберите чат');
    try {
      const data = await api('/api/admin/chat?user=' + state.active);
      state.notes = data.notes || '';
    } catch (error) { return toast(error.message); }
    el.notes.value = state.notes;
    el.contextsDrawer.classList.remove('show');
    el.drawer.classList.add('show');
    el.notes.focus();
  });
  el.notesSave.addEventListener('click', saveNotes);
  el.notesCancel.addEventListener('click', () => el.drawer.classList.remove('show'));
  el.drawerClose.addEventListener('click', () => el.drawer.classList.remove('show'));
  el.refreshBtn.addEventListener('click', async () => {
    await refreshChats();
    await refreshCurrent(true);
    toast('Обновлено');
  });
  el.back.addEventListener('click', () => document.body.classList.remove('chat-open'));
  // Браузер замораживает таймеры в фоновой вкладке — обновляем сразу при возврате.
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) pollOnce();
  });

  async function ensureSession() {
    if (!adminKey && (!tg || !tg.initData)) return;
    try {
      await api('/api/admin/session', {
        method: 'POST',
        body: JSON.stringify(adminKey ? { key: adminKey } : {}),
      });
      // Ключ уже сохранён в sessionStorage — убираем его из адресной строки,
      // чтобы он не оставался в истории браузера и закладках.
      if (query.get('key') && history.replaceState) {
        query.delete('key');
        const tail = query.toString();
        history.replaceState(null, '', location.pathname + (tail ? '?' + tail : ''));
      }
    } catch (error) {
      toast(error.message);
    }
  }

  (async () => {
    await ensureSession();
    await refreshChats();
    startPolling();
    const desktop = window.innerWidth > 820;
    const initial = Number(query.get('user'))
      || (desktop && state.chats[0] ? state.chats[0].id : 0);
    if (initial) openChat(initial, false);
  })();
})();
