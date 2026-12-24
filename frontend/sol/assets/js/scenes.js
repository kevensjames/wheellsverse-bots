// MySol — scenes.js
// What the 3D stage shows. Every scene is plain arithmetic on time, so it can be
// scrubbed, paused, or run in Node with a fake `out` (tests/sol-frontend/site-3d.test.mjs).
//
// What the circle says, on purpose: coins go from each person STRAIGHT to the
// person whose month it is. They never pass through the dial in the middle.
// The dial is MySol: it only counts the payments (one tick each).

const TAU = Math.PI * 2;
export const LIME = '#C6F432';
export const clamp = (x, a = 0, b = 1) => Math.min(b, Math.max(a, x));
export const lerp = (a, b, t) => a + (b - a) * t;
export const smooth = (t) => { t = clamp(t); return t * t * (3 - 2 * t); };
export const pop = (t) => { t = clamp(t); const c = 1.5; return 1 + (c + 1) * (t - 1) ** 3 + c * (t - 1) ** 2; };
const linear = (h) => [1, 3, 5].map((i) => Math.pow(parseInt(h.slice(i, i + 2), 16) / 255, 2.2));
const mix = (a, b, t) => [lerp(a[0], b[0], t), lerp(a[1], b[1], t), lerp(a[2], b[2], t)];

export const PALETTES = {
  noir: { person: '#EDEDF0', table: '#2A2A2F', dial: '#0E0E10', tick: '#3C3C42', coin: '#FFFFFF', ink: '#B4B4BA', inkPaid: '#C6F432' },
  blanc: { person: '#1A1A1D', table: '#E9E9EC', dial: '#111113', tick: '#46464C', coin: '#1A1A1D', ink: '#5C5C61', inkPaid: '#0B0B0C' },
};
export const TICK = 20;                     // ink cell of the tick mark (0-19 are the numbers 1-20)
export const LABELS = [...Array.from({ length: 20 }, (_, i) => String(i + 1)), '✓'];

// ── the circle ──────────────────────────────────────────────────────────────
export const MONTH = 4.2;                   // seconds for one month
export const FINALE = 3.2;                  // everyone has had the pot
export const RING = 3.14, PLACE = 2.04, TABLE = 2.62, TOP = 0.19;
const COIN = 0.27, COIN_H = 0.24 * COIN, POT = 0.37, DIAL = 1.02;
const LEAVE = 0.05, SPREAD = 0.2, FLY = 0.2;                       // when coins set off, over how long, and flight time
export const CIRCLE_VIEW = { azimuth: 0, elevation: 0.66, width: 8.1, height: 6.2, target: [0, 0.15, 0] };

export const loopLength = (n) => n * MONTH + FINALE;
// Which month a moment falls in (1-based), and how far through it is.
export function monthAt(t, n) {
  const L = loopLength(n), x = ((t % L) + L) % L, m = Math.floor(x / MONTH);
  return m >= n ? { month: n, u: 1, done: true, f: (x - n * MONTH) / FINALE } : { month: m + 1, u: x / MONTH - m, done: false, f: 0 };
}
const flight = (u, i, n) => clamp((u - LEAVE - i / n * SPREAD) / FLY);

