'use strict';

/**
 * Регрессии безопасности и поведения:
 * - без !auth команды хозяина не выполняются;
 * - mc_stop действительно выключает жизнь, mc_resume включает;
 * - mc_attack_nearest без mob не бьёт мирных животных;
 * - follow запоминает канонический ник, а не ввод с другим регистром.
 */

const assert = require('assert');
const worker = require('./worker');

class Vec3 {
  constructor(x, y, z) {
    this.x = x;
    this.y = y;
    this.z = z;
  }

  distanceTo(other) {
    return Math.hypot(this.x - other.x, this.y - other.y, this.z - other.z);
  }

  offset(dx, dy, dz) {
    return new Vec3(this.x + dx, this.y + dy, this.z + dz);
  }

  floored() {
    return new Vec3(Math.floor(this.x), Math.floor(this.y), Math.floor(this.z));
  }
}

const position = new Vec3(0, 64, 0);
const messages = [];
const attacks = [];

const ownerEntity = {
  username: 'Assembly_1',
  type: 'player',
  position: new Vec3(4, 64, 0),
};
const cow = {
  name: 'cow',
  type: 'animal',
  position: new Vec3(1, 64, 0),
};

const fakeBot = {
  username: 'Nemusya',
  entity: { position, yaw: 0 },
  health: 20,
  food: 20,
  time: { timeOfDay: 1000 },
  isRaining: false,
  players: {
    Assembly_1: { username: 'Assembly_1', entity: ownerEntity },
  },
  entities: { cow },
  inventory: { items: () => [] },
  nearestEntity: (predicate) => (predicate(cow) ? cow : null),
  lookAt: async () => {},
  attack: (entity) => attacks.push(entity.name),
  chat: (text) => messages.push(String(text)),
  blockAt: () => ({ name: 'stone' }),
  findBlocks: () => [],
  pathfinder: {
    goal: null,
    setGoal(goal) {
      this.goal = goal;
    },
    isMoving: () => false,
  },
};

async function main() {
  worker.setBot(fakeBot);
  worker.setServer({ host: '127.0.0.1', port: 25565, username: 'Nemusya' });
  worker.config.command_players = ['Assembly_1'];
  worker.config.command_secret = 'test-owner-code';

  // Ник хозяина без кода не даёт даже !home.
  assert.strictEqual(
    worker.handleChatCommand(fakeBot, 'Assembly_1', '!home'),
    true
  );
  assert.strictEqual(worker.getHome(), null, '!home сработал без !auth');

  worker.handleChatCommand(fakeBot, 'Assembly_1', '!auth wrong');
  assert.ok(
    messages.some((text) => text.includes('Неверный код')),
    'неверный код не отклонён'
  );
  worker.handleChatCommand(fakeBot, 'Assembly_1', '!auth test-owner-code');
  worker.handleChatCommand(fakeBot, 'Assembly_1', '!home');
  assert.ok(worker.getHome(), '!home не сработал после !auth');
  assert.strictEqual(worker.getHome().position.x, 4);

  // «Стой» из игрового чата — мгновенная остановка без LLM.
  worker.startLife();
  worker.startAutonomy('collect:stone', 60);
  assert.strictEqual(
    worker.handleChatCommand(fakeBot, 'Assembly_1', 'Стой'),
    true,
    '«Стой» не перехвачен'
  );
  assert.strictEqual(
    worker.autonomy.label,
    '',
    '«Стой» не остановил текущую задачу'
  );
  assert.strictEqual(worker.life.paused, true, '«Стой» не выключил жизнь');
  assert.ok(
    messages.some((text) => text === 'Стою.'),
    'на «Стой» не ответила в чат'
  );
  // Чужой игрок не должен останавливать бота.
  assert.strictEqual(
    worker.handleChatCommand(fakeBot, 'Stranger', 'стой'),
    false,
    'чужой игрок остановил бота'
  );

  // Команды схем: !help перечисляет управление, !namebuild — загруженные схемы.
  worker.config.schematic_files = [
    require('path').join(__dirname, 'testdata', 'villa.json'),
  ];
  assert.strictEqual(worker.handleChatCommand(fakeBot, 'Assembly_1', '!help'), true);
  assert.ok(
    messages.some((text) => text.includes('!namebuild')),
    '!help не показал команды схем'
  );
  assert.strictEqual(
    worker.handleChatCommand(fakeBot, 'Assembly_1', '!namebuild'),
    true
  );
  assert.ok(
    messages.some((text) => text.includes('villa')),
    '!namebuild не показал загруженные схемы'
  );

  // mc_stop должен погасить и жизнь, и бой, а не только pathfinder.
  const stopped = await worker.invoke('mc_stop', {});
  assert.strictEqual(stopped.ok, true, stopped.content);
  assert.strictEqual(worker.life.paused, true, 'mc_stop не поставил жизнь на паузу');
  const resumed = await worker.invoke('mc_resume', {});
  assert.strictEqual(resumed.ok, true, resumed.content);
  assert.strictEqual(worker.life.paused, false, 'mc_resume не включил жизнь');

  // Пустой mob — только враждебные. Корова не должна попасть под удар.
  const hunting = await worker.invoke('mc_attack_nearest', {
    seconds: 1,
    radius: 6,
  });
  assert.strictEqual(hunting.ok, false, 'мирное животное было атаковано');
  assert.deepStrictEqual(attacks, [], 'mc_attack_nearest ударил корову');

  // Регистр ввода не должен ломать следование за каноническим ником.
  const follow = await worker.invoke('mc_follow_player', {
    player: 'assembly_1',
    seconds: 5,
  });
  assert.strictEqual(follow.ok, true, follow.content);
  assert.strictEqual(worker.life.follow.name, 'Assembly_1');
  worker.stopAutonomy();

  console.log('BEHAVIOR_OK');
  process.exit(0);
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
