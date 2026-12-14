'use strict';

/**
 * Регрессии: !home в игровом чате запоминает позицию игрока как дом,
 * а mc_door реально находит и открывает/закрывает дверь.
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
}

const playerPosition = new Vec3(7, 64, 3);
const doorPosition = new Vec3(1, 64, 1);
const doorProps = { open: false, half: 'lower' };
const doorBlock = {
  name: 'oak_door',
  position: doorPosition,
  getProperties: () => ({ ...doorProps }),
};
const replies = [];
const fakeBot = {
  username: 'Nemusya',
  entity: { position: new Vec3(0, 64, 0) },
  players: {
    Assembly_1: { entity: { position: playerPosition, username: 'Assembly_1' } },
    Stranger: { entity: { position: new Vec3(9, 64, 9), username: 'Stranger' } },
  },
  chat: (text) => {
    replies.push(text);
  },
  lookAt: async () => {},
  findBlocks: () => [doorPosition],
  blockAt: () => doorBlock,
  activateBlock: async () => {
    doorProps.open = !doorProps.open;
  },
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
  worker.setServer({ host: '127.0.0.1', port: 25565 });
  worker.config.command_players = ['Assembly_1'];
  worker.stopAutonomy();
  worker.clearBotGoal(null, true);

  // Посторонний не может переназначить дом.
  assert.strictEqual(worker.handleChatCommand(fakeBot, 'Stranger', '!home'), true);
  assert.strictEqual(worker.getHome(), null, 'чужой игрок изменил дом');
  assert.ok(replies.some((text) => text.includes('только хозяин')));

  // Команда хозяина: дом — там, где он стоит.
  assert.strictEqual(
    worker.handleChatCommand(fakeBot, 'Assembly_1', '!home'),
    true
  );
  assert.deepStrictEqual(worker.getHome().position, {
    x: 7,
    y: 64,
    z: 3,
  });
  assert.ok(worker.getHome().source.includes('chat:!home:Assembly_1'));
  assert.ok(replies.some((text) => text.includes('Запомнила здесь дом')));

  // Обычная реплика не перехватывается.
  assert.strictEqual(
    worker.handleChatCommand(fakeBot, 'Assembly_1', 'привет'),
    false
  );

  const opened = await worker.invoke('mc_door', { action: 'open', radius: 8 });
  assert.strictEqual(opened.ok, true, opened.content);
  assert.strictEqual(doorProps.open, true, 'дверь не открылась');

  const again = await worker.invoke('mc_door', { action: 'open', radius: 8 });
  assert.strictEqual(again.ok, true, again.content);
  assert.ok(again.content.includes('уже открыта'));

  const closed = await worker.invoke('mc_door', { action: 'close', radius: 8 });
  assert.strictEqual(closed.ok, true, closed.content);
  assert.strictEqual(doorProps.open, false, 'дверь не закрылась');

  console.log('DOOR_OK');
  process.exit(0);
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
