// Record-only fixture: record routes, personas, persona switch (pure Node, zero deps).
//   node tests/sol-frontend/harness-records.test.mjs
//
// Generates the harness pages and runs their injected fixture scripts in a vm
// sandbox (fake window, storage and location), then drives the mock backend
// through window.fetch exactly as the app does. Synthetic data only; nothing
// leaves the process.
//
// Checks:
// - unknown record routes answer 404 (default harness and records harness);
// - the records harness mirrors the backend rules for F1-F3 (report, confirm by
//   organizer or co-organizer only, never your own, dispute, correct, replay);
// - three synthetic personas (organizer, member, co-organizer), /auth/me follows
//   the fixture-only persona switch, and records survive the reload it does;
// - a co-organizer's own report corrected by the organizer: neither may confirm,
//   a member never confirms, the full history stays, and the real records page
//   (rendered here from the fixture's book) says it needs independent confirmation;
// - the persona switch is phone-sized (44px targets) and labelled test-only;
// - every test server in this folder binds 127.0.0.1.
import { readFileSync, unlinkSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';
import { generateHarness, HARNESS_PATH, RECORDS_HARNESS_PATH, PERSONAS, RECORD_CIRCLE_ID } from './harness.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
let pass = 0, fail = 0;
const ok = (cond, msg) => { if (cond) pass++; else { fail++; console.log('  ✗ FAIL:', msg); } };

const fixtureScripts = (html) => [...html.matchAll(/<script data-fixture="[a-z-]+">([\s\S]*?)<\/script>/g)].map(m => m[1]);

// A page load: fresh window, shared sessionStorage (it survives reloads).
function boot(html, session) {
  const store = () => { const m = new Map(); return { getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k), clear: () => m.clear() }; };
  const sandbox = {
    console, crypto: globalThis.crypto, setTimeout, clearTimeout, JSON, Date, Math, URLSearchParams,
    DOMException: globalThis.DOMException,
    localStorage: store(), sessionStorage: session,
    location: { reloads: 0, reload() { this.reloads++; }, search: '' },
    document: { readyState: 'loading', addEventListener() {}, querySelector() { return null }, body: null },
    addEventListener() {},
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  for (const src of fixtureScripts(html)) vm.runInContext(src, sandbox);
  const call = async (method, path, body) => {
    const r = await sandbox.window.fetch('https://api.invalid' + path, { method, body: body === undefined ? undefined : JSON.stringify(body) });
    return { status: r.status, ok: r.ok, body: await r.json() };
  };
  return { sandbox, call };
}
const newSession = () => { const m = new Map(); return { getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k), clear: () => m.clear() }; };
const as = (session, persona) => session.setItem('sol_fixture_persona', persona);

const G = RECORD_CIRCLE_ID;
const R = (s = '') => `/groups/${G}/records${s}`;
const key = (() => { let n = 0; return () => 'fx-key-' + (++n); })();

// ── Default harness: record routes exist only as 404 ─────────────────────────
generateHarness();
const plain = readFileSync(HARNESS_PATH, 'utf8');
{
  const { call } = boot(plain, newSession());
  for (const [m, p] of [['GET', R()], ['POST', R('/reports')], ['GET', '/groups/abc/records'], ['PUT', R('/co-organizer')]]) {
    const r = await call(m, p, m === 'GET' ? undefined : {});
    ok(r.status === 404 && r.body.detail && r.body.detail.error === 'record_unavailable', `default harness: ${m} ${p} -> 404 record_unavailable (got ${r.status})`);
  }
  const me = await call('GET', '/auth/me');
  ok(me.status === 200 && me.body.full_name === 'Test User', 'default harness: /auth/me is still the seeded member');
  ok(!/record_only\s*=\s*true/.test(plain), 'default harness does not switch record_only on');
}

// ── Records harness ──────────────────────────────────────────────────────────
generateHarness({ records: true });
const html = readFileSync(RECORDS_HARNESS_PATH, 'utf8');
ok(/SOL_FEATURES\.record_only\s*=\s*true/.test(html), 'records harness switches SOL_FEATURES.record_only on (fixture only)');
const featIdx = html.indexOf('/sol/app/core/features.js'), flagIdx = html.search(/SOL_FEATURES\.record_only\s*=\s*true/);
ok(featIdx > -1 && flagIdx > featIdx, 'the flag is set after features.js defines SOL_FEATURES');
ok(/data-testid="persona-organizer"/.test(html) && /data-testid="persona-member"/.test(html) && /data-testid="persona-co_organizer"/.test(html),
  'persona switch has one button per persona');
