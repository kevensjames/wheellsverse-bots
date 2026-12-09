// SOL member app — test harness generator (Node).
//
// Generates frontend/sol/boot-test.html: the CURRENT app.html with an injected,
// query- and AbortSignal-aware MOCK backend. This lets the real modular frontend
// boot and run the primary member journeys in a browser WITHOUT the Sol backend
// (a separate repo) and without any real auth, payment, or PII.
//
// The generated boot-test.html is git-ignored and MUST NOT be committed — it
// embeds the internal API route map, which is fine for a local test file but
// would be recon material if served in production. Only this generator is
// committed. Import generateHarness() from journeys.mjs, or run directly:
//   node tests/sol-frontend/harness.mjs            (boot-test.html)
//   node tests/sol-frontend/harness.mjs --records  (boot-test-records.html)
//
// Records mode (generateHarness({ records: true }), file boot-test-records.html,
// also git-ignored): record-only circles, owner decisions 2026-11-30. It switches
// SOL_FEATURES.record_only on, adds one synthetic record-only circle, mirrors the
// backend's /groups/{id}/records rules in memory (kept in sessionStorage so a
// reload keeps them), and shows a fixture-only persona switch (organizer, member,
// co-organizer) that works at phone size. In both modes any record route the
// mock does not serve answers 404, like the API.
import { readFileSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const SOL = join(HERE, '..', '..', 'frontend', 'sol');   // repo/frontend/sol
export const HARNESS_PATH = join(SOL, 'boot-test.html');
export const HARNESS_URL_PATH = '/sol/boot-test.html';
export const RECORDS_HARNESS_PATH = join(SOL, 'boot-test-records.html');
export const RECORDS_HARNESS_URL_PATH = '/sol/boot-test-records.html';

// Records mode: one synthetic record-only circle and three synthetic personas
// (separate accounts). Names and ids are made up; .invalid addresses never route.
export const RECORD_CIRCLE_ID = 'abab7777-7777-4777-8777-abababababab';
export const PERSONAS = {
  organizer: { id: '0aaa0001-0000-4000-8000-00000000a001', full_name: 'Olive Organizer', email: 'olive@fixture.invalid', label: 'Organizer (Olive)' },
  member: { id: '0aaa0002-0000-4000-8000-00000000a002', full_name: 'Ana Member', email: 'ana@fixture.invalid', label: 'Member (Ana)' },
  co_organizer: { id: '0aaa0003-0000-4000-8000-00000000a003', full_name: 'Cora Member', email: 'cora@fixture.invalid', label: 'Co-organizer (Cora)' },
};

// Stable fake ids (never real). Exported so journeys.mjs can reference them.
export const IDS = {
  U: 'aaaa1111-1111-4111-8111-aaaaaaaaaaaa',
  G_ACT: 'bbbb2222-2222-4222-8222-bbbbbbbbbbbb',
  G_FORM: 'cccc3333-3333-4333-8333-cccccccccccc',
  GOAL: 'dddd4444-4444-4444-8444-dddddddddddd',
  BANK: 'eeee5555-5555-4555-8555-eeeeeeeeeeee',
  POST: 'ffff6666-6666-4666-8666-ffffffffffff',
};

function seed() {
  const { U, G_ACT, G_FORM, GOAL, BANK, POST } = IDS;
  return {
    user: { id: U, email: 'test@sol.app', full_name: 'Test User', kyc_status: 'VERIFIED', account_status: 'ACTIVE', is_admin: true },
    groupsActive: [{
      id: G_ACT, name: 'Family Savings Circle', status: 'ACTIVE',
      contribution_cents: 20000, fee_bps: 1000, member_count: 6, max_members: 6,
      current_cycle_number: 2, payout_day_of_month: 15,
      current_cycle: { cycle_number: 2, status: 'COLLECTING', total_collected_cents: 80000, recipient_id: U },
      invite_code: 'FAM123', is_private: true, created_by: U,
      members: [
        { id: U, name: 'You', position: 1, user_id: U, status: 'ACTIVE', has_received_payout: false },
        { id: 'm2', name: 'SOL member', position: 2, user_id: 'u2', status: 'ACTIVE', has_received_payout: true },
      ],
    }],
    groupsForming: [{
      id: G_FORM, name: 'New Year Circle', status: 'FORMING',
      contribution_cents: 15000, fee_bps: 1000, member_count: 3, max_members: 8,
      current_cycle_number: 0, current_cycle: 0, payout_day_of_month: 1,
      invite_code: 'NY2026', is_private: false, created_by: 'u9', members: [],
    }],
    goals: [{
      id: GOAL, type: 'EMERGENCY_FUND', name: 'Emergency fund',
      target_cents: 500000, saved_cents: 200000, target_date: '2026-12-31',
      status: 'ACTIVE', progress_percent: 40, created_at: '2026-01-01T00:00:00Z', updated_at: '2026-07-01T00:00:00Z',
    }],
    notifications: {
      unread_count: 2,
      notifications: [
        { id: 'n1', type: 'PAYMENT_DUE', title: 'Contribution due', body: 'Your Family Savings Circle contribution is due Jul 15.', created_at: '2026-07-10T12:00:00Z', read: false, read_at: null, related_group_id: G_ACT },
        { id: 'n2', type: 'PAYOUT', title: 'Payout scheduled', body: 'A payout is scheduled for next cycle.', created_at: '2026-07-08T12:00:00Z', read: false, read_at: null, related_group_id: G_ACT },
      ],
      items: [],
    },
    subscription: { is_premium: true, status: 'ACTIVE', cancel_at_period_end: false, current_period_end: '2026-08-01T00:00:00Z', price_cents: 1499 },
    invoices: [
      { amount_cents: 1499, created_at: '2026-07-01T00:00:00Z', hosted_url: 'https://invoice.stripe.com/i/test_abc', status: 'paid' },
      { amount_cents: 1499, created_at: '2026-06-01T00:00:00Z', hosted_url: 'https://invoice.stripe.com/i/test_def', status: 'paid' },
    ],
    bank: [{ id: BANK, account_last4: '4321', account_type: 'checking', institution_name: 'Test Bank', is_primary: true, status: 'verified', verified: true, created_at: '2026-05-01T00:00:00Z' }],
    trust: { sol_score: 720, max_score: 850, components: { on_time_payments: 95, circles_completed: 80, account_tenure: 60 }, badges: [{ title: 'On-time payer', description: 'Paid on time 12 months running.' }] },
    timeline: {
      next_contribution: { amount_cents: 20000, group_name: 'Family Savings Circle', due_date: '2026-07-15' },
      upcoming_payout: { amount_cents: 108000, net_cents: 108000, date: '2026-09-15', payout_date: '2026-09-15' },
      remaining_payments: 4,
      circle_progress: [{ group_name: 'Family Savings Circle', current_cycle: 2, total_cycles: 6 }],
      payment_history: [
        { created_at: '2026-06-15T00:00:00Z', amount_cents: 20000, status: 'COMPLETED' },
        { created_at: '2026-05-15T00:00:00Z', amount_cents: 20000, status: 'COMPLETED' },
      ],
    },
    payments: [{ id: 'p1', group_id: G_ACT, amount_cents: 20000, status: 'COMPLETED', created_at: '2026-06-15T00:00:00Z' }],
    feed: [{ id: POST, ref: POST, author: 'SOL member', author_id: 'u2', user_id: 'u2', body: 'Just completed my first circle! Grateful for this community.', text: 'Just completed my first circle!', created_at: '2026-07-12T09:00:00Z', created: '2026-07-12T09:00:00Z', scope: 'CIRCLE', group_id: G_ACT, mine: false }],
    comments: [{ id: 'c1', ref: 'c1', author: 'You', body: 'Congratulations!', created_at: '2026-07-12T10:00:00Z', mine: true, user_id: IDS.U }],
    // Phase 3 — Circle Catalog (admin-defined offerings) + participation gate.
    catalog: [
      { id: 'a1a1a1a1-1111-4111-8111-a1a1a1a1a1a1', name: 'Weekly Starter Circle', description: 'A small weekly circle to build the saving habit.', status: 'OPEN', contribution_cents: 5000, cadence: 'WEEKLY', entry_fee_cents: 500, fee_bps: 1000, member_count: 3, max_members: 8, payout_day_of_month: null, is_private: false, tier: 'STANDARD' },
      { id: 'b2b2b2b2-2222-4222-8222-b2b2b2b2b2b2', name: 'Monthly Family Circle', description: 'Monthly contributions toward bigger goals.', status: 'FORMING', contribution_cents: 20000, cadence: 'MONTHLY', entry_fee_cents: 0, fee_bps: 1000, member_count: 5, max_members: 6, payout_day_of_month: 15, is_private: false, tier: 'STANDARD' },
      { id: 'c3c3c3c3-3333-4333-8333-c3c3c3c3c3c3', name: 'Private Biweekly Circle', description: 'Invite-only, every two weeks.', status: 'FULL', contribution_cents: 10000, cadence: 'BIWEEKLY', entry_fee_cents: 1000, fee_bps: 1000, member_count: 8, max_members: 8, payout_day_of_month: null, is_private: true, tier: 'PREMIUM' },
    ],
    participation: { can_join: true, status: 'TRIALING', trial_end: '2026-08-15T00:00:00Z', current_period_end: '2026-08-15T00:00:00Z', price_cents: 1400 },
    eligibility: { can_join: true, checks: { subscription: 'ok', kyc: 'ok', bank: 'ok', account: 'ok' }, your_position: 4, entry_fee_cents: 500, entry_fee_refundable_until: 'FORMING_END' },
    adminCircles: [
      { id: 'a1a1a1a1-1111-4111-8111-a1a1a1a1a1a1', name: 'Weekly Starter Circle', status: 'OPEN', contribution_cents: 5000, entry_fee_cents: 500, cadence: 'WEEKLY', member_count: 3, max_members: 8, is_private: false },
      { id: 'd4d4d4d4-4444-4444-8444-d4d4d4d4d4d4', name: 'Draft Autumn Circle', status: 'DRAFT', contribution_cents: 25000, entry_fee_cents: 0, cadence: 'MONTHLY', member_count: 0, max_members: 10, is_private: false },
      { id: 'c3c3c3c3-3333-4333-8333-c3c3c3c3c3c3', name: 'Private Biweekly Circle', status: 'CLOSED', contribution_cents: 10000, entry_fee_cents: 1000, cadence: 'BIWEEKLY', member_count: 8, max_members: 8, is_private: true },
    ],
    adminParticipants: [{ position: 1, status: 'ACTIVE' }, { position: 2, status: 'COMPLETED' }, { position: 3, status: 'PENDING' }],
  };
}

function mockBlock(records) {
  // Injected verbatim into the page <head>; runs before the module scripts.
  return `
<script data-fixture="mock">
// ── Enriched mock backend (test harness — NOT committed) ──────────────────────
localStorage.setItem('sol_token','boot-test-token');
localStorage.setItem('sol_refresh','r');
const SEED = ${JSON.stringify(seed())};
window.__errs = [];
window.addEventListener('error', e => window.__errs.push(String(e.message || e.error)));
window.addEventListener('unhandledrejection', e => window.__errs.push('unhandledrejection: ' + String(e.reason)));
window.__reqLog = [];
function _mockResolve(rawUrl, opts) {
  const method = ((opts && opts.method) || 'GET').toUpperCase();
  const full = String(rawUrl).replace(/^https?:\\/\\/[^/]+/, '');
  const [path, query = ''] = full.split('?');
  const sig = opts && opts.signal;
  window.__reqLog.push({ method, url: full, hadSignal: !!sig, abortedAtSend: !!(sig && sig.aborted) });
  // Record-only routes: served by the records fixture, else 404 like the API.
  if (/^\\/groups\\/[^/]+\\/records(\\/|$)/.test(path)) {
    if (window.__fxRecords) return window.__fxRecords(method, path, opts && opts.body);
    return { __mock: true, status: 404, body: { detail: { error: 'record_unavailable', message: 'Record unavailable.' } } };
  }
  if (window.__fxUser && path === '/auth/me') return window.__fxUser();
  if (window.__fxGroups && path === '/groups' && method === 'GET') return window.__fxGroups(/status=FORMING/.test(query) ? SEED.groupsForming : SEED.groupsActive);
  if (method !== 'GET') {
    if (/^\\/feed\\/[^/]+\\/like$/.test(path)) return { liked: method === 'POST', like_count: method === 'POST' ? 1 : 0 };
    if (path === '/subscriptions/checkout') return { checkout_url: 'about:blank#mock-checkout' };
    if (path === '/payments/initiate') return { checkout_url: 'about:blank#mock-pay', status: 'PENDING' };
    if (path === '/goals' && method === 'POST') return SEED.goals[0];
    if (/^\\/catalog\\/[^/]+\\/join$/.test(path)) return { id: path.split('/')[2], members: [{ user_id: SEED.user.id, position: 5, status: 'ACTIVE' }] };
    if (path === '/participation/checkout') return { checkout_url: 'about:blank#mock-participation-checkout' };
    if (path === '/participation/cancel') return {};
    if (path === '/admin/circles' && method === 'POST') return { id: 'e5e5e5e5-5555-4555-8555-e5e5e5e5e5e5', name: 'New circle', status: 'DRAFT' };
    if (/^\\/admin\\/circles\\/[^/]+\\/close$/.test(path)) return {};
    if (/^\\/admin\\/circles\\/[^/]+$/.test(path) && method === 'PATCH') return { id: path.split('/')[3] };
    return {};
  }
  if (path === '/auth/me') return SEED.user;
  if (path === '/groups') return /status=FORMING/.test(query) ? SEED.groupsForming : SEED.groupsActive;
  if (/^\\/groups\\/[^/]+\\/my-payments$/.test(path)) return SEED.payments;
  if (/^\\/groups\\/[^/]+$/.test(path)) { const gid = path.split('/')[2]; return (SEED.groupsForming[0] && gid === SEED.groupsForming[0].id) ? SEED.groupsForming[0] : SEED.groupsActive[0]; }
  if (path === '/goals') return SEED.goals;
  if (/^\\/goals\\/[^/]+$/.test(path)) return SEED.goals[0];
  if (path === '/notifications') return SEED.notifications;
  if (path === '/subscriptions/me') return SEED.subscription;
  if (path === '/subscriptions/invoices') return SEED.invoices;
  if (path === '/bank/list') return SEED.bank;
  if (path === '/trust/me') return SEED.trust;
  if (path === '/timeline/me') return SEED.timeline;
  if (path === '/payments/my') return SEED.payments;
  if (path === '/feed') return /offset=0/.test(query) || !/offset=/.test(query) ? SEED.feed : [];
  if (/^\\/feed\\/[^/]+\\/comments$/.test(path)) return SEED.comments;
  if (path === '/kyc/submit') return { kyc_status: 'VERIFIED' };
  if (path === '/catalog') return SEED.catalog;
  if (/^\\/catalog\\/[^/]+\\/eligibility$/.test(path)) return SEED.eligibility;
  if (/^\\/catalog\\/[^/]+$/.test(path)) { const cid = path.split('/')[2]; return SEED.catalog.find(c => c.id === cid) || SEED.catalog[0]; }
  if (path === '/participation/me') return SEED.participation;
  if (path === '/admin/circles') return SEED.adminCircles;
  if (/^\\/admin\\/circles\\/[^/]+\\/participants$/.test(path)) return SEED.adminParticipants;
  return [];
}
window.fetch = async (u, o) => {
  const opts = o || {}; const sig = opts.signal;
  const res = _mockResolve(u, opts);
  // A route may answer { __mock: true, status, body } for a non-200 answer.
  const status = (res && res.__mock === true) ? res.status : 200;
  const body = (res && res.__mock === true) ? res.body : res;
  const err = () => new DOMException('The user aborted a request.', 'AbortError');
  if (sig && sig.aborted) throw err();
  const delay = /__slow/.test(String(u)) ? 300 : 0;
  await new Promise((res, rej) => { const t = setTimeout(res, delay); if (sig) sig.addEventListener('abort', () => { clearTimeout(t); rej(err()); }, { once: true }); });
  return { ok: status >= 200 && status < 300, status, statusText: '', json: async () => body, text: async () => JSON.stringify(body) };
};
</script>
${records ? recordsBlock() : ''}`;
}

// ── Records mode (in-page code; injected with Function.prototype.toString) ────
// Self-contained: these functions run in the page and use only their argument
// and browser globals. They mirror wheellsverse-sol app/services/records.py.
function fixtureRecords(cfg) {
  const KEY = 'sol_fixture_records', MAX = 9007199254740991, EVIDENCE = 'SELF_REPORTED_NOT_PAYMENT';
  const NOTICE = 'Members pay each other outside MYSOL. MYSOL keeps these records only. It never collects, holds or sends money.';
  const P = cfg.personas, G = cfg.circleId, ORG = P.organizer.id;
  const MEMBERS = [P.organizer.id, P.member.id, P.co_organizer.id];
  const persona = () => { const k = sessionStorage.getItem('sol_fixture_persona'); return P[k] ? k : 'organizer'; };
  const actor = () => P[persona()].id;
  const load = () => { try { return JSON.parse(sessionStorage.getItem(KEY)) || null; } catch (e) { return null; } };
  const fresh = () => ({ co: null, events: [], keys: {}, roleAudits: [], last: 0 });
  const save = (s) => sessionStorage.setItem(KEY, JSON.stringify(s));
  const reply = (status, body) => ({ __mock: true, status, body });
  const fail = (status, error, message) => reply(status, { detail: { error, message } });
  const unavailable = () => fail(404, 'record_unavailable', 'Record unavailable.');
  const invalid = (msg) => reply(422, { detail: [{ loc: ['body'], msg }] });
  const role = (s, uid) => (uid === ORG ? 'ORGANIZER' : uid === s.co ? 'CO_ORGANIZER' : 'MEMBER');
  const firstName = (uid) => { const p = Object.values(P).find(x => x.id === uid); return p ? p.full_name.split(' ')[0] : 'Member'; };
  const newId = () => (crypto.randomUUID ? crypto.randomUUID() : 'fx-' + Math.random().toString(16).slice(2));
  const now = (s) => { const t = Math.max(Date.now(), s.last + 1); s.last = t; return new Date(t).toISOString(); };
  const history = (s, root) => s.events.filter(e => e.root_id === root);
  const values = (h) => h.filter(e => e.kind === 'REPORT' || e.kind === 'CORRECTION').sort((a, b) => a.revision - b.revision);
  const reviews = (h, target, kind) => h.filter(e => e.kind === kind && e.target_id === target);
  const okKey = (k) => typeof k === 'string' && /^[A-Za-z0-9_-]{1,64}$/.test(k);
  const okAmount = (a) => typeof a === 'number' && Number.isInteger(a) && a > 0 && a <= MAX;

  function book(s, who) {
    const roots = [];
    for (const e of s.events) if (!roots.includes(e.root_id)) roots.push(e.root_id);
    const entries = roots.map(root => {
      const h = history(s, root), latest = values(h).slice(-1)[0];
      const state = reviews(h, latest.id, 'DISPUTE').length ? 'DISPUTED' : reviews(h, latest.id, 'CONFIRMATION').length ? 'CONFIRMED' : 'SELF_REPORTED';
      return { root_id: root, subject_id: latest.subject_id, state, revision_id: latest.id, revision: latest.revision, amount_cents: latest.amount_cents, events: h };
    }).reverse();
    return {
      group_id: G, group_name: cfg.circleName, record_only: true, notice: NOTICE,
      organizer_id: ORG, co_organizer_id: s.co, viewer: { user_id: who, role: role(s, who) },
      people: MEMBERS.map(uid => ({ user_id: uid, display_name: firstName(uid), role: role(s, uid) })),
      entries,
    };
  }

  function append(s, who, key, fp, ev) {
    s.events.push(ev);
    s.keys[who + '|' + key] = { fp, id: ev.id };
    save(s);
    return reply(201, ev);
  }

  window.__fxUser = () => {
    const p = P[persona()];
    return { id: p.id, email: p.email, full_name: p.full_name, kyc_status: 'VERIFIED', account_status: 'ACTIVE', is_admin: false };
  };
  window.__fxGroups = (list) => [{
    id: G, name: cfg.circleName, status: 'FORMING', record_only: true, is_member: true, is_private: true,
    contribution_cents: 5000, fee_bps: 0, member_count: MEMBERS.length, max_members: 10, current_cycle_number: 0,
    payout_day_of_month: 1, created_by: ORG,
  }].concat(list || []);

  window.__fxRecords = (method, path, rawBody) => {
    const m = path.match(/^\/groups\/([^/]+)\/records(\/.*)?$/);
    if (!m || m[1] !== G) return unavailable();
    const s = load() || fresh(), who = actor(), rest = m[2] || '';
    let body = {};
    if (rawBody) { try { body = JSON.parse(rawBody); } catch (e) { return invalid('Invalid JSON'); } }
    if (method === 'GET' && rest === '') return reply(200, book(s, who));
    const isOrg = who === ORG;
    if (rest === '/co-organizer' && (method === 'PUT' || method === 'DELETE')) {
      if (!isOrg) return fail(403, 'organizer_required', 'Only the organizer can choose a co-organizer.');
      if (method === 'DELETE') {
        if (s.co) s.roleAudits.push({ action: 'CO_ORGANIZER_CLEARED', subject_id: s.co, at: now(s) });
        s.co = null; save(s); return reply(200, { co_organizer_id: null });
      }
      if (!body.user_id || body.user_id === ORG || !MEMBERS.includes(body.user_id)) {
        return fail(422, 'co_organizer_must_be_another_member', 'The co-organizer must be another member of this circle.');
      }
      if (s.co !== body.user_id) { s.co = body.user_id; s.roleAudits.push({ action: 'CO_ORGANIZER_SET', subject_id: s.co, at: now(s) }); save(s); }
      return reply(200, { co_organizer_id: s.co });
    }
    if (method === 'POST' && rest === '/reports') {
      if (!okAmount(body.amount_cents)) return invalid('amount_cents must be a whole number of cents above 0');
      if (!okKey(body.request_key)) return invalid('request_key must be 1-64 of A-Z a-z 0-9 _ -');
      const subject = body.subject_id || who;
      if (!isOrg && subject !== who) return fail(403, 'own_record_only', 'You can only record your own payment.');
      if (!MEMBERS.includes(subject)) return unavailable();
      const fp = JSON.stringify(['REPORT', subject, body.amount_cents]);
      const old = s.keys[who + '|' + body.request_key];
      if (old) return old.fp === fp ? reply(201, s.events.find(e => e.id === old.id)) : fail(409, 'request_key_reused', 'This request key was already used for a different request.');
      const id = newId();
      return append(s, who, body.request_key, fp, { id, kind: 'REPORT', subject_id: subject, actor_id: who, amount_cents: body.amount_cents, root_id: id, previous_id: null, target_id: null, revision: 1, recorded_at: now(s), evidence: EVIDENCE });
    }
    const act = rest.match(/^\/([^/]+)\/(confirm|dispute|corrections)$/);
    if (method === 'POST' && act) {
      const root = act[1], kind = act[2];
      if (kind === 'confirm' && who !== ORG && who !== s.co) return fail(403, 'confirmer_required', 'Only the organizer or the co-organizer can confirm a record.');
      if (kind === 'corrections' && !isOrg) return fail(403, 'organizer_required', 'Only the organizer can correct a record.');
      if (kind === 'corrections' && !okAmount(body.amount_cents)) return invalid('amount_cents must be a whole number of cents above 0');
      if (!okKey(body.request_key)) return invalid('request_key must be 1-64 of A-Z a-z 0-9 _ -');
      const target = kind === 'corrections' ? body.previous_id : (body.revision_id || root);
      const fp = JSON.stringify([kind, root, target, kind === 'corrections' ? body.amount_cents : null]);
      const old = s.keys[who + '|' + body.request_key];
      if (old) return old.fp === fp ? reply(201, s.events.find(e => e.id === old.id)) : fail(409, 'request_key_reused', 'This request key was already used for a different request.');
      const h = history(s, root);
      if (!h.length || h[0].kind !== 'REPORT') return unavailable();
      const vals = values(h), latest = vals[vals.length - 1];
      if (latest.id !== target) return fail(409, 'record_version_changed', 'This record changed. Reload and try again.');
      if (kind === 'corrections') {
        if (reviews(h, latest.id, 'CONFIRMATION').length && !reviews(h, latest.id, 'DISPUTE').length) {
          return fail(409, 'confirmed_record_must_be_disputed_first', 'A confirmed amount can only be corrected after someone disputes it.');
        }
        return append(s, who, body.request_key, fp, { id: newId(), kind: 'CORRECTION', subject_id: latest.subject_id, actor_id: who, amount_cents: body.amount_cents, root_id: root, previous_id: latest.id, target_id: null, revision: latest.revision + 1, recorded_at: now(s), evidence: EVIDENCE });
      }
      if (kind === 'confirm') {
        if (who === latest.subject_id || vals.some(e => e.actor_id === who)) return fail(403, 'cannot_confirm_own_record', 'You cannot confirm a payment you recorded or one that is about you.');
        if (reviews(h, latest.id, 'DISPUTE').length) return fail(409, 'record_disputed', 'This amount is disputed. The organizer corrects it first.');
        if (reviews(h, latest.id, 'CONFIRMATION').length) return fail(409, 'already_confirmed', 'This amount is already confirmed.');
      } else if (reviews(h, latest.id, 'DISPUTE').length) {
        return fail(409, 'already_disputed', 'This amount is already disputed.');
      }
      return append(s, who, body.request_key, fp, { id: newId(), kind: kind === 'confirm' ? 'CONFIRMATION' : 'DISPUTE', subject_id: latest.subject_id, actor_id: who, amount_cents: latest.amount_cents, root_id: root, previous_id: null, target_id: latest.id, revision: latest.revision, recorded_at: now(s), evidence: EVIDENCE });
    }
    return unavailable();
  };
}

// The fixture-only persona switch: a bar fixed to the top of the page, one
// button per persona (44px tall, so it works on a phone), plus a reset. A switch
// stores the persona in sessionStorage and reloads; the page then opens Records.
function fixturePersonaBar(cfg) {
  const current = () => { const k = sessionStorage.getItem('sol_fixture_persona'); return cfg.personas[k] ? k : 'organizer'; };
  function mount() {
    if (document.getElementById('fxPersonaBar')) return;
    const tpl = document.getElementById('fxPersonaBarTpl');   // literal markup from recordsBlock()
    if (!tpl) return;
    const bar = tpl.content.firstElementChild.cloneNode(true);
    bar.querySelectorAll('[data-persona]').forEach(b => {
      const key = b.getAttribute('data-persona');
      const on = key === current();
      b.setAttribute('aria-pressed', String(on));
      b.style.background = on ? '#2563eb' : '#1f2937';
      b.addEventListener('click', () => {
        sessionStorage.setItem('sol_fixture_persona', key);
        sessionStorage.setItem('sol_fixture_return', 'records');
        location.reload();
      });
    });
    bar.querySelector('[data-testid="persona-reset"]').addEventListener('click', () => {
      sessionStorage.removeItem('sol_fixture_records');
      sessionStorage.setItem('sol_fixture_return', 'records');
      location.reload();
    });
    document.body.insertBefore(bar, document.body.firstChild);
    const pad = () => { document.body.style.paddingTop = bar.offsetHeight + 'px'; };
    pad();
    window.addEventListener('resize', pad);
  }
  function returnToRecords() {
    if (sessionStorage.getItem('sol_fixture_return') !== 'records') return;
    sessionStorage.removeItem('sol_fixture_return');
    const until = Date.now() + 5000;
    const tick = () => {
      // Wait for init() to load the persona (me), then open Records.
      let ready = false;
      try { ready = typeof nav === 'function' && typeof me !== 'undefined' && !!me; } catch (e) { ready = false; }
      if (ready) { nav('records'); return; }
      if (Date.now() < until) setTimeout(tick, 50);
    };
    tick();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => { mount(); returnToRecords(); });
  else { mount(); returnToRecords(); }
}

function personaBarHtml() {
  const btn = 'min-height:44px;min-width:44px;padding:0 10px;border-radius:8px;border:1px solid #9ca3af;background:#1f2937;color:#fff;font:inherit;cursor:pointer';
  const buttons = Object.entries(PERSONAS).map(([key, p]) =>
    `<button type="button" data-persona="${key}" data-testid="persona-${key}" aria-pressed="false" style="${btn}">${p.label}</button>`).join('');
  return `<div id="fxPersonaBar" role="group" aria-label="Fixture persona (test only)" style="position:fixed;top:0;left:0;right:0;z-index:2147483000;display:flex;flex-wrap:wrap;gap:6px;align-items:center;justify-content:center;padding:6px 8px;background:#111827;color:#fff;font:13px/1.2 system-ui,sans-serif;box-sizing:border-box;max-width:100vw">`
    + `<span>Test only, persona:</span>${buttons}<button type="button" data-testid="persona-reset" style="${btn}">Reset</button></div>`;
}

function recordsBlock() {
  const cfg = { personas: PERSONAS, circleId: RECORD_CIRCLE_ID, circleName: 'Synthetic records circle' };
  return `<template id="fxPersonaBarTpl">${personaBarHtml()}</template>
<script data-fixture="records">
// ── Record-only fixture (test harness only — NOT committed, never served) ─────
(${fixtureRecords.toString()})(${JSON.stringify(cfg)});
(${fixturePersonaBar.toString()})(${JSON.stringify(cfg)});
</script>
`;
}

// Write boot-test.html (or, with { records: true }, boot-test-records.html) from
// the current app.html + mock. Returns the file path.
export function generateHarness({ records = false } = {}) {
  const appHtml = readFileSync(join(SOL, 'app.html'), 'utf8');
  // The mock goes before the first core script that reads the session (core/session.js
  // when app.html has it, else core/state.js).
  const sessionTag = '<script src="/sol/app/core/session.js"></script>';
  const marker = appHtml.includes(sessionTag) ? sessionTag : '<script src="/sol/app/core/state.js"></script>';
  if (!appHtml.includes(marker)) throw new Error('state.js script tag not found in app.html');
  let out = appHtml.replace(marker, mockBlock(records) + marker);
  if (records) {
    // Fixture only: switch the record-only page on once features.js has defined SOL_FEATURES.
    const featTag = '<script src="/sol/app/core/features.js"></script>';
    if (!out.includes(featTag)) throw new Error('features.js script tag not found in app.html');
    out = out.replace(featTag, featTag + '\n<script data-fixture="records-flag">window.SOL_FEATURES = window.SOL_FEATURES || {}; window.SOL_FEATURES.record_only = true;</script>');
  }
  // Cache-bust every /sol/app asset so a static server with no cache headers
  // can't serve a stale module across edits.
  const v = Date.now();
  out = out.replace(/(src|href)="(\/sol\/app\/[^"]+?)"/g, `$1="$2?v=${v}"`);
  const path = records ? RECORDS_HARNESS_PATH : HARNESS_PATH;
  writeFileSync(path, out, 'utf8');
  return path;
}

// Allow running directly: node harness.mjs [--records]
if (import.meta.url === `file://${process.argv[1]}`) {
  const p = generateHarness({ records: process.argv.includes('--records') });
  console.log('wrote', p);
}
