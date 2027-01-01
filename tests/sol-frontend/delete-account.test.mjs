// Deleting your own account, on the Settings page (pure Node, zero dependencies).
//   node tests/sol-frontend/delete-account.test.mjs
//
// Loads the REAL core scripts and pages/delete-account.js in a vm sandbox, against a small
// made-up server that answers like the Sol API (wheellsverse-sol, GET and POST
// /account/close). Synthetic data only; nothing leaves the process. Not covered here:
// layout, focus order and real clicks (that needs a browser), and the real server.
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';

const HERE = dirname(fileURLToPath(import.meta.url));
const read = (p) => readFileSync(join(HERE, '..', '..', 'frontend', 'sol', p), 'utf8');
let pass = 0, fail = 0;
const ok = (cond, msg) => { if (cond) pass++; else { fail++; console.log('  ✗ FAIL:', msg); } };
const words = (html) => html.replace(/<[^>]+>/g, ' ').replace(/&#39;/g, "'").replace(/\s+/g, ' ').trim();
const PASSWORD = 'StrongPass1!';

// ── Wiring: off by default ───────────────────────────────────────────────────
const appHtml = read('app.html'), daSrc = read('app/pages/delete-account.js');
ok(/account_delete:\s*false/.test(read('app/core/features.js')), 'account_delete exists and is OFF by default');
const entries = [...appHtml.matchAll(/<button[^>]*(?:nav|navMore)\('settings'\)[^>]*>/g)].map(m => m[0]);
ok(entries.length === 2 && entries.every(e => /data-feature="account_delete"/.test(e) && / hidden /.test(e)), 'both Settings entries are hidden until it is on');
ok(/<script src="\/sol\/app\/pages\/delete-account\.js">/.test(appHtml) && !/Delete (my|your) account/i.test(appHtml), 'app.html loads the page and says nothing about deleting by itself');
ok(/Kreyol/.test(daSrc) && /French/.test(daSrc) && /review/i.test(daSrc), 'delete-account.js notes that Kreyol/French copy needs fluent review');

// ── One browser tab and a made-up server ─────────────────────────────────────
const jwt = (exp, n = 0) => ['e30', Buffer.from(JSON.stringify({ sub: 'user-1', exp: Math.floor(Date.now() / 1000) + exp, n })).toString('base64url'), 'sig'].join('.');

function tab({ info = {}, features = { account_delete: true }, answer } = {}) {
  const server = { closed: false, password: PASSWORD, code: null, info: { enabled: true, totp_required: false, has_plan: false, reasons: [], ...info }, log: [] };
  const els = {}, listeners = {}, location = { href: '/sol/app', search: '', reload() {} };
  const el = (id) => (els[id] ||= {
    id, value: '', hidden: true, textContent: '', innerHTML: '', style: {}, dataset: {}, attrs: {}, focused: 0,
    classList: { add() {}, remove() {}, contains: () => false },
    setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; }, hasAttribute: () => false,
    addEventListener(kind, fn) { (listeners[kind] ||= []).push(fn); }, focus() { this.focused++; },
  });
  // Only what is on the page now can be found, as in a browser.
  const fixed = ['settingsBody', 'settingsLive', 'page-settings', 'page-goals', 'page-dashboard', '.sidebar', '.mobile-nav'];
  const find = (id) => (fixed.includes(id) || el('settingsBody').innerHTML.includes(`id="${id}"`) ? el(id) : null);
  const document = {
    addEventListener() {}, getElementById: find, querySelector: (sel) => find(sel),
    querySelectorAll: (sel) => (sel === '.page' ? [el('page-settings'), el('page-goals'), el('page-dashboard')] : []),
  };
  const stored = new Map([['sol_token', jwt(600)], ['sol_refresh', 'refresh-1']]);
  const json = (status, body) => ({ status, ok: status < 300, statusText: '', json: async () => body });
  const gone = () => json(403, { detail: 'Account is closed' });
  const box = {
    console, document, location, URLSearchParams, AbortController, DOMException, atob, crypto: globalThis.crypto, setTimeout, clearTimeout,
    localStorage: { getItem: k => (stored.has(k) ? stored.get(k) : null), setItem: (k, v) => stored.set(k, String(v)), removeItem: k => stored.delete(k) },
    addEventListener() {},
    async fetch(url, o = {}) {
      const path = url.replace(/^https:\/\/[^/]+/, ''), method = o.method || 'GET', body = o.body ? JSON.parse(o.body) : undefined;
      server.log.push({ method, path, body });
      if (path === '/auth/refresh') return server.closed ? json(401, {}) : json(200, { access_token: jwt(600, server.log.length), refresh_token: 'refresh-' + server.log.length });
      if (path === '/auth/logout') return { status: 204, ok: true };
      const custom = answer && answer({ method, path, body, server, json });
      if (custom) return custom;
      const { exp } = JSON.parse(Buffer.from(o.headers.Authorization.split('.')[1], 'base64url'));
      if (exp * 1000 < Date.now()) return json(401, { detail: 'Invalid or expired token' });
      if (server.closed) return gone();
      if (path === '/auth/me') return json(200, { id: 'user-1' });
      if (path === '/account/close' && method === 'GET') return json(200, server.info);
      if (path === '/account/close') {
        if (body.password !== server.password) return json(401, { detail: 'Invalid password' });
        if (server.code && !body.totp_code) return json(401, { detail: '2FA code required' });
        if (server.code && body.totp_code !== server.code) return json(401, { detail: 'Invalid code' });
        server.closed = true;
        return json(200, { closed: true, closed_at: '2027-01-01T00:00:00Z', bank_unlink_waiting: false });
      }
      if (/^\/groups\/[^/]+\/leave$/.test(path)) { server.info.reasons = []; return { status: 204, ok: true }; }
      throw new Error('unexpected request: ' + method + ' ' + path);
    },
  };
  box.window = box;
  vm.createContext(box);
  for (const f of ['core/features.js', 'core/session.js', 'core/state.js', 'core/router.js', 'core/api.js', 'core/guard.js', 'pages/delete-account.js']) vm.runInContext(read('app/' + f), box, { filename: f });
  Object.assign(box.SOL_FEATURES, features);
  const run = (expr) => vm.runInContext(expr, box);
  const shown = [];
  box.showGroup = (id) => shown.push(id);
  vm.runInContext('let _recGroupId = null; function loadRecords() {}', box);
  const click = (daAction, more = {}) => Promise.all((listeners.click || []).map(fn => fn({ target: { closest: () => ({ dataset: { daAction, ...more } }) } })));
  const submit = () => Promise.all((listeners.submit || []).map(fn => fn({ preventDefault() {} })));
  const type = (password, code) => { el('daPassword').value = password; if (code !== undefined) el('daCode').value = code; };
  return {
    server, box, run, click, submit, type, el, stored, location, shown,
    load: () => run('loadDeleteAccount()'), html: () => el('settingsBody').innerHTML, text: () => words(el('settingsBody').innerHTML),
    posts: () => server.log.filter(r => r.method === 'POST' && r.path === '/account/close'),
    err: () => (el('daErr').hidden ? '' : el('daErr').textContent),
  };
}
const ready = async (opts) => { const t = tab(opts); await t.load(); return t; };

