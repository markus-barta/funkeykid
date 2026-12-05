// Behaviour of the scene that a still picture cannot show (FUNK-102; ported from pixdcon's tests of the scene at
// 92f8a95). Runs in the pinned pixdcon2 image: python3 scripts/scene_goldens.py
import assert from "node:assert/strict";
import test from "node:test";
import kid from "/data/scenes/funkeykid/funkeykid.js";

const DISPLAY = "home/hsb1/funkeykid/display";
const INFO = "home/hsb1/funkeykid/keyboard-info";
const LIVE = { online: true, connected: true, exclusive: true, battery_level: 80, battery_low: false, heartbeat_s: 10 };
const T0 = Date.parse("2026-11-24T20:00:00Z");

/** One scene instance with a frozen clock, a fake device and its MQTT handlers. */
async function scene(t, settings = {}) {
  let now = T0;
  t.mock.method(Date, "now", () => now);
  const handlers = new Map();
  const quiet = () => {};
  const context = {
    settings: { all: () => settings, subscribe: () => quiet },
    logger: { debug: quiet, info: quiet, warn: quiet, error: quiet },
    mqtt: { subscribe: (topic, fn) => handlers.set(topic, fn), unsubscribeAll: () => handlers.clear() },
  };
  const s = Object.create(kid);
  await s.init(context);
  const device = {
    buf: new Uint8Array(64 * 64 * 3), texts: [], brightness: [],
    async push() {}, async clear() { this.buf.fill(0); }, async setBrightness(v) { this.brightness.push(v); },
    _setPixel(x, y, r, g, b) { if (x >= 0 && x < 64 && y >= 0 && y < 64) this.buf.set([r, g, b], (y * 64 + x) * 3); },
    async drawTextRgbaAligned(...args) { this.texts.push(JSON.stringify(args)); },
  };
  const send = (topic, body) => handlers.get(topic)(typeof body === "string" ? body : JSON.stringify(body));
  return {
    s, context, handlers, device,
    advance: (ms) => { now += ms; },
    state: () => s._keyboardState(Date.now()),
    info: (body = {}) => send(INFO, { ...LIVE, ...body }),
    raw: send,
    key: (body) => send(DISPLAY, body),
    render: () => s.render(device),
    frame: async () => { device.texts.length = 0; await s.render(device); return { buf: device.buf.slice(), texts: [...device.texts] }; },
    at: (x, y) => [...device.buf.slice((y * 64 + x) * 3, (y * 64 + x) * 3 + 3)],
  };
}

test("three missed beats expire the status; malformed messages do not refresh it; recovery wakes", async (t) => {
  const f = await scene(t);
  await f.info({ heartbeat_s: 2 });
  f.advance(5999);
  assert.equal(f.state(), "ready");
  for (const bad of ["{", "null", "[]", "{}", '{"online":true,"connected":"false"}', '{"online":true,"connected":true,"exclusive":"yes"}']) await f.raw(INFO, bad);
  f.advance(1);
  assert.equal(f.state(), "offline");
  await f.info({ heartbeat_s: 2 });
  assert.equal(f.state(), "waking");
  f.advance(2600);
  await f.info({ heartbeat_s: 2 });
  f.advance(5999);
  assert.equal(f.state(), "ready");
  f.advance(1);
  assert.equal(f.state(), "offline");
});

test("the first snapshot is no wake-up, heartbeats do not restart it, unsafe ends it", async (t) => {
  const f = await scene(t);
  await f.info();
  assert.equal(f.state(), "ready");
  await f.info({ connected: false });
  assert.equal(f.state(), "searching");
  await f.info();
  f.advance(2599);
  await f.info();
  assert.equal(f.state(), "waking");
  f.advance(1);
  assert.equal(f.state(), "ready");
  await f.info({ connected: false });
  await f.info();
  await f.info({ exclusive: false });
  assert.equal(f.state(), "unsafe");
  await f.info();
  assert.equal(f.state(), "ready");
});

test("the animation follows the time, not the number of frames", async (t) => {
  const f = await scene(t);
  for (const [name, body, wait] of [["searching", { connected: false }, 450], ["waking", {}, 900], ["ready", {}, 4000],
    ["lowbat", { battery_low: true }, 300], ["unsafe", { exclusive: false }, 800], ["offline", { online: false }, 900]]) {
    await f.info(body);
    f.advance(wait);
    assert.equal(f.state(), name);
    const first = await f.frame();
    for (let i = 0; i < 4; i += 1) assert.deepEqual(await f.frame(), first, name);
  }
});

test("an unusable heartbeat falls back to 10 s", async (t) => {
  for (const beat of [0, -1, "10", null, 1e308]) {
    const f = await scene(t);
    await f.info({ heartbeat_s: beat });
    f.advance(29999);
    assert.equal(f.state(), "ready", String(beat));
    f.advance(1);
    assert.equal(f.state(), "offline", String(beat));
    t.mock.restoreAll();
  }
});

