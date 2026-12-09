// Record-only circle records page (pure Node, zero dependencies).
//   node tests/sol-frontend/records-page.test.mjs
//
// Owner decisions 2026-11-30: members pay each other outside MYSOL; MYSOL keeps
// records only. The page is shown only behind SOL_FEATURES.record_only and offers:
//   F1  "Report a payment made outside MYSOL"
//   F2  Confirm (organizer or co-organizer; the server's refusal for your own
//       report is shown, never hidden)
//   F3  Dispute, Correct (organizer) and the full history with actor and time.
// Nothing on it collects, holds, sends or promises money.
//
// Loads the REAL pages/records.js in a vm sandbox with the real esc()/fmt$()
// from core/api.js, and checks the app.html wiring as text.
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';

const HERE = dirname(fileURLToPath(import.meta.url));
const SOL = join(HERE, '..', '..', 'frontend', 'sol');
const read = (p) => readFileSync(join(SOL, p), 'utf8');

let pass = 0, fail = 0;
const ok = (cond, msg) => { if (cond) pass++; else { fail++; console.log('  ✗ FAIL:', msg); } };

// ── Wiring ────────────────────────────────────────────────────────────────────
const appHtml = read('app.html');
const features = read('app/core/features.js');
const router = read('app/core/router.js');
const api = read('app/core/api.js');

ok(/record_only:\s*false/.test(features), 'features.js: record_only flag exists and is OFF by default');
ok(/<button[^>]*data-page="records"[^>]*data-feature="record_only"[^>]*hidden/.test(appHtml),
  'app.html: sidebar Records entry is gated by data-feature="record_only" and hidden');
ok(/<button[^>]*class="more-item"[^>]*data-feature="record_only"[^>]*hidden[^>]*navMore\('records'\)/.test(appHtml),
  'app.html: mobile More entry is gated by data-feature="record_only" and hidden');
ok(/<div class="page" id="page-records">/.test(appHtml), 'app.html: #page-records exists');
const order = [...appHtml.matchAll(/<script src="\/sol\/app\/([^"]+)"><\/script>/g)].map(m => m[1]);
ok(order.includes('pages/records.js'), 'app.html loads pages/records.js');
ok(order.indexOf('pages/records.js') > order.indexOf('core/api.js') && order.indexOf('pages/records.js') < order.indexOf('main.js'),
  'pages/records.js loads after core/api.js and before main.js');
ok(/page === 'records' && !featureOn\('record_only'\)\) return;/.test(router), 'router.js: records route is refused while the flag is off');
ok(/if \(page === 'records'\) loadRecords\(\);/.test(router), 'router.js: records route loads the page');
ok(/err\.detail = /.test(api), 'api.js: a refused request keeps the server detail (error code) on the error');

// ── Load the page module ──────────────────────────────────────────────────────
const pick = (name) => {
  const m = api.match(new RegExp('^function ' + name.replace('$', '\\$') + '\\(.*$', 'm'));
  if (!m) throw new Error('helper not found in api.js: ' + name);
  return m[0];
};
const sandbox = { console, crypto: globalThis.crypto };
vm.createContext(sandbox);
vm.runInContext(pick('esc') + '\n' + pick('fmt$'), sandbox);
vm.runInContext(read('app/pages/records.js'), sandbox);
const run = (expr) => vm.runInContext(expr, sandbox);
const call = (fn, ...args) => { sandbox.__args = args; return run(fn + '(...__args)'); };

// ── Amount input (whole cents, never a float) ────────────────────────────────
for (const [input, want] of [['45', 4500], ['45.5', 4550], ['45.50', 4550], [' $1,250.07 ', 125007], ['0.01', 1]]) {
  ok(call('recParseCents', input) === want, `recParseCents(${JSON.stringify(input)}) === ${want}`);
}
for (const bad of ['', '0', '0.00', '-1', '1.234', 'abc', '1e3', '90071992547409.92', null]) {
  ok(call('recParseCents', bad) === null, `recParseCents(${JSON.stringify(bad)}) is refused`);
}

