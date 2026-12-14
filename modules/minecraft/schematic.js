'use strict';

/**
 * Чтение схем построек: .json (простой), .schem (Sponge v1/v2/v3) и
 * .litematic (Litematica). Возвращает плоский список блоков с координатами
 * относительно угла постройки — дальше его ставит worker.
 */

const fs = require('fs');
const path = require('path');
const nbt = require('prismarine-nbt');

const MAX_BLOCKS = 20000;

function cleanBlockName(raw) {
  let name = String(raw || '').trim();
  if (!name) return '';
  // litematic и schem пишут имена вида minecraft:stone[waterlogged=true].
  name = name.split('[')[0];
  if (name.includes(':')) name = name.split(':').pop();
  return name.toLowerCase().replace(/\s+/g, '_');
}

//: Блоки, которые нельзя поставить предметом: воздух, жидкости, порталы,
//: пламя, технические блоки поршней и стебли растений.
const UNPLACEABLE_BLOCKS = new Set([
  'air',
  'cave_air',
  'void_air',
  'lava',
  'flowing_lava',
  'fire',
  'soul_fire',
  'nether_portal',
  'end_portal',
  'end_gateway',
  'bubble_column',
  'frosted_ice',
  'moving_piston',
  'piston_head',
  'tall_seagrass',
]);

//: Блок → предмет, который его ставит. Схемы хранят состояние блока, а не
//: предмет: например wall_sign ставится знаком, redstone_wire — пылью.
const BLOCK_ITEM_ALIASES = {
  redstone_wire: 'redstone',
  tripwire: 'string',
  wall_torch: 'torch',
  soul_wall_torch: 'soul_torch',
  copper_wall_torch: 'copper_torch',
  wheat: 'wheat',
  carrots: 'carrot',
  potatoes: 'potato',
  beetroots: 'beetroot',
  cocoa: 'cocoa_beans',
  water_cauldron: 'cauldron',
  lava_cauldron: 'cauldron',
  powder_snow_cauldron: 'cauldron',
  kelp_plant: 'kelp',
  big_dripleaf_stem: 'big_dripleaf',
  cave_vines_plant: 'glow_berries',
  snow: 'snow',
  farmland: 'farmland',
  dirt_path: 'dirt_path',
};

/** Предмет для блока схемы или '' если блок поставить нельзя. */
function blockToItem(raw) {
  const name = cleanBlockName(raw);
  if (!name || UNPLACEABLE_BLOCKS.has(name)) return '';
  // Воду ставит отдельный этап ведром, предмета «water» не существует.
  if (name === 'water' || name === 'flowing_water') return '';
  if (Object.prototype.hasOwnProperty.call(BLOCK_ITEM_ALIASES, name)) {
    return BLOCK_ITEM_ALIASES[name];
  }
  if (name.startsWith('potted_')) return 'flower_pot';
  // Стебли растут из семян и предметом не ставятся.
  if (name.startsWith('attached_') || name.endsWith('_stem')) return '';
  if (name.endsWith('_wall_hanging_sign')) {
    return name.replace(/_wall_hanging_sign$/, '_hanging_sign');
  }
  if (name.endsWith('_wall_sign')) return name.replace(/_wall_sign$/, '_sign');
  if (name.endsWith('_wall_banner')) {
    return name.replace(/_wall_banner$/, '_banner');
  }
  if (name.endsWith('_wall_fan')) return name.replace(/_wall_fan$/, '_fan');
  if (name.endsWith('_wall_skull')) return name.replace(/_wall_skull$/, '_skull');
  if (name.endsWith('_wall_head')) return name.replace(/_wall_head$/, '_head');
  return name;
}

function readVarInts(buffer) {
  const out = [];
  let value = 0;
  let shift = 0;
  for (const byte of buffer) {
    value |= (byte & 0x7f) << shift;
    if (byte & 0x80) {
      shift += 7;
      continue;
    }
    out.push(value);
    value = 0;
    shift = 0;
  }
  return out;
}

function nbtValue(node) {
  if (node && typeof node === 'object' && 'value' in node) return node.value;
  return node;
}

function compoundValue(node) {
  const value = nbtValue(node);
  return value && typeof value === 'object' ? value : {};
}

