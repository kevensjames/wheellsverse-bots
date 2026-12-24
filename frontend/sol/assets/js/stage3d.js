// MySol — stage3d.js
// A small WebGL2 renderer for the 3D savings circle: rounded coins, people,
// tables and slabs, one soft shadow, a studio reflection and a page-coloured
// floor. No library and no model files, so the whole 3D layer is a few KB.
//
// A scene is a pure function: scene(t, out, view) pushes shapes for time t.
// That keeps the motion easy to scrub, pause and test (see scenes.js).

const TAU = Math.PI * 2;

// ── small matrix kit (column-major) ─────────────────────────────────────────
function mul(a, b) {
  const o = new Float32Array(16);
  for (let c = 0; c < 4; c++) for (let r = 0; r < 4; r++) {
    o[c * 4 + r] = a[r] * b[c * 4] + a[4 + r] * b[c * 4 + 1] + a[8 + r] * b[c * 4 + 2] + a[12 + r] * b[c * 4 + 3];
  }
  return o;
}
function perspective(fovy, aspect, near, far) {
  const f = 1 / Math.tan(fovy / 2), d = 1 / (near - far);
  return new Float32Array([f / aspect, 0, 0, 0, 0, f, 0, 0, 0, 0, (near + far) * d, -1, 0, 0, 2 * near * far * d, 0]);
}
function ortho(s, near, far) {
  const d = 1 / (near - far);
  return new Float32Array([1 / s, 0, 0, 0, 0, 1 / s, 0, 0, 0, 0, 2 * d, 0, 0, 0, (near + far) * d, 1]);
}
const sub = (a, b) => [a[0] - b[0], a[1] - b[1], a[2] - b[2]];
const cross = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
const dot = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
const norm = (a) => { const l = Math.hypot(a[0], a[1], a[2]) || 1; return [a[0] / l, a[1] / l, a[2] / l]; };
function lookAt(eye, at, up) {
  const z = norm(sub(eye, at)), x = norm(cross(up, z)), y = cross(z, x);
  return new Float32Array([x[0], y[0], z[0], 0, x[1], y[1], z[1], 0, x[2], y[2], z[2], 0, -dot(x, eye), -dot(y, eye), -dot(z, eye), 1]);
}

