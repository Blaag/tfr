import assert from "node:assert/strict";
import test from "node:test";

import {
  cursorIsAfter,
  ensureWorldReadCursors,
  parseWorldReadState,
  serializeWorldReadState,
} from "../src/tfr/web/world-read-state.mjs";

test("round trips Gateway-scoped world read cursors", () => {
  const state = { cursor: "90071992547409930", worlds: new Map([["alpha", "12"], ["beta", "34"]]) };
  const serialized = serializeWorldReadState("gateway-one", state);

  assert.deepEqual(parseWorldReadState(serialized, "gateway-one"), state);
  assert.equal(parseWorldReadState(serialized, "gateway-two"), null);
});

test("compares decimal cursors without number precision loss", () => {
  assert.equal(cursorIsAfter("90071992547409931", "90071992547409930"), true);
  assert.equal(cursorIsAfter("90071992547409930", "90071992547409930"), false);
  assert.equal(cursorIsAfter("invalid", "1"), false);
  assert.equal(cursorIsAfter("2", null), false);
});

test("synchronizes visible worlds from the previous observed cursor", () => {
  const state = { cursor: "45", worlds: new Map([["alpha", "40"], ["retired", "30"]]) };

  assert.equal(ensureWorldReadCursors(state, ["alpha", "beta"]), true);
  assert.deepEqual([...state.worlds], [["alpha", "40"], ["beta", "45"]]);
  assert.equal(ensureWorldReadCursors(state, ["alpha", "beta"]), false);
});

test("rejects malformed or unbounded persisted state", () => {
  assert.equal(parseWorldReadState("not json", "gateway"), null);
  assert.equal(parseWorldReadState(JSON.stringify({
    version: 1,
    gateway_id: "gateway",
    cursor: "1",
    worlds: [["alpha", "1"], ["alpha", "2"]],
  }), "gateway"), null);
  assert.equal(parseWorldReadState(JSON.stringify({
    version: 1,
    gateway_id: "gateway",
    cursor: "1",
    worlds: Array.from({ length: 1001 }, (_, index) => [`world-${index}`, "1"]),
  }), "gateway"), null);
  assert.equal(serializeWorldReadState("gateway", {
    cursor: "1",
    worlds: new Map([["alpha", "bad"]]),
  }), null);
});
