// Draws MySol's illustrations (frontend/sol/assets/art/*.svg) with the page's own
// 3D engine, so the still picture under each canvas matches what plays over it.
//   node scripts/sol_site_art.mjs
import { writeFileSync, mkdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import * as S from '../frontend/sol/assets/js/scenes.js';
import { paint } from '../frontend/sol/assets/js/stage3d.js';

const OUT = join(dirname(fileURLToPath(import.meta.url)), '../frontend/sol/assets/art');
const round = (v, k) => String(Math.round(v * k) / k).replace(/^(-?)0\./, '$1.');
const f = (v) => round(v, 10), f3 = (v) => round(v, 1000);

// Drop points that sit on the line between their neighbours.
function thin(h, tol) {
  const keep = [h[0]]; let last = 0;
  for (let i = 1; i < h.length; i++) {
    const a = h[last], c = h[(i + 1) % h.length], l = Math.hypot(c[0] - a[0], c[1] - a[1]) || 1; let worst = 0;
    for (let k = last + 1; k <= i; k++) worst = Math.max(worst, Math.abs((c[0] - a[0]) * (a[1] - h[k][1]) - (a[0] - h[k][0]) * (c[1] - a[1])) / l);
    if (worst > tol) { keep.push(h[i]); last = i; }
  }
  return keep;
}

// Our own round-stroke numerals on a .64 x 1 box: a picture can't load the page's font.
const DIGITS = {
  0: 'M.32 .06C.02 .06 .02 .94 .32 .94C.62 .94 .62 .06 .32 .06Z', 1: 'M.14 .25L.38 .06V.94', 2: 'M.08 .28C.1 -.02 .58 0 .56 .32C.55 .52 .24 .7 .08 .94H.58',
  3: 'M.08 .14C.24 0 .56 .04 .54 .27C.53 .42 .4 .47 .26 .47C.44 .47 .58 .55 .57 .72C.56 1 .2 .99 .06 .84', 4: 'M.46 .94V.06L.05 .68H.6',
  5: 'M.53 .06H.16L.12 .45C.28 .34 .59 .38 .58 .66C.57 .99 .2 .99 .06 .83', 6: 'M.5 .06C.22 .2 .06 .45 .06 .66C.06 1.03 .58 1.03 .58 .66C.58 .33 .12 .34 .07 .62',
  7: 'M.07 .06H.57L.22 .94', 8: 'M.32 .06C.04 .06 .04 .47 .32 .47C.6 .47 .6 .06 .32 .06ZM.32 .47C-.02 .47 -.02 .94 .32 .94C.66 .94 .66 .47 .32 .47Z',
  9: 'M.14 .94C.42 .8 .58 .55 .58 .34C.58 -.03 .06 -.03 .06 .34C.06 .67 .52 .66 .57 .38', $: 'M.54 .24C.44 .06 .1 .08 .1 .29C.1 .55 .56 .42 .56 .7C.56 .94 .16 .95 .06 .74M.32 -.08V1.08',
};

class Svg {
  constructor() { this.defs = new Map(); this.body = []; }
  use(key, svg) { if (!this.defs.has(key)) this.defs.set(key, svg('d' + this.defs.size)); return 'd' + [...this.defs.keys()].indexOf(key); }
  path(pts) {   // through the middles of the edges, like the canvas does
    const p = thin(pts, 0.11), n = p.length, mid = (a, b) => f((a[0] + b[0]) / 2) + ' ' + f((a[1] + b[1]) / 2);
    return 'M' + mid(p[n - 1], p[0]) + p.map((q, i) => `Q${f(q[0])} ${f(q[1])} ${mid(q, p[(i + 1) % n])}`).join('') + 'Z';
  }
  shape(pts, fill) {
    if (pts.length < 3) return;
    if (fill.ramp) {
      const id = this.use(fill.ramp.join() + fill.flat, (i) => `<linearGradient id="${i}"${fill.flat ? '' : ' x2="1" y2=".9"'}>${fill.ramp.map((c, k) => `<stop offset="${[0.08, 0.5, 0.95][k]}" stop-color="${c}"/>`).join('')}</linearGradient>`);
      fill = `url(#${id})`;
    }
    this.body.push(`<path d="${this.path(pts)}" fill="${fill}"/>`);
  }
  ball(x, y, r, ramp) {
    const id = this.use('b' + ramp.join(), (i) => `<radialGradient id="${i}" cx=".45" cy=".45" r=".575" fx=".31" fy=".29">${ramp.map((c, k) => `<stop offset="${[0, 0.55, 1][k]}" stop-color="${c}"/>`).join('')}</radialGradient>`);
    this.body.push(`<circle cx="${f(x)}" cy="${f(y)}" r="${f(r)}" fill="url(#${id})"/>`);
  }
  glow(o, r, tilt, colour) {
    const id = this.use('glow', (i) => `<radialGradient id="${i}"><stop stop-color="${colour}"/><stop offset="1" stop-color="${colour}" stop-opacity="0"/></radialGradient>`);
    this.body.push(`<ellipse cx="${f(o[0])}" cy="${f(o[1])}" rx="${f(r)}" ry="${f(r * Math.sin(tilt))}" fill="url(#${id})"/>`);
  }
  shadows(list, alpha, inside) {
    const soft = this.use('soft', (i) => `<filter id="${i}" x="-20%" y="-20%" width="140%" height="140%"><feGaussianBlur stdDeviation="4"/></filter>`);
    const clip = inside && this.use('clip', (i) => `<clipPath id="${i}"><path d="${this.path(inside)}"/></clipPath>`);
    this.body.push(`<g opacity="${alpha}"${clip ? ` clip-path="url(#${clip})"` : ''}><path filter="url(#${soft})" d="${list.filter((p) => p.length > 2).map((p) => this.path(p)).join('')}"/></g>`);
  }
  ink(text, m, colour) {
    const put = `transform="matrix(${m.map((v) => round(v, 100)).join(' ')})" fill="none" stroke="${colour}" stroke-linecap="round" stroke-linejoin="round"`;
    if (text === '✓') { this.body.push(`<path ${put} stroke-width=".3" d="M-.52 .06L-.14 .4L.52 -.36"/>`); return; }
    if (![...text].every((c) => DIGITS[c])) return;
    const tall = Math.min(1.05, 1.5 / (text.length * 0.72)), gap = 0.2, wide = text.length * 0.64 + (text.length - 1) * gap;
    this.body.push(`<g ${put} stroke-width=".19">${[...text].map((c, i) => `<path transform="matrix(${f3(tall)} 0 0 ${f3(tall)} ${f3((i * (0.64 + gap) - wide / 2) * tall)} ${f3(-tall / 2)})" d="${DIGITS[c]}"/>`).join('')}</g>`);
  }
}

function draw(name, px, theme, view, labels, title, scene, t = 0) {
  const sink = new Svg(), H = Math.round(px * view.height / view.width);
  paint(sink, px, H, theme, scene, t, view, labels);
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${px} ${H}" role="img" aria-label="${title}"><defs>${[...sink.defs.values()].join('')}</defs>${sink.body.join('')}</svg>\n`;
  mkdirSync(OUT, { recursive: true }); writeFileSync(join(OUT, name + '.svg'), svg);
  console.log(name, px, 'x', H, svg.length);
}

const month = (m, u) => (m - 1 + u) * S.MONTH, ten = { n: 10, people: 10, you: 3, turn: 0, palette: 'noir' };
const step = (k, play, t, title) => draw('step-' + (k + 1), 800, 'blanc', S.storyView(k), S.LABELS, title, (time, out, view) => S.drawStory(time, out, view, { step: k, play, palette: 'blanc' }), t);
draw('circle', 900, 'noir', S.CIRCLE_VIEW, S.LABELS, 'Ten people around a table. Each sends a coin straight to the person whose turn it is.', (t, out, view) => S.drawCircle(t, out, view, ten), month(3, 0.3));
step(0, 0, 4, 'A lime figure beside an ID card with a tick on it.');
step(1, 0, 3.05, 'Seats around a table filling up, one person at a time.');
step(2, month(3, 0.3), 0, 'Eight people around a table sending coins straight to the third person.');
step(3, 0, 4, 'A phone with a list of payments, ticked off one by one.');
draw('coin', 700, 'citron', S.COIN_VIEW, S.COIN_LABELS, 'A black coin marked $14.', (t, out, view) => S.drawPriceCoin(t, out, view, {}), 0.25);