// ── shapes ──────────────────────────────────────────────────────────────────
// Every shape sits on y = 0 with a radius (or half width) near 1.
function circleOutline(n) {
  const p = [];
  for (let i = 0; i < n; i++) { const a = -i / n * TAU; p.push([Math.cos(a), Math.sin(a), Math.cos(a), Math.sin(a)]); }
  return p;
}
function roundedPoly(corners, r, seg) {
  // corners run in the same direction as circleOutline (seen from above)
  const p = [], n = corners.length;
  for (let i = 0; i < n; i++) {
    const a = corners[(i + n - 1) % n], b = corners[i], c = corners[(i + 1) % n];
    const u = norm([a[0] - b[0], 0, a[1] - b[1]]), v = norm([c[0] - b[0], 0, c[1] - b[1]]);
    const half = Math.acos(Math.max(-1, Math.min(1, u[0] * v[0] + u[2] * v[2]))) / 2;
    const d = r / Math.sin(half), bis = norm([u[0] + v[0], 0, u[2] + v[2]]);
    const cx = b[0] + bis[0] * d, cz = b[1] + bis[2] * d;
    const t0 = [b[0] + u[0] * r / Math.tan(half) - cx, b[1] + u[2] * r / Math.tan(half) - cz];
    const t1 = [b[0] + v[0] * r / Math.tan(half) - cx, b[1] + v[2] * r / Math.tan(half) - cz];
    const a0 = Math.atan2(t0[1], t0[0]); let da = Math.atan2(t1[1], t1[0]) - a0;
    while (da > Math.PI) da -= TAU; while (da < -Math.PI) da += TAU;
    for (let k = 0; k <= seg; k++) { const an = a0 + da * k / seg, nx = Math.cos(an), nz = Math.sin(an); p.push([cx + nx * r, cz + nz * r, nx, nz]); }
  }
  return p;
}
// Push an outline up to height h with softly rounded edges.
function extrude(outline, h, bevel, q = 3) {
  const pos = [], nor = [], idx = [], n = outline.length, rings = [];
  for (let i = 0; i <= q; i++) { const a = (1 - i / q) * Math.PI / 2; rings.push([bevel * (1 - Math.cos(a)), bevel * (1 - Math.sin(a)), Math.cos(a), -Math.sin(a)]); }
  for (let i = 0; i <= q; i++) { const a = i / q * Math.PI / 2; rings.push([bevel * (1 - Math.cos(a)), h - bevel * (1 - Math.sin(a)), Math.cos(a), Math.sin(a)]); }
  for (const [d, y, c, s] of rings) for (const [x, z, nx, nz] of outline) { pos.push(x - nx * d, y, z - nz * d); nor.push(nx * c, s, nz * c); }
  for (let r = 0; r < rings.length - 1; r++) for (let i = 0; i < n; i++) {
    const a = r * n + i, b = r * n + (i + 1) % n, c = a + n, d = b + n; idx.push(a, b, c, b, d, c);
  }
  for (const [ring, y, s] of [[0, 0, -1], [rings.length - 1, h, 1]]) {
    const centre = pos.length / 3; let cx = 0, cz = 0;
    for (const p of outline) { cx += p[0] / n; cz += p[1] / n; }
    pos.push(cx, y, cz); nor.push(0, s, 0);
    for (let i = 0; i < n; i++) { const a = ring * n + i, b = ring * n + (i + 1) % n; if (s > 0) idx.push(centre, a, b); else idx.push(centre, b, a); }
  }
  return { pos, nor, idx };
}
// Spin [radius, y] profiles (bottom to top) round the y axis.
function lathe(profiles, seg) {
  const pos = [], nor = [], idx = [];
  for (const prof of profiles) {
    const base = pos.length / 3, m = prof.length;
    for (let j = 0; j < m; j++) {
      const a = prof[Math.max(0, j - 1)], b = prof[Math.min(m - 1, j + 1)];
      const [ny, nr] = [-(b[0] - a[0]), b[1] - a[1]], l = Math.hypot(ny, nr) || 1;
      for (let i = 0; i < seg; i++) { const an = -i / seg * TAU; pos.push(prof[j][0] * Math.cos(an), prof[j][1], prof[j][0] * Math.sin(an)); nor.push(nr / l * Math.cos(an), ny / l, nr / l * Math.sin(an)); }
    }
    for (let j = 0; j < m - 1; j++) for (let i = 0; i < seg; i++) {
      const a = base + j * seg + i, b = base + j * seg + (i + 1) % seg, c = a + seg, d = b + seg; idx.push(a, b, c, b, d, c);
    }
  }
  return { pos, nor, idx };
}
function personShape() {
  // Shoulders and a head, the same figure the page's drawings use.
  const body = [[0, 0], [0.3, 0], [0.335, 0.03], [0.345, 0.08]], head = [];
  for (let i = 0; i <= 12; i++) { const a = i / 12 * Math.PI / 2; body.push([0.345 * Math.cos(a) + 0.0001, 0.16 + 0.42 * Math.sin(a)]); }
  for (let i = 0; i <= 16; i++) { const a = -Math.PI / 2 + i / 16 * Math.PI; head.push([0.205 * Math.cos(a) + 0.0001, 0.83 + 0.205 * Math.sin(a)]); }
  return lathe([body, head], 30);
}
const box = (w, d) => [[-w, -d], [-w, d], [w, d], [w, -d]];
const SHAPES = {
  coin: () => extrude(circleOutline(48), 0.24, 0.07),                 // radius 1, height .24: scale evenly
  table: () => extrude(circleOutline(96), 0.075, 0.03),
  disc: () => extrude(circleOutline(96), 0.02, 0.008),
  person: personShape,
  card: () => extrude(roundedPoly(box(1, 0.64), 0.12, 6), 0.07, 0.025),
  phone: () => extrude(roundedPoly(box(0.6, 1.14), 0.15, 8), 0.09, 0.03),
  bar: () => extrude(roundedPoly(box(1, 0.12), 0.115, 6), 0.03, 0.01),
  chip: () => extrude(roundedPoly(box(1, 0.78), 0.2, 6), 0.05, 0.02),
};
export const SHAPE_NAMES = Object.keys(SHAPES);
export function buildShape(name) { return SHAPES[name](); }