// ── Switched off here, or at the server ──────────────────────────────────────
{
  const t = tab({ features: {} });
  await t.load();
  t.run("nav('settings')");
  ok(t.server.log.length === 0 && t.html() === '', 'switch off: nothing is asked and nothing is shown, even by address');
  let x = await ready({ info: { enabled: false } });
  ok(/isn't available yet/.test(x.text()) && !/data-da-action|<input/.test(x.html()), 'the server has it off: it says so, and there is no button');
  x = await ready({ answer: ({ path, json }) => (path === '/account/close' ? json(404, { detail: 'Not Found' }) : null) });
  ok(/isn't available yet/.test(x.text()), 'an older server without the route: the same words');
  let down = true;
  x = await ready({ answer: ({ path, json }) => (path === '/account/close' && down ? json(500, {}) : null) });
  ok(/could not be loaded\. Nothing was changed\./.test(x.text()), 'a server in trouble: it says nothing was changed');
  down = false;
  await x.click('retry');
  ok(/Delete your account/.test(x.text()), 'and Try again loads it');
}

// ── What a member reads first ────────────────────────────────────────────────
{
  const t = await ready();
  ok(/This can't be undone\. We'll erase your name, email, phone number, photo, goals and posts, and unlink your bank\./.test(t.text()), 'it says what is erased');
  ok(/keep their payment records, without your name\. We also keep records that the law asks us to keep\./.test(t.text()), 'and what is kept');
  ok(!/membership/i.test(t.text()) && !/authenticator/.test(t.text()), 'nothing about a membership or a code they do not have');
  ok(/<form id="daPanel"[^>]*hidden/.test(t.html()), 'the password is asked only after the first tap');
  await t.click('open');
  ok(t.el('daPanel').hidden === false && t.el('daOpen').hidden === true && t.el('daPassword').focused === 1, 'the first tap opens the question');
  t.type('typed');
  await t.click('keep');
  ok(t.el('daPanel').hidden === true && t.el('daPassword').value === '' && t.el('daOpen').focused === 1, 'Keep my account closes it and forgets the password');
  ok(t.posts().length === 0, 'neither deletes anything');
  const p = await ready({ info: { has_plan: true, totp_required: true } });
  ok(/Your membership stops today\./.test(p.text()) && /6-digit code/.test(p.text()), 'with a membership and 2FA it says and asks so');
}

// ── Something in the way ─────────────────────────────────────────────────────
{
  const circles = [
    { id: 'c-1', name: 'Harbor', action: 'leave', record_only: false },
    { id: 'c-2', name: 'Family', action: 'leave', record_only: true },
    { id: 'c-3', name: 'Work', action: 'end', record_only: true },
    { id: 'c-4', name: '<img src=x>', action: 'wait', record_only: false },
  ];
  const info = { reasons: [{ code: 'circle_not_finished', message: 'm', circles }, { code: 'payment_in_progress', message: "One of your payments isn't settled yet. Try again once it is." }] };
  const t = await ready({ info });
  ok(/You're still in Harbor\. Leave it first, then you can delete your account\./.test(t.text()), 'it names the circle and what to do');
  ok(/You organize Work and other members are still in it\./.test(t.text()) && /once every payment in it is settled/.test(t.text()) && /payments isn't settled yet/.test(t.text()), 'an organizer, a running circle and a payment each get their own sentence');
  ok(!/daPassword|data-da-action="open"/.test(t.html()), 'there is no way to delete meanwhile');
  ok(!t.html().includes('<img'), 'names are escaped');
  ok(!/Open Family/.test(t.text()), 'no button to records that are switched off here');
  await t.click('circle', { id: 'c-4' });
  ok(t.shown[0] === 'c-4', 'a running circle can be opened');
  const r = await ready({ info, features: { account_delete: true, record_only: true, record_leave: true } });
  ok(/Open Family/.test(r.text()) && !/Leave Family/.test(r.text()), 'a circle without a bank is left on its own page, where leaving is explained');
  await r.click('records', { id: 'c-2' });
  ok(r.run('_recGroupId') === 'c-2', 'and that page opens on it');
  await t.click('leave', { id: 'c-1', name: 'Harbor' });
  ok(t.server.log.some(q => q.method === 'POST' && q.path === '/groups/c-1/leave') && t.el('settingsLive').textContent === 'You left Harbor.', 'leaving sends one request and is announced');
  ok(/data-da-action="open"/.test(t.html()), 'and with nothing left in the way the account can be deleted');
}

// ── Wrong password or code: once, and nobody is signed out ───────────────────
{
  const t = await ready();
  await t.submit();
  ok(t.err() === 'Enter your password.' && t.posts().length === 0, 'an empty password is not sent');
  t.type('wrong');
  await t.submit();
  ok(/That password is not right\. Nothing was changed\./.test(t.err()), 'a wrong password is said');
  ok(t.posts().length === 1, 'it is sent once, so it counts once at the server');
  ok(!t.server.log.some(r => r.path === '/auth/refresh') && t.stored.has('sol_token') && t.location.href === '/sol/app', 'and the member stays signed in');
  const c = tab({ info: { totp_required: true } });
  c.server.code = '123456';
  await c.load();
  c.type(PASSWORD, '12');
  await c.submit();
  ok(/6-digit code/.test(c.err()) && c.posts().length === 0, 'a short code is not sent');
  c.type(PASSWORD, '000000');
  await c.submit();
  ok(/That code did not work/.test(c.err()) && !c.server.closed, 'a wrong code is said');
  c.type(PASSWORD, '123456');
  await c.submit();
  ok(c.server.closed, 'the right one deletes the account');
}

// ── Deleting ─────────────────────────────────────────────────────────────────
{
  const t = await ready();
  t.el('page-goals').innerHTML = 'Boat';
  t.type(PASSWORD);
  await Promise.all([t.submit(), t.submit()]);
  ok(t.posts().length === 1, 'a double tap sends one request');
  ok(JSON.stringify(t.posts()[0].body) === JSON.stringify({ password: PASSWORD, confirm: 'DELETE' }), 'with the password and the word DELETE, and nothing else');
  ok(/Your account is deleted/.test(t.text()) && !/daPassword/.test(t.html()), 'the page says it is done and the form is gone');
  ok(t.el('.sidebar').style.display === 'none' && t.el('.mobile-nav').style.display === 'none' && t.el('page-goals').innerHTML === '', 'nothing of the account stays on screen');
  await t.load();
  ok(/Your account is deleted/.test(t.text()), 'and it stays so');
  await t.click('home');
  ok(!t.stored.has('sol_token') && !t.stored.has('sol_refresh') && t.location.href === '/sol/', 'the button signs this browser out');
  const old = await ready();
  old.stored.set('sol_token', jwt(-5));   // the page was left open for a while
  old.run("token = localStorage.getItem('sol_token')");
  old.type(PASSWORD);
  await old.submit();
  const order = old.server.log.map(r => r.method + ' ' + r.path);
  ok(old.server.closed && old.posts().length === 1 && order.includes('POST /auth/refresh'), 'an expired session is renewed first, so the password is sent once');
}

// ── When it does not work ────────────────────────────────────────────────────
{
  const on = (fn) => ready({ answer: (q) => (q.path === '/account/close' && q.method === 'POST' ? fn(q) : null) }).then(async t => { t.type(PASSWORD); await t.submit(); return t; });
  let t = await on(({ json }) => json(502, { detail: { error: 'account_close_plan_failed', message: "We couldn't end your membership, so your account was not deleted. Please try again in a few minutes." } }));
  ok(/couldn't end your membership, so your account was not deleted/.test(t.err()), 'Stripe did not answer: the server\'s own words are shown');
  t = await on(({ json }) => json(429, { error: 'Rate limit exceeded' }));
  ok(/Too many tries\. Please wait an hour/.test(t.err()), 'too many tries');
  t = await on(({ server, json }) => { server.info.reasons = [{ code: 'payout_in_progress', message: "A payout to you isn't settled yet. Try again once it is." }]; return json(409, { detail: { error: 'account_close_refused', reasons: server.info.reasons } }); });
  ok(/A payout to you isn't settled yet/.test(t.text()) && !/daPassword/.test(t.html()), 'something got in the way meanwhile: it is shown');
  t = await on(({ server, json }) => { server.info.enabled = false; return json(403, { detail: { error: 'account_close_disabled' } }); });
  ok(/isn't available yet/.test(t.text()), 'switched off meanwhile: it says so');
  t = await on(() => { throw new TypeError('network'); });
  ok(/may or may not be deleted/.test(t.err()) && !t.server.closed, 'no answer: the page does not claim either way');
  t = await on(({ server }) => { server.closed = true; throw new TypeError('network'); });
  ok(/Your account is deleted/.test(t.text()), 'the answer was lost but the account is gone: the page says so');
  t = await on(({ json }) => json(504, {}));
  ok(/may or may not be deleted/.test(t.err()), 'a gateway that gave up is no answer either');
  t = await on(({ json }) => json(422, { detail: [{ loc: ['body', 'password'], msg: 'x' }] }));
  ok(t.err() === 'Your account was not deleted. Please try again.', 'anything else: not deleted, in plain words');
}

console.log(`\n${fail ? '✗' : '✓'} delete account: ${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
