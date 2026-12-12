import { cursorIsAfter } from "./world-read-state.mjs";

const DEFAULT_EFFECTS = Object.freeze([
  { name: "water_ripple", duration_ms: 3000, frames_per_second: 24 },
  { name: "doom_fire", duration_ms: 3200, frames_per_second: 24 },
  { name: "acid_rain", duration_ms: 3000, frames_per_second: 24 },
  { name: "film_burn", duration_ms: 4200, frames_per_second: 24 },
  { name: "flame", duration_ms: 2100, frames_per_second: 24 },
  { name: "sandstorm", duration_ms: 2800, frames_per_second: 24 },
  { name: "spotlight", duration_ms: 3600, frames_per_second: 24 },
  { name: "vortex", duration_ms: 3000, frames_per_second: 24 },
  { name: "water", duration_ms: 5000, frames_per_second: 30 },
  { name: "neon_melt", duration_ms: 3000, frames_per_second: 24 },
  { name: "wax_melt", duration_ms: 3800, frames_per_second: 24 },
]);

const SUPPORTED_EFFECTS = new Set(DEFAULT_EFFECTS.map((effect) => effect.name));

const FIRE_STAGES = [
  [0.12, "#5f0000", "."],
  [0.27, "#870000", ":"],
  [0.43, "#d70000", "*"],
  [0.62, "#ff5f00", "o"],
  [0.78, "#ffaf00", "O"],
  [0.92, "#ffd700", "#"],
  [1, "#ffffd7", "@"],
];

const MAX_CAPTURED_CELLS = 5000;
const RESTORE_DISTANCE = 72;
const RESTORE_DURATION_MS = 700;

function boundedNumber(value, fallback, minimum, maximum) {
  return Number.isFinite(value) ? Math.min(maximum, Math.max(minimum, value)) : fallback;
}

function validatedEffectOptions(name, value) {
  const options = value && typeof value === "object" ? value : {};
  if (name === "acid_rain") {
    return {
      density: boundedNumber(options.density, 0.32, 0, 1),
      streak_length: Math.round(boundedNumber(options.streak_length, 4, 1, 12)),
    };
  }
  if (name === "sandstorm") {
    return {
      direction: options.direction === "right-to-left" ? "right-to-left" : "left-to-right",
      gust_strength: boundedNumber(options.gust_strength, 1.4, 0, 4),
    };
  }
  if (name === "spotlight") {
    return {
      spotlight_count: Math.round(boundedNumber(options.spotlight_count, 3, 2, 5)),
    };
  }
  if (name === "vortex") {
    return {
      direction: options.direction === "counterclockwise" ? "counterclockwise" : "clockwise",
      turns: boundedNumber(options.turns, 2.25, 0.1, 10),
    };
  }
  if (name === "water") {
    return {
      color_mode: options.color_mode === "dynamic" ? "dynamic" : "source",
      slosh_strength: boundedNumber(options.slosh_strength, 1, 0, 1),
    };
  }
  if (name === "film_burn") {
    return {
      minimum_holes: Math.round(boundedNumber(options.minimum_holes, 3, 1, 32)),
      maximum_holes: Math.round(boundedNumber(options.maximum_holes, 7, 1, 32)),
    };
  }
  return {};
}

export function validatedScreenClearConfig(value) {
  const mode = ["cycle", "random", "locked"].includes(value?.mode) ? value.mode : "cycle";
  const effects = Array.isArray(value?.effects)
    ? value.effects.flatMap((effect) => {
        if (!effect || !SUPPORTED_EFFECTS.has(effect.name)) return [];
        return [{
          name: effect.name,
          duration_ms: boundedNumber(effect.duration_ms, 2600, 100, 60000),
          frames_per_second: boundedNumber(effect.frames_per_second, 24, 1, 30),
          options: validatedEffectOptions(effect.name, effect.options),
        }];
      })
    : [];
  const available = Array.isArray(value?.effects)
    ? effects
    : DEFAULT_EFFECTS.map((effect) => ({
        ...effect,
        options: validatedEffectOptions(effect.name, null),
      }));
  const locked = available.some((effect) => effect.name === value?.effect) ? value.effect : null;
  return { mode: mode === "locked" && !locked ? "cycle" : mode, effect: locked, effects: available };
}

export function selectScreenClearEffect(config, previous = null, random = Math.random) {
  const validated = validatedScreenClearConfig(config);
  if (!validated.effects.length) return null;
  if (validated.mode === "locked") {
    return validated.effects.find((effect) => effect.name === validated.effect) || validated.effects[0];
  }
  if (validated.mode === "random") {
    const candidates = validated.effects.length > 1
      ? validated.effects.filter((effect) => effect.name !== previous)
      : validated.effects;
    return candidates[Math.min(candidates.length - 1, Math.floor(random() * candidates.length))];
  }
  const previousIndex = validated.effects.findIndex((effect) => effect.name === previous);
  return validated.effects[(previousIndex + 1) % validated.effects.length];
}

