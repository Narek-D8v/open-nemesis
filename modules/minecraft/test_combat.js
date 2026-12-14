'use strict';

/**
 * Регрессии: бот реально надевает вещи, быстро дерется/убегает и видит мир
 * (мобы с количеством, блоки, кровати, дом/точку возрождения).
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

const zombie = {
  name: 'zombie',
  // 26.3 отдаёт type 'hostile'; раньше бой искал ровно 'mob' и не видел его.
  type: 'hostile',
  height: 1.8,
  position: new Vec3(2, 64, 0),
};
const equipped = [];
const attacks = [];
const items = [
  { name: 'iron_helmet', count: 1 },
  { name: 'iron_chestplate', count: 1 },
  { name: 'iron_leggings', count: 1 },
  { name: 'iron_boots', count: 1 },
  { name: 'iron_sword', count: 1 },
];
const fakeBot = {
  username: 'Nemusya',
  entity: { position: new Vec3(0, 64, 0), yaw: 0 },
  health: 12,
  food: 20,
  heldItem: null,
  time: { timeOfDay: 1000 },
  isRaining: false,
  spawnPoint: new Vec3(1, 64, 2),
  players: {},
  entities: { zombie },
  inventory: {
    slots: [],
    items: () => items.map((item) => ({ ...item })),
  },
  equip: async (item, slot) => {
    equipped.push([item.name, slot]);
    const slotIndex = { head: 5, chest: 6, legs: 7, feet: 8, offhand: 45 }[slot];
    if (slot === 'hand') fakeBot.heldItem = { ...item };
    else if (slotIndex !== undefined) {
      // Реальный бот после equip держит предмет в слоте инвентаря; проверка
      // экипировки читает именно слоты, поэтому фейк тоже их заполняет.
      fakeBot.inventory.slots[slotIndex] = { ...item };
    }
  },
  nearestEntity: (predicate) => (predicate(zombie) ? zombie : null),
  lookAt: async () => {},
  attack: (entity) => attacks.push(entity.name),
  blockAt: () => ({ name: 'stone' }),
  findBlocks: () => [new Vec3(1, 64, 2)],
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
  worker.stopAutonomy();
  worker.clearBotGoal(null, true);
  worker.combat.lastAttack = 0;
  worker.combat.lastEquip = 0;
  worker.combat.retreatTo = null;
  worker.combat.lastRetreat = 0;

  const result = await worker.invoke('mc_equip', { armor: true, weapon: true });
  assert.strictEqual(result.ok, true, result.content);
  for (const slot of ['head', 'chest', 'legs', 'feet', 'hand']) {
    assert.ok(equipped.some(([, dest]) => dest === slot), `не надела ${slot}`);
  }
  assert.ok(equipped.some(([name]) => name === 'iron_sword'));
  assert.strictEqual(fakeBot.heldItem.name, 'iron_sword');

  // Фраза из игры целиком: «одень броню и возьми меч» — не только меч.
  const natural = await worker.invoke('mc_equip', {
    item: 'одень броню и возьми меч',
  });
  assert.strictEqual(natural.ok, true, natural.content);
  assert.ok(
    natural.data.equipped.length >= 5,
    'естественная фраза не надела броню и меч вместе'
  );

  // Бой не должен ждать 700-мс тик «жизни»: зомби рядом — сразу атака.
  await worker.combatTick();
  assert.strictEqual(attacks.length, 1, 'бот не атаковал зомби');
  await worker.combatTick();
  assert.strictEqual(attacks.length, 1, 'атаки идут без кулдауна');

  // Маленькое здоровье — реальное бегство, а не «продолжаем стоять».
  // Приказ «следуй» при этом не теряется: после боя она снова пойдёт за хозяином.
  worker.startAutonomy('follow:Assembly_1', 60);
  worker.life.follow = {
    name: 'Assembly_1',
    distance: 3,
    commanded: true,
    token: 0,
  };
  fakeBot.health = 4;
  worker.combat.retreatTo = null;
  worker.combat.lastRetreat = 0;
  await worker.combatTick();
  assert.strictEqual(worker.getGoalOwner(), 'combat', 'не ушла от зомби');
  assert.ok(fakeBot.pathfinder.goal instanceof worker.goals.GoalNear);
  assert.ok(
    worker.life.follow && worker.life.follow.commanded,
    'убегая, забыла приказ хозяина'
  );

  // А обычная задача (сбор/стройка) при опасности уступает дорогу.
  worker.life.follow = null;
  worker.startAutonomy('collect:sand', 60);
  worker.combat.retreatTo = null;
  worker.combat.lastRetreat = 0;
  await worker.combatTick();
  assert.strictEqual(
    worker.autonomy.label,
    '',
    'задача не уступила опасности'
  );

  worker.rememberHome({ x: 1, y: 64, z: 2 }, 'respawn');
  assert.strictEqual(worker.getHome().position.x, 1);

  // Без оружия против одного зомби она должна драться, а не убегать:
  // бьёт и шагает назад, чтобы не собирать удары вплотную.
  const unarmedZombie = { ...zombie, position: new Vec3(2, 64, 0) };
  const unarmedAttacks = [];
  const unarmedBot = {
    username: 'Nemusya',
    entity: { position: new Vec3(0, 64, 0), yaw: 0 },
    health: 20,
    food: 20,
    heldItem: null,
    time: { timeOfDay: 1000 },
    isRaining: false,
    players: {},
    entities: { zombie: unarmedZombie },
    inventory: { slots: [], items: () => [] },
    equip: async () => {},
    nearestEntity: (predicate) => (predicate(unarmedZombie) ? unarmedZombie : null),
    lookAt: async () => {},
    attack: (entity) => unarmedAttacks.push(entity.name),
    blockAt: () => ({ name: 'stone' }),
    pathfinder: {
      goal: null,
      setGoal(goal) {
        this.goal = goal;
      },
      isMoving: () => false,
    },
  };
  worker.setBot(unarmedBot);
  worker.combat.lastAttack = 0;
  worker.combat.retreatTo = null;
  worker.combat.approachTarget = null;
  worker.combat.lastRetreat = 0;
  await worker.combatTick();
  assert.strictEqual(
    unarmedAttacks.length,
    1,
    'без оружия не бьёт даже одного зомби'
  );
  assert.strictEqual(worker.getGoalOwner(), 'combat', 'не отходит после удара');
  assert.ok(unarmedBot.pathfinder.goal instanceof worker.goals.GoalNear);
  worker.setBot(fakeBot);

  const status = worker.statusText(worker.statusPayload());
  for (const marker of [
    'дом/точка возрождения',
    'кровати рядом',
    'блоки вокруг',
    'мобы в пределах 24 блок.',
    'zombie ×1',
    'инвентарь',
    'надето:',
  ]) {
    assert.ok(status.includes(marker), `в mc_status нет: ${marker}`);
  }
  console.log('COMBAT_OK');
  process.exit(0);
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
