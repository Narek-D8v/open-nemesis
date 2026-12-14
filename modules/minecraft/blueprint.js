'use strict';

/**
 * Чистая 3D-математика построек: локальные координаты → мировые.
 *
 * Не знает про mineflayer и сеть, поэтому её можно проверять отдельно.
 * Локальная ось X — вправо от взгляда, Z — вперёд, Y — вверх.
 * origin — блок под ногами в точке начала постройки (целые координаты).
 */

function clampInt(value, min, max, fallback) {
  const number = Number(value);
  if (!Number.isFinite(number)) return fallback;
  return Math.min(Math.max(Math.trunc(number), min), max);
}

/** Базис по ближайшей стороне света: forward/right — целые векторы. */
function basisFromYaw(yaw) {
  const quarter = ((Math.round(Number(yaw || 0) / (Math.PI / 2)) % 4) + 4) % 4;
  const forward = [
    { x: 0, z: 1 }, // юг
    { x: -1, z: 0 }, // запад
    { x: 0, z: -1 }, // север
    { x: 1, z: 0 }, // восток
  ][quarter];
  return { forward, right: { x: -forward.z, z: forward.x } };
}

function buildBlueprint(input) {
  const options = input || {};
  const shape = ['house', 'tower', 'box', 'wall', 'platform'].includes(
    String(options.shape || '').toLowerCase()
  )
    ? String(options.shape).toLowerCase()
    : 'house';
  const minSide = shape === 'house' || shape === 'tower' ? 3 : 1;
  const width = clampInt(options.width, minSide, 16, 5);
  const depth = clampInt(options.depth, minSide, 16, 5);
  const height = clampInt(options.height, 1, 4, 3);
  const material = String(options.material || 'oak_planks');
  const roofMaterial = String(options.roofMaterial || material);
  // Окна — только по просьбе: иначе стекло попадает в смету каждой стройки.
  const windows = options.windows === true;
  const windowMaterial = String(options.windowMaterial || 'glass');
  const base = {
    x: Math.trunc(Number(options.origin && options.origin.x) || 0),
    y: Math.trunc(Number(options.origin && options.origin.y) || 0),
    z: Math.trunc(Number(options.origin && options.origin.z) || 0),
  };
  const basis = basisFromYaw(options.yaw);

  const cells = [];
  const seen = new Set();
  const add = (localX, localY, localZ, block, kind) => {
    const x = base.x + basis.right.x * localX + basis.forward.x * localZ;
    const z = base.z + basis.right.z * localX + basis.forward.z * localZ;
    const y = base.y + localY;
    const key = `${x},${y},${z}`;
    if (seen.has(key)) return;
    seen.add(key);
    cells.push({ x, y, z, block, kind });
  };

  if (shape === 'platform') {
    for (let x = 0; x < width; x += 1) {
      for (let z = 0; z < depth; z += 1) {
        add(x, 0, z, material, 'floor');
      }
    }
  } else if (shape === 'wall') {
    for (let y = 0; y < height; y += 1) {
      for (let x = 0; x < width; x += 1) {
        add(x, y, 0, material, 'wall');
      }
    }
  } else {
    // Пол: дом стоит на ровном полу, а не на траве с дырами.
    for (let x = 0; x < width; x += 1) {
      for (let z = 0; z < depth; z += 1) {
        add(x, 0, z, material, 'floor');
      }
    }
    // Периметр стен; у дома/башни оставляем дверной проём по центру
    // передней стены. y=0 — пол, поэтому стены начинаются с y=1.
    const doorX = Math.floor(width / 2);
    for (let y = 1; y <= height; y += 1) {
      for (let x = 0; x < width; x += 1) {
        for (let z = 0; z < depth; z += 1) {
          const perimeter =
            x === 0 || x === width - 1 || z === 0 || z === depth - 1;
          if (!perimeter) continue;
          if (
            (shape === 'house' || shape === 'tower') &&
            z === 0 &&
            x === doorX &&
            y <= 2
          ) {
            continue;
          }
          const corner =
            (x === 0 || x === width - 1) &&
            (z === 0 || z === depth - 1);
          if (windows && y === 2 && !corner && (x + z) % 2 === 0) {
            add(x, y, z, windowMaterial, 'window');
            continue;
          }
          add(x, y, z, material, 'wall');
        }
      }
    }
    // Плоская крыша: последний слой целиком, включая середину.
    for (let x = 0; x < width; x += 1) {
      for (let z = 0; z < depth; z += 1) {
        add(x, height + 1, z, roofMaterial, 'roof');
      }
    }
  }

  cells.sort((a, b) => a.y - b.y || a.z - b.z || a.x - b.x);
  const materials = {};
  for (const cell of cells) {
    materials[cell.block] = (materials[cell.block] || 0) + 1;
  }
  return {
    shape,
    width,
    depth,
    height,
    material,
    roofMaterial,
    windows,
    windowMaterial,
    origin: base,
    forward: basis.forward,
    right: basis.right,
    cells,
    materials,
    cellCount: cells.length,
  };
}

module.exports = { buildBlueprint, basisFromYaw };
