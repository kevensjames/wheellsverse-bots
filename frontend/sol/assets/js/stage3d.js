// MySol: stage3d.js
// A small 3D engine for one kind of picture: rounded coins, people, tables and
// slabs seen through a real camera, with light, shading and soft shadows. It
// projects every shape itself and paints on a plain 2D canvas, so it needs no
// library, no model files and no WebGL, and looks the same on every phone.
//
// A scene is a pure function of time: scene(t, out, view) pushes shapes with
// out.add and flat ink with out.label (see scenes.js). paint() turns them into
// filled outlines for a "sink": the canvas below, or the SVG writer in
// scripts/sol_site_art.mjs, which draws the still picture under each canvas.

const TAU = Math.PI * 2;
const dot = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
const sub = (a, b) => [a[0] - b[0], a[1] - b[1], a[2] - b[2]];
const cross = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
const norm = (a) => { const l = Math.hypot(a[0], a[1], a[2]) || 1; return [a[0] / l, a[1] / l, a[2] / l]; };

// ── colour ──────────────────────────────────────────────────────────────────
const known = new Map();
const linear = (h) => {
  let v = known.get(h);
  if (!v) known.set(h, v = [1, 3, 5].map((i) => Math.pow(parseInt(h.slice(i, i + 2), 16) / 255, 2.2)));
  return v;
};
const TONE = Uint8Array.from({ length: 1025 }, (_, i) => Math.round(255 * Math.pow(i / 1024, 1 / 2.2)));
const tone = (v) => TONE[v <= 0 ? 0 : v >= 1 ? 1024 : Math.round(v * 1024)];
const css = (r, g, b) => '#' + ((1 << 24) | (tone(r) << 16) | (tone(g) << 8) | tone(b)).toString(16).slice(1);

// The light that suits each band of the page. `pool` is the glow on the floor.
export const THEMES = {
  noir: { key: 0.8, sky: 0.42, ground: 0.06, pool: '#26262B', floor: 0.75, table: 0.45 },
  blanc: { key: 0.62, sky: 0.62, ground: 0.34, pool: null, floor: 0.17, table: 0.2 },
  citron: { key: 0.8, sky: 0.5, ground: 0.2, pool: null, floor: 0.2, table: 0.2 },
};

// ── shapes: an outline seen from above, pushed up to a height ───────────────
// Outline points are [x, z, nx, nz]; radius or half width is near 1.
const circle = (n) => Array.from({ length: n }, (_, i) => { const a = i / n * TAU; return [Math.cos(a), Math.sin(a), Math.cos(a), Math.sin(a)]; });
function slab(w, d, r, q = 4) {
  const p = [];
  for (const [sx, sz, from] of [[1, 1, 0], [-1, 1, 1], [-1, -1, 2], [1, -1, 3]]) {
    for (let k = 0; k <= q; k++) {
      const a = (from + k / q) * Math.PI / 2, x = Math.cos(a), z = Math.sin(a);
      p.push([sx * (w - r) + x * r, sz * (d - r) + z * r, x, z]);
    }
  }
  return p;
}
const FLAT = {   // outline, height, rounded edge
  coin: { o: circle(36), h: 0.24, b: 0.07 }, table: { o: circle(84), h: 0.075, b: 0.02 }, disc: { o: circle(56), h: 0.02, b: 0 },
  card: { o: slab(1, 0.64, 0.12), h: 0.07, b: 0.02 }, phone: { o: slab(0.6, 1.14, 0.15, 5), h: 0.09, b: 0.02 },
  bar: { o: slab(1, 0.12, 0.115), h: 0.03, b: 0 }, chip: { o: slab(1, 0.78, 0.2), h: 0.05, b: 0 },
};
// A person is a dome with a head: the same figure as the page's drawings.
const HEAD = 0.83, SKULL = 0.205;
const DOME = [[0.33, 0], [0.345, 0.08], [0.345, 0.16], [0.33, 0.285], [0.289, 0.39], [0.222, 0.482], [0.137, 0.545], [0.05, 0.576]];
const BODY = DOME.flatMap(([r, y]) => circle(16).map(([x, z]) => [x * r, y, z * r]));
const BALL = [-0.8, 0, 0.8].flatMap((s) => circle(10).map(([x, z]) => [x * SKULL * Math.sqrt(1 - s * s), HEAD + SKULL * s, z * SKULL * Math.sqrt(1 - s * s)]));
const SHADE = [...BODY.filter((_, i) => i % 2 === 0), ...BALL];
export const SHAPE_NAMES = ['person', ...Object.keys(FLAT)];

