// MySol's one price in the member app (pure Node, zero dependencies, no network).
//   node tests/sol-frontend/membership.test.mjs
//
// MySol costs $14 a month and nothing else. Loads the REAL core and page scripts in a
// vm sandbox and checks that:
//   1. a member without a plan sees $14, no old price and no way to start a checkout
//   2. someone who still holds the old Premium plan can still see and cancel it
//   3. an unknown billing status never claims the member has no plan
//   4. the (flag-hidden) circle catalog starts a checkout only at exactly $14
//   5. circles without a fee show no fee line; one that stores a fee still shows it
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';
import assert from 'node:assert/strict';

const APP = join(dirname(fileURLToPath(import.meta.url)), '..', '..', 'frontend', 'sol', 'app');
const noop = () => {};
const els = {};
const el = (id) => (els[id] ??= { id, innerHTML: '', textContent: '', style: {}, dataset: {}, classList: { add: noop, remove: noop, toggle: noop, contains: () => false }, setAttribute: noop, removeAttribute: noop, focus: noop, querySelector: () => null, querySelectorAll: () => [], addEventListener: noop });
const posts = [];
let answers = {};
const box = {
  console, setTimeout, clearTimeout, Promise, AbortController, DOMException, URLSearchParams, URL, Intl, Date, crypto: globalThis.crypto,
  API: '', token: 'tok', me: { id: 'u1' },
  location: { search: '', href: '', pathname: '/sol/app', origin: 'https://example.test' }, history: { replaceState: noop },
  localStorage: { getItem: () => null, setItem: noop, removeItem: noop }, sessionStorage: { getItem: () => null, setItem: noop, removeItem: noop },
  matchMedia: () => ({ matches: true, addEventListener: noop }), requestAnimationFrame: noop, addEventListener: noop,
  document: { getElementById: el, querySelector: () => null, querySelectorAll: () => [], addEventListener: noop, createElement: () => el('new'), activeElement: null, documentElement: el('root'), body: el('body') },
};
box.window = box; box.globalThis = box;
vm.createContext(box);
for (const f of ['core/features.js', 'core/state.js', 'core/router.js', 'core/api.js', 'core/guard.js', 'core/badge.js',
  'pages/dashboard.js', 'pages/discover.js', 'pages/catalog.js', 'pages/premium.js']) {
  vm.runInContext(readFileSync(join(APP, f), 'utf8'), box, { filename: f });
}
box.__api = async (path, opts = {}) => {
  if (opts.method === 'POST') { posts.push(path); return {}; }
  if (!(path in answers)) throw new Error('no answer for ' + path);
  return answers[path];
};
vm.runInContext('api = __api;', box);
const V = (code) => vm.runInContext(code, box);

const OLD = /9\.99|14\.99|premium|upgrade|free plan/i, CHECKOUT = /checkout\(/i;
const tests = [];
const test = (name, fn) => tests.push([name, fn]);
const page = async (sub, invoices = []) => {
  answers = { '/subscriptions/me': sub, '/subscriptions/invoices': invoices };
  if (!sub) delete answers['/subscriptions/me'];
  await V('loadPremium()'); return els.premiumContent.innerHTML;
};
const NONE = { is_premium: false, status: null, cancel_at_period_end: false, current_period_end: null, price_cents: 1499 };

test('no plan: the page says $14, sells nothing, and never shows the server\'s old price', async () => {
  for (const status of [null, 'INCOMPLETE', 'CANCELED']) {
    const html = await page({ ...NONE, status });
    assert(html.includes('$14 a month')); assert(!OLD.test(html), html.match(OLD)?.[0]); assert(!CHECKOUT.test(html));
  }
});
test('a past subscriber still finds their receipts', async () => {
  const html = await page({ ...NONE, status: 'CANCELED' }, [{ amount_cents: 1499, created_at: '2026-10-02T00:00:00Z', status: 'paid', hosted_url: 'https://invoice.stripe.com/i/x' }]);
  assert(html.includes('Billing history') && html.includes('https://invoice.stripe.com/i/x'));
});
test('someone who still holds the old plan can see it and cancel it', async () => {
  const html = await page({ is_premium: true, status: 'ACTIVE', cancel_at_period_end: false, current_period_end: '2027-01-02T00:00:00Z', price_cents: 1499 });
  assert(html.includes('openCancelDialog()') && html.includes('$14.99')); assert(!CHECKOUT.test(html));
  const due = await page({ is_premium: false, status: 'PAST_DUE', cancel_at_period_end: false, current_period_end: null, price_cents: 1499 });
  assert(due.includes('Billing action required'));
});
test('an unknown status offers a refresh and never claims there is no plan', async () => {
  const html = await page(null);
  assert(html.includes('Refresh status')); assert(!html.includes('Nobody is charged'));
});
test('dashboard card: $14 without a plan, the old plan only for someone who holds it', () => {
  box.__D = { ok: { sub: true }, sub: NONE }; V('renderDashPremium(__D)');
  assert(els.dashPremium.innerHTML.includes('$14')); assert(!/9\.99|14\.99|go premium|SOL Premium/i.test(els.dashPremium.innerHTML));
  box.__D = { ok: { sub: true }, sub: { ...NONE, is_premium: true, status: 'ACTIVE' } }; V('renderDashPremium(__D)');
  assert(els.dashPremium.innerHTML.includes('SOL Premium') && els.dashPremium.innerHTML.includes('Manage subscription'));
});
test('catalog: a checkout starts at $14 and at no other price', async () => {
  V('SOL_FEATURES.catalog = true');
  const gate = (cents) => { box.__p = { can_join: false, status: 'NONE', price_cents: cents }; V('catalogState.part = normalizeParticipation(__p)'); return V('catalogGateBanner()'); };
  for (const cents of [999, 1499, 0, undefined, '1400']) {
    const html = gate(cents); assert(html.includes('$14')); assert(!CHECKOUT.test(html), 'offers a checkout at ' + cents);
    posts.length = 0; await V('startParticipationCheckout(null)'); assert.deepEqual(posts, [], 'charged at ' + cents);
  }
  assert(CHECKOUT.test(gate(1400)));
  posts.length = 0; await V('startParticipationCheckout(null)'); assert.deepEqual(posts, ['/participation/checkout']);
  assert(!/9\.99|14\.99|premium/i.test(V('catalogGateBanner()')));
});
test('circle fee: none shown when there is none, shown when a circle stores one', () => {
  assert.equal(V('discFeePct({ fee_bps: 0 })'), null); assert.equal(V('discFeePct({})'), null); assert.equal(V('discFeePct({ fee_bps: 1000 })'), 10);
  assert.equal(V('discNetPayout({ contribution_cents: 20000, fee_bps: 0 }, 10)'), 200000);
});

let pass = 0, fail = 0;
for (const [name, fn] of tests) {
  try { await fn(); pass++; } catch (e) { fail++; console.log('  ✗ FAIL:', name, '\n     ', e.message); }
}
console.log(`\nmembership: ${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
