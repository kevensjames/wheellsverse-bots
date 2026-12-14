// Admin sign-in must not show the typed password's length (pure Node, no network).
//   node tests/sol-frontend/admin-login-pwlen.test.mjs
//
// Loads the REAL inline script of frontend/sol/admin.html in a vm sandbox (stub DOM,
// in-memory storage, scripted fetch; the API constant is rewritten to a reserved
// .invalid host that is never contacted), runs its DOMContentLoaded handler and drives
// the real adminLogin(). Synthetic credentials only. Checks:
//   1. typing into the password field shows no length anywhere under it
//   2. a failed sign-in (401 with a detail, 5xx without one) shows the server's reason
//      and status but not the password length
//   3. Enter in the password field still submits the form
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';

const HTML = join(dirname(fileURLToPath(import.meta.url)), '..', '..', 'frontend', 'sol', 'admin.html');
const scripts = [...readFileSync(HTML, 'utf8').matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]);
const SRC = scripts.find(s => s.includes('async function adminLogin()'));
if (!SRC) throw new Error('adminLogin() not found in admin.html');
// The sign-in request must go to the rewritten host, or the checks would pass vacuously.
if (!/const API = '[^']*';/.test(SRC)) throw new Error('admin API constant not found: the rewrite would not apply');
const API = 'https://sol-api.invalid';

const PW = 'synthetic-admin-pw-23ch';   // 23 characters; "23" is not in "[401]" or "[503]"
const N = String(PW.length);
const tick = () => new Promise(r => setTimeout(r, 0));

function makeAdmin(answer) {
  const elements = new Map(), listeners = new Map(), docListeners = {}, calls = [];
  const el = id => {
    if (!elements.has(id)) elements.set(id, {
      id, style: {}, textContent: '', innerHTML: '', value: '', type: 'password', disabled: false,
      classList: { add() {}, remove() {}, contains: () => false },
      focus() {}, setAttribute() {},
      addEventListener(t, fn) { const k = id + ':' + t; if (!listeners.has(k)) listeners.set(k, []); listeners.get(k).push(fn); },
    });
    return elements.get(id);
  };
  const sandbox = {
    console, setTimeout, clearTimeout, Promise, JSON, URLSearchParams,
    window: { location: { href: '', search: '', pathname: '/sol/admin', replace() {}, reload() {} }, addEventListener() {}, removeEventListener() {} },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    document: {
      getElementById: el, querySelector: () => null, querySelectorAll: () => [], createElement: () => el('created'),
      addEventListener: (t, fn) => { (docListeners[t] = docListeners[t] || []).push(fn); },
    },
    fetch: async (url, opts = {}) => { calls.push({ url: String(url), method: (opts.method || 'GET').toUpperCase() }); return answer(String(url)); },
  };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(SRC.replace(/const API = '[^']*';/, `const API = '${API}';`), sandbox);
  for (const fn of docListeners.DOMContentLoaded || []) fn();
  const fire = (id, type, ev = {}) => { for (const fn of listeners.get(id + ':' + type) || []) fn(ev); };
  return { el, fire, calls, V: expr => vm.runInContext(expr, sandbox) };
}

const res = (status, body, statusText = '') => ({ status, ok: status >= 200 && status < 300, statusText, json: async () => body });

let pass = 0, fail = 0;
const ok = (c, m) => { if (c) { pass++; console.log('  ✓', m); } else { fail++; console.log('  ✗ FAIL:', m); } };
const noLength = s => !s.includes(N) && !/length|\d+\s*chars?\b/i.test(s);

console.log('\n[P1] typing a password shows no length');
{
  const app = makeAdmin(() => res(401, { detail: 'Invalid credentials' }));
  app.el('aPassword').value = PW;
  app.fire('aPassword', 'input');
  app.fire('aPassword', 'change');
  const meta = app.el('pwMeta').textContent;
  ok(noLength(meta), `nothing under the field shows the length (saw ${JSON.stringify(meta)})`);
  ok(!/chars typed/.test(readFileSync(HTML, 'utf8')), 'admin.html has no "chars typed" indicator');
}

console.log('\n[P2] a failed sign-in shows the reason, not the length');
for (const [label, answer, reason] of [
  ['401 with a detail', () => res(401, { detail: 'Invalid credentials' }), /\[401\] Invalid credentials/],
  ['503 without a detail', () => res(503, {}, 'Service Unavailable'), /\[503\] Service Unavailable/],
]) {
  const app = makeAdmin(answer);
  app.el('aEmail').value = 'admin@example.invalid';
  app.el('aPassword').value = PW;
  await app.V('adminLogin()');
  const hint = app.el('loginHint').textContent;
  ok(app.calls.some(c => c.method === 'POST' && c.url === API + '/auth/login'), `${label}: the sign-in request was sent`);
  ok(reason.test(hint), `${label}: the status and reason are shown (saw ${JSON.stringify(hint)})`);
  ok(noLength(hint), `${label}: no password length in the message (saw ${JSON.stringify(hint)})`);
}

console.log('\n[P3] Enter in the password field still submits');
{
  const app = makeAdmin(() => res(401, { detail: 'Invalid credentials' }));
  app.el('aEmail').value = 'admin@example.invalid';
  app.el('aPassword').value = PW;
  app.fire('aPassword', 'keydown', { key: 'Enter' });
  await tick(); await tick();
  ok(app.calls.filter(c => c.method === 'POST' && c.url === API + '/auth/login').length === 1, 'Enter sends one sign-in request');
}

console.log(`\nadmin sign-in password length: ${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