// ── shaders ─────────────────────────────────────────────────────────────────
const VS = `#version 300 es
layout(location=0) in vec3 aP; layout(location=1) in vec3 aN;
layout(location=2) in vec4 m0; layout(location=3) in vec4 m1; layout(location=4) in vec4 m2; layout(location=5) in vec4 m3;
layout(location=6) in vec4 aC;
uniform mat4 uVP, uLP; uniform float uFlip;
out vec3 vP, vN, vL; out vec4 vC;
void main(){
  mat4 M = mat4(m0,m1,m2,m3); vec4 w = M*vec4(aP,1.);
  vec3 s = max(vec3(dot(m0.xyz,m0.xyz),dot(m1.xyz,m1.xyz),dot(m2.xyz,m2.xyz)), vec3(1e-6));
  vP = w.xyz; vN = mat3(M)*(aN/s); vC = aC;
  vec4 l = uLP*w; vL = l.xyz*.5+.5;
  gl_Position = uVP*vec4(w.x, w.y*uFlip, w.z, 1.);
}`;
const SHADOW = `
uniform highp sampler2DShadow uShadow;
float lit(vec3 l, float bias){
  if (l.x<0.||l.x>1.||l.y<0.||l.y>1.||l.z>1.) return 1.;
  float s = 0., e = SOFT/float(textureSize(uShadow,0).x);
  for (int x=-2;x<=2;x++) for (int y=-2;y<=2;y++) s += texture(uShadow, vec3(l.xy+vec2(x,y)*e, l.z-bias));
  return s/25.;
}`;
const FS = `#version 300 es
precision highp float;
in vec3 vP, vN, vL; in vec4 vC; out vec4 o;
uniform vec3 uEye, uSun, uSky, uGround; uniform float uKey, uGlow;
${SHADOW.replace('SOFT', '1.4')}
vec3 room(vec3 r){
  vec3 c = mix(uGround, uSky, smoothstep(-.25,.85,r.y));
  c += uGlow*1.5*smoothstep(.80,.93,dot(r, normalize(vec3(-.45,.8,.35))));
  c += uGlow*.9*smoothstep(.10,.02,abs(r.x*.82+r.z*.3-.62))*smoothstep(-.05,.35,r.y);
  return c;
}
void main(){
  vec3 N = normalize(vN), V = normalize(uEye-vP); if (dot(N,V)<0.) N = -N;
  float nl = max(dot(N,uSun),0.), s = lit(vL, .0022);
  float near = .62+.38*smoothstep(0.,.45,vP.y);
  vec3 c = vC.rgb*(uKey*nl*s + mix(uGround,uSky,N.y*.5+.5)*near);
  float f = .045+.955*pow(1.-max(dot(N,V),0.),5.), g = vC.a;
  c += room(reflect(-V,N))*f*mix(.35,1.,g)*near;
  c += pow(max(dot(N,normalize(uSun+V)),0.),mix(18.,140.,g))*g*.55*s;
  o = vec4(pow(min(c,vec3(1.)),vec3(1./2.2)),1.);
}`;
const FLOOR_VS = `#version 300 es
layout(location=0) in vec3 aP; uniform mat4 uVP, uLP; uniform float uSize; out vec3 vP, vL;
void main(){ vP = vec3(aP.x*uSize, 0., aP.z*uSize); vec4 l = uLP*vec4(vP,1.); vL = l.xyz*.5+.5; gl_Position = uVP*vec4(vP,1.); }`;
const FLOOR_FS = `#version 300 es
precision highp float;
in vec3 vP, vL; out vec4 o;
uniform vec3 uBg, uPool, uShade; uniform float uMirror, uReach;
${SHADOW.replace('SOFT', '2.4')}
void main(){
  float d = length(vP.xz)/uReach, pool = exp(-d*d*2.2), s = lit(vL, .003);
  vec3 c = mix(uBg, uPool, pool); c = mix(mix(c, uShade, .85*smoothstep(1.7,.8,d)), c, s);
  o = vec4(c, 1.-uMirror*smoothstep(1.25,.35,d));
}`;
const LABEL_VS = `#version 300 es
layout(location=0) in vec3 aP;
layout(location=2) in vec4 m0; layout(location=3) in vec4 m1; layout(location=4) in vec4 m2; layout(location=5) in vec4 m3;
layout(location=6) in vec4 aC; uniform mat4 uVP; uniform float uGrid; out vec2 vT; out vec3 vC;
void main(){ float i = floor(aC.a+.5); vec2 cell = vec2(mod(i,uGrid), floor(i/uGrid));
  vT = (cell+aP.xz*.5+.5)/uGrid; vC = aC.rgb; gl_Position = uVP*(mat4(m0,m1,m2,m3)*vec4(aP.x,0.,aP.z,1.)); }`;
