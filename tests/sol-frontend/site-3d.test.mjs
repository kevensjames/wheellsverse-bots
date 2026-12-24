// The public pages' 3D (frontend/sol/assets/js/scenes.js, stage3d.js) without a browser:
// every frame draws with finite numbers, nothing sinks through the floor, and the
// circle says what the page says: each month everyone's coin ends up with the one
// person whose turn it is, and the pot is everyone's payment, with nothing kept back.
import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const SOL = join(dirname(fileURLToPath(import.meta.url)), '../../frontend/sol');
const S = await import(join(SOL, 'assets/js/scenes.js')), { paint, hull, SHAPE_NAMES } = await import(join(SOL, 'assets/js/stage3d.js'));
let passed = 0;
const test = (name, fn) => { fn(); passed++; console.log('  ✓ ' + name); };

// Collects what a scene pushes, and checks it as it comes.
function shoot(scene, t, view) {
  const seen = [], ok = (list) => assert(list.every(Number.isFinite), 'a number is not finite');
  scene(t, {
    add(s, p, k, c, g = 0.5, r) { assert(SHAPE_NAMES.includes(s), 'unknown shape ' + s); ok([...p, ...[k].flat(), g, ...(r || [])]); assert(p[1] >= -0.3, `${s} sinks to ${p[1]}`); seen.push({ s, p, k, c }); },
    label(cell, p, k, c, r) { ok([cell, ...p, k, ...(r || [])]); seen.push({ cell, p, k, c }); },
  }, view);
  return seen;
}
// Paints it too: every outline must have finite points.
function frame(theme, scene, t, view, labels) {
  let shapes = 0; const fine = (pts) => { shapes++; assert(pts.every((p) => Number.isFinite(p[0]) && Number.isFinite(p[1]))); };
  paint({ shape: fine, ball: (...a) => fine([a]), glow() {}, shadows: (l) => l.forEach(fine), ink: (text, m) => { assert(typeof text === 'string'); fine([m]); } }, 900, 690, theme, scene, t, view, labels);
  return shapes;
}
const circle = (n, more) => (t, out, view) => S.drawCircle(t, out, view, { n, people: n, you: 1, turn: 0, palette: 'noir', ...more });

console.log('MySol 3D');
test('circles of 2 to 20 draw through every month', () => {
  for (const n of [2, 3, 7, 10, 20]) for (let t = 0; t < S.loopLength(n) * 1.05; t += 0.13) { shoot(circle(n), t, S.CIRCLE_VIEW); assert(frame('noir', circle(n), t, S.CIRCLE_VIEW, S.LABELS) > n); }
});
test('changing the number of people never breaks a frame', () => {
  for (let n = 2; n <= 20; n += 0.37) shoot(circle(n, { people: Math.ceil(n) }), 3.1, S.CIRCLE_VIEW);
});
test('each month has one turn, and the loop starts again', () => {
  for (const n of [2, 10, 20]) {
    for (let m = 1; m <= n; m++) assert.equal(S.monthAt((m - 0.5) * S.MONTH, n).month, m);
    assert(S.monthAt(n * S.MONTH + 0.1, n).done); assert.equal(S.monthAt(S.loopLength(n) + 0.1, n).month, 1);
  }
});
test("everyone's coin goes to the person whose turn it is, and none stays with MySol", () => {
  const n = 10;
  for (let m = 1; m <= n; m++) {
    const a = (m - 1) / n * Math.PI * 2, place = [Math.sin(a) * S.PLACE, Math.cos(a) * S.PLACE];
    const coins = shoot(circle(n), (m - 1 + 0.48) * S.MONTH, S.CIRCLE_VIEW).filter((i) => i.s === 'coin');
    const here = coins.filter((i) => Math.hypot(i.p[0] - place[0], i.p[2] - place[1]) < 1e-6);
    assert.equal(here.length, n, `month ${m}: ${here.length} coins`);
    assert.equal(coins.length, n + m - 1, 'the other coins are pots people already had');
  }
});
test('the four steps draw at every scroll position', () => {
  for (let step = 0; step <= 3; step += 0.05) for (let t = 0; t < 9; t += 0.45) {
    const scene = (time, out, view) => S.drawStory(time, out, view, { step, play: t, palette: 'blanc' });
    shoot(scene, t, S.storyView(step)); frame('blanc', scene, t, S.storyView(step), S.LABELS);
  }
});
test('the price coin says $14 a month', () => {
  assert.deepEqual(S.COIN_LABELS, ['$14', 'a month']);
  for (let t = 0; t < 12; t += 0.1) frame('citron', (time, out, view) => S.drawPriceCoin(time, out, view, {}), t, S.COIN_VIEW, S.COIN_LABELS);
});
test('hull() keeps the corners and drops the inside', () => {
  assert.equal(hull([[0, 0], [4, 0], [4, 4], [0, 4], [2, 2], [1, 3]]).length, 4);
});
test('the pages name one price and no percentage fee, and every local file they use exists', () => {
  for (const page of ['index', 'fees', 'how-it-works', 'glossary']) {
    const html = readFileSync(join(SOL, page + '.html'), 'utf8');
    assert(!/10\s?%|9\.99|14\.99|premium/i.test(html), page + ' mentions an old price');
    for (const [, path] of html.matchAll(/(?:src|href)="\/sol\/([^"#?]+\.[a-z0-9]+)"/g)) assert(existsSync(join(SOL, path)), `${page}: missing ${path}`);
    for (const [, path] of html.matchAll(/href="\/sol\/([a-z-]+)"/g)) assert(existsSync(join(SOL, path + '.html')), `${page}: no page ${path}`);
    const ids = [...html.matchAll(/\sid="([^"]+)"/g)].map((m) => m[1]); assert.equal(new Set(ids).size, ids.length, page + ' repeats an id');
    for (const [, id] of html.matchAll(/(?:href="#|for="|aria-describedby=")([^"]+)"/g)) assert(ids.includes(id), `${page}: nothing has id ${id}`);
  }
});
console.log(`\nMySol 3D: ${passed} passed, 0 failed`);