// ── Synthetic book (same shape as GET /groups/{id}/records) ──────────────────
const OLIVE = 'o0000000-0000-4000-8000-000000000001', ANA = 'a0000000-0000-4000-8000-000000000002';
const COR = 'c0000000-0000-4000-8000-000000000003', BEN = 'b0000000-0000-4000-8000-000000000004';
const t = (s) => `2026-11-30T12:00:0${s}Z`;
const ev = (id, kind, actor, amount, extra = {}) => ({
  id, kind, actor_id: actor, subject_id: OLIVE, amount_cents: amount, root_id: 'e1', previous_id: null,
  target_id: null, revision: 1, recorded_at: t(id.length % 10), evidence: 'SELF_REPORTED_NOT_PAYMENT', ...extra,
});
const history = [
  ev('e1', 'REPORT', OLIVE, 5000),
  ev('e22', 'DISPUTE', ANA, 5000, { target_id: 'e1' }),
  ev('e333', 'CORRECTION', OLIVE, 4500, { previous_id: 'e1', revision: 2 }),
  ev('e4444', 'CONFIRMATION', COR, 4500, { target_id: 'e333', revision: 2 }),
];
const book = (role, extra = {}) => ({
  group_id: 'g1', group_name: 'Synthetic <b>circle</b>', record_only: true,
  notice: 'Members pay each other outside MYSOL. MYSOL keeps these records only. It never collects, holds or sends money.',
  organizer_id: OLIVE, co_organizer_id: COR,
  viewer: { user_id: { ORGANIZER: OLIVE, CO_ORGANIZER: COR, MEMBER: ANA }[role], role },
  people: [
    { user_id: OLIVE, display_name: 'Olive', role: 'ORGANIZER' },
    { user_id: COR, display_name: 'Cora', role: 'CO_ORGANIZER' },
    { user_id: ANA, display_name: '<img src=x onerror=alert(1)>', role: 'MEMBER' },
    { user_id: BEN, display_name: 'Ben', role: 'MEMBER' },
  ],
  entries: [
    { root_id: 'e1', subject_id: OLIVE, state: 'CONFIRMED', revision_id: 'e333', revision: 2, amount_cents: 4500, events: history },
    { root_id: 'e9', subject_id: ANA, state: 'SELF_REPORTED', revision_id: 'e9', revision: 1, amount_cents: 4000,
      events: [{ ...ev('e9', 'REPORT', ANA, 4000), subject_id: ANA, root_id: 'e9' }] },
    { root_id: 'e8', subject_id: BEN, state: 'DISPUTED', revision_id: 'e8', revision: 1, amount_cents: 3000,
      events: [{ ...ev('e8', 'REPORT', BEN, 3000), subject_id: BEN, root_id: 'e8' }] },
  ],
  ...extra,
});

// ── Who sees which action ────────────────────────────────────────────────────
const acts = (role, state) => call('recActions', { state }, { role });
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
ok(same(acts('ORGANIZER', 'SELF_REPORTED'), { confirm: true, dispute: true, correct: true }), 'organizer, self-reported: confirm, dispute, correct');
ok(same(acts('CO_ORGANIZER', 'SELF_REPORTED'), { confirm: true, dispute: true, correct: false }), 'co-organizer, self-reported: confirm, dispute');
ok(same(acts('MEMBER', 'SELF_REPORTED'), { confirm: false, dispute: true, correct: false }), 'member, self-reported: dispute only');
ok(same(acts('ORGANIZER', 'DISPUTED'), { confirm: false, dispute: false, correct: true }), 'organizer, disputed: correct only');
ok(same(acts('MEMBER', 'DISPUTED'), { confirm: false, dispute: false, correct: false }), 'member, disputed: nothing');
ok(same(acts('ORGANIZER', 'CONFIRMED'), { confirm: false, dispute: true, correct: false }), 'organizer, confirmed: dispute before any correction');

