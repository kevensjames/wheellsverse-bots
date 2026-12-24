// MySol: site.js. Runs the public pages: the 3D stages, their controls, and
// the small pictures people can try. Every stage has a drawing under it, so the
// page is complete before this loads, and stays complete if 3D can't run.
import * as S from './scenes.js';

const $ = (q, el = document) => el.querySelector(q), $$ = (q, el = document) => [...el.querySelectorAll(q)];
const money = (n) => '$' + n.toLocaleString('en-US');
const calm = matchMedia('(prefers-reduced-motion: reduce)');
const thrifty = !!(navigator.connection && navigator.connection.saveData);
const can3d = !thrifty && typeof WebGL2RenderingContext === 'function';
const root = document.documentElement, stages = [];
let paused = false;

// ── one loop for every stage; it sleeps when nothing on screen moves ────────
let raf = 0, last = 0;
function frame(now) {
  raf = 0;
  const dt = Math.min(0.05, (now - last) / 1000 || 0); last = now;
  let again = false;
  for (const s of stages) {
    if (!s.gl || !s.seen || !(s.dirty || s.live())) continue;
    s.dirty = false;
    if (s.live()) { s.t += dt; again = true; }
    if (s.tick(dt)) again = s.dirty = true;
    s.gl.render(s.scene, s.t, s.view());
    s.watch(now);
    if (s.box.dataset['3d'] !== 'on') s.box.dataset['3d'] = 'on';
  }
  if (again && !document.hidden) wake();
}
function wake() { if (!raf) raf = requestAnimationFrame(frame); }
document.addEventListener('visibilitychange', () => { last = performance.now(); wake(); });

function stage(box, opts) {
  const s = { box, t: 0, seen: false, dirty: true, gl: null, tick: () => false, ...opts };
  s.canvas = $('canvas', box);
  s.live = () => !paused && !calm.matches;
  s.poke = () => { s.dirty = true; wake(); };
  // Slow phone? Draw fewer pixels first, then hold still.
  let before = 0, slow = 0;
  s.watch = (now) => {
    const gap = now - before; before = now;
    if (gap > 250) return;
    slow = Math.max(0, slow + (gap > 42 ? 1 : -0.5));
    if (slow <= 45) return;
    slow = 0;
    if (s.gl.scale > 0.5) { s.gl.scale *= 0.72; s.gl.resize(); } else setPaused(true);
  };
  const start = async () => {
    try {
      const { Stage } = await import('./stage3d.js');
      if (document.fonts) await Promise.race([document.fonts.load('800 100px Gabarito', '$14 a month'), new Promise((r) => setTimeout(r, 1500))]);
      s.gl = new Stage(s.canvas, { theme: s.theme, labels: s.labels, font: '800 100px Gabarito, system-ui, sans-serif' });
      root.classList.toggle('moving', !calm.matches);
      s.poke();
    } catch (e) {
      box.dataset['3d'] = 'off'; box.dataset.why = e.message;
      if (s.fail) s.fail();
    }
  };
  let begun = false;
  new IntersectionObserver(([e]) => { if (e.isIntersecting && !begun) { begun = true; start(); } }, { rootMargin: '60% 0px' }).observe(box);
  new IntersectionObserver(([e]) => { s.seen = e.isIntersecting; if (s.seen) { last = performance.now(); s.poke(); } }).observe(box);
  new ResizeObserver(() => { if (s.gl) { s.gl.resize(); s.poke(); } }).observe(box);
  // The browser may take the graphics memory back; the drawing covers until it returns.
  s.canvas.addEventListener('webglcontextlost', (e) => { e.preventDefault(); s.gl = null; box.removeAttribute('data-3d'); });
  s.canvas.addEventListener('webglcontextrestored', start);
  stages.push(s);
  return s;
}

// Sideways drag; up and down still scrolls the page.
function drag(el, move) {
  let x = 0, on = false;
  el.addEventListener('pointerdown', (e) => { on = true; x = e.clientX; });
  addEventListener('pointermove', (e) => { if (on) { move((e.clientX - x) / el.clientWidth); x = e.clientX; } });
  for (const n of ['pointerup', 'pointercancel']) addEventListener(n, () => { on = false; });
}

function setPaused(v) {
  paused = v;
  for (const b of $$('.motion')) {
    b.setAttribute('aria-pressed', String(v));
    b.setAttribute('aria-label', v ? 'Play the animation' : 'Pause the animation');
  }
  last = performance.now(); wake();
}
for (const b of $$('.motion')) b.addEventListener('click', () => setPaused(!paused));
calm.addEventListener('change', () => {
  root.classList.toggle('moving', !calm.matches && stages.some((s) => s.gl));
  for (const s of stages) s.poke();
});

