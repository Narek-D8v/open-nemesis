// Загрузчик торрентов без libtorrent.
//
// Запускается из nemus/core/tools/torrents.py:
//   node webtorrent_worker.mjs <путь к index.js webtorrent> <источник> <папка>
//
// Печатает по одной JSON-строке на событие, чтобы Python мог показывать
// точный прогресс (сколько байт из скольких, сколько пиров):
//   {"type":"meta","name":"...","total":123}
//   {"type":"progress","done":1,"total":123,"peers":2}
//   {"type":"done","name":"...","path":"..."}
//   {"type":"error","message":"..."}
// Ошибки и отсутствие сидов должны возвращаться сразу, а не через сутки.

import { pathToFileURL } from 'node:url';

const [libraryPath, source, outDir] = process.argv.slice(2);

function emit(payload) {
  process.stdout.write(`${JSON.stringify(payload)}\n`);
}

if (!libraryPath || !source || !outDir) {
  emit({ type: 'error', message: 'нужны аргументы: <lib> <source> <outDir>' });
  process.exit(2);
}

let WebTorrent;
try {
  ({ default: WebTorrent } = await import(pathToFileURL(libraryPath).href));
} catch (error) {
  emit({ type: 'error', message: `webtorrent не загрузился: ${error.message}` });
  process.exit(3);
}

const client = new WebTorrent();
let finished = false;
let ticker = null;

function shutdown(code) {
  if (finished) return;
  finished = true;
  if (ticker) clearInterval(ticker);
  try {
    client.destroy(() => process.exit(code));
  } catch {
    process.exit(code);
  }
}

client.on('error', (error) => {
  emit({ type: 'error', message: String(error?.message || error) });
  shutdown(1);
});

let torrent;
try {
  torrent = client.add(source, { path: outDir });
} catch (error) {
  emit({ type: 'error', message: String(error?.message || error) });
  shutdown(1);
}

torrent.on('metadata', () => {
  emit({ type: 'meta', name: torrent.name, total: torrent.length || 0 });
});

torrent.on('warning', (error) => {
  emit({ type: 'warning', message: String(error?.message || error) });
});

torrent.on('error', (error) => {
  emit({ type: 'error', message: String(error?.message || error) });
  shutdown(1);
});

torrent.on('done', () => {
  emit({
    type: 'done',
    name: torrent.name,
    total: torrent.length || 0,
    path: torrent.path,
  });
  shutdown(0);
});

let lastDone = -1;
ticker = setInterval(() => {
  const done = Math.round(torrent.downloaded || 0);
  const total = Math.round(torrent.length || 0);
  if (done === lastDone) return;
  lastDone = done;
  emit({ type: 'progress', done, total, peers: torrent.numPeers || 0 });
}, 1000);