// ── History lines: actor, amount and time ────────────────────────────────────
const b = book('MEMBER');
const lines = history.map(e => call('recEventLine', e, b));
ok(/^Olive reported \$50\.00/.test(lines[0]), 'REPORT line names actor and amount: ' + lines[0]);
ok(/disputed \$50\.00/.test(lines[1]) && lines[1].includes('&lt;img'), 'DISPUTE line names the (escaped) actor: ' + lines[1]);
ok(/^Olive corrected it to \$45\.00/.test(lines[2]), 'CORRECTION line: ' + lines[2]);
ok(/^Cora confirmed \$45\.00/.test(lines[3]), 'CONFIRMATION line: ' + lines[3]);
ok(lines.every(l => /2026/.test(l)), 'every history line carries its time');

// ── Refusals are shown in plain words ────────────────────────────────────────
const errText = (detail, message) => call('recErrorText', Object.assign(new Error(message || 'x'), { detail }));
ok(/cannot confirm/i.test(errText({ error: 'cannot_confirm_own_record' })), 'own-record refusal has its own text');
ok(/organizer or the co-organizer/i.test(errText({ error: 'confirmer_required' })), 'confirmer refusal text');
ok(/disputed/i.test(errText({ error: 'record_disputed' })), 'disputed refusal text');
ok(/changed/i.test(errText({ error: 'record_version_changed' })), 'stale version text');
ok(errText({ error: 'something_new', message: 'Server says no.' }) === 'Server says no.', 'unknown code falls back to the server message');
ok(errText(undefined, 'Network down').length > 0, 'an error without detail still has text');

// ── Rendering ────────────────────────────────────────────────────────────────
const orgHtml = call('recRenderBook', book('ORGANIZER'));
const memHtml = call('recRenderBook', book('MEMBER'));
ok(orgHtml.includes('outside MYSOL') && orgHtml.includes('never collects, holds or sends money'), 'the records-only notice is shown');
ok(orgHtml.includes('Report a payment made outside MYSOL'), 'F1 form heading is shown');
ok(!orgHtml.includes('<img src=x') && orgHtml.includes('&lt;img src=x'), 'member names are escaped');
ok(!orgHtml.includes('<b>circle</b>'), 'circle name is escaped');
for (const chip of ['Self-reported', 'Confirmed', 'Disputed']) ok(orgHtml.includes(chip), 'state chip shown: ' + chip);
ok(orgHtml.includes('data-rec-coorg'), 'organizer sees the co-organizer control');
ok(!memHtml.includes('data-rec-coorg'), 'a member does not see the co-organizer control');
ok(/data-rec-action="confirm"/.test(orgHtml), 'organizer sees Confirm');
ok(!/data-rec-action="confirm"/.test(memHtml), 'a member never sees Confirm');
ok(/data-rec-action="correct"/.test(orgHtml) && !/data-rec-action="correct"/.test(memHtml), 'only the organizer sees Correct');
ok(/data-rec-action="dispute"/.test(memHtml), 'a member can dispute');
ok(/<details[^>]*data-rec-history/.test(orgHtml), 'each entry has a history view');
const forbidden = /pay now|balance|send money|payout|wallet|deposit|withdraw|checkout|bank account/i;
ok(!forbidden.test(orgHtml.replace(/<[^>]+>/g, ' ')), 'no money-movement wording on the page (organizer)');
ok(!forbidden.test(memHtml.replace(/<[^>]+>/g, ' ')), 'no money-movement wording on the page (member)');
ok(!/>[^<]*[a-z]0000000-0000/.test(orgHtml), 'raw user ids are never shown as text');
const empty = call('recRenderBook', book('MEMBER', { entries: [] }));
ok(/No records yet/.test(empty), 'empty state text');

// ── Request keys (replay-safe retries) ───────────────────────────────────────
const k = run('recNewKey()');
ok(/^[A-Za-z0-9_-]{1,64}$/.test(k), 'request key matches the API shape: ' + k);
ok(run('recNewKey()') !== k, 'request keys differ per submission');

