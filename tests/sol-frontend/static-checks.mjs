// SOL member app — static regression checks (pure Node, zero dependencies).
//   node frontend/sol/app/tests/static-checks.mjs
//
// The app is a BUILDLESS multi-file split: 19 classic <script src> files that
// share ONE global scope (not ES modules). Per-file syntax passing is necessary
// but NOT sufficient — two files each declaring a top-level `let x` parse alone
// yet throw "Identifier 'x' has already been declared" when the browser loads
// them together. These checks catch exactly that, on every change.
import { readFileSync, writeFileSync, unlinkSync } from 'node:fs';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const APP = join(HERE, '..', '..', 'frontend', 'sol', 'app');   // repo/frontend/sol/app
const HTML = join(APP, '..', 'app.html');                       // frontend/sol/app.html

let fails = 0;
const fail = (m) => { fails++; console.log('  ✗', m); };
const ok = (m) => console.log('  ✓', m);
const check = (file) => execFileSync(process.execPath, ['--check', file], { stdio: 'pipe' });

// 1. Load order comes from app.html itself (single source of truth).
const html = readFileSync(HTML, 'utf8');
const order = [...html.matchAll(/<script src="\/sol\/app\/([^"]+?)"><\/script>/g)].map(m => m[1]);
if (order.length < 15) fail(`expected the full module list in app.html, found ${order.length}`);
else ok(`load order read from app.html (${order.length} modules)`);

// 2. Per-file syntax.
console.log('\n[1] per-file syntax (node --check)');
let synOk = true;
for (const rel of order) {
  try { check(join(APP, rel)); }
  catch (e) { synOk = false; fail(`syntax: ${rel}\n${e.stderr}`); }
}
if (synOk) ok('all files parse');

// 3. Concatenation parse — the global-scope collision gate.
console.log('\n[2] concatenation parse (shared global scope)');
const concat = order.map(rel => `// ==== ${rel} ====\n` + readFileSync(join(APP, rel), 'utf8')).join('\n');
const tmp = join(HERE, '.concat.tmp.js');
try {
  writeFileSync(tmp, concat);
  check(tmp);
  ok('concat parses — no duplicate top-level let/const/class across the split');
} catch (e) {
  fail(`concat parse failed (a top-level identifier is declared in two files):\n${e.stderr}`);
} finally { try { unlinkSync(tmp); } catch {} }

// 4. Duplicate top-level symbol scan — two `function foo(){}` in different files
// is LEGAL (second silently wins) but is almost always an accidental clobber, and
// check [2] can't catch it (duplicate function/var don't throw). Duplicate
// let/const/class ARE caught by [2]; this scan is the extra net for function/var.
// Column-0 declarations only (the codebase's convention for globals); generators
// included. Multi-declarations (`let a, b`) intentionally not split — a colliding
// name in one is still caught by [2].
console.log('\n[3] duplicate top-level symbol scan');
const seen = new Map();
const dups = [];
for (const rel of order) {
  const src = readFileSync(join(APP, rel), 'utf8');
  for (const m of src.matchAll(/^(?:async\s+function\*?|function\*?|const|let|var|class)\s+([A-Za-z_$][\w$]*)/gm)) {
    const name = m[1];
    if (seen.has(name)) dups.push(`${name}  (${seen.get(name)} + ${rel})`);
    else seen.set(name, rel);
  }
}
if (dups.length) dups.forEach(d => fail(`duplicate top-level symbol: ${d}`));
else ok(`no duplicate top-level symbols (${seen.size} unique)`);

