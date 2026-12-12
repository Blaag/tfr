import assert from "node:assert/strict";
import test from "node:test";

import {
  eventsAfterClearCutoff,
  isRestoreSwipe,
  renderScreenClearFrame,
  screenClearCanvasBox,
  selectScreenClearEffect,
  validatedScreenClearConfig,
} from "../src/tfr/web/screen-clear.mjs";

test("screen clear canvas uses transcript-local viewport coordinates", () => {
  assert.deepEqual(
    screenClearCanvasBox({
      scrollLeft: 7,
      scrollTop: 213,
      getBoundingClientRect: () => ({ left: 40, top: 180, width: 320, height: 280 }),
    }),
    { left: 0, top: 0, width: 320, height: 280 },
  );
});

test("screen clear configuration accepts only supported portable effects", () => {
  assert.deepEqual(
    validatedScreenClearConfig({
      mode: "locked",
      effect: "doom_fire",
      effects: [
        { name: "doom_fire", duration_ms: 3200, frames_per_second: 24 },
        { name: "arbitrary_javascript", duration_ms: 1, frames_per_second: 1000 },
      ],
    }),
    {
      mode: "locked",
      effect: "doom_fire",
      effects: [{ name: "doom_fire", duration_ms: 3200, frames_per_second: 24, options: {} }],
    },
  );
});

test("all bundled portable screen clear effects are accepted", () => {
  const names = [
    "water_ripple",
    "doom_fire",
    "acid_rain",
    "film_burn",
    "flame",
    "sandstorm",
    "spotlight",
    "vortex",
    "water",
    "neon_melt",
    "wax_melt",
  ];

  const config = validatedScreenClearConfig({
    effects: names.map((name) => ({ name, duration_ms: 1000, frames_per_second: 24 })),
  });

  assert.deepEqual(config.effects.map((effect) => effect.name), names);
});

test("each portable effect renders a bounded intermediate frame and an empty final frame", () => {
  const config = validatedScreenClearConfig(null);
  const cells = [
    {
      text: "A",
      x: 20,
      y: 30,
      width: 10,
      height: 18,
      color: "#ffffff",
      fontFamily: "monospace",
      fontSize: "14px",
      fontStyle: "normal",
      fontWeight: "400",
    },
    {
      text: "界",
      x: 40,
      y: 70,
      width: 20,
      height: 18,
      color: "#87d7ff",
      fontFamily: "monospace",
      fontSize: "14px",
      fontStyle: "normal",
      fontWeight: "700",
    },
  ];

  for (const effect of config.effects) {
    const calls = [];
    const context = {
      fillStyle: "",
      font: "",
      fillText: (...arguments_) => calls.push(arguments_),
    };
    const snapshot = { cells, width: 120, height: 100, seed: 7, effectState: null };
    renderScreenClearFrame(context, snapshot, effect, 0.08);
    assert.ok(calls.length > 0, `${effect.name} renders an intermediate frame`);
    assert.ok(calls.length < 100, `${effect.name} keeps frame work bounded`);
    calls.length = 0;
    renderScreenClearFrame(context, snapshot, effect, 1);
    assert.equal(calls.length, 0, `${effect.name} finishes empty`);
  }
});

test("spotlight validates its count and renders full and feathered light", () => {
  const [effect] = validatedScreenClearConfig({
    effects: [{
      name: "spotlight",
      duration_ms: 3600,
      frames_per_second: 24,
      options: { spotlight_count: 99 },
    }],
  }).effects;
  assert.equal(effect.options.spotlight_count, 5);

  const cells = [];
  for (let y = 0; y < 100; y += 10) {
    for (let x = 0; x < 160; x += 10) {
      cells.push({
        text: "X",
        x,
        y,
        width: 10,
        height: 10,
        color: "#ffffff",
        fontFamily: "monospace",
        fontSize: "10px",
        fontStyle: "normal",
        fontWeight: "400",
      });
    }
  }
  const opacities = [];
  const context = {
    fillStyle: "",
    font: "",
    globalAlpha: 1,
    fillText: () => opacities.push(context.globalAlpha),
  };
  const snapshot = { cells, width: 160, height: 100, seed: 7, effectState: null };
  for (const progress of [0.3, 0.4, 0.5, 0.6, 0.7]) {
    renderScreenClearFrame(context, snapshot, effect, progress);
  }

  assert.ok(opacities.some((opacity) => opacity === 1));
  assert.ok(opacities.some((opacity) => opacity > 0 && opacity < 1));
});

test("acid rain uses sparse viewport drops and impact diffusion", () => {
  const [effect] = validatedScreenClearConfig({
    effects: [{
      name: "acid_rain",
      duration_ms: 3000,
      frames_per_second: 24,
      options: { density: 1, streak_length: 12 },
    }],
  }).effects;
  const cells = Array.from({ length: 20 }, (_, column) => ({
    text: "X",
    x: column * 10,
    y: 80,
    width: 10,
    height: 10,
    color: "#ffffff",
    fontFamily: "monospace",
    fontSize: "10px",
    fontStyle: "normal",
    fontWeight: "400",
  }));

  function frames() {
    const snapshot = { cells, width: 200, height: 100, seed: 7, effectState: null };
    return [0.1, 0.2, 0.3, 0.4, 0.5, 0.6].map((progress) => {
      const calls = [];
      const context = {
        fillStyle: "",
        font: "",
        fillText: (...arguments_) => calls.push(arguments_),
      };
      renderScreenClearFrame(context, snapshot, effect, progress);
      return calls;
    });
  }

  const first = frames();
  const second = frames();
  const glyphs = first.flat().map(([text]) => text);
  assert.deepEqual(first, second, "the seeded schedule is deterministic");
  assert.ok(glyphs.includes("•"), "compact drops spawn within the viewport");
  assert.ok(!glyphs.includes("│"), "the old full-height streak is retired");
  assert.ok(first.every((calls) => calls.filter(([text]) => ["•", "."].includes(text)).length <= 14));
  assert.ok(first.some((calls) => {
    const texts = calls.map(([text]) => text);
    return texts.includes("X") && texts.some((text) => ["x", "#", "%", "*", ":", "."].includes(text));
  }), "corrosion diffuses while unaffected text remains visible");
});

