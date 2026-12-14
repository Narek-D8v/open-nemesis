'use strict';

/**
 * Регрессии схем: .json читается в блоки с нормализованным углом, имена
 * блоков чистятся от namespace/состояний, varint-ы Sponge декодируются.
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const {
  cleanBlockName,
  blockToItem,
  fromSimpleJson,
  parseSchematicFile,
  readVarInts,
} = require('./schematic');

function testNames() {
  assert.strictEqual(cleanBlockName('minecraft:oak_planks'), 'oak_planks');
  assert.strictEqual(
    cleanBlockName('minecraft:oak_stairs[facing=east,half=bottom]'),
    'oak_stairs'
  );
  assert.strictEqual(cleanBlockName('BLACK_STAINED_GLASS'), 'black_stained_glass');
}

function testBlockItems() {
  // Технические имена блоков превращаются в предметы, а воду и воздух
  // нельзя поставить — такие блоки схема пропускает.
  assert.strictEqual(blockToItem('minecraft:redstone_wire'), 'redstone');
  assert.strictEqual(blockToItem('oak_wall_sign'), 'oak_sign');
  assert.strictEqual(blockToItem('oak_wall_hanging_sign'), 'oak_hanging_sign');
  assert.strictEqual(blockToItem('red_wall_banner'), 'red_banner');
  assert.strictEqual(blockToItem('wall_torch'), 'torch');
  assert.strictEqual(blockToItem('potted_fern'), 'flower_pot');
  assert.strictEqual(blockToItem('water'), '');
  assert.strictEqual(blockToItem('air'), '');
  assert.strictEqual(blockToItem('melon_stem'), '');
  assert.strictEqual(blockToItem('oak_planks'), 'oak_planks');
}

function testSimpleJson() {
  const blocks = fromSimpleJson({
    palette: ['air', 'stone', 'oak_planks'],
    blocks: [
      { pos: [0, 0, 0], state: 1 },
      { pos: [1, 0, 0], block: 'minecraft:oak_planks' },
      { pos: [1, 1, 0], name: 'air' },
    ],
  });
  assert.deepStrictEqual(blocks, [
    { x: 0, y: 0, z: 0, block: 'stone' },
    { x: 1, y: 0, z: 0, block: 'oak_planks' },
  ]);
}

function testVarInts() {
  // 1, 300 (0xAC 0x02), 0
  assert.deepStrictEqual(readVarInts(Buffer.from([0x01, 0xac, 0x02, 0x00])), [
    1, 300, 0,
  ]);
}

async function testParseFile() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'nemus-schem-'));
  const file = path.join(dir, 'villa.json');
  fs.writeFileSync(
    file,
    JSON.stringify({
      blocks: [
        { x: 3, y: 1, z: 3, block: 'minecraft:stone' },
        { x: 5, y: 3, z: 6, block: 'minecraft:glass' },
        { x: 4, y: 2, z: 4, block: 'minecraft:oak_planks' },
        { x: 3, y: 2, z: 3, block: 'minecraft:water' },
        { x: 3, y: 2, z: 4, block: 'minecraft:oak_wall_sign' },
      ],
    }),
    'utf8'
  );
  const scheme = await parseSchematicFile(file);
  assert.strictEqual(scheme.name, 'villa');
  // Вода остаётся, но ставится ведром; настенный знак стал обычным знаком.
  assert.strictEqual(scheme.blocks.length, 5);
  assert.strictEqual(scheme.skipped_blocks, 0);
  assert.strictEqual(scheme.water_columns, 1);
  const water = scheme.blocks.find((block) => block.water);
  assert.ok(water, 'водный блок потерялся');
  assert.strictEqual(water.item, 'water_bucket');
  // Угол сдвинут в ноль: минимумы по осям.
  assert.strictEqual(Math.min(...scheme.blocks.map((b) => b.x)), 0);
  assert.strictEqual(Math.min(...scheme.blocks.map((b) => b.y)), 0);
  assert.strictEqual(Math.min(...scheme.blocks.map((b) => b.z)), 0);
  assert.deepStrictEqual(scheme.size, [3, 3, 4]);
  assert.strictEqual(scheme.materials.stone, 1);
  assert.strictEqual(scheme.materials.glass, 1);
  assert.strictEqual(scheme.materials.water, undefined);
  // Один столбец воды — одно ведро, а не ведро на каждый блок.
  assert.strictEqual(scheme.materials.water_bucket, 1);
  assert.strictEqual(scheme.materials.oak_sign, 1);
  assert.strictEqual(scheme.materials.oak_wall_sign, undefined);
  fs.rmSync(dir, { recursive: true, force: true });
}

async function main() {
  testNames();
  testBlockItems();
  testSimpleJson();
  testVarInts();
  await testParseFile();
  console.log('SCHEMATIC_OK');
  process.exit(0);
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
