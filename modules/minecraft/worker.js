'use strict';

/**
 * Minecraft LAN worker for Nemusya.
 *
 * Protocol: one JSON object per line on stdin/stdout.
 * Local worlds opened with "Open to LAN" are discovered by Minecraft's
 * multicast announcement on 224.0.2.60:4445; no account or launcher path is
 * needed, only host/port and offline-mode login.
 */

const dgram = require('dgram');
const fs = require('fs');
const path = require('path');
const readline = require('readline');
const crypto = require('crypto');
const { Vec3 } = require('vec3');

const LAST_SERVER_FILE = path.join(
  __dirname,
  '..',
  '..',
  'data',
  'mc_last_server.json'
);

// Upstream mineflayer stop at 26.1 (protocol 775). The fork below carries
// protocol 777 (Minecraft 26.3) data; keep the upstream require as a fallback
// so older installations still work.
let mineflayer;
try {
  mineflayer = require('@wp2508/mineflayer');
} catch (_err) {
  mineflayer = require('mineflayer');
}

// Version negotiation in the fork can hang before connect_allowed, so ask the
// server directly and pass the exact version to createBot.
let minecraftProtocol = null;
for (const moduleName of ['minecraft-protocol-fork', 'minecraft-protocol']) {
  try {
    minecraftProtocol = require(moduleName);
    break;
  } catch (_err) {
    // try the next candidate
  }
}

const { pathfinder, goals } = require('mineflayer-pathfinder');
const collectBlockModule = require('mineflayer-collectblock');
const { buildBlueprint, basisFromYaw } = require('./blueprint');
const { parseSchematicFile, blockToItem } = require('./schematic');

const collectBlockPlugin = collectBlockModule.plugin || collectBlockModule;

let bot = null;
let connecting = null;
let server = null;
let lastError = '';
let config = {};
// Смерть или кик не должны превращаться в «ушла с сервера». Различаем
// намеренный выход (mc_disconnect) и потерю соединения, после которой
// воркер сам возвращается в тот же мир.
let intentionalDisconnect = false;
let reconnectTimer = null;
let autoConnectTimer = null;
let reconnectAttempts = 0;
let stableTimer = null;
let autonomy = { token: 0, timer: null, label: '' };
// pathfinder goal может поставить тик «жизни» или инструмент. Если тик будет
// стирать чужую цель, «следуй за мной» превращается в стояние на месте.
let goalOwner = null;
let survival = {
  timer: null,
  busy: false,
  lastEat: 0,
  lastHelp: 0,
  lastFoodRequest: 0,
  lastNoFood: 0,
};
// Быстрый цикл безопасности: воздух/лава. Бот тонул, потому что бой и
// «жизнь» продолжали вести его под воду, а отдельного тика не было.
let safety = {
  timer: null,
  inWater: false,
  jumpWasSet: false,
  forwardWasSet: false,
  lastWarn: 0,
};
// Бой не должен ждать медленного LLM-цикла и 700-мс тика «жизни».
let combat = {
  timer: null,
  busy: false,
  target: null,
  approachTarget: null,
  retreatTo: null,
  lastAttack: 0,
  lastEquip: 0,
  lastRetreat: 0,
  lastLog: 0,
};
// Точка возрождения (кровать/спавн) — «дом», о котором спрашивает хозяин.
let home = null;
// Сессия хозяина: в offline-mode LAN ник можно подделать, поэтому при
// заданном command_secret команды требуют предварительного !auth.
// Храним не просто Set, а срок жизни: короткий обрыв связи не должен
// выкидывать хозяина, а смена мира/сервера — сбрасывает доступ.
let authenticatedPlayers = new Map();
let authScope = '';
//: сколько действует подтверждение хозяина, если в конфиге не задано иное
const DEFAULT_AUTH_TTL_MS = 60 * 60 * 1000;
//: через сколько секунд стабильной связи счётчик реконнектов обнуляется
const DEFAULT_STABLE_SECONDS = 60;
//: размер стака в Minecraft; «3 стака» — это 192 предмета, а не 3.
const STACK_SIZE = 64;
// «Жизнь» в игре: осматриваться, отвечать в чат. Бой и еда живут в своих
// быстрых циклах, чтобы враг не снимал 20 сердец, пока бот «думает».
let life = {
  timer: null,
  target: null,
  follow: null,
  followGoalFor: null,
  threat: null,
  ticking: false,
  busy: false,
  retreating: false,
  lastLook: 0,
  lastCombat: 0,
  lastChat: 0,
  lastHitChat: 0,
  lastAttack: 0,
  lastRoam: 0,
  paused: false,
};
const RETREAT_MOBS = new Set(['creeper', 'warden']);
const HOSTILE_MOBS = new Set([
  'zombie', 'zombie_villager', 'husk', 'drowned', 'skeleton', 'stray',
  'wither_skeleton', 'creeper', 'spider', 'cave_spider', 'enderman', 'witch',
  'slime', 'magma_cube', 'blaze', 'ghast', 'zombified_piglin',
  'piglin_brute', 'ravager', 'vindicator', 'evoker', 'pillager',
  'silverfish', 'shulker', 'guardian', 'elder_guardian', 'phantom', 'vex',
  'polar_bear', 'warden',
]);
const CHAT_REPLIES = [
  'Привет! Я на связи.',
  'Слышу тебя, я здесь.',
  'Сейчас посмотрю, что тут у нас.',
  'Да, я тут. Что случилось?',
  'Не беспокойся, я присмотрю за этим местом.',
];

function send(payload) {
  process.stdout.write(JSON.stringify(payload) + '\n');
}

function emit(name, data) {
  send({ jsonrpc: '2.0', method: 'event', params: { name, data: data || {} } });
}

function log(text) {
  send({ jsonrpc: '2.0', method: 'log', params: { text: String(text) } });
}

// Сторонние библиотеки не должны писать в stdout: это канал JSON-RPC.
console.log = (...args) => log(args.map((item) => String(item)).join(' '));
console.warn = console.log;
console.error = console.log;

/**
 * Короткое подтверждение в игровой чат в начале задачи. Хозяин должен
 * видеть, что команда принята, а не гадать, услышали его или нет.
 */
function acknowledge(text) {
  if (!bot || typeof bot.chat !== 'function') return;
  const line = String(text || '').trim();
  if (!line) return;
  try {
    bot.chat(line.slice(0, 240));
    life.lastChat = Date.now();
  } catch (_err) {
    // чат мог закрыться
  }
}

function reply(id, result) {
  send({ jsonrpc: '2.0', id, result });
}

function fail(id, message) {
  reply(id, { ok: false, content: String(message || 'ошибка') });
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/** Ждёт промис не дольше ms, иначе возвращает fallback. */
async function settleWithin(promise, ms, fallback) {
  promise.catch(() => {});
  return Promise.race([promise, sleep(ms).then(() => fallback)]);
}

// --- единственный воркер Minecraft на все ядра -------------------------
// Два ядра (GUI и headless-автозапуск) поднимали по воркеру, оба входили
// как Nemusya и выкидывали друг друга каждые ~2 секунды. Блокировка не
// даёт второму воркеру даже начать подключение.
const WORKER_LOCK_FILE = path.join(
  __dirname,
  '..',
  '..',
  'data',
  'mc_worker.lock'
);
const WORKER_LOCK_WAIT_MS = 20000;
const WORKER_LOCK_HEARTBEAT_MS = 15000;
const WORKER_LOCK_STALE_MS = 60000;

let workerLockOwned = false;
let workerLockTimer = null;

function processAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    // EPERM значит «процесс есть, но не наш» — это не повод ломать замок.
    return Boolean(err && err.code === 'EPERM');
  }
}

function readWorkerLock() {
  try {
    const data = JSON.parse(fs.readFileSync(WORKER_LOCK_FILE, 'utf8'));
    const stat = fs.statSync(WORKER_LOCK_FILE);
    return { data, mtime: stat.mtimeMs };
  } catch (_err) {
    return null;
  }
}

function workerLockStale(info) {
  if (!info || !info.data) return true;
  const pid = Number(info.data.pid) || 0;
  if (!pid || pid === process.pid) return true;
  if (!processAlive(pid)) return true;
  return Date.now() - Number(info.mtime || 0) > WORKER_LOCK_STALE_MS;
}

function removeStaleWorkerLock(info) {
  try {
    const again = readWorkerLock();
    // Файл могли уже перезаписать свежим владельцем.
    if (again && again.data && info && again.data.pid === info.data.pid) {
      fs.unlinkSync(WORKER_LOCK_FILE);
    }
  } catch (_err) {
    // уже удалён
  }
}

function startWorkerHeartbeat() {
  if (workerLockTimer) return;
  workerLockTimer = setInterval(() => {
    try {
      const now = new Date();
      fs.utimesSync(WORKER_LOCK_FILE, now, now);
    } catch (_err) {
      // файл исчез — владение проверится при следующем connect
    }
  }, WORKER_LOCK_HEARTBEAT_MS);
  if (workerLockTimer.unref) workerLockTimer.unref();
}

async function acquireWorkerLock(waitMs = WORKER_LOCK_WAIT_MS) {
  if (workerLockOwned) return true;
  const deadline = Date.now() + Math.max(0, Number(waitMs) || 0);
  for (;;) {
    try {
      const fd = fs.openSync(WORKER_LOCK_FILE, 'wx');
      try {
        fs.writeSync(
          fd,
          JSON.stringify({ pid: process.pid, at: Date.now() })
        );
      } finally {
        fs.closeSync(fd);
      }
      workerLockOwned = true;
      startWorkerHeartbeat();
      return true;
    } catch (err) {
      if (!err || err.code !== 'EEXIST') {
        log(
          `Блокировка Minecraft: ${err && err.message ? err.message : err}`
        );
        return false;
      }
    }
    const info = readWorkerLock();
    if (workerLockStale(info)) {
      removeStaleWorkerLock(info);
      continue;
    }
    if (Date.now() >= deadline) return false;
    await sleep(500);
  }
}

function releaseWorkerLock() {
  if (!workerLockOwned) return;
  workerLockOwned = false;
  if (workerLockTimer) {
    clearInterval(workerLockTimer);
    workerLockTimer = null;
  }
  try {
    fs.unlinkSync(WORKER_LOCK_FILE);
  } catch (_err) {
    // уже удалён
  }
}

process.on('exit', releaseWorkerLock);

function clampNumber(value, min, max, fallback) {
  const number = Number(value);
  if (!Number.isFinite(number)) return fallback;
  return Math.min(Math.max(number, min), max);
}

const STACK_WORD_RE = /(стек|стак|stack)/i;

/**
 * Понимает «3 стака», «3 stacks», «192» и {stacks: 3, count: 5}.
 * Модель часто присылает количество строкой — это не должно превращать
 * 3 стака в 3 блока.
 */
function parseStackCount(value, fallback = 1) {
  if (value === undefined || value === null || value === '') return fallback;
  if (typeof value === 'number') {
    return Number.isFinite(value) ? Math.trunc(value) : fallback;
  }
  if (typeof value === 'object') {
    if (value.stacks !== undefined) {
      const stacks = parseStackCount(value.stacks, 0);
      const extra = parseStackCount(value.count, 0);
      return stacks * STACK_SIZE + extra;
    }
    return parseStackCount(value.count, fallback);
  }
  const text = String(value).trim();
  const match = /-?\d+(?:[.,]\d+)?/.exec(text);
  if (!match) return fallback;
  const amount = Number(match[0].replace(',', '.'));
  if (!Number.isFinite(amount)) return fallback;
  return Math.trunc(STACK_WORD_RE.test(text) ? amount * STACK_SIZE : amount);
}

function requestedAmount(input, fallback = 1, max = STACK_SIZE * 64) {
  let raw;
  if (input && typeof input === 'object') {
    raw =
      input.stacks !== undefined
        ? { stacks: input.stacks, count: input.count }
        : input.count !== undefined
          ? input.count
          : fallback;
  } else {
    raw = input === undefined ? fallback : input;
  }
  return Math.min(Math.max(parseStackCount(raw, fallback), 1), max);
}

function resourceEntry(text) {
  const tokens = String(text || '')
    .trim()
    .split(/\s+/)
    .filter(Boolean);
  const name = tokens.find(
    (token) =>
      /^[a-z0-9_]+$/i.test(token) &&
      !STACK_WORD_RE.test(token) &&
      !/^\d/.test(token) &&
      !/^(of|from|из|шт|штук|piece|pieces)$/i.test(token)
  );
  if (!name) return null;
  return { name, count: Math.max(1, parseStackCount(text, 1)) };
}

function otherPlayers() {
  if (!bot || !bot.players) return [];
  return Object.keys(bot.players).filter((name) => name !== bot.username);
}

function nearbyPlayers(instance, radius) {
  if (!instance || !instance.entity) return [];
  const limit = Number(radius) || 24;
  const result = [];
  for (const name of otherPlayers()) {
    const player = instance.players[name];
    const entity = player && player.entity;
    if (!entity || !entity.position) continue;
    const distance = entity.position.distanceTo(instance.entity.position);
    if (distance <= limit) {
      result.push({
        name,
        position: {
          x: entity.position.x,
          y: entity.position.y,
          z: entity.position.z,
        },
        distance,
      });
    }
  }
  return result.sort((a, b) => a.distance - b.distance);
}

function isHostileEntity(entity) {
  if (!entity || !entity.position) return false;
  const name = String(entity.name || '').toLowerCase();
  return (
    HOSTILE_MOBS.has(name) ||
    /(zombie|skeleton|creeper|spider|enderman|witch|pillager|ravager|blaze|ghast|phantom|warden)/.test(
      name
    )
  );
}

// В 26.3 minecraft-data отдаёт type 'hostile'/'animal'/'passive', а старый
// mineflayer — 'mob'. Раньше бой требовал ровно 'mob' и не видел ни одного
// зомби на новом протоколе.
const MOB_ENTITY_TYPES = new Set([
  'mob',
  'hostile',
  'animal',
  'passive',
  'water_creature',
  'ambient',
]);

function isMobEntity(entity) {
  if (!entity || !entity.position) return false;
  if (bot && entity === bot.entity) return false;
  const type = String(entity.type || '').toLowerCase();
  if (['player', 'orb', 'other', 'global', 'object'].includes(type)) {
    return false;
  }
  if (MOB_ENTITY_TYPES.has(type)) return true;
  // Запасной путь: имя моба известно, а type нестандартный.
  return Boolean(entity.name) && entity.name !== 'player';
}

function nearbyMobs(instance, radius) {
  if (!instance || !instance.entity || !instance.entities) return [];
  const limit = Number(radius) || 24;
  const result = [];
  for (const entity of Object.values(instance.entities)) {
    if (!entity || entity === instance.entity) continue;
    if (!isMobEntity(entity) || !isHostileEntity(entity)) continue;
    const distance = entity.position.distanceTo(instance.entity.position);
    if (distance <= limit) {
      result.push({
        name: String(entity.name || 'mob'),
        position: {
          x: entity.position.x,
          y: entity.position.y,
          z: entity.position.z,
        },
        distance,
      });
    }
  }
  return result.sort((a, b) => a.distance - b.distance);
}

function inventoryCounts() {
  const counts = {};
  if (!bot || !bot.inventory) return counts;
  for (const item of bot.inventory.items()) {
    counts[item.name] = (counts[item.name] || 0) + item.count;
  }
  return counts;
}

function normalizeResourceItems(raw) {
  const result = {};
  if (Array.isArray(raw)) {
    for (const entry of raw) {
      if (!entry) continue;
      if (typeof entry === 'string') {
        const parsed = resourceEntry(entry);
        if (parsed) {
          result[parsed.name] = (result[parsed.name] || 0) + parsed.count;
        }
      } else if (entry.name) {
        const count = Math.max(
          1,
          parseStackCount(
            entry.stacks !== undefined
              ? { stacks: entry.stacks, count: entry.count }
              : entry.count,
            1
          )
        );
        result[entry.name] = (result[entry.name] || 0) + count;
      }
    }
    return result;
  }
  if (typeof raw === 'string') {
    for (const part of raw.split(',')) {
      const parsed = resourceEntry(part);
      if (!parsed) continue;
      result[parsed.name] = (result[parsed.name] || 0) + parsed.count;
    }
    return result;
  }
  if (raw && typeof raw === 'object') {
    for (const [name, value] of Object.entries(raw)) {
      let count;
      if (value && typeof value === 'object') {
        count = parseStackCount(
          value.stacks !== undefined
            ? { stacks: value.stacks, count: value.count }
            : value.count,
          0
        );
      } else {
        count = parseStackCount(value, 0);
      }
      if (!Number.isFinite(count) || count <= 0) continue;
      result[name] = (result[name] || 0) + Math.max(1, Math.trunc(count));
    }
  }
  return result;
}

function formatResourceItems(items) {
  return Object.entries(items)
    .map(([name, count]) => `${name} ×${count}`)
    .join(', ');
}

/**
 * Просит материалы у игроков в чате и отправляет событие ядру.
 * Возвращает текст запроса или пустую строку, если просить некого.
 */
function requestResources(rawItems, reason, options) {
  if (!bot || !bot.entity) return '';
  const items = normalizeResourceItems(rawItems);
  const players = otherPlayers();
  if (!players.length) {
    log('Некому отправить запрос материалов: в игре нет других игроков');
    return '';
  }
  const list = formatResourceItems(items);
  const details = String(reason || '').trim();
  let text;
  if (list && details) {
    text = `Мне не хватает: ${list}. ${details}`;
  } else if (list) {
    text = `Мне не хватает: ${list}. Можете поделиться?`;
  } else {
    text = details || 'Мне нужна помощь.';
  }
  text = text.slice(0, 250);
  if (!options || options.chat !== false) bot.chat(text);
  emit('resources_needed', { items, reason: details, text });
  return text;
}

// --------------------------------------------------- права на команды /give
//: Проверка прав на серверные команды. Смена мира может изменить ответ,
//: поэтому кеш сбрасывается при каждом подключении и живёт не дольше 5 мин.
let commandAccess = { state: 'unknown', checked: 0 };
const COMMAND_ACCESS_TTL_MS = 5 * 60 * 1000;

//: Ответы сервера, которыми он отказывает в команде (EN/RU).
const COMMAND_DENIED_RE =
  /(unknown command|unknown or incomplete command|permission|not permitted|not allowed|insufficient|access denied|cheats|operator|op level|неизвестн[а-яё]* команд|нет прав|недостаточн[а-яё]* прав|не разрешен|не разрешён|вы не можете|не являетесь оператором|команда отключена)/i;

//: Успешная выдача: инвентарь мог быть полон, и предмет упал на землю.
const COMMAND_SUCCESS_RE = /(gave\s+\d|выдано|выдал[а-яё]*\s+\d|получено)/i;

function looksLikeCommandDenied(text) {
  return COMMAND_DENIED_RE.test(String(text || ''));
}

function looksLikeCommandSuccess(text) {
  return COMMAND_SUCCESS_RE.test(String(text || ''));
}

function resetCommandAccess() {
  commandAccess = { state: 'unknown', checked: 0 };
}

function commandsKnownAllowed() {
  return commandAccess.state === 'yes';
}

function commandAccessLabel() {
  if (commandAccess.state === 'yes') return 'да';
  if (commandAccess.state === 'no') return 'нет';
  return 'не проверяла';
}

/**
 * Проверяет, разрешены ли боту команды: пробует выдать себе 1 землю.
 * Появилась земля → «да»; сервер ответил отказом → «нет». Иначе — «нет».
 */
function probeCommandAccess(force = false) {
  if (
    !force &&
    commandAccess.state !== 'unknown' &&
    Date.now() - commandAccess.checked < COMMAND_ACCESS_TTL_MS
  ) {
    return Promise.resolve(commandAccess.state === 'yes');
  }
  if (!bot || !bot.entity || !bot.username || typeof bot.chat !== 'function') {
    return Promise.resolve(false);
  }
  return new Promise((resolve) => {
    const before = countItem('dirt');
    const texts = [];
    const client = bot._client;
    const onSystem = (data) => {
      if (!data || data.positionId === 2) return; // 2 — action bar
      texts.push(componentText(data.formattedMessage || data.content));
    };
    if (client && typeof client.on === 'function') {
      client.on('systemChat', onSystem);
    }
    let finished = false;
    let poll = null;
    let timer = null;
    const finish = (allowed) => {
      if (finished) return;
      finished = true;
      if (poll) clearInterval(poll);
      if (timer) clearTimeout(timer);
      if (client && typeof client.removeListener === 'function') {
        client.removeListener('systemChat', onSystem);
      }
      commandAccess = { state: allowed ? 'yes' : 'no', checked: Date.now() };
      log(`Команды /give: ${allowed ? 'доступны' : 'недоступны'}`);
      resolve(allowed);
    };
    poll = setInterval(() => {
      if (
        countItem('dirt') > before ||
        texts.some(looksLikeCommandSuccess)
      ) {
        finish(true);
      } else if (texts.some(looksLikeCommandDenied)) {
        finish(false);
      }
    }, 150);
    timer = setTimeout(() => finish(countItem('dirt') > before), 2500);
    try {
      bot.chat(`/give ${bot.username} dirt 1`);
    } catch (_err) {
      finish(false);
    }
  });
}

//: Блоки, которые нельзя выдать предметом (воздух, жидкости, порталы).
const NON_GIVEABLE = new Set([
  'air',
  'cave_air',
  'void_air',
  'water',
  'flowing_water',
  'lava',
  'flowing_lava',
  'fire',
  'soul_fire',
  'nether_portal',
  'end_portal',
  'end_gateway',
  'bubble_column',
  'frosted_ice',
]);

function giveableItemName(name) {
  const item = String(name || '').trim();
  if (!item || NON_GIVEABLE.has(item)) return false;
  if (item.startsWith('potted_') || item.endsWith('_wall_sign')) return false;
  return true;
}

function addCounts(target, extra) {
  for (const [name, count] of Object.entries(extra || {})) {
    if (count > 0) target[name] = (target[name] || 0) + count;
  }
  return target;
}

/**
 * Забирает недостающие материалы командой /give. Возвращает, что реально
 * появилось в инвентаре. Если команды запрещены — пустой объект, и
 * вызывающий код переходит к обычной добыче/крафту.
 */
async function giveMissingViaCommands(missing) {
  const obtained = {};
  const items = Object.entries(missing || {});
  if (!items.length) return obtained;
  if (!(await probeCommandAccess())) return obtained;
  for (const [name, lack] of items) {
    if (!giveableItemName(name)) continue;
    let remaining = Math.max(1, Math.trunc(Number(lack) || 1));
    for (let attempt = 0; attempt < 32 && remaining > 0; attempt += 1) {
      keepBusy('build:give');
      const chunk = Math.min(64, remaining);
      const before = countItem(name);
      try {
        bot.chat(`/give ${bot.username} ${name} ${chunk}`);
      } catch (_err) {
        return obtained;
      }
      const target = before + chunk;
      const deadline = Date.now() + 2500;
      while (Date.now() < deadline && countItem(name) < target) {
        await sleep(100);
      }
      const gained = countItem(name) - before;
      if (gained <= 0) break; // неизвестный предмет или инвентарь полон
      obtained[name] = (obtained[name] || 0) + gained;
      remaining -= gained;
    }
  }
  return obtained;
}

function foodInfo(item) {
  if (!bot || !item || !bot.registry || !bot.registry.foods) return null;
  return bot.registry.foods[item.type] || null;
}

function findInventoryItem(instance, name) {
  if (!instance || !instance.inventory) return null;
  const wanted = String(name || '')
    .trim()
    .toLowerCase();
  if (!wanted) return null;
  if (wanted === 'food' || wanted === 'еда' || wanted === 'еду') {
    return bestFood();
  }
  const items = instance.inventory.items();
  const exact = items.find((item) => item.name === wanted);
  if (exact) return exact;
  return (
    items.find(
      (item) =>
        item.name.includes(wanted) || wanted.includes(item.name)
    ) || null
  );
}

function bestFood() {
  if (!bot || !bot.inventory) return null;
  return bot.inventory
    .items()
    .filter(
      (item) =>
        foodInfo(item) &&
        Number(foodInfo(item).foodPoints) > 0 &&
        !['golden_apple', 'enchanted_golden_apple'].includes(item.name)
    )
    .sort((a, b) => {
      const left = foodInfo(a);
      const right = foodInfo(b);
      return (
        Number(right.effectiveQuality || right.foodPoints) -
        Number(left.effectiveQuality || left.foodPoints)
      );
    })[0] || null;
}

async function eatFood() {
  if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
  if (Number(bot.food) >= 20) return false;
  const food = bestFood();
  if (!food) throw new Error('в инвентаре нет еды');
  const previous = bot.heldItem;
  await bot.equip(food, 'hand');
  await sleep(120);
  await bot.consume();
  if (previous && previous.name !== food.name) {
    try {
      await bot.equip(previous, 'hand');
    } catch (_err) {
      // предмет мог закончиться
    }
  }
  return true;
}

function normalizeEquipmentQuery(text) {
  const value = String(text || '').trim().toLowerCase();
  const armorWanted = /брон|armor|шлем|helmet|кирас|нагрудник|груд|chestplate|понож|штаны|leggings|ботин|сапог|boots/.test(
    value
  );
  const weaponWanted = /меч|sword|топор|axe|оруж|weapon/.test(value);
  if (armorWanted && weaponWanted) return 'armor+weapon';
  if (/меч|sword/.test(value)) return 'sword';
  if (/топор|axe/.test(value)) return 'axe';
  if (/шлем|helmet|head/.test(value)) return 'head';
  if (/кирас|нагрудник|груд|chestplate|elytra|chest/.test(value)) return 'chest';
  if (/понож|штаны|leggings|legs/.test(value)) return 'legs';
  if (/ботин|сапог|boots|feet/.test(value)) return 'feet';
  if (/щит|shield|offhand/.test(value)) return 'offhand';
  if (/брон|armor/.test(value)) return 'armor';
  if (/оружи|weapon/.test(value)) return 'weapon';
  return value;
}

function itemFits(item, kind) {
  const name = String((item && item.name) || '').toLowerCase();
  if (kind === 'sword') return name.includes('sword');
  if (kind === 'axe') return name.includes('axe');
  if (kind === 'pickaxe') return name.includes('pickaxe');
  if (kind === 'shovel') return name.includes('shovel');
  if (kind === 'weapon') return name.includes('sword') || name.includes('axe');
  if (kind === 'head') return name.includes('helmet') || name.includes('hood');
  if (kind === 'chest') return name.includes('chestplate') || name.includes('elytra');
  if (kind === 'legs') return name.includes('leggings');
  if (kind === 'feet') return name.includes('boots');
  if (kind === 'offhand') return name.includes('shield');
  if (kind === 'armor') {
    return /helmet|hood|chestplate|elytra|leggings|boots/.test(name);
  }
  return name === kind || name.includes(kind);
}

function bestItemFor(items, kind) {
  const matches = items.filter((item) => itemFits(item, kind));
  matches.sort((left, right) => weaponRank(right) - weaponRank(left));
  return matches[0] || null;
}

function weaponRank(item) {
  const name = String((item && item.name) || '').toLowerCase();
  let tier = 0;
  if (name.includes('netherite')) tier += 4;
  else if (name.includes('diamond')) tier += 3;
  else if (name.includes('iron')) tier += 2;
  else if (name.includes('stone')) tier += 1;
  if (name.includes('sword')) tier += 10;
  else if (name.includes('axe')) tier += 5;
  return tier;
}

async function equipBestWeapon(force = false) {
  if (!bot || !bot.inventory) return false;
  const now = Date.now();
  if (!force && now - combat.lastEquip < 1500) return false;
  const candidates = bot.inventory
    .items()
    .filter((item) => /sword|axe/.test(String(item.name || '').toLowerCase()));
  if (!candidates.length) return false;
  candidates.sort((left, right) => weaponRank(right) - weaponRank(left));
  const weapon = candidates[0];
  try {
    await bot.equip(weapon, 'hand');
    combat.lastEquip = now;
    log(`Взяла в руки ${weapon.name}`);
    return true;
  } catch (_err) {
    return false;
  }
}

function stopCombat() {
  if (combat.timer) {
    clearInterval(combat.timer);
    combat.timer = null;
  }
  combat.busy = false;
  combat.target = null;
  combat.approachTarget = null;
  combat.retreatTo = null;
}

function startCombat() {
  stopCombat();
  if (config.combat === false) return;
  // 250 мс достаточно, чтобы не пропускать атаки зомби, но не забивать сервер.
  combat.timer = setInterval(() => {
    combatTick().catch((err) =>
      log(`бой: ${err && err.message ? err.message : err}`)
    );
  }, 250);
  log('бой: включён');
}