// s: { n: people on screen (may be mid-change, e.g. 7.4), people, you (1-based),
//      turn: how far the table has been turned, palette, appear(i) 0..1, table 0..1, still }
export function drawCircle(t, out, view, s) {
  const P = PALETTES[s.palette], { month, u, done, f } = monthAt(t, s.people), N = s.people;
  const lime = linear(LIME), plain = linear(P.coin), grow = s.table == null ? 1 : s.table, face = [0, view.azimuth, 0];
  const at = (i, r) => { const a = i / s.n * TAU + s.turn; return [Math.sin(a) * r, Math.cos(a) * r, a]; };
  const count = Math.ceil(s.n - 1e-6), [tx, tz] = at(month - 1, PLACE), money = !s.still;

  if (grow > 0.01) {
    out.add('table', [0, 0, 0], [TABLE * grow, TOP / 0.075, TABLE * grow], P.table, 0.85);
    out.add('disc', [0, TOP, 0], [DIAL * grow, 1.6, DIAL * grow], P.dial, 1);
    const long = 0.15 * grow, wide = Math.min(0.12, 1.7 / Math.max(6, s.n)) * grow, high = TOP + 0.03;
    for (let i = 0; i < count; i++) {
      const here = clamp(s.n - i), [x, z, a] = at(i, 0.8 * grow), on = money && (done || (flight(u, i, N) >= 1 && u < 0.985));
      const bump = on && !done ? 1 + 0.5 * (1 - smooth((u - LEAVE - i / N * SPREAD - FLY) / 0.05)) : 1;
      out.add('chip', [x, high, z], [wide * here * bump, 0.5, long * 1.25 * here * bump], on ? LIME : P.tick, 0.5, [0, a, 0]);
    }
    if (grow > 0.95 && money) out.label(month - 1, [0, high + 0.012, 0], 0.4, done ? LIME : '#FFFFFF', face);
  }

  for (let i = 0; i < count; i++) {
    const here = clamp(s.n - i) * (s.appear ? s.appear(i) : 1); if (here <= 0.01) continue;
    const [x, z, a] = at(i, RING), [px, pz] = at(i, PLACE), [lx, lz] = at(i, 1.42);
    const you = i + 1 === s.you, paid = money && (done || i + 1 < month), now = money && !done && i + 1 === month;
    let y = (1 - smooth(here)) * 1.6;
    if (now) y += 0.42 * Math.abs(Math.sin(clamp((u - 0.62) / 0.2) * TAU));
    if (money && done) y += 0.5 * Math.sin(clamp(f * 3.2 - i / N * 1.2) * Math.PI);
    out.add('person', [x, y, z], 1.12 * pop(here), you ? LIME : P.person, 0.55, [0, a, 0]);
    if (here > 0.9 && grow > 0.95) out.label(i, [lx, TOP + 0.006, lz], 0.17, paid || (now && u > 0.6) ? P.inkPaid : P.ink, face);
    if (!money) continue;

    // the pot they already had stays at their place
    if (paid) { const k = done ? 1 - smooth((f - 0.8) / 0.18) : 1; if (k > 0.01) out.add('coin', [px, TOP, pz], [POT * k, POT, POT * k], LIME, 0.75); }
    if (done || here <= 0.9) continue;

    // this month's payment: from their place straight to the person whose month it is
    const go = flight(u, i, N), born = pop(u / 0.04), e = smooth(go), base = TOP + (paid ? 0.24 * POT : 0);
    const squash = smooth((u - 0.68) / 0.1), lift = i * COIN_H * (1 - squash);
    if (go < 1) out.add('coin', [lerp(px, tx, e), lerp(base, TOP + lift, e) + 1.25 * Math.sin(Math.PI * go) * (i + 1 === month ? 0.35 : 1), lerp(pz, tz, e)], COIN * born, plain, 0.6, go > 0 ? [go * TAU, a, 0] : null);
    else if (squash < 1 || i === 0) out.add('coin', [tx, TOP + lift, tz], lerp(COIN, POT, squash), mix(plain, lime, smooth((u - 0.5 - i / N * 0.07) / 0.04)), 0.75);
  }
}

// ── how it works, in four pictures ──────────────────────────────────────────
// step runs 0..3 and may sit between two pictures while the page scrolls.
export const STORY_PEOPLE = 8;
// Places a point of a flat object (a card, a phone) that has been moved, turned and scaled.
export function anchor(p, k, rot) {
  const cx = Math.cos(rot[0]), nx = Math.sin(rot[0]), cy = Math.cos(rot[1]), ny = Math.sin(rot[1]);
  return (x, y, z) => { x *= k; y *= k; z *= k; return [p[0] + cy * x + ny * nx * y + ny * cx * z, p[1] + cx * y - nx * z, p[2] - ny * x + cy * nx * y + cy * cx * z]; };
}
const presence = (step, k) => { const d = Math.abs(step - k); return d >= 0.5 ? 0 : smooth((0.5 - d) / 0.32); };

