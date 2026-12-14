'use strict';

/**
 * Регрессии добычи, крафта и стройки:
 *  - «3 стака» — это 192 предмета, а не 3;
 *  - в 26.3 враждебные мобы имеют type 'hostile', а не 'mob';
 *  - для камня/руд выбирается кирка нужного уровня;
 *  - оборудование читается из слотов, а не выдумывается;
 *  - дом получает пол, дверной проём и фундамент на неровном рельефе;
 *  - mc_collect реально добивает количество до запрошенного стака.
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
process.env.NEMUS_WATER_BASIN_FILE = path.join(
  os.tmpdir(),
  'nemus-water-basin-test.json'
);
const worker = require('./worker');
const { buildBlueprint } = require('./blueprint');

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

  minus(other) {
    return new Vec3(this.x - other.x, this.y - other.y, this.z - other.z);
  }
}

function testAmounts() {
  assert.strictEqual(worker.parseStackCount('3 stacks'), 192);
  assert.strictEqual(worker.parseStackCount('3 стака'), 192);
  assert.strictEqual(worker.parseStackCount('192'), 192);
  assert.strictEqual(worker.parseStackCount({ stacks: 3, count: 0 }), 192);
  assert.strictEqual(worker.parseStackCount({ stacks: 1, count: 5 }), 69);
  assert.strictEqual(worker.requestedAmount({ stacks: 2, count: 0 }), 128);

  assert.deepStrictEqual(worker.normalizeResourceItems('oak_log 3 stacks'), {
    oak_log: 192,
  });
  assert.deepStrictEqual(worker.normalizeResourceItems(['stone 2 stacks']), {
    stone: 128,
  });
  assert.deepStrictEqual(worker.normalizeResourceItems({ cobblestone: '2 stacks' }), {
    cobblestone: 128,
  });
}

function testHostileDetection() {
  const mob = (name, type) => ({ name, type, position: new Vec3(0, 0, 0) });
  // 26.3: зомби — hostile; корова — animal; игрок не моб.
  assert.strictEqual(worker.isHostileEntity(mob('zombie', 'hostile')), true);
  assert.strictEqual(worker.isHostileEntity(mob('skeleton', 'hostile')), true);
  assert.strictEqual(worker.isHostileEntity(mob('cow', 'animal')), false);
  assert.strictEqual(worker.isHostileEntity(mob('player', 'player')), false);
  assert.strictEqual(worker.isMobEntity(mob('zombie', 'hostile')), true);
  assert.strictEqual(worker.isMobEntity(mob('cow', 'animal')), true);
  assert.strictEqual(worker.isMobEntity(mob('player', 'player')), false);

  // Старый mineflayer отдаёт 'mob' — совместимость должна сохраниться.
  assert.strictEqual(worker.isHostileEntity(mob('zombie', 'mob')), true);
}

function testToolTiers() {
  assert.strictEqual(worker.requiredPickaxeTier('stone'), 0);
  assert.strictEqual(worker.requiredPickaxeTier('cobblestone'), 0);
  assert.strictEqual(worker.requiredPickaxeTier('iron_ore'), 1);
  assert.strictEqual(worker.requiredPickaxeTier('diamond_ore'), 2);
  assert.strictEqual(worker.requiredPickaxeTier('obsidian'), 3);
  assert.strictEqual(worker.requiredPickaxeTier('dirt'), -1);
  assert.strictEqual(worker.pickaxeTier('wooden_pickaxe'), 0);
  assert.strictEqual(worker.pickaxeTier('stone_pickaxe'), 1);
  assert.strictEqual(worker.pickaxeTier('iron_pickaxe'), 2);
}

function testEquipmentSummary() {
  const slots = [];
  slots[5] = { name: 'iron_helmet', count: 1 };
  slots[8] = { name: 'iron_boots', count: 1 };
  const instance = {
    heldItem: { name: 'diamond_sword', count: 1 },
    inventory: { slots },
  };
  const equipment = worker.equipmentSummary(instance);
  assert.strictEqual(equipment.head.name, 'iron_helmet');
  assert.strictEqual(equipment.feet.name, 'iron_boots');
  assert.strictEqual(equipment.chest, null);
  assert.strictEqual(equipment.legs, null);
  assert.strictEqual(equipment.hand.name, 'diamond_sword');
}

function testBlueprint() {
  const plan = buildBlueprint({
    shape: 'house',
    width: 5,
    depth: 5,
    height: 3,
    material: 'oak_planks',
    roofMaterial: 'oak_planks',
    origin: { x: 0, y: 64, z: 0 },
    yaw: 0,
  });
  // Пол — под всей площадью на уровне origin.
  assert.strictEqual(
    plan.cells.filter((cell) => cell.kind === 'floor' && cell.y === 64).length,
    25,
    'у дома нет пола'
  );
  // Крыша — над последним слоем стен (пол + height слоёв стен).
  assert.ok(
    plan.cells.some((cell) => cell.kind === 'roof' && cell.y === 68),
    'нет крыши'
  );
  // Дверной проём: yaw=0, local x=2,z=0 → world x=-2,z=0. Проём шириной в
  // два блока (y=65,66) пуст, а над ним остаётся перемычка (y=67).
  const doorColumn = plan.cells.filter(
    (cell) =>
      cell.kind === 'wall' &&
      cell.x === -2 &&
      cell.z === 0 &&
      (cell.y === 65 || cell.y === 66)
  );
  assert.deepStrictEqual(doorColumn, [], 'дверной проём заложен стенами');
  assert.ok(
    plan.cells.some(
      (cell) => cell.kind === 'wall' && cell.x === -2 && cell.z === 0 && cell.y === 67
    ),
    'над дверью нет перемычки'
  );
}

function makeWorldBot() {
  // Ровная земля справа (x>=0, до y=63) и низина слева (x<0, до y=60).
  const solidAt = (pos) => (pos.x < 0 ? pos.y <= 60 : pos.y <= 63);
  const blockAt = (pos) =>
    solidAt(pos)
      ? { name: 'grass_block', boundingBox: 'block' }
      : { name: 'air', boundingBox: 'empty' };
  return {
    entity: { position: new Vec3(0, 64, 0), yaw: 0 },
    registry: {
      blocksByName: {
        oak_planks: { id: 1 },
        oak_log: { id: 2 },
        stone: { id: 3 },
      },
    },
    blockAt,
    inventory: { slots: [], items: () => [] },
    players: {},
    entities: {},
  };
}

function testTerrainFoundation() {
  const fakeBot = makeWorldBot();
  worker.setBot(fakeBot);
  const plan = worker.planBuild({
    shape: 'house',
    width: 5,
    depth: 5,
    height: 3,
    material: 'oak_planks',
    foundation_depth: 4,
    flat_site: false,
  });
  assert.ok(plan.foundation.cells > 0, 'на склоне не заложен фундамент');
  assert.ok(plan.foundation.min_ground < plan.foundation.max_ground);
  const foundation = plan.cells.filter((cell) => cell.kind === 'foundation');
  assert.strictEqual(foundation.length, plan.foundation.cells);
  for (const cell of foundation) {
    assert.ok(cell.y < plan.foundation.base_y, 'фундамент выше пола');
  }
}

async function testCollectStacks() {
  // 250 брёвен рядом: просим 3 стака (192) и должны получить именно 192.
  let pool = [];
  for (let i = 0; i < 250; i += 1) {
    pool.push(new Vec3(i % 20, 64, Math.floor(i / 20)));
  }
  const fakeBot = makeWorldBot();
  fakeBot.findBlocks = ({ count }) => pool.slice(0, count);
  fakeBot.blockAt = (pos) => {
    const index = pool.findIndex(
      (p) => p.x === pos.x && p.y === pos.y && p.z === pos.z
    );
    return index >= 0
      ? { name: 'oak_log', position: pool[index], boundingBox: 'block' }
      : { name: 'air', boundingBox: 'empty' };
  };
  fakeBot.collectBlock = {
    collect: async (target) => {
      const index = pool.findIndex(
        (p) =>
          p.x === target.position.x &&
          p.y === target.position.y &&
          p.z === target.position.z
      );
      if (index < 0) throw new Error('блок уже собран');
      pool.splice(index, 1);
    },
  };
  worker.setBot(fakeBot);
  worker.stopAutonomy();

  const result = await worker.invoke('mc_collect', {
    block: 'oak_log',
    stacks: 3,
  });
  assert.strictEqual(result.ok, true, result.content);
  assert.strictEqual(result.data.requested, 192);
  assert.strictEqual(result.data.collected, 192, result.content);
}

function testMineShaft() {
  // Спуск «по принципу шахты»: шаг вперёд и шаг вниз, а не яма под собой.
  const base = { x: 10, y: 63, z: 5 };
  const east = { dx: 1, dz: 0 };
  const steps = worker.staircaseCells(base, east, 3);
  assert.strictEqual(steps.length, 9, 'на ступеньку нужны пол, ноги и голова');
  assert.deepStrictEqual(steps[0], { x: 11, y: 63, z: 5, kind: 'step' });
  assert.deepStrictEqual(steps[2], { x: 11, y: 65, z: 5, kind: 'step' });
  assert.deepStrictEqual(steps[6], { x: 13, y: 61, z: 5, kind: 'step' });
  assert.ok(
    !steps.some((cell) => cell.x === base.x && cell.z === base.z),
    'шахта копает прямо под собой'
  );

  const bottom = { x: 13, y: 61, z: 5 };
  const tunnel = worker.tunnelCells(bottom, east, 2);
  assert.deepStrictEqual(tunnel[0], { x: 14, y: 61, z: 5, kind: 'tunnel' });
  assert.deepStrictEqual(tunnel[3], { x: 15, y: 62, z: 5, kind: 'tunnel' });

  // Направление по взгляду: yaw 0 — юг, π/2 — запад.
  assert.strictEqual(worker.facingDirection(0), 'south');
  assert.strictEqual(worker.facingDirection(Math.PI / 2), 'west');

  // Сбор блоков не должен брать блок прямо под ногами.
  worker.setBot(makeWorldBot());
  assert.strictEqual(worker.isUnderfootCell({ x: 0, y: 63, z: 0 }), true);
  assert.strictEqual(worker.isUnderfootCell({ x: 0, y: 64, z: 0 }), false);
  assert.strictEqual(worker.isUnderfootCell({ x: 5, y: 63, z: 5 }), false);
}

async function testClimbToSurface() {
  // Застряла в шахте: сама выкапывает лестницу вверх и выходит на поверхность.
  const key = (x, y, z) => `${x},${y},${z}`;
  const makeBlock = (name, position) => ({
    name,
    position,
    boundingBox: name === 'air' ? 'empty' : 'block',
  });
  const surfaceTop = 46;
  const world = new Map();
  for (let x = -2; x <= 2; x += 1) {
    for (let z = -2; z <= 16; z += 1) {
      for (let y = 30; y <= surfaceTop; y += 1) {
        world.set(key(x, y, z), makeBlock('stone', new Vec3(x, y, z)));
      }
    }
  }
  // Полость, где бот застряла: два блока над полом.
  world.set(key(0, 40, 0), makeBlock('air', new Vec3(0, 40, 0)));
  world.set(key(0, 41, 0), makeBlock('air', new Vec3(0, 41, 0)));

  const fakeBot = {
    entity: { position: new Vec3(0, 40, 0), yaw: 0 },
    heldItem: null,
    inventory: {
      slots: [],
      items: () => [{ name: 'iron_pickaxe', count: 1 }],
    },
    players: {},
    entities: {},
    nearestEntity: () => null,
    blockAt: (pos) =>
      world.get(key(pos.x, pos.y, pos.z)) || makeBlock('air', pos),
    lookAt: async (target) => {
      fakeBot.lookTarget = target;
    },
    equip: async (item) => {
      fakeBot.heldItem = item;
      return true;
    },
    dig: async (target) => {
      const pos = target.position;
      world.delete(key(pos.x, pos.y, pos.z));
    },
    stopDigging: () => {},
    setControlState: (state, on) => {
      if (state === 'forward') fakeBot.forward = on;
      if (state !== 'jump' || !on || !fakeBot.forward || !fakeBot.lookTarget) {
        return;
      }
      // Прыжок вперёд на один блок вверх: занимаемые клетки освобождаются.
      const target = fakeBot.lookTarget;
      const feet = new Vec3(
        Math.floor(target.x),
        Math.floor(target.y - 0.6),
        Math.floor(target.z)
      );
      for (const dy of [0, 1]) {
        world.set(
          key(feet.x, feet.y + dy, feet.z),
          makeBlock('air', new Vec3(feet.x, feet.y + dy, feet.z))
        );
      }
      fakeBot.entity.position = new Vec3(feet.x + 0.5, feet.y, feet.z + 0.5);
    },
  };
  worker.setBot(fakeBot);
  worker.stopAutonomy();

  assert.strictEqual(worker.columnSurfaceY(new Vec3(0, 40, 0)), surfaceTop + 1);
  assert.strictEqual(worker.isUnderground(), true);

  const result = await worker.climbToSurface({ steps: 12 });
  worker.stopAutonomy();
  assert.strictEqual(result.ok, true, result.content);
  assert.strictEqual(result.data.reached, true, result.content);
  assert.ok(fakeBot.entity.position.y >= surfaceTop, result.content);

  // На поверхности подъём сразу завершается, а не копает дальше.
  const already = await worker.climbToSurface({ steps: 4 });
  worker.stopAutonomy();
  assert.strictEqual(already.ok, true, already.content);
  assert.strictEqual(already.data.climbed, 0, already.content);
}

function testFlatSiteChoice() {
  // Слева низина, справа ровно: дом ставим на ровной стороне, а не на склоне.
  worker.setBot(makeWorldBot());
  const flat = worker.findFlatSite(5, 5, {
    from: new Vec3(0, 64, 0),
    radius: 12,
  });
  assert.ok(flat, 'ровное место не найдено');
  assert.strictEqual(flat.spread, 0, JSON.stringify(flat));
  assert.ok(flat.x >= 0, `выбрала склон: ${JSON.stringify(flat)}`);

  const plan = worker.planBuild({
    shape: 'house',
    width: 5,
    depth: 5,
    height: 3,
    material: 'oak_planks',
  });
  assert.ok(plan.site, 'план не запомнил ровное место');
  assert.strictEqual(plan.site.spread, 0, JSON.stringify(plan.site));
  assert.strictEqual(plan.foundation.cells, 0, 'на ровном месте вырыт фундамент');
}

function testPitRecovery() {
  const key = (x, y, z) => `${x},${y},${z}`;
  const block = (name, position) => ({
    name,
    position,
    boundingBox: name === 'air' ? 'empty' : 'block',
  });
  const world = new Map();
  world.set(key(0, 39, 0), block('stone', new Vec3(0, 39, 0)));
  for (const [dx, dz] of [[1, 0], [-1, 0], [0, 1], [0, -1]]) {
    for (const y of [40, 41]) {
      world.set(key(dx, y, dz), block('stone', new Vec3(dx, y, dz)));
    }
  }
  const fakeBot = {
    entity: { position: new Vec3(0, 40, 0), yaw: 0 },
    blockAt: (pos) =>
      world.get(key(pos.x, pos.y, pos.z)) || block('air', pos),
  };
  worker.setBot(fakeBot);
  assert.strictEqual(worker.isTrappedInPit(), true, 'яма не распознана');

  worker.setBot(makeWorldBot());
  assert.strictEqual(worker.isTrappedInPit(), false, 'ровное место принято за яму');
}

async function testPlaceVerification() {
  // Сервер принял команду, но блок не появился: раньше такой блок считался
  // поставленным и терялся в постройке.
  const fakeBot = makeWorldBot();
  fakeBot.entity.position = new Vec3(0.5, 64, 0.5);
  fakeBot.inventory = { slots: [], items: () => [{ name: 'dirt', count: 64 }] };
  fakeBot.equip = async (item) => {
    fakeBot.heldItem = item;
  };
  fakeBot.lookAt = async () => {};
  fakeBot.placeBlock = async () => {};
  fakeBot.blockAt = (pos) => ({
    name: pos.y === 63 ? 'grass_block' : 'air',
    position: pos,
    boundingBox: pos.y === 63 ? 'block' : 'empty',
  });
  worker.setBot(fakeBot);
  const placed = await worker.placeCellAt(new Vec3(3, 64, 3), 'dirt');
  assert.strictEqual(placed, false, 'потерянный блок засчитан как поставленный');
}

async function testDoorPlacement() {
  // Дверь должна попасть в проём по центру передней стены.
  const plan = {
    shape: 'house',
    width: 5,
    depth: 5,
    height: 3,
    origin: { x: 10, y: 64, z: 10 },
    yaw: 0,
    material: 'oak_planks',
  };
  assert.deepStrictEqual(worker.doorCellForPlan(plan), {
    x: 8,
    y: 65,
    z: 10,
  });

  let doorPlaced = false;
  const doorItem = { name: 'oak_door', count: 1 };
  const fakeBot = {
    entity: { position: new Vec3(8.5, 64, 10.5), yaw: 0 },
    heldItem: null,
    inventory: { slots: [], items: () => [doorItem] },
    blockAt: (pos) => {
      if (pos.x === 8 && pos.y === 65 && pos.z === 10) {
        return {
          name: doorPlaced ? 'oak_door' : 'air',
          boundingBox: doorPlaced ? 'block' : 'empty',
          position: pos,
        };
      }
      return {
        name: 'dirt',
        boundingBox: 'block',
        position: pos,
      };
    },
    equip: async (item) => {
      fakeBot.heldItem = item;
    },
    lookAt: async () => {},
    placeBlock: async () => {
      doorPlaced = true;
    },
  };
  worker.setBot(fakeBot);
  const result = await worker.placePlanDoor(plan, {});
  assert.strictEqual(result.placed, true, result.reason);
  assert.strictEqual(doorPlaced, true, 'дверь не поставлена');
  assert.strictEqual(result.name, 'oak_door');
}

async function testCollectSkipsExisting() {
  // Хозяин выдал ресурс через /give: второй раз копать не надо.
  const fakeBot = makeWorldBot();
  fakeBot.registry.blocksByName.dirt = { id: 9 };
  fakeBot.inventory = {
    slots: [],
    items: () => [{ name: 'dirt', count: 12 }],
  };
  let collects = 0;
  fakeBot.collectBlock = {
    collect: async () => {
      collects += 1;
    },
  };
  worker.setBot(fakeBot);
  const result = await worker.invoke('mc_collect', { block: 'dirt', count: 10 });
  assert.strictEqual(result.ok, true, result.content);
  assert.strictEqual(result.data.noop, true, 'не поняла, что ресурс уже есть');
  assert.strictEqual(collects, 0, 'копает, хотя ресурса уже хватает');
  assert.match(result.content, /Уже есть/);
}

function testFallingMaterials() {
  // Стены/крыша из песка и гравия осыпаются — инструмент должен отказать,
  // а не ставить 0 блоков и удивляться.
  for (const name of [
    'sand',
    'red_sand',
    'gravel',
    'minecraft:sand',
    'white_concrete_powder',
  ]) {
    assert.strictEqual(worker.isFallingBlock(name), true, name);
  }
  for (const name of ['sandstone', 'dirt', 'cobblestone', 'oak_planks']) {
    assert.strictEqual(worker.isFallingBlock(name), false, name);
  }
}

function testMaterialChains() {
  // Сырьё, которое добывается как есть.
  assert.deepStrictEqual(worker.gatherBlocksFor('oak_log'), ['oak_log']);
  assert.deepStrictEqual(worker.gatherBlocksFor('dark_oak_log'), [
    'dark_oak_log',
  ]);
  assert.deepStrictEqual(worker.gatherBlocksFor('crimson_stem'), [
    'crimson_stem',
  ]);
  assert.deepStrictEqual(worker.gatherBlocksFor('clay_ball'), ['clay']);
  assert.deepStrictEqual(worker.gatherBlocksFor('coal'), [
    'coal_ore',
    'deepslate_coal_ore',
  ]);
  // Доски и стекло не выкапываются: их надо крафтить/плавить.
  assert.deepStrictEqual(worker.gatherBlocksFor('oak_planks'), []);
  assert.deepStrictEqual(worker.gatherBlocksFor('glass'), []);

  assert.deepStrictEqual(worker.smeltSourcesFor('glass'), ['sand', 'red_sand']);
  assert.deepStrictEqual(worker.smeltSourcesFor('stone'), ['cobblestone']);
  assert.deepStrictEqual(worker.smeltSourcesFor('brick'), ['clay_ball']);
  assert.deepStrictEqual(worker.smeltSourcesFor('iron_ingot'), [
    'raw_iron',
    'iron_ore',
  ]);
  assert.deepStrictEqual(worker.smeltSourcesFor('oak_planks'), []);
}

async function testAutoProvisionGathers() {
  // Для схемы не хватает земли: воркер должен накопать её сам, а не просить
  // хозяина. Собираем на фейковом мире, без настоящего клиента.
  const pool = [
    new Vec3(1, 63, 0),
    new Vec3(2, 63, 0),
    new Vec3(3, 63, 0),
    new Vec3(4, 63, 0),
  ];
  const inventory = [];
  const fakeBot = makeWorldBot();
  fakeBot.registry.blocksByName.dirt = { id: 9 };
  fakeBot.inventory = { slots: [], items: () => inventory };
  fakeBot.findBlocks = ({ count }) => pool.slice(0, count);
  fakeBot.blockAt = (pos) =>
    pool.some((p) => p.x === pos.x && p.y === pos.y && p.z === pos.z)
      ? { name: 'dirt', position: pos, boundingBox: 'block' }
      : { name: 'air', boundingBox: 'empty' };
  fakeBot.collectBlock = {
    collect: async (target) => {
      const index = pool.findIndex(
        (p) =>
          p.x === target.position.x &&
          p.y === target.position.y &&
          p.z === target.position.z
      );
      if (index < 0) throw new Error('уже собрано');
      pool.splice(index, 1);
      const stack = inventory.find((item) => item.name === 'dirt');
      if (stack) stack.count += 1;
      else inventory.push({ name: 'dirt', count: 1 });
    },
  };
  worker.setBot(fakeBot);
  worker.stopAutonomy();
  const got = await worker.obtainMissingBuildMaterials({ dirt: 3 });
  worker.stopAutonomy();
  assert.strictEqual(got.dirt, 3, JSON.stringify(got));
  assert.ok(
    inventory.some((item) => item.name === 'dirt' && item.count >= 3),
    'земля не попала в инвентарь'
  );
}

function testCommandAccessText() {
  // Сервер отказывает по-разному; успешная выдача не должна считаться отказом.
  assert.strictEqual(
    worker.looksLikeCommandDenied('Unknown command. Try /help'),
    true
  );
  assert.strictEqual(
    worker.looksLikeCommandDenied('You do not have permission to use this command'),
    true
  );
  assert.strictEqual(worker.looksLikeCommandDenied('Неизвестная команда'), true);
  assert.strictEqual(worker.looksLikeCommandDenied('Недостаточно прав'), true);
  assert.strictEqual(
    worker.looksLikeCommandDenied('Gave 1 [Dirt] to Nemusya'),
    false
  );
  assert.strictEqual(worker.giveableItemName('oak_planks'), true);
  assert.strictEqual(worker.giveableItemName('water'), false);
  assert.strictEqual(worker.giveableItemName('potted_fern'), false);
}

async function testGiveViaCommands() {
  // Команды разрешены: воркер сам проверяет это через /give и добирает
  // недостающее командой, не уходя в добычу.
  const { EventEmitter } = require('events');
  const inventory = [];
  const fakeBot = makeWorldBot();
  fakeBot.username = 'Nemusya';
  fakeBot._client = new EventEmitter();
  fakeBot.inventory = { slots: [], items: () => inventory };
  fakeBot.chat = (line) => {
    const match = /^\/give\s+(\S+)\s+(\S+)\s+(\d+)$/.exec(line);
    if (!match) return;
    const name = match[2];
    const count = Number(match[3]);
    const stack = inventory.find((item) => item.name === name);
    if (stack) stack.count += count;
    else inventory.push({ name, count });
  };
  worker.setBot(fakeBot);
  worker.stopAutonomy();
  worker.resetCommandAccess();
  const got = await worker.giveMissingViaCommands({ stone: 3 });
  worker.stopAutonomy();
  assert.strictEqual(got.stone, 3, JSON.stringify(got));
  assert.strictEqual(worker.commandAccessLabel(), 'да');
  assert.ok(
    inventory.some((item) => item.name === 'stone' && item.count >= 3),
    'материалы не выданы командой'
  );
}

function testSiteColumns() {
  const columns = worker.siteColumnsFromCells(
    [
      { x: 1, y: 64, z: 2 },
      { x: 1, y: 66, z: 2 },
      { x: 2, y: 64, z: 2 },
    ],
    64
  );
  assert.strictEqual(columns.length, 2);
  assert.strictEqual(columns.find((c) => c.x === 1).topY, 66);
  assert.strictEqual(columns.find((c) => c.x === 2).topY, 64);
}

async function testSiteClearing() {
  // Холм выше пола на один блок: перед стройкой он должен быть срезан.
  const key = (x, y, z) => `${x},${y},${z}`;
  const block = (name, position) => ({
    name,
    position,
    boundingBox: name === 'air' ? 'empty' : 'block',
  });
  const makeSiteBot = (world, withPathfinder) => {
    const fakeBot = makeWorldBot();
    // Бот стоит на самом холме: копать блок под собой нельзя.
    fakeBot.entity.position = new Vec3(5, 65, 5);
    fakeBot.blockAt = (pos) =>
      world.get(key(pos.x, pos.y, pos.z)) || block('air', pos);
    fakeBot.lookAt = async () => {};
    fakeBot.stopDigging = () => {};
    fakeBot.dig = async (target) => {
      world.delete(
        key(target.position.x, target.position.y, target.position.z)
      );
    };
    if (withPathfinder) {
      fakeBot.pathfinder = {
        setGoal: (goal) => {
          if (goal && Number.isFinite(Number(goal.x))) {
            fakeBot.entity.position = new Vec3(goal.x, goal.y, goal.z);
          }
        },
      };
    }
    return fakeBot;
  };

  // Есть куда отойти — бот отходит и срезает блок, а не проваливается в яму.
  const world = new Map();
  world.set(key(5, 64, 5), block('dirt', new Vec3(5, 64, 5)));
  world.set(key(5, 63, 5), block('dirt', new Vec3(5, 63, 5)));
  for (const [dx, dz] of [[1, 0], [-1, 0], [0, 1], [0, -1]]) {
    world.set(key(5 + dx, 64, 5 + dz), block('dirt', new Vec3(5 + dx, 64, 5 + dz)));
  }
  worker.setBot(makeSiteBot(world, true));
  worker.stopAutonomy();
  const stats = await worker.prepareSiteArea([{ x: 5, z: 5, topY: 65 }], 64);
  worker.stopAutonomy();
  assert.strictEqual(stats.dug, 1, JSON.stringify(stats));
  assert.ok(!world.has(key(5, 64, 5)), 'холм не срезан');

  // Отойти некуда — блок под собой остаётся целым, а не роняется в яму.
  const narrow = new Map();
  narrow.set(key(5, 64, 5), block('dirt', new Vec3(5, 64, 5)));
  narrow.set(key(5, 63, 5), block('dirt', new Vec3(5, 63, 5)));
  const narrowBot = makeSiteBot(narrow, false);
  worker.setBot(narrowBot);
  const blocked = await worker.prepareSiteArea([{ x: 5, z: 5, topY: 65 }], 64);
  worker.stopAutonomy();
  assert.strictEqual(blocked.dug, 0, JSON.stringify(blocked));
  assert.strictEqual(narrowBot.blockAt(new Vec3(5, 64, 5)).name, 'dirt');
}

function testWaterColumns() {
  const columns = worker.waterColumns(
    [
      { x: 0, y: 1, z: 0, water: true },
      { x: 0, y: 2, z: 0, water: true },
      { x: 1, y: 0, z: 0, water: true },
      { x: 1, y: 0, z: 0, water: false },
    ],
    { x: 10, y: 64, z: 10 }
  );
  assert.strictEqual(columns.length, 2);
  const first = columns.find((column) => column.x === 10 && column.z === 10);
  assert.strictEqual(first.minY, 65);
  assert.strictEqual(first.maxY, 66);
}

function testReachGuards() {
  // Близкий блок можно копать, далёкий — нет: иначе бот машет в воздух.
  const fakeBot = makeWorldBot();
  worker.setBot(fakeBot);
  const near = { position: new Vec3(2, 64, 0), name: 'dirt', boundingBox: 'block' };
  const far = {
    position: new Vec3(20, 64, 0),
    name: 'dirt',
    boundingBox: 'block',
  };
  assert.strictEqual(worker.blockInReach(near), true);
  assert.strictEqual(worker.blockInReach(far), false);
  assert.strictEqual(
    worker.entityAttackable({ position: new Vec3(1, 64, 0), health: 10 }),
    true
  );
  assert.strictEqual(
    worker.entityAttackable({ position: new Vec3(1, 64, 0), health: 0 }),
    false,
    'мёртвого моба бить нельзя'
  );
  assert.strictEqual(
    worker.entityAttackable({ position: new Vec3(1, 64, 0), isValid: false }),
    false,
    'исчезнувшего моба бить нельзя'
  );
}

function testBasinCache() {
  // Координаты бассейна сохраняются и используются без поиска воды.
  const position = { x: 5, y: 63, z: 5 };
  worker.rememberWaterBasin(position);
  assert.deepStrictEqual(worker.loadWaterBasin(), position);
  const fakeBot = makeWorldBot();
  fakeBot.blockAt = () => ({ name: 'water', boundingBox: 'empty' });
  fakeBot.findBlocks = () => {
    throw new Error('не должна искать воду: бассейн запомнен');
  };
  worker.setBot(fakeBot);
  const found = worker.findInfiniteWaterSource();
  assert.ok(found, 'запомненный бассейн не найден');
  assert.deepStrictEqual(
    { x: found.x, y: found.y, z: found.z },
    position
  );
  worker.forgetWaterBasin('тест');
  assert.strictEqual(worker.loadWaterBasin(), null);
  fs.rmSync(process.env.NEMUS_WATER_BASIN_FILE, { force: true });
}

function testInfiniteWaterSource() {
  // Бесконечным считается источник с двумя соседями: из него можно
  // черпать без убыли.
  const water = new Set(['0,63,0', '1,63,0', '0,63,1', '1,63,1']);
  const fakeBot = makeWorldBot();
  fakeBot.blockAt = (pos) => ({
    name: water.has(`${pos.x},${pos.y},${pos.z}`) ? 'water' : 'air',
    boundingBox: water.has(`${pos.x},${pos.y},${pos.z}`) ? 'empty' : 'empty',
  });
  worker.setBot(fakeBot);
  assert.strictEqual(
    worker.isInfiniteWaterSource(new Vec3(0, 63, 0)),
    true
  );
  assert.strictEqual(
    worker.isInfiniteWaterSource(new Vec3(0, 63, 3)),
    false
  );
}

async function testWaterFill() {
  // Один блок воды в схеме → ведро в клетку и вода в мире.
  const world = new Map();
  const key = (x, y, z) => `${x},${y},${z}`;
  const block = (name, position) => ({
    name,
    position,
    boundingBox: name === 'air' ? 'empty' : 'block',
  });
  for (let x = -1; x <= 1; x += 1) {
    for (let z = -1; z <= 1; z += 1) {
      world.set(key(x, 63, z), block('dirt', new Vec3(x, 63, z)));
    }
  }
  const fakeBot = makeWorldBot();
  // Стоим рядом: в клетку, которую бот занимает, блок не поставить.
  fakeBot.entity.position = new Vec3(1, 64, 1);
  fakeBot.blockAt = (pos) =>
    world.get(key(pos.x, pos.y, pos.z)) || block('air', pos);
  fakeBot.lookAt = async () => {};
  fakeBot.equip = async (item) => {
    fakeBot.heldItem = item;
  };
  fakeBot.placeBlock = async (reference, face) => {
    const pos = reference.position.offset(face.x, face.y, face.z);
    world.set(key(pos.x, pos.y, pos.z), block('water', pos));
  };
  fakeBot.inventory = {
    slots: [],
    items: () => [{ name: 'water_bucket', count: 1 }],
  };
  worker.setBot(fakeBot);
  worker.stopAutonomy();
  const stats = await worker.fillWaterCells(
    [{ x: 0, y: 0, z: 0, water: true }],
    { x: 0, y: 64, z: 0 }
  );
  worker.stopAutonomy();
  assert.strictEqual(stats.filled, 1, JSON.stringify(stats));
  assert.strictEqual(fakeBot.blockAt(new Vec3(0, 64, 0)).name, 'water');
}

async function main() {
  testAmounts();
  testWaterColumns();
  testReachGuards();
  testBasinCache();
  testInfiniteWaterSource();
  await testWaterFill();
  testCommandAccessText();
  await testGiveViaCommands();
  testSiteColumns();
  await testSiteClearing();
  testMaterialChains();
  await testAutoProvisionGathers();
  testHostileDetection();
  testFallingMaterials();
  testMineShaft();
  await testClimbToSurface();
  testFlatSiteChoice();
  testPitRecovery();
  await testPlaceVerification();
  await testDoorPlacement();
  await testCollectSkipsExisting();
  testToolTiers();
  testEquipmentSummary();
  testBlueprint();
  testTerrainFoundation();
  await testCollectStacks();
  console.log('GATHER_BUILD_OK');
  process.exit(0);
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