async function combatTick() {
  if (combat.busy || !bot || !bot.entity || !bot.pathfinder) return;
  const enemy = findHostile();
  if (!enemy) {
    if (combat.target || combat.approachTarget || combat.retreatTo) {
      combat.target = null;
      combat.approachTarget = null;
      combat.retreatTo = null;
      clearBotGoal('combat');
    }
    return;
  }
  combat.busy = true;
  try {
    const now = Date.now();
    // Под водой бой не стоит продолжать: pathfinder тянет на дно, и бот
    // тонет быстрее, чем успевает убить утопленника. Всплытием занимается
    // safetyTick.
    if (
      bot.entity.isInWater &&
      Number(bot.oxygenLevel) <= 8
    ) {
      combat.target = null;
      combat.approachTarget = null;
      combat.retreatTo = null;
      clearBotGoal('combat');
      return;
    }
    if (!entityAttackable(enemy)) {
      // Моб уже умер или исчез — иначе бот машет по нему в воздух.
      combat.target = null;
      combat.approachTarget = null;
      clearBotGoal('combat');
      return;
    }
    combat.target = enemy;
    life.lastCombat = now;
    const distance = enemy.position.distanceTo(bot.entity.position);
    const health = Number(bot.health);
    const name = String(enemy.name || 'враг');
    const avoidMelee = RETREAT_MOBS.has(name.toLowerCase());
    let heldName = String((bot.heldItem && bot.heldItem.name) || '');
    let armed = /sword|axe/.test(heldName.toLowerCase());
    if (!armed) {
      // Хозяин мог дать меч в инвентарь — сначала пробуем взять его в руку.
      try {
        await equipBestWeapon();
      } catch (_err) {
        // нечего брать
      }
      heldName = String((bot.heldItem && bot.heldItem.name) || '');
      armed = /sword|axe/.test(heldName.toLowerCase());
    }
    const zombieLike = /zombie|husk|drowned|zombie_villager/.test(
      name.toLowerCase()
    );
    const nearbyHostiles = countHostiles(
      Math.max(6, Number(config.combat_radius) || 12)
    );
    // С одним зомби можно справиться и кулаками: бей и сразу отходи, чтобы
    // не собирать удары вплотную. С пачкой или крипером — только бежать.
    const canKite =
      !armed &&
      !avoidMelee &&
      zombieLike &&
      nearbyHostiles <= 1 &&
      health > 6;
    const unarmedTooWeak = !armed && !canKite && health > 0;

    if ((health > 0 && health <= 7) || avoidMelee || unarmedTooWeak) {
      combat.kiting = false;
      // Сначала уходим, потом лечимся: драться с зомби на 2 сердцах
      // или вплотную с крипером/варденом — верный способ умереть.
      const pos = bot.entity.position;
      const reached =
        !combat.retreatTo ||
        pos.distanceTo(combat.retreatTo) < 2.5;
      if (reached || now - combat.lastRetreat > 8000) {
        if (autonomy.label && !autonomy.label.startsWith('follow:')) {
          stopAutonomy('danger');
        }
        const dx = pos.x - enemy.position.x;
        const dz = pos.z - enemy.position.z;
        const len = Math.hypot(dx, dz) || 1;
        const away = pos.offset((dx / len) * 8, 0, (dz / len) * 8);
        if (
          setBotGoal(new goals.GoalNear(away.x, away.y, away.z, 2), 'combat')
        ) {
          combat.retreatTo = away;
          combat.approachTarget = null;
          combat.lastRetreat = now;
          // Смотрим туда, куда бежим: иначе pathfinder пятит её задом.
          try {
            await bot.lookAt(away.offset(0, 1.5, 0), false);
          } catch (_err) {
            // цель могла пропасть
          }
          if (now - combat.lastLog > 3000) {
            combat.lastLog = now;
            log(
              avoidMelee
                ? `${name} — не подпускаю близко, отхожу`
                : `Здоровье ${Math.round(health)}/20 — убегаю от ${name}`
            );
          }
        }
      }
      return;
    }

    if (canKite) {
      combat.retreatTo = null;
      if (distance > 2.6) {
        if (goalOwner !== 'combat' || combat.approachTarget !== enemy) {
          combat.approachTarget = enemy;
          setBotGoal(new goals.GoalFollow(enemy, 1.8), 'combat', true);
        }
        return;
      }
      if (now - combat.lastAttack < 500) return;
      if (!entityAttackable(enemy)) return;
      try {
        await bot.lookAt(
          enemy.position.offset(0, (enemy.height || 1) * 0.75, 0),
          true
        );
        bot.attack(enemy);
        combat.lastAttack = now;
        // Сразу шаг назад: так его удар уходит в пустоту, а наш — нет.
        const pos = bot.entity.position;
        const dx = pos.x - enemy.position.x;
        const dz = pos.z - enemy.position.z;
        const len = Math.hypot(dx, dz) || 1;
        const back = pos.offset((dx / len) * 2, 0, (dz / len) * 2);
        setBotGoal(new goals.GoalNear(back.x, back.y, back.z, 0.6), 'combat');
        combat.approachTarget = null;
        if (now - combat.lastLog > 2000) {
          combat.lastLog = now;
          log(
            `Бой: бью ${name} кулаками и отхожу ` +
              `(${Math.round(distance)} блок., здоровье ${Math.round(health)}/20)`
          );
        }
      } catch (err) {
        log(`Бой: ${err && err.message ? err.message : err}`);
      }
      return;
    }

    combat.retreatTo = null;
    if (distance > 3) {
      if (combat.approachTarget !== enemy || goalOwner !== 'combat') {
        combat.approachTarget = enemy;
        setBotGoal(new goals.GoalFollow(enemy, 2.3), 'combat', true);
      }
      return;
    }
    // В ближнем бою goal мешает: pathfinder крутит бота, мешая бить.
    if (goalOwner === 'combat') {
      clearBotGoal('combat');
      combat.approachTarget = null;
    }
    if (now - combat.lastAttack < 450) return;
    if (!entityAttackable(enemy)) return;
    const liveDistance = enemy.position.distanceTo(bot.entity.position);
    if (liveDistance > ATTACK_REACH) {
      // Подошли слишком далеко — сначала сокращаем дистанцию, а не бьём воздух.
      combat.approachTarget = enemy;
      setBotGoal(new goals.GoalFollow(enemy, 2), 'combat', true);
      return;
    }
    try {
      await bot.lookAt(
        enemy.position.offset(0, (enemy.height || 1) * 0.75, 0),
        true
      );
      const held = bot.heldItem;
      if (!held || !/sword|axe/.test(String(held.name || '').toLowerCase())) {
        await equipBestWeapon();
      }
      bot.attack(enemy);
      combat.lastAttack = now;
      if (now - combat.lastLog > 1500) {
        combat.lastLog = now;
        log(
          `Бой: бью ${name} (${Math.round(distance)} блок., здоровье ${Math.round(health)}/20)`
        );
      }
    } catch (err) {
      log(`Бой: ${err && err.message ? err.message : err}`);
    }
  } finally {
    combat.busy = false;
  }
}

function allMobs(instance, radius) {
  if (!instance || !instance.entity || !instance.entities) return [];
  const limit = Number(radius) || 24;
  const counts = new Map();
  for (const entity of Object.values(instance.entities)) {
    if (!entity || entity === instance.entity || !entity.position) continue;
    if (!isMobEntity(entity)) continue;
    const distance = entity.position.distanceTo(instance.entity.position);
    if (distance > limit) continue;
    const name = String(entity.name || 'mob');
    const entry = counts.get(name) || { name, count: 0, distance, hostile: isHostileEntity(entity) };
    entry.count += 1;
    entry.distance = Math.min(entry.distance, distance);
    entry.hostile = entry.hostile || isHostileEntity(entity);
    counts.set(name, entry);
  }
  return [...counts.values()].sort((a, b) => a.distance - b.distance);
}

function blockSummary(instance, radius = 12) {
  if (!instance || !instance.entity) return [];
  const counts = {};
  const center = instance.entity.position.floored();
  const r = Math.min(16, Math.max(4, Number(radius) || 12));
  const step = 3;
  for (let dx = -r; dx <= r; dx += step) {
    for (let dz = -r; dz <= r; dz += step) {
      for (let dy = -1; dy <= 2; dy += 1) {
        const block = instance.blockAt(center.offset(dx, dy, dz));
        if (!block || block.name === 'air') continue;
        const isBed = /bed/.test(block.name);
        const name = isBed ? 'bed' : block.name;
        counts[name] = (counts[name] || 0) + 1;
      }
    }
  }
  return Object.entries(counts)
    .sort((left, right) => right[1] - left[1])
    .slice(0, 12)
    .map(([name, count]) => ({ name, count }));
}

function bedPositions(instance, radius = 32) {
  if (!instance || !instance.entity || typeof instance.findBlocks !== 'function') {
    return [];
  }
  try {
    const found = instance.findBlocks({
      matching: (block) => Boolean(block && /bed/.test(String(block.name))),
      maxDistance: radius,
      count: 8,
    });
    return found.map((position) => ({
      position: {
        x: position.x,
        y: position.y,
        z: position.z,
      },
      distance: instance.entity.position.distanceTo(position),
    }));
  } catch (_err) {
    return [];
  }
}

function isDoorBlock(block) {
  const name = String((block && block.name) || '').toLowerCase();
  return /door|gate/.test(name);
}

function doorPositions(instance, radius = 24) {
  if (
    !instance ||
    !instance.entity ||
    typeof instance.findBlocks !== 'function'
  ) {
    return [];
  }
  try {
    const found = instance.findBlocks({
      matching: (block) => isDoorBlock(block),
      maxDistance: Math.min(24, Math.max(1, Number(radius) || 24)),
      count: 16,
    });
    return found
      .map((position) => ({
        position: {
          x: position.x,
          y: position.y,
          z: position.z,
        },
        distance: instance.entity.position.distanceTo(position),
      }))
      .sort((left, right) => left.distance - right.distance)
      .slice(0, 6);
  } catch (_err) {
    return [];
  }
}

function doorIsOpen(block) {
  if (!block) return null;
  try {
    const props =
      typeof block.getProperties === 'function' ? block.getProperties() : {};
    if (props && 'open' in props) {
      return props.open === true || String(props.open) === 'true';
    }
  } catch (_err) {
    // у блока могут быть не все состояния
  }
  if (Number.isFinite(Number(block.metadata))) {
    return Boolean(Number(block.metadata) & 4);
  }
  return null;
}

function findDoor(instance, input) {
  if (!instance || !instance.entity) return null;
  const center = instance.entity.position;
  const hasCoords = ['x', 'y', 'z'].every((key) =>
    Number.isFinite(Number(input[key]))
  );
  if (hasCoords) {
    const position = center.offset(
      Number(input.x) - center.x,
      Number(input.y) - center.y,
      Number(input.z) - center.z
    );
    const block = instance.blockAt(position);
    return block && isDoorBlock(block)
      ? { block, position, distance: center.distanceTo(position) }
      : null;
  }
  const radius = Math.min(24, Math.max(1, Number(input.radius) || 8));
  const found =
    typeof instance.findBlocks === 'function'
      ? instance.findBlocks({
          matching: (block) => isDoorBlock(block),
          maxDistance: radius,
          count: 32,
        })
      : [];
  let best = null;
  for (const position of found) {
    const distance = center.distanceTo(position);
    if (!best || distance < best.distance) best = { position, distance };
  }
  if (!best) return null;
  // Дверь состоит из двух блоков: Interaction нужно делать с нижней половины.
  let block = instance.blockAt(best.position);
  try {
    const props =
      typeof block.getProperties === 'function' ? block.getProperties() : {};
    if (props && String(props.half) === 'upper') {
      const lower = instance.blockAt(best.position.offset(0, -1, 0));
      if (lower && isDoorBlock(lower)) {
        block = lower;
        best.position = best.position.offset(0, -1, 0);
      }
    }
  } catch (_err) {
    // состояние могло измениться
  }
  return { block, position: best.position, distance: best.distance };
}

async function useDoor(input) {
  if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
  const action = String(input.action || 'open').trim().toLowerCase();
  const door = findDoor(bot, input);
  if (!door) throw new Error('дверь рядом не найдена');
  const token = startAutonomy(`door:${action}`, 20);
  try {
    if (door.distance > 3.2) {
      setBotGoal(
        new goals.GoalNear(door.position.x, door.position.y, door.position.z, 2),
        'door'
      );
      const deadline = Date.now() + 12000;
      while (autonomy.token === token && bot.entity && Date.now() < deadline) {
        if (bot.entity.position.distanceTo(door.position) <= 3.2) break;
        await sleep(250);
      }
    }
    if (autonomy.token !== token) {
      return { ok: false, content: 'Действие с дверью прервано.' };
    }
    const current = bot.blockAt(door.position) || door.block;
    const open = doorIsOpen(current);
    if (action === 'open' && open === true) {
      return { ok: true, content: 'Дверь уже открыта.' };
    }
    if (action === 'close' && open === false) {
      return { ok: true, content: 'Дверь уже закрыта.' };
    }
    try {
      await bot.lookAt(door.position.offset(0.5, 0.5, 0.5), true);
    } catch (_err) {
      // поворот не критичен
    }
    await bot.activateBlock(current);
    await sleep(250);
    const afterOpen = doorIsOpen(bot.blockAt(door.position));
    const word = afterOpen ? 'Открыла' : 'Закрыла';
    log(`${word} дверь ${current.name} в ${positionText(door.position)}`);
    return {
      ok: true,
      content: `${word} дверь.`,
      data: {
        action,
        position: {
          x: door.position.x,
          y: door.position.y,
          z: door.position.z,
        },
        open: afterOpen,
      },
    };
  } finally {
    if (goalOwner === 'door') clearBotGoal('door');
    if (autonomy.token === token) stopAutonomy();
  }
}

function homeInfo(instance) {
  if (!home && instance && instance.spawnPoint) {
    const point = instance.spawnPoint;
    if (point.x || point.y || point.z) {
      home = {
        position: { x: point.x, y: point.y, z: point.z },
        source: 'spawn_point',
      };
    }
  }
  if (!home) return null;
  return {
    ...home,
    distance: instance && instance.entity
      ? instance.entity.position.distanceTo(home.position)
      : null,
  };
}

function setBotGoal(goal, owner, dynamic = false) {
  if (!bot || !bot.pathfinder) return false;
  try {
    bot.pathfinder.setGoal(goal, dynamic);
    goalOwner = goal ? owner : null;
    return true;
  } catch (_err) {
    return false;
  }
}

function clearBotGoal(owner, force = false) {
  if (!bot || !bot.pathfinder) return;
  if (!force && goalOwner !== owner) return;
  setBotGoal(null, null);
}

function stopLife() {
  if (life.timer) {
    clearInterval(life.timer);
    life.timer = null;
  }
  life.target = null;
  life.follow = null;
  life.followGoalFor = null;
  life.threat = null;
  life.ticking = false;
  life.busy = false;
  life.retreating = false;
  stopCombat();
}

function taskBusy() {
  return Boolean(autonomy.label || life.timer || combat.timer || taskDepth > 0);
}

/**
 * Полная остановка по просьбе хозяина. Одного stopAutonomy мало: зажатая
 * клавиша forward и начатая копка продолжали двигать бота после «стой».
 */
function haltAll() {
  stopAutonomy('user');
  stopLife();
  life.paused = true;
  if (!bot) return;
  if (typeof bot.setControlState === 'function') {
    for (const state of ['forward', 'back', 'left', 'right', 'jump', 'sprint']) {
      try {
        bot.setControlState(state, false);
      } catch (_err) {
        // соединение уже закрыто
      }
    }
  }
  if (typeof bot.stopDigging === 'function') {
    try {
      bot.stopDigging();
    } catch (_err) {
      // ничего не копала
    }
  }
  if (bot.pathfinder && typeof bot.pathfinder.stop === 'function') {
    try {
      bot.pathfinder.stop();
    } catch (_err) {
      // путь уже стоял
    }
  }
}

function startLife() {
  stopLife();
  life.paused = false;
  startCombat();
  if (!life.lastRoam) life.lastRoam = Date.now();
  if (config.life === false) return;
  log('life: включено');
  life.timer = setInterval(() => {
    lifeTick().catch((err) => log(`life: ${err && err.message ? err.message : err}`));
  }, 700);
}

function countHostiles(radius) {
  if (!bot || !bot.entity) return 0;
  const limit = Math.max(2, Number(radius) || 12);
  let count = 0;
  for (const entity of Object.values(bot.entities || {})) {
    if (!entity || entity === bot.entity || !entity.position) continue;
    if (!isMobEntity(entity) || !isHostileEntity(entity)) continue;
    if (entity.position.distanceTo(bot.entity.position) > limit) continue;
    count += 1;
  }
  return count;
}

function findHostile() {
  if (!bot || !bot.entity) return null;
  const radius = Math.max(6, Number(config.combat_radius) || 12);
  return (
    bot.nearestEntity((entity) => {
      if (!entityAttackable(entity)) return false;
      if (!isMobEntity(entity)) return false;
      if (!isHostileEntity(entity)) return false;
      return entity.position.distanceTo(bot.entity.position) <= radius;
    }) || null
  );
}

// autonomy.token — счётчик поколений для отмены задач, он растёт и никогда
// не возвращается к нулю. Признак свободного бота — пустая autonomy.label.
//: сколько инструментов сейчас выполняется: во время добычи/стройки
//: «жизнь» не должна уводить бота на прогулку
let taskDepth = 0;

function botIdle() {
  return !autonomy.label && taskDepth === 0;
}

async function lifeTick() {
  // setInterval не должен порождать несколько параллельных тиков: они
  // перетирали goals и создавали «дёрганое» вращение головы.
  if (life.paused || life.ticking || !bot || !bot.entity || survival.busy) return;
  life.ticking = true;
  try {
    const now = Date.now();
    // Бой живёт в отдельном быстром цикле. Здесь только уступаем ему дорогу,
    // иначе «жизнь» будет перетирать цели и отвлекаться на зомби.
    if (findHostile()) return;

    // Убегая от мобов, автономия могла сбросить метку «follow:…», но сам
    // приказ хозяина сохранён — возвращаем его, как только опасность ушла.
    if (
      life.follow &&
      life.follow.commanded &&
      !autonomy.label &&
      !life.paused
    ) {
      const restored = startAutonomy(`follow:${life.follow.name}`, 600);
      life.follow.token = restored;
      life.followGoalFor = null;
    }

    // Если её только что ударили — смотрим на обидчика, а не в пол.
    if (life.threat && now - life.threat.at < 6000 && botIdle()) {
      const source = life.threat.entity;
      if (source && source.position) {
        try {
          await bot.lookAt(source.position.offset(0, 1.6, 0), true);
        } catch (_err) {
          // источник мог исчезнуть
        }
        return;
      }
    }

    // Следование за игроком: по команде инструмента — всегда, само по себе —
    // только если в настройках явно включено follow_owner. Иначе бот ходил
    // хвостом за хозяином и не занимался своими делами.
    const autoFollow = config.follow_owner === true;
    const commanded =
      Boolean(
        life.follow &&
          life.follow.commanded &&
          life.follow.token === autonomy.token &&
          autonomy.label === `follow:${life.follow.name}`
      );
    let nearest = null;
    if (commanded || (autoFollow && botIdle())) {
      const players = nearbyPlayers(bot, 24);
      const owners = commandPlayerNames();
      const preferredOwner =
        owners.size > 0
          ? players.find((item) => owners.has(item.name.toLowerCase())) || null
          : null;
      nearest = commanded
        ? players.find(
            (item) => item.name.toLowerCase() === String(life.follow.name).toLowerCase()
          ) || null
        : preferredOwner || (owners.size ? null : players[0]);
      if (commanded && !nearest) {
        clearBotGoal('follow');
        life.follow = null;
        life.followGoalFor = null;
      }
    }
    if (nearest) {
      const player = playerEntity(nearest.name);
      if (player && player.position) {
        const distance = nearest.distance;
        const followDistance = commanded
          ? life.follow.distance
          : Math.max(3, Number(config.follow_distance) || 5);
        const owner = commanded ? 'follow' : 'life';
        const goalIsCurrent =
          goalOwner === owner && life.followGoalFor === nearest.name;
        // Автоследование не дёргается на каждом шаге: подходим только когда
        // хозяин действительно ушёл далеко.
        const shouldWalk =
          distance > followDistance + (commanded ? 0.8 : 2.5);
        // setGoal сбрасывает путь. Ставить его каждый тик — значит никогда
        // не давать pathfinder реально дойти до игрока.
        if (shouldWalk && !goalIsCurrent) {
          life.followGoalFor = nearest.name;
          if (setBotGoal(new goals.GoalFollow(player, followDistance), owner, true)) {
            log(`Следую за ${nearest.name}${commanded ? ' по команде' : ''}`);
          }
        } else if (!shouldWalk && goalIsCurrent) {
          clearBotGoal(owner);
          life.followGoalFor = null;
        }
        if (!commanded) {
          life.follow = shouldWalk
            ? {
                name: nearest.name,
                distance: followDistance,
                commanded: false,
                token: 0,
              }
            : null;
        }
        // В пути pathfinder сам поворачивает к цели, а когда бот стоит —
        // смотрим на игрока сами. Так взгляд не дёргается и не воюет с путём.
        if (
          now - life.lastLook >= 900 &&
          (!bot.pathfinder.isMoving() || distance <= followDistance + 1.2)
        ) {
          life.lastLook = now;
          try {
            // Плавный поворот, а не резкий щелчок каждые 700 мс.
            await bot.lookAt(player.position.offset(0, 1.6, 0), false);
          } catch (_err) {
            // взгляд не критичен
          }
        }
        return;
      }
    }
    if (life.follow && !commanded && !life.follow.commanded) {
      life.follow = null;
    }
    if (goalOwner === 'life') {
      clearBotGoal('life');
      life.followGoalFor = null;
    }

    // Нет игрока — небольшая прогулка, но не хаотичная: смотрим по пути.
    // Только не сразу после боя: иначе она «успокаивается», выходит из
    // радиуса боя и получает зомби в спину, пока идёт домой.
    const roamEvery = Math.max(8, Number(config.idle_roam_seconds) || 18) * 1000;
    const calmAfterCombat = now - (life.lastCombat || 0) > 8000;
    if (
      calmAfterCombat &&
      botIdle() &&
      !life.busy &&
      now - life.lastRoam >= roamEvery
    ) {
      life.lastRoam = now;
      life.busy = true;
      try {
        let target = null;
        let returningHome = false;
        const info = homeInfo(bot);
        if (info && info.distance > 24) {
          returningHome = true;
          // Не уходим далеко от кровати: иначе в диких землях одни зомби.
          target = bot.entity.position.offset(
            home.position.x - bot.entity.position.x,
            0,
            home.position.z - bot.entity.position.z
          );
          log(`idle roam: возвращаюсь домой к ${positionText(home.position)}`);
        }
        for (let attempt = 0; attempt < 6 && !target; attempt += 1) {
          const angle = Math.random() * Math.PI * 2;
          const distance = 4 + Math.random() * 5;
          const candidate = bot.entity.position.offset(
            Math.cos(angle) * distance,
            0,
            Math.sin(angle) * distance
          );
          if (isSolidBlock(bot.blockAt(candidate.offset(0, -1, 0)))) {
            target = candidate;
          }
        }
        if (target) {
          log(`idle roam: иду к ${target.x.toFixed(1)}, ${target.z.toFixed(1)}`);
          setBotGoal(new goals.GoalNear(target.x, target.y, target.z, 1), 'life');
          const end = Date.now() + (returningHome ? 20000 : 7000);
          while (
            bot &&
            bot.entity &&
            botIdle() &&
            Date.now() < end &&
            bot.entity.position.distanceTo(target) > 1.5
          ) {
            // pathfinder сам разворачивает бота по пути; дополнительный
            // принудительный lookAt только дёргал голову.
            await sleep(350);
          }
          clearBotGoal('life');
          log(
            `idle roam: сейчас ${bot.entity.position.x.toFixed(1)}, ${bot.entity.position.z.toFixed(1)}`
          );
        }
      } catch (_err) {
        // место могло быть непроходимым
      } finally {
        life.busy = false;
      }
    }
    if (!botIdle() || now - life.lastLook < 900) return;
    life.lastLook = now;
    const yaw = Number(bot.entity.yaw || 0) + (Math.random() - 0.5) * 0.9;
    try {
      await bot.look(yaw, -0.1 + Math.random() * 0.15, false);
    } catch (_err) {
      // взгляд не критичен
    }
  } finally {
    life.ticking = false;
  }
}

// --- разбор чат-компонентов и «сырой» мост чата -------------------------
// В 1.19+/26.x сервер присылает ник отдельным полем (networkName), а не в
// тексте. Встроенный плагин чата mineflayer иногда теряет такое сообщение
// (или бросает исключение, которое глушится hideErrors). Поэтому слушаем
// сырые пакеты сами и дублируем чат в общий обработчик с дедупликацией.

const recentChats = new Map();
const CHAT_DEDUPE_MS = 4000;

/** Достаёт плоский текст из JSON/NBT-компонента чата. */
function componentText(value, depth = 0) {
  if (value == null || depth > 12) return '';
  if (typeof value === 'string') {
    const text = value.trim();
    if (!text) return '';
    if (text.startsWith('{') || text.startsWith('[') || text.startsWith('"')) {
      try {
        return componentText(JSON.parse(text), depth + 1);
      } catch (_err) {
        return text;
      }
    }
    return text;
  }
  if (typeof value === 'number' || typeof value === 'boolean') {
    return String(value);
  }
  if (Array.isArray(value)) {
    return value.map((item) => componentText(item, depth + 1)).join('');
  }
  if (typeof value !== 'object') return String(value);
  // prismarine-nbt: { type, value } — разворачиваем вложенный компаунд.
  if (
    value.value !== undefined &&
    value.text === undefined &&
    value.extra === undefined &&
    value.translate === undefined
  ) {
    return componentText(value.value, depth + 1);
  }
  if (value.player && value.player.name) {
    return String(value.player.name);
  }
  let out = '';
  if (typeof value.text === 'string') out += value.text;
  if (Array.isArray(value.extra)) {
    out += value.extra.map((item) => componentText(item, depth + 1)).join('');
  }
  if (Array.isArray(value.with)) {
    out += value.with.map((item) => componentText(item, depth + 1)).join('');
  }
  return out;
}

function stripDecorations(text) {
  let out = String(text || '');
  // §-коды и простые [теги] в начале строки.
  out = out.replace(/§./g, '').trim();
  let guard = 0;
  while (guard < 5) {
    const match = /^[[(][^\])]{1,32}[)\]]\s*/.exec(out);
    if (!match) break;
    out = out.slice(match[0].length).trim();
    guard += 1;
  }
  return out;
}

/** Ник из компонента networkName; без догадок по тексту сообщения. */
function nameFromComponent(instance, raw) {
  const flat = componentText(raw).trim();
  if (!flat) return '';
  const players = (instance && instance.players) || {};
  if (players[flat]) return flat;
  return /^[A-Za-z0-9_]{1,16}$/.test(flat) ? flat : '';
}

/** Ищет `{"player":{"name":"..."}}` в компоненте (Paper/Velocity). */
function findPlayerSelector(value, depth = 0) {
  if (value == null || depth > 12) return '';
  if (typeof value === 'string') {
    const text = value.trim();
    if (
      (text.startsWith('{') || text.startsWith('[')) &&
      text.includes('player')
    ) {
      try {
        return findPlayerSelector(JSON.parse(text), depth + 1);
      } catch (_err) {
        return '';
      }
    }
    return '';
  }
  if (Array.isArray(value)) {
    for (const item of value) {
      const name = findPlayerSelector(item, depth + 1);
      if (name) return name;
    }
    return '';
  }
  if (typeof value !== 'object') return '';
  if (value.player && value.player.name) return String(value.player.name);
  for (const key of ['extra', 'with']) {
    if (!Array.isArray(value[key])) continue;
    for (const item of value[key]) {
      const name = findPlayerSelector(item, depth + 1);
      if (name) return name;
    }
  }
  return '';
}

/** Разбирает «префикс + ник + текст» из системного сообщения сервера. */
function parsePrefixedChat(instance, text) {
  const clean = stripDecorations(text);
  if (!clean) return null;
  const angle = /^<([A-Za-z0-9_]{1,16})>\s*(.+)$/.exec(clean);
  if (angle) return { name: angle[1], text: angle[2] };
  const colon = /^([A-Za-z0-9_]{1,16})\s*(?:»|:|>|-)\s+(.+)$/.exec(clean);
  if (colon) {
    // Без списка игроков строка «Server: ...» выглядела бы как чат игрока.
    const players = (instance && instance.players) || {};
    if (players[colon[1]]) return { name: colon[1], text: colon[2] };
  }
  return null;
}

/**
 * Единая точка входа для любого игрового чата.
 * ``source`` — откуда пришло сообщение: 'chat' или 'raw'.
 */
function dispatchPlayerChat(instance, username, message, source) {
  const name = String(username || '').trim();
  const text = String(message || '').trim();
  if (!name || !text) return false;
  if (name === instance.username) return false;
  if (text.startsWith('/')) return false;

  const key = `${normalizePlayerName(name)}\u0000${text}`;
  const now = Date.now();
  for (const [oldKey, stamp] of recentChats) {
    if (now - stamp > CHAT_DEDUPE_MS) recentChats.delete(oldKey);
  }
  if (recentChats.has(key)) return false;
  recentChats.set(key, now);

  // Команды хозяина логируем явно: раньше при сломанном чате в логе не
  // оставалось вообще никаких следов, и причину нельзя было найти.
  if (/^!/i.test(text) || isAuthenticated(name)) {
    log(`Чат [${source}] ${name}: ${text.slice(0, 200)}`);
  }

  if (handleChatCommand(instance, name, text)) return true;

  emit('chat_message', {
    player: name,
    text,
    self: false,
    authenticated: canUseChatCommand(name),
  });
  const own = String(instance.username || '').toLowerCase();
  if (own && text.toLowerCase().includes(own)) {
    emit('player_mention', {
      player: name,
      text,
      self: false,
      authenticated: canUseChatCommand(name),
    });
  }
  answerInGame(instance, name, text);
  return true;
}

/**
 * Слушает сырые пакеты чата minecraft-protocol. Нужен для версий, где
 * встроенный плагин mineflayer не собирает ник из networkName.
 */
function attachRawChatBridge(instance) {
  const client = instance && instance._client;
  if (!client || typeof client.on !== 'function') return;

  // minecraft-protocol сам сообщает, какой обработчик пакета упал. Раньше
  // ошибка чата молчала из-за hideErrors, и починить её было нечем.
  if (typeof client.on === 'function') {
    client.on('receiveListenerError', (report) => {
      const now = Date.now();
      if (now - (instance._chatErrorAt || 0) < 30000) return;
      instance._chatErrorAt = now;
      log(
        `Чат: встроенный обработчик упал (${report && report.event}` +
          `${report && report.error ? ': ' + (report.error.message || report.error) : ''}) ` +
          '— пользуюсь сырым мостом'
      );
    });
  }

  // prependListener: встроенный обработчик mineflayer падает на 26.x, а
  // обычный EventEmitter после исключения не вызывает следующие слушатели.
  // Наш обработчик должен успеть первым.
  const onRaw = (event, handler) => {
    if (typeof client.prependListener === 'function') {
      client.prependListener(event, handler);
    } else {
      client.on(event, handler);
    }
  };

  onRaw('playerChat', (data) => {
    if (!data || typeof data !== 'object') return;
    try {
      // plainMessage — исходный текст без форматирования, самый надёжный
      // источник для 1.19+/26.x. Ник берём только из networkName.
      const name = nameFromComponent(instance, data.senderName);
      const text = componentText(
        data.plainMessage || data.unsignedContent || data.formattedMessage
      );
      if (!name) return;
      if (text) dispatchPlayerChat(instance, name, text, 'raw');
    } catch (err) {
      log(`Чат: не разобрала пакет playerChat (${err.message || err})`);
    }
  });

  onRaw('systemChat', (data) => {
    if (!data || typeof data !== 'object') return;
    // positionId 2 — action bar, это не игровой чат.
    if (data.positionId === 2) return;
    try {
      const raw = data.formattedMessage || data.content;
      const flat = componentText(raw);
      const selector = findPlayerSelector(raw);
      if (selector) {
        const body = stripDecorations(flat)
          .replace(new RegExp(`<\\s*${selector}\\s*>`, 'i'), '')
          .replace(
            new RegExp(`^${selector}\\s*(?:»|:|>|-)\\s*`, 'i'),
            ''
          )
          .trim();
        if (body) dispatchPlayerChat(instance, selector, body, 'raw');
        return;
      }
      const parsed = parsePrefixedChat(instance, flat);
      if (parsed) {
        dispatchPlayerChat(instance, parsed.name, parsed.text, 'raw');
      }
    } catch (err) {
      log(`Чат: не разобрала пакет systemChat (${err.message || err})`);
    }
  });
}