const LABEL_FS = `#version 300 es
precision highp float;
in vec2 vT; in vec3 vC; out vec4 o; uniform sampler2D uInk;
void main(){ float a = texture(uInk,vT).a; if (a<.01) discard; o = vec4(vC,a); }`;

export const hex = (h) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16) / 255);
const linear = (h) => hex(h).map((v) => Math.pow(v, 2.2));

// Page colours the floor has to melt into, and the light that suits each.
export const THEMES = {
  noir: { bg: '#0B0B0C', pool: '#232327', shade: '#050506', mirror: 0.34, reach: 6.2, key: 0.8, sky: 0.42, ground: 0.06, glow: 1 },
  blanc: { bg: '#FFFFFF', pool: '#FFFFFF', shade: '#C9CAD0', mirror: 0.1, reach: 6.2, key: 0.62, sky: 0.62, ground: 0.34, glow: 0.9 },
  citron: { bg: '#C6F432', pool: '#C6F432', shade: '#9CC41B', mirror: 0.16, reach: 5.2, key: 0.8, sky: 0.5, ground: 0.2, glow: 1 },
};

const FLOATS = 20, MAX = 128;

export class Stage {
  // canvas: element; theme: key of THEMES; labels: strings drawn into the ink atlas
  constructor(canvas, { theme = 'noir', labels = [], font = '700 100px sans-serif' } = {}) {
    const gl = canvas.getContext('webgl2', { alpha: false, antialias: true, powerPreference: 'default' });
    if (!gl) throw new Error('no-webgl2');
    this.canvas = canvas; this.gl = gl; this.theme = THEMES[theme];
    this.colour = new Map(); this.meshes = {}; this.scale = 1;
    this.programs = { solid: this.program(VS, FS), floor: this.program(FLOOR_VS, FLOOR_FS), label: this.program(LABEL_VS, LABEL_FS) };
    for (const n of SHAPE_NAMES) this.meshes[n] = this.mesh(buildShape(n));
    this.meshes.label = this.mesh({ pos: [-1, 0, -1, -1, 0, 1, 1, 0, 1, 1, 0, -1], nor: [0, 1, 0, 0, 1, 0, 0, 1, 0, 0, 1, 0], idx: [0, 1, 2, 0, 2, 3] });
    this.makeShadow(1024); this.makeInk(labels, font);
    this.out = { add: this.add.bind(this), label: this.label.bind(this) };
    this.resize();
  }