// 5. Member session storage (core/session.js). Every page that reads or writes the member
// session loads core/session.js first, and nothing deletes a stored session except the
// user's own sign-out (logout()) and a sign-in replacing it (_solWriteSession): a tab's
// copy of localStorage can be behind the others', so a delete decided from it can remove
// a newer session (review 3, RV3-N1).
console.log('\n[4] member session storage');
const sessionIdx = order.indexOf('core/session.js'), stateIdx = order.indexOf('core/state.js');
if (sessionIdx === -1 || sessionIdx > stateIdx) fail(`app.html must load core/session.js before core/state.js (order: ${order.slice(0, 4).join(', ')})`);
else ok('app.html loads core/session.js before core/state.js');
const indexHtml = readFileSync(join(APP, '..', 'index.html'), 'utf8');
const tagAt = indexHtml.indexOf('<script src="/sol/app/core/session.js"></script>'), finishAt = indexHtml.indexOf('function finishAuth(');
if (tagAt === -1 || finishAt === -1 || tagAt > finishAt) fail('index.html must load core/session.js before the script with finishAuth()');
else ok('index.html loads core/session.js before finishAuth()');
const bodyOf = (src, name) => { const i = src.indexOf(`function ${name}(`); return i === -1 ? '' : src.slice(i, src.indexOf('\n}\n', i) + 2); };
const allowed = { 'core/router.js': ['logout'], 'core/session.js': ['_solWriteSession'] };
let deletes = 0;
for (const rel of order) {
  const src = readFileSync(join(APP, rel), 'utf8');
  const all = (src.match(/removeItem\(\s*['"]sol_(?:token|refresh)['"]\s*\)/g) || []).length;
  const inAllowed = (allowed[rel] || []).reduce((n, fn) => n + (bodyOf(src, fn).match(/removeItem\(\s*['"]sol_(?:token|refresh)['"]\s*\)/g) || []).length, 0);
  if (all > inAllowed) { deletes++; fail(`${rel}: deletes a stored member token outside ${JSON.stringify(allowed[rel] || [])} (${all - inAllowed} place(s))`); }
}
if (!deletes) ok('stored member tokens are deleted only by logout() and when a sign-in replaces them');

// 6. Security headers for the Sol pages (frontend/_headers, Cloudflare Pages syntax).
// Pages applies every rule whose pattern matches the request path (a splat `*` matches
// greedily) and joins a header set by two rules with ", ", so each header must come
// from exactly one rule. /sol (the sign-in page, a 200 rewrite) and /sol/* are both
// covered; the headers stay off the rest of the site.
console.log('\n[5] Sol security headers (frontend/_headers)');
const headersSrc = readFileSync(join(APP, '..', '..', '_headers'), 'utf8');
const rules = [];
for (const raw of headersSrc.split('\n')) {
  const line = raw.replace(/\s+$/, '');
  if (!line || line.trimStart().startsWith('#')) continue;
  if (!/^\s/.test(line)) { rules.push({ pattern: line.trim(), headers: [] }); continue; }
  const i = line.indexOf(':');
  if (rules.length && i > 0) rules[rules.length - 1].headers.push([line.slice(0, i).trim().toLowerCase(), line.slice(i + 1).trim()]);
}
const toRe = p => new RegExp('^' + p.replace(/[.+?^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*').replace(/:[A-Za-z]\w*/g, '[^/]+') + '$');
const headersFor = path => {
  const out = {};
  for (const r of rules) if (toRe(r.pattern).test(path)) for (const [k, v] of r.headers) out[k] = k in out ? out[k] + ', ' + v : v;
  return out;
};
const solPaths = ['/sol', '/sol/', '/sol/index.html', '/sol/app', '/sol/app.html', '/sol/admin', '/sol/admin.html', '/sol/app/core/api.js', '/sol/sol-design-system.css'];
const csp = ["frame-ancestors 'none'", "object-src 'none'", "base-uri 'self'", "form-action 'self'"];
let hdrFails = 0;
const hfail = m => { hdrFails++; fail(m); };
for (const p of solPaths) {
  const h = headersFor(p);
  const policy = (h['content-security-policy'] || '').split(';').map(s => s.trim()).filter(Boolean);
  if (h['x-frame-options'] !== 'DENY') hfail(`${p}: X-Frame-Options must be exactly DENY (got ${JSON.stringify(h['x-frame-options'])})`);
  for (const d of csp) if (!policy.includes(d)) hfail(`${p}: Content-Security-Policy must include ${d} (got ${JSON.stringify(h['content-security-policy'])})`);
  if (policy.length !== csp.length) hfail(`${p}: Content-Security-Policy must be exactly ${csp.join('; ')} (got ${JSON.stringify(h['content-security-policy'])})`);
  if (h['x-content-type-options'] !== 'nosniff') hfail(`${p}: X-Content-Type-Options must be exactly nosniff (got ${JSON.stringify(h['x-content-type-options'])})`);
  if (h['referrer-policy'] !== 'strict-origin-when-cross-origin') hfail(`${p}: Referrer-Policy must be strict-origin-when-cross-origin (got ${JSON.stringify(h['referrer-policy'])})`);
  if (h['permissions-policy'] !== 'camera=(), microphone=(), geolocation=()') hfail(`${p}: Permissions-Policy must be camera=(), microphone=(), geolocation=() (got ${JSON.stringify(h['permissions-policy'])})`);
  // No includeSubDomains or preload: those reach other hosts and are hard to undo.
  if (h['strict-transport-security'] !== 'max-age=31536000') hfail(`${p}: Strict-Transport-Security must be exactly max-age=31536000 (got ${JSON.stringify(h['strict-transport-security'])})`);
}
if (!hdrFails) ok(`each Sol path gets every security header exactly once (${solPaths.join(', ')})`);
// The existing cache rule for the app modules is unchanged (not joined with another value).
const cc = headersFor('/sol/app/core/api.js')['cache-control'];
if (cc !== 'public, max-age=0, must-revalidate') fail(`/sol/app/* Cache-Control changed (got ${JSON.stringify(cc)})`);
else ok('/sol/app/* keeps its single Cache-Control value');
// Scoped to Sol: other pages on the shared origin do not get them.
const leaked = ['/index.html', '/chat.html', '/admin/index.html', '/solar.html'].filter(p => { const h = headersFor(p); return h['x-frame-options'] || h['content-security-policy'] || h['strict-transport-security']; });
if (leaked.length) fail(`Sol security headers also apply outside /sol: ${leaked.join(', ')}`);
else ok('the headers apply only to /sol and /sol/*');
// frame-ancestors 'none' and DENY are safe only while no page of the site frames Sol.
const FRONTEND = join(APP, '..', '..');
let framers = '';
try { framers = execFileSync('grep', ['-rlE', '--include=*.html', '--include=*.js', '<iframe[^>]+src=["\'][^"\']*/sol', FRONTEND], { encoding: 'utf8' }).trim(); }
catch (e) { if (e.status !== 1) throw e; }   // grep exits 1 when nothing matches
if (framers) fail(`a page frames /sol, which the headers would block: ${framers}`);
else ok('no page of the site frames /sol');

console.log(`\n${fails ? '✗ ' + fails + ' FAILURE(S)' : '✓ all static checks passed'}`);
process.exit(fails ? 1 : 0);