function answerInGame(instance, username, message) {
  // Когда к чату подключена основная LLM (Python-side), заготовки выключены:
  // иначе игрок получал бы два ответа — живой и шаблонный.
  if (config.canned_chat === false) return;
  const text = String(message || '').trim();
  if (!text || text.startsWith('/')) return;
  const now = Date.now();
  const lower = text.toLowerCase();
  const own = String(instance.username || '').toLowerCase();
  const mentioned =
    (own && lower.includes(own)) ||
    lower.includes('немуся') ||
    lower.includes('nemesis') ||
    lower.includes('немус');
  // Отвечаем и на обычную реплику в чате — иначе она выглядит глухой.
  // Прямое обращение получает более быстрый ответ, общий чат — реже.
  const cooldown = mentioned
    ? 1500
    : Math.max(2000, Number(config.chat_cooldown_ms) || 7000);
  if (now - life.lastChat < cooldown) return;
  life.lastChat = now;
  const player = instance.players && instance.players[username];
  if (player && player.entity) {
    try {
      instance.lookAt(player.entity.position.offset(0, 1.6, 0), true);
    } catch (_err) {
      // игрок мог выйти
    }
  }
  let reply;
  if (/(привет|здравств|hi|hello|hey|приветик)/.test(lower)) {
    reply = 'Привет! Я на связи, что случилось?';
  } else if (text.includes('?') || /(что|как|почему|где|помоги|можно)/i.test(text)) {
    reply = 'Сейчас посмотрю и отвечу.';
  } else {
    reply = CHAT_REPLIES[Math.floor(Math.random() * CHAT_REPLIES.length)];
  }
  try {
    instance.chat(reply);
    log(`Ответ в игре ${username}: ${reply}`);
  } catch (_err) {
    // соединение могло закрыться между событием и отправкой
  }
}

function commandPlayerNames() {
  const raw = config.command_players;
  const list = Array.isArray(raw) ? raw : typeof raw === 'string' ? [raw] : [];
  return new Set(
    list.map((name) => String(name).trim().toLowerCase()).filter(Boolean)
  );
}

function isCommandPlayer(username) {
  const lower = String(username || '').trim().toLowerCase();
  return Boolean(lower && commandPlayerNames().has(lower));
}

function commandSecret() {
  return String(config.command_secret || '').trim();
}

/** Сравнивает код без утечки длины/префикса через тайминги. */
function secretsMatch(supplied, expected) {
  const left = Buffer.from(String(supplied || ''), 'utf8');
  const right = Buffer.from(String(expected || ''), 'utf8');
  if (!left.length || left.length !== right.length) return false;
  try {
    return crypto.timingSafeEqual(left, right);
  } catch (_err) {
    return false;
  }
}

//: TTL подтверждения хозяина: после него нужен новый !auth.
function authTtlMs() {
  const minutes = Number(config.auth_ttl_minutes);
  if (Number.isFinite(minutes) && minutes > 0) return minutes * 60 * 1000;
  if (minutes === 0) return 0; // 0 — подтверждать после каждого переподключения
  return DEFAULT_AUTH_TTL_MS;
}

function authScopeId() {
  if (!server || !server.host) return '';
  return [
    String(server.host || ''),
    String(server.port || 0),
    String(server.username || ''),
  ].join('|');
}

function normalizePlayerName(name) {
  return String(name || '').trim().toLowerCase();
}

/** Сбрасывает подтверждения (смена мира, явный выход). */
function clearAuth(reason) {
  if (authenticatedPlayers.size && reason) {
    log(`Авторизация хозяина сброшена: ${reason}`);
  }
  authenticatedPlayers.clear();
  authScope = '';
}

/** Убирает истёкшие подтверждения. Возвращает true, если что-то удалили. */
function pruneAuth(now = Date.now()) {
  let removed = false;
  for (const [name, entry] of authenticatedPlayers) {
    // expiresAt = Infinity — «до переподключения» (auth_ttl_minutes: 0).
    if (!entry || (Number.isFinite(entry.expiresAt) && entry.expiresAt <= now)) {
      authenticatedPlayers.delete(name);
      removed = true;
    }
  }
  return removed;
}

/** Запоминает подтверждение хозяина в текущем мире. */
function grantAuth(username) {
  const name = normalizePlayerName(username);
  if (!name) return;
  const ttl = authTtlMs();
  const scope = authScopeId();
  if (authScope && scope && authScope !== scope) {
    // !auth пришёл уже в другом мире — старые подтверждения недействительны.
    authenticatedPlayers.clear();
  }
  authScope = scope;
  authenticatedPlayers.set(name, {
    grantedAt: Date.now(),
    expiresAt: ttl > 0 ? Date.now() + ttl : Infinity,
  });
}

function isAuthenticated(username) {
  const name = normalizePlayerName(username);
  if (!name) return false;
  pruneAuth();
  const entry = authenticatedPlayers.get(name);
  if (!entry) return false;
  // Сменили мир/ник — подтверждение больше не действует.
  const scope = authScopeId();
  return !authScope || !scope || authScope === scope;
}

function canUseChatCommand(username) {
  const lower = normalizePlayerName(username);
  if (!isCommandPlayer(lower)) return false;
  if (!commandSecret()) return true;
  return isAuthenticated(lower);
}

//: «Стой» должно работать сразу, даже пока идёт добыча или стройка:
//: модель в этот момент занята и команда опаздывала на минуты.
const STOP_CHAT_RE =
  /^(?:!?\s*(?:стой(?:те)?|стоп|остановись|останови(?:те)?|хватит|замри|отставить|stop|cancel))(?:\s*,?\s*пожалуйста)?[\s!.,…]*$/i;

// Локальные команды из игрового чата. Их не отдаём в LLM: !home должна
// сработать мгновенно и не генерировать «сейчас посмотрю» вместо дела.
function handleChatCommand(instance, username, message) {
  const text = String(message || '').trim();
  if (STOP_CHAT_RE.test(text) && canUseChatCommand(username)) {
    const had = taskBusy();
    haltAll();
    log(
      `Команда: ${username} сказал «${text.slice(0, 40)}» — ` +
        (had ? 'остановила задачу' : 'уже стояла')
    );
    try {
      instance.chat(had ? 'Стою.' : 'Уже стою, ничего не делаю.');
    } catch (_err) {
      // чат мог закрыться
    }
    return true;
  }
  const auth = /^!auth(?:\s+(.+))?$/i.exec(text);
  if (auth) {
    if (!isCommandPlayer(username)) {
      log(`Команда: ${username} пытался ввести код хозяина (не хозяин)`);
      try {
        instance.chat(`${username}, код хозяина может вводить только хозяин.`);
      } catch (_err) {
        // чат мог закрыться
      }
      return true;
    }
    const secret = commandSecret();
    if (!secret) {
      log(`Команда: ${username} ввёл код, но command_secret не настроен`);
      try {
        instance.chat('Код хозяина не настроен: укажи command_secret в конфиге.');
      } catch (_err) {
        // чат мог закрыться
      }
      return true;
    }
    const supplied = String(auth[1] || '').trim();
    const matches = secretsMatch(supplied, secret);
    log(
      `Команда: ${username} ввёл код хозяина — ` +
        (matches ? 'совпал' : 'не совпал')
    );
    if (!matches) {
      try {
        instance.chat('Неверный код. Попробуй ещё раз.');
      } catch (_err) {
        // чат мог закрыться
      }
      return true;
    }
    grantAuth(username);
    emit('player_authenticated', { player: username });
    log(`Хозяин ${username} подтвердил код в игровом чате`);
    try {
      instance.chat('Код принят. Теперь команды из игры разрешены.');
    } catch (_err) {
      // чат мог закрыться
    }
    return true;
  }
  const help = /^!help\s*$/i.test(text);
  if (help) {
    try {
      instance.chat(
        'Команды: !help — подсказка, !auth <код> — подтвердить хозяина, ' +
          '!home — запомнить дом, !namebuild — список схем, ' +
          '!build <имя> — построить схему.'
      );
    } catch (_err) {
      // чат мог закрыться
    }
    return true;
  }
  const names = /^!namebuild\s*$/i.test(text);
  if (names) {
    try {
      instance.chat(
        `Схемы: ${describeSchematics() || 'пусто — загрузи .schem/.json/.litematic в настройках модуля'}`
      );
    } catch (_err) {
      // чат мог закрыться
    }
    return true;
  }
  const buildMatch = /^!build(?:\s+(.+))?$/i.exec(text);
  if (buildMatch) {
    if (!canUseChatCommand(username)) {
      try {
        instance.chat(
          isCommandPlayer(username) && commandSecret()
            ? `${username}, сначала подтверди хозяина: !auth <код>.`
            : `${username}, строить из чата может только хозяин.`
        );
      } catch (_err) {
        // чат мог закрыться
      }
      return true;
    }
    const wanted = String(buildMatch[1] || '').trim();
    if (!wanted) {
      try {
        instance.chat(
          `Что строить? Схемы: ${describeSchematics() || 'пока ни одной'}`
        );
      } catch (_err) {
        // чат мог закрыться
      }
      return true;
    }
    const player = playerEntity(username);
    try {
      instance.chat(`Приняла «${wanted}»: проверяю материалы и строю…`);
    } catch (_err) {
      // чат мог закрыться
    }
    buildSchematic({
      name: wanted,
      player: player ? username : '',
    })
      .then((result) => {
        try {
          instance.chat(String(result.content || '').slice(0, 240));
        } catch (_err) {
          // чат мог закрыться
        }
      })
      .catch((err) => {
        log(`!build ${wanted}: ${err && err.message ? err.message : err}`);
        try {
          instance.chat(`Не смогла построить «${wanted}»: ${err.message || err}`);
        } catch (_chatErr) {
          // чат мог закрыться
        }
      });
    return true;
  }
  if (!/^!home(?:\s|$)/i.test(text)) return false;
  if (!canUseChatCommand(username)) {
    try {
      instance.chat(
        isCommandPlayer(username) && commandSecret()
          ? `${username}, сначала подтверди хозяина: !auth <код>.`
          : `${username}, команды из чата может давать только хозяин.`
      );
    } catch (_err) {
      // чат мог закрыться
    }
    return true;
  }
  const entity = playerEntity(username);
  if (!entity || !entity.position) {
    try {
      instance.chat('Не вижу тебя рядом — подойди и напиши !home ещё раз.');
    } catch (_err) {
      // чат мог закрыться
    }
    return true;
  }
  rememberHome(entity.position, `chat:!home:${username}`);
  log(`Дом обновлён по !home от ${username}: ${positionText(entity.position)}`);
  try {
    instance.chat(`Запомнила здесь дом: ${positionText(entity.position)}`);
  } catch (_err) {
    // чат мог закрыться
  }
  return true;
}

function stopSafety() {
  if (safety.timer) {
    clearInterval(safety.timer);
    safety.timer = null;
  }
  if (bot && typeof bot.setControlState === 'function') {
    try {
      if (safety.jumpWasSet) bot.setControlState('jump', false);
      if (safety.forwardWasSet) bot.setControlState('forward', false);
    } catch (_err) {
      // соединение уже закрыто
    }
  }
  safety.inWater = false;
  safety.jumpWasSet = false;
  safety.forwardWasSet = false;
}

function startSafety() {
  stopSafety();
  safety.timer = setInterval(() => {
    try {
      safetyTick();
    } catch (err) {
      log(`Безопасность: ${err && err.message ? err.message : err}`);
    }
  }, 1000);
  if (safety.timer.unref) safety.timer.unref();
}

function safetyTick() {
  if (!bot || !bot.entity || typeof bot.setControlState !== 'function') return;
  const inLava = Boolean(bot.entity.isInLava);
  const inWater = Boolean(bot.entity.isInWater);
  const oxygen = Number(bot.oxygenLevel);
  const lowAir = Number.isFinite(oxygen) && oxygen <= 8;
  const lowHealth = Number(bot.health) > 0 && Number(bot.health) <= 8;
  const danger = inLava || (inWater && (lowAir || lowHealth));
  if (!danger) {
    if (safety.jumpWasSet) {
      bot.setControlState('jump', false);
      safety.jumpWasSet = false;
    }
    if (safety.forwardWasSet) {
      bot.setControlState('forward', false);
      safety.forwardWasSet = false;
    }
    safety.inWater = false;
    return;
  }
  // В воде «прыжок» — это плавание вверх: так бот всплывает и перестаёт
  // тонуть, даже если pathfinder тянет его за врагом на дно.
  try {
    bot.setControlState('jump', true);
    safety.jumpWasSet = true;
    if (inLava) {
      bot.setControlState('forward', true);
      safety.forwardWasSet = true;
    }
  } catch (_err) {
    return;
  }
  if (combat.target) {
    combat.target = null;
    combat.approachTarget = null;
    combat.retreatTo = null;
    clearBotGoal('combat');
  }
  const now = Date.now();
  if (!safety.inWater && now - safety.lastWarn > 15000) {
    safety.inWater = true;
    safety.lastWarn = now;
    log(
      inLava
        ? 'Опасность: лава — выбираюсь наверх'
        : 'Опасность: мало воздуха — всплываю'
    );
  }
}

function stopSurvival() {
  if (survival.timer) {
    clearInterval(survival.timer);
    survival.timer = null;
  }
  survival.busy = false;
}

function startSurvival() {
  stopSurvival();
  if (config.auto_eat === false) return;
  survival.timer = setInterval(survivalTick, 5000);
}

async function survivalTick() {
  if (!bot || !bot.entity || survival.busy) return;
  const now = Date.now();
  if (Number(bot.food) <= 18 && now - survival.lastEat > 8000) {
    survival.busy = true;
    try {
      if (await eatFood()) {
        survival.lastEat = Date.now();
        log(`Поела, еда теперь ${bot.food}/20`);
      }
    } catch (err) {
      const message = String(err && err.message ? err.message : err);
      if (now - survival.lastNoFood > 60000) {
        survival.lastNoFood = now;
        log(`Автоеда: ${message}`);
      }
      if (
        Number(bot.food) <= 14 &&
        now - survival.lastFoodRequest > 120000 &&
        otherPlayers().length
      ) {
        survival.lastFoodRequest = now;
        requestResources(
          {},
          `У меня еда ${Math.round(bot.food)}/20, а еды в инвентаре нет. Поделитесь, пожалуйста.`,
          { chat: true }
        );
      }
    } finally {
      survival.busy = false;
    }
  }
  if (Number(bot.health) <= 8) {
    emit('health_low', { health: bot.health, food: bot.food });
  }
  if (Number(bot.health) <= 4 && now - survival.lastHelp > 60000) {
    survival.lastHelp = now;
    stopAutonomy('low health');
    const text = requestResources(
      {},
      `Мне плохо: здоровье ${Math.round(bot.health)}/20, еда ${Math.round(bot.food)}/20. Помогите, пожалуйста.`,
      { chat: true }
    );
    emit('need_help', {
      health: bot.health,
      food: bot.food,
      position: bot.entity.position,
      text: text || 'мало здоровья',
    });
  }
}

function isReplaceable(block) {
  if (!block) return true;
  return [
    'air',
    'cave_air',
    'void_air',
    'short_grass',
    'grass',
    'tall_grass',
    'fern',
    'large_fern',
    'snow',
    'vine',
  ].includes(block.name);
}

function isSolidBlock(block) {
  return Boolean(
    block &&
      block.boundingBox === 'block' &&
      !['water', 'lava', 'air', 'cave_air'].includes(block.name)
  );
}

//: Дальше этого от глаз блок не разбить и моба не ударить: попытка
//: превращается в «машет рукой в воздух», пока не истечёт таймаут.
const BLOCK_REACH = 4.5;
const ATTACK_REACH = 3.0;

function blockInReach(block) {
  if (!bot || !bot.entity || !block || !block.position) return false;
  try {
    const eye = bot.entity.position.offset(0, 1.62, 0);
    return (
      eye.distanceTo(block.position.offset(0.5, 0.5, 0.5)) <= BLOCK_REACH
    );
  } catch (_err) {
    return false;
  }
}

function entityAttackable(entity) {
  if (!bot || !bot.entity || !entity || !entity.position) return false;
  if (entity === bot.entity) return false;
  if (entity.isValid === false || entity.removed === true) return false;
  if (entity.dead === true) return false;
  if (Number.isFinite(entity.health) && entity.health <= 0) return false;
  return true;
}

async function approachBlock(target, timeoutMs) {
  if (!bot || !bot.entity) return false;
  if (bot.entity.position.distanceTo(target) <= 4.5) return true;
  const goal = () =>
    new goals.GoalNear(target.x, target.y, target.z, 3);
  if (!setBotGoal(goal(), 'task')) {
    return false;
  }
  const deadline = Date.now() + Math.max(1000, Number(timeoutMs) || 7000);
  let best = bot.entity.position.distanceTo(target);
  let lastProgress = Date.now();
  while (Date.now() < deadline) {
    if (!bot || !bot.entity) return false;
    const distance = bot.entity.position.distanceTo(target);
    if (distance <= 4.5) {
      clearBotGoal('task');
      return true;
    }
    if (distance < best - 0.4) {
      best = distance;
      lastProgress = Date.now();
    } else if (Date.now() - lastProgress > 2500) {
      // Упёрлась в ступеньку или угол: подпрыгиваем и заново ставим цель,
      // иначе pathfinder так и стоит на месте до конца таймаута.
      try {
        bot.setControlState('jump', true);
      } catch (_err) {
        // соединение уже закрыто
      }
      await sleep(300);
      try {
        bot.setControlState('jump', false);
      } catch (_err) {
        // соединение уже закрыто
      }
      lastProgress = Date.now();
      setBotGoal(goal(), 'task');
    }
    await sleep(150);
  }
  clearBotGoal('task');
  return false;
}

function findReference(target) {
  const offsets = [
    { x: 0, y: -1, z: 0 },
    { x: 0, y: 0, z: 1 },
    { x: 0, y: 0, z: -1 },
    { x: 1, y: 0, z: 0 },
    { x: -1, y: 0, z: 0 },
    { x: 0, y: 1, z: 0 },
  ];
  for (const offset of offsets) {
    const position = target.offset(offset.x, offset.y, offset.z);
    const block = bot.blockAt(position);
    if (isSolidBlock(block)) return block;
  }
  return null;
}

// --- инструменты и крафт -------------------------------------------------
// Бот не должен «добывать камень кулаком»: перед добычей проверяем кирку и,
// если её нет, проходим путь дерево → доски → палки → кирка → камень.

const PICKAXE_TIERS = [
  'wooden_pickaxe',
  'stone_pickaxe',
  'iron_pickaxe',
  'diamond_pickaxe',
  'netherite_pickaxe',
];

function pickaxeTier(name) {
  return PICKAXE_TIERS.indexOf(String(name || '').toLowerCase());
}

/** Минимальный уровень кирки для блока; -1 — кирка не нужна. */
function requiredPickaxeTier(blockName) {
  const name = String(blockName || '').toLowerCase();
  if (/obsidian|ancient_debris|crying_obsidian/.test(name)) return 3;
  if (
    /(diamond|emerald|gold|redstone)_ore/.test(name) ||
    /deepslate_(diamond|emerald|gold|redstone)_ore/.test(name)
  ) {
    return 2;
  }
  if (
    /(iron|copper|lapis)_ore/.test(name) ||
    /deepslate_(iron|copper|lapis)_ore/.test(name)
  ) {
    return 1;
  }
  if (
    /stone|cobblestone|deepslate|coal_ore|netherrack|blackstone|basalt|tuff|calcite|dripstone|amethyst/.test(
      name
    )
  ) {
    return 0;
  }
  // Любая руда без точного правила (кварц, модовая) всё равно требует кирку.
  if (/_ore$/.test(name)) return 0;
  return -1;
}

function countItem(name) {
  if (!bot || !bot.inventory) return 0;
  return bot.inventory
    .items()
    .filter((item) => item.name === name)
    .reduce((sum, item) => sum + item.count, 0);
}

function inventoryItem(name) {
  if (!bot || !bot.inventory) return null;
  return bot.inventory.items().find((item) => item.name === name) || null;
}

function bestPickaxeItem() {
  if (!bot || !bot.inventory) return null;
  return (
    bot.inventory
      .items()
      .filter((item) => pickaxeTier(item.name) >= 0)
      .sort((left, right) => pickaxeTier(right.name) - pickaxeTier(left.name))[0] ||
    null
  );
}

/** Экипировка с таймаутом: server мог не ответить, и бот вставал навсегда. */
async function equipBounded(item, destination = 'hand', timeoutMs = 5000) {
  if (!bot || typeof bot.equip !== 'function' || !item) return false;
  const task = bot.equip(item, destination);
  task.catch(() => {});
  try {
    await Promise.race([
      task,
      sleep(timeoutMs).then(() => {
        throw new Error('сервер не подтвердил экипировку');
      }),
    ]);
    return true;
  } catch (err) {
    log(`equip ${item.name || '?'}: ${err.message || err}`);
    return false;
  }
}

async function holdItem(item) {
  if (!item) return false;
  if (bot.heldItem && bot.heldItem.name === item.name) return true;
  if (!(await equipBounded(item, 'hand'))) return false;
  await sleep(80);
  return true;
}

function findCraftingTable() {
  if (!bot || !bot.registry || typeof bot.findBlock !== 'function') return null;
  const block = bot.registry.blocksByName.crafting_table;
  if (!block) return null;
  try {
    return bot.findBlock({ matching: block.id, maxDistance: 8 }) || null;
  } catch (_err) {
    return null;
  }
}

function findPlaceSpot() {
  if (!bot || !bot.entity) return null;
  const base = bot.entity.position.floored();
  const offsets = [
    [1, 0],
    [-1, 0],
    [0, 1],
    [0, -1],
    [2, 0],
    [-2, 0],
    [0, 2],
    [0, -2],
    [1, 1],
    [-1, -1],
  ];
  for (const [dx, dz] of offsets) {
    const ground = bot.blockAt(base.offset(dx, -1, dz));
    const target = bot.blockAt(base.offset(dx, 0, dz));
    if (isSolidBlock(ground) && isReplaceable(target)) {
      return { reference: ground, face: new Vec3(0, 1, 0) };
    }
  }
  return null;
}

async function placeCraftingTable() {
  const existing = findCraftingTable();
  if (existing) return existing;
  const item = inventoryItem('crafting_table');
  if (!item) return null;
  if (!(await holdItem(item))) return null;
  const spot = findPlaceSpot();
  if (!spot) return null;
  try {
    await bot.placeBlock(spot.reference, spot.face);
    await sleep(250);
  } catch (err) {
    log(`стол: не удалось поставить (${err.message || err})`);
    return null;
  }
  return findCraftingTable();
}

async function gatherSimple(blockName, amount, radius = 24) {
  if (!bot || !bot.collectBlock || !bot.registry) return false;
  const block = bot.registry.blocksByName[blockName];
  if (!block) return false;
  const tier = requiredPickaxeTier(blockName);
  if (tier >= 0) {
    const pickaxe = bestPickaxeItem();
    if (!pickaxe || pickaxeTier(pickaxe.name) < tier) return false;
    await holdItem(pickaxe);
  }
  let want = Math.max(1, Math.trunc(Number(amount) || 1));
  let collected = 0;
  while (want > 0 && collected < 32) {
    const positions = bot.findBlocks({
      matching: block.id,
      maxDistance: radius,
      count: Math.min(16, want),
    });
    if (!positions.length) break;
    for (const position of positions) {
      const target = bot.blockAt(position);
      if (!target) continue;
      try {
        await bot.collectBlock.collect(target, { ignoreNoPath: true });
        collected += 1;
        want -= 1;
      } catch (err) {
        log(`gather ${blockName}: ${err.message || err}`);
      }
      if (want <= 0) break;
    }
  }
  return collected > 0;
}

function itemNameById(id) {
  if (!bot || !bot.registry || !bot.registry.items) return '';
  const item = bot.registry.items[id];
  return item ? item.name : '';
}

/**
 * Крафтит предмет, по пути добывая дерево/камень и делая стол.
 * Глубина ограничена, чтобы рецепт не ушёл в бесконечную рекурсию.
 */
async function craftItem(itemName, amount, options = {}) {
  if (!bot || !bot.inventory || typeof bot.recipesAll !== 'function') {
    return false;
  }
  const depth = Number(options.depth) || 0;
  if (depth > 6) return false;
  const item = bot.registry.itemsByName[itemName];
  if (!item) return false;
  const wanted = Math.max(1, Math.trunc(Number(amount) || 1));
  if (countItem(itemName) >= wanted) return true;

  const tableProvided = Object.prototype.hasOwnProperty.call(options, 'table');
  let table = tableProvided ? options.table : null;
  const readRecipes = (craftingTable) => {
    try {
      return bot
        .recipesAll(item.id, null, craftingTable || null)
        .filter((recipe) => !recipe.requiresTable || craftingTable)
        .sort(
          (left, right) =>
            Number(left.requiresTable) - Number(right.requiresTable)
        );
    } catch (_err) {
      return [];
    }
  };
  // Стол нужен не всегда: доски и палки крафтятся в 2×2. Не тратим дерево
  // на верстак, если предмет можно сделать без него.
  let recipes = readRecipes(table);
  if (!recipes.length && !tableProvided && !table) {
    table = await findOrMakeCraftingTable();
    if (table) recipes = readRecipes(table);
  }

  for (const recipe of recipes) {
    const resultCount = (recipe.result && recipe.result.count) || 1;
    const crafts = Math.max(1, Math.ceil(wanted / resultCount));
    const need = new Map();
    let usable = true;
    for (const delta of recipe.delta) {
      if (delta.count >= 0) continue;
      const name = itemNameById(delta.id);
      if (!name) {
        usable = false;
        break;
      }
      need.set(name, (need.get(name) || 0) + -delta.count * crafts);
    }
    if (!usable || !need.size) continue;

    let ready = true;
    for (const [name, quantity] of need) {
      if (countItem(name) >= quantity) continue;
      // Один общий путь: добыть сырьё, переплавить или скрафтить. Раньше
      // здесь были только брёвна и булыжник, поэтому ступени, стекло и
      // кирпич «не находились» даже при полном инвентаре ресурсов.
      if (await ensureMaterial(name, quantity, depth + 1)) continue;
      ready = false;
      break;
    }
    if (!ready) continue;
    try {
      await bot.craft(recipe, crafts, recipe.requiresTable ? table : null);
      await sleep(120);
      if (countItem(itemName) >= wanted) return true;
      return true;
    } catch (err) {
      log(`крафт ${itemName}: ${err.message || err}`);
    }
  }
  return false;
}

async function findOrMakeCraftingTable() {
  const existing = findCraftingTable();
  if (existing) return existing;
  if (inventoryItem('crafting_table')) {
    const placed = await placeCraftingTable();
    if (placed) return placed;
  }
  if (countItem('crafting_table') === 0) {
    const made = await craftItem('crafting_table', 1, {
      table: null,
      depth: 1,
    });
    if (made) return placeCraftingTable();
  }
  return null;
}

/** Проверяет/добывает нужную кирку и берёт подходящий инструмент в руку. */
async function ensureToolForBlock(blockName) {
  if (!bot || !bot.inventory) {
    return { ok: false, content: 'нет доступа к инвентарю' };
  }
  const tier = requiredPickaxeTier(blockName);
  const items = bot.inventory.items();
  if (tier < 0) {
    const preferred = /log|wood|planks|stem|hyphae/.test(blockName)
      ? bestItemFor(items, 'axe')
      : /dirt|sand|gravel|clay|snow/.test(blockName)
        ? bestItemFor(items, 'shovel')
        : null;
    if (preferred) await holdItem(preferred);
    return { ok: true, tool: preferred ? preferred.name : null };
  }
  const existing = bestPickaxeItem();
  if (existing && pickaxeTier(existing.name) >= tier) {
    await holdItem(existing);
    return { ok: true, tool: existing.name };
  }
  const start = existing ? pickaxeTier(existing.name) + 1 : 0;
  for (let level = Math.max(0, start); level <= tier; level += 1) {
    const name = PICKAXE_TIERS[level];
    if (!(await craftItem(name, 1))) continue;
    const made = inventoryItem(name);
    if (made) {
      await holdItem(made);
      if (pickaxeTier(made.name) >= tier) {
        return { ok: true, tool: made.name };
      }
    }
  }
  return {
    ok: false,
    tool: existing ? existing.name : null,
    content:
      `Для ${blockName} нужна кирка уровня ${PICKAXE_TIERS[tier]}, ` +
      'а подходящей нет и скрафтить её из того, что есть, не вышло. ' +
      'Нужно сначала добыть дерево/камень или получить кирку от игрока.',
  };
}

// --- шахта ступеньками ------------------------------------------------
// Копать строго под собой нельзя: бот проваливается в собственную яму,
// застревает в ней и теряет обзор. Спуск идёт «по принципу шахты»: шаг
// вперёд — ступенька вниз, всегда два блока высоты.
const MINE_DIRECTIONS = {
  north: { dx: 0, dz: -1, name: 'север' },
  south: { dx: 0, dz: 1, name: 'юг' },
  east: { dx: 1, dz: 0, name: 'восток' },
  west: { dx: -1, dz: 0, name: 'запад' },
};

/** Направление по взгляду бота: yaw 0 — юг (+z), 90° — запад (-x). */
function facingDirection(yaw) {
  const deg = ((Number(yaw) || 0) * 180) / Math.PI;
  const norm = ((deg % 360) + 360) % 360;
  if (norm >= 45 && norm < 135) return 'west';
  if (norm >= 135 && norm < 225) return 'north';
  if (norm >= 225 && norm < 315) return 'east';
  return 'south';
}