export function eventsAfterClearCutoff(events, cutoffCursor) {
  if (!cutoffCursor) return events;
  return events.filter((event) => cursorIsAfter(event.cursor, cutoffCursor));
}

export function isRestoreSwipe(start, end, atTop) {
  if (!atTop || !start || !end || end.time - start.time > RESTORE_DURATION_MS) return false;
  const horizontal = end.x - start.x;
  const vertical = end.y - start.y;
  return vertical >= RESTORE_DISTANCE && vertical > Math.abs(horizontal) * 1.25;
}

function hash(seed, row, column, channel = 0) {
  let value = (seed * 0x9e3779b1 + row * 0x85ebca77 + column * 0xc2b2ae3d + channel * 0x27d4eb2f) >>> 0;
  value ^= value >>> 16;
  value = Math.imul(value, 0x7feb352d) >>> 0;
  value ^= value >>> 15;
  return (value >>> 0) / 0xffffffff;
}

function heapPush(heap, item) {
  heap.push(item);
  let index = heap.length - 1;
  while (index > 0) {
    const parent = Math.floor((index - 1) / 2);
    if (heap[parent][0] <= item[0]) break;
    heap[index] = heap[parent];
    index = parent;
  }
  heap[index] = item;
}

function heapPop(heap) {
  if (!heap.length) return null;
  const first = heap[0];
  const last = heap.pop();
  if (heap.length && last) {
    let index = 0;
    while (true) {
      const left = index * 2 + 1;
      const right = left + 1;
      if (left >= heap.length) break;
      const child = right < heap.length && heap[right][0] < heap[left][0] ? right : left;
      if (heap[child][0] >= last[0]) break;
      heap[index] = heap[child];
      index = child;
    }
    heap[index] = last;
  }
  return first;
}

function graphemes(text) {
  if (typeof Intl?.Segmenter === "function") {
    return [...new Intl.Segmenter(undefined, { granularity: "grapheme" }).segment(text)]
      .map(({ segment, index }) => ({ segment, index }));
  }
  let index = 0;
  return Array.from(text, (segment) => {
    const item = { segment, index };
    index += segment.length;
    return item;
  });
}

export function captureTranscriptCells(root, viewport) {
  if (!root || !viewport || typeof document === "undefined") return [];
  const viewportRect = viewport.getBoundingClientRect();
  const cells = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let node = walker.nextNode();
  while (node && cells.length < MAX_CAPTURED_CELLS) {
    const parent = node.parentElement;
    if (parent && node.nodeValue) {
      const style = getComputedStyle(parent);
      for (const { segment, index } of graphemes(node.nodeValue)) {
        if (cells.length >= MAX_CAPTURED_CELLS) break;
        if (/^\s+$/u.test(segment)) continue;
        const range = document.createRange();
        range.setStart(node, index);
        range.setEnd(node, index + segment.length);
        const rect = range.getBoundingClientRect();
        if (
          rect.width <= 0 || rect.height <= 0 || rect.bottom <= viewportRect.top ||
          rect.top >= viewportRect.bottom || rect.right <= viewportRect.left ||
          rect.left >= viewportRect.right
        ) continue;
        cells.push({
          text: segment,
          x: rect.left - viewportRect.left,
          y: rect.top - viewportRect.top,
          width: rect.width,
          height: rect.height,
          color: style.color,
          fontFamily: style.fontFamily,
          fontSize: style.fontSize,
          fontStyle: style.fontStyle,
          fontWeight: style.fontWeight,
        });
      }
    }
    node = walker.nextNode();
  }
  return cells;
}

function prepareCanvas(canvas, rect) {
  const ratio = Math.min(2, window.devicePixelRatio || 1);
  canvas.width = Math.max(1, Math.round(rect.width * ratio));
  canvas.height = Math.max(1, Math.round(rect.height * ratio));
  canvas.style.left = `${rect.left}px`;
  canvas.style.top = `${rect.top}px`;
  canvas.style.width = `${rect.width}px`;
  canvas.style.height = `${rect.height}px`;
  const context = canvas.getContext("2d");
  context.setTransform(ratio, 0, 0, ratio, 0, 0);
  context.textBaseline = "top";
  return context;
}

export function screenClearCanvasBox(transcript) {
  const rect = transcript.getBoundingClientRect();
  return {
    left: 0,
    top: 0,
    width: rect.width,
    height: rect.height,
  };
}

function drawCell(context, cell, {
  text = cell.text,
  color = cell.color,
  x = cell.x,
  y = cell.y,
  bold = false,
  opacity = 1,
} = {}) {
  context.fillStyle = color;
  context.font = `${cell.fontStyle} ${bold ? "700" : cell.fontWeight} ${cell.fontSize} ${cell.fontFamily}`;
  context.globalAlpha = Math.min(1, Math.max(0, opacity));
  context.fillText(text, x, y + Math.max(0, (cell.height - parseFloat(cell.fontSize)) / 2));
  context.globalAlpha = 1;
}