export function drawStory(t, out, view, s) {
  const P = PALETTES[s.palette], step = clamp(s.step, 0, 3), ink = P.person;

  // You: the lime figure is there from the first picture to the last.
  const seat = [0, 0, RING, 1.12], spots = [[-1.5, 0, 0.35, 2.05], seat, seat, [-1.62, 0, 0.4, 1.95]];
  if (step < 0.98 || step > 2.02) {
    const a = Math.min(2, Math.floor(step)), k = smooth(step - a), q = spots[a].map((v, i) => lerp(v, spots[a + 1][i], k));
    out.add('person', [q[0], 0.5 * Math.sin(Math.PI * k), q[2]], q[3], LIME, 0.55, [0, 0.12, 0]);
  }

  const id = presence(step, 0);
  if (id > 0.01) {                                        // 1. say who you are
    const loop = (t % 5) / 5, rot = [1.12, -0.24, 0], w = 1.42 * pop(id), on = anchor([1.05, 0.95 * pop(id), 0.1], w, rot);
    out.add('card', on(0, -0.07, 0), w, '#FFFFFF', 0.7, rot);
    const part = (shape, x, z, sz, c) => out.add(shape, on(x, 0.002, z), sz.map((v) => v * w), c, 0.4, rot);
    part('chip', -0.56, 0.02, [0.27, 0.5, 0.44], '#E3E3E6');
    part('coin', -0.56, -0.12, [0.1, 0.16, 0.1], ink); part('chip', -0.56, 0.17, [0.17, 0.9, 0.12], ink);
    part('bar', 0.3, -0.26, [0.48, 0.8, 0.36], ink); part('bar', 0.18, -0.02, [0.36, 0.8, 0.26], '#B9B9C0'); part('bar', 0.24, 0.2, [0.42, 0.8, 0.26], '#B9B9C0');
    const scan = clamp(loop / 0.55); if (scan < 1) part('bar', 0, lerp(-0.58, 0.58, 0.5 - 0.5 * Math.cos(scan * TAU)), [0.98, 2.4, 0.16], LIME);
    const tick = pop((loop - 0.58) / 0.1) * (1 - smooth((loop - 0.95) / 0.05));
    if (tick > 0.02) { part('coin', 0.78, 0.4, [0.27 * tick, 0.3, 0.27 * tick], LIME); if (tick > 0.9) out.label(TICK, on(0.78, 0.082, 0.4), 0.25 * w * tick, '#0B0B0C', rot); }
  }

  const table = smooth((step - 0.5) / 0.4) * (1 - smooth((step - 2.1) / 0.4));
  if (table > 0.01) {
    const circle = { n: STORY_PEOPLE, people: STORY_PEOPLE, you: 1, turn: 0, palette: s.palette, table }, mine = step >= 0.98 && step <= 2.02 ? 1 : 0;
    if (step < 1.5) {                                     // 2. seats fill one by one
      const loop = t % 7, leave = 1 - smooth((loop - 6.6) / 0.4), full = smooth((step - 1.2) / 0.25);
      drawCircle(0, out, view, { ...circle, still: true, appear: (i) => (i === 0 ? mine : Math.max(full, clamp((loop - 0.2 - i * 0.5) / 0.4) * leave) * table) });
    } else drawCircle(s.play, out, view, { ...circle, appear: (i) => (i === 0 ? mine : table) });   // 3. pay each other
  }

  const book = presence(step, 3);
  if (book > 0.01) {                                      // 4. mark it paid
    const loop = t % 8, rot = [1.2, -0.3, 0], w = 1.32 * pop(book), on = anchor([1.0, 1.42 * pop(book), 0], w, rot);
    out.add('phone', on(0, -0.09, 0), w, '#111113', 1, rot);
    out.add('phone', on(0, -0.078, 0), [0.92 * w, 0.96 * w, 0.95 * w], '#FFFFFF', 0.4, rot);
    const part = (shape, x, z, sz, c, up = 0.012) => out.add(shape, on(x, up, z), sz.map((v) => v * w), c, 0.4, rot);
    part('bar', -0.1, -0.84, [0.33, 0.5, 0.42], ink);
    for (let i = 0; i < 5; i++) {
      const z = -0.5 + i * 0.33, a = pop((loop - 0.5 - i * 0.95) / 0.35) * (1 - smooth((loop - 7.4) / 0.4));
      part('coin', -0.37, z, [0.095, 0.1, 0.095], i ? '#1A1A1D' : LIME);
      part('bar', -0.02, z - 0.045, [0.2, 0.4, 0.22], '#77777D'); part('bar', -0.07, z + 0.05, [0.15, 0.4, 0.18], '#D0D0D4');
      part('coin', 0.36, z, [0.11, 0.06, 0.11], '#E3E3E6');
      if (a > 0.02) { part('coin', 0.36, z, [0.125 * a, 0.12, 0.125 * a], LIME); if (a > 0.9) out.label(TICK, on(0.36, 0.045, z), 0.105 * w * a, '#0B0B0C', rot); }
    }
  }
}
export const STORY_VIEWS = [
  { azimuth: 0, elevation: 0.3, width: 6.4, height: 4.2, target: [0, 1.05, 0] },
  CIRCLE_VIEW, CIRCLE_VIEW,
  { azimuth: 0, elevation: 0.24, width: 5.8, height: 4.5, target: [0, 1.4, 0] },
];
export function storyView(step) {
  step = clamp(step, 0, 3); const a = Math.floor(step), b = Math.min(3, a + 1), k = smooth(step - a), A = STORY_VIEWS[a], B = STORY_VIEWS[b], v = {};
  for (const key of ['azimuth', 'elevation', 'width', 'height']) v[key] = lerp(A[key], B[key], k);
  v.target = A.target.map((x, i) => lerp(x, B.target[i], k)); return v;
}

// ── one coin, one price ─────────────────────────────────────────────────────
export const COIN_LABELS = ['$14', 'a month'];
export const COIN_VIEW = { azimuth: 0, elevation: 0.16, width: 4.5, height: 4.3, target: [0, 1.62, 0] };
export function drawPriceCoin(t, out, view, s) {
  const a = t * 0.62, turn = a - 0.42 * Math.sin(2 * a) + (s.drag || 0), R = 1.62, H = 0.24 * R, rot = [Math.PI / 2, turn, 0], y = R + 0.02;
  out.add('coin', [-Math.sin(turn) * H / 2, y, -Math.cos(turn) * H / 2], R, '#121214', 1, rot);
  for (const side of [0, 1]) {
    const r = [Math.PI / 2, turn + side * Math.PI, 0], n = [Math.sin(r[1]), Math.cos(r[1])], put = (d) => [n[0] * d, y, n[1] * d];
    out.add('disc', put(H / 2 - 0.012), [R * 0.86, 1, R * 0.86], LIME, 0.7, r);
    out.add('disc', put(H / 2 - 0.004), [R * 0.82, 1, R * 0.82], '#121214', 1, r);
    out.label(side, put(H / 2 + 0.024), R * (side ? 0.72 : 0.76), LIME, r);
  }
}