/**
 * Клетки спуска ступеньками. ``base`` — блок под ногами бота; первая
 * ступенька уходит на блок вперёд и на блок вниз, поэтому пустоты прямо
 * под текущей позицией не остаётся.
 */
function staircaseCells(base, direction, stepsToDig) {
  const cells = [];
  for (let step = 1; step <= stepsToDig; step += 1) {
    const x = base.x + direction.dx * step;
    const z = base.z + direction.dz * step;
    const y = base.y - step + 1;
    // Три блока на ступеньку: пол новой ступени, ноги и голова при шаге
    // вперёд. Без третьего блока тело упирается в потолок и спуск встаёт.
    cells.push({ x, y, z, kind: 'step' });
    cells.push({ x, y: y + 1, z, kind: 'step' });
    cells.push({ x, y: y + 2, z, kind: 'step' });
  }
  return cells;
}

/** Клетки горизонтального штрека на одном уровне с дном шахты. */
function tunnelCells(start, direction, length) {
  const cells = [];
  for (let step = 1; step <= length; step += 1) {
    const x = start.x + direction.dx * step;
    const z = start.z + direction.dz * step;
    cells.push({ x, y: start.y, z, kind: 'tunnel' });
    cells.push({ x, y: start.y + 1, z, kind: 'tunnel' });
  }
  return cells;
}

/** Блок прямо под ногами: копать его нельзя — бот упадёт в яму. */
function isUnderfootCell(position) {
  if (!bot || !bot.entity || !position) return false;
  const feet = bot.entity.position;
  const dx = Math.abs(Number(position.x) + 0.5 - feet.x);
  const dz = Math.abs(Number(position.z) + 0.5 - feet.z);
  return dx < 0.9 && dz < 0.9 && Number(position.y) < Math.floor(feet.y);
}

function blockIsAir(block) {
  return (
    !block ||
    block.name === 'air' ||
    block.name === 'cave_air' ||
    block.name === 'void_air' ||
    block.boundingBox === 'empty'
  );
}

/**
 * Инструмент только из инвентаря. Шахта не должна уходить в крафт кирки и
 * добычу дерева: это надолго, и весь спуск висел без ответа.
 */
async function holdMiningTool(blockName) {
  if (!bot || !bot.inventory) {
    return { ok: false, content: 'нет доступа к инвентарю' };
  }
  const tier = requiredPickaxeTier(blockName);
  const items = bot.inventory.items();
  if (tier < 0) {
    const shovel = /dirt|sand|gravel|clay|snow/.test(blockName)
      ? bestItemFor(items, 'shovel')
      : null;
    if (shovel) await holdItem(shovel);
    return { ok: true, tool: shovel ? shovel.name : null };
  }
  const pickaxe = bestPickaxeItem();
  if (pickaxe && pickaxeTier(pickaxe.name) >= tier) {
    await holdItem(pickaxe);
    return { ok: true, tool: pickaxe.name };
  }
  return {
    ok: false,
    content:
      `для ${blockName} нужна кирка уровня ${PICKAXE_TIERS[tier]}, ` +
      'а подходящей в инвентаре нет — шахту в камень не рою без инструмента',
  };
}

/** Один блок шахты: проверка на жидкость/осыпание, инструмент, удар. */
async function digMineCell(cell) {
  if (!bot || !bot.entity) return { ok: false, reason: 'нет соединения' };
  let block = null;
  try {
    block = bot.blockAt(new Vec3(cell.x, cell.y, cell.z));
  } catch (_err) {
    block = null;
  }
  if (blockIsAir(block)) return { ok: true, dug: false };
  if (/water|lava/.test(block.name)) {
    return { ok: false, reason: `${block.name} впереди — копать туда нельзя` };
  }
  if (!blockInReach(block)) {
    return {
      ok: false,
      reason: `${block.name} вне досягаемости — шахта здесь не пойдёт`,
    };
  }
  if (isFallingBlock(block.name)) {
    return {
      ok: false,
      reason: `${block.name} осыпется на голову — шахту здесь не рою`,
    };
  }
  const tool = await holdMiningTool(block.name);
  if (!tool.ok) return { ok: false, reason: tool.content };
  try {
    const look = bot.lookAt(
      new Vec3(cell.x + 0.5, cell.y + 0.5, cell.z + 0.5),
      true
    );
    look.catch(() => {});
    await Promise.race([look, sleep(2000)]);
    const digging = bot.dig(block);
    // Без таймаута bot.dig может ждать вечно (блок вне досягаемости,
    // сервер не подтверждает разрушение) — и вся шахта встаёт.
    digging.catch(() => {});
    await Promise.race([
      digging,
      sleep(15000).then(() => {
        throw new Error('блок не поддался за 15 с');
      }),
    ]);
  } catch (err) {
    try {
      bot.stopDigging();
    } catch (_stopErr) {
      // ничего не копала
    }
    return { ok: false, reason: err && err.message ? err.message : String(err) };
  }
  return { ok: true, dug: true, block: block.name };
}

/** Шаг вперёд в уже выкопанную клетку (ступеньку или штрек). */
async function stepIntoCell(cell, timeoutMs = 2500) {
  if (!bot || !bot.entity) return false;
  const stand = new Vec3(cell.x + 0.5, cell.y, cell.z + 0.5);
  try {
    const look = bot.lookAt(stand.offset(0, 1.2, 0), true);
    look.catch(() => {});
    await Promise.race([look, sleep(2000)]);
  } catch (_err) {
    // смотрим как получится
  }
  bot.setControlState('forward', true);
  const deadline = Date.now() + timeoutMs;
  try {
    while (Date.now() < deadline) {
      await sleep(60);
      if (!bot || !bot.entity) return false;
      const pos = bot.entity.position;
      if (Math.hypot(pos.x - stand.x, pos.z - stand.z) <= 0.45) break;
    }
  } finally {
    if (bot && typeof bot.setControlState === 'function') {
      bot.setControlState('forward', false);
    }
  }
  if (!bot || !bot.entity) return false;
  const pos = bot.entity.position;
  return Math.hypot(pos.x - stand.x, pos.z - stand.z) <= 0.9;
}

// --- возврат из шахты на поверхность -----------------------------------
// Застрять под землёй легко: ступеньки назад осыпались, штрек упёрся, а
// pathfinder через шахту не проходит. Выход строится лестницей вверх:
// впереди вровень с ногами остаётся пол, блоки над ним выкапываются, и шаг
// вперёд становится подъёмом на один блок. Свою голову тоже освобождаем —
// в двух блоках высоты прыжок обрезается о потолок.
const CLIMB_DIRECTIONS = ['north', 'east', 'south', 'west'];

function blockAtCell(cell) {
  if (!bot || !cell) return null;
  try {
    return bot.blockAt(new Vec3(cell.x, cell.y, cell.z));
  } catch (_err) {
    return null;
  }
}

/** Высота пола поверхности в столбце под точкой; null — не нашла. */
function columnSurfaceY(position, maxHeight = 160) {
  if (!bot || !bot.entity || !position) return null;
  const x = Math.floor(position.x);
  const z = Math.floor(position.z);
  const from = Math.floor(position.y);
  const top = Math.min(319, from + Math.max(1, Math.trunc(maxHeight)));
  // Немного ниже ног тоже смотрим: на поверхности бот стоит на верхнем
  // блоке, и без этого столбец считался бы «неизвестным».
  const bottom = Math.max(-64, from - 8);
  for (let y = top; y >= bottom; y -= 1) {
    const block = blockAtCell({ x, y, z });
    if (!block) return null;
    if (isSolidBlock(block)) return y + 1;
  }
  return null;
}

/** Бот ниже поверхности: над ней ещё есть блоки, а не открытое небо. */
function isUnderground(position) {
  if (!bot || !bot.entity) return false;
  const feet = position || bot.entity.position;
  const surface = columnSurfaceY(feet);
  if (surface !== null) return surface > Math.floor(feet.y);
  const above = blockAtCell({
    x: Math.floor(feet.x),
    y: Math.floor(feet.y) + 2,
    z: Math.floor(feet.z),
  });
  return isSolidBlock(above);
}

/** Прыжок вперёд на один блок вверх; проверяем, что подъём случился. */
async function climbJumpInto(stand, startY, attempts = 2) {
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    if (!bot || !bot.entity) return false;
    try {
      const look = bot.lookAt(stand.offset(0, 0.6, 0), true);
      look.catch(() => {});
      await Promise.race([look, sleep(1500)]);
    } catch (_err) {
      // смотрим как получится
    }
    try {
      bot.setControlState('forward', true);
      bot.setControlState('jump', true);
    } catch (_err) {
      return false;
    }
    try {
      const deadline = Date.now() + 1800;
      while (Date.now() < deadline) {
        await sleep(80);
        if (!bot || !bot.entity) return false;
        const position = bot.entity.position;
        if (
          position.y >= startY + 0.6 &&
          Math.hypot(position.x - stand.x, position.z - stand.z) <= 0.7
        ) {
          return true;
        }
      }
    } finally {
      try {
        bot.setControlState('jump', false);
      } catch (_err) {
        // соединение уже закрыто
      }
      try {
        bot.setControlState('forward', false);
      } catch (_err) {
        // соединение уже закрыто
      }
    }
  }
  return false;
}

/** Одна ступенька вверх в выбранном направлении. */
async function climbStepUp(pos, directionKey) {
  const direction = MINE_DIRECTIONS[directionKey];
  if (!direction) return { ok: false, reason: 'неизвестное направление' };
  const x = pos.x + direction.dx;
  const z = pos.z + direction.dz;
  const floor = blockAtCell({ x, y: pos.y, z });
  if (!isSolidBlock(floor) || /water|lava/.test(floor.name)) {
    return { ok: false, reason: 'впереди нет пола' };
  }
  // Над своей головой: тело на прыжке поднимается выше двух блоков.
  for (const y of [pos.y + 2, pos.y + 3]) {
    const result = await digMineCell({ x: pos.x, y, z: pos.z });
    if (!result.ok) return result;
  }
  // Впереди оставляем только пол, остальное расчищаем под рост.
  for (const y of [pos.y + 1, pos.y + 2, pos.y + 3]) {
    const result = await digMineCell({ x, y, z });
    if (!result.ok) return result;
  }
  const stand = new Vec3(x + 0.5, pos.y + 1, z + 0.5);
  const climbed = await climbJumpInto(stand, pos.y);
  if (!climbed) return { ok: false, reason: 'не смогла встать на ступеньку' };
  return { ok: true };
}

/**
 * Выбраться из шахты на поверхность. Строит лестницу вверх от текущей
 * позиции, а если впереди нет пола (пещера, обрыв) — честно сообщает, где
 * остановилась, чтобы хозяин мог подойти.
 */
async function climbToSurface(input) {
  if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
  const args = input || {};
  const maxSteps = Math.trunc(clampNumber(args.steps, 1, 64, 40));
  const startFeet = bot.entity.position.floored();
  const startY = startFeet.y;
  // Высоту поверхности берём один раз: собственная лестница пробивает
  // потолок, и пересчёт по текущему столбцу считал бы ее уже снаружи.
  const surface = columnSurfaceY(startFeet);
  log(
    `Выход на поверхность: стою на ${positionText(bot.entity.position)}, ` +
      `поверхность ${surface === null ? 'неизвестна' : surface}`
  );
  if (surface === null) {
    return {
      ok: false,
      content:
        'Не вижу, где поверхность над шахтой — не могу построить лестницу наверх.',
      data: { climbed: 0, surface: null },
    };
  }
  if (surface <= startY) {
    return {
      ok: true,
      content: `Уже на поверхности, стою на ${positionText(bot.entity.position)}.`,
      data: { climbed: 0, surface },
    };
  }
  const token = startAutonomy('climb', Math.min(3600, 45 + maxSteps * 4));
  let done = 0;
  let reason = '';
  try {
    if (bot.pathfinder) clearBotGoal(null, true);
    let directionKey = facingDirection(bot.entity.yaw);
    while (done < maxSteps) {
      if (autonomy.token !== token) {
        reason = 'остановлена';
        break;
      }
      const position = bot.entity.position;
      if (position.y >= surface - 0.6) break;
      const enemy = findHostile();
      if (enemy) {
        reason = `рядом враждебный моб (${enemy.name || '?'})`;
        break;
      }
      const pos = position.floored();
      const order = [
        directionKey,
        ...CLIMB_DIRECTIONS.filter((key) => key !== directionKey),
      ];
      let climbed = false;
      let lastReason = '';
      for (const key of order) {
        if (autonomy.token !== token) break;
        const result = await climbStepUp(pos, key);
        if (!result.ok) {
          lastReason = result.reason || '';
          continue;
        }
        climbed = true;
        directionKey = key;
        break;
      }
      if (!climbed) {
        if (autonomy.token !== token) {
          reason = 'остановлена';
        } else {
          reason = lastReason || 'не нашла, куда шагнуть наверх';
        }
        break;
      }
      done += 1;
      if (done % 3 === 0) {
        log(
          `Выход на поверхность: ${done} шагов, стою на ` +
            positionText(bot.entity.position)
        );
      }
    }
  } finally {
    if (autonomy.token === token) stopAutonomy();
  }
  const pos = bot && bot.entity ? bot.entity.position : null;
  const climbedUp = pos ? Math.max(0, pos.y - startY) : 0;
  const reached = pos ? pos.y >= surface - 0.6 : false;
  const where = pos ? `, стою на ${positionText(pos)}` : '';
  return {
    ok: done > 0 && (reached || climbedUp >= 1),
    content: reached
      ? `Выбралась из шахты на поверхность: ${done} ступенек вверх, ` +
        `поднялась на ${climbedUp.toFixed(0)} блоков${where}.`
      : done > 0
        ? `Поднялась на ${climbedUp.toFixed(0)} блоков (${done} ступенек), ` +
          `но поверхность выше${where}. Остановилась: ` +
          `${reason || 'не закончила подъём'}.`
        : `Не смогла выбраться из шахты${where}: ` +
          `${reason || 'не нашла, куда шагнуть наверх'}.`,
    data: {
      climbed: done,
      up: Math.round(climbedUp),
      surface,
      reached,
      stopped: reason || null,
      position: pos ? { x: pos.x, y: pos.y, z: pos.z } : null,
    },
  };
}

async function mineShaft(input) {
  if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
  const args = input || {};
  const depth = Math.trunc(clampNumber(args.depth, 1, 32, 6));
  const length = Math.trunc(clampNumber(args.length, 0, 64, 8));
  const wanted = String(args.direction || '').trim().toLowerCase();
  const directionKey = MINE_DIRECTIONS[wanted]
    ? wanted
    : facingDirection(bot.entity.yaw);
  const direction = MINE_DIRECTIONS[directionKey];
  const feet = bot.entity.position.floored();
  const base = new Vec3(feet.x, feet.y - 1, feet.z);
  const steps = staircaseCells(base, direction, depth);
  const bottom = new Vec3(
    base.x + direction.dx * depth,
    base.y - depth + 1,
    base.z + direction.dz * depth
  );
  const tunnel = tunnelCells(bottom, direction, length);
  const token = startAutonomy(
    `mine:${directionKey}`,
    Math.min(3600, 30 + steps.length * 3 + tunnel.length * 2)
  );
  log(
    `Шахта: старт на ${direction.name}, ${depth} ступенек, ` +
      `${length} блоков штрека, стою на ${positionText(bot.entity.position)}`
  );
  if (bot.entity) {
    acknowledge(
      `Приняла: копаю шахту на ${direction.name}, ${depth} ступенек` +
        (length ? ` и ${length} вперёд` : '')
    );
  }
  let dug = 0;
  let empty = 0;
  let stepsDone = 0;
  let tunnelDone = 0;
  let stopReason = '';
  try {
    if (bot.pathfinder) clearBotGoal(null, true);
    for (let index = 0; index < steps.length; index += 1) {
      if (autonomy.token !== token) {
        stopReason = 'остановлена';
        break;
      }
      const stairEnemy = findHostile();
      if (stairEnemy) {
        stopReason = `рядом враждебный моб (${stairEnemy.name || '?'})`;
        break;
      }
      const cell = steps[index];
      // Опора под ступенькой должна быть на месте: иначе шаг вперёд — это
      // падение в пещеру, а не спуск в шахту.
      if (index % 3 === 0) {
        const floor = (() => {
          try {
            return bot.blockAt(new Vec3(cell.x, cell.y - 1, cell.z));
          } catch (_err) {
            return null;
          }
        })();
        if (blockIsAir(floor) || (floor && /water|lava/.test(floor.name))) {
          stopReason = 'под следующей ступенькой пустота или жидкость';
          break;
        }
      }
      const result = await digMineCell(cell);
      if (!result.ok) {
        stopReason = result.reason;
        break;
      }
      if (result.dug) dug += 1;
      else empty += 1;
      if (index % 3 === 0) {
        log(`Шахта: ступенька ${stepsDone + 1}/${depth}`);
      }
      // После трёх блоков ступеньки шагаем в неё: так спуск идёт вперёд,
      // а не вниз на месте.
      if (index % 3 === 2) {
        log(`Шахта: шагаю на ступеньку ${stepsDone + 1}`);
        const ok = await stepIntoCell({ x: cell.x, y: cell.y - 2, z: cell.z });
        if (!ok) {
          stopReason = 'не смогла шагнуть на ступеньку';
          break;
        }
        stepsDone += 1;
      }
    }
    if (!stopReason || stopReason === 'остановлена') {
      for (let index = 0; index < tunnel.length; index += 1) {
        if (autonomy.token !== token) {
          stopReason = 'остановлена';
          break;
        }
        const tunnelEnemy = findHostile();
        if (tunnelEnemy) {
          stopReason = `рядом враждебный моб (${tunnelEnemy.name || '?'})`;
          break;
        }
        const cell = tunnel[index];
        if (index % 2 === 0) {
          const floor = (() => {
            try {
              return bot.blockAt(new Vec3(cell.x, cell.y - 1, cell.z));
            } catch (_err) {
              return null;
            }
          })();
          if (blockIsAir(floor) || (floor && /water|lava/.test(floor.name))) {
            stopReason = 'впереди в штреке обрыв или жидкость';
            break;
          }
        }
        const result = await digMineCell(cell);
        if (!result.ok) {
          stopReason = result.reason;
          break;
        }
        if (result.dug) dug += 1;
        else empty += 1;
        if (index % 2 === 1) {
          const ok = await stepIntoCell({ x: cell.x, y: cell.y, z: cell.z });
          if (!ok) {
            stopReason = 'не смогла пройти по штреку';
            break;
          }
          tunnelDone += 1;
        }
      }
    }
  } finally {
    if (autonomy.token === token) stopAutonomy();
  }
  // Застряла под землёй: сама строит лестницу наверх, а не ждёт хозяина.
  let escape = null;
  if (
    stopReason &&
    stopReason !== 'остановлена' &&
    bot &&
    bot.entity &&
    (isUnderground() || isTrappedInPit())
  ) {
    log(`Шахта: застряла (${stopReason}) — выбираюсь на поверхность`);
    try {
      escape = await climbToSurface({ steps: 40 });
    } catch (err) {
      escape = {
        ok: false,
        content: `Выбраться не удалось: ${err && err.message ? err.message : err}`,
        data: { climbed: 0 },
      };
    }
  }
  const escapeNote = escape ? ` ${escape.content}` : '';
  const pos = bot && bot.entity ? bot.entity.position : null;
  const done = `${stepsDone}/${depth} ступенек` +
    (length ? `, ${tunnelDone}/${length} блоков штрека` : '');
  return {
    ok: stepsDone > 0 || tunnelDone > 0,
    content: (stopReason && stopReason !== 'остановлена'
      ? `Шахта на ${direction.name}: ${done}, разбито ${dug} блоков. ` +
        `Остановилась: ${stopReason}${pos ? `, стою на ${positionText(pos)}` : ''}.`
      : `Шахта на ${direction.name}: ${done}, разбито ${dug} блоков, ` +
        `пустых ${empty}.${pos ? ` Стою на ${positionText(pos)}.` : ''}`) +
      escapeNote,
    data: {
      direction: directionKey,
      depth,
      length,
      steps: stepsDone,
      tunnel: tunnelDone,
      dug,
      empty,
      stopped: stopReason || null,
      position: pos ? { x: pos.x, y: pos.y, z: pos.z } : null,
      escape: escape
        ? { ...(escape.data || {}), ok: Boolean(escape.ok) }
        : null,
    },
  };
}

function normalizeBlockName(value, fallback = '') {
  const text = String(value || '')
    .trim()
    .toLowerCase()
    .replace(/\s+/g, '_');
  return text || fallback;
}

// Блоки, которые падают без опоры под каждым блоком: песок, гравий и
// порошковый бетон. Стены, крышу или висячий пол из них не поставить —
// блок сразу осыпается. Песчаник и кирпич уже держатся.
const FALLING_BLOCKS = new Set([
  'sand',
  'red_sand',
  'gravel',
  'suspicious_sand',
  'suspicious_gravel',
]);

function isFallingBlock(name) {
  const text = normalizeBlockName(name).replace(/^minecraft:/, '');
  return FALLING_BLOCKS.has(text) || text.endsWith('_concrete_powder');
}

function inventoryBuildingOptions(limit = 8) {
  const counts = inventoryCounts();
  const options = [];
  for (const [name, count] of Object.entries(counts)) {
    const block = bot && bot.registry && bot.registry.blocksByName[name];
    if (!block || !count || block.boundingBox !== 'block') continue;
    if (isFallingBlock(name)) continue;
    options.push({ name, count });
  }
  options.sort((a, b) => b.count - a.count);
  return options.slice(0, limit);
}

function describeBuildingOptions(options) {
  if (!options.length) return 'строительных блоков в инвентаре нет';
  return options.map((item) => `${item.name} ×${item.count}`).join(', ');
}

function bestBuildingMaterial(input) {
  const requested = normalizeBlockName(input && input.material);
  if (requested) return requested;
  const counts = inventoryCounts();
  const preferred = [
    'oak_planks',
    'spruce_planks',
    'birch_planks',
    'jungle_planks',
    'acacia_planks',
    'dark_oak_planks',
    'mangrove_planks',
    'cherry_planks',
    'bamboo_planks',
    'crimson_planks',
    'warped_planks',
    'cobblestone',
    'stone_bricks',
    'bricks',
    'sandstone',
    'oak_log',
    'dirt',
  ];
  let best = '';
  let bestCount = 0;
  for (const name of preferred) {
    const count = counts[name] || 0;
    if (count > bestCount) {
      best = name;
      bestCount = count;
    }
  }
  return best || 'oak_planks';
}

function groundLevelAt(x, z, fromY) {
  if (!bot || !bot.entity) return fromY - 1;
  const feet = bot.entity.position.floored();
  const dx = Math.round(x - feet.x);
  const dz = Math.round(z - feet.z);
  for (let y = fromY; y >= fromY - 8; y -= 1) {
    const block = bot.blockAt(feet.offset(dx, y - feet.y, dz));
    if (isSolidBlock(block)) return y;
  }
  return fromY - 1;
}

function planBuild(input) {
  if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
  const options = input || {};
  const shape = String(options.shape || 'house').toLowerCase();
  const minSide = shape === 'house' || shape === 'tower' ? 3 : 1;
  const width = Math.trunc(clampNumber(options.width, minSide, 16, 5));
  const depth = Math.trunc(clampNumber(options.depth, minSide, 16, 5));
  const height = Math.trunc(clampNumber(options.height, 1, 4, 3));
  const material = bestBuildingMaterial(options);
  const roofMaterial = normalizeBlockName(options.roof_material, material);
  const foundationMaterial = normalizeBlockName(
    options.foundation_material,
    material
  );
  for (const [label, name] of [
    ['блок стен', material],
    ['блок крыши', roofMaterial],
    ['блок фундамента', foundationMaterial],
  ]) {
    if (!bot.registry.blocksByName[name]) {
      throw new Error(`неизвестный ${label}: ${name}`);
    }
  }
  const feet = bot.entity.position.floored();
  const basisYaw = bot.entity.yaw;
  const yaw = Math.round(basisYaw / (Math.PI / 2)) * (Math.PI / 2);
  // Считаем базис заранее, чтобы origin тоже был целым и предсказуемым.
  const forward = {
    x: Math.round(-Math.sin(yaw)),
    z: Math.round(Math.cos(yaw)),
  };
  const right = { x: -forward.z, z: forward.x };
  const projected = {
    x: feet.x + forward.x * 3 - right.x * Math.floor((width - 1) / 2),
    y: feet.y,
    z: feet.z + forward.z * 3 - right.z * Math.floor((width - 1) / 2),
  };
  // Ровное место ищем заранее: лучше пройти лишние шаги, чем срезать холм.
  const flatSite =
    options.flat_site === false
      ? null
      : findFlatSite(width + 2, depth + 2, { from: feet });
  // Пятно строится от origin вправо/вперёд, а findFlatSite вернул его
  // левый ближний угол: сдвигаем origin так, чтобы дом целиком лёг на ровное.
  let provisional = projected;
  if (flatSite) {
    const minX =
      Math.min(0, right.x * (width - 1)) + Math.min(0, forward.x * (depth - 1));
    const minZ =
      Math.min(0, right.z * (width - 1)) + Math.min(0, forward.z * (depth - 1));
    provisional = {
      x: flatSite.x - minX,
      y: feet.y,
      z: flatSite.z - minZ,
    };
  }

  // Смотрим рельеф под всем пятном постройки: дом ставим на самый высокий
  // грунт, а промежутки снизу закрываем фундаментом. Иначе стены висят в
  // воздухе на склоне.
  const grounds = new Map();
  let maxGround = feet.y - 1;
  for (let lx = 0; lx < width; lx += 1) {
    for (let lz = 0; lz < depth; lz += 1) {
      const x = provisional.x + right.x * lx + forward.x * lz;
      const z = provisional.z + right.z * lx + forward.z * lz;
      const ground = groundLevelAt(x, z, feet.y);
      grounds.set(`${lx},${lz}`, ground);
      if (ground > maxGround) maxGround = ground;
    }
  }
  const baseY = maxGround + 1;
  const origin = { ...provisional, y: baseY };
  const plan = buildBlueprint({
    shape,
    width,
    depth,
    height,
    material,
    roofMaterial,
    windows: options.windows === true,
    windowMaterial: normalizeBlockName(options.window_material, 'glass'),
    origin,
    yaw,
  });

  const maxFoundation = Math.trunc(
    clampNumber(options.foundation_depth, 0, 8, 4)
  );
  const seen = new Set(plan.cells.map((cell) => `${cell.x},${cell.y},${cell.z}`));
  let foundationCount = 0;
  for (let lx = 0; lx < width; lx += 1) {
    for (let lz = 0; lz < depth; lz += 1) {
      const x = origin.x + right.x * lx + forward.x * lz;
      const z = origin.z + right.z * lx + forward.z * lz;
      const hasBase = plan.cells.some(
        (cell) => cell.x === x && cell.z === z && cell.y === baseY
      );
      if (!hasBase) continue;
      const ground = grounds.get(`${lx},${lz}`);
      const lowest = Math.max(ground + 1, baseY - maxFoundation);
      for (let y = lowest; y < baseY; y += 1) {
        const key = `${x},${y},${z}`;
        if (seen.has(key)) continue;
        seen.add(key);
        plan.cells.push({
          x,
          y,
          z,
          block: foundationMaterial,
          kind: 'foundation',
        });
        foundationCount += 1;
      }
    }
  }
  plan.cells.sort((a, b) => a.y - b.y || a.z - b.z || a.x - b.x);
  plan.materials = {};
  for (const cell of plan.cells) {
    plan.materials[cell.block] = (plan.materials[cell.block] || 0) + 1;
  }
  plan.cellCount = plan.cells.length;
  plan.site = flatSite || null;
  plan.foundation = {
    block: foundationMaterial,
    cells: foundationCount,
    min_ground: Math.min(...grounds.values()),
    max_ground: maxGround,
    base_y: baseY,
  };
  return plan;
}

async function prepareBuild(plan) {
  if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
  const needed = {};
  const blocked = [];
  const skipped = [];
  const base = bot.entity.position.floored();
  for (const cell of plan.cells) {
    const position = base.offset(
      cell.x - base.x,
      cell.y - base.y,
      cell.z - base.z
    );
    const current = bot.blockAt(position);
    if (current && current.name === cell.block) {
      skipped.push(cell);
      continue;
    }
    if (!isReplaceable(current)) {
      blocked.push(cell);
      continue;
    }
    needed[cell.block] = (needed[cell.block] || 0) + 1;
  }
  const inventory = inventoryCounts();
  const missing = {};
  for (const [name, count] of Object.entries(needed)) {
    const lack = count - (inventory[name] || 0);
    if (lack > 0) missing[name] = lack;
  }
  return { needed, missing, blocked, skipped };
}

// --------------------------------------------------------- материалы и печь
//: Откуда брать предмет в мире. Только природные блоки: чужие постройки
//: ради материала не разбираем. Ключ — предмет в инвентаре, значение — блоки,
//: при добыче которых он выпадает.
const GATHER_BLOCKS = {
  cobblestone: ['cobblestone', 'stone'],
  sand: ['sand'],
  red_sand: ['red_sand'],
  gravel: ['gravel'],
  dirt: ['dirt'],
  clay_ball: ['clay'],
  coal: ['coal_ore', 'deepslate_coal_ore'],
  raw_iron: ['iron_ore', 'deepslate_iron_ore'],
  raw_copper: ['copper_ore', 'deepslate_copper_ore'],
  raw_gold: ['gold_ore', 'deepslate_gold_ore'],
  redstone: ['redstone_ore', 'deepslate_redstone_ore'],
  diamond: ['diamond_ore', 'deepslate_diamond_ore'],
  emerald: ['emerald_ore', 'deepslate_emerald_ore'],
  lapis_lazuli: ['lapis_ore', 'deepslate_lapis_ore'],
  quartz: ['nether_quartz_ore'],
  glowstone: ['glowstone'],
  amethyst_shard: ['amethyst_cluster'],
  cobbled_deepslate: ['deepslate'],
  flint: ['gravel'],
  obsidian: ['obsidian'],
  netherrack: ['netherrack'],
  basalt: ['basalt'],
  blackstone: ['blackstone'],
  snowball: ['snow_block'],
  end_stone: ['end_stone'],
};