function spotlightState(snapshot, options) {
  const count = Math.round(boundedNumber(options?.spotlight_count, 3, 2, 5));
  const minimumDimension = Math.max(1, Math.min(snapshot.width, snapshot.height));
  const rayExitDistance = (x, y, directionX, directionY, radius) => {
    const candidates = [];
    if (directionX > 0) candidates.push([(snapshot.width - x) / directionX, Math.abs(directionX)]);
    else if (directionX < 0) candidates.push([-x / directionX, Math.abs(directionX)]);
    if (directionY > 0) candidates.push([(snapshot.height - y) / directionY, Math.abs(directionY)]);
    else if (directionY < 0) candidates.push([-y / directionY, Math.abs(directionY)]);
    const [distance, boundaryComponent] = candidates.reduce(
      (nearest, candidate) => candidate[0] < nearest[0] ? candidate : nearest,
    );
    return distance + radius / boundaryComponent;
  };
  const lights = [];
  for (let index = 0; index < count; index += 1) {
    const salt = index * 101;
    let angle = hash(snapshot.seed, salt, 1) * Math.PI * 2;
    let directionX = Math.cos(angle);
    let directionY = Math.sin(angle);
    if (Math.min(Math.abs(directionX), Math.abs(directionY)) < 0.16) {
      angle += 0.21;
      directionX = Math.cos(angle);
      directionY = Math.sin(angle);
    }
    const radius = Math.max(18, minimumDimension * (0.14 + hash(snapshot.seed, salt, 2) * 0.18));
    const waypointX = snapshot.width * (0.2 + hash(snapshot.seed, salt, 3) * 0.6);
    const waypointY = snapshot.height * (0.2 + hash(snapshot.seed, salt, 4) * 0.6);
    lights.push({
      waypointX,
      waypointY,
      directionX,
      directionY,
      startDistance: rayExitDistance(waypointX, waypointY, -directionX, -directionY, radius),
      endDistance: rayExitDistance(waypointX, waypointY, directionX, directionY, radius),
      radius,
      phase: hash(snapshot.seed, salt, 5) * 0.08,
    });
  }
  return { lights };
}

function spotlightCenter(light, progress) {
  const sweep = Math.min(1, Math.max(0, (progress - 0.14) / 0.86));
  const staggered = Math.min(1, Math.max(0, (sweep - light.phase) / (1 - light.phase)));
  const offset = -light.startDistance + staggered * (light.startDistance + light.endDistance);
  return {
    x: light.waypointX + light.directionX * offset,
    y: light.waypointY + light.directionY * offset,
  };
}

function spotlightFrame(context, snapshot, progress) {
  if (progress < 0.14) {
    const opacity = Math.max(0, 1 - progress / 0.14);
    for (const cell of snapshot.cells) drawCell(context, cell, { opacity });
    return;
  }
  const centers = snapshot.effectState.lights.map((light) => ({
    ...spotlightCenter(light, progress),
    radius: light.radius,
  }));
  for (const cell of snapshot.cells) {
    const cellX = cell.x + cell.width / 2;
    const cellY = cell.y + cell.height / 2;
    let opacity = 0;
    for (const light of centers) {
      const distance = Math.hypot(cellX - light.x, cellY - light.y);
      const feather = Math.max(cell.width * 1.25, light.radius * 0.24);
      if (distance <= light.radius - feather) {
        opacity = 1;
        break;
      }
      if (distance < light.radius) {
        const edge = (light.radius - distance) / feather;
        opacity = Math.max(opacity, 0.15 + edge * 0.65);
      }
    }
    if (opacity > 0) drawCell(context, cell, { opacity });
  }
}

function waterRippleState(snapshot) {
  return {
    centerX: snapshot.width * (0.44 + hash(snapshot.seed, 71, 1) * 0.12),
    centerY: snapshot.height * (0.42 + hash(snapshot.seed, 73, 2) * 0.16),
    droplets: Array.from({ length: 18 }, (_, index) => ({
      direction: (hash(snapshot.seed, index, 81) - 0.5) * 2,
      distance: 20 + hash(snapshot.seed, index, 82) * snapshot.width * 0.22,
      height: 18 + hash(snapshot.seed, index, 83) * snapshot.height * 0.24,
      launch: 0.035 + hash(snapshot.seed, index, 80) * 0.06,
    })),
  };
}