// ── A record nobody here may confirm: still needs independent confirmation ──
// Round 2 owner case: Cora (co-organizer) reports her own payment, Ana disputes
// it, Olive (organizer) corrects it. Cora is its subject and recorder, Olive made
// the correction, so neither may confirm it and a member never confirms. The page
// says it still needs independent confirmation; it invents no other confirmer.
const sub = (e, subject, root) => ({ ...e, subject_id: subject, root_id: root });
const coOwnHistory = [
  sub(ev('k1', 'REPORT', COR, 6000), COR, 'k1'),
  sub(ev('k22', 'DISPUTE', ANA, 6000, { target_id: 'k1' }), COR, 'k1'),
  sub(ev('k333', 'CORRECTION', OLIVE, 5500, { previous_id: 'k1', revision: 2 }), COR, 'k1'),
];
const coOwn = { root_id: 'k1', subject_id: COR, state: 'SELF_REPORTED', revision_id: 'k333', revision: 2,
  amount_cents: 5500, events: coOwnHistory };
const oliveOwn = { root_id: 'k5', subject_id: OLIVE, state: 'SELF_REPORTED', revision_id: 'k5', revision: 1,
  amount_cents: 2000, events: [sub(ev('k5', 'REPORT', OLIVE, 2000), OLIVE, 'k5')] };
const forAna = { root_id: 'k6', subject_id: ANA, state: 'SELF_REPORTED', revision_id: 'k6', revision: 1,
  amount_cents: 1000, events: [sub(ev('k6', 'REPORT', OLIVE, 1000), ANA, 'k6')] };
const hasNeeds = run('typeof recNeedsIndependent') === 'function';
ok(hasNeeds, 'records.js defines recNeedsIndependent(entry, book)');
const needs = (entry, extra = {}) => (hasNeeds ? call('recNeedsIndependent', entry, book('MEMBER', extra)) : undefined);
ok(needs(coOwn) === true, "co-organizer's own report corrected by the organizer: no confirmer left");
ok(needs(oliveOwn, { co_organizer_id: null }) === true, "organizer's own report, no co-organizer: no confirmer left");
ok(needs(forAna, { co_organizer_id: null }) === true, "organizer recorded a member's payment, no co-organizer: no confirmer left");
ok(needs(oliveOwn) === false, "organizer's own report with a co-organizer: the co-organizer can confirm");
ok(needs(forAna) === false, "organizer recorded a member's payment with a co-organizer: the co-organizer can confirm");
ok(needs(book('MEMBER').entries[1]) === false, "a member's own report: the organizer or co-organizer can confirm");
ok(needs({ ...coOwn, state: 'DISPUTED' }) === false, 'a disputed amount needs a correction first, not this note');
ok(needs({ ...coOwn, state: 'CONFIRMED' }) === false, 'a confirmed amount needs nothing');
for (const role of ['ORGANIZER', 'CO_ORGANIZER', 'MEMBER']) {
  const html = call('recRenderBook', book(role, { entries: [coOwn] }));
  const words = html.replace(/<[^>]+>/g, ' ');
  ok(/data-rec-needs-independent/.test(html) && /still needs independent confirmation/i.test(words),
    `${role}: the entry says it still needs independent confirmation`);
  ok((html.match(/<li data-kind=/g) || []).length === 3, `${role}: all three history lines are shown`);
  ok(/Cora reported \$60\.00/.test(words) && /disputed \$60\.00/.test(words) && /Olive corrected it to \$55\.00/.test(words),
    `${role}: original, dispute and correction each name actor and amount`);
  ok(/Self-reported/.test(words) && /\$55\.00/.test(words), `${role}: the entry stays self-reported at the corrected amount`);
  ok(!forbidden.test(words), `${role}: no money-movement wording`);
}
ok(!/data-rec-needs-independent/.test(orgHtml) && !/data-rec-needs-independent/.test(memHtml),
  'the note is not shown on records someone can still confirm');
ok(same(Object.keys(run('REC_STR.role')), ['ORGANIZER', 'CO_ORGANIZER', 'MEMBER', 'FORMER_MEMBER']),
  'no new role (no reviewer) is added to the page');

// ── Strings ──────────────────────────────────────────────────────────────────
const src = read('app/pages/records.js');
ok(/Kreyol|Kreyòl/.test(src) && /French/.test(src) && /review/i.test(src), 'records.js notes that Kreyol/French copy needs fluent review before publishing');

console.log(`\n${fail ? '✗' : '✓'} records page: ${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