//: Выход печи → что кладём в неё. Порядок — предпочтение источников.
const SMELT_SOURCES = {
  glass: ['sand', 'red_sand'],
  stone: ['cobblestone'],
  smooth_stone: ['stone'],
  brick: ['clay_ball'],
  terracotta: ['clay_ball'],
  charcoal: [
    'oak_log',
    'spruce_log',
    'birch_log',
    'jungle_log',
    'acacia_log',
    'dark_oak_log',
    'mangrove_log',
    'cherry_log',
  ],
  iron_ingot: ['raw_iron', 'iron_ore'],
  copper_ingot: ['raw_copper', 'copper_ore'],
  gold_ingot: ['raw_gold', 'gold_ore'],
};

//: Сколько времени максимум тратим на самостоятельную заготовку.
const MAX_PROVISION_MS = 15 * 60 * 1000;

function isLogItem(name) {
  return /(?:^|_)(?:log|stem|wood|hyphae)$/.test(String(name || ''));
}

/** Блоки, которые дают этот предмет при добыче. */
function gatherBlocksFor(name) {
  const item = String(name || '');
  if (!item) return [];
  if (isLogItem(item)) return [item];
  return GATHER_BLOCKS[item] || [];
}

/** Чем плавить этот предмет; пусто — не плавится. */
function smeltSourcesFor(name) {
  const sources = SMELT_SOURCES[String(name || '')];
  return sources ? [...sources] : [];
}

/** Не даём «жизни» и блужданию перебить заготовку материалов. */
function keepBusy(label) {
  if (autonomy.label === label) return;
  if (autonomy.label) return; // чужую задачу не перебиваем
  startAutonomy(label, 300);
}

async function gatherForItem(name, amount, options = {}) {
  const blocks = gatherBlocksFor(name);
  if (!blocks.length) return countItem(name) >= amount;
  const deadline = Number(options.deadline) || 0;
  for (const blockName of blocks) {
    if (countItem(name) >= amount) return true;
    if (deadline && Date.now() > deadline) return false;
    // Кирку нужного уровня добываем сами: без неё камень и руда не даются.
    const tool = await ensureToolForBlock(blockName);
    if (!tool.ok) {
      log(`добыча ${blockName}: ${tool.content || 'нет инструмента'}`);
      continue;
    }
    for (let attempt = 0; attempt < 4; attempt += 1) {
      const have = countItem(name);
      if (have >= amount) break;
      keepBusy('build:gather');
      await gatherSimple(blockName, Math.max(1, amount - have));
      if (countItem(name) <= have) break; // блоки кончились или не даются
    }
    if (countItem(name) >= amount) return true;
  }
  return countItem(name) >= amount;
}

function findFurnaceBlock() {
  if (!bot || !bot.registry || typeof bot.findBlock !== 'function') return null;
  const block = bot.registry.blocksByName.furnace;
  if (!block) return null;
  try {
    return bot.findBlock({ matching: block.id, maxDistance: 16 }) || null;
  } catch (_err) {
    return null;
  }
}

/** Ставит печь рядом: существующую не трогаем, новую крафтим из булыжника. */
async function ensureFurnaceBlock() {
  const existing = findFurnaceBlock();
  if (existing) return existing;
  if (countItem('furnace') === 0) {
    await craftItem('furnace', 1);
  }
  const item = inventoryItem('furnace');
  if (!item) return null;
  if (!(await holdItem(item))) return null;
  const spot = findPlaceSpot();
  if (!spot) return null;
  try {
    await bot.placeBlock(spot.reference, spot.face);
    await sleep(400);
  } catch (err) {
    log(`печь: не удалось поставить (${err.message || err})`);
    return null;
  }
  return findFurnaceBlock();
}

/** Топливо и его расход: уголь — 8 предметов, доски/брёвна — 1.5. */
function pickFuel(batch) {
  if (!bot || !bot.inventory) return null;
  const options = [];
  for (const item of bot.inventory.items()) {
    const name = item.name;
    let per = 0;
    if (name === 'coal' || name === 'charcoal') per = 8;
    else if (name.endsWith('_planks') || isLogItem(name)) per = 1.5;
    else if (name === 'stick') per = 0.5;
    else if (name === 'bamboo') per = 0.25;
    if (per > 0) options.push({ name, per, have: item.count });
  }
  options.sort((left, right) => right.per - left.per || right.have - left.have);
  for (const option of options) {
    const need = Math.max(1, Math.ceil(batch / option.per));
    if (option.have >= need) return { ...option, count: need };
  }
  // Топлива мало — пустим то, что есть, и продолжим после новой порции.
  const fallback = options[0];
  return fallback ? { ...fallback, count: fallback.have } : null;
}

async function ensureFuel(batch) {
  const fuel = pickFuel(batch);
  if (fuel) return fuel;
  if (await ensureMaterial('oak_planks', 2)) return pickFuel(batch);
  return null;
}

/**
 * Плавит предмет в печи и складывает результат в инвентарь.
 * Печь и топливо добываются сами: уголь ищем в мире, иначе жжём доски.
 */
async function smeltItem(output, amount, depth = 0) {
  if (countItem(output) >= amount) return true;
  const sources = smeltSourcesFor(output);
  if (!sources.length) return false;
  let inputName = '';
  const need = amount - countItem(output);
  for (const source of sources) {
    if (await ensureMaterial(source, need, depth + 1)) {
      inputName = source;
      break;
    }
  }
  if (!inputName) return false;
  const furnaceBlock = await ensureFurnaceBlock();
  if (!furnaceBlock) {
    log(`печь ${output}: нет печи и не удалось поставить`);
    return false;
  }
  let remaining = amount - countItem(output);
  let guard = 0;
  while (remaining > 0 && guard < 32) {
    guard += 1;
    keepBusy('build:smelt');
    const batch = Math.min(64, remaining, countItem(inputName));
    if (batch <= 0) break;
    const fuel = await ensureFuel(batch);
    if (!fuel) {
      log(`печь ${output}: нет топлива`);
      break;
    }
    let furnace;
    try {
      furnace = await bot.openFurnace(furnaceBlock);
    } catch (err) {
      log(`печь ${output}: не открылась (${err.message || err})`);
      break;
    }
    try {
      const inputItem = inventoryItem(inputName);
      const fuelItem = inventoryItem(fuel.name);
      if (!inputItem || !fuelItem) break;
      await furnace.putInput(inputItem.type, null, batch);
      await furnace.putFuel(fuelItem.type, null, fuel.count);
      const deadline = Date.now() + batch * 11000 + 20000;
      let got = 0;
      while (Date.now() < deadline && got < batch) {
        await sleep(1000);
        keepBusy('build:smelt');
        const out = furnace.outputItem();
        if (out && out.count) {
          got += out.count;
          try {
            await furnace.takeOutput();
          } catch (_takeErr) {
            // окно могло закрыться — выйдем по таймауту
          }
        }
      }
      remaining = amount - countItem(output);
    } catch (err) {
      log(`печь ${output}: ${err.message || err}`);
      break;
    } finally {
      try {
        furnace.close();
      } catch (_closeErr) {
        // уже закрыта
      }
    }
  }
  return countItem(output) >= amount;
}

/**
 * Добивает предмет до нужного количества любым доступным способом:
 * инвентарь → добыча → плавка → крафт (рекурсивно).
 */
async function ensureMaterial(name, amount, depth = 0) {
  const item = String(name || '');
  const target = Math.max(1, Math.trunc(Number(amount) || 1));
  if (!item) return false;
  if (countItem(item) >= target) return true;
  if (depth > 8) return false;
  // Ведро с водой не крафтится: сначала вёдра, потом наполняем у воды.
  if (item === 'water_bucket') return ensureWaterBuckets(target, depth + 1);
  if (await gatherForItem(item, target)) return true;
  if (smeltSourcesFor(item).length && (await smeltItem(item, target, depth + 1))) {
    return true;
  }
  if (await craftItem(item, target, { depth: depth + 1 })) return true;
  return countItem(item) >= target;
}

// --- память о бесконечном источнике воды -------------------------------
//: Бассейн 2×2 или найденный природный источник записывается на диск:
//: после перезапуска его не надо искать заново.
const BASIN_FILE =
  process.env.NEMUS_WATER_BASIN_FILE ||
  path.join(__dirname, 'data', 'water_basin.json');
let waterBasin = null;
let waterBasinLoaded = false;

function loadWaterBasin() {
  if (!waterBasinLoaded) {
    waterBasinLoaded = true;
    try {
      const data = JSON.parse(fs.readFileSync(BASIN_FILE, 'utf8'));
      if (
        data &&
        Number.isFinite(Number(data.x)) &&
        Number.isFinite(Number(data.y)) &&
        Number.isFinite(Number(data.z))
      ) {
        waterBasin = {
          x: Math.trunc(Number(data.x)),
          y: Math.trunc(Number(data.y)),
          z: Math.trunc(Number(data.z)),
        };
      }
    } catch (_err) {
      waterBasin = null;
    }
  }
  return waterBasin;
}

function rememberWaterBasin(position) {
  if (!position) return;
  waterBasin = {
    x: Math.floor(position.x),
    y: Math.floor(position.y),
    z: Math.floor(position.z),
  };
  waterBasinLoaded = true;
  try {
    fs.mkdirSync(path.dirname(BASIN_FILE), { recursive: true });
    fs.writeFileSync(BASIN_FILE, JSON.stringify(waterBasin, null, 2), 'utf8');
    log(
      `Вода: запомнила источник ${waterBasin.x},${waterBasin.y},${waterBasin.z}`
    );
  } catch (err) {
    log(`Вода: не смогла запомнить бассейн (${err.message || err})`);
  }
}

function forgetWaterBasin(reason) {
  if (!waterBasin) return;
  log(
    `Вода: забываю источник ${waterBasin.x},${waterBasin.y},${waterBasin.z}` +
      (reason ? ` (${reason})` : '')
  );
  waterBasin = null;
  try {
    fs.rmSync(BASIN_FILE, { force: true });
  } catch (_err) {
    // файла уже нет
  }
}

function isWaterBlockAt(position) {
  if (!position) return false;
  try {
    const block = bot.blockAt(position);
    return Boolean(block && /water/.test(block.name));
  } catch (_err) {
    return false;
  }
}

/**
 * Бесконечный источник: у клетки есть хотя бы два соседних источника —
 * после набора ведра вода возвращается сама.
 */
function isInfiniteWaterSource(position) {
  if (!position || !isWaterBlockAt(position)) return false;
  const sides = [
    [1, 0],
    [-1, 0],
    [0, 1],
    [0, -1],
  ];
  let neighbours = 0;
  for (const [dx, dz] of sides) {
    if (isWaterBlockAt(position.offset(dx, 0, dz))) neighbours += 1;
  }
  return neighbours >= 2;
}

/** Ищет ближайшую воду, которая восстанавливается после набора ведра. */
function findInfiniteWaterSource() {
  if (!bot || !bot.entity) return null;
  // Сначала — запомненный бассейн: без сканирования окрестностей.
  const remembered = loadWaterBasin();
  if (remembered) {
    const position = new Vec3(remembered.x, remembered.y, remembered.z);
    const distance = position.distanceTo(bot.entity.position);
    if (distance <= 48) {
      if (isInfiniteWaterSource(position) || isWaterBlockAt(position)) {
        return position;
      }
      forgetWaterBasin('воды на месте нет');
    }
  }
  const water =
    bot.registry && bot.registry.blocksByName && bot.registry.blocksByName.water;
  let positions = [];
  try {
    if (typeof bot.findBlocks === 'function' && water) {
      positions =
        bot.findBlocks({ matching: water.id, maxDistance: 32, count: 96 }) || [];
    }
  } catch (_err) {
    positions = [];
  }
  if (!positions.length) {
    try {
      const one = bot.findBlock({
        matching: water ? water.id : 'water',
        maxDistance: 32,
      });
      if (one && one.position) positions = [one.position];
    } catch (_err) {
      positions = [];
    }
  }
  for (const position of positions) {
    if (isInfiniteWaterSource(position)) {
      rememberWaterBasin(position);
      return position;
    }
  }
  return null;
}

/** Ровная площадка 2×2 рядом: четыре твёрдых блока и воздух сверху. */
function findBasinSite() {
  if (!bot || !bot.entity) return null;
  const feet = bot.entity.position.floored();
  for (let radius = 1; radius <= 4; radius += 1) {
    for (let dx = -radius; dx <= radius; dx += 1) {
      for (let dz = -radius; dz <= radius; dz += 1) {
        const x = feet.x + dx;
        const z = feet.z + dz;
        const y = feet.y - 1;
        // Не роем под собой: бот провалится в свой же бассейн.
        if (
          feet.x >= x &&
          feet.x <= x + 1 &&
          feet.z >= z &&
          feet.z <= z + 1
        ) {
          continue;
        }
        const cells = [
          new Vec3(x, y, z),
          new Vec3(x + 1, y, z),
          new Vec3(x, y, z + 1),
          new Vec3(x + 1, y, z + 1),
        ];
        const solid = cells.every((position) => isSolidBlock(bot.blockAt(position)));
        if (!solid) continue;
        const clear = cells.every((position) => {
          const above = position.offset(0, 1, 0);
          return isReplaceable(bot.blockAt(above));
        });
        if (clear) return { x, y, z };
      }
    }
  }
  return null;
}

/**
 * Делает бесконечный источник 2×2: копает четыре ямки и засевает их двумя
 * ведрами по диагонали — остальные клетки становятся источниками сами.
 * Нужны два уже набранных ведра: природная вода расходуется один раз.
 */
async function ensureWaterBasin() {
  if (findInfiniteWaterSource()) return true;
  if (countItem('water_bucket') < 2) return false;
  const site = findBasinSite();
  if (!site) return false;
  const cells = [
    [0, 0],
    [1, 0],
    [0, 1],
    [1, 1],
  ];
  for (const [dx, dz] of cells) {
    const position = new Vec3(site.x + dx, site.y, site.z + dz);
    const block = bot.blockAt(position);
    if (!block || isReplaceable(block)) continue;
    const tool = await ensureToolForBlock(block.name);
    if (!tool.ok || !(await clearBuildObstacle(block))) return false;
  }
  const first = await placeCellAt(new Vec3(site.x, site.y, site.z), 'water_bucket');
  const second = await placeCellAt(
    new Vec3(site.x + 1, site.y, site.z + 1),
    'water_bucket'
  );
  if (!first || !second) return false;
  await sleep(1200);
  const ready = cells.every(([dx, dz]) =>
    isWaterBlockAt(new Vec3(site.x + dx, site.y, site.z + dz))
  );
  log(
    `Вода: источник 2×2 ${ready ? 'готов' : 'не заполнился'} ` +
      `у ${site.x},${site.y},${site.z}`
  );
  if (ready) rememberWaterBasin(new Vec3(site.x, site.y, site.z));
  return Boolean(ready && findInfiniteWaterSource());
}

/** Наполняет пустое ведро; бесконечный источник не расходуется. */
async function fillBucketFromWater() {
  if (!bot || !bot.entity || !bot.inventory) return false;
  if (countItem('bucket') < 1) return false;
  let source = findInfiniteWaterSource();
  if (!source) {
    await ensureWaterBasin();
    source = findInfiniteWaterSource();
  }
  let infinite = Boolean(source);
  if (!source) {
    // Последний вариант — обычная вода: источник исчезнет.
    const water =
      bot.registry &&
      bot.registry.blocksByName &&
      bot.registry.blocksByName.water;
    let block = null;
    try {
      block = bot.findBlock({
        matching: water ? water.id : 'water',
        maxDistance: 32,
      });
    } catch (_err) {
      block = null;
    }
    if (!block || !block.position) return false;
    source = block.position;
    infinite = false;
  }
  const empty = bot.inventory.items().find((item) => item.name === 'bucket');
  if (!empty || !(await holdItem(empty))) return false;
  if (!(await approachBlock(source, 8000))) return false;
  try {
    await bot.lookAt(source.offset(0.5, 0.5, 0.5), true);
    const before = countItem('water_bucket');
    bot.activateItem();
    const deadline = Date.now() + 2500;
    while (Date.now() < deadline && countItem('water_bucket') <= before) {
      await sleep(100);
    }
    const filled = countItem('water_bucket') > before;
    if (!filled) {
      try {
        bot.deactivateItem();
      } catch (_err) {
        // нечего отпускать
      }
      return false;
    }
    if (infinite) {
      // Ждём, пока вода вернётся на место: иначе источник обмелеет.
      const refillBy = Date.now() + 2500;
      while (Date.now() < refillBy && !isWaterBlockAt(source)) await sleep(100);
      if (!isWaterBlockAt(source)) {
        log('Вода: источник не восстановился, ищу другой');
      }
    } else {
      log('Вода: бесконечного источника рядом нет — взяла из обычного');
    }
    return true;
  } catch (err) {
    log(`ведро: ${err.message || err}`);
    return false;
  }
}

/** Готовит нужное число вёдер с водой: крафтит вёдра и наполняет их. */
async function ensureWaterBuckets(amount, depth = 0) {
  const target = Math.max(1, Math.trunc(Number(amount) || 1));
  if (countItem('water_bucket') >= target) return true;
  const need = target - countItem('water_bucket');
  if (countItem('bucket') < need) {
    await ensureMaterial('bucket', need, depth + 1);
  }
  let guard = 0;
  while (countItem('water_bucket') < target && guard < need + 8) {
    guard += 1;
    keepBusy('build:water');
    if (!(await fillBucketFromWater())) break;
  }
  const have = countItem('water_bucket');
  if (have < target) {
    log(`вода: вёдер ${have}/${target}, воду рядом найти не удалось`);
  }
  return have >= target;
}

async function obtainMissingBuildMaterials(missing, options = {}) {
  const obtained = {};
  const limit = Math.min(
    Number(options.timeoutMs) || MAX_PROVISION_MS,
    MAX_PROVISION_MS
  );
  const deadline = Date.now() + Math.max(1000, limit);
  // missing приходит как «сколько не хватает», а ensureMaterial хочет
  // «сколько должно стать»: цель = текущее + недостача.
  const pending = Object.fromEntries(
    Object.entries(missing || {})
      .map(([name, count]) => [name, countItem(name) + (Number(count) || 0)])
      .filter(([name, target]) => countItem(name) < target)
  );
  for (let round = 0; round < 4; round += 1) {
    if (!Object.keys(pending).length || Date.now() > deadline) break;
    let progress = false;
    for (const [name, target] of Object.entries(pending)) {
      if (Date.now() > deadline) break;
      const before = countItem(name);
      keepBusy('build:gather');
      try {
        await ensureMaterial(name, target, 0);
      } catch (err) {
        log(`материал ${name}: ${err.message || err}`);
      }
      const gained = countItem(name) - before;
      if (gained > 0) {
        obtained[name] = (obtained[name] || 0) + gained;
        progress = true;
      }
      if (countItem(name) >= target) delete pending[name];
    }
    if (!progress) break;
  }
  return obtained;
}

//: Блоки, которые нельзя ломать ради постройки и которые не место в стене.
const BUILD_PROTECTED = new Set([
  'bedrock',
  'barrier',
  'command_block',
  'chain_command_block',
  'repeating_command_block',
  'structure_block',
  'spawner',
  'chest',
  'ender_chest',
]);

/** Твёрдый верх столбца не выше fromY; null — пусто или нет данных. */
function groundTopAt(x, z, fromY, maxDepth = 12) {
  const start = Math.floor(fromY);
  for (let y = start; y >= start - Math.max(1, maxDepth); y -= 1) {
    const block = blockAtCell({ x, y, z });
    if (!block) return null;
    if (isSolidBlock(block)) return y;
  }
  return null;
}

/** Можно ли стоять в клетке: пол твёрдый, ноги и голова свободны. */
function standableAt(x, y, z) {
  const floor = blockAtCell({ x, y: y - 1, z });
  const legs = blockAtCell({ x, y, z });
  const head = blockAtCell({ x, y: y + 1, z });
  return (
    isSolidBlock(floor) &&
    !isSolidBlock(legs) &&
    !isSolidBlock(head) &&
    !/water|lava/.test(String((floor && floor.name) || ''))
  );
}

/**
 * Ищет самое ровное место под пятно постройки в радиусе от бота: меньше
 * перепад высот, меньше деревьев/воды/чужих блоков и ближе к хозяину.
 * Смотреть весь пятно нет смысла: до 4×4 замеров на кандидата.
 */
function findFlatSite(width, depth, options = {}) {
  if (!bot || !bot.entity) return null;
  const feet = (options.from || bot.entity.position).floored();
  const radius = Math.trunc(clampNumber(options.radius, 4, 32, 16));
  const w = Math.max(1, Math.trunc(Number(width)) || 1);
  const d = Math.max(1, Math.trunc(Number(depth)) || 1);
  const step = Math.max(2, Math.floor(Math.min(w, d) / 2));
  const samples = Math.min(4, Math.max(2, Math.floor(Math.min(w, d) / 2)));
  const sampleOffset = (index) =>
    Math.round((index * (w - 1)) / Math.max(1, samples - 1));
  const sampleOffsetZ = (index) =>
    Math.round((index * (d - 1)) / Math.max(1, samples - 1));
  let best = null;
  for (let cx = feet.x - radius; cx <= feet.x + radius; cx += step) {
    for (let cz = feet.z - radius; cz <= feet.z + radius; cz += step) {
      let lowest = Infinity;
      let highest = -Infinity;
      let blocked = 0;
      let missing = 0;
      for (let sx = 0; sx < samples; sx += 1) {
        for (let sz = 0; sz < samples; sz += 1) {
          const x = cx + sampleOffset(sx);
          const z = cz + sampleOffsetZ(sz);
          const ground = groundTopAt(x, z, feet.y + 6);
          if (ground === null) {
            missing += 1;
            continue;
          }
          lowest = Math.min(lowest, ground);
          highest = Math.max(highest, ground);
          const top = blockAtCell({ x, y: ground, z });
          const name = String((top && top.name) || '');
          if (
            /water|lava/.test(name) ||
            BUILD_PROTECTED.has(name) ||
            SITE_PROTECTED_RE.test(name) ||
            /(log|leaves|bamboo|cactus|vine|melon|pumpkin)/.test(name)
          ) {
            blocked += 1;
          }
        }
      }
      if (missing) continue;
      const spread = highest - lowest;
      if (spread > 6) continue;
      const distance = Math.hypot(cx - feet.x, cz - feet.z);
      // Ровность важнее близости: лишний шаг дешевле, чем срезка холма.
      const score = spread * 4 + blocked * 3 + distance * 0.15;
      if (!best || score < best.score) {
        best = {
          x: cx,
          z: cz,
          y: highest + 1,
          spread,
          blocked,
          distance: Math.round(distance * 10) / 10,
          score,
        };
      }
    }
  }
  return best;
}

/**
 * Бот в яме: с трёх сторон на уровне ног и головы стена. Появиться там легко
 * (подкопала блок под собой или сервер уронил гравий), а выпрыгнуть из
 * двухблочной ямы нельзя — нужна лестница.
 */
function isTrappedInPit() {
  if (!bot || !bot.entity) return false;
  const feet = bot.entity.position.floored();
  let walls = 0;
  for (const direction of CLIMB_DIRECTIONS) {
    const move = MINE_DIRECTIONS[direction];
    const legs = blockAtCell({ x: feet.x + move.dx, y: feet.y, z: feet.z + move.dz });
    const head = blockAtCell({ x: feet.x + move.dx, y: feet.y + 1, z: feet.z + move.dz });
    if (isSolidBlock(legs) && isSolidBlock(head)) walls += 1;
  }
  return walls >= 4;
}

/** Шаг в соседнюю клетку: не копать и не ставить блок под собой. */
async function stepAsideFrom(position, timeoutMs = 3500) {
  if (!bot || !bot.entity) return false;
  const feet = bot.entity.position.floored();
  const avoid =
    position && Number.isFinite(Number(position.x))
      ? { x: Math.floor(position.x), z: Math.floor(position.z) }
      : null;
  const options = [
    { dx: 1, dz: 0 },
    { dx: -1, dz: 0 },
    { dx: 0, dz: 1 },
    { dx: 0, dz: -1 },
  ];
  for (const option of options) {
    const x = feet.x + option.dx;
    const z = feet.z + option.dz;
    if (avoid && x === avoid.x && z === avoid.z) continue;
    if (!standableAt(x, feet.y, z)) continue;
    if (!setBotGoal(new goals.GoalBlock(x, feet.y, z), 'task')) continue;
    const deadline = Date.now() + timeoutMs;
    let left = false;
    while (Date.now() < deadline) {
      await sleep(100);
      if (!bot || !bot.entity) return false;
      const now = bot.entity.position.floored();
      if (!(now.x === feet.x && now.z === feet.z)) {
        left = true;
        break;
      }
    }
    clearBotGoal('task');
    if (left) return true;
  }
  return false;
}

/**
 * Клетку, в которой стоит бот или блок под его ногами, не заполнить:
 * сервер отклонит установку. Отходим в сторону, чтобы блок не потерялся.
 */
async function leaveBlockSpace(target) {
  if (!bot || !bot.entity || !target) return false;
  const feet = bot.entity.position.floored();
  const under = feet.offset(0, -1, 0);
  const occupied = (cell) =>
    Number(cell.x) === target.x &&
    Number(cell.z) === target.z &&
    [feet.y, feet.y + 1].includes(Number(cell.y));
  const blocksStanding =
    under.x === target.x && under.z === target.z && under.y === target.y;
  if (!occupied(feet) && !blocksStanding) return true;
  return await stepAsideFrom(target);
}

/** Сама выбирается из ямы или из-под земли, если там оказалась. */
async function selfRescue(reason) {
  if (!bot || !bot.entity) return null;
  if (!isUnderground() && !isTrappedInPit()) return null;
  log(`Застряла (${reason}) — сама выбираюсь на поверхность`);
  try {
    const result = await climbToSurface({ steps: 40 });
    log(`Самовыручка: ${result.content}`);
    return result;
  } catch (err) {
    log(`Самовыручка не удалась: ${err && err.message ? err.message : err}`);
    return null;
  }
}

/** Уводит бота за край пятна, чтобы не провалиться в свою же яму. */
async function leaveSiteArea(columns, timeoutMs = 8000) {
  if (!bot || !bot.entity || !columns || !columns.length) return false;
  const feet = bot.entity.position.floored();
  const inside = new Set(columns.map((column) => `${column.x},${column.z}`));
  if (!inside.has(`${feet.x},${feet.z}`)) return true;
  let target = null;
  for (let radius = 1; radius <= 12 && !target; radius += 1) {
    for (let dx = -radius; dx <= radius && !target; dx += 1) {
      for (const dz of [-radius, radius]) {
        const x = feet.x + dx;
        const z = feet.z + dz;
        if (inside.has(`${x},${z}`) || !standableAt(x, feet.y, z)) continue;
        target = { x, z };
        break;
      }
    }
    for (let dz = -radius + 1; dz < radius && !target; dz += 1) {
      for (const dx of [-radius, radius]) {
        const x = feet.x + dx;
        const z = feet.z + dz;
        if (inside.has(`${x},${z}`) || !standableAt(x, feet.y, z)) continue;
        target = { x, z };
        break;
      }
    }
  }
  if (!target) return false;
  if (!setBotGoal(new goals.GoalNear(target.x, feet.y, target.z, 1), 'task')) {
    return false;
  }
  const deadline = Date.now() + timeoutMs;
  try {
    while (Date.now() < deadline) {
      await sleep(120);
      if (!bot || !bot.entity) return false;
      const now = bot.entity.position.floored();
      if (!inside.has(`${now.x},${now.z}`)) return true;
    }
  } finally {
    clearBotGoal('task');
  }
  return false;
}

/** Убирает мешающий блок: инструмент из инвентаря, аккуратный удар. */
async function clearBuildObstacle(block) {
  if (!bot || !bot.entity || !block || !block.position) return false;
  const position = block.position;
  const readBlock = () => {
    try {
      return bot.blockAt(position);
    } catch (_err) {
      return null;
    }
  };
  let fresh = readBlock();
  // Пока считали площадку, блок могли убрать (или это была трава) — не копаем.
  if (blockIsAir(fresh)) return true;
  const name = String(fresh.name || '');
  if (!name) return true;
  // Блок прямо под ногами копать нельзя: бот провалится в яму и застрянет.
  if (isUnderfootCell(fresh.position)) {
    if (!(await stepAsideFrom(fresh.position))) {
      log(`build clear ${name}: стоит на этом блоке и не смогла отойти`);
      return false;
    }
    fresh = readBlock();
    if (blockIsAir(fresh)) return true;
    if (!fresh) return true;
  }
  if (BUILD_PROTECTED.has(name) || /water|lava/.test(name)) return false;
  if (!blockInReach(fresh)) {
    // Блок в другом конце площадки: бить в воздух бессмысленно, сначала идём.
    const reached = await approachBlock(position, 6000);
    fresh = readBlock();
    if (blockIsAir(fresh)) return true;
    if (!reached || !fresh || !blockInReach(fresh)) {
      const feet = bot.entity.position;
      log(
        `build clear ${name}: не дотянулась с ` +
          `${Math.round(feet.x)},${Math.round(feet.y)},${Math.round(feet.z)} ` +
          `до ${position.x},${position.y},${position.z}`
      );
      return false;
    }
  }
  const tool = await holdMiningTool(fresh.name);
  if (!tool.ok) return false;
  try {
    const look = bot.lookAt(fresh.position.offset(0.5, 0.5, 0.5), true);
    look.catch(() => {});
    await Promise.race([look, sleep(2000)]);
    const digging = bot.dig(fresh);
    digging.catch(() => {});
    await Promise.race([
      digging,
      sleep(12000).then(() => {
        throw new Error('блок не поддался за 12 с');
      }),
    ]);
    return true;
  } catch (err) {
    try {
      bot.stopDigging();
    } catch (_stopErr) {
      // ничего не копала
    }
    // Блок мог исчезнуть сам (другой игрок, вода, песок) — это не ошибка.
    if (blockIsAir(readBlock())) return true;
    log(`build clear ${name}: ${err.message || err}`);
    return false;
  }
}

// ------------------------------------------------------ подготовка площадки
//: Чем засыпать полости под полом: сначала то, что уже есть в инвентаре.
const SITE_FILLERS = ['dirt', 'cobblestone', 'stone', 'deepslate', 'netherrack'];
//: Чужие полезные блоки при выравнивании не ломаем — сообщаем о них.
const SITE_PROTECTED_RE =
  /(chest|barrel|furnace|smoker|hopper|dispenser|dropper|shulker|_bed|sign|banner|beacon|lectern|jukebox|brewing_stand|enchanting_table|anvil|portal|command_block)/;

