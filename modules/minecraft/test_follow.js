'use strict';

/**
 * Регрессия «говорит, что идёт, но стоит и не смотрит».
 * Проверяет реальную логику worker.js: цель, поставленная инструментом
 * mc_follow_player, должна пережить тик lifeTick, а бот должен смотреть
 * на игрока, когда pathfinder не ведёт его по пути.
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

const playerPosition = new Vec3(10, 64, 0);
const playerEntity = { position: playerPosition, username: 'Assembly_1' };
const looks = [];
const goalUpdates = [];

const fakeBot = {
  username: 'Nemusya',
  entity: { position: new Vec3(0, 64, 0), yaw: 0 },
  health: 20,
  food: 20,
  players: { Assembly_1: { entity: playerEntity } },
  nearestEntity: () => null,
  lookAt: async (point) => {
    looks.push(point);
  },
  look: async () => {},
  pathfinder: {
    goal: null,
    setGoal(goal, dynamic) {
      this.goal = goal;
      goalUpdates.push({ goal, dynamic });
    },
    isMoving: () => false,
  },
};

async function main() {
  worker.setBot(fakeBot);
  worker.config.follow_distance = 3;
  worker.config.life = true;
  worker.config.idle_roam_seconds = 9999;
  worker.survival.busy = false;
  worker.life.ticking = false;
  worker.life.target = null;
  worker.life.follow = null;
  worker.life.followGoalFor = null;
  worker.life.threat = null;
  worker.stopAutonomy();
  worker.clearBotGoal(null, true);

  // По умолчанию бот НЕ ходит хвостом за хозяином: это и был баг «постоянно
  // следует». Тик жизни не должен ставить цель следования сам по себе.
  worker.config.follow_owner = false;
  await worker.lifeTick();
  assert.notStrictEqual(
    worker.getGoalOwner(),
    'life',
    'бот начал следовать без команды и без follow_owner'
  );
  assert.strictEqual(worker.life.follow, null, 'самостоятельное следование не выключено');

  // Явная настройка возвращает автоследование для тех, кому оно нужно.
  worker.config.follow_owner = true;
  await worker.lifeTick();
  assert.strictEqual(worker.getGoalOwner(), 'life');
  assert.ok(fakeBot.pathfinder.goal instanceof worker.goals.GoalFollow);
  assert.ok(worker.life.follow && !worker.life.follow.commanded);

  // Дальше команду дал агент: mc_follow_player ставит свою цель.
  const token = worker.startAutonomy('follow:Assembly_1', 60);
  worker.life.follow = {
    name: 'Assembly_1',
    distance: 2,
    commanded: true,
    token,
  };
  worker.life.followGoalFor = 'Assembly_1';
  const commandedGoal = new worker.goals.GoalFollow(playerEntity, 2);
  worker.setBotGoal(commandedGoal, 'follow', true);
  assert.strictEqual(worker.getGoalOwner(), 'follow');
  looks.length = 0;
  worker.life.lastLook = 0; // прошло больше секунды с прошлого взгляда

  // Этот тик раньше стирал goal инструмента — из-за чего бот стоял.
  await worker.lifeTick();
  assert.strictEqual(
    fakeBot.pathfinder.goal,
    commandedGoal,
    'тик жизни стёр цель mc_follow_player'
  );
  assert.strictEqual(worker.getGoalOwner(), 'follow');
  assert.ok(looks.length > 0, 'бот не посмотрел на игрока во время следования');
  assert.strictEqual(looks[0].x, playerPosition.x);

  // Цель не должна пересоздаваться каждый тик: setGoal сбрасывает путь.
  const updatesBefore = goalUpdates.length;
  await worker.lifeTick();
  assert.strictEqual(
    goalUpdates.length,
    updatesBefore,
    'goal переставляется каждый тик — путь не успевает пройти'
  );

  worker.stopAutonomy('manual');
  assert.strictEqual(fakeBot.pathfinder.goal, null);
  assert.strictEqual(worker.life.follow, null);
  console.log('FOLLOW_OK');
  process.exit(0);
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
