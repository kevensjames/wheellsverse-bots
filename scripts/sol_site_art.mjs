// Draws MySol's illustrations (frontend/sol/assets/art/*.svg) from the same
// scenes the 3D stage plays, so a page looks the same with or without WebGL.
//   node scripts/sol_site_art.mjs
import { writeFileSync, mkdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import * as S from '../frontend/sol/assets/js/scenes.js';
import { buildShape, THEMES } from '../frontend/sol/assets/js/stage3d.js';

const OUT = join(dirname(fileURLToPath(import.meta.url)), '../frontend/sol/assets/art');
const lin = (h) => [1, 3, 5].map((i) => Math.pow(parseInt(h.slice(i, i + 2), 16) / 255, 2.2));
const css = (c) => '#' + c.map((v) => Math.round(255 * Math.pow(Math.min(1, Math.max(0, v)), 1 / 2.2)).toString(16).padStart(2, '0')).join('');
const dot = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
const sub = (a, b) => [a[0] - b[0], a[1] - b[1], a[2] - b[2]];
const norm = (a) => { const l = Math.hypot(...a); return a.map((v) => v / l); };
const cross = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
const SUN = norm([-0.42, 1, 0.42]);

const cache = {};
const shape = (n) => cache[n] || (cache[n] = (() => { const g = buildShape(n), v = []; for (let i = 0; i < g.pos.length; i += 3) v.push({ p: g.pos.slice(i, i + 3), n: g.nor.slice(i, i + 3) }); return v; })());

function hull(pts) {
  const p = pts.map((q) => [q[0], q[1]]).sort((a, b) => a[0] - b[0] || a[1] - b[1]), half = (list) => {
    const h = []; for (const q of list) { while (h.length > 1 && (h.at(-1)[0] - h.at(-2)[0]) * (q[1] - h.at(-2)[1]) - (h.at(-1)[1] - h.at(-2)[1]) * (q[0] - h.at(-2)[0]) <= 0) h.pop(); h.push(q); } h.pop(); return h;
  };
  return [...half(p), ...half([...p].reverse())];
}
// Drop points that sit within `tol` of the line between their neighbours.
function thin(h, tol) {
  const keep = [h[0]]; let last = 0;
  for (let i = 1; i < h.length; i++) {
    const a = h[last], c = h[(i + 1) % h.length], l = Math.hypot(c[0] - a[0], c[1] - a[1]) || 1; let worst = 0;
    for (let k = last + 1; k <= i; k++) worst = Math.max(worst, Math.abs((c[0] - a[0]) * (a[1] - h[k][1]) - (a[0] - h[k][0]) * (c[1] - a[1])) / l);
    if (worst > tol) { keep.push(h[i]); last = i; }
  }
  return keep;
}
const DIGITS = {   // our own round-stroke numerals on a .64 x 1 box, so no font is needed
  0: 'M.32 .06C.02 .06 .02 .94 .32 .94C.62 .94 .62 .06 .32 .06Z', 1: 'M.14 .25L.38 .06V.94', 2: 'M.08 .28C.1 -.02 .58 0 .56 .32C.55 .52 .24 .7 .08 .94H.58',
  3: 'M.08 .14C.24 0 .56 .04 .54 .27C.53 .42 .4 .47 .26 .47C.44 .47 .58 .55 .57 .72C.56 1 .2 .99 .06 .84', 4: 'M.46 .94V.06L.05 .68H.6', 5: 'M.53 .06H.16L.12 .45C.28 .34 .59 .38 .58 .66C.57 .99 .2 .99 .06 .83',
  6: 'M.5 .06C.22 .2 .06 .45 .06 .66C.06 1.03 .58 1.03 .58 .66C.58 .33 .12 .34 .07 .62', 7: 'M.07 .06H.57L.22 .94', 8: 'M.32 .06C.04 .06 .04 .47 .32 .47C.6 .47 .6 .06 .32 .06ZM.32 .47C-.02 .47 -.02 .94 .32 .94C.66 .94 .66 .47 .32 .47Z',
  9: 'M.14 .94C.42 .8 .58 .55 .58 .34C.58 -.03 .06 -.03 .06 .34C.06 .67 .52 .66 .57 .38', $: 'M.54 .24C.44 .06 .1 .08 .1 .29C.1 .55 .56 .42 .56 .7C.56 .94 .16 .95 .06 .74M.32 -.08V1.08',
};

export function draw({ name, theme, view, scene, labels, px = 900, title }) {
  const T = THEMES[theme], W = px, H = Math.round(px * view.height / view.width), dark = theme === 'noir';
  const items = []; let group = null;
  scene({
    add: (s, p, k, c, g, r) => {
      const it = { s, p, k: k.length ? k : [k, k, k], c: typeof c === 'string' ? lin(c) : c, r: r || [0, 0, 0] };
      if (s === 'card' || s === 'phone' || (theme === 'citron' && s === 'coin')) { if (!(group && s === 'phone')) items.push(group = { kids: [] }); group.kids.push(it); }
      else if (group && ['bar', 'chip', 'coin', 'disc'].includes(s) && it.r[0] > 0.5) group.kids.push(it); else { if (s === 'person') group = null; items.push(it); }
    },
    label: (cell, p, k, c, r) => { const it = { cell, p, k, c, r: r || [0, 0, 0] }; if (group && it.r[0] > 0.5) group.kids.push(it); else items.push(it); },
  });
  const fov = 0.5, half = Math.tan(fov / 2), dist = Math.max(view.height / 2 / half, view.width / 2 / (half * W / H)), ce = Math.cos(view.elevation), at = view.target;
  const eye = [at[0] + dist * ce * Math.sin(view.azimuth), at[1] + dist * Math.sin(view.elevation), at[2] + dist * ce * Math.cos(view.azimuth)];
  const z = norm(sub(eye, at)), x = norm(cross([0, 1, 0], z)), y = cross(z, x);
  const cam = (p) => { const d = sub(p, eye), w = -dot(d, z); return [W / 2 + dot(d, x) / (w * half) * H / 2, H / 2 - dot(d, y) / (w * half) * H / 2, w]; };
  const spin = (r) => { const [cx, nx, cy, ny, cz, nz] = [Math.cos(r[0]), Math.sin(r[0]), Math.cos(r[1]), Math.sin(r[1]), Math.cos(r[2] || 0), Math.sin(r[2] || 0)]; return ([a, b, c]) => [(cy * cz + ny * nx * nz) * a + (-cy * nz + ny * nx * cz) * b + ny * cx * c, cx * nz * a + cx * cz * b - nx * c, (-ny * cz + cy * nx * nz) * a + (ny * nz + cy * nx * cz) * b + cy * cx * c]; };
  const place = (it) => { const R = spin(it.r); return (p) => { const q = R([p[0] * it.k[0], p[1] * it.k[1], p[2] * it.k[2]]); return [q[0] + it.p[0], q[1] + it.p[1], q[2] + it.p[2]]; }; };
  const lit = (c, n) => { const nl = Math.max(0, dot(n, SUN)), a = T.ground + (T.sky - T.ground) * (n[1] * 0.5 + 0.5); return css(c.map((v) => v * (T.key * nl + a) + 0.012)); };
  const defs = new Map(), grad = (c, kind) => {
    const key = kind + css(c); if (defs.has(key)) return `url(#${defs.get(key).id})`;
    const id = 'g' + defs.size, stops = kind === 'round' ? [[-0.55, 0.75, 0.35], [0.05, 0.3, 0.95], [0.85, -0.25, 0.45]] : [[-0.95, 0, 0.3], [-0.2, 0.1, 0.97], [0.95, 0, 0.3]];
    defs.set(key, { id, svg: `<linearGradient id="${id}" ${kind === 'round' ? 'x2="1" y2=".9"' : ''}>${stops.map((n, i) => `<stop offset="${[0.08, 0.5, 0.95][i]}" stop-color="${lit(c, norm(n))}"/>`).join('')}</linearGradient>` });
    return `url(#${id})`;
  };
  const f = (v) => String(Math.round(v * 10) / 10).replace(/^(-?)0\./, '$1.');
  const poly = (pts, fill, extra = '') => { const h = thin(hull(pts), 0.12); return `<path d="M${h.map((q) => f(q[0]) + ' ' + f(q[1])).join('L')}Z" fill="${fill}"${extra}/>`; };
  const faces = (it) => { const n = spin(it.r)([0, 1, 0]); return { n, front: dot(n, sub(eye, it.p)) > 0 }; };

  const ink = (it) => {
    const { n, front } = faces({ ...it }); if (!front) return '';
    const R = spin(it.r), ax = R([it.k, 0, 0]), az = R([0, 0, it.k]), o = cam(it.p), a = cam(it.p.map((v, i) => v + ax[i])), b = cam(it.p.map((v, i) => v + az[i]));
    const m = [a[0] - o[0], a[1] - o[1], b[0] - o[0], b[1] - o[1]].map((v) => (Math.round(v * 100) / 100)).join(' '), text = labels[it.cell], at2 = `transform="matrix(${m} ${f(o[0])} ${f(o[1])})"`;
    if (text === '✓') return `<path ${at2} d="M-.52 .06L-.14 .4L.52 -.36" fill="none" stroke="${it.c}" stroke-width=".3" stroke-linecap="round" stroke-linejoin="round"/>`;
    if (![...text].every((ch) => DIGITS[ch])) return '';
    const tall = Math.min(1.05, 1.5 / (text.length * 0.72)), gap = 0.2, wide = text.length * 0.64 + (text.length - 1) * gap;
    return `<g ${at2} fill="none" stroke="${it.c}" stroke-linecap="round" stroke-linejoin="round" stroke-width=".19">` + [...text].map((ch, i) => `<path transform="matrix(${f3(tall)} 0 0 ${f3(tall)} ${f3((i * (0.64 + gap) - wide / 2) * tall)} ${f3(-tall / 2)})" d="${DIGITS[ch]}"/>`).join('') + '</g>';
  };
  const f3 = (v) => Math.round(v * 1000) / 1000;
  const solid = (it) => {
    if (it.cell != null) return ink(it);
    const put = place(it), v = shape(it.s);
    if (it.s === 'person') { const body = 17 * 30; return poly(v.slice(0, body).map((q) => cam(put(q.p))), grad(it.c, 'round')) + poly(v.slice(body).map((q) => cam(put(q.p))), grad(it.c, 'round')); }
    const { n, front } = faces(it), cap = v.filter((q) => (front ? q.n[1] : -q.n[1]) > 0.72);
    if (['disc', 'bar', 'chip'].includes(it.s) && it.r[0] > 0.5) return front ? poly(cap.map((q) => cam(put(q.p))), theme === 'citron' ? css(it.c) : lit(it.c, n)) : '';
    return poly(v.map((q) => cam(put(q.p))), grad(it.c, 'side')) + poly(cap.map((q) => cam(put(q.p))), lit(it.c, front ? n : n.map((a) => -a)));
  };
  const shadow = (it, h) => { const put = place(it); return poly(shape(it.s).map((q) => { const p = put(q.p), k = Math.max(0, p[1] - h) / SUN[1]; return cam([p[0] - SUN[0] * k, h, p[2] - SUN[2] * k]); }), '#000'); };

  const flat = items.flatMap((i) => i.kids || [i]), table = items.find((i) => i.s === 'table'), top = S.TOP;
  const onTable = (i) => table && i.p[1] >= top - 0.01 && Math.hypot(i.p[0], i.p[2]) < S.TABLE, base = (i) => i.s === 'table' || i.s === 'disc' || i.cell != null || (i.s === 'chip' && !i.r[0]);
  const floor = flat.filter((i) => i.s && !onTable(i) && !['bar', 'chip', 'disc'].includes(i.s) && !(i.s === 'coin' && i.r[0] > 0.5 && theme !== 'citron')), cast = flat.filter((i) => ['coin'].includes(i.s) && onTable(i) && !i.r[0] || (table && i.s === 'person'));
  const topCap = table && shape('table').filter((q) => q.n[1] > 0.72).map((q) => cam(place(table)(q.p)));
  const rest = items.filter((i) => !(table && !i.kids && base(i)) ).sort((a, b) => cam((b.kids ? b.kids[0] : b).p)[2] - cam((a.kids ? a.kids[0] : a).p)[2]);
  let body = `<g opacity="${dark ? 0.7 : 0.16}" filter="url(#s)">${floor.map((i) => shadow(i, 0)).join('')}</g>`;
  if (table) body += [table, ...items.filter((i) => i.s === 'disc')].map(solid).join('') + items.filter((i) => i.s === 'chip' && !i.r[0]).map(solid).join('') + `<g clip-path="url(#t)" opacity="${dark ? 0.45 : 0.2}"><g filter="url(#s)">${cast.map((i) => shadow(i, top)).join('')}</g></g>` + items.filter((i) => i.cell != null).map(solid).join('');
  body += rest.map((i) => (i.kids || [i]).map(solid).join('')).join('');
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="${title}"><defs>${[...defs.values()].map((d) => d.svg).join('')}<filter id="s" x="-20%" y="-20%" width="140%" height="140%"><feGaussianBlur stdDeviation="${px / 220}"/></filter>${topCap ? `<clipPath id="t">${poly(topCap, '#000')}</clipPath>` : ''}</defs>${body}</svg>\n`;
  mkdirSync(OUT, { recursive: true }); writeFileSync(join(OUT, name + '.svg'), svg); return svg.length;
}

const circle = (o) => ({ n: 10, people: 10, you: 3, turn: 0, palette: 'noir', ...o });
const at = (month, u) => (month - 1 + u) * S.MONTH;
const story = (step, play, t, title) => ({ name: 'step-' + (step + 1), theme: 'blanc', view: S.storyView(step), labels: S.LABELS, px: 800, title, scene: (o) => S.drawStory(t, o, S.storyView(step), { step, play, palette: 'blanc' }) });
const sizes = [
  { name: 'circle', theme: 'noir', view: S.CIRCLE_VIEW, labels: S.LABELS, title: 'Ten people around a table. Each sends a coin straight to the person whose turn it is.', scene: (o) => S.drawCircle(at(3, 0.3), o, S.CIRCLE_VIEW, circle({})) },
  story(0, 0, 4, 'A lime figure beside an ID card with a tick on it.'),
  story(1, 0, 3.05, 'Seats around a table filling up, one person at a time.'),
  story(2, at(3, 0.3), 0, 'Eight people around a table sending coins straight to the third person.'),
  story(3, 0, 4.0, 'A phone with a list of payments, ticked off one by one.'),
  { name: 'coin', theme: 'citron', view: S.COIN_VIEW, labels: S.COIN_LABELS, px: 700, title: 'A black coin marked $14.', scene: (o) => S.drawPriceCoin(0.25, o, S.COIN_VIEW, {}) },
].map((a) => [a.name, draw(a)]);
console.log(sizes);