function siteFillerMaterial() {
  for (const name of SITE_FILLERS) {
    if (countItem(name) > 0) return name;
  }
  return 'dirt';
}

/** Столбцы площадки: для каждого x,z — до какой высоты убирать лишнее. */
function siteColumnsFromCells(cells, baseY) {
  const columns = new Map();
  for (const cell of cells || []) {
    const x = Number(cell.x);
    const z = Number(cell.z);
    if (!Number.isFinite(x) || !Number.isFinite(z)) continue;
    const key = `${x},${z}`;
    const y = Number.isFinite(Number(cell.y)) ? Number(cell.y) : baseY;
    const topY = Math.max(y, Number(baseY) || y);
    const prev = columns.get(key);
    if (!prev || topY > prev.topY) columns.set(key, { x, z, topY });
  }
  return [...columns.values()];
}

/**
 * Выравнивает площадку перед стройкой: срезает всё выше пола в пределах
 * пятна постройки и засыпает ямы под полом. Защищённые блоки (сундуки,
 * печи, кровати) и жидкости не трогает — только считает в отчёте.
 */
async function prepareSiteArea(columns, baseY, options = {}) {
  const stats = { dug: 0, filled: 0, blocked: 0, timed_out: false };
  if (!bot || !bot.entity || !columns || !columns.length) return stats;
  const seconds = clampNumber(options.seconds, 30, 900, 300);
  const deadline = Date.now() + seconds * 1000;
  const floorY = Number(baseY) - 1;
  // Стоять внутри пятна нельзя: срéжет блок под собой и окажется в яме.
  await leaveSiteArea(columns);
  for (const column of columns) {
    if (Date.now() > deadline) {
      stats.timed_out = true;
      break;
    }
    keepBusy('build:site');
    for (let y = Number(baseY); y <= column.topY; y += 1) {
      if (Date.now() > deadline) {
        stats.timed_out = true;
        break;
      }
      let block = null;
      try {
        block = bot.blockAt(new Vec3(column.x, y, column.z));
      } catch (_err) {
        block = null;
      }
      if (!block || isReplaceable(block)) continue;
      if (
        BUILD_PROTECTED.has(block.name) ||
        SITE_PROTECTED_RE.test(block.name) ||
        /water|lava/.test(block.name)
      ) {
        stats.blocked += 1;
        continue;
      }
      // Камень/руда без кирки не срезать — сначала крафтим инструмент.
      const tool = await ensureToolForBlock(block.name);
      if (!tool.ok) {
        stats.blocked += 1;
        continue;
      }
      if (await clearBuildObstacle(block)) stats.dug += 1;
      else stats.blocked += 1;
    }
    if (stats.timed_out) break;
    let below = null;
    try {
      below = bot.blockAt(new Vec3(column.x, floorY, column.z));
    } catch (_err) {
      below = null;
    }
    if (!below || !isReplaceable(below)) continue;
    const filler = siteFillerMaterial();
    if (countItem(filler) < 1) {
      await ensureMaterial(filler, 4);
    }
    if (await placeCellAt(new Vec3(column.x, floorY, column.z), filler)) {
      stats.filled += 1;
    } else {
      stats.blocked += 1;
    }
  }
  // Если всё-таки оказалась в яме — сама выкапывает лестницу и выходит.
  const rescue = await selfRescue('площадка');
  if (rescue && rescue.data) stats.escaped = Number(rescue.data.climbed) || 0;
  log(
    `Площадка: убрано ${stats.dug}, засыпано ${stats.filled}, ` +
      `помешало ${stats.blocked}${stats.timed_out ? ', время вышло' : ''}` +
      (stats.escaped ? `, выбралась из ямы (${stats.escaped} шагов)` : '')
  );
  return stats;
}

/** Столбцы воды схемы в мировых координатах: один источник на столбец. */
function waterColumns(blocks, origin) {
  const columns = new Map();
  for (const block of blocks || []) {
    if (!block || !block.water) continue;
    const x = origin.x + block.x;
    const z = origin.z + block.z;
    const y = origin.y + block.y;
    const key = `${x},${z}`;
    const prev = columns.get(key);
    if (!prev) columns.set(key, { x, z, minY: y, maxY: y });
    else {
      prev.minY = Math.min(prev.minY, y);
      prev.maxY = Math.max(prev.maxY, y);
    }
  }
  return [...columns.values()];
}

/**
 * Строит водоём: вычищает объём воды и ставит по ведру-источнику в
 * верхнюю клетку каждого столбца. Дальше вода растекается сама.
 */
async function fillWaterCells(blocks, origin) {
  const stats = {
    filled: 0,
    failed: 0,
    cells: (blocks || []).length,
    columns: 0,
    cleared: 0,
  };
  if (!bot || !bot.entity) return stats;
  const columns = waterColumns(blocks, origin);
  stats.columns = columns.length;
  for (const column of columns) {
    for (let y = column.minY; y <= column.maxY; y += 1) {
      let block = null;
      try {
        block = bot.blockAt(new Vec3(column.x, y, column.z));
      } catch (_err) {
        block = null;
      }
      if (!block || isReplaceable(block) || block.name === 'water') continue;
      if (/lava/.test(block.name)) continue;
      keepBusy('build:water');
      const tool = await ensureToolForBlock(block.name);
      if (!tool.ok) continue;
      if (await clearBuildObstacle(block)) stats.cleared += 1;
    }
  }
  for (const column of columns) {
    keepBusy('build:water');
    const target = new Vec3(column.x, column.maxY, column.z);
    const current = bot.blockAt(target);
    if (current && /water/.test(current.name)) {
      stats.filled += 1;
      continue;
    }
    if (await placeCellAt(target, 'water_bucket')) stats.filled += 1;
    else stats.failed += 1;
    await sleep(150);
  }
  log(
    `Вода: столбцов ${stats.filled}/${stats.columns}, ` +
      `ячеек ${stats.cells}, вычищено ${stats.cleared}`
  );
  return stats;
}

/** Где должна стоять дверь готового плана (проём в центре передней стены). */
function doorCellForPlan(plan) {
  if (!plan || !['house', 'tower'].includes(plan.shape)) return null;
  const basis = basisFromYaw(plan.yaw);
  const doorX = Math.floor(plan.width / 2);
  return {
    x: plan.origin.x + basis.right.x * doorX,
    y: plan.origin.y + 1,
    z: plan.origin.z + basis.right.z * doorX,
  };
}

function doorItemForMaterial(material) {
  if (/_planks$/.test(material)) return material.replace(/_planks$/, '_door');
  return 'oak_door';
}

/** Ставит дверь в проём: крафтит из своих досок, а не ждёт хозяина. */
async function placePlanDoor(plan, args) {
  const cell = doorCellForPlan(plan);
  if (!cell) return { ok: false, placed: false, reason: 'у этой постройки нет двери' };
  let name = normalizeBlockName(args.door_material, '');
  if (!name) name = doorItemForMaterial(plan.material);
  try {
    const current = bot.blockAt(new Vec3(cell.x, cell.y, cell.z));
    if (current && String(current.name).includes('_door')) {
      return { ok: true, placed: false, name: current.name, reason: 'дверь уже стоит' };
    }
    if (!countItem(name)) {
      const crafted = await settleWithin(craftItem(name, 1), 25000, false);
      if (!crafted) {
        return {
          ok: false,
          placed: false,
          name,
          reason: `не смогла скрафтить ${name} (нужны доски)`,
        };
      }
    }
    const item = inventoryItem(name);
    if (!item) {
      return { ok: false, placed: false, name, reason: `нет ${name} в инвентаре` };
    }
    const reachable = await approachBlock(new Vec3(cell.x, cell.y, cell.z), 9000);
    if (!reachable) {
      return { ok: false, placed: false, name, reason: 'не смогла подойти к проёму' };
    }
    const below = bot.blockAt(new Vec3(cell.x, cell.y - 1, cell.z));
    if (!below) {
      return { ok: false, placed: false, name, reason: 'под проёмом нет опоры' };
    }
    await holdItem(item);
    const basis = basisFromYaw(plan.yaw);
    // Смотрим наружу: от этого зависит, в какую сторону откроется дверь.
    try {
      const look = bot.lookAt(
        new Vec3(
          cell.x + 0.5 - basis.forward.x * 2,
          cell.y + 1.6,
          cell.z + 0.5 - basis.forward.z * 2
        ),
        true
      );
      look.catch(() => {});
      await Promise.race([look, sleep(2000)]);
    } catch (_err) {
      // ориентация не критична
    }
    const placing = bot.placeBlock(below, new Vec3(0, 1, 0));
    placing.catch(() => {});
    await Promise.race([
      placing,
      sleep(8000).then(() => {
        throw new Error('сервер не подтвердил установку двери');
      }),
    ]);
    const placed = bot.blockAt(new Vec3(cell.x, cell.y, cell.z));
    const ok = Boolean(placed && String(placed.name).includes('_door'));
    return {
      ok,
      placed: ok,
      name,
      reason: ok ? '' : 'место занято или сервер отклонил установку',
    };
  } catch (err) {
    return {
      ok: false,
      placed: false,
      name,
      reason: err && err.message ? err.message : String(err),
    };
  }
}

// --- память о построенных домах ---------------------------------------
// Архитектура нужна хозяину позже: заменить окна, переложить фундамент,
// пристроить комнату. Поэтому после стройки сохраняем весь план.
const HOUSES_FILE = path.join(__dirname, 'data', 'houses.json');

function readHouses() {
  try {
    const data = JSON.parse(fs.readFileSync(HOUSES_FILE, 'utf8'));
    return data && typeof data === 'object' ? data : {};
  } catch (_err) {
    return {};
  }
}

function writeHouses(houses) {
  fs.mkdirSync(path.dirname(HOUSES_FILE), { recursive: true });
  fs.writeFileSync(HOUSES_FILE, JSON.stringify(houses, null, 2), 'utf8');
}

function saveHouse(plan, args, extra) {
  const houses = readHouses();
  const name =
    String(args.name || '').trim() ||
    `дом-${Object.keys(houses).length + 1}`;
  houses[name] = {
    name,
    saved_at: new Date().toISOString(),
    shape: plan.shape,
    width: plan.width,
    depth: plan.depth,
    height: plan.height,
    origin: plan.origin,
    yaw: plan.yaw,
    materials: plan.materials,
    door: (extra && extra.door) || null,
    cells: plan.cells.map((cell) => ({
      x: cell.x,
      y: cell.y,
      z: cell.z,
      block: cell.block,
      kind: cell.kind,
    })),
  };
  writeHouses(houses);
  return name;
}

/** Ставит один блок в готовое место (используется ремонтом). */
async function placeCellAt(target, blockName) {
  const existing = bot.blockAt(target);
  // Схема даёт предмет (oak_sign), а в мире лежит блок (oak_wall_sign).
  if (existing && blockToItem(existing.name) === blockToItem(blockName)) {
    return true;
  }
  if (!isReplaceable(existing) && !(await clearBuildObstacle(existing))) {
    return false;
  }
  const item = inventoryItem(blockName);
  if (!item) return false;
  await holdItem(item);
  const wanted = blockToItem(blockName);
  for (let attempt = 0; attempt < 2; attempt += 1) {
    // Блок в клетке, которую бот занимает или на которой стоит, сервер не
    // примет — сначала отходим, иначе блок молча потеряется.
    if (!(await leaveBlockSpace(target))) {
      log(`place ${blockName} @ ${target}: не смогла отойти от клетки`);
      return false;
    }
    if (!(await approachBlock(target, 7000))) return false;
    const reference = findReference(target);
    if (!reference) return false;
    try {
      const placing = bot.placeBlock(reference, target.minus(reference.position));
      placing.catch(() => {});
      await Promise.race([
        placing,
        sleep(8000).then(() => {
          throw new Error('сервер не подтвердил установку за 8 с');
        }),
      ]);
      const after = bot.blockAt(target);
      // Ведро становится водой, а не предметом «water_bucket».
      const placedOk =
        after &&
        !isReplaceable(after) &&
        (blockName === 'water_bucket'
          ? /water/.test(String(after.name))
          : !wanted || blockToItem(after.name) === wanted);
      if (placedOk) return true;
      log(
        `place ${blockName} @ ${target}: блок не появился (${after ? after.name : '?'})`
      );
    } catch (err) {
      log(`place ${blockName} @ ${target}: ${err.message || err}`);
    }
  }
  return false;
}

function houseByName(name) {
  const houses = readHouses();
  const key = String(name || '').trim();
  if (key && houses[key]) return { houses, name: key, house: houses[key] };
  const lower = key.toLowerCase();
  if (lower) {
    const found = Object.keys(houses).find((item) => item.toLowerCase() === lower);
    if (found) return { houses, name: found, house: houses[found] };
  }
  return { houses, name: '', house: null };
}

function housesSummary() {
  const houses = readHouses();
  return Object.keys(houses).map((name) => {
    const house = houses[name];
    const kinds = {};
    for (const cell of house.cells || []) {
      kinds[cell.kind] = (kinds[cell.kind] || 0) + 1;
    }
    return {
      name,
      shape: house.shape,
      size: `${house.width}×${house.depth}×${house.height}`,
      origin: house.origin,
      saved_at: house.saved_at,
      kinds,
      door: house.door || null,
    };
  });
}

function describeHouses() {
  const list = housesSummary();
  if (!list.length) return '';
  return list
    .map((item) => `${item.name} (${item.shape} ${item.size})`)
    .join(', ');
}

async function remodelHouse(input) {
  if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
  const args = input || {};
  const { house, name } = houseByName(args.house || args.name);
  if (!house) {
    return {
      ok: false,
      content:
        `Не помню такой дом. Знаю: ${describeHouses() || 'пока ничего не строила'}.`,
      data: { houses: housesSummary() },
    };
  }
  const kind = normalizeBlockName(args.kind, 'window');
  const material = normalizeBlockName(args.material);
  if (!material) {
    return {
      ok: false,
      content: `Из какого блока менять ${kind} в «${name}»? Скажи материал.`,
      data: { needs_material: true, house: name, kind },
    };
  }
  if (isFallingBlock(material)) {
    return {
      ok: false,
      content: `${material} осыпается — для ${kind} он не годится.`,
    };
  }
  const cells = (house.cells || []).filter((cell) => cell.kind === kind);
  if (!cells.length) {
    const kinds = {};
    for (const cell of house.cells || []) {
      kinds[cell.kind] = (kinds[cell.kind] || 0) + 1;
    }
    return {
      ok: false,
      content:
        `В «${name}» нет блоков вида «${kind}». Есть: ` +
        Object.keys(kinds).join(', ') + '.',
      data: { house: name, kinds },
    };
  }
  const have = countItem(material);
  if (have < cells.length) {
    requestResources(
      { [material]: cells.length - have },
      `Хочу заменить ${kind} в «${name}».`,
      { chat: true }
    );
    return {
      ok: false,
      content:
        `Для замены ${kind} нужно ${cells.length} блоков ${material}, ` +
        `а есть ${have}. Пришли остаток.`,
      data: { house: name, kind, needed: cells.length, have },
    };
  }
  const token = startAutonomy(`remodel:${name}`, 120);
  acknowledge(`Приняла: меняю ${kind} в «${name}» на ${material}`);
  let placed = 0;
  try {
    for (const cell of cells) {
      if (autonomy.token !== token) break;
      const target = new Vec3(cell.x, cell.y, cell.z);
      if (await placeCellAt(target, material)) {
        cell.block = material;
        placed += 1;
      }
    }
  } finally {
    if (autonomy.token === token) stopAutonomy();
    const houses = readHouses();
    if (houses[name]) {
      houses[name].cells = house.cells;
      writeHouses(houses);
    }
  }
  return {
    ok: placed > 0,
    content:
      `Заменила ${kind} в «${name}» на ${material}: ${placed} из ${cells.length}.`,
    data: { house: name, kind, placed, total: cells.length },
  };
}

// --- схемы построек (.schem / .json / .litematic) --------------------
const SCHEMATIC_EXTS = new Set(['.schem', '.json', '.litematic']);

function schematicDir() {
  return String(
    config.schematics_dir || path.join(__dirname, 'schematics')
  ).trim();
}

function fileSchematicName(file) {
  return path.basename(file, path.extname(file)).toLowerCase();
}

/** Имена схем из настроек модуля и папки schematics. */
function schematicFiles() {
  const files = new Map();
  const add = (file) => {
    const ext = path.extname(file).toLowerCase();
    if (!SCHEMATIC_EXTS.has(ext)) return;
    try {
      if (!fs.statSync(file).isFile()) return;
    } catch (_err) {
      return;
    }
    files.set(fileSchematicName(file), file);
  };
  const explicit = config.schematic_files;
  const list = Array.isArray(explicit)
    ? explicit
    : typeof explicit === 'string'
      ? explicit.split(/[;,\n]+/)
      : [];
  for (const item of list) {
    const file = String(item || '').trim();
    if (file) add(path.isAbsolute(file) ? file : path.join(__dirname, file));
  }
  const walk = (dir, depth) => {
    let entries = [];
    try {
      entries = fs.readdirSync(dir, { withFileTypes: true });
    } catch (_err) {
      return;
    }
    for (const entry of entries) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory() && depth > 0) walk(full, depth - 1);
      else if (entry.isFile()) add(full);
    }
  };
  walk(schematicDir(), 2);
  return files;
}

function schematicNames() {
  return Array.from(schematicFiles().keys()).sort();
}

function describeSchematics() {
  const names = schematicNames();
  return names.length ? names.join(', ') : '';
}

function findSchematic(rawName) {
  const wanted = String(rawName || '').trim().toLowerCase();
  if (!wanted) return '';
  const files = schematicFiles();
  if (files.has(wanted)) return files.get(wanted);
  const withoutExt = wanted.replace(/\.(schem|json|litematic)$/, '');
  if (files.has(withoutExt)) return files.get(withoutExt);
  // Файл могли указать путём.
  const direct = path.isAbsolute(wanted)
    ? wanted
    : path.join(schematicDir(), wanted);
  try {
    if (fs.statSync(direct).isFile()) return direct;
  } catch (_err) {
    // нет такого файла
  }
  return '';
}

/** Строит схему у указанной точки (или у игрока/бота). */
async function buildSchematic(input) {
  if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
  const args = input || {};
  const file = findSchematic(args.name || args.file);
  if (!file) {
    log(
      `Схема «${args.name || args.file || '?'}» не найдена. Доступные: ` +
        (describeSchematics() || 'ни одной')
    );
    return {
      ok: false,
      content:
        `Не нашла схему «${args.name || '?'}». Доступные: ` +
        (describeSchematics() || 'пока ни одной — загрузи файл в настройках модуля'),
      data: { schematics: schematicNames() },
    };
  }
  let scheme;
  try {
    scheme = await parseSchematicFile(file);
  } catch (err) {
    log(`Схема ${file} не читается: ${err && err.message ? err.message : err}`);
    return { ok: false, content: `Схема не читается: ${err.message || err}` };
  }
  const [width, height, depth] = scheme.size;
  if (scheme.blocks.length > 6000) {
    return {
      ok: false,
      content:
        `Схема «${scheme.name}» слишком большая: ${scheme.blocks.length} блоков ` +
        '(лимит 6000 для одного захода).',
      data: { size: scheme.size, blocks: scheme.blocks.length },
    };
  }
  const explicitSite =
    Number.isFinite(Number(args.x)) &&
    Number.isFinite(Number(args.y)) &&
    Number.isFinite(Number(args.z));
  let anchor = bot.entity.position;
  if (args.player) {
    const player = playerEntity(args.player);
    if (player && player.position) anchor = player.position;
  }
  let origin = anchor.floored();
  // Не ровнять случайную точку: ищем самое ровное пятно под схему рядом.
  let sitePick = null;
  if (explicitSite) {
    origin = new Vec3(Number(args.x), Number(args.y), Number(args.z));
  } else if (args.flat_site !== false) {
    sitePick = findFlatSite(width, depth, {
      radius: args.site_radius,
      from: anchor,
    });
    if (sitePick) {
      origin = new Vec3(sitePick.x, sitePick.y, sitePick.z);
      log(
        `Схема «${scheme.name}»: выбрала ровное место ` +
          `${sitePick.x},${sitePick.y},${sitePick.z} ` +
          `(перепад ${sitePick.spread}, мешает ${sitePick.blocked})`
      );
    }
  }
  const lackOf = () => {
    const lack = {};
    for (const [name, count] of Object.entries(scheme.materials || {})) {
      const diff = count - countItem(name);
      if (diff > 0) lack[name] = diff;
    }
    return lack;
  };
  let missing = lackOf();
  let gathered = {};
  if (Object.keys(missing).length) {
    // Схема больше не просит всё сразу: сначала сама добывает и плавит.
    log(
      `Схема «${scheme.name}»: не хватает ${formatResourceItems(missing)} — заготавливаю`
    );
    const token = startAutonomy(`schematic:${scheme.name}`, 300);
    try {
      // 1) Есть ли у бота команды? Если да — материалы берём через /give.
      gathered = await giveMissingViaCommands(missing);
      missing = lackOf();
      if (Object.keys(missing).length) {
        // 2) Что не выдалось — добываем, плавим и крафтим сами.
        acknowledge(
          `Не хватает ${formatResourceItems(missing)} — добываю и крафчу сама.`
        );
        addCounts(gathered, await obtainMissingBuildMaterials(missing));
      }
    } finally {
      // keepBusy мог перезапустить автономию после таймаута — её тоже снимаем.
      if (
        autonomy.token === token ||
        String(autonomy.label || '').startsWith('build:')
      ) {
        stopAutonomy();
      }
    }
    missing = lackOf();
  }
  if (Object.keys(missing).length) {
    const asked = requestResources(missing, `Для постройки «${scheme.name}».`, {
      chat: true,
    });
    return {
      ok: false,
      content:
        `Для «${scheme.name}» не хватает: ${formatResourceItems(missing)}. ` +
        (asked
          ? 'Попросила в чате — принеси, и я построю.'
          : 'В игре некому помочь — принеси в инвентарь, и я построю.'),
      data: {
        size: scheme.size,
        materials: scheme.materials,
        missing,
        gathered,
      },
    };
  }
  // Сначала ровная площадка: срезаем холм и засыпаем ямы под полом.
  let site = null;
  if (args.prepare_site !== false) {
    acknowledge('Ровняю площадку: убираю лишнее и засыпаю ямы.');
    const siteCells = scheme.blocks.map((block) => ({
      x: origin.x + block.x,
      y: origin.y + block.y,
      z: origin.z + block.z,
    }));
    site = await prepareSiteArea(
      siteColumnsFromCells(siteCells, origin.y),
      origin.y,
      { seconds: args.prepare_seconds }
    );
  }
  acknowledge(
    `Приняла: строю «${scheme.name}» ${width}×${depth}×${height}, ` +
      `блоков ${scheme.blocks.length}`
  );
  const token = startAutonomy(`schematic:${scheme.name}`, 600);
  const waterBlocks = scheme.blocks.filter((block) => block.water);
  const ordered = scheme.blocks
    .filter((block) => !block.water)
    .sort((a, b) => a.y - b.y || a.z - b.z || a.x - b.x);
  const deadline = Date.now() + 300000;
  let placed = 0;
  let failed = 0;
  try {
    if (bot.pathfinder) clearBotGoal(null, true);
    for (const block of ordered) {
      if (autonomy.token !== token || Date.now() > deadline) break;
      if (!bot || !bot.entity) break;
      const target = new Vec3(origin.x + block.x, origin.y + block.y, origin.z + block.z);
      if (await placeCellAt(target, block.item || block.block)) placed += 1;
      else failed += 1;
    }
  } finally {
    if (autonomy.token === token) stopAutonomy();
  }
  // Воду — после кладки: источниками в верхние клетки столбцов.
  const water = waterBlocks.length
    ? await fillWaterCells(waterBlocks, origin)
    : { filled: 0, failed: 0, cells: 0, columns: 0, cleared: 0 };
  if (String(autonomy.label || '').startsWith('build:')) stopAutonomy();
  const complete =
    placed === ordered.length && water.failed === 0 && water.filled === water.columns;
  const waterNote = waterBlocks.length
    ? ` Вода: ${water.filled}/${water.columns} источников.`
    : '';
  const skippedNote = scheme.skipped_blocks
    ? ` Пропустила ${scheme.skipped_blocks} непоставляемых блоков (воздух, лава, стебли).`
    : '';
  const siteNote = [
    sitePick
      ? ` Место ровное (перепад ${sitePick.spread}): ${sitePick.x},${sitePick.y},${sitePick.z}.`
      : '',
    site && (site.dug || site.filled || site.blocked)
      ? ` Площадка: убрано ${site.dug}, засыпано ${site.filled}` +
        (site.blocked ? `, не тронуто ${site.blocked}` : '') +
        (site.timed_out ? ' (время вышло)' : '') +
        '.'
      : '',
    site && site.escaped ? ` Выбралась из ямы (${site.escaped} шагов).` : '',
  ]
    .filter(Boolean)
    .join('');
  return {
    ok: complete,
    content:
      `Схема «${scheme.name}»: поставлено ${placed}, не удалось ${failed}` +
      ` из ${ordered.length}.${waterNote}${skippedNote}${siteNote}` +
      (complete ? ' Готово.' : ' Часть не встала — проверь место и материалы.'),
    data: {
      name: scheme.name,
      placed,
      failed,
      total: scheme.blocks.length,
      origin,
      site,
      site_choice: sitePick,
      water,
    },
  };
}