test("unsafe outranks low battery; the producer's flag decides, not the level; last-will is offline at once", async (t) => {
  const f = await scene(t);
  await f.info({ battery_level: 0, battery_low: false });
  assert.equal(f.state(), "ready");
  await f.info({ battery_level: 80, battery_low: true });
  assert.equal(f.state(), "lowbat");
  await f.info({ battery_level: null, battery_low: true });             // the flag counts without a level; no icon
  assert.equal(f.state(), "lowbat");
  await f.render();
  assert.deepEqual(f.at(52, 1), [0, 0, 0]);
  await f.info({ battery_low: true });
  await f.render();
  assert.notDeepEqual(f.at(52, 1), [0, 0, 0]);
  await f.info({ exclusive: false, battery_low: true });
  assert.equal(f.state(), "unsafe");
  await f.info({ exclusive: undefined });
  assert.equal(f.state(), "unsafe");
  await f.info({ online: false, connected: false, exclusive: false, battery_level: null });
  assert.equal(f.state(), "offline");
});

test("odd payloads change nothing; a key press after them does", async (t) => {
  const f = await scene(t);
  await f.info();
  await f.key({ letter: "A", word: "Affe", color: "#FFCC00" });
  for (const bad of ['{"letter":"B","word":123}', '{"letter":7}', "null", "[]", "{", '{"bar":true,"bars_filled":"2"}', '{"bar":true,"bars_filled":1e999}']) await f.raw(DISPLAY, bad);
  assert.equal(f.s._currentLetter, "A");
  assert.equal(f.s._currentWord, "Affe");
  assert.equal(f.s._volumeBar, null);
  assert.equal(await f.render(), 200);
  await f.key({ letter: "B", word: "Biene" });
  assert.equal(f.s._currentLetter, "B");
});

test("volume totals: valid ones keep their geometry, others become 10, a bad fill keeps the last overlay", async (t) => {
  const f = await scene(t);
  await f.key({ letter: "A", word: "Affe", color: "#FFCC00" });
  for (const total of [1, 10, 64]) {
    await f.key({ bar: true, bars_total: total, bars_filled: total });
    assert.deepEqual([f.s._volumeBar.bars_total, f.s._volumeBar.bars_filled], [total, total]);
  }
  for (const total of ["0", "-1", "1.5", "65", '"10"', "null", "1e999"]) {
    await f.raw(DISPLAY, `{"bar":true,"bars_total":${total},"bars_filled":6,"percent":60}`);
    assert.deepEqual([f.s._volumeBar.bars_total, f.s._volumeBar.bars_filled], [10, 6], total);
    assert.equal(await f.render(), 60);
  }
  await f.key({ bar: true, bars_filled: 4, percent: 40 });                // no total at all
  assert.deepEqual([f.s._volumeBar.bars_total, f.s._volumeBar.bars_filled], [10, 4]);
  await f.raw(DISPLAY, '{"bar":true,"bars_total":1e999,"bars_filled":20}');
  assert.equal(f.s._volumeBar.bars_filled, 10);
  await f.raw(DISPLAY, '{"bar":true,"bars_total":0}');
  assert.equal(f.s._volumeBar.bars_filled, 0);
  const last = f.s._volumeBar;
  await f.raw(DISPLAY, '{"bar":true,"bars_total":0,"bars_filled":"2"}');
  assert.equal(f.s._volumeBar, last);
  assert.deepEqual([f.s._currentLetter, f.s._currentWord], ["A", "Affe"]);
  await f.key({ bar: true, bars_total: 1, bars_filled: 1, percent: 100 });   // one segment: no division by zero
  assert.equal(await f.render(), 60);
  assert.deepEqual(f.at(27, 10), [40, 220, 40]);
});

test("every warning covers the key, and the key, its colour and the idle picture come back unchanged", async (t) => {
  const f = await scene(t, { idle_timeout_ms: 5000 });
  await f.info();
  await f.key({ letter: "A", word: "Affe", image: "a_affe.png", color: "#FF8800" });
  const active = await f.frame();
  assert.ok(active.texts.some((c) => c.toLowerCase().includes("affe")), "the caption is drawn");
  assert.deepEqual(f.device.brightness, [100]);
  for (const warning of [{ connected: false }, { exclusive: false }, { online: false }]) {
    await f.info(warning);
    const shown = await f.frame();
    assert.deepEqual(shown, { buf: new Uint8Array(f.s._startPixels), texts: [] }, JSON.stringify(warning));
    assert.notDeepEqual(shown, active);
    await f.info();
    assert.deepEqual(await f.frame(), active, JSON.stringify(warning));
  }
  await f.key({ bar: true, percent: 70, bars_total: 10, bars_filled: 7 });
  assert.notDeepEqual(await f.frame(), active);
  f.advance(1500);
  assert.deepEqual(await f.frame(), active);
  f.advance(6000);
  const idle = await f.frame();
  assert.notDeepEqual(idle, active);
  await f.info({ online: false });
  assert.deepEqual(await f.frame(), { buf: new Uint8Array(f.s._startPixels), texts: [] });
  await f.info();
  assert.deepEqual(await f.frame(), idle);
  assert.deepEqual(f.device.brightness, [100], "brightness is set once");
});

