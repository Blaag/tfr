const MAX_CURSOR_DIGITS = 100;
const MAX_GATEWAY_ID_LENGTH = 100;
const MAX_WORLD_LENGTH = 200;
const MAX_WORLDS = 1000;

function decimalCursor(value) {
  return typeof value === "string"
    && value.length > 0
    && value.length <= MAX_CURSOR_DIGITS
    && /^\d+$/.test(value)
    ? BigInt(value)
    : null;
}

function validName(value, maximum) {
  return typeof value === "string" && value.length > 0 && value.length <= maximum;
}

export function cursorIsAfter(candidate, baseline) {
  const candidateValue = decimalCursor(candidate);
  const baselineValue = decimalCursor(baseline);
  return candidateValue !== null && baselineValue !== null && candidateValue > baselineValue;
}

export function parseWorldReadState(raw, gatewayId) {
  if (!validName(gatewayId, MAX_GATEWAY_ID_LENGTH) || typeof raw !== "string") return null;
  try {
    const value = JSON.parse(raw);
    if (
      !value
      || value.version !== 1
      || value.gateway_id !== gatewayId
      || decimalCursor(value.cursor) === null
      || !Array.isArray(value.worlds)
      || value.worlds.length > MAX_WORLDS
    ) return null;
    const worlds = new Map();
    for (const entry of value.worlds) {
      if (
        !Array.isArray(entry)
        || entry.length !== 2
        || !validName(entry[0], MAX_WORLD_LENGTH)
        || decimalCursor(entry[1]) === null
        || worlds.has(entry[0])
      ) return null;
      worlds.set(entry[0], entry[1]);
    }
    return { cursor: value.cursor, worlds };
  } catch {
    return null;
  }
}

export function serializeWorldReadState(gatewayId, state) {
  if (
    !validName(gatewayId, MAX_GATEWAY_ID_LENGTH)
    || !state
    || decimalCursor(state.cursor) === null
    || !(state.worlds instanceof Map)
    || state.worlds.size > MAX_WORLDS
  ) return null;
  const worlds = [];
  for (const [world, cursor] of state.worlds) {
    if (!validName(world, MAX_WORLD_LENGTH) || decimalCursor(cursor) === null) return null;
    worlds.push([world, cursor]);
  }
  return JSON.stringify({ version: 1, gateway_id: gatewayId, cursor: state.cursor, worlds });
}

export function ensureWorldReadCursors(state, worlds) {
  if (!state || !(state.worlds instanceof Map) || decimalCursor(state.cursor) === null) return false;
  const visible = new Set(
    worlds.slice(0, MAX_WORLDS).filter((world) => validName(world, MAX_WORLD_LENGTH)),
  );
  let changed = false;
  for (const world of state.worlds.keys()) {
    if (visible.has(world)) continue;
    state.worlds.delete(world);
    changed = true;
  }
  for (const world of visible) {
    if (state.worlds.has(world)) continue;
    state.worlds.set(world, state.cursor);
    changed = true;
  }
  return changed;
}