async function buildStructure(input) {
  if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
  const args = input || {};
  // Сначала — выбор материала и предпочтения хозяина, а не молчаливая
  // стройка тем, что первым попалось в инвентарь.
  const material = normalizeBlockName(args.material);
  const options = inventoryBuildingOptions();
  if (!material) {
    return {
      ok: false,
      content:
        'Перед стройкой спрошу хозяина: из каких блоков строить? ' +
        `Сейчас у меня: ${describeBuildingOptions(options)}. ` +
        'Нужны стены, крыша, фундамент, размер и этажи, окна/дверь и место. ' +
        'Песок и гравий не подходят — они осыпаются; для пустыни можно ' +
        'скрафтить sandstone из песка.',
      data: { needs_material: true, options },
    };
  }
  // «Построй дом» без размеров и типа — это не заказ, а загадка. Спрашиваем
  // конкретику, а не ставим свой дом по умолчанию.
  const hasSize =
    Number.isFinite(Number(args.width)) && Number.isFinite(Number(args.depth));
  const hasShape = Boolean(String(args.shape || '').trim());
  if (!args.dry_run && (!hasSize || !hasShape)) {
    return {
      ok: false,
      content:
        'Уточню, какой дом строить, прежде чем ставить первый блок: ' +
        'тип (house — дом, tower — башня, box — коробка), размер, ' +
        'высоту/этажи, из чего стены, крыша и фундамент, нужны ли окна и ' +
        'какая дверь, где ставить. ' +
        `Сейчас у меня: ${describeBuildingOptions(options)}. ` +
        'Скажи размеры и тип — и я начну.',
      data: {
        needs_preferences: true,
        options,
        defaults: { shape: 'house', width: 5, depth: 5, height: 3 },
      },
    };
  }
  if (isFallingBlock(material)) {
    return {
      ok: false,
      content:
        `Из ${material} стену, крышу или пол не построить: ` +
        `${material} падает, если под блоком нет опоры. ` +
        'Для пустыни подойдёт sandstone (4 песка → 1 песчаник, могу ' +
        'скрафтить), а ещё dirt или cobblestone. Из какого блока строим?',
      data: { falling_material: material, options },
    };
  }
  for (const key of ['roof_material', 'foundation_material']) {
    const requested = normalizeBlockName(args[key]);
    if (requested && isFallingBlock(requested)) {
      return {
        ok: false,
        content:
          `${key === 'roof_material' ? 'Крыша' : 'Фундамент'} из ` +
          `${requested} не получится: блок осыпается без опоры под каждым ` +
          'блоком. Выбери sandstone, dirt или cobblestone.',
        data: { falling_material: requested, options },
      };
    }
  }
  const plan = planBuild(args);
  let prepared = await prepareBuild(plan);
  let gathered = {};
  const summary = {
    shape: plan.shape,
    width: plan.width,
    depth: plan.depth,
    height: plan.height,
    origin: plan.origin,
    flat_site: plan.site || null,
    cell_count: plan.cellCount,
    needed: prepared.needed,
    missing: prepared.missing,
    blocked: prepared.blocked.length,
    skipped: prepared.skipped.length,
    materials: plan.materials,
    foundation: plan.foundation,
    gathered,
  };
  const dryRun = Boolean(args.dry_run);
  if (dryRun) {
    // План — это только расчёт: ничего не копаем и не добываем.
    const lack = Object.keys(prepared.missing).length
      ? ` Не хватает: ${formatResourceItems(prepared.missing)}.`
      : '';
    const terrain = plan.foundation
      ? ` Фундамент: ${plan.foundation.cells} блоков, ` +
        `рельеф ${plan.foundation.min_ground}..${plan.foundation.max_ground}.`
      : '';
    return {
      ok: true,
      content:
        `План ${plan.shape} ${plan.width}×${plan.depth}×${plan.height}: ` +
        `${plan.cellCount} блоков, нужно ` +
        `${formatResourceItems(prepared.needed) || 'ничего'}.${terrain}${lack}`,
      data: summary,
    };
  }
  if (Object.keys(prepared.missing).length && args.gather_missing !== false) {
    // Пока добираем материалы, бот занят: иначе idle roam перебьёт цель
    // и добыча оборвётся на середине.
    const gatherToken = startAutonomy(
      `build:${plan.shape}`,
      Math.trunc(clampNumber(args.seconds, 10, 600, 300))
    );
    try {
      // 1) Сначала — /give, если сервер разрешает команды боту.
      addCounts(gathered, await giveMissingViaCommands(prepared.missing));
      prepared = await prepareBuild(plan);
      // 2) Остаток добываем и крафтим сами.
      if (Object.keys(prepared.missing).length) {
        addCounts(gathered, await obtainMissingBuildMaterials(prepared.missing));
        prepared = await prepareBuild(plan);
      }
    } finally {
      // keepBusy мог сменить метку после таймаута — снимаем и её.
      if (
        autonomy.token === gatherToken ||
        String(autonomy.label || '').startsWith('build:')
      ) {
        stopAutonomy();
      }
    }
    summary.gathered = gathered;
    summary.missing = prepared.missing;
    summary.needed = prepared.needed;
  }
  if (Object.keys(prepared.missing).length) {
    const ask = args.ask_for_materials !== false;
    if (ask) {
      requestResources(
        prepared.missing,
        `Хочу построить ${plan.shape} ${plan.width}×${plan.depth}×${plan.height}.`,
        { chat: true }
      );
    }
    return {
      ok: false,
      content:
        `Не хватает материалов: ${formatResourceItems(prepared.missing)}. ` +
        'Постройка не начата.',
      data: summary,
    };
  }
  if (!plan.cells.length) return { ok: false, content: 'Пустая постройка.' };
  // Ровняем площадку под всем пятном постройки, а не только под стенами.
  let site = null;
  if (args.prepare_site !== false) {
    acknowledge('Ровняю площадку: убираю лишнее и засыпаю ямы.');
    site = await prepareSiteArea(
      siteColumnsFromCells(plan.cells, plan.foundation.base_y),
      plan.foundation.base_y,
      { seconds: args.prepare_seconds }
    );
    summary.site = site;
  }

  const seconds = Math.trunc(clampNumber(args.seconds, 5, 120, 90));
  const token = startAutonomy(`build:${plan.shape}`, seconds);
  acknowledge(
    `Приняла: строю ${plan.shape} ${plan.width}×${plan.depth}×${plan.height} ` +
      `из ${plan.material}`
  );
  let built = 0;
  let failed = 0;
  let cleared = 0;
  let door = null;
  let finalMissing = prepared.missing;
  const originalHeld = bot.heldItem;
  try {
    const materialItem = bot.inventory
      .items()
      .find((item) => item.name === plan.material);
    if (materialItem) {
      await equipBounded(materialItem, 'hand', 8000);
      await sleep(120);
    }
    let doneCells = 0;
    for (const cell of plan.cells) {
      if (autonomy.token !== token) break;
      if (!bot || !bot.entity) break;
      doneCells += 1;
      if (doneCells % 10 === 0) {
        log(`build: ${doneCells}/${plan.cellCount}, поставлено ${built}, убрано ${cleared}`);
      }
      const base = bot.entity.position.floored();
      const target = base.offset(
        cell.x - base.x,
        cell.y - base.y,
        cell.z - base.z
      );
      const current = bot.blockAt(target);
      if (current && current.name === cell.block) continue;
      if (!isReplaceable(current)) {
        // Дерево, куст или чужой блок мешают — убираем, а не обходим.
        if (await clearBuildObstacle(current)) cleared += 1;
        else {
          failed += 1;
          continue;
        }
      }
      const available = bot.inventory
        .items()
        .find((item) => item.name === cell.block);
      if (!available) {
        prepared.missing[cell.block] =
          (prepared.missing[cell.block] || 0) + 1;
        break;
      }
      if (available.name !== (bot.heldItem && bot.heldItem.name)) {
        if (!(await equipBounded(available, 'hand'))) {
          failed += 1;
          continue;
        }
        await sleep(80);
      }
      // Клетка, в которой бот стоит (или блок под ногами), не заполнится,
      // пока она не отойдёт в сторону. Раньше такой блок молча терялся.
      if (!(await leaveBlockSpace(target))) {
        failed += 1;
        log(`build ${cell.block} @ ${target}: не смогла отойти от клетки`);
        continue;
      }
      const reachable = await approachBlock(target, 7000);
      if (!reachable) {
        failed += 1;
        continue;
      }
      const reference = findReference(target);
      if (!reference) {
        failed += 1;
        continue;
      }
      try {
        const placing = bot.placeBlock(
          reference,
          target.minus(reference.position)
        );
        placing.catch(() => {});
        await Promise.race([
          placing,
          sleep(8000).then(() => {
            throw new Error('сервер не подтвердил установку за 8 с');
          }),
        ]);
        const after = bot.blockAt(target);
        if (after && !isReplaceable(after)) {
          built += 1;
        } else {
          failed += 1;
          log(`build ${cell.block} @ ${target}: блок не появился`);
        }
      } catch (err) {
        failed += 1;
        log(`build ${cell.block} @ ${target}: ${err.message || err}`);
      }
      await sleep(60);
    }
    if (args.door !== false && autonomy.token === token) {
      log('Дверь: подбираю и ставлю');
      door = await placePlanDoor(plan, args);
      log(
        door.placed
          ? `Дверь: поставила ${door.name}`
          : `Дверь: ${door.reason || 'не поставлена'}`
      );
    }
  } finally {
    if (autonomy.token === token) stopAutonomy();
    try {
      finalMissing = (await prepareBuild(plan)).missing;
    } catch (_err) {
      // после обрыва связи оставляем последний известный список
    }
    if (originalHeld) {
      await equipBounded(originalHeld, 'hand', 3000);
    }
  }
  const missing = Object.keys(finalMissing).length;
  const complete = built + prepared.skipped.length === plan.cellCount;
  const text = [
    `Постройка ${plan.shape} ${plan.width}×${plan.depth}×${plan.height}: ` +
      `поставлено ${built}, пропущено ${prepared.skipped.length}, ` +
      `не удалось ${failed}` +
      (cleared ? `, убрано мешающих ${cleared}` : '') +
      '.',
    site && (site.dug || site.filled)
      ? `Площадка: убрано ${site.dug}, засыпано ${site.filled}.`
      : '',
    missing ? `Не хватило: ${formatResourceItems(finalMissing)}.` : '',
    door ? (door.placed ? `Дверь: ${door.name}.` : `Дверь не поставлена: ${door.reason}.`) : '',
    complete ? 'Готово.' : 'Постройка не завершена.',
  ]
    .filter(Boolean)
    .join(' ');
  let houseName = '';
  if (built > 0) {
    const saved = saveHouse(plan, input, { door });
    if (saved) {
      houseName = saved;
    }
  }
  if (missing && input.ask_for_materials !== false) {
    requestResources(finalMissing, `Для постройки ${plan.shape}.`, {
      chat: true,
    });
  }
  return {
    ok: complete,
    content: houseName
      ? `${text} Запомнила архитектуру как «${houseName}».`
      : text,
    data: {
      ...summary,
      built,
      failed,
      cleared,
      door,
      complete,
      missing: finalMissing,
      house: houseName || null,
    },
  };
}

async function roam(input) {
  if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
  const seconds = Math.trunc(clampNumber(input.seconds, 5, 120, 25));
  const radius = clampNumber(input.radius, 3, 32, 12);
  const token = startAutonomy('roam', seconds);
  const deadline = Date.now() + seconds * 1000;
  let steps = 0;
  while (autonomy.token === token && Date.now() < deadline) {
    if (!bot || !bot.entity) break;
    const angle = Math.random() * Math.PI * 2;
    const distance = 4 + Math.random() * Math.max(1, radius - 4);
    const target = bot.entity.position.offset(
      Math.cos(angle) * distance,
      0,
      Math.sin(angle) * distance
    );
    const ground = bot.blockAt(target.offset(0, -1, 0));
    if (!isSolidBlock(ground)) {
      await sleep(200);
      continue;
    }
    if (!setBotGoal(new goals.GoalNear(target.x, target.y, target.z, 2), 'task')) {
      log('roam: pathfinder недоступен');
    }
    const stepDeadline = Math.min(deadline, Date.now() + 8000);
    while (
      autonomy.token === token &&
      bot &&
      bot.entity &&
      Date.now() < stepDeadline &&
      bot.entity.position.distanceTo(target) > 2.5
    ) {
      await sleep(200);
    }
    steps += 1;
    if (autonomy.token !== token) break;
    try {
      await bot.look(Math.random() * Math.PI * 2, -0.2, true);
    } catch (_err) {
      // взгляд не критичен
    }
    await sleep(400);
  }
  if (autonomy.token === token) stopAutonomy();
  return {
    ok: steps > 0,
    content:
      steps > 0
        ? `Погуляла: ${steps} переходов за ${seconds} с.`
        : 'Не удалось начать прогулку.',
    data: { steps, seconds },
  };
}

function cleanMotd(raw) {
  if (raw == null) return '';
  let text;
  if (typeof raw === 'string') {
    const value = raw.trim();
    // Кик в 1.19+ приходит компонентом, а не строкой: String(object) давал
    // бесполезное «[object Object]» в логе и в событии kicked.
    text =
      value.startsWith('{') || value.startsWith('[') || value.startsWith('"')
        ? componentText(value)
        : value;
  } else {
    text = componentText(raw);
  }
  const clean = String(text || '').replace(/§./g, '').trim();
  return clean || (typeof raw === 'string' ? raw.trim() : '');
}

function discoverLan(timeoutMs) {
  const wait = Math.min(Math.max(Number(timeoutMs) || 2500, 500), 10000);
  return new Promise((resolve) => {
    const socket = dgram.createSocket({ type: 'udp4', reuseAddr: true });
    const found = new Map();
    let finished = false;

    const finish = () => {
      if (finished) return;
      finished = true;
      try {
        socket.close();
      } catch (_err) {
        // socket already closed
      }
      resolve(Array.from(found.values()));
    };

    socket.on('message', (message, rinfo) => {
      const text = message.toString('utf8');
      const portMatch = /\[AD\](\d+)\[\/AD\]/.exec(text);
      if (!portMatch) return;
      const motdMatch = /\[MOTD\]([\s\S]*?)\[\/MOTD\]/.exec(text);
      const port = Number(portMatch[1]);
      const key = `${rinfo.address}:${port}`;
      found.set(key, {
        host: rinfo.address,
        port,
        motd: motdMatch ? cleanMotd(motdMatch[1]) : '',
      });
    });

    socket.on('error', (err) => {
      log(`LAN discovery: ${err.message}`);
      finish();
    });

    try {
      socket.bind(4445, () => {
        try {
          socket.addMembership('224.0.2.60');
        } catch (err) {
          log(`LAN multicast: ${err.message}`);
        }
      });
    } catch (err) {
      log(`LAN bind: ${err.message}`);
      finish();
      return;
    }
    setTimeout(finish, wait);
  });
}

function stopAutonomy(reason) {
  const previous = autonomy.label;
  autonomy.token += 1;
  if (autonomy.timer) {
    clearTimeout(autonomy.timer);
    autonomy.timer = null;
  }
  autonomy.label = '';
  if (
    previous.startsWith('follow:') &&
    life.follow &&
    life.follow.commanded
  ) {
    // Обычная остановка (опасность, таймаут, новая задача) не должна
    // стирать приказ хозяина: после боя она снова пойдёт за ним.
    life.followGoalFor = null;
    if (reason === 'manual' || reason === 'user' || reason === 'stop') {
      life.follow = null;
    }
  }
  // Остановка автономии снимает любую цель — чью бы то ни было.
  clearBotGoal(null, true);
  if (reason) {
    emit('connection_status', { state: 'autonomy_stopped', reason });
  }
}

function startAutonomy(label, seconds) {
  stopAutonomy();
  const cap = Math.min(
    Math.max(Number(seconds) || 30, 1),
    Math.max(1, Number(config.max_autonomy_seconds) || 120)
  );
  const token = autonomy.token;
  autonomy.label = label;
  autonomy.timer = setTimeout(() => {
    if (autonomy.token !== token) return;
    stopAutonomy('timeout');
    log(`Автономия «${label}» остановлена по таймеру`);
  }, cap * 1000);
  return token;
}

function positionText(position) {
  if (!position) return '—';
  return `${position.x.toFixed(1)}, ${position.y.toFixed(1)}, ${position.z.toFixed(1)}`;
}

function playerEntity(name) {
  if (!bot || !name) return null;
  const exact = bot.players[name];
  if (exact && exact.entity) return exact.entity;
  const lower = String(name).toLowerCase();
  for (const [key, player] of Object.entries(bot.players)) {
    if (key.toLowerCase() === lower && player.entity) return player.entity;
  }
  return null;
}

function equipmentSlot(instance, index) {
  if (
    instance &&
    instance.inventory &&
    Array.isArray(instance.inventory.slots) &&
    instance.inventory.slots[index]
  ) {
    const item = instance.inventory.slots[index];
    return { name: item.name, count: item.count };
  }
  return null;
}

/**
 * Реальная экипировка из слотов инвентаря (5..8 — броня, 45 — левая рука).
 * Нужна, чтобы бот не говорил «надела незерит», стоя голой.
 */
function equipmentSummary(instance) {
  const hand =
    instance && instance.heldItem
      ? { name: instance.heldItem.name, count: instance.heldItem.count }
      : equipmentSlot(instance, 36 + Number(instance && instance.quickBarSlot) || 36);
  return {
    head: equipmentSlot(instance, 5),
    chest: equipmentSlot(instance, 6),
    legs: equipmentSlot(instance, 7),
    feet: equipmentSlot(instance, 8),
    offhand: equipmentSlot(instance, 45),
    hand,
  };
}

function equipmentLine(equipment) {
  const parts = [];
  for (const [slot, label] of [
    ['head', 'шлем'],
    ['chest', 'нагрудник'],
    ['legs', 'поножи'],
    ['feet', 'ботинки'],
  ]) {
    const item = equipment && equipment[slot];
    parts.push(`${label}: ${item ? item.name : 'пусто'}`);
  }
  const hand = equipment && equipment.hand;
  parts.push(`в руке: ${hand ? hand.name : 'пусто'}`);
  return parts.join(', ');
}

function statusPayload() {
  if (!bot || !bot.entity) {
    return {
      connected: false,
      server,
      error: lastError,
    };
  }
  const players = Object.keys(bot.players || {}).filter(
    (name) => name !== bot.username
  );
  return {
    connected: true,
    server,
    username: bot.username,
    version: bot.version,
    dimension: bot.game ? bot.game.dimension : '',
    health: bot.health,
    food: bot.food,
    yaw: bot.entity ? bot.entity.yaw : null,
    pitch: bot.entity ? bot.entity.pitch : null,
    position: bot.entity.position
      ? {
          x: bot.entity.position.x,
          y: bot.entity.position.y,
          z: bot.entity.position.z,
        }
      : null,
    players,
    nearby_players: nearbyPlayers(bot, 24),
    nearby_mobs: nearbyMobs(bot, 24),
    mobs: allMobs(bot, 24),
    blocks_nearby: blockSummary(bot, 12),
    beds: bedPositions(bot, 32),
    doors: doorPositions(bot, 24),
    home: homeInfo(bot),
    time: bot.time ? bot.time.timeOfDay : null,
    raining: Boolean(bot.isRaining),
    inventory: inventoryCounts(),
    held_item: bot.heldItem
      ? { name: bot.heldItem.name, count: bot.heldItem.count }
      : null,
    equipment: equipmentSummary(bot),
    autonomy: autonomy.label,
    commands_allowed: commandsKnownAllowed(),
    commands_access: commandAccess.state,
    paused: life.paused,
    auto_eat: config.auto_eat !== false,
  };
}

function statusText(payload) {
  if (!payload.connected) {
    const where = payload.server
      ? `Последний сервер: ${payload.server.host}:${payload.server.port}.`
      : 'Подключения нет.';
    return `${where} ${payload.error ? `Ошибка: ${payload.error}` : ''}`.trim();
  }
  const p = payload;
  const pos = p.position
    ? `${p.position.x.toFixed(1)}, ${p.position.y.toFixed(1)}, ${p.position.z.toFixed(1)}`
    : '—';
  const inventory = Object.entries(p.inventory || {})
    .map(([name, count]) => `${name} ×${count}`)
    .join(', ');
  const owners = commandPlayerNames();
  const playersNear = (p.nearby_players || [])
    .map(
      (player) =>
        `${player.name} в ${positionText(player.position)} ` +
        `(${Math.round(player.distance)} блок.)` +
        (owners.has(player.name.toLowerCase()) ? ' — это хозяин' : '')
    )
    .join('; ');
  const mobsNear = (p.nearby_mobs || [])
    .map(
      (mob) =>
        `${mob.name} в ${positionText(mob.position)} ` +
        `(${Math.round(mob.distance)} блок.)`
    )
    .join('; ');
  const mobCounts = (p.mobs || [])
    .map(
      (mob) =>
        `${mob.name} ×${mob.count} ` +
        `(${Math.round(mob.distance)} блок.${mob.hostile ? ', враждебный' : ''})`
    )
    .join('; ');
  const blocks = (p.blocks_nearby || [])
    .map((block) => `${block.name} ×${block.count}`)
    .join(', ');
  const beds = (p.beds || [])
    .map(
      (bed) =>
        `${positionText(bed.position)} (${Math.round(bed.distance)} блок.)`
    )
    .join('; ');
  const home = p.home
    ? `${positionText(p.home.position)} ` +
      `(источник: ${p.home.source}, ${Math.round(p.home.distance ?? 0)} блок. от меня)`
    : 'неизвестна';
  const doors = (p.doors || [])
    .map(
      (door) =>
        `${positionText(door.position)} (${Math.round(door.distance)} блок.)`
    )
    .join('; ');
  return [
    `Minecraft: подключено к ${p.server.host}:${p.server.port}`,
    `ник ${p.username}, версия ${p.version || '?'}, измерение ${p.dimension || '?'}`,
    `здоровье ${p.health ?? '?'}, еда ${p.food ?? '?'}, координаты ${pos}`,
    `смотрит: yaw ${p.yaw ?? '?'}, pitch ${p.pitch ?? '?'}`,
    `дом/точка возрождения: ${home}`,
    beds ? `кровати рядом: ${beds}` : 'кроватей в пределах 32 блок. не вижу',
    doors ? `двери рядом: ${doors}` : 'дверей в пределах 24 блок. не вижу',
    `время: ${p.time ?? '?'}, дождь: ${p.raining ? 'да' : 'нет'}`,
    `блоки вокруг (до 12 блок.): ${blocks || 'не разобрала'}`,
    `мобы в пределах 24 блок.: ${mobCounts || 'никого нет'}`,
    `игроков на сервере: ${(p.players || []).join(', ') || 'нет'}`,
    playersNear ? `игроки рядом: ${playersNear}` : 'игроков рядом нет',
    mobsNear ? `враждебные мобы рядом: ${mobsNear}` : 'враждебных мобов рядом нет',
    inventory ? `инвентарь: ${inventory}` : 'инвентарь пуст',
    p.held_item ? `в руке: ${p.held_item.name} ×${p.held_item.count}` : 'в руке пусто',
    `надето: ${equipmentLine(p.equipment)}`,
    p.autonomy ? `автономия: ${p.autonomy}` : 'автономия: нет',
    `команды сервера (/give): ${commandAccessLabel()}`,
    p.paused ? 'поведение: пауза (mc_resume — продолжить)' : 'поведение: активно',
    `автоеда: ${p.auto_eat ? 'вкл' : 'выкл'}`,
  ].join('\n');
}

function rememberHome(position, source) {
  if (
    !position ||
    ![position.x, position.y, position.z].every(Number.isFinite)
  ) {
    return;
  }
  home = {
    position: { x: position.x, y: position.y, z: position.z },
    source,
  };
}

function attachEvents(instance) {
  instance.on('spawn', () => {
    lastError = '';
    if (!home && instance.spawnPoint) {
      rememberHome(instance.spawnPoint, 'spawn_point');
    }
    emit('connection_status', {
      state: 'connected',
      host: server ? server.host : '',
      port: server ? server.port : 0,
      username: instance.username,
      version: instance.version,
    });
    log(`Подключено к ${server ? `${server.host}:${server.port}` : 'серверу'}`);
    // Счётчик обнулится только через stable_reset_seconds стабильной связи.
    scheduleStableReset();
    startSafety();
    startSurvival();
    startLife();
  });

  instance.on('respawn', () => {
    log('Возродилась, продолжаю жить дальше.');
    // Не перезаписываем дом точкой возрождения: иначе «!home» и кровать
    // хозяина теряются после каждой смерти.
    if (!home && instance.entity && instance.entity.position) {
      rememberHome(instance.entity.position, 'respawn');
      log(`Дом (точка возрождения): ${positionText(instance.entity.position)}`);
    }
    if (bot === instance) {
      startSafety();
      startSurvival();
      startLife();
    }
  });

  instance.on('entitySleep', (entity) => {
    if (!entity || entity === instance.entity || entity.type !== 'player') return;
    if (!entity.position) return;
    // Чужая кровать не должна становиться домом бота: в LAN любой игрок
    // мог увести его «домой» к себе. Для хозяина с кодом нужен !auth.
    if (!canUseChatCommand(entity.username)) return;
    rememberHome(entity.position, `bed:${entity.username || 'player'}`);
    log(`Кровать хозяина ${entity.username || 'player'}: ${positionText(entity.position)}`);
  });

  instance.on('end', (reason) => {
    const text = reason ? String(reason) : 'соединение закрыто';
    emit('connection_status', { state: 'disconnected', reason: text });
    log(`Соединение закрыто: ${text}`);
    clearStableTimer();
    if (authTtlMs() <= 0) clearAuth('переподключение (auth_ttl_minutes=0)');
    stopSafety();
    stopSurvival();
    stopLife();
    const wasCurrent = bot === instance;
    if (wasCurrent) bot = null;
    stopAutonomy();
    if (wasCurrent) scheduleReconnect(text);
  });

  instance.on('kicked', (reason) => {
    const text = cleanMotd(reason);
    lastError = text;
    emit('kicked', { reason: text });
    if (bot === instance) scheduleReconnect(`кик: ${text}`);
  });

  instance.on('error', (err) => {
    lastError = err && err.message ? err.message : String(err);
    emit('error', { message: lastError });
    log(`Ошибка Minecraft: ${lastError}`);
  });

  // Основной путь mineflayer. Сырой мост ниже может прислать то же самое
  // сообщение ещё раз — dispatchPlayerChat отбрасывает дубли по ключу.
  instance.on('chat', (username, message) => {
    dispatchPlayerChat(instance, username, message, 'chat');
  });

  instance.on('playerCollect', (collector, collected) => {
    const isSelf =
      collector === instance.entity ||
      (collector && collector.username === instance.username);
    if (!isSelf) return;
    let item = null;
    try {
      item = collected && collected.getDroppedItem
        ? collected.getDroppedItem()
        : null;
    } catch (_err) {
      // предмет уже мог быть удалён сервером
    }
    const name = String(
      (item && (item.displayName || item.name)) ||
        (collected && collected.name) ||
        'предмет'
    );
    const count = Number(item && item.count) || 1;
    const giver = nearbyPlayers(instance, 6)[0];
    emit('item_received', {
      item: name,
      count,
      player: giver ? giver.name : '',
      position: instance.entity ? instance.entity.position : null,
    });
    // В чат — только запись в лог: раньше каждый /give превращался в
    // «Спасибо, подобрала…» и чат тонул в спаме.
    log(`Подобрала ${name} ×${count}${giver ? ` от ${giver.name}` : ''}`);
  });

  instance.on('entityHurt', (entity, source) => {
    if (entity !== instance.entity) return;
    const attacker =
      source && source !== entity && source !== instance.entity ? source : null;
    const by = attacker
      ? String(attacker.username || attacker.name || 'кто-то')
      : 'кто-то';
    const now = Date.now();
    life.threat = { entity: attacker, at: now };
    emit('attacked', {
      by,
      health: instance.health,
      food: instance.food,
      position: instance.entity ? instance.entity.position : null,
    });
    log(`Ранена: ${by}, здоровье ${instance.health}/20`);
    if (attacker && attacker.position) {
      try {
        instance.lookAt(attacker.position.offset(0, 1.6, 0), true);
      } catch (_err) {
        // источник мог исчезнуть
      }
      // Игрок бьёт, а бой с мобами её не касается: на низком здоровье
      // отходим, а не стоим под ударами. Мобов разбирает combatTick.
      if (
        attacker.type === 'player' &&
        Number(instance.health) > 0 &&
        Number(instance.health) <= 7 &&
        instance.entity
      ) {
        const pos = instance.entity.position;
        const dx = pos.x - attacker.position.x;
        const dz = pos.z - attacker.position.z;
        const len = Math.hypot(dx, dz) || 1;
        const away = pos.offset((dx / len) * 9, 0, (dz / len) * 9);
        if (setBotGoal(new goals.GoalNear(away.x, away.y, away.z, 2), 'combat')) {
          combat.retreatTo = away;
          combat.lastRetreat = now;
          log(`Игрок ${by} бьёт, здоровье ${Math.round(instance.health)}/20 — отхожу`);
        }
      }
    }
    if (
      attacker &&
      attacker.type === 'player' &&
      by !== instance.username &&
      now - life.lastHitChat > 2500
    ) {
      life.lastHitChat = now;
      try {
        instance.chat(`${by}, эй, за что?`);
      } catch (_err) {
        // соединение могло закрыться
      }
    }
  });

  instance.on('playerJoined', (player) => {
    if (player.username !== instance.username) {
      emit('player_joined', { player: player.username });
    }
  });

  instance.on('playerLeft', (player) => {
    if (player.username !== instance.username) {
      emit('player_left', { player: player.username });
    }
  });

  instance.on('death', () => {
    log('Умерла в игре — возрождаюсь, в сервере остаюсь.');
    stopSurvival();
    stopLife();
    emit('death', {
      position: instance.entity ? instance.entity.position : null,
    });
    stopAutonomy('death');
    // mineflayer обычно шлёт команду возрождения сам, но на 26.x это не
    // всегда проходит: дублируем через задержку, чтобы не застрять на экране
    // смерти и не «выйти с сервера».
    setTimeout(() => {
      if (bot !== instance || instance.isAlive !== false) return;
      try {
        instance.respawn();
        log('Команда возрождения отправлена повторно.');
      } catch (_err) {
        // уже возродилась — ничего делать не нужно
      }
    }, 1500);
  });

  instance.on('health', () => {
    if (instance.health <= 6) {
      emit('health_low', {
        health: instance.health,
        food: instance.food,
      });
    }
  });
}

/** Запоминаем мир, чтобы после перезапуска бота вернуться в него самой. */
function rememberServer(instance) {
  if (!server || !server.host || !server.port) return;
  try {
    fs.writeFileSync(
      LAST_SERVER_FILE,
      JSON.stringify(
        {
          host: server.host,
          port: server.port,
          username: instance.username || server.username,
          version: instance.version || server.version || '',
          saved_at: Date.now(),
        },
        null,
        2
      )
    );
  } catch (_err) {
    // не удалось записать состояние — автоподключения просто не будет
  }
}

function lastServer() {
  try {
    const data = JSON.parse(fs.readFileSync(LAST_SERVER_FILE, 'utf8'));
    if (!data.host || !data.port) return null;
    if (Date.now() - Number(data.saved_at || 0) > 7 * 24 * 3600 * 1000) return null;
    return data;
  } catch (_err) {
    return null;
  }
}

function clearStableTimer() {
  if (stableTimer) {
    clearTimeout(stableTimer);
    stableTimer = null;
  }
}

/**
 * Сбрасывает счётчик попыток только после стабильного соединения.
 *
 * Раньше счётчик обнулялся прямо в обработчике ``spawn``. При двух ботах
 * с одним ником это превращало серию киков в бесконечный цикл: каждый
 * успешный вход снова разрешал пять попыток.
 */
function scheduleStableReset() {
  clearStableTimer();
  const seconds =
    Number(config.stable_reset_seconds) || DEFAULT_STABLE_SECONDS;
  stableTimer = setTimeout(() => {
    stableTimer = null;
    if (bot) reconnectAttempts = 0;
  }, Math.max(5, seconds) * 1000);
  if (stableTimer.unref) stableTimer.unref();
}

/** Возврат в мир после смерти/кика/обрыва — с задержкой и лимитом попыток. */
function scheduleReconnect(reason) {
  if (config.auto_reconnect === false) return;
  if (intentionalDisconnect || reconnectTimer) return;
  const target = server;
  if (!target || !target.host || !target.port) return;
  const limit = Math.max(1, Number(config.max_reconnect_attempts) || 5);
  if (reconnectAttempts >= limit) {
    log(`Автопереподключение: лимит попыток исчерпан (${reason})`);
    return;
  }
  const delay = Math.min(30000, 1500 * Math.pow(2, reconnectAttempts));
  reconnectAttempts += 1;
  log(
    `Соединение потеряно (${reason}). Возвращаюсь в мир через ` +
      `${Math.round(delay / 1000)} с…`
  );
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connect({
      host: target.host,
      port: target.port,
      username: target.username,
      version: target.version,
      _auto: true,
    }).catch((err) => {
      log(`Автопереподключение: ${err && err.message ? err.message : err}`);
      // Раньше здесь была только запись в лог: пять попыток фактически
      // превращались в одну. Продолжаем, пока не исчерпан лимит.
      if (!intentionalDisconnect) {
        scheduleReconnect(`ошибка подключения: ${err && err.message ? err.message : err}`);
      }
    });
  }, delay);
}

function cancelAutoConnect() {
  if (autoConnectTimer) {
    clearTimeout(autoConnectTimer);
    autoConnectTimer = null;
  }
}

async function disconnect(reason, intentional = true) {
  intentionalDisconnect = intentional;
  // Подтверждение хозяина переживает короткий обрыв: иначе после каждого
  // кика нужно заново вводить !auth. Смена мира/ручное отключение чистят
  // его отдельно.
  cancelAutoConnect();
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  stopSafety();
  stopSurvival();
  stopLife();
  stopAutonomy();
  const instance = bot;
  bot = null;
  if (!instance) return false;
  try {
    instance.quit(reason || 'Nemusya disconnect');
  } catch (_err) {
    try {
      instance.end(reason || 'Nemusya disconnect');
    } catch (_err2) {
      // already closed
    }
  }
  await sleep(250);
  return true;
}

/** Возвращает имя версии, если сервер сообщил поддерживаемую версию. */
function pingVersion(host, port, timeoutMs) {
  if (!minecraftProtocol || !minecraftProtocol.ping) {
    return Promise.resolve('');
  }
  return new Promise((resolve) => {
    let settled = false;
    let timer = null;
    const finish = (version) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      resolve(version || '');
    };
    timer = setTimeout(() => finish(''), timeoutMs);
    try {
      minecraftProtocol.ping({ host, port, version: false }, (err, response) => {
        if (err || !response || !response.version) return finish('');
        const name = String(response.version.name || '');
        const tested = Array.isArray(mineflayer.testedVersions)
          ? mineflayer.testedVersions
          : [];
        finish(tested.includes(name) ? name : '');
      });
    } catch (_err) {
      finish('');
    }
  });
}