// The outline round a set of screen points.
export function hull(points) {
  const p = points.sort((a, b) => a[0] - b[0] || a[1] - b[1]), h = [];
  for (let pass = 0, base = 0; pass < 2; pass++) {
    for (let i = 0; i < p.length; i++) {
      const q = p[pass ? p.length - 1 - i : i];
      while (h.length > base + 1) {
        const a = h[h.length - 2], b = h[h.length - 1];
        if ((b[0] - a[0]) * (q[1] - a[1]) - (b[1] - a[1]) * (q[0] - a[0]) > 0) break;
        h.pop();
      }
      h.push(q);
    }
    h.pop(); base = h.length;
  }
  return h;
}
function spin(r) {   // R = Ry * Rx * Rz
  if (!r) return (a, b, c) => [a, b, c];
  const cx = Math.cos(r[0]), nx = Math.sin(r[0]), cy = Math.cos(r[1]), ny = Math.sin(r[1]), cz = Math.cos(r[2] || 0), nz = Math.sin(r[2] || 0);
  return (a, b, c) => [
    (cy * cz + ny * nx * nz) * a + (-cy * nz + ny * nx * cz) * b + ny * cx * c,
    cx * nz * a + cx * cz * b - nx * c,
    (-ny * cz + cy * nx * nz) * a + (ny * nz + cy * nx * cz) * b + cy * cx * c];
}

// Directions the shading ramps are sampled in: round things, and rims.
const ROUND = [[-0.55, 0.75, 0.35], [0.05, 0.3, 0.95], [0.85, -0.25, 0.45]];
const RIM = [[-0.95, 0, 0.3], [-0.2, 0.1, 0.97], [0.95, 0, 0.3]];
const FACE = [[-0.4, 0.8, 0.45], [0.1, 0.3, 0.95], [0.75, -0.45, 0.5]];