function rippleFrame(context, snapshot, progress) {
  const { centerX, centerY, droplets } = snapshot.effectState;
  const maximumRadius = Math.max(
    Math.hypot(centerX, centerY),
    Math.hypot(snapshot.width - centerX, centerY),
    Math.hypot(centerX, snapshot.height - centerY),
    Math.hypot(snapshot.width - centerX, snapshot.height - centerY),
  ) || 1;
  for (const [index, cell] of snapshot.cells.entries()) {
    const x = cell.x + cell.width / 2 - centerX;
    const y = cell.y + cell.height / 2 - centerY;
    const radius = Math.hypot(x, y);
    const angle = Math.atan2(y, x);
    const irregularity = 1
      + Math.sin(angle * 3 + snapshot.seed * 0.17) * 0.055
      + Math.sin(angle * 7 - snapshot.seed * 0.09) * 0.025;
    const activation = Math.min(
      0.64,
      radius / maximumRadius * 0.58 * irregularity + (hash(snapshot.seed, index, 0) - 0.5) * 0.018,
    );
    const age = progress - activation;
    if (age < 0) {
      drawCell(context, cell);
      continue;
    }
    if (age >= 0.3) continue;
    const unitX = radius > 0 ? x / radius : 0;
    const unitY = radius > 0 ? y / radius : 0;
    if (age < 0.055) {
      drawCell(context, cell, {
        color: "#d7ffff",
        bold: true,
        x: cell.x + unitX * cell.width * 1.4,
        y: cell.y + unitY * cell.height * 0.75 - cell.height * 0.35,
      });
    } else if (age < 0.115) {
      drawCell(context, cell, {
        text: hash(snapshot.seed, index, 8) > 0.62 ? "≈" : cell.text,
        color: "#5fd7ff",
        bold: true,
        x: cell.x + Math.sin(progress * 34 + index * 0.31) * cell.width * 0.7,
      });
    } else if (age < 0.19) {
      const pull = (age - 0.115) / 0.075;
      drawCell(context, cell, {
        color: "#5f87d7",
        x: cell.x - unitX * cell.width * pull,
        y: cell.y - unitY * cell.height * pull * 0.35,
      });
    } else {
      drawCell(context, cell, { text: "·", color: "#30305f" });
    }
  }
  const reference = snapshot.cells[0];
  if (!reference || progress <= 0.035 || progress >= 0.5) return;
  for (const droplet of droplets) {
    const age = (progress - droplet.launch) / 0.42;
    if (age < 0 || age > 1) continue;
    drawCell(context, reference, {
      text: age < 0.45 ? "•" : age < 0.75 ? "°" : "·",
      color: age < 0.55 ? "#87d7ff" : "#5f87d7",
      bold: age < 0.45,
      x: centerX + droplet.direction * droplet.distance * age,
      y: centerY - Math.sin(age * Math.PI) * droplet.height,
    });
  }
}

function fireStage(heat) {
  return FIRE_STAGES.find(([maximum]) => heat <= maximum) || FIRE_STAGES.at(-1);
}

function doomFireFrame(context, snapshot, progress) {
  if (!snapshot.cells.length) return;
  const rows = snapshot.cells.map((cell) => cell.y);
  const top = Math.min(...rows);
  const bottom = Math.max(...rows);
  const span = Math.max(1, bottom - top);
  const extension = 0.3 / Math.sqrt(snapshot.cells.length);
  for (const [index, cell] of snapshot.cells.entries()) {
    const heightDelay = (bottom - cell.y) / span;
    const ignition = 0.01 + heightDelay * 0.58 + hash(snapshot.seed, index, 0) * 0.08;
    const lifetime = 0.025 + hash(snapshot.seed, index, 1) * 0.025 + extension;
    if (progress < ignition) {
      drawCell(context, cell);
      continue;
    }
    const age = progress - ignition;
    const plumeLifetime = lifetime + Math.min(0.18, cell.y / Math.max(1, snapshot.height) * 0.18);
    if (age >= plumeLifetime) continue;
    const heat = Math.max(0.02, 1 - age / plumeLifetime);
    const [, color, glyph] = fireStage(heat);
    const rise = age / plumeLifetime * Math.min(cell.y + cell.height, cell.height * 5);
    const sway = (hash(snapshot.seed, index, Math.floor(progress * 90)) - 0.5) * cell.width * 2;
    drawCell(context, cell, {
      text: glyph,
      color,
      x: cell.x + sway,
      y: cell.y - rise,
      bold: heat > 0.78,
    });
    if (age < lifetime) {
      const sourceHeat = Math.max(0.02, 1 - age / lifetime);
      const [, sourceColor, sourceGlyph] = fireStage(sourceHeat);
      drawCell(context, cell, { text: sourceGlyph, color: sourceColor, bold: sourceHeat > 0.78 });
    }
  }
}

function acidStage(local, cell, variation) {
  if (local < 0.13) return { color: "#afff00", text: cell.text, bold: true };
  if (local < 0.3) return { color: "#87d700", text: cell.text.toLocaleLowerCase() };
  if (local < 0.47) return { color: "#5f8700", text: variation < 0.5 ? "#" : "%" };
  if (local < 0.64) return { color: "#5f5f00", text: "*" };
  if (local < 0.8) return { color: "#5f3f00", text: ":" };
  if (local < 0.91) return { color: "#3f2f00", text: "." };
  return null;
}