async function connect(args) {
  const options = args || {};
  if (!options._auto) {
    reconnectAttempts = 0;
    // Ручное подключение означает новый мир/сессию — старое подтверждение
    // хозяина к нему не относится.
    clearAuth('ручное подключение');
  }
  cancelAutoConnect();
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  if (bot) await disconnect('reconnect');
  resetCommandAccess();

  if (!(await acquireWorkerLock())) {
    throw new Error(
      'Minecraft уже ведёт другой экземпляр Немуси. ' +
        'Закройте второе окно или дождитесь остановки автозапуска.'
    );
  }
  intentionalDisconnect = false;

  let host = String(options.host || config.host || '').trim();
  let port = Number(options.port || config.port) || 0;
  let discovered = null;
  if (!host || !port) {
    const worlds = await discoverLan(
      options.discovery_timeout_ms || config.discovery_timeout_ms || 2500
    );
    if (!worlds.length) {
      throw new Error(
        'LAN-мир не найден. Откройте мир через «Открыть мир для Сети» ' +
          'или укажите host и port из чата Minecraft.'
      );
    }
    discovered = host
      ? worlds.find((world) => world.host === host) || worlds[0]
      : worlds[0];
    host = host || discovered.host;
    port = port || discovered.port;
  }
  port = port || 25565;

  const username =
    String(options.username || config.username || 'Nemusya').slice(0, 16) ||
    'Nemusya';
  const botOptions = {
    host,
    port,
    username,
    auth: 'offline',
    hideErrors: true,
  };
  let version = options.version || config.version;
  if (!version) {
    version = await pingVersion(
      host,
      port,
      Math.max(1000, Number(options.ping_timeout_ms) || 4000)
    );
  }
  if (version) botOptions.version = String(version);

  server = {
    host,
    port,
    username,
    motd: discovered ? discovered.motd : '',
  };
  connecting = new Promise((resolve, reject) => {
    let settled = false;
    let timer = null;
    const instance = mineflayer.createBot(botOptions);
    instance.loadPlugin(pathfinder);
    // Иначе pathfinder встаёт перед закрытой дверью и «не знает», что её
    // можно открыть. Отключается через config.open_doors: false.
    if (
      config.open_doors !== false &&
      instance.pathfinder &&
      instance.pathfinder.movements
    ) {
      instance.pathfinder.movements.canOpenDoors = true;
    }
    if (collectBlockPlugin) instance.loadPlugin(collectBlockPlugin);
    bot = instance;
    attachEvents(instance);
    // Сырой мост чата: на 26.x встроенный плагин mineflayer падает на
    // registry-id chatType, и все команды (!auth/!home) теряются.
    attachRawChatBridge(instance);

    const finish = (error) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      if (error) {
        lastError = error.message || String(error);
        if (bot === instance) bot = null;
        reject(error);
      } else {
        server.version = instance.version || '';
        rememberServer(instance);
        resolve();
      }
    };
    timer = setTimeout(
      () => finish(new Error('таймаут подключения к Minecraft')),
      Math.max(5000, Number(options.timeout_ms) || 20000)
    );
    instance.once('spawn', () => {
      // Счётчик сбрасывает scheduleStableReset из attachEvents, а не
      // мгновенный вход: иначе кик-цикл никогда не исчерпает лимит.
      finish(null);
    });
    instance.once('error', (err) => finish(err));
    instance.once('end', (reason) =>
      finish(new Error(`сервер закрыл соединение: ${reason || '?'}`))
    );
  });

  try {
    await connecting;
  } catch (err) {
    const auto = Boolean(options._auto);
    await disconnect('connect failed', auto);
    // disconnect() выставляет intentionalDisconnect=true для авто-попытки
    // (чтобы её собственный обработчик 'end' не плодил таймеры). Но вызывающий
    // код должен запланировать следующую попытку, поэтому для авто снимаем
    // флаг обратно: иначе цепочка реконнектов обрывается после первой ошибки.
    intentionalDisconnect = !auto;
    throw err;
  } finally {
    connecting = null;
  }
  return statusPayload();
}

async function invoke(tool, args) {
  const input = args || {};
  switch (tool) {
    case 'mc_discover': {
      const worlds = await discoverLan(input.timeout_ms || 2500);
      if (!worlds.length) {
        return {
          ok: true,
          content:
            'LAN-миры не найдены. Убедитесь, что мир открыт через ' +
            '«Открыть мир для Сети», и что брандмауэр не блокирует UDP 4445.',
          data: { worlds: [] },
        };
      }
      return {
        ok: true,
        content: worlds
          .map(
            (world) =>
              `${world.motd || 'Minecraft'} — ${world.host}:${world.port}`
          )
          .join('\n'),
        data: { worlds },
      };
    }
    case 'mc_connect': {
      const payload = await connect(input);
      return { ok: true, content: statusText(payload), data: payload };
    }
    case 'mc_status': {
      const payload = statusPayload();
      return { ok: true, content: statusText(payload), data: payload };
    }
    case 'mc_players': {
      if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
      const players = Object.keys(bot.players || {})
        .filter((name) => name !== bot.username)
        .map((name) => {
          const player = bot.players[name];
          const entity = player ? player.entity : null;
          return {
            name,
            position: entity ? entity.position : null,
          };
        });
      return {
        ok: true,
        content: players.length
          ? players
              .map(
                (player) =>
                  `${player.name}: ${positionText(player.position)}`
              )
              .join('\n')
          : 'На сервере нет других игроков.',
        data: { players },
      };
    }
    case 'mc_send_chat': {
      if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
      const text = String(input.text || '').trim();
      if (!text) throw new Error('пустое сообщение');
      bot.chat(text.slice(0, 250));
      return { ok: true, content: `Отправлено в чат: ${text.slice(0, 250)}` };
    }
    case 'mc_give': {
      if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
      const player = playerEntity(input.player);
      if (!player || !player.position) {
        throw new Error(`игрок ${input.player || '?'} не виден на сервере`);
      }
      if (!bot.toss) throw new Error('плагин инвентаря не загрузился');
      const item = findInventoryItem(bot, input.item);
      if (!item) {
        throw new Error(`в инвентаре нет предмета ${input.item || '?'}`);
      }
      const count = Math.min(
        Math.max(requestedAmount(input, item.count, item.count), 1),
        item.count
      );
      try {
        await bot.lookAt(player.position.offset(0, 1.6, 0), true);
      } catch (_err) {
        // развернуться не обязательно — предмет всё равно выпадет рядом
      }
      await bot.toss(item.type, item.metadata, count);
      emit('item_given', {
        player: input.player,
        item: item.name,
        count,
        position: bot.entity ? bot.entity.position : null,
      });
      log(`Отдала ${item.name} ×${count} игроку ${input.player}`);
      return {
        ok: true,
        content: `Отдала ${input.player} ${item.name} ×${count}.`,
        data: { player: input.player, item: item.name, count },
      };
    }
    case 'mc_eat': {
      if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
      if (Number(bot.food) >= 20) {
        return { ok: true, content: 'Сыта: еда 20/20.' };
      }
      const before = bot.food;
      await eatFood();
      survival.lastEat = Date.now();
      return {
        ok: true,
        content: `Поела: еда ${before} → ${bot.food}/20.`,
        data: { food: bot.food, health: bot.health },
      };
    }
    case 'mc_survival': {
      const enabled = input.enabled === undefined ? true : Boolean(input.enabled);
      config.auto_eat = enabled;
      if (enabled) startSurvival();
      else stopSurvival();
      return {
        ok: true,
        content: enabled
          ? 'Слежу за здоровьем и едой: автоеда включена.'
          : 'Автоеда выключена.',
        data: { auto_eat: enabled },
      };
    }
    case 'mc_request_resources': {
      if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
      const text = requestResources(
        input.items || input.resources || input.text,
        input.reason || '',
        { chat: true }
      );
      if (!text) {
        return {
          ok: false,
          content: 'В игре нет других игроков — просить некого.',
        };
      }
      return { ok: true, content: `Попросила в чате: ${text}`, data: { text } };
    }
    case 'mc_build': {
      return buildStructure(input);
    }
    case 'mc_houses': {
      const list = housesSummary();
      if (!list.length) {
        return {
          ok: true,
          content: 'Пока ничего не строила — архива домов нет.',
          data: { houses: [] },
        };
      }
      if (input && input.name) {
        const { house, name } = houseByName(input.name);
        if (!house) {
          return {
            ok: false,
            content: `Дома «${input.name}» нет. Знаю: ${describeHouses()}.`,
            data: { houses: list },
          };
        }
        return {
          ok: true,
          content:
            `«${name}»: ${house.shape} ${house.width}×${house.depth}×${house.height}, ` +
            `блоков ${(house.cells || []).length}.`,
          data: {
            name,
            house: {
              ...house,
              cells: input.cells === true ? house.cells : undefined,
              cell_count: (house.cells || []).length,
            },
          },
        };
      }
      return {
        ok: true,
        content: `Построенные дома: ${describeHouses()}.`,
        data: { houses: list },
      };
    }
    case 'mc_remodel': {
      return remodelHouse(input);
    }
    case 'mc_build_schematic': {
      return buildSchematic(input);
    }
    case 'mc_schematics': {
      const names = schematicNames();
      const files = schematicFiles();
      if (input && input.name) {
        const file = findSchematic(input.name);
        if (!file) {
          return {
            ok: false,
            content: `Схемы «${input.name}» нет. Есть: ${describeSchematics() || 'ничего'}.`,
            data: { schematics: names },
          };
        }
        try {
          const scheme = await parseSchematicFile(file);
          return {
            ok: true,
            content:
              `«${scheme.name}»: ${scheme.size.join('×')}, ` +
              `блоков ${scheme.blocks.length}, материалы: ` +
              `${formatResourceItems(scheme.materials) || 'воздух'}.`,
            data: {
              name: scheme.name,
              file,
              size: scheme.size,
              blocks: scheme.blocks.length,
              materials: scheme.materials,
            },
          };
        } catch (err) {
          return { ok: false, content: `Схема не читается: ${err.message || err}` };
        }
      }
      return {
        ok: true,
        content: names.length
          ? `Схемы: ${names.join(', ')}.`
          : 'Схем пока нет — загрузи .schem/.json/.litematic в настройках модуля.',
        data: { schematics: names, dir: schematicDir(), count: files.size },
      };
    }
    case 'mc_roam': {
      return roam(input);
    }
    case 'mc_follow_player': {
      if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
      const target = playerEntity(input.player);
      if (!target) {
        throw new Error(`игрок ${input.player || '?'} не виден на сервере`);
      }
      const distance = Math.min(Math.max(Number(input.distance) || 2, 1), 8);
      // Берём канонический ник из сервера, иначе "assembly_1" не совпадёт
      // с "Assembly_1" в lifeTick и команда превратится в стояние.
      const canonical = target.username || String(input.player);
      if (life.paused) startLife();
      const token = startAutonomy(`follow:${canonical}`, input.seconds || 60);
      life.follow = {
        name: canonical,
        distance,
        commanded: true,
        token,
      };
      life.followGoalFor = canonical;
      setBotGoal(new goals.GoalFollow(target, distance), 'follow', true);
      try {
        await bot.lookAt(target.position.offset(0, 1.6, 0), false);
      } catch (_err) {
        // взгляд не критичен
      }
      return {
        ok: true,
        content: `Иду за ${canonical} на дистанции ${distance}.`,
      };
    }
    case 'mc_goto': {
      if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
      let target = null;
      if (input.player) {
        const entity = playerEntity(input.player);
        if (!entity) throw new Error(`игрок ${input.player} не виден`);
        target = entity.position;
      } else {
        const x = Number(input.x);
        const y = Number(input.y);
        const z = Number(input.z);
        if (![x, y, z].every(Number.isFinite)) {
          throw new Error('нужны координаты x, y, z или имя игрока');
        }
        target = { x, y, z };
      }
      const range = Math.min(Math.max(Number(input.range) || 2, 1), 16);
      const seconds = Math.trunc(clampNumber(input.seconds, 3, 120, 30));
      const token = startAutonomy(`goto:${positionText(target)}`, seconds);
      const deadline = Date.now() + seconds * 1000;
      setBotGoal(
        new goals.GoalNear(target.x, target.y, target.z, range),
        'task'
      );
      let distance = Infinity;
      try {
        // Ждём прихода, а не возвращаемся сразу: иначе агент думает, что
        // уже на месте, и следующая команда обрывает путь.
        while (
          autonomy.token === token &&
          bot &&
          bot.entity &&
          Date.now() < deadline
        ) {
          const pos = bot.entity.position;
          distance = Math.hypot(
            pos.x - target.x,
            pos.y - target.y,
            pos.z - target.z
          );
          if (distance <= range + 0.6) break;
          await sleep(300);
        }
      } finally {
        if (goalOwner === 'task') clearBotGoal('task');
        if (autonomy.token === token) stopAutonomy();
      }
      if (distance <= range + 1) {
        return {
          ok: true,
          content: `Пришла к ${positionText(target)} (осталось ${distance.toFixed(1)} блока).`,
          data: { arrived: true, distance },
        };
      }
      return {
        ok: false,
        content:
          `Не дошла до ${positionText(target)} за ${seconds} с — ` +
          `осталась в ${distance === Infinity ? 'неизвестно' : distance.toFixed(1)} блоках.`,
        data: { arrived: false, distance },
      };
    }
    case 'mc_collect': {
      if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
      if (!bot.collectBlock) {
        throw new Error('плагин collectBlock не загрузился');
      }
      const blockName = String(input.block || '').trim();
      const block = bot.registry.blocksByName[blockName];
      if (!block) throw new Error(`неизвестный блок: ${blockName}`);
      // «3 стака» — это 192 блока, а не 3. Раньше count обрезался до 16 и
      // задача считалась выполненной, хотя бот приносил горсть.
      const count = requestedAmount(input, 1, STACK_SIZE * 64);
      // Хозяин мог выдать ресурсы через /give: считаем то, что уже лежит в
      // инвентаре, иначе она копает «до числа», которого давно достигла.
      const already = countItem(blockName);
      if (already >= count) {
        return {
          ok: true,
          content:
            `Уже есть ${blockName}: ${already} (просили ${count}) — ` +
            'копать не нужно.',
          data: {
            collected: 0,
            have: already,
            requested: count,
            block: blockName,
            noop: true,
          },
        };
      }
      const stillNeeded = count - already;
      const radius = Math.min(Math.max(Number(input.radius) || 24, 2), 48);
      const tool = await ensureToolForBlock(blockName);
      if (!tool.ok) {
        return {
          ok: false,
          content:
            tool.content ||
            `Нечем добывать ${blockName}: нет подходящего инструмента.`,
          data: { collected: 0, block: blockName, needed: count },
        };
      }
      const token = startAutonomy(
        `collect:${blockName}`,
        Math.max(85, stillNeeded * 2)
      );
      acknowledge(
        `Приняла: добываю ${blockName} до ${count}` +
          (already ? ` (у меня уже ${already})` : '')
      );
      let collected = 0;
      let failures = 0;
      // Добываем партиями, пока не набрали нужное количество или не кончились
      // блоки/время. findBlocks считает от текущей позиции, поэтому вызываем
      // его в цикле, а не один раз. Ограничиваем только серию неудач, иначе
      // «3 стака» (192 блока) упирались в лимит попыток.
      while (
        collected < stillNeeded &&
        autonomy.token === token &&
        failures < 12
      ) {
        const want = Math.min(stillNeeded - collected, 32);
        const positions = bot.findBlocks({
          matching: block.id,
          maxDistance: radius,
          count: want,
        });
        if (!positions.length) break;
        const before = collected;
        for (const position of positions) {
          if (autonomy.token !== token || collected >= count) break;
          const target = bot.blockAt(position);
          if (!target || target.name !== blockName) continue;
          // Копать блок под собой нельзя: она проваливается в яму и
          // застревает. Для спуска — mc_mine ступеньками.
          if (isUnderfootCell(position)) continue;
          if (autonomy.token !== token) break;
          try {
            await bot.collectBlock.collect(target, { ignoreNoPath: true });
            collected += 1;
          } catch (err) {
            log(`collect ${blockName}: ${err.message || err}`);
          }
        }
        failures = collected > before ? 0 : failures + 1;
      }
      if (autonomy.token === token) stopAutonomy();
      // Копала около себя: если провалилась в яму или ушла под блоки — наверх.
      const rescue = await selfRescue(`сбор ${blockName}`);
      const total = already + collected;
      return {
        ok: total >= count || collected > 0,
        content:
          (total >= count
            ? `Собрано блоков ${blockName}: ${collected}, стало ${total} ` +
              `(просили ${count}).`
            : collected > 0
              ? `Собрано блоков ${blockName}: ${collected}, стало ${total} ` +
                `из ${count} — рядом больше нет.`
              : `Не удалось собрать ${blockName}.`) +
          (rescue ? ` ${rescue.content}` : ''),
        data: {
          collected,
          have: total,
          requested: count,
          block: blockName,
          tool: tool.tool,
          escape: rescue ? rescue.data || null : null,
        },
      };
    }
    case 'mc_mine': {
      return await mineShaft(input);
    }
    case 'mc_surface': {
      return await climbToSurface(input);
    }
    case 'mc_attack_nearest': {
      if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
      const radius = Math.min(Math.max(Number(input.radius) || 6, 1), 16);
      const seconds = Math.min(Math.max(Number(input.seconds) || 10, 1), 30);
      const wanted = String(input.mob || '').trim().toLowerCase();
      const token = startAutonomy('attack', seconds);
      const deadline = Date.now() + seconds * 1000;
      let attacks = 0;
      while (autonomy.token === token && Date.now() < deadline) {
        const entity = bot.nearestEntity((candidate) => {
          if (!entityAttackable(candidate)) return false;
          if (!isMobEntity(candidate)) return false;
          if (wanted && String(candidate.name || '').toLowerCase() !== wanted) {
            return false;
          }
          // Пустой mob в манифесте означает «любой враждебный», а не корову.
          if (!wanted && !isHostileEntity(candidate)) return false;
          return candidate.position.distanceTo(bot.entity.position) <= radius;
        });
        if (!entity) {
          await sleep(500);
          continue;
        }
        try {
          const liveDistance = entity.position.distanceTo(bot.entity.position);
          if (!entityAttackable(entity)) {
            await sleep(200);
            continue;
          }
          if (liveDistance > ATTACK_REACH) {
            // Не тянемся через полкарты: подходим и бьём со следующего круга.
            setBotGoal(
              new goals.GoalNear(
                entity.position.x,
                entity.position.y,
                entity.position.z,
                2
              ),
              'task'
            );
            await sleep(400);
            continue;
          }
          if (goalOwner === 'task') clearBotGoal('task');
          await bot.lookAt(
            entity.position.offset(0, (entity.height || 1) * 0.8, 0),
            true
          );
          // Пока смотрели, моб мог умереть — тогда удар пришёлся бы в воздух.
          if (!entityAttackable(entity)) continue;
          bot.attack(entity);
          attacks += 1;
        } catch (err) {
          log(`attack: ${err.message || err}`);
        }
        await sleep(650);
      }
      if (autonomy.token === token) stopAutonomy();
      return {
        ok: attacks > 0,
        content: attacks
          ? `Атак: ${attacks}.`
          : 'Цель не найдена или атака не удалась.',
        data: { attacks },
      };
    }
    case 'mc_equip': {
      if (!bot || !bot.inventory) throw new Error('нет подключения к Minecraft');
      const items = bot.inventory.items();
      const kind = normalizeEquipmentQuery(input.item || input.slot || '');
      const wanted = [];
      if (
        input.armor === true ||
        kind === 'armor' ||
        kind === 'armor+weapon'
      ) {
        for (const slot of ['head', 'chest', 'legs', 'feet']) {
          wanted.push([slot, bestItemFor(items, slot)]);
        }
      }
      if (
        input.weapon === true ||
        kind === 'weapon' ||
        kind === 'armor+weapon'
      ) {
        wanted.push(['hand', bestItemFor(items, 'weapon')]);
      }
      if (!wanted.length) {
        if (kind === 'hand' || !kind) {
          wanted.push(['hand', bestItemFor(items, 'weapon')]);
        } else if (kind === 'sword' || kind === 'axe') {
          wanted.push(['hand', bestItemFor(items, kind)]);
        } else {
          const slot = {
            sword: 'hand',
            axe: 'hand',
            weapon: 'hand',
            head: 'head',
            chest: 'chest',
            legs: 'legs',
            feet: 'feet',
            offhand: 'offhand',
          }[kind] || String(input.slot || 'hand').toLowerCase();
          wanted.push([slot, bestItemFor(items, kind)]);
        }
      }
      const attempted = [];
      const errors = [];
      for (const [slot, item] of wanted) {
        if (!item) continue;
        try {
          await bot.equip(item, slot);
          attempted.push({ slot, name: item.name });
        } catch (err) {
          errors.push(`${slot}: ${err && err.message ? err.message : err}`);
        }
      }
      // Не верим bot.equip на слово: читаем слоты заново и сообщаем только то,
      // что реально надето. Иначе бот «надевал незерит», оставаясь голым.
      const equipment = equipmentSummary(bot);
      const equipped = [];
      const missing = [];
      for (const [slot, item] of wanted) {
        const actual = equipment[slot === 'hand' ? 'hand' : slot] || null;
        if (item && actual && actual.name === item.name) {
          equipped.push(`${actual.name} → ${slot}`);
        } else if (!item) {
          missing.push(`нет предмета для ${slot}`);
        } else {
          missing.push(
            `${slot}: ожидался ${item.name}, надето ${actual ? actual.name : 'пусто'}`
          );
        }
      }
      if (errors.length) missing.push(...errors);
      if (!equipped.length) {
        throw new Error(
          `ничего не надето; ${missing.join(', ') || 'нет подходящих вещей'}`
        );
      }
      log(`Надето (проверено): ${equipped.join(', ')}`);
      return {
        ok: true,
        content: `Надето: ${equipped.join(', ')}.${
          missing.length ? ` Не вышло: ${missing.join('; ')}.` : ''
        }`,
        data: { equipped, missing, equipment },
      };
    }
    case 'mc_door': {
      return useDoor(input || {});
    }
    case 'mc_craft': {
      if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
      const itemName = String(input.item || '').trim();
      const item = bot.registry.itemsByName[itemName];
      if (!item) throw new Error(`неизвестный предмет: ${itemName}`);
      // «3 стака» = 192. mc_craft раньше обрезал до 64 и докладывал успех,
      // хотя скрафтил втрое меньше.
      const count = requestedAmount(input, 1, STACK_SIZE * 64);
      const before = countItem(itemName);
      let made = false;
      let note = '';
      // Сначала обычный рецепт на месте (без стола, если не нужен): это дешевле.
      try {
        const recipes = bot.recipesFor(item.id, null, 1, null);
        if (recipes.length) {
          await bot.craft(recipes[0], count, null);
          made = countItem(itemName) > before;
        }
      } catch (err) {
        note = err && err.message ? err.message : String(err);
      }
      if (!made) {
        // Нет стола/материалов — рекурсивный крафт с добычей дерева/камня.
        made = await craftItem(itemName, count);
      }
      const gained = countItem(itemName) - before;
      return {
        ok: made && gained > 0,
        content:
          made && gained > 0
            ? `Скрафчено ${itemName}: +${gained} (просили ${count}).`
            : `Не удалось скрафтить ${itemName} × ${count}${
                note ? ` (${note})` : ''
              } — не хватает материалов или стола.`,
        data: {
          item: itemName,
          requested: count,
          gained: Math.max(0, gained),
          total: countItem(itemName),
        },
      };
    }
    case 'mc_stop': {
      const had = taskBusy();
      haltAll();
      return {
        ok: true,
        content: had
          ? 'Остановилась: текущая задача, бой и автоматическое поведение выключены.'
          : 'Уже стою без автоматического поведения.',
        data: { paused: true },
      };
    }
    case 'mc_resume': {
      if (!bot || !bot.entity) throw new Error('нет подключения к Minecraft');
      startLife();
      return {
        ok: true,
        content: 'Снова живу: слежу за игроком, окрестностями и опасностями.',
        data: { paused: false },
      };
    }
    case 'mc_disconnect': {
      const was = Boolean(bot);
      clearAuth('команда отключения');
      await disconnect('Nemusya disconnect');
      return {
        ok: true,
        content: was ? 'Отключилась от Minecraft.' : 'Уже не подключена.',
      };
    }
    default:
      throw new Error(`неизвестный инструмент: ${tool}`);
  }
}

async function handle(message) {
  if (!message || typeof message !== 'object') return;
  const id = message.id;
  const method = message.method;
  const params = message.params || {};
  try {
    if (method === 'initialize') {
      const supplied = params.config;
      config = Object.assign(
        // Без явного включения не отвечаем шаблонами: живой ответ даёт LLM.
        {
          canned_chat: false,
          auth_ttl_minutes: 60,
          stable_reset_seconds: 60,
          auto_connect: true,
        },
        supplied && typeof supplied === 'object' ? supplied : {}
      );
      const secret = commandSecret();
      if (secret && secret.length < 4) {
        log(
          'Код хозяина короче 4 символов: в LAN ник можно подделать, ' +
            'поставьте длинный command_secret.'
        );
      }
      cancelAutoConnect();
      reply(id, { ok: true, protocol: 1 });
      // После перезапуска бота воркер стартует пустым. Возвращаемся в последний
      // мир сами — иначе она «пропадает» и молчит в чате, пока её не позовут.
      if (config.auto_connect !== false) {
        const saved = lastServer();
        if (saved) {
          const target = {
            host: saved.host,
            port: saved.port,
            username: saved.username,
            version: saved.version,
          };
          autoConnectTimer = setTimeout(() => {
            autoConnectTimer = null;
            if (bot || connecting || intentionalDisconnect) return;
            log(
              `Автоподключение к последнему миру ${saved.host}:${saved.port}…`
            );
            connect({ ...target, _auto: true }).catch((err) => {
              const message = err && err.message ? err.message : err;
              log(`Автоподключение: ${message}`);
              // Мир могли открыть позже, а воркер Minecraft — ещё держать
              // старое ядро. Повторяем в рамках общего лимита попыток.
              if (intentionalDisconnect) return;
              server = {
                host: target.host,
                port: target.port,
                username: target.username,
                version: target.version,
              };
              scheduleReconnect(`автоподключение: ${message}`);
            });
          }, 800);
        }
      }
      return;
    }
    if (method === 'ping') {
      reply(id, { ok: true });
      return;
    }
    if (method === 'shutdown') {
      clearAuth('остановка модуля');
      await disconnect('shutdown');
      reply(id, { ok: true });
      setTimeout(() => {
        releaseWorkerLock();
        process.exit(0);
      }, 50);
      return;
    }
    if (method === 'invoke') {
      taskDepth += 1;
      try {
        const result = await invoke(params.tool, params.args || {});
        reply(id, result);
      } finally {
        taskDepth = Math.max(0, taskDepth - 1);
      }
      return;
    }
    reply(id, { ok: false, content: `неизвестный метод: ${method}` });
  } catch (err) {
    lastError = err && err.message ? err.message : String(err);
    log(`Ошибка ${method}: ${lastError}`);
    if (method === 'invoke') fail(id, lastError);
    else reply(id, { ok: false, content: lastError });
  }
}

const rl = readline.createInterface({ input: process.stdin });
rl.on('line', (line) => {
  const text = String(line || '').trim();
  if (!text) return;
  let message;
  try {
    message = JSON.parse(text);
  } catch (err) {
    log(`Не JSON в stdin: ${err.message}`);
    return;
  }
  // Do not await: mc_stop must be able to interrupt a long collect/attack.
  handle(message).catch((err) => log(`handle: ${err.message || err}`));
});

process.on('uncaughtException', (err) => {
  log(`uncaughtException: ${err.stack || err.message || err}`);
});
process.on('unhandledRejection', (err) => {
  log(`unhandledRejection: ${err && err.message ? err.message : err}`);
});

// Тесты продолжают логику воркера без второго клиента в игровом мире.
if (require.main !== module) {
  module.exports = {
    autonomy,
    combat,
    combatTick,
    config,
    goals,
    life,
    safety,
    survival,
    attachRawChatBridge,
    clearAuth,
    clearBotGoal,
    cleanMotd,
    componentText,
    dispatchPlayerChat,
    doorIsOpen,
    equipBestWeapon,
    findDoor,
    getGoalOwner: () => goalOwner,
    getHome: () => home,
    grantAuth,
    handleChatCommand,
    invoke,
    isAuthenticated,
    isHostileEntity,
    isMobEntity,
    isFallingBlock,
    isUnderfootCell,
    facingDirection,
    staircaseCells,
    tunnelCells,
    mineShaft,
    climbToSurface,
    columnSurfaceY,
    isUnderground,
    isTrappedInPit,
    findFlatSite,
    groundTopAt,
    standableAt,
    leaveBlockSpace,
    selfRescue,
    haltAll,
    taskBusy,
    buildSchematic,
    doorCellForPlan,
    placePlanDoor,
    schematicNames,
    findSchematic,
    giveMissingViaCommands,
    probeCommandAccess,
    looksLikeCommandDenied,
    looksLikeCommandSuccess,
    commandAccessLabel,
    resetCommandAccess,
    giveableItemName,
    gatherBlocksFor,
    smeltSourcesFor,
    ensureMaterial,
    obtainMissingBuildMaterials,
    prepareSiteArea,
    siteColumnsFromCells,
    waterColumns,
    fillWaterCells,
    placeCellAt,
    blockInReach,
    entityAttackable,
    clearBuildObstacle,
    isInfiniteWaterSource,
    findInfiniteWaterSource,
    ensureWaterBasin,
    loadWaterBasin,
    rememberWaterBasin,
    forgetWaterBasin,
    smeltItem,
    housesSummary,
    equipmentSummary,
    normalizeResourceItems,
    parseStackCount,
    requestedAmount,
    requiredPickaxeTier,
    pickaxeTier,
    planBuild,
    prepareBuild,
    lifeTick,
    nameFromComponent,
    parsePrefixedChat,
    rememberHome,
    setBot: (instance) => {
      bot = instance;
    },
    setServer: (value) => {
      server = value;
    },
    setBotGoal,
    startAutonomy,
    startLife,
    stopLife,
    statusPayload,
    statusText,
    stopAutonomy,
    useDoor,
  };
}
