'use strict';

/**
 * Регрессии чата Minecraft 1.19+/26.x:
 * - ник берётся из networkName, а не угадывается по тексту;
 * - сырой мост срабатывает даже если встроенный обработчик mineflayer
 *   бросает исключение (на 26.x у него нет chatFormattingById);
 * - !auth через сырой пакет действительно подтверждает хозяина;
 * - дубли из двух путей (chat + raw) отбрасываются.
 */

const assert = require('assert');
const { EventEmitter } = require('events');
const worker = require('./worker');

const messages = [];

function makeBot() {
  return {
    username: 'Nemusya',
    players: { Assembly_1: { username: 'Assembly_1' } },
    entity: { position: { x: 0, y: 64, z: 0 } },
    chat: (text) => messages.push(String(text)),
  };
}

function emitPlayerChat(client, sender, text) {
  try {
    client.emit('playerChat', {
      senderName: JSON.stringify({ text: sender }),
      plainMessage: text,
    });
  } catch (_err) {
    // встроенный обработчик mineflayer специально бросает исключение
  }
}

function main() {
  const bot = makeBot();
  worker.setBot(bot);
  worker.setServer({
    host: '127.0.0.1',
    port: 25565,
    username: 'Nemusya',
  });
  worker.config.command_players = ['Assembly_1'];
  worker.config.command_secret = 'test-owner-code';
  worker.config.auth_ttl_minutes = 60;
  worker.config.canned_chat = false;
  worker.clearAuth('test');

  // --- разбор компонентов и ников -------------------------------------
  assert.strictEqual(
    worker.componentText('{"text":"hi","extra":[{"text":"!"}]}'),
    'hi!'
  );
  assert.strictEqual(
    worker.componentText({ type: 'compound', value: { text: 'yo' } }),
    'yo'
  );
  assert.strictEqual(worker.nameFromComponent(bot, 'Assembly_1'), 'Assembly_1');
  assert.strictEqual(
    worker.nameFromComponent(bot, '{"text":"Assembly_1"}'),
    'Assembly_1'
  );
  assert.strictEqual(worker.nameFromComponent(bot, 'случайный текст'), '');

  assert.deepStrictEqual(
    worker.parsePrefixedChat(bot, '<Assembly_1> привет'),
    { name: 'Assembly_1', text: 'привет' }
  );
  assert.strictEqual(
    worker.parsePrefixedChat(bot, 'Server: перезапуск'),
    null,
    'системная строка принята за игрока'
  );

  assert.strictEqual(
    worker.cleanMotd({ text: 'Кик', extra: [{ text: ' причина' }] }),
    'Кик причина'
  );
  assert.notStrictEqual(worker.cleanMotd({ text: 'x' }), '[object Object]');

  // --- сырой мост должен опережать падающий обработчик ----------------
  const client = new EventEmitter();
  client.on('playerChat', () => {
    throw new Error('mineflayer: chatFormattingById is undefined');
  });
  client.on('systemChat', () => {
    throw new Error('mineflayer: system chat broken');
  });
  bot._client = client;
  worker.attachRawChatBridge(bot);

  emitPlayerChat(client, 'Assembly_1', '!auth test-owner-code');
  assert.ok(
    messages.some((text) => text.includes('Код принят')),
    'сырой !auth не подтвердил хозяина'
  );
  assert.ok(
    worker.isAuthenticated('Assembly_1'),
    'хозяин не авторизован после сырого !auth'
  );

  // --- дедупликация двух путей ---------------------------------------
  assert.strictEqual(
    worker.dispatchPlayerChat(bot, 'Assembly_1', 'уникальный текст', 'chat'),
    true
  );
  assert.strictEqual(
    worker.dispatchPlayerChat(bot, 'Assembly_1', 'уникальный текст', 'raw'),
    false,
    'дубль сообщения не отброшен'
  );

  // Пакет без networkName не должен превращаться в чат «последнего слова».
  const before = messages.length;
  try {
    client.emit('playerChat', { plainMessage: '!auth test-owner-code' });
  } catch (_err) {
    // ожидаемо
  }
  assert.strictEqual(
    messages.length,
    before,
    'пакет без ника вызвал ответ в чат'
  );

  console.log('CHAT_OK');
  process.exit(0);
}

try {
  main();
} catch (err) {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
}