// view: { azimuth, elevation, width, height, target }. The camera backs off until
// width x height world units fit the picture, whatever its shape.
export function paint(sink, W, H, theme, scene, t, view, labels) {
  const T = THEMES[theme], items = [];
  // A card, a phone or the price coin, and everything printed on it, is one set.
  let set = null;
  const push = (it) => (set && it.r && it.r[0] > 0.5 ? set.kids : items).push(it);
  scene(t, {
    add(s, p, k, c, gloss = 0.5, r = null) {
      const it = { s, p, k: k.length ? k : [k, k, k], c: typeof c === 'string' ? linear(c) : c, gloss, r };
      if (s === 'person') set = null;
      else if (!set && r && r[0] > 0.5 && (s === 'card' || s === 'phone' || (s === 'coin' && it.k[0] > 1))) items.push(set = { kids: [] });
      push(it);
    },
    label(cell, p, k, c, r = null) { push({ cell, p, k, c, r }); },
  }, view);

  // camera
  const half = Math.tan((view.fov || 0.5) / 2), at = view.target || [0, 0, 0], dist = Math.max(view.height / 2 / half, view.width / 2 / (half * W / H));
  const ce = Math.cos(view.elevation), sa = Math.sin(view.azimuth), ca = Math.cos(view.azimuth);
  const eye = [at[0] + dist * ce * sa, at[1] + dist * Math.sin(view.elevation), at[2] + dist * ce * ca];
  const z = norm(sub(eye, at)), x = norm(cross([0, 1, 0], z)), y = cross(z, x), f = H / 2 / half;
  const cam = (p) => {
    const a = p[0] - eye[0], b = p[1] - eye[1], c = p[2] - eye[2], w = -(a * z[0] + b * z[1] + c * z[2]);
    return [W / 2 + (a * x[0] + b * x[1] + c * x[2]) / w * f, H / 2 - (a * y[0] + b * y[1] + c * y[2]) / w * f, w];
  };

  // light: the lamp turns with the camera, so the shading holds still while the table spins
  const turn = (a, b, c) => [ca * a + sa * c, b, -sa * a + ca * c], sun = norm(turn(-0.42, 1, 0.42));
  const lit = (c, n, add = 0) => {
    const v = T.key * Math.max(0, dot(n, sun)) + T.ground + (T.sky - T.ground) * (n[1] * 0.5 + 0.5);
    return css(c[0] * v + 0.012 + add, c[1] * v + 0.012 + add, c[2] * v + 0.012 + add);
  };
  const ramp = (c, list) => list.map((n) => lit(c, norm(turn(...n))));

  // geometry
  const place = (it) => {
    const R = spin(it.r), k = it.k, p = it.p;
    return (a, b, c) => { const q = R(a * k[0], b * k[1], c * k[2]); q[0] += p[0]; q[1] += p[1]; q[2] += p[2]; return q; };
  };
  const outline = (it, put, up, inset) => FLAT[it.s].o.map((q) => put(q[0] - q[2] * inset, up, q[1] - q[3] * inset));

  const ink = (it) => {
    const R = spin(it.r);
    if (dot(R(0, 1, 0), sub(eye, it.p)) <= 0) return;
    const go = (d) => cam([it.p[0] + d[0], it.p[1] + d[1], it.p[2] + d[2]]), o = cam(it.p), a = go(R(it.k, 0, 0)), b = go(R(0, 0, it.k));
    sink.ink(labels[it.cell], [a[0] - o[0], a[1] - o[1], b[0] - o[0], b[1] - o[1], o[0], o[1]], it.c);
  };
  const solid = (it) => {
    if (it.cell != null) { ink(it); return; }
    const put = place(it);
    if (it.s === 'person') {
      const c = cam(put(0, HEAD, 0));
      sink.shape(hull(BODY.map((q) => cam(put(q[0], q[1], q[2])))), { ramp: ramp(it.c, ROUND) });
      sink.ball(c[0], c[1], SKULL * it.k[0] / c[2] * f, ramp(it.c, FACE));
      return;
    }
    const { h, b } = FLAT[it.s], n = spin(it.r)(0, 1, 0), front = dot(n, sub(eye, it.p)) > 0, face = front ? n : [-n[0], -n[1], -n[2]];
    const cap = () => outline(it, put, front ? h : 0, b).map(cam);
    if (!b) {   // thin things: only the side you can see
      if (front) sink.shape(cap(), theme === 'citron' ? css(...it.c) : lit(it.c, n));
      return;
    }
    const side = [...outline(it, put, b, 0), ...outline(it, put, h - b, 0)];
    if (it.k[0] > 1) side.push(...outline(it, put, 0, b), ...outline(it, put, h, b));   // big enough to see that its edge is rounded
    sink.shape(hull(side.map(cam)), { ramp: ramp(it.c, RIM), flat: true });
    sink.shape(cap(), lit(it.c, face));
  };
  const shadow = (it, up) => {   // outline of a shadow on the level `up`
    const put = place(it), pts = it.s === 'person' ? SHADE.map((q) => put(q[0], q[1], q[2])) : [...outline(it, put, 0, 0), ...outline(it, put, FLAT[it.s].h, 0)];
    return hull(pts.map((p) => { const k = Math.max(0, p[1] - up) / sun[1]; return cam([p[0] - sun[0] * k, up, p[2] - sun[2] * k]); }));
  };

  // paint from the floor up, then from far to near
  const table = items.find((i) => i.s === 'table'), top = table ? table.p[1] + table.k[1] * 0.075 : 0, flat = items.flatMap((i) => i.kids || i);
  const lies = (i) => table && !i.kids && (i.s === 'table' || i.s === 'disc' || i.s === 'chip' || i.cell != null);
  const above = (i) => table && i.s === 'coin' && i.p[1] >= top - 0.02 && Math.hypot(i.p[0], i.p[2]) < table.k[0];
  if (T.pool) sink.glow(cam([0, 0, 0]), Math.abs(cam([5.2 * ca, 0, -5.2 * sa])[0] - W / 2), view.elevation, T.pool);
  sink.shadows(flat.filter((i) => ['person', 'table', 'card', 'phone'].includes(i.s) || (i.s === 'coin' && (table ? !above(i) : i.k[0] > 1))).map((i) => shadow(i, 0)), T.floor);
  if (table) {
    solid(table);
    for (const kind of ['disc', 'chip']) for (const i of items) if (i.s === kind) solid(i);
    sink.shadows(flat.filter((i) => above(i) || i.s === 'person').map((i) => shadow(i, top)), T.table, outline(table, place(table), 0.075, 0.02).map(cam));
    for (const i of items) if (i.cell != null) solid(i);
  }
  const rest = items.filter((i) => !lies(i)).map((i) => [cam((i.kids ? i.kids[0] : i).p)[2], i]).sort((a, b) => b[0] - a[0]);
  for (const [, i] of rest) for (const k of i.kids || [i]) solid(k);
}

// ── the canvas sink ─────────────────────────────────────────────────────────
export class Stage {
  constructor(canvas, { theme = 'noir', labels = [], font = '700 100px sans-serif' } = {}) {
    this.canvas = canvas; this.ctx = canvas.getContext('2d');
    if (!this.ctx) throw new Error('no-canvas');
    this.theme = theme; this.labels = labels; this.font = font; this.scale = 1; this.sizes = new Map();
    // Shadows are filled on a small canvas and stretched, which blurs them for free.
    this.small = document.createElement('canvas'); this.soft = this.small.getContext('2d');
    this.resize();
  }

