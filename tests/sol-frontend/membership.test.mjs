// MySol's one price in the member app (pure Node, zero dependencies, no network).
//   node tests/sol-frontend/membership.test.mjs
//
// MySol costs $14 a month and nothing else. Loads the REAL core and page scripts in a
// vm sandbox and checks that:
//   1. a member without a plan sees $14 and no old price, and no way to start a
//      checkout until the API says checkout is open
//   2. someone who still holds the old Premium plan can still see and cancel it
//   3. an unknown billing status never claims the member has no plan
//   4. the (flag-hidden) circle catalog starts a checkout only at exactly $14
//   5. the membership page shows one state for each thing the API can say, uses only
//      the API's dates, and starts, confirms, pays, keeps and cancels through the API
//   6. circles without a fee show no fee line; one that stores a fee still shows it
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';
import assert from 'node:assert/strict';

const APP = join(dirname(fileURLToPath(import.meta.url)), '..', '..', 'frontend', 'sol', 'app');
const noop = () => {};
const els = {};
const el = (id) => (els[id] ??= { id, innerHTML: '', textContent: '', style: {}, dataset: {}, classList: { add: noop, remove: noop, toggle: noop, contains: () => false }, setAttribute: noop, removeAttribute: noop, hasAttribute: () => false, focus: noop, querySelector: () => null, querySelectorAll: () => [], addEventListener: noop });
const posts = [];
let answers = {}, replies = {};
const box = {
  console, setTimeout, clearTimeout, Promise, AbortController, DOMException, URLSearchParams, URL, Intl, Date, crypto: globalThis.crypto,
  API: '', token: 'tok', me: { id: 'u1' },
  location: { search: '', href: '', pathname: '/sol/app', origin: 'https://example.test' }, history: { replaceState: noop },
  localStorage: { getItem: () => null, setItem: noop, removeItem: noop }, sessionStorage: { getItem: () => null, setItem: noop, removeItem: noop },
  matchMedia: () => ({ matches: true, addEventListener: noop }), requestAnimationFrame: noop, addEventListener: noop,
  document: { getElementById: el, querySelector: () => null, querySelectorAll: () => [], addEventListener: noop, removeEventListener: noop, createElement: () => el('new'), activeElement: null, documentElement: el('root'), body: el('body') },
};
box.window = box; box.globalThis = box;
vm.createContext(box);
for (const f of ['core/features.js', 'core/state.js', 'core/router.js', 'core/api.js', 'core/guard.js', 'core/dialog.js', 'core/badge.js',
  'pages/dashboard.js', 'pages/discover.js', 'pages/catalog.js', 'pages/premium.js']) {
  vm.runInContext(readFileSync(join(APP, f), 'utf8'), box, { filename: f });
}
box.__api = async (path, opts = {}) => {
  if (opts.method === 'POST') {
    posts.push(path);
    const reply = replies[path];
    if (reply instanceof Error) throw reply;
    if (typeof reply === 'function') return reply();
    return reply ?? {};
  }
  if (!(path in answers)) throw new Error('no answer for ' + path);
  return answers[path];
};
vm.runInContext('api = __api;', box);
const V = (code) => vm.runInContext(code, box);