test("a letter without a glyph shows its base letter, also from decomposed text", async (t) => {
  const f = await scene(t);
  for (const [sent, shown] of [["É", "E"], ["E\u0301", "E"], ["A\u0308", "Ä"], ["ß", "ß"]]) {
    await f.key({ letter: sent, word: "x" });
    assert.equal(f.s._currentLetter, shown, sent);
  }
});

test("a battery at 0 % is known and drawn amber without the producer's low flag", async (t) => {
  const f = await scene(t);
  await f.info({ battery_level: 0, battery_low: false });
  assert.equal(await f.render(), 60);
  assert.deepEqual(f.at(53, 2), [255, 180, 40]);
  await f.info({ battery_level: 80, battery_low: true });
  await f.render();
  assert.deepEqual(f.at(53, 2), [255, 60, 50]);
});

test("frame rates: key 200 ms, volume 60, idle picture 1000, start screen 60; volume and status return to the key", async (t) => {
  const f = await scene(t, { idle_timeout_ms: 5000 });
  assert.equal(await f.render(), 60);                                   // no status yet: start screen
  await f.info();
  await f.key({ letter: "A", word: "Affe", image: "a_affe.png", color: "#FF8800" });
  assert.equal(await f.render(), 200);
  await f.info({ connected: false });
  assert.equal(await f.render(), 60);
  await f.key({ bar: true, percent: 70, bars_total: 10, bars_filled: 7 });
  assert.equal(await f.render(), 60);
  assert.equal(f.s._currentLetter, "A");
  f.advance(1500);                                                      // the overlay ends: the warning is back, not the key
  assert.equal(await f.render(), 60);
  assert.deepEqual(await f.frame(), { buf: new Uint8Array(f.s._startPixels), texts: [] });
  await f.info();
  assert.equal(await f.render(), 200);
  f.advance(6000);
  assert.equal(await f.render(), 1000);
});

test("the volume overlay beats the searching screen for its 1.5 s, by its pixels and texts (FUNK-103 M1)", async (t) => {
  const f = await scene(t);
  await f.info({ connected: false });
  assert.equal(f.state(), "searching");
  const searching = await f.frame();
  await f.key({ bar: true, percent: 70, bars_total: 10, bars_filled: 7 });
  const overlay = await f.frame();
  assert.ok(overlay.texts.some((x) => x.includes('"volume"')), overlay.texts.join(" "));
  assert.notDeepEqual(overlay.buf, searching.buf);
  f.advance(1500);
  assert.deepEqual((await f.frame()).texts, []);                         // back to the searching screen
});

test("the not-exclusive warning is never hidden by volume messages, however often they come (FUNK-103 L2)", async (t) => {
  const f = await scene(t);
  const shown = [];
  const start = f.s._renderStart;
  f.s._renderStart = function (device, now, state) { shown.push(state); return start.call(this, device, now, state); };
  await f.info({ exclusive: false });
  assert.equal(f.state(), "unsafe");
  for (let i = 0; i < 12; i++) {                                         // a volume press every second for 12 s
    await f.key({ bar: true, percent: 50 + i, bars_total: 10, bars_filled: 5 });
    shown.length = 0;
    assert.equal(await f.render(), 60);
    const fr = await f.frame();
    assert.deepEqual(shown, ["unsafe", "unsafe"], `press ${i}`);       // the warning itself, not another screen
    assert.deepEqual(fr, { buf: new Uint8Array(f.s._startPixels), texts: [] }, `press ${i}`);
    f.advance(1000);
  }
  // exclusive again, 1000 ms after the last press (61 %): its overlay shows for the rest of its 1.5 s, kept, not lost
  await f.info();
  const back = await f.frame();
  assert.ok(back.texts.some((x) => x.includes('"61%"')), back.texts.join(" "));
  f.advance(500);
  assert.ok(!(await f.frame()).texts.some((x) => x.includes('"volume"')));
});

test("a slow picture never overwrites a newer message nor revives a destroyed scene", async (t) => {
  const f = await scene(t);
  const slow = f.key({ letter: "A", word: "Affe", image: "missing-race-test.png" });
  await f.key({ letter: "B", word: "Biene", color: "#FFCC00" });
  await slow;
  assert.equal(f.s._currentLetter, "B");
  const pending = f.key({ letter: "C", word: "Clown", image: "missing-destroy-test.png" });
  await f.s.destroy(f.context);
  await pending;
  assert.equal(f.s._currentLetter, null);
  assert.equal(f.s._lastKeypressAt, 0);
});

test("two displays share nothing", async (t) => {
  const a = await scene(t), b = await scene(t);
  assert.notEqual(a.s._bgImages, b.s._bgImages);
  await a.info();
  await a.key({ letter: "A", word: "Affe" });
  assert.equal(a.state(), "ready");
  assert.equal(b.state(), "offline");
  assert.equal(b.s._currentLetter, null);
});

test("destroy unsubscribes", async (t) => {
  const f = await scene(t);
  assert.deepEqual([...f.handlers.keys()].sort(), [DISPLAY, INFO]);
  await f.s.destroy(f.context);
  assert.equal(f.handlers.size, 0);
});