function acidRainState(snapshot, options) {
  const reference = snapshot.cells[0] || null;
  const cellWidth = Math.max(1, reference?.width || 10);
  const cellHeight = Math.max(1, reference?.height || 18);
  const width = Math.max(1, Math.ceil(snapshot.width / cellWidth));
  const height = Math.max(1, Math.ceil(snapshot.height / cellHeight));
  const targetsByColumn = new Map();
  const occupied = new Set();
  const positions = new Map();
  snapshot.cells.forEach((cell, index) => {
    const row = Math.min(height - 1, Math.max(0, Math.floor((cell.y + cell.height / 2) / cellHeight)));
    const firstColumn = Math.min(width - 1, Math.max(0, Math.floor(cell.x / cellWidth)));
    const columnSpan = Math.max(1, Math.round(cell.width / cellWidth));
    positions.set(index, { row, column: firstColumn });
    for (let offset = 0; offset < columnSpan && firstColumn + offset < width; offset += 1) {
      const column = firstColumn + offset;
      const rows = targetsByColumn.get(column) || [];
      rows.push(row);
      targetsByColumn.set(column, rows);
      occupied.add(`${row}:${column}`);
    }
  });

  const drops = [];
  const dropCount = options.density <= 0 ? 0 : Math.max(1, Math.ceil(width * options.density * 0.35));
  for (let index = 0; index < dropCount; index += 1) {
    const column = Math.min(width - 1, Math.floor(hash(snapshot.seed, index, 1) * width));
    const spawnRow = Math.min(height - 1, Math.floor(hash(snapshot.seed, index, 2) * height));
    const start = 0.025 + hash(snapshot.seed, index, 3) * 0.52;
    const fallDuration = Math.min(0.18 + hash(snapshot.seed, index, 4) * 0.12, 0.68 - start);
    const rowsPerProgress = Math.max(1, height - 1) / fallDuration;
    const collisionRow = [...new Set(targetsByColumn.get(column) || [])]
      .sort((left, right) => left - right)
      .find((row) => row >= spawnRow) ?? null;
    const impact = collisionRow === null
      ? null
      : start + (collisionRow - spawnRow) / rowsPerProgress;
    drops.push({ column, spawnRow, start, rowsPerProgress, collisionRow, impact });
  }

  const collisions = drops.filter((drop) => drop.collisionRow !== null && drop.impact !== null);
  const arrivals = new Map();
  const frontier = [];
  for (const drop of collisions) {
    const key = `${drop.collisionRow}:${drop.column}`;
    if (drop.impact < (arrivals.get(key) ?? Infinity)) {
      arrivals.set(key, drop.impact);
      heapPush(frontier, [drop.impact, drop.collisionRow, drop.column]);
    }
  }
  const neighbors = [
    [-1, -1], [-1, 0], [-1, 1],
    [0, -1], [0, 1],
    [1, -1], [1, 0], [1, 1],
  ];
  while (frontier.length) {
    const [arrival, row, column] = heapPop(frontier);
    if (arrival !== arrivals.get(`${row}:${column}`) || arrival >= 0.7) continue;
    for (const [rowStep, columnStep] of neighbors) {
      const nextRow = row + rowStep;
      const nextColumn = column + columnStep;
      if (nextRow < 0 || nextRow >= height || nextColumn < 0 || nextColumn >= width) continue;
      const diagonal = rowStep !== 0 && columnStep !== 0;
      const direction = rowStep > 0 ? 0.76 : rowStep < 0 ? 1.16 : 1;
      const phase = snapshot.seed * 0.013 + nextRow * 0.73 + nextColumn * 0.29;
      const coherent = 0.82 + 0.18 * (
        Math.sin(phase) * 0.6 + Math.sin(phase * 0.47 + 1.7) * 0.4
      );
      const random = 0.9 + hash(snapshot.seed, nextRow, nextColumn, 71) * 0.2;
      const candidate = arrival + (diagonal ? 0.041 : 0.032) * direction * coherent * random;
      const key = `${nextRow}:${nextColumn}`;
      if (candidate < (arrivals.get(key) ?? Infinity)) {
        arrivals.set(key, candidate);
        heapPush(frontier, [candidate, nextRow, nextColumn]);
      }
    }
  }
  const impacts = new Map();
  for (const [index, position] of positions) {
    let impact;
    if (collisions.length > 0) {
      impact = arrivals.get(`${position.row}:${position.column}`) ?? 0.7;
    } else {
      impact = 0.045 + position.row / Math.max(1, height - 1) * 0.5
        + hash(snapshot.seed, index, 5) * 0.025;
    }
    impacts.set(index, Math.min(0.7, impact));
  }
  return { cellWidth, cellHeight, height, drops, impacts, occupied, reference };
}

function meltingState(snapshot, style) {
  return {
    style,
    cells: snapshot.cells.map((cell, index) => ({
      activation: 0.02
        + cell.y / Math.max(1, snapshot.height) * 0.1
        + hash(snapshot.seed, index, 401) * 0.16,
      lifetime: (style === "neon" ? 0.54 : 0.68) + hash(snapshot.seed, index, 402) * 0.12,
      sway: hash(snapshot.seed, index, 403) < 0.33 ? -1 : hash(snapshot.seed, index, 403) > 0.67 ? 1 : 0,
      droplet: hash(snapshot.seed, index, 404) < (style === "neon" ? 0.52 : 0.34),
    })),
  };
}