  program(vs, fs) {
    const gl = this.gl, p = gl.createProgram();
    for (const [type, src] of [[gl.VERTEX_SHADER, vs], [gl.FRAGMENT_SHADER, fs]]) {
      const s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s);
      if (!gl.getShaderParameter(s, gl.COMPILE_STATUS) && !gl.isContextLost()) throw new Error('shader: ' + gl.getShaderInfoLog(s));
      gl.attachShader(p, s);
    }
    gl.linkProgram(p);
    if (!gl.getProgramParameter(p, gl.LINK_STATUS) && !gl.isContextLost()) throw new Error('link: ' + gl.getProgramInfoLog(p));
    const u = {}, n = gl.getProgramParameter(p, gl.ACTIVE_UNIFORMS) || 0;
    for (let i = 0; i < n; i++) { const name = gl.getActiveUniform(p, i).name; u[name] = gl.getUniformLocation(p, name); }
    return { p, u };
  }

  mesh({ pos, nor, idx }) {
    const gl = this.gl, vao = gl.createVertexArray(); gl.bindVertexArray(vao);
    for (const [loc, data] of [[0, pos], [1, nor]]) {
      gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer()); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(data), gl.STATIC_DRAW);
      gl.enableVertexAttribArray(loc); gl.vertexAttribPointer(loc, 3, gl.FLOAT, false, 0, 0);
    }
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, gl.createBuffer()); gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, new Uint16Array(idx), gl.STATIC_DRAW);
    const data = new Float32Array(MAX * FLOATS), buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf); gl.bufferData(gl.ARRAY_BUFFER, data.byteLength, gl.DYNAMIC_DRAW);
    for (let i = 0; i < 5; i++) { gl.enableVertexAttribArray(2 + i); gl.vertexAttribPointer(2 + i, 4, gl.FLOAT, false, FLOATS * 4, i * 16); gl.vertexAttribDivisor(2 + i, 1); }
    gl.bindVertexArray(null);
    return { vao, buf, data, count: 0, n: idx.length };
  }

  makeShadow(size) {
    const gl = this.gl, tex = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, tex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.DEPTH_COMPONENT24, size, size, 0, gl.DEPTH_COMPONENT, gl.UNSIGNED_INT, null);
    for (const [k, v] of [[gl.TEXTURE_MIN_FILTER, gl.LINEAR], [gl.TEXTURE_MAG_FILTER, gl.LINEAR], [gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE], [gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE], [gl.TEXTURE_COMPARE_MODE, gl.COMPARE_REF_TO_TEXTURE], [gl.TEXTURE_COMPARE_FUNC, gl.LEQUAL]]) gl.texParameteri(gl.TEXTURE_2D, k, v);
    const fb = gl.createFramebuffer(); gl.bindFramebuffer(gl.FRAMEBUFFER, fb);
    gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.DEPTH_ATTACHMENT, gl.TEXTURE_2D, tex, 0);
    gl.drawBuffers([gl.NONE]); gl.readBuffer(gl.NONE);
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    this.shadow = { tex, fb, size };
  }

  // Numbers and words go into one texture, one square cell each.
  makeInk(labels, font) {
    const gl = this.gl, grid = Math.max(1, Math.ceil(Math.sqrt(labels.length))), cell = labels.length <= 4 ? 512 : 128;
    const c = document.createElement('canvas'); c.width = c.height = grid * cell;
    const x = c.getContext('2d'); x.textAlign = 'center'; x.textBaseline = 'alphabetic'; x.fillStyle = '#fff';
    labels.forEach((text, i) => {
      if (text === '\u2713') {   // a tick, drawn so it never depends on a font
        const ox = i % grid * cell, oy = Math.floor(i / grid) * cell; x.strokeStyle = '#fff'; x.lineWidth = cell * 0.15; x.lineCap = x.lineJoin = 'round';
        x.beginPath(); x.moveTo(ox + cell * 0.24, oy + cell * 0.53); x.lineTo(ox + cell * 0.43, oy + cell * 0.7); x.lineTo(ox + cell * 0.76, oy + cell * 0.32); x.stroke(); return;
      }
      x.font = font; const m = x.measureText(text), wide = Math.max(1, m.width / 100);
      const px = Math.min(cell * 0.8 / wide, cell * 0.74); x.font = font.replace('100px', px.toFixed(1) + 'px');
      const k = x.measureText(text), up = k.actualBoundingBoxAscent, down = k.actualBoundingBoxDescent;
      x.fillText(text, (i % grid + 0.5) * cell, (Math.floor(i / grid) + 0.5) * cell + (up - down) / 2);
    });
    this.ink = gl.createTexture(); this.grid = grid;
    gl.bindTexture(gl.TEXTURE_2D, this.ink); gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, false);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, c); gl.generateMipmap(gl.TEXTURE_2D);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
    const aniso = gl.getExtension('EXT_texture_filter_anisotropic');
    if (aniso) gl.texParameterf(gl.TEXTURE_2D, aniso.TEXTURE_MAX_ANISOTROPY_EXT, 4);
  }

  tint(c) { let v = this.colour.get(c); if (!v) this.colour.set(c, v = linear(c)); return v; }

  // shape, [x,y,z], scale (number or [x,y,z]), colour (hex or [r,g,b] linear), gloss 0..1, rotation [x,y,z]
  add(shape, p, s, colour, gloss = 0.5, rot = null) {
    const m = this.meshes[shape]; if (!m || m.count >= MAX) return;
    const c = typeof colour === 'string' ? this.tint(colour) : colour;
    this.write(m, p, s, rot, c[0], c[1], c[2], gloss);
  }
  // Flat ink on a surface; colour is taken as it is (no lighting).
  label(cell, p, size, colour, rot = null) {
    const m = this.meshes.label; if (m.count >= MAX) return; const c = hex(colour);
    this.write(m, p, size, rot, c[0], c[1], c[2], cell);
  }
  write(m, p, s, rot, r, g, b, a) {
    const sx = s.length ? s[0] : s, sy = s.length ? s[1] : s, sz = s.length ? s[2] : s, o = m.count++ * FLOATS, d = m.data;
    if (rot) {
      const cx = Math.cos(rot[0]), nx = Math.sin(rot[0]), cy = Math.cos(rot[1]), ny = Math.sin(rot[1]), cz = Math.cos(rot[2] || 0), nz = Math.sin(rot[2] || 0);
      // R = Ry * Rx * Rz
      d[o] = (cy * cz + ny * nx * nz) * sx; d[o + 1] = cx * nz * sx; d[o + 2] = (-ny * cz + cy * nx * nz) * sx;
      d[o + 4] = (-cy * nz + ny * nx * cz) * sy; d[o + 5] = cx * cz * sy; d[o + 6] = (ny * nz + cy * nx * cz) * sy;
      d[o + 8] = ny * cx * sz; d[o + 9] = -nx * sz; d[o + 10] = cy * cx * sz;
    } else { d[o] = sx; d[o + 1] = d[o + 2] = 0; d[o + 4] = 0; d[o + 5] = sy; d[o + 6] = 0; d[o + 8] = d[o + 9] = 0; d[o + 10] = sz; }
    d[o + 3] = d[o + 7] = d[o + 11] = 0; d[o + 12] = p[0]; d[o + 13] = p[1]; d[o + 14] = p[2]; d[o + 15] = 1;
    d[o + 16] = r; d[o + 17] = g; d[o + 18] = b; d[o + 19] = a;
  }

  resize() {
    const c = this.canvas, dpr = Math.min(window.devicePixelRatio || 1, c.clientWidth > 700 ? 1.75 : 2) * this.scale;
    const w = Math.max(2, Math.round(c.clientWidth * dpr)), h = Math.max(2, Math.round(c.clientHeight * dpr));
    if (c.width !== w || c.height !== h) { c.width = w; c.height = h; }
    this.aspect = w / h;
  }

  // view: { azimuth, elevation, width, height, target:[x,y,z], fov } — the camera backs
  // off until `width` x `height` world units fit the canvas, whatever its shape.
  render(scene, t, view) {
    const gl = this.gl, T = this.theme; if (gl.isContextLost()) return;
    for (const k in this.meshes) this.meshes[k].count = 0;
    scene(t, this.out, view);
    const fov = view.fov || 0.5, half = Math.tan(fov / 2), at = view.target || [0, 0, 0];
    const dist = Math.max(view.height / 2 / half, view.width / 2 / (half * this.aspect));
    const ce = Math.cos(view.elevation), eye = [at[0] + dist * ce * Math.sin(view.azimuth), at[1] + dist * Math.sin(view.elevation), at[2] + dist * ce * Math.cos(view.azimuth)];
    const VP = mul(perspective(fov, this.aspect, 0.5, dist + 40), lookAt(eye, at, [0, 1, 0]));
    const sun = norm([-0.42 + 0.25 * Math.sin(view.azimuth), 1, 0.42]), reach = T.reach;
    const LP = mul(ortho(reach, 1, 26), lookAt([sun[0] * 13, sun[1] * 13, sun[2] * 13], [0, 0, 0], [0, 0, -1]));
    for (const k in this.meshes) { const m = this.meshes[k]; if (m.count) { gl.bindBuffer(gl.ARRAY_BUFFER, m.buf); gl.bufferSubData(gl.ARRAY_BUFFER, 0, m.data, 0, m.count * FLOATS); } }

    const solids = (flip, vp) => {
      const { p, u } = this.programs.solid; gl.useProgram(p);
      gl.uniformMatrix4fv(u.uVP, false, vp); gl.uniformMatrix4fv(u.uLP, false, LP); gl.uniform1f(u.uFlip, flip);
      gl.uniform3fv(u.uEye, eye); gl.uniform3fv(u.uSun, sun); gl.uniform1f(u.uKey, T.key); gl.uniform1f(u.uGlow, T.glow);
      gl.uniform3f(u.uSky, T.sky, T.sky, T.sky * 1.02); gl.uniform3f(u.uGround, T.ground, T.ground, T.ground);
      gl.uniform1i(u.uShadow, 0);
      for (const n of SHAPE_NAMES) { const m = this.meshes[n]; if (m.count) { gl.bindVertexArray(m.vao); gl.drawElementsInstanced(gl.TRIANGLES, m.n, gl.UNSIGNED_SHORT, 0, m.count); } }
    };
    gl.enable(gl.DEPTH_TEST); gl.depthMask(true); gl.disable(gl.BLEND); gl.disable(gl.CULL_FACE);

    // 1. depth from the light. No texture is bound while its own framebuffer is drawn to.
    gl.activeTexture(gl.TEXTURE0); gl.bindTexture(gl.TEXTURE_2D, null);
    gl.bindFramebuffer(gl.FRAMEBUFFER, this.shadow.fb); gl.viewport(0, 0, this.shadow.size, this.shadow.size); gl.clear(gl.DEPTH_BUFFER_BIT);
    solids(1, LP);
    gl.bindFramebuffer(gl.FRAMEBUFFER, null); gl.viewport(0, 0, this.canvas.width, this.canvas.height);
    gl.bindTexture(gl.TEXTURE_2D, this.shadow.tex);

    // 2. reflection, then the page-coloured floor over it, then the real thing
    const bg = hex(T.bg); gl.clearColor(bg[0], bg[1], bg[2], 1); gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    if (T.mirror) { solids(-1, VP); gl.clear(gl.DEPTH_BUFFER_BIT); }
    const f = this.programs.floor; gl.useProgram(f.p); gl.enable(gl.BLEND); gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA); gl.depthMask(false);
    gl.uniformMatrix4fv(f.u.uVP, false, VP); gl.uniformMatrix4fv(f.u.uLP, false, LP); gl.uniform1f(f.u.uSize, 60);
    gl.uniform3fv(f.u.uBg, bg); gl.uniform3fv(f.u.uPool, hex(T.pool)); gl.uniform3fv(f.u.uShade, hex(T.shade));
    gl.uniform1f(f.u.uMirror, T.mirror); gl.uniform1f(f.u.uReach, reach); gl.uniform1i(f.u.uShadow, 0);
    gl.bindVertexArray(this.meshes.label.vao); gl.drawElements(gl.TRIANGLES, 6, gl.UNSIGNED_SHORT, 0);
    gl.disable(gl.BLEND); gl.depthMask(true); solids(1, VP);

    // 3. ink
    const m = this.meshes.label;
    if (m.count) {
      const { p, u } = this.programs.label; gl.useProgram(p); gl.enable(gl.BLEND); gl.enable(gl.CULL_FACE); gl.depthMask(false);
      gl.bindTexture(gl.TEXTURE_2D, this.ink); gl.uniform1i(u.uInk, 0); gl.uniform1f(u.uGrid, this.grid); gl.uniformMatrix4fv(u.uVP, false, VP);
      gl.bindVertexArray(m.vao); gl.drawElementsInstanced(gl.TRIANGLES, 6, gl.UNSIGNED_SHORT, 0, m.count);
      gl.disable(gl.CULL_FACE); gl.disable(gl.BLEND); gl.depthMask(true);
    }
    gl.bindVertexArray(null);
  }
}
