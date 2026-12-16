// Idempotency-Key regression test (pure Node, zero dependencies, no network).
//   node tests/sol-frontend/idempotency-key.test.mjs
//
// The Sol API (wheellsverse-sol, backend/app/core/idempotency.py) refuses a signed-in
// caller's pay, join, create-circle and bank writes, and five admin money writes, with
// 400 "Idempotency-Key header is required" unless the request carries the header.
// Loads the REAL core/router.js + core/api.js (and the helper block of admin.html) in
// vm sandboxes with a recording fetch and checks:
//   1. every protected member write carries an Idempotency-Key
//   2. GETs, other writes and look-alike paths carry none
//   3. each call gets its own key; a caller-supplied key is kept as it is
//   4. the re-send after a token refresh reuses the SAME key (so the API treats it
//      as the same request, never as a second payment or join)
//   5. admin.html marks exactly the API's five admin routes
// Set SOL_API_REPO=/path/to/wheellsverse-sol to also compare against the API's list.
import { readFileSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..', '..');
const CORE = join(ROOT, 'frontend', 'sol', 'app', 'core');
const noop = () => {};
const stubEl = { classList: { add: noop, remove: noop, contains: () => false }, setAttribute: noop, removeAttribute: noop, focus: noop, textContent: '' };

const calls = [];
let script = [];   // queued statuses for the next fetches (default 200)
const sandbox = {
  console, setTimeout, clearTimeout, Promise, AbortController, DOMException, URLSearchParams, crypto: globalThis.crypto,
  API: '', token: 'tok', me: { id: 'u1' },
  window: { location: { search: '', href: '' } },
  location: { search: '', href: '' },
  localStorage: { getItem: () => null, setItem: noop, removeItem: noop },
  document: { querySelectorAll: () => [], querySelector: () => null, getElementById: () => stubEl },
  fetch: async (url, opts = {}) => {
    calls.push({ url: String(url), method: (opts.method || 'GET').toUpperCase(), headers: { ...(opts.headers || {}) } });
    const status = script.length ? script.shift() : 200;
    return { status, ok: status >= 200 && status < 300, statusText: '', json: async () => ({}), text: async () => '{}' };
  },
};
for (const fn of ['loadGroups', 'loadKYC', 'loadBank', 'loadMyPayments', 'loadDiscover', 'loadTimeline',
  'loadTrust', 'loadPremium', 'loadNotifications', 'loadCommunity', 'loadGoals', 'loadDashboard',
  'consumePendingInvite', 'refreshUnread', 'init']) sandbox[fn] = noop;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
if (existsSync(join(CORE, 'session.js'))) vm.runInContext(readFileSync(join(CORE, 'session.js'), 'utf8'), sandbox);
vm.runInContext(readFileSync(join(CORE, 'router.js'), 'utf8'), sandbox);
vm.runInContext(readFileSync(join(CORE, 'api.js'), 'utf8'), sandbox);
const V = expr => vm.runInContext(expr, sandbox);

let pass = 0, fail = 0;
const ok = (c, m) => { if (c) pass++; else { fail++; console.log('  ✗ FAIL:', m); } };
const keyOf = c => Object.entries(c.headers).find(([k]) => k.toLowerCase() === 'idempotency-key')?.[1];
const last = () => calls[calls.length - 1];

const PROTECTED = [
  ['POST', '/payments/initiate'], ['POST', '/bank/manual'], ['POST', '/bank/link/exchange'],
  ['PATCH', '/bank/abc-123/primary'], ['POST', '/bank/abc-123/verify-micro-deposits'],
  ['POST', '/groups'], ['POST', '/groups/'], ['POST', '/groups/join-by-code'], ['POST', '/groups/g-1/join'],
];
const UNPROTECTED = [
  ['GET', '/payments/my'], ['GET', '/groups'], ['GET', '/bank/list'], ['POST', '/groups/g-1/leave'],
  ['POST', '/catalog/c-1/join'], ['DELETE', '/bank/abc-123'], ['POST', '/kyc/submit'],
  ['POST', '/payments/initiate/extra'], ['PATCH', '/groups/g-1/join'], ['POST', '/notifications/read-all'],
];

await (async () => {
  const seen = new Set();
  for (const [m, p] of PROTECTED) {
    await V(`api(${JSON.stringify(p)}, { method: '${m}', body: '{}' })`);
    const k = keyOf(last());
    ok(typeof k === 'string' && k.length >= 16 && k.length <= 255, `${m} ${p} carries an Idempotency-Key`);
    ok(!seen.has(k), `${m} ${p} gets its own key`);
    seen.add(k);
  }
  for (const [m, p] of UNPROTECTED) {
    await V(`api(${JSON.stringify(p)}, ${m === 'GET' ? '{}' : `{ method: '${m}', body: '{}' }`})`);
    ok(keyOf(last()) === undefined, `${m} ${p} carries no Idempotency-Key`);
  }

  // Caller-supplied key is kept (any header case).
  await V(`api('/payments/initiate', { method: 'POST', body: '{}', headers: { 'idempotency-key': 'mine-1' } })`);
  ok(keyOf(last()) === 'mine-1' && Object.keys(last().headers).filter(k => k.toLowerCase() === 'idempotency-key').length === 1,
    'a caller-supplied key is kept and not duplicated');
  ok(last().headers.Authorization === 'Bearer tok', 'Authorization header still sent');

  // 401 → refresh → re-send: same key both times.
  V('_tryRefresh = async () => true');
  script = [401, 200];
  const before = calls.length;
  await V(`api('/groups/join-by-code', { method: 'POST', body: '{"invite_code":"X"}' })`);
  const pair = calls.slice(before);
  ok(pair.length === 2, 'a 401 leads to exactly one re-send');
  ok(pair.length === 2 && keyOf(pair[0]) && keyOf(pair[0]) === keyOf(pair[1]), 'the re-send after a refresh reuses the same key');
})();

// Admin portal: run only its helper block.
const html = readFileSync(join(ROOT, 'frontend', 'sol', 'admin.html'), 'utf8');
const start = html.indexOf('function _adminNeedsIdempotencyKey');
const end = html.indexOf('async function api(path, opts = {})', start);
ok(start > 0 && end > start, 'admin.html has the idempotency helper before api()');
const admin = { crypto: globalThis.crypto };
vm.createContext(admin);
vm.runInContext(html.slice(start, end) + '\nglobalThis.__needs = _adminNeedsIdempotencyKey;', admin);
for (const p of ['/admin/payouts/p1/retry', '/admin/payouts/p1/reissue', '/admin/payouts/p1/mark-returned',
  '/admin/payments/x/process', '/admin/cycles/c1/initiate', '/admin/payouts/p1/retry?provider_checked=true'])
  ok(admin.__needs('POST', p) === true, `admin POST ${p} needs a key`);
for (const [m, p] of [['GET', '/admin/payouts/p1/retry'], ['POST', '/admin/payouts'], ['POST', '/admin/users/u1/suspend']])
  ok(admin.__needs(m, p) === false, `admin ${m} ${p} needs no key`);
ok(admin.__needs.toString().length > 0 && html.includes("'Idempotency-Key': _adminNewIdempotencyKey()"), 'admin api() sets the header');

// Optional drift check against the API's own list.
const apiRepo = process.env.SOL_API_REPO;
if (apiRepo) {
  const src = readFileSync(join(apiRepo, 'backend', 'app', 'core', 'idempotency.py'), 'utf8');
  const routes = [...src.matchAll(/\("(\w+)", re\.compile\(r"\^(.*?)\$"\)\)/g)].map(m => [m[1], m[2]]);
  ok(routes.length > 0, 'read the API _PROTECTED list');
  const sample = s => s.replace(/\[\^\/\]\+/g, 'id-1');
  for (const [m, rx] of routes) {
    const path = sample(rx);
    const covered = path.startsWith('/admin/') ? admin.__needs(m, path) : V(`_needsIdempotencyKey(${JSON.stringify(m)}, ${JSON.stringify(path)})`);
    ok(covered === true, `API route ${m} ${path} is covered by the web app`);
  }
  console.log(`  (compared with ${routes.length} API routes)`);
}

console.log(`\nidempotency-key: ${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