ok(/min-height:\s*44px/.test(html), 'persona buttons are phone-sized (44px targets)');
ok(/test only/i.test(html), 'persona switch is labelled as test-only');
ok(Object.keys(PERSONAS).join(',') === 'organizer,member,co_organizer', 'three personas: organizer, member, co-organizer');
ok(new Set(Object.values(PERSONAS).map(p => p.id)).size === 3, 'personas are separate accounts');

const S = newSession();
let page = boot(html, S);
as(S, 'organizer'); page = boot(html, S);
let me = await page.call('GET', '/auth/me');
ok(me.body.id === PERSONAS.organizer.id && me.body.full_name === PERSONAS.organizer.full_name, '/auth/me follows the persona (organizer)');
const groups = await page.call('GET', '/groups');
const rc = (groups.body || []).find(g => g.id === G);
ok(rc && rc.record_only === true && rc.is_member === true, 'the record-only circle is listed for the persona');

let book = await page.call('GET', R());
ok(book.status === 200 && book.body.viewer.role === 'ORGANIZER' && book.body.co_organizer_id === null, 'organizer reads the empty book');
ok(/outside MYSOL/.test(book.body.notice), 'book carries the records-only notice');

// Unknown record routes 404 in the records harness too.
for (const [m, p] of [['GET', R('/whatever')], ['POST', R('/x/frobnicate')], ['DELETE', R('/reports')], ['GET', '/groups/00000000-0000-4000-8000-000000000000/records']]) {
  const r = await page.call(m, p, m === 'GET' ? undefined : {});
  ok(r.status === 404, `records harness: unknown record route ${m} ${p} -> 404 (got ${r.status})`);
}

// Validation mirrors the API: whole cents and a request-key shape.
for (const bad of [0, -5, 1.5, '50', 9007199254740992]) {
  const r = await page.call('POST', R('/reports'), { amount_cents: bad, request_key: key() });
  ok(r.status === 422, `amount ${JSON.stringify(bad)} -> 422`);
}
ok((await page.call('POST', R('/reports'), { amount_cents: 100, request_key: 'has space' })).status === 422, 'bad request key -> 422');

// F1 organizer's own payment; F2 organizer cannot confirm it (no co-organizer yet).
const k1 = key();
const own = await page.call('POST', R('/reports'), { amount_cents: 5000, request_key: k1 });
ok(own.status === 201 && own.body.kind === 'REPORT' && own.body.evidence === 'SELF_REPORTED_NOT_PAYMENT', 'organizer reports own payment (201 REPORT)');
const replay = await page.call('POST', R('/reports'), { amount_cents: 5000, request_key: k1 });
ok(replay.status === 201 && replay.body.id === own.body.id, 'same key + same body replays the same record');
const reused = await page.call('POST', R('/reports'), { amount_cents: 5001, request_key: k1 });
ok(reused.status === 409 && reused.body.detail.error === 'request_key_reused', 'same key + different body -> 409 request_key_reused');
let r = await page.call('POST', R(`/${own.body.id}/confirm`), { request_key: key() });
ok(r.status === 403 && r.body.detail.error === 'cannot_confirm_own_record', 'organizer confirming own report -> 403 cannot_confirm_own_record');

// Co-organizer designation rules.
r = await page.call('PUT', R('/co-organizer'), { user_id: PERSONAS.organizer.id });
ok(r.status === 422 && r.body.detail.error === 'co_organizer_must_be_another_member', 'organizer cannot be their own co-organizer');
r = await page.call('PUT', R('/co-organizer'), { user_id: PERSONAS.co_organizer.id });
ok(r.status === 200 && r.body.co_organizer_id === PERSONAS.co_organizer.id, 'organizer designates the co-organizer');

// Reload as the member: state survives, member cannot confirm, can report and dispute.
as(S, 'member'); page = boot(html, S);
me = await page.call('GET', '/auth/me');
ok(me.body.id === PERSONAS.member.id, '/auth/me follows the persona (member)');
book = await page.call('GET', R());
ok(book.body.viewer.role === 'MEMBER' && book.body.entries.length === 1, 'records survive the persona reload');
r = await page.call('PUT', R('/co-organizer'), { user_id: PERSONAS.member.id });
ok(r.status === 403 && r.body.detail.error === 'organizer_required', 'member cannot designate a co-organizer');
r = await page.call('POST', R('/reports'), { amount_cents: 100, subject_id: PERSONAS.co_organizer.id, request_key: key() });
ok(r.status === 403 && r.body.detail.error === 'own_record_only', 'member cannot report for someone else');
const ana = await page.call('POST', R('/reports'), { amount_cents: 4000, request_key: key() });
ok(ana.status === 201, 'member reports a payment made outside MYSOL (F1)');
r = await page.call('POST', R(`/${ana.body.id}/confirm`), { request_key: key() });
ok(r.status === 403 && r.body.detail.error === 'confirmer_required', 'member cannot confirm (even their own)');
const d = await page.call('POST', R(`/${own.body.id}/dispute`), { revision_id: own.body.id, request_key: key() });
ok(d.status === 201 && d.body.kind === 'DISPUTE' && d.body.target_id === own.body.id, 'member disputes the organizer\'s amount (F3)');
r = await page.call('POST', R(`/${own.body.id}/dispute`), { request_key: key() });
ok(r.status === 409 && r.body.detail.error === 'already_disputed', 'second dispute -> 409');
r = await page.call('POST', R(`/${own.body.id}/corrections`), { previous_id: own.body.id, amount_cents: 4500, request_key: key() });
ok(r.status === 403 && r.body.detail.error === 'organizer_required', 'member cannot correct');