const OLD = /9\.99|14\.99|premium|upgrade|free plan/i, CHECKOUT = /checkout\(/i;
const tests = [];
const test = (name, fn) => tests.push([name, fn]);
const NO_PLAN = { can_join: false, status: 'NONE', trial_end: null, current_period_end: null, cancel_at_period_end: false, price_cents: 1400, checkout_open: false, can_undo_cancel: false };
const page = async (sub, invoices = [], plan = NO_PLAN) => {
  answers = { '/subscriptions/me': sub, '/subscriptions/invoices': invoices, '/participation/me': plan };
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
// ── The $14 membership page ──
const DATE = '2027-01-25T17:00:00Z', SHOWN = 'Jan 25, 2027';
const OPEN = { ...NO_PLAN, checkout_open: true };
const LIVE = { ...OPEN, can_join: true, status: 'ACTIVE', current_period_end: DATE };
const show = async (plan) => { await page(NONE, [], { ...OPEN, ...plan }); return els.premiumContent.innerHTML; };
const buttons = (html) => [...html.matchAll(/<button[^>]*>([^<]+)<\/button>/g)].map(m => m[1]);
const says = (html) => html.replace(/<aside[\s\S]*/, '').replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').replace(/&#39;/g, "'");
const fail_ = (status, message = 'Check that STRIPE_API_KEY is set. See the sol-api logs.') => Object.assign(new Error(message), { status });

test('membership: one state for each thing the server can say', async () => {
  const table = [
    [{}, 'MySol costs $14 a month. It repeats every month until you cancel.', ['Start membership']],
    [{ status: 'INCOMPLETE' }, "Your payment isn't finished yet.", ['Continue to payment', 'Check again', 'Cancel membership']],
    [{ status: 'INCOMPLETE', cancel_at_period_end: true }, 'You cancelled before your payment was confirmed.', ['Start membership']],
    [LIVE, `Your next $14 payment is on ${SHOWN}.`, ['Cancel membership']],
    [{ ...LIVE, status: 'TRIALING', trial_end: DATE }, `Your first $14 payment is on ${SHOWN}.`, ['Cancel membership']],
    [{ ...LIVE, cancel_at_period_end: true, can_undo_cancel: true }, `Your membership ends on ${SHOWN}. You won't be charged again.`, ['Keep my membership']],
    [{ ...LIVE, cancel_at_period_end: true }, `Your membership ends on ${SHOWN}. You won't be charged again.`, []],
    [{ ...LIVE, status: 'PAST_DUE' }, "Your last payment didn't go through.", ['Pay now', 'Cancel membership']],
    [{ ...LIVE, status: 'PAST_DUE', can_join: false }, "Your last payment didn't go through. Your membership is paused.", ['Start again', 'Cancel membership']],
    [{ status: 'CANCELED' }, 'Your membership has ended.', ['Start again']],
    [{ status: 'SOMETHING_NEW' }, "We couldn't load your membership right now.", ['Check again']],
  ];
  for (const [plan, text, expected] of table) {
    const html = await show(plan);
    assert(says(html).includes(text), `${JSON.stringify(plan)}\n      wanted: ${text}\n      got: ${says(html)}`);
    assert.deepEqual(buttons(html), expected, text);
  }
});
test('membership: no start button while checkout is closed, or at any other price', async () => {
  const older = { ...NO_PLAN }; delete older.checkout_open;   // a server from before this page
  for (const plan of [NO_PLAN, older, { ...OPEN, price_cents: 1499 }, { ...OPEN, price_cents: '1400' }]) {
    for (const status of ['NONE', 'CANCELED', 'INCOMPLETE', 'PAST_DUE']) {
      const html = await page(NONE, [], { ...plan, status });
      assert(!/startMembership/.test(html), `${status} offers a checkout: ${JSON.stringify(plan)}`);
      posts.length = 0; await V('startMembership(null)'); assert.deepEqual(posts, []);
    }
    assert((await page(NONE, [], plan)).includes('Nobody is charged during the beta'));
  }
});
test('membership: a date the server did not send is never made up', async () => {
  const text = says(await show({ ...LIVE, current_period_end: null }));
  assert(text.includes('It repeats every month until you cancel.')); assert(!/\b20\d\d\b|null|undefined|Invalid/.test(text), text);
  assert(says(await show({ ...LIVE, current_period_end: null, cancel_at_period_end: true })).includes('Your membership is set to end.'));
});
test('membership: Start opens Stripe once, however often it is pressed', async () => {
  await show({}); posts.length = 0; box.location.href = '';
  replies['/participation/checkout'] = { checkout_url: 'https://checkout.stripe.com/c/1' };
  await Promise.all([V('startMembership(null)'), V('startMembership(null)')]); await V('startMembership(null)');
  assert.deepEqual(posts, ['/participation/checkout']); assert.equal(box.location.href, 'https://checkout.stripe.com/c/1');
  V("SolGuard.release('participation:checkout')");
});
test('membership: an address that is not a web page is never opened', async () => {
  await show({}); box.location.href = '';
  replies['/participation/checkout'] = { checkout_url: 'javascript:alert(1)' };
  await V('startMembership(null)'); assert.equal(box.location.href, ''); assert(!V("SolGuard.isLocked('participation:checkout')"));
});
test('membership: a failure is told in plain words, never the server\'s own', async () => {
  const plain = (id) => { const t = els[id].textContent; assert(t); assert(!/STRIPE|sol-api|log/i.test(t), t); return t; };
  await show({}); replies['/participation/checkout'] = fail_(502); await V('startMembership(null)');
  assert.match(plain('planActionErr'), /couldn't open the payment page/);
  replies['/participation/checkout'] = fail_(403); await V('startMembership(null)'); assert.match(plain('planActionErr'), /aren't open yet/);
  await show(LIVE); V('openPlanCancel()'); replies['/participation/cancel'] = fail_(502); await V('confirmPlanCancel()');
  assert.match(plain('planCancelErr'), /still on/); assert.equal(els.planCancelConfirm.disabled, false);
  await show({ ...LIVE, cancel_at_period_end: true, can_undo_cancel: true }); replies['/participation/resume'] = fail_(502); await V('resumeMembership(null)');
  assert.match(plain('planActionErr'), /still set to end/);
});
test('membership: "already active" shows the active plan instead of an error', async () => {
  await show({ status: 'INCOMPLETE' }); replies['/participation/checkout'] = fail_(409); answers['/participation/me'] = LIVE;
  await V('startMembership(null)'); assert(says(els.premiumContent.innerHTML).includes('Your membership is on.'));
});
test('membership: cancel is one press and one question, then shows what the server says', async () => {
  await show(LIVE); posts.length = 0; delete replies['/participation/cancel'];
  V('openPlanCancel()'); assert(els.planCancelBody.textContent.includes(SHOWN)); assert.deepEqual(posts, []);
  replies['/participation/cancel'] = () => { answers['/participation/me'] = { ...LIVE, cancel_at_period_end: true }; return null; };
  await Promise.all([V('confirmPlanCancel()'), V('confirmPlanCancel()')]);
  assert.deepEqual(posts, ['/participation/cancel']); assert(says(els.premiumContent.innerHTML).includes(`ends on ${SHOWN}`));
  await show({ ...LIVE, status: 'PAST_DUE' }); V('openPlanCancel()'); assert(/ends now/.test(els.planCancelBody.textContent));
});
test('membership: keeping it brings back the server\'s next payment date', async () => {
  await show({ ...LIVE, cancel_at_period_end: true, can_undo_cancel: true });
  replies['/participation/resume'] = () => { answers['/participation/me'] = LIVE; return null; };
  posts.length = 0; await V('resumeMembership(null)');
  assert.deepEqual(posts, ['/participation/resume']); assert(says(els.premiumContent.innerHTML).includes(`next $14 payment is on ${SHOWN}`));
});
test('membership: back from Stripe it says "being confirmed" and keeps asking until the server agrees', async () => {
  const timers = []; const real = box.setTimeout; box.setTimeout = (fn) => timers.push(fn);
  els['page-premium'] = { ...el('page-premium'), classList: { contains: () => true } };
  try {
    box.location.search = '?participation=success';
    let html = await show({ status: 'INCOMPLETE' }); box.location.search = '';
    assert(says(html).includes('Your payment is being confirmed.')); assert(!/active|received/i.test(says(html))); assert(buttons(html).includes('Cancel membership'));
    await timers.pop()(); assert(says(els.premiumContent.innerHTML).includes('being confirmed'));
    answers['/participation/me'] = LIVE; await timers.pop()();
    assert(says(els.premiumContent.innerHTML).includes('Your membership is on.')); assert.equal(timers.length, 0, 'still asking after the answer');

    box.location.search = '?participation=success'; await show({ status: 'INCOMPLETE' }); box.location.search = '';
    let asked = 0; while (timers.length) { asked++; assert(asked < 50); await timers.pop()(); }
    assert.equal(asked, 10); assert(says(els.premiumContent.innerHTML).includes("isn't finished yet"));

    box.location.search = '?participation=cancel'; html = await show({ status: 'INCOMPLETE' });
    assert(says(html).includes('You left the payment page before paying.'));
  } finally { box.location.search = ''; box.setTimeout = real; }
});
test('membership: someone with the old plan and the $14 one sees both', async () => {
  const html = await page({ is_premium: true, status: 'ACTIVE', cancel_at_period_end: false, current_period_end: DATE, price_cents: 1499 }, [], LIVE);
  assert(html.includes('openPlanCancel()') && html.includes('openCancelDialog()'));
});
test('membership: the cancel question is on the page that asks it, and the return opens that page', () => {
  const html = readFileSync(join(APP, '..', 'app.html'), 'utf8');
  const section = html.slice(html.indexOf('id="page-premium"'), html.indexOf('id="page-notifications"'));
  for (const id of ['planCancelDialog', 'planCancelBody', 'planCancelErr', 'planCancelConfirm']) assert.equal(section.split(`id="${id}"`).length, 2, id);
  assert(/participation'\)\) nav\(featureOn\('catalog'\) \? 'catalog' : 'premium'\)/.test(readFileSync(join(APP, 'core/api.js'), 'utf8')));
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