function paletteList(paletteNode) {
  const raw = nbtValue(paletteNode);
  // Litematic: BlockStatePalette — список {Name, Properties}; узел приходит
  // как {type, value: [...]}, поэтому разворачиваем список отдельно.
  let entries = raw;
  if (entries && !Array.isArray(entries) && entries.value !== undefined) {
    entries = entries.value;
  }
  if (Array.isArray(entries)) {
    return entries.map((entry) => {
      const inner = nbtValue(entry);
      const name =
        inner && typeof inner === 'object' && inner.Name
          ? nbtValue(inner.Name)
          : inner;
      return cleanBlockName(name);
    });
  }
  const palette = compoundValue(paletteNode);
  // Sponge: имя → числовой id. Litematic: имя → {Name: ...}.
  const byId = [];
  for (const [key, entry] of Object.entries(palette)) {
    const inner = nbtValue(entry);
    const name =
      inner && typeof inner === 'object' && inner.Name
        ? nbtValue(inner.Name)
        : key;
    const id = Number(entry && entry.value !== undefined ? entry.value : NaN);
    if (Number.isFinite(id)) byId[id] = cleanBlockName(name);
    else byId.push(cleanBlockName(name));
  }
  return byId;
}

function fromSimpleJson(data) {
  const blocks = Array.isArray(data.blocks) ? data.blocks : [];
  const palette = Array.isArray(data.palette) ? data.palette : [];
  const out = [];
  for (const item of blocks) {
    let x;
    let y;
    let z;
    if (Array.isArray(item.pos)) {
      [x, y, z] = item.pos;
    } else {
      x = item.x;
      y = item.y;
      z = item.z;
    }
    let name = item.block || item.name || '';
    if (!name && Number.isInteger(item.state)) name = palette[item.state] || '';
    name = cleanBlockName(name);
    if (!name || name === 'air' || name === 'cave_air') continue;
    out.push({ x: Number(x) || 0, y: Number(y) || 0, z: Number(z) || 0, block: name });
  }
  return out;
}

async function parseSchem(buffer) {
  const parsed = await nbt.parse(buffer);
  const root = compoundValue(parsed.parsed || parsed);
  const width = Number(nbtValue(root.Width)) || 0;
  const height = Number(nbtValue(root.Height)) || 0;
  const length = Number(nbtValue(root.Length)) || 0;
  const blocks = [];
  const dataNode = root.Blocks ? compoundValue(root.Blocks) : root;
  const palette = paletteList(dataNode.Palette || root.Palette);
  const data = nbtValue(dataNode.BlockData || dataNode.Data || root.BlockData);
  if (!data || !palette.length) return { name: 'schem', size: [width, height, length], blocks };
  const ids = Buffer.isBuffer(data) ? readVarInts(data) : Array.from(data || []);
  let index = 0;
  for (let y = 0; y < height; y += 1) {
    for (let z = 0; z < length; z += 1) {
      for (let x = 0; x < width; x += 1) {
        const id = ids[index] || 0;
        index += 1;
        const name = palette[id];
        if (!name || name === 'air' || name === 'cave_air') continue;
        blocks.push({ x, y, z, block: name });
        if (blocks.length > MAX_BLOCKS) return { name: 'schem', size: [width, height, length], blocks };
      }
    }
  }
  return { name: 'schem', size: [width, height, length], blocks };
}