// A disputed amount cannot be confirmed (the co-organizer did not record it; the
// organizer would get cannot_confirm_own_record first, as from the API).
as(S, 'co_organizer'); page = boot(html, S);
r = await page.call('POST', R(`/${own.body.id}/confirm`), { request_key: key() });
ok(r.status === 409 && r.body.detail.error === 'record_disputed', 'a disputed amount cannot be confirmed');

// Organizer corrects; cannot confirm the correction they made.
as(S, 'organizer'); page = boot(html, S);
const fix = await page.call('POST', R(`/${own.body.id}/corrections`), { previous_id: own.body.id, amount_cents: 4500, request_key: key() });
ok(fix.status === 201 && fix.body.kind === 'CORRECTION' && fix.body.revision === 2, 'organizer corrects (revision 2)');
r = await page.call('POST', R(`/${own.body.id}/confirm`), { revision_id: fix.body.id, request_key: key() });
ok(r.status === 403 && r.body.detail.error === 'cannot_confirm_own_record', 'organizer cannot confirm their own correction');

// Co-organizer confirms both.
as(S, 'co_organizer'); page = boot(html, S);
book = await page.call('GET', R());
ok(book.body.viewer.role === 'CO_ORGANIZER', 'co-organizer persona reads as CO_ORGANIZER');
r = await page.call('POST', R(`/${own.body.id}/confirm`), { request_key: key() });
ok(r.status === 409 && r.body.detail.error === 'record_version_changed', 'confirming the superseded original -> 409 record_version_changed');
r = await page.call('POST', R(`/${own.body.id}/confirm`), { revision_id: fix.body.id, request_key: key() });
ok(r.status === 201 && r.body.kind === 'CONFIRMATION' && r.body.amount_cents === 4500, 'co-organizer confirms the corrected amount (F2/F3)');
r = await page.call('POST', R(`/${ana.body.id}/confirm`), { request_key: key() });
ok(r.status === 201, 'co-organizer confirms the member\'s report');
r = await page.call('POST', R(`/${ana.body.id}/confirm`), { request_key: key() });
ok(r.status === 409 && r.body.detail.error === 'already_confirmed', 'second confirmation -> 409');

book = await page.call('GET', R());
const entry = book.body.entries.find(e => e.root_id === own.body.id);
ok(entry && entry.state === 'CONFIRMED' && entry.amount_cents === 4500 && entry.revision_id === fix.body.id, 'entry state CONFIRMED at the corrected amount');
ok(entry && entry.events.map(e => e.kind).join(',') === 'REPORT,DISPUTE,CORRECTION,CONFIRMATION', 'full history kept in order');
ok(entry && entry.events.map(e => e.actor_id).join(',') === [PERSONAS.organizer.id, PERSONAS.member.id, PERSONAS.organizer.id, PERSONAS.co_organizer.id].join(','), 'every step keeps its actor');
const times = entry ? entry.events.map(e => e.recorded_at) : [];
ok(times.length === 4 && times.every((t, i) => !i || t > times[i - 1]), 'every step keeps its time, in order');
ok(entry && entry.events[0].amount_cents === 5000, 'the original amount is unchanged');
ok(!JSON.stringify(book.body).includes('@'), 'the book carries no e-mail addresses');