function drawStretchedCell(context, cell, { color, x, y, scaleY, opacity = 1 }) {
  if (!["save", "restore", "translate", "scale"].every((name) => typeof context[name] === "function")) {
    drawCell(context, cell, { color, x, y, opacity });
    return;
  }
  context.save();
  context.translate(x, y);
  context.scale(1, scaleY);
  drawCell(context, cell, { color, x: 0, y: 0, opacity });
  context.restore();
}

function meltingFrame(context, snapshot, progress) {
  const neon = snapshot.effectState.style === "neon";
  const colors = neon
    ? ["#ffffff", "#5fffff", "#ff5fff", "#5f00af"]
    : ["#ffffd7", "#ffd75f", "#ff8700", "#875f00"];
  for (const [index, cell] of snapshot.cells.entries()) {
    const state = snapshot.effectState.cells[index];
    const local = (progress - state.activation) / state.lifetime;
    if (local <= 0) {
      drawCell(context, cell);
      continue;
    }
    if (local >= 1) continue;
    if (local < 0.5) {
      const stretch = 1 + Math.max(0, local - 0.12) * (neon ? 4.5 : 6.5);
      drawStretchedCell(context, cell, {
        color: colors[Math.min(2, Math.floor(local * 6))],
        x: cell.x + state.sway * cell.width * local * 0.45,
        y: cell.y + cell.height * local * 0.2,
        scaleY: stretch,
        opacity: Math.max(0.35, 1 - local * 0.75),
      });
      continue;
    }
    if (state.droplet && local < 0.86) {
      const fall = ((local - 0.5) / 0.36) ** 2;
      drawCell(context, cell, {
        text: neon ? (fall < 0.5 ? "•" : "·") : "●",
        color: colors[2],
        x: cell.x + state.sway * cell.width * 1.4,
        y: Math.min(snapshot.height - cell.height, cell.y + fall * snapshot.height),
      });
      continue;
    }
    if (local < 0.94) {
      drawCell(context, cell, {
        text: neon ? "~" : "_",
        color: colors[3],
        x: cell.x + state.sway * cell.width * 2,
        y: snapshot.height - cell.height,
        opacity: (0.94 - local) / 0.08,
      });
    }
  }
}

function drawAcidRain(context, snapshot, progress, streakLength) {
  const state = snapshot.effectState;
  if (progress <= 0 || progress >= 1 || !state.reference) return;
  for (const [index, drop] of state.drops.entries()) {
    if (progress < drop.start) continue;
    let head = drop.spawnRow + Math.floor((progress - drop.start) * drop.rowsPerProgress);
    if (drop.collisionRow !== null && drop.impact !== null) {
      const hold = 0.035 + hash(snapshot.seed, index, drop.collisionRow, 6) * 0.025;
      if (progress >= drop.impact + hold) continue;
      head = Math.min(head, drop.collisionRow);
    } else if (head >= state.height + streakLength) continue;
    const visibleLength = Math.min(streakLength, 2);
    for (let offset = 0; offset < visibleLength; offset += 1) {
      const row = head - offset;
      if (row < 0 || row >= state.height || state.occupied.has(`${row}:${drop.column}`)) continue;
      drawCell(context, state.reference, {
        text: offset === 0 ? "•" : ".",
        color: offset === 0 ? "#afff00" : "#5f8700",
        x: drop.column * state.cellWidth,
        y: row * state.cellHeight,
        bold: offset === 0,
      });
    }
  }
}

function acidRainFrame(context, snapshot, progress, options) {
  const state = snapshot.effectState;
  for (const [index, cell] of snapshot.cells.entries()) {
    const impact = state.impacts.get(index) ?? 0.72;
    if (progress < impact) {
      drawCell(context, cell);
      continue;
    }
    const duration = Math.min(
      0.22 + hash(snapshot.seed, index, 3) * 0.08,
      Math.max(0.01, (1 - impact) / 0.91),
    );
    const local = (progress - impact) / duration;
    const stage = acidStage(local, cell, hash(snapshot.seed, index, 90));
    if (stage) drawCell(context, cell, stage);
  }
  drawAcidRain(context, snapshot, progress, options.streak_length);
}

function flameFrame(context, snapshot, progress) {
  for (const [index, cell] of snapshot.cells.entries()) {
    const ignition = hash(snapshot.seed, index, 1) * 0.16;
    const burnout = 0.62 + hash(snapshot.seed, index, 2) * 0.38;
    const local = (progress - ignition) / Math.max(0.01, burnout - ignition);
    if (local < 0.1) drawCell(context, cell);
    else if (local < 0.27) drawCell(context, cell, { color: "#ffd700", bold: true });
    else if (local < 0.43) drawCell(context, cell, { color: "#ff8700", bold: true });
    else if (local < 0.59) drawCell(context, cell, { color: "#d70000", bold: true });
    else if (local < 0.7) drawCell(context, cell, { color: "#5f0000" });
    else if (local < 0.98) {
      const smoke = Math.min(1, (local - 0.7) / 0.3);
      const lift = smoke * cell.height * (1 + Math.floor(hash(snapshot.seed, index, 3) * 4));
      const sway = Math.sin(progress * 28 + index * 0.37) * smoke * cell.width * 1.5;
      const text = local < 0.82 ? cell.text.toLocaleLowerCase() : local < 0.92 ? "*" : ":";
      drawCell(context, cell, {
        text,
        color: local < 0.82 ? "#bcbcbc" : "#626262",
        x: cell.x + sway,
        y: cell.y - lift,
      });
    }
  }
}