  resize() {
    const c = this.canvas, s = this.small, dpr = Math.min(window.devicePixelRatio || 1, c.clientWidth > 700 ? 1.75 : 2.5) * this.scale;
    const w = Math.max(2, Math.round(c.clientWidth * dpr)), h = Math.max(2, Math.round(c.clientHeight * dpr));
    if (c.width === w && c.height === h) return;
    c.width = w; c.height = h;
    s.width = Math.max(2, Math.round(c.clientWidth / 5)); s.height = Math.max(2, Math.round(c.clientHeight / 5));
  }

  render(scene, t, view) {
    const c = this.canvas;
    this.ctx.clearRect(0, 0, c.width, c.height);
    paint(this, c.width, c.height, this.theme, scene, t, view, this.labels);
  }

  // An outline drawn through the middles of its edges, so it reads as a curve.
  trace(x, pts, k = 1) {
    const n = pts.length, a = pts[n - 1], b = pts[0];
    x.beginPath(); x.moveTo((a[0] + b[0]) / 2 * k, (a[1] + b[1]) / 2 * k);
    for (let i = 0; i < n; i++) { const p = pts[i], q = pts[(i + 1) % n]; x.quadraticCurveTo(p[0] * k, p[1] * k, (p[0] + q[0]) / 2 * k, (p[1] + q[1]) / 2 * k); }
    x.closePath();
  }

  shape(pts, fill) {
    const x = this.ctx;
    if (pts.length < 3) return;
    if (fill.ramp) {
      let l = 1e9, r = -1e9, t = 1e9, b = -1e9;
      for (const p of pts) { if (p[0] < l) l = p[0]; if (p[0] > r) r = p[0]; if (p[1] < t) t = p[1]; if (p[1] > b) b = p[1]; }
      const g = x.createLinearGradient(l, t, r, fill.flat ? t : t + (b - t) * 0.9);
      g.addColorStop(0.08, fill.ramp[0]); g.addColorStop(0.5, fill.ramp[1]); g.addColorStop(0.95, fill.ramp[2]);
      x.fillStyle = g;
    } else x.fillStyle = fill;
    this.trace(x, pts); x.fill();
  }

  ball(cx, cy, r, ramp) {
    if (!(r > 0)) return;
    const x = this.ctx, g = x.createRadialGradient(cx - r * 0.38, cy - r * 0.42, r * 0.05, cx - r * 0.1, cy - r * 0.1, r * 1.15);
    g.addColorStop(0, ramp[0]); g.addColorStop(0.55, ramp[1]); g.addColorStop(1, ramp[2]);
    x.fillStyle = g; x.beginPath(); x.arc(cx, cy, r, 0, TAU); x.fill();
  }

  glow(o, r, tilt, colour) {
    if (!(r > 1)) return;
    const x = this.ctx, g = x.createRadialGradient(0, 0, 0, 0, 0, 1);
    g.addColorStop(0, colour); g.addColorStop(1, colour + '00');
    x.save(); x.translate(o[0], o[1]); x.scale(r, r * Math.sin(tilt)); x.fillStyle = g; x.fillRect(-1, -1, 2, 2); x.restore();
  }

  shadows(list, alpha, inside) {
    const x = this.ctx, s = this.soft, c = this.small, k = c.width / this.canvas.width;
    s.clearRect(0, 0, c.width, c.height); s.fillStyle = '#000';
    for (const pts of list) if (pts.length > 2) { this.trace(s, pts, k); s.fill(); }
    x.save();
    if (inside) { this.trace(x, inside); x.clip(); }
    x.globalAlpha = alpha; x.imageSmoothingQuality = 'high';
    x.drawImage(c, 0, 0, this.canvas.width, this.canvas.height);
    x.restore();
  }

  // Text (or a tick) lying on a surface. m maps a unit square to the screen.
  ink(text, m, colour) {
    const x = this.ctx;
    x.save(); x.transform(...m);
    if (text === '\u2713') {
      x.strokeStyle = colour; x.lineWidth = 0.3; x.lineCap = x.lineJoin = 'round';
      x.beginPath(); x.moveTo(-0.52, 0.06); x.lineTo(-0.14, 0.4); x.lineTo(0.52, -0.36); x.stroke();
    } else {
      x.font = this.font;
      let k = this.sizes.get(text);
      if (!k) {
        const q = x.measureText(text);
        this.sizes.set(text, k = [Math.min(1.6 / Math.max(1, q.width / 100), 1.48) / 100, (q.actualBoundingBoxAscent - q.actualBoundingBoxDescent) / 2]);
      }
      x.scale(k[0], k[0]); x.textAlign = 'center'; x.fillStyle = colour; x.fillText(text, 0, k[1]);
    }
    x.restore();
  }
}