async function parseLitematic(buffer) {
  const parsed = await nbt.parse(buffer);
  const root = compoundValue(parsed.parsed || parsed);
  const regions = compoundValue(root.Regions);
  const blocks = [];
  for (const regionNode of Object.values(regions)) {
    const region = compoundValue(regionNode);
    const sizeNode = compoundValue(region.Size);
    const rawX = Number(nbtValue(sizeNode.x)) || 0;
    const rawY = Number(nbtValue(sizeNode.y)) || 0;
    const rawZ = Number(nbtValue(sizeNode.z)) || 0;
    const sx = Math.abs(rawX);
    const sy = Math.abs(rawY);
    const sz = Math.abs(rawZ);
    const posNode = compoundValue(region.Position);
    const px = Number(nbtValue(posNode.x)) || 0;
    const py = Number(nbtValue(posNode.y)) || 0;
    const pz = Number(nbtValue(posNode.z)) || 0;
    // В litematic палитра называется BlockStatePalette (в старых сборках
    // встречается и Palette); без неё схема читалась как «нет блоков».
    const palette = paletteList(region.BlockStatePalette || region.Palette);
    const states = nbtValue(region.BlockStates);
    if (!palette.length || !states) continue;
    // prismarine-nbt по умолчанию отдаёт long как пару 32-битных чисел.
    const longs = Array.from(states || []).map((item) =>
      Array.isArray(item)
        ? BigInt.asUintN(64, (BigInt(item[0]) << 32n) | BigInt(item[1] >>> 0))
        : BigInt(item)
    );
    const bits = Math.max(2, Math.ceil(Math.log2(Math.max(2, palette.length))));
    const perLong = Math.floor(64 / bits);
    const mask = (1 << bits) - 1;
    const total = sx * sy * sz;
    const stateAt = (index) => {
      const longIndex = Math.floor(index / perLong);
      const offset = (index % perLong) * bits;
      const raw = longs[longIndex];
      if (raw === undefined) return 0;
      return Number((raw >> BigInt(offset)) & BigInt(mask));
    };
    for (let y = 0; y < sy; y += 1) {
      for (let z = 0; z < sz; z += 1) {
        for (let x = 0; x < sx; x += 1) {
          const index = (y * sz + z) * sx + x;
          if (index >= total) break;
          const name = palette[stateAt(index)];
          if (!name || name === 'air' || name === 'cave_air') continue;
          blocks.push({
            x: regionOffset(rawX, px, x),
            y: regionOffset(rawY, py, y),
            z: regionOffset(rawZ, pz, z),
            block: name,
          });
          if (blocks.length > MAX_BLOCKS) return { name: 'litematic', size: [sx, sy, sz], blocks };
        }
      }
    }
  }
  return { name: 'litematic', size: [0, 0, 0], blocks };
}

// Отрицательный размер региона означает, что постройка растёт в минус.
function regionOffset(rawSize, origin, value) {
  return rawSize < 0 ? origin + rawSize + 1 + value : origin + value;
}

async function parseSchematicFile(filePath) {
  const ext = path.extname(filePath).toLowerCase();
  const buffer = fs.readFileSync(filePath);
  let blocks = [];
  if (ext === '.json') {
    blocks = fromSimpleJson(JSON.parse(buffer.toString('utf8')));
  } else if (ext === '.schem') {
    blocks = (await parseSchem(buffer)).blocks;
  } else if (ext === '.litematic') {
    blocks = (await parseLitematic(buffer)).blocks;
  } else {
    throw new Error(`неизвестный формат схемы: ${ext}`);
  }
  if (!blocks.length) {
    throw new Error('в схеме нет блоков (пустая или нечитаемая)');
  }
  // Угол схемы — минимум по каждой оси, чтобы строить от угла.
  const minX = Math.min(...blocks.map((b) => b.x));
  const minY = Math.min(...blocks.map((b) => b.y));
  const minZ = Math.min(...blocks.map((b) => b.z));
  const normalized = blocks.map((b) => ({
    x: b.x - minX,
    y: b.y - minY,
    z: b.z - minZ,
    block: b.block,
  }));
  // Размер считаем по всем блокам, включая воду: иначе постройка «съедет».
  const size = [
    Math.max(...normalized.map((b) => b.x)) + 1,
    Math.max(...normalized.map((b) => b.y)) + 1,
    Math.max(...normalized.map((b) => b.z)) + 1,
  ];
  const placeable = [];
  const materials = {};
  const waterColumns = new Set();
  for (const block of normalized) {
    // Воду ставим ведром по одному источнику на столбец: дальше она сама
    // растекается вниз и в стороны.
    if (block.block === 'water' || block.block === 'flowing_water') {
      placeable.push({ ...block, item: 'water_bucket', water: true });
      waterColumns.add(`${block.x},${block.z}`);
      continue;
    }
    const item = blockToItem(block.block);
    if (!item) continue; // воздух, лаву и стебли не ставим и не просим
    placeable.push({ ...block, item });
    materials[item] = (materials[item] || 0) + 1;
  }
  if (waterColumns.size) materials.water_bucket = waterColumns.size;
  return {
    name: path.basename(filePath, ext),
    file: filePath,
    size,
    blocks: placeable,
    materials,
    water_columns: waterColumns.size,
    skipped_blocks: normalized.length - placeable.length,
  };
}

module.exports = {
  MAX_BLOCKS,
  cleanBlockName,
  blockToItem,
  fromSimpleJson,
  parseSchematicFile,
  readVarInts,
};