// Round 2 owner case: the co-organizer's own report, corrected by the organizer.
// Cora reports, Ana disputes, Olive corrects. Neither Cora (subject and recorder)
// nor Olive (made the correction) may confirm; Ana is no confirmer. Nobody else is.
r = await page.call('POST', R('/reports'), { amount_cents: 6000, request_key: key() });
ok(r.status === 201 && r.body.subject_id === PERSONAS.co_organizer.id, 'co-organizer reports her own payment');
const coRep = r.body;
r = await page.call('POST', R(`/${coRep.id}/confirm`), { request_key: key() });
ok(r.status === 403 && r.body.detail.error === 'cannot_confirm_own_record', 'co-organizer cannot confirm her own report');
as(S, 'member'); page = boot(html, S);
r = await page.call('POST', R(`/${coRep.id}/dispute`), { request_key: key() });
ok(r.status === 201 && r.body.kind === 'DISPUTE', 'member disputes the co-organizer\'s amount');
as(S, 'organizer'); page = boot(html, S);
const coFix = await page.call('POST', R(`/${coRep.id}/corrections`), { previous_id: coRep.id, amount_cents: 5500, request_key: key() });
ok(coFix.status === 201 && coFix.body.kind === 'CORRECTION', 'organizer corrects it to 55.00');
r = await page.call('POST', R(`/${coRep.id}/confirm`), { revision_id: coFix.body.id, request_key: key() });
ok(r.status === 403 && r.body.detail.error === 'cannot_confirm_own_record', 'organizer cannot confirm the correction she made');
as(S, 'co_organizer'); page = boot(html, S);
r = await page.call('POST', R(`/${coRep.id}/confirm`), { revision_id: coFix.body.id, request_key: key() });
ok(r.status === 403 && r.body.detail.error === 'cannot_confirm_own_record', 'co-organizer still cannot confirm (she is its subject and recorder)');
as(S, 'member'); page = boot(html, S);
r = await page.call('POST', R(`/${coRep.id}/confirm`), { revision_id: coFix.body.id, request_key: key() });
ok(r.status === 403 && r.body.detail.error === 'confirmer_required', 'a member is no confirmer');

// The real records page, fed each persona's book from the fixture.
const solFile = (p) => readFileSync(join(HERE, '..', '..', 'frontend', 'sol', p), 'utf8');
const apiSrc = solFile('app/core/api.js');
const helper = (name) => apiSrc.match(new RegExp('^function ' + name.replace('$', '\\$') + '\\(.*$', 'm'))[0];
const pageBox = {};
vm.createContext(pageBox);
vm.runInContext(helper('esc') + '\n' + helper('fmt$') + '\n' + solFile('app/pages/records.js'), pageBox);
for (const persona of ['organizer', 'co_organizer', 'member']) {
  as(S, persona); page = boot(html, S);
  const b = (await page.call('GET', R())).body;
  const e = b.entries.find(x => x.root_id === coRep.id);
  ok(e && e.state === 'SELF_REPORTED' && e.amount_cents === 5500 && e.revision_id === coFix.body.id,
    `${persona}: entry stays SELF_REPORTED at 55.00`);
  ok(e && e.events.map(x => x.kind).join(',') === 'REPORT,DISPUTE,CORRECTION', `${persona}: full history kept in order`);
  ok(e && e.events.map(x => x.actor_id).join(',') === [PERSONAS.co_organizer.id, PERSONAS.member.id, PERSONAS.organizer.id].join(','),
    `${persona}: every step keeps its actor`);
  ok(e && e.events[0].amount_cents === 6000, `${persona}: the original amount is unchanged`);
  pageBox.__args = [e, b];
  ok(vm.runInContext('recNeedsIndependent(...__args)', pageBox) === true, `${persona}: the page finds no independent confirmer`);
  pageBox.__args = [b];
  const words = vm.runInContext('recRenderBook(...__args)', pageBox).replace(/<[^>]+>/g, ' ');
  ok(/still needs independent confirmation/i.test(words), `${persona}: the page says it still needs independent confirmation`);
}

// Reset button clears fixture state only.
S.removeItem('sol_fixture_records'); page = boot(html, S);
ok((await page.call('GET', R())).body.entries.length === 0, 'clearing fixture storage resets the records');

// ── Loopback only ────────────────────────────────────────────────────────────
for (const f of ['journeys.mjs', 'records-journey.mjs']) {
  const src = existsSync(join(HERE, f)) ? readFileSync(join(HERE, f), 'utf8') : '';
  const listens = [...src.matchAll(/\.listen\(([^)]*)\)/g)].map(m => m[1]);
  ok(listens.length > 0 && listens.every(a => /'127\.0\.0\.1'/.test(a)), `${f}: every server.listen binds 127.0.0.1`);
}
const ignore = readFileSync(join(HERE, '..', '..', '.gitignore'), 'utf8');
ok(ignore.includes('frontend/sol/boot-test-records.html'), 'the generated records harness is git-ignored');

for (const p of [HARNESS_PATH, RECORDS_HARNESS_PATH]) { try { unlinkSync(p); } catch {} }
console.log(`\n${fail ? '✗' : '✓'} records fixture: ${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