function sandstormFrame(context, snapshot, progress, options) {
  const direction = options.direction === "right-to-left" ? -1 : 1;
  for (const [index, cell] of snapshot.cells.entries()) {
    const windward = direction > 0 ? cell.x / snapshot.width : 1 - cell.x / snapshot.width;
    const activation = 0.03 + windward * 0.18 + hash(snapshot.seed, index, 1) * 0.11;
    const local = Math.min(1, Math.max(0, (progress - activation) / (1 - activation)));
    if (local <= 0) {
      drawCell(context, cell);
      continue;
    }
    if (local >= 0.8 + hash(snapshot.seed, index, 2) * 0.14) continue;
    const travel = local ** 1.6 * (snapshot.width + cell.width * (6 + hash(snapshot.seed, index, 3) * 8));
    const turbulence = Math.sin(local * 15 + hash(snapshot.seed, index, 4) * Math.PI * 2);
    const drift = (turbulence + hash(snapshot.seed, index, 5) - 0.5) * options.gust_strength * local * cell.height;
    const breakup = Math.min(1, local / 0.65);
    const colors = ["#e5c07b", "#c89b5a", "#8b6f47"];
    const glyphs = [".", ":", "·", "*"];
    drawCell(context, cell, {
      text: glyphs[Math.floor(hash(snapshot.seed, index, 6) * glyphs.length) % glyphs.length],
      color: colors[Math.min(colors.length - 1, Math.floor(breakup * colors.length))],
      x: cell.x + direction * travel,
      y: cell.y + drift,
    });
  }
}

function vortexFrame(context, snapshot, progress, options) {
  const centerX = snapshot.width / 2;
  const centerY = snapshot.height / 2;
  const maximum = Math.hypot(centerX, centerY) || 1;
  const direction = options.direction === "counterclockwise" ? -1 : 1;
  for (const cell of snapshot.cells) {
    const x = cell.x + cell.width / 2 - centerX;
    const y = cell.y + cell.height / 2 - centerY;
    const radius = Math.hypot(x, y);
    const activation = 0.58 * radius / maximum;
    const local = Math.min(1, Math.max(0, (progress - activation) / Math.max(0.01, 1 - activation)));
    const eased = local * local * (3 - 2 * local);
    if (eased >= 0.98) continue;
    const angle = Math.atan2(y, x) + direction * Math.PI * 2 * options.turns * eased;
    const collapsedRadius = radius * (1 - eased * eased * (3 - 2 * eased));
    drawCell(context, cell, {
      x: centerX + Math.cos(angle) * collapsedRadius - cell.width / 2,
      y: centerY + Math.sin(angle) * collapsedRadius - cell.height / 2,
    });
  }
}

function filmBurnState(snapshot, options) {
  const minimum = Math.min(options.minimum_holes, options.maximum_holes);
  const maximum = Math.max(options.minimum_holes, options.maximum_holes);
  const count = minimum + Math.floor(hash(snapshot.seed, 0, 210) * (maximum - minimum + 1));
  return {
    holes: Array.from({ length: count }, (_, index) => ({
      x: hash(snapshot.seed, index, 211) * snapshot.width,
      y: hash(snapshot.seed, index, 212) * snapshot.height,
      appearance: index === 0 ? 0 : hash(snapshot.seed, index, 213) * 0.16,
      growth: 0.45 + hash(snapshot.seed, index, 214) * 0.1,
      wobble: hash(snapshot.seed, index, 215) * Math.PI * 2,
    })),
  };
}

function filmBurnFrame(context, snapshot, progress) {
  const maximumRadius = Math.hypot(snapshot.width, snapshot.height) || 1;
  for (const [index, cell] of snapshot.cells.entries()) {
    const centerX = cell.x + cell.width / 2;
    const centerY = cell.y + cell.height / 2;
    let ignition = 1;
    for (const hole of snapshot.effectState.holes) {
      const distance = Math.hypot(centerX - hole.x, centerY - hole.y);
      const angle = Math.atan2(centerY - hole.y, centerX - hole.x);
      const irregularity = 1 + 0.08 * Math.sin(angle * 3 + hole.wobble) + 0.04 * Math.sin(angle * 7 - hole.wobble);
      ignition = Math.min(ignition, hole.appearance + hole.growth * distance * irregularity / maximumRadius);
    }
    const age = progress - ignition;
    if (age < 0) {
      drawCell(context, cell);
      continue;
    }
    const local = age / 0.16;
    if (local >= 1) continue;
    const colors = ["#ff8700", "#af0000", "#5f2f17", "#000000"];
    const stage = Math.min(colors.length - 1, Math.floor(local * colors.length));
    drawCell(context, cell, { color: colors[stage], bold: stage === 0 });
    if (stage === 0 && hash(snapshot.seed, index, Math.floor(progress * 120)) > 0.72) {
      drawCell(context, cell, { text: ".", color: "#ffd700", x: cell.x + cell.width, y: cell.y - cell.height / 2 });
    }
  }
}

