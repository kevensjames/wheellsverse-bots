// "Forgot your password?", reset-password.html and the support address (pure Node,
// zero dependencies, no network).
//   node tests/sol-frontend/password-reset.test.mjs
//
// Runs the REAL scripts of frontend/sol/index.html and reset-password.html, with
// core/session.js, core/features.js and core/support.js, over the elements those pages
// declare (ids, data- attributes, hidden), in a vm sandbox with a recording fetch. The
// API constant is rewritten to a reserved .invalid host; every address and code is made up.
// What it does NOT prove: how anything looks, real focus and tabbing, e-mail delivery, or
// the real server.
import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const FRONTEND = join(dirname(fileURLToPath(import.meta.url)), '..', '..', 'frontend');
const SOL = join(FRONTEND, 'sol');
const read = (path) => readFileSync(join(FRONTEND, path), 'utf8');
const API = 'https://sol-api.invalid';
const ADDRESS = 'help@mysol.example';

// Every start tag of the page, with its attributes: enough DOM for these scripts.
function elements(html, focused) {
  return [...html.replace(/<script>[\s\S]*?<\/script>/g, '').matchAll(/<([a-z][a-z0-9]*)((?:\s+[a-z-]+(?:="[^"]*")?)*)\s*\/?>/g)].map(([, tag, raw]) => {
    const attrs = Object.fromEntries([...raw.matchAll(/([a-z-]+)(?:="([^"]*)")?/g)].map((m) => [m[1], m[2] ?? '']));
    const el = {
      tag, attrs, value: '', textContent: '', style: {}, disabled: false, hidden: 'hidden' in attrs, open: false,
      dataset: Object.fromEntries(Object.entries(attrs).filter(([k]) => k.startsWith('data-')).map(([k, v]) => [k.slice(5).replace(/-(.)/g, (_, c) => c.toUpperCase()), v])),
      classList: { toggle() {} }, addEventListener() {},
      hasAttribute: (k) => k in attrs,
      setAttribute(k, v) { attrs[k] = v; if (k === 'hidden') el.hidden = true; },
      removeAttribute(k) { delete attrs[k]; if (k === 'hidden') el.hidden = false; },
      focus() { focused.push(el); }, showModal() { el.open = true; }, close() { el.open = false; },
    };
    return el;
  });
}

function open(page, { url = '/sol/', on = [], address, answer } = {}) {
  const html = read(page), calls = [], focused = [], history = [];
  const all = elements(html, focused), byId = (id) => all.find((e) => e.attrs.id === id) || null;
  const where = new URL(url, 'https://wheellsverse.invalid');
  const location = { get hash() { return where.hash; }, get search() { return where.search; }, get pathname() { return where.pathname; }, href: '' };
  const heading = {};
  const sandbox = {
    console, URLSearchParams, JSON, Promise, Date, Math, setTimeout, clearTimeout, location,
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} }, sessionStorage: { setItem() {} },
    history: { replaceState(_s, _t, to) { history.push(to); const u = new URL(to, where); where.hash = u.hash; where.search = u.search; } },
    addEventListener() {},
    document: {
      getElementById: byId,
      querySelector: (q) => (q === '.tabs' ? all.find((e) => e.attrs.class === 'tabs') : /^#\w+ h1$/.test(q) ? (heading[q] ??= { focus() { focused.push(q); } }) : null),
      querySelectorAll: (q) => { const key = q.match(/^\[([a-z-]+)\]$/)[1]; return all.filter((e) => key in e.attrs); },
    },
    fetch: async (to, opts = {}) => { calls.push({ to, method: opts.method, body: opts.body }); const a = await answer(); return { ok: a < 400, status: a, json: async () => ({}) }; },
  };
  sandbox.window = sandbox; sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  for (const [, src, inline] of html.matchAll(/<script(?: src="([^"]+)")?>([\s\S]*?)<\/script>/g)) {
    let code = src ? read(src.slice(1)) : inline;
    if (src?.endsWith('core/features.js')) code += on.map((f) => `\nwindow.SOL_FEATURES.${f} = true;`).join('');
    if (src?.endsWith('core/support.js') && address) code = code.replace(/(SOL_SUPPORT_EMAIL = ')[^']*'/, `$1${address}'`);
    vm.runInContext(code.replace(/const API = '[^']+'/, `const API = '${API}'`), sandbox);
  }
  const shown = (...ids) => ids.filter((id) => !byId(id).hidden);
  const run = (code) => vm.runInContext(code, sandbox);
  return { all, byId, calls, focused, history, shown, run, submit: (fn) => run(`${fn}({ preventDefault() {} })`) };
}
const support = (p) => p.all.filter((e) => 'data-support' in e.attrs);
const forgotButton = (p) => p.all.find((e) => e.dataset.feature === 'password_reset');

let passed = 0;
async function test(name, fn) { await fn(); passed++; console.log('  ✓ ' + name); }
console.log('MySol password reset and support address');

await test('everything is switched off as committed', () => {
  const p = open('sol/index.html');
  assert.equal(p.run('SOL_FEATURES.password_reset'), false);
  assert.equal(p.run('SOL_FEATURES.support_address'), false);
  assert.equal(forgotButton(p).hidden, true);
  assert(p.byId('forgotForm').hidden);
  assert(support(p).length >= 3 && support(p).every((e) => e.hidden));
});
await test('switched off, #forgot-password does nothing and the reset page offers no form', () => {
  const p = open('sol/index.html', { url: '/sol#forgot-password' });
  assert(!p.byId('authModal').open && p.byId('forgotForm').hidden);
  const r = open('sol/reset-password.html', { url: '/sol/reset-password#token=made-up' });
  assert.deepEqual(r.shown('resetForm', 'resetOld', 'resetNoCode', 'resetDone', 'resetOff'), ['resetOff']);
});

await test('the link opens the box with the email already typed', () => {
  const p = open('sol/index.html', { on: ['password_reset'] });
  assert.equal(forgotButton(p).hidden, false);
  p.run("openModal('login')"); p.byId('loginEmail').value = 'made-up@example.com';
  p.run('showForgotStep()');
  assert.deepEqual(p.shown('loginForm', 'registerForm', 'totpForm', 'forgotForm', 'forgotAsk', 'forgotSent'), ['forgotForm', 'forgotAsk']);
  assert.equal(p.byId('forgotEmail').value, 'made-up@example.com');
  p.run("switchTab('login')");
  assert.deepEqual(p.shown('loginForm', 'forgotForm'), ['loginForm']);
});
await test('asking sends only the email, and the page then says the same for everyone', async () => {
  const p = open('sol/index.html', { url: '/sol#forgot-password', on: ['password_reset'], answer: () => 200 });
  assert(p.byId('authModal').open && !p.byId('forgotForm').hidden);
  p.byId('forgotEmail').value = 'made-up@example.com';
  await p.submit('handleForgot');
  assert.deepEqual(p.calls, [{ to: API + '/auth/forgot-password', method: 'POST', body: '{"email":"made-up@example.com"}' }]);
  assert.deepEqual(p.shown('forgotAsk', 'forgotSent'), ['forgotSent']);
  assert.equal(p.byId('forgotTitle').textContent, 'Check your email');
  assert.equal(p.focused.at(-1), p.byId('forgotTitle'));
  p.run('showForgotStep()');   // asking again starts over
  assert.deepEqual(p.shown('forgotAsk', 'forgotSent'), ['forgotAsk']);
});
await test('a refusal or no connection keeps the box and says what to do', async () => {
  for (const [answer, words] of [[() => 422, /whole email/], [() => 429, /15 minutes/], [() => 503, /our side/], [() => { throw new Error('offline'); }, /connection/]]) {
    const p = open('sol/index.html', { url: '/sol#forgot-password', on: ['password_reset'], answer });
    await p.submit('handleForgot');
    assert.match(p.byId('forgotErr').textContent, words);
    assert.deepEqual(p.shown('forgotAsk', 'forgotSent'), ['forgotAsk']);
    assert.equal(p.byId('forgotBtn').disabled, false);
  }
});

const reset = (url, answer) => open('sol/reset-password.html', { url, on: ['password_reset'], answer });
const VIEWS = ['resetForm', 'resetOld', 'resetNoCode', 'resetDone', 'resetOff'];
const type = (p, one, two = one) => { p.byId('newPassword').value = one; p.byId('newPassword2').value = two; };
await test('the code is read from # or ?, and leaves the address bar', async () => {
  for (const url of ['/sol/reset-password#token=made-up-_code', '/sol/reset-password?token=made-up-_code']) {
    const p = reset(url, () => 200);
    assert.deepEqual(p.shown(...VIEWS), ['resetForm']);
    assert.deepEqual(p.history, ['/sol/reset-password']);
    type(p, 'ANewPassword2!'); await p.submit('handleReset');
    assert.deepEqual(p.calls, [{ to: API + '/auth/reset-password', method: 'POST', body: '{"token":"made-up-_code","new_password":"ANewPassword2!"}' }]);
    assert.deepEqual(p.shown(...VIEWS), ['resetDone']);
    assert.equal(p.focused.at(-1), '#resetDone h1');
  }
  assert.deepEqual(reset('/sol/reset-password').shown(...VIEWS), ['resetNoCode']);
});
await test('two different passwords are never sent', async () => {
  const p = reset('/sol/reset-password#token=x', () => 200);
  type(p, 'ANewPassword2!', 'ANewPassword3!'); await p.submit('handleReset');
  assert.equal(p.calls.length, 0);
  assert.match(p.byId('resetErr').textContent, /aren’t the same/);
});
await test('an old or used link offers a new one; other trouble keeps the form', async () => {
  let p = reset('/sol/reset-password#token=x', () => 400);
  type(p, 'ANewPassword2!'); await p.submit('handleReset');
  assert.deepEqual(p.shown(...VIEWS), ['resetOld']);
  for (const [answer, words] of [[() => 422, /8 to 128/], [() => 429, /minute/], [() => 500, /our side/], [() => { throw new Error('offline'); }, /connection/]]) {
    p = reset('/sol/reset-password#token=x', answer);
    type(p, 'ANewPassword2!'); await p.submit('handleReset');
    assert.match(p.byId('resetErr').textContent, words);
    assert.deepEqual(p.shown(...VIEWS), ['resetForm']);
    assert.equal(p.byId('resetBtn').disabled, false);
  }
});
await test('the reset page stays out of search and tells no other site where it was', () => {
  const html = read('sol/reset-password.html');
  assert(html.includes('name="robots" content="noindex"') && html.includes('name="referrer" content="no-referrer"'));
  for (const [, path] of html.matchAll(/(?:src|href)="\/sol\/([^"#?]+\.[a-z0-9]+)"/g)) assert(existsSync(join(SOL, path)), 'missing ' + path);
  assert(!/(?:src|href)="https?:/.test(html), 'loads nothing from another site');
});

const PAGES = ['sol/index.html', 'sol/reset-password.html', 'sol/fees.html', 'sol/how-it-works.html', 'sol/glossary.html', 'privacy.html', 'terms.html'];
await test('the support address shows on every page once it is set and switched on, and only then', () => {
  for (const page of PAGES) {
    const hidden = (opts) => support(open(page, opts)).every((e) => e.hidden);
    assert(hidden({}), page + ' as committed');
    assert(hidden({ on: ['support_address'] }), page + ' shows the placeholder');
    assert(hidden({ address: ADDRESS }), page + ' ignores the switch');
    const p = open(page, { on: ['support_address'], address: ADDRESS });
    assert(support(p).length && support(p).every((e) => !e.hidden), page + ' keeps it hidden');
    const links = p.all.filter((e) => 'data-support-link' in e.attrs);
    assert(links.length && links.every((a) => a.href === 'mailto:' + ADDRESS && a.textContent === ADDRESS), page + ' has a wrong link');
  }
});
await test('the address is written in one file only', () => {
  for (const page of PAGES) assert(!/mailto:/.test(read(page)), page + ' writes an address of its own');
});
console.log(`\npassword reset: ${passed} passed, 0 failed`);