test("zero-density acid rain still clears without drawing drops", () => {
  const [effect] = validatedScreenClearConfig({
    effects: [{
      name: "acid_rain",
      duration_ms: 3000,
      frames_per_second: 24,
      options: { density: 0, streak_length: 4 },
    }],
  }).effects;
  const cells = [{
    text: "X",
    x: 10,
    y: 10,
    width: 10,
    height: 10,
    color: "#ffffff",
    fontFamily: "monospace",
    fontSize: "10px",
    fontStyle: "normal",
    fontWeight: "400",
  }];
  const calls = [];
  const context = { fillStyle: "", font: "", fillText: (...arguments_) => calls.push(arguments_) };
  const snapshot = { cells, width: 100, height: 100, seed: 7, effectState: null };

  renderScreenClearFrame(context, snapshot, effect, 0.15);

  assert.ok(calls.length > 0);
  assert.ok(calls.every(([text]) => text !== "•"));
});

test("water ripple renders an irregular crest, backwash, and seeded spray", () => {
  const effect = validatedScreenClearConfig(null).effects.find(({ name }) => name === "water_ripple");
  const cells = Array.from({ length: 24 }, (_, index) => ({
    text: "X",
    x: (index % 8) * 12,
    y: Math.floor(index / 8) * 18,
    width: 10,
    height: 16,
    color: "#ffffff",
    fontFamily: "monospace",
    fontSize: "14px",
    fontStyle: "normal",
    fontWeight: "400",
  }));
  const snapshot = { cells, width: 120, height: 80, seed: 31, effectState: null };
  const calls = [];
  const context = { fillStyle: "", font: "", fillText: (...arguments_) => calls.push(arguments_) };

  for (const progress of [0.08, 0.16, 0.24, 0.34]) {
    renderScreenClearFrame(context, snapshot, effect, progress);
  }

  assert.ok(calls.some(([text]) => ["•", "°", "·"].includes(text)), "spray is visible");
  assert.ok(calls.some(([text]) => text === "≈"), "the crest distorts glyphs");
  assert.ok(new Set(calls.map(([, x, y]) => `${x}:${y}`)).size > cells.length, "cells are displaced");
});

test("neon and wax melts use distinct bounded liquefaction", () => {
  const effects = validatedScreenClearConfig(null).effects;
  const cell = {
    text: "M",
    x: 20,
    y: 20,
    width: 10,
    height: 18,
    color: "#ffffff",
    fontFamily: "monospace",
    fontSize: "14px",
    fontStyle: "normal",
    fontWeight: "400",
  };
  const frames = (name) => {
    const calls = [];
    const context = { fillStyle: "", font: "", fillText: (...arguments_) => calls.push([context.fillStyle, ...arguments_]) };
    const snapshot = { cells: [cell], width: 100, height: 100, seed: 17, effectState: null };
    for (const progress of [0.2, 0.4, 0.6, 0.8]) {
      renderScreenClearFrame(context, snapshot, effects.find((effect) => effect.name === name), progress);
    }
    return calls;
  };

  const neon = frames("neon_melt");
  const wax = frames("wax_melt");
  assert.notDeepEqual(neon, wax);
  assert.ok(neon.some(([color]) => ["#5fffff", "#ff5fff", "#5f00af"].includes(color)));
  assert.ok(wax.some(([color]) => ["#ffd75f", "#ff8700", "#875f00"].includes(color)));
});

test("cycle selection advances without repeating the previous effect", () => {
  const first = selectScreenClearEffect(null);
  const second = selectScreenClearEffect(null, first.name);

  assert.equal(first.name, "water_ripple");
  assert.equal(second.name, "doom_fire");
});

test("random selection avoids an immediate repeat when alternatives exist", () => {
  const selected = selectScreenClearEffect({ mode: "random" }, "water_ripple", () => 0);

  assert.equal(selected.name, "doom_fire");
});

test("clear cutoff hides old events without deleting them", () => {
  const oldEvent = { cursor: "9007199254740992" };
  const cutoff = { cursor: "9007199254740993" };
  const newEvent = { cursor: "9007199254740994" };
  const events = [oldEvent, cutoff, newEvent];

  assert.deepEqual(eventsAfterClearCutoff(events, cutoff.cursor), [newEvent]);
  assert.deepEqual(eventsAfterClearCutoff([oldEvent, newEvent], cutoff.cursor), [newEvent]);
  assert.equal(eventsAfterClearCutoff(events, null), events);
});

test("restore requires a deliberate downward swipe at the top", () => {
  const start = { x: 100, y: 100, time: 0 };

  assert.equal(isRestoreSwipe(start, { x: 105, y: 190, time: 400 }, true), true);
  assert.equal(isRestoreSwipe(start, { x: 105, y: 190, time: 400 }, false), false);
  assert.equal(isRestoreSwipe(start, { x: 190, y: 180, time: 400 }, true), false);
});