function waterFrame(context, snapshot, progress, options) {
  for (const [index, cell] of snapshot.cells.entries()) {
    const release = hash(snapshot.seed, index, 301) * 0.14;
    const local = Math.max(0, (progress - release) / Math.max(0.01, 1 - release));
    if (local <= 0) {
      drawCell(context, cell);
      continue;
    }
    const drain = 0.68 + hash(snapshot.seed, index, 302) * 0.3;
    if (local >= drain) continue;
    const floor = snapshot.height - cell.height;
    const fall = (snapshot.height + cell.height) * local * local * 2.2;
    const rawY = cell.y + fall;
    const bounce = rawY <= floor ? rawY : floor - Math.abs(Math.sin((rawY - floor) / Math.max(1, cell.height) * 0.8)) * cell.height * 2 * (1 - local);
    const slosh = Math.sin(progress * 16 + index * 0.19) * cell.width * 2.5 * options.slosh_strength * local;
    const dynamic = options.color_mode === "dynamic";
    const colors = ["#d7ffff", "#87d7ff", "#5fafff", "#5f87d7", "#5f5faf"];
    drawCell(context, cell, {
      color: dynamic ? colors[Math.min(colors.length - 1, Math.floor(local * colors.length))] : cell.color,
      x: cell.x + slosh,
      y: bounce,
    });
  }
}

function prepareEffectState(snapshot, effect) {
  if (effect.name === "acid_rain") return acidRainState(snapshot, effect.options);
  if (effect.name === "film_burn") return filmBurnState(snapshot, effect.options);
  if (effect.name === "spotlight") return spotlightState(snapshot, effect.options);
  if (effect.name === "water_ripple") return waterRippleState(snapshot);
  if (effect.name === "neon_melt") return meltingState(snapshot, "neon");
  if (effect.name === "wax_melt") return meltingState(snapshot, "wax");
  return null;
}

export function renderScreenClearFrame(context, snapshot, effect, progress) {
  if (progress >= 1) return;
  if (
    snapshot.effectState === null
    && ["acid_rain", "film_burn", "spotlight", "water_ripple", "neon_melt", "wax_melt"].includes(effect.name)
  ) {
    snapshot.effectState = prepareEffectState(snapshot, effect);
  }
  if (effect.name === "doom_fire") doomFireFrame(context, snapshot, progress);
  else if (effect.name === "acid_rain") acidRainFrame(context, snapshot, progress, effect.options);
  else if (effect.name === "film_burn") filmBurnFrame(context, snapshot, progress);
  else if (effect.name === "flame") flameFrame(context, snapshot, progress);
  else if (effect.name === "sandstorm") sandstormFrame(context, snapshot, progress, effect.options);
  else if (effect.name === "spotlight") spotlightFrame(context, snapshot, progress);
  else if (effect.name === "vortex") vortexFrame(context, snapshot, progress, effect.options);
  else if (effect.name === "water") waterFrame(context, snapshot, progress, effect.options);
  else if (["neon_melt", "wax_melt"].includes(effect.name)) meltingFrame(context, snapshot, progress);
  else rippleFrame(context, snapshot, progress);
}

export function animateScreenClear({ canvas, transcript, cells, effect, seed, onFinish }) {
  const rect = screenClearCanvasBox(transcript);
  const context = prepareCanvas(canvas, rect);
  const snapshot = { cells, width: rect.width, height: rect.height, seed, effectState: null };
  snapshot.effectState = prepareEffectState(snapshot, effect);
  const started = performance.now();
  const minimumFrameMs = 1000 / effect.frames_per_second;
  let previousFrame = -Infinity;
  let animationFrame = null;
  let stopped = false;

  canvas.hidden = false;
  renderScreenClearFrame(context, snapshot, effect, 0);
  const finish = () => {
    if (stopped) return;
    stopped = true;
    if (animationFrame !== null) cancelAnimationFrame(animationFrame);
    canvas.hidden = true;
    context.clearRect(0, 0, snapshot.width, snapshot.height);
    onFinish?.();
  };
  const render = (now) => {
    if (stopped) return;
    const elapsed = now - started;
    const progress = Math.min(1, elapsed / effect.duration_ms);
    if (now - previousFrame >= minimumFrameMs || progress >= 1) {
      previousFrame = now;
      context.clearRect(0, 0, snapshot.width, snapshot.height);
      renderScreenClearFrame(context, snapshot, effect, progress);
    }
    if (progress >= 1) finish();
    else animationFrame = requestAnimationFrame(render);
  };
  animationFrame = requestAnimationFrame(render);
  return { cancel: finish };
}