// ── the circle in the hero ──────────────────────────────────────────────────
const hero = $('[data-stage=circle]');
if (hero) {
  const people = $('#people'), turn = $('#turn'), EACH = 200;
  const c = { n: +people.value, people: +people.value, you: +turn.value, turn: 0, palette: 'noir' };
  let yaw = 0, shown = 0, s = null;
  const say = (month, done) => {
    const pot = money(c.people * EACH);
    $('#nowTitle').textContent = done ? 'Everyone has had a turn' : `Month ${month} of ${c.people}`;
    $('#nowText').textContent = done ? `You paid in ${pot} and took home ${pot}. So did everyone else.`
      : month === c.you ? `It's your turn. You take home ${pot}.`
        : `Person ${month} takes home ${pot}. ` + (month > c.you ? `You had yours in month ${c.you}.` : `Yours comes in month ${c.you}.`);
  };
  const fill = (el) => el.style.setProperty('--v', (el.value - el.min) / (el.max - el.min || 1) * 100 + '%');
  const show = () => {
    $('#peopleOut').textContent = c.people; $('#turnOut').textContent = 'month ' + c.you;
    people.setAttribute('aria-valuetext', c.people + ' people');
    turn.setAttribute('aria-valuetext', `month ${c.you} of ${c.people}`);
    fill(people); fill(turn);
  };
  const jump = () => {   // go to the month the person picked
    if (s) { s.t = (c.you - 1) * S.MONTH + (s.live() ? 0.05 : 1.3); s.poke(); }
    shown = c.you; say(c.you);
  };
  people.addEventListener('input', () => {
    c.people = +people.value; c.you = Math.min(c.you, c.people);
    turn.max = c.people; turn.value = c.you; show(); jump();
  });
  turn.addEventListener('input', () => { c.you = +turn.value; show(); jump(); });
  show(); say(c.you);
  if (can3d) {
    s = stage(hero, {
      theme: 'noir', labels: S.LABELS, t: (c.you - 1) * S.MONTH + (calm.matches ? 1.3 : 0.6),
      scene: (t, out, view) => S.drawCircle(t, out, view, c),
      view: () => ({ ...S.CIRCLE_VIEW, azimuth: yaw }),
      tick: (dt) => {
        const d = c.people - c.n;
        c.n = calm.matches || Math.abs(d) < 0.02 ? c.people : c.n + d * Math.min(1, dt * 7);
        const m = S.monthAt(s.t, c.people), key = m.done ? 0 : m.month;
        if (key !== shown) { shown = key; say(m.month, m.done); }
        return c.n !== c.people;
      },
    });
    drag(s.canvas, (d) => { yaw -= d * 2.4; s.poke(); });
  }
}

// ── how it works: the picture follows the steps ─────────────────────────────
const how = $('.how');
if (how && can3d && !calm.matches) {
  const box = $('.stage', how), steps = $$('.steps > li', how);
  let step = 0, aim = 0, play = 0;
  how.classList.add('live');
  const read = () => {   // which step sits in the middle of the free space
    const top = innerWidth < 960 ? box.getBoundingClientRect().bottom : 0, middle = top + (innerHeight - top) / 2;
    const at = steps.map((li) => { const r = li.getBoundingClientRect(); return r.top + r.height / 2; });
    let k = 0;
    while (k < at.length - 1 && at[k + 1] < middle) k++;
    const x = k < at.length - 1 ? S.clamp((middle - at[k]) / (at[k + 1] - at[k])) : 0;
    aim = k + S.smooth((x - 0.25) / 0.5);   // rest on each picture, move in between
  };
  const s = stage(box, {
    theme: 'blanc', labels: S.LABELS, fail: () => how.classList.remove('live'),
    scene: (t, out, view) => S.drawStory(t, out, view, { step, play, palette: 'blanc' }),
    view: () => S.storyView(step),
    tick: (dt) => {
      const d = aim - step;
      step = Math.abs(d) < 0.002 ? aim : step + d * Math.min(1, dt * 9 + 0.02);
      play = step > 1.5 && step < 2.5 ? play + (s.live() ? dt : 0) : 0;
      return step !== aim;
    },
  });
  addEventListener('scroll', () => { if (s.seen) { read(); s.poke(); } }, { passive: true });
  read(); step = aim;
}

// ── the price ───────────────────────────────────────────────────────────────
const coin = $('[data-stage=coin]');
if (coin && can3d) {
  let spin = 0;
  const s = stage(coin, {
    theme: 'citron', labels: S.COIN_LABELS, t: 0.25,
    scene: (t, out, view) => S.drawPriceCoin(t, out, view, { drag: spin }),
    view: () => S.COIN_VIEW,
  });
  drag(s.canvas, (d) => { spin += d * 5; s.poke(); });
}

// ── a missed payment ────────────────────────────────────────────────────────
const miss = $('#miss');
if (miss) {
  const seats = $$('.row svg', miss), order = [6, 2, 8];
  miss.addEventListener('change', () => {
    const k = +$('input:checked', miss).value;
    seats.forEach((el, i) => el.classList.toggle('out', order.slice(0, k).includes(i)));
    $('output', miss).textContent = k ? `The pot is ${money((10 - k) * 200)} this month, ${money(k * 200)} short.` : 'Everyone pays, and the pot is $2,000.';
  });
}
