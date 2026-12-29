// Turns and due dates on the Records page (pure Node, zero dependencies).
//   node tests/sol-frontend/schedule-page.test.mjs
//
// Loads the REAL pages/records.js and pages/schedule.js in a vm sandbox and lets
// them talk to the schedules fixture (harness.mjs), which mirrors the Sol API's
// schedule rules. A tiny stand-in for the document holds only the fields the page
// reads, so requests are the ones the page really sends. Synthetic data only;
// nothing leaves the process. Not covered here: layout, focus and real clicks
// (schedule-journey.mjs, a browser).
import { readFileSync, unlinkSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';
import { generateHarness, SCHEDULE_HARNESS_PATH, PERSONAS, RECORD_CIRCLE_ID as G } from './harness.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const read = (p) => readFileSync(join(HERE, '..', '..', 'frontend', 'sol', p), 'utf8');
let pass = 0, fail = 0;
const ok = (cond, msg) => { if (cond) pass++; else { fail++; console.log('  ✗ FAIL:', msg); } };
const OLIVE = PERSONAS.organizer.id, ANA = PERSONAS.member.id, CORA = PERSONAS.co_organizer.id;
const words = (html) => html.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ');
const day = (offset) => new Date(Date.now() + offset * 864e5).toISOString().slice(0, 10);

// ── Wiring: off by default, loaded in order ──────────────────────────────────
const appHtml = read('app.html'), apiSrc = read('app/core/api.js'), schSrc = read('app/pages/schedule.js');
ok(/record_schedules:\s*false/.test(read('app/core/features.js')), 'record_schedules exists and is OFF by default');
const order = [...appHtml.matchAll(/<script src="\/sol\/app\/([^"]+)"><\/script>/g)].map(m => m[1]);
ok(order.indexOf('pages/schedule.js') === order.indexOf('pages/records.js') + 1, 'app.html loads pages/schedule.js right after pages/records.js');
ok(!/record_schedules/.test(appHtml), 'app.html shows nothing about schedules by itself');
ok(/Kreyol/.test(schSrc) && /French/.test(schSrc) && /review/i.test(schSrc), 'schedule.js notes that Kreyol/French copy needs fluent review');

// ── One browser tab: the fixture, the real page scripts, a tiny document ─────
const store = () => { const m = new Map(); return { getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k), clear: () => m.clear() }; };
const helper = (name) => apiSrc.match(new RegExp('^function ' + name.replace('$', '\\$') + '\\(.*$', 'm'))[0];
const fixtureScripts = (html) => [...html.matchAll(/<script data-fixture="[a-z-]+">([\s\S]*?)<\/script>/g)].map(m => m[1]);

function tab(html, session, { schedules = true } = {}) {
  const fields = {}, log = [];
  const body = { innerHTML: '', addEventListener() {}, querySelectorAll: () => [], querySelector: () => null };
  const live = { textContent: '' };
  const document = {
    readyState: 'loading', addEventListener() {}, body: null,
    getElementById: (id) => (id === 'recordsBody' ? body : id === 'recordsLive' ? live : fields[id] || null),
    querySelector: (sel) => (sel[0] === '#' ? fields[sel.slice(1)] || null : null),
    querySelectorAll: (sel) => (sel === '#schOrder > li' ? (fields.rows || []) : []),
  };
  const box = {
    console, crypto: globalThis.crypto, setTimeout, clearTimeout, CSS: { escape: String }, URLSearchParams, DOMException, document,
    localStorage: store(), sessionStorage: session, location: { reload() {}, search: '' }, addEventListener() {},
  };
  box.window = box;
  vm.createContext(box);
  for (const src of fixtureScripts(html)) vm.runInContext(src, box);
  box.SOL_FEATURES = { record_only: true, record_schedules: schedules };
  box.SolGuard = { acquire: () => true, release() {} };
  box._aborted = () => false;
  box.featureOn = (n) => !!box.SOL_FEATURES[n];
  box.api = async (path, opts = {}) => {
    log.push({ method: opts.method || 'GET', path, body: opts.body === undefined ? undefined : JSON.parse(opts.body) });
    const r = await box.fetch('https://api.invalid' + path, opts), d = await r.json();
    if (!r.ok) throw Object.assign(new Error('refused'), { status: r.status, detail: d.detail });
    return d;
  };
  vm.runInContext([helper('esc'), helper('fmt$'), read('app/pages/records.js'), schSrc].join('\n'), box);
  const run = (expr) => vm.runInContext(expr, box);
  const field = (id, value = '') => (fields[id] = { value, hidden: true, textContent: '', focus() {} });
  const click = (data) => { box.__ev = { target: { closest: (sel) => (sel === '[data-sch-action]' && data.schAction ? { dataset: data } : sel === '[data-rec-action]' && data.recAction ? { dataset: data } : null) } }; return run(data.schAction ? 'schOnClick(__ev)' : 'recOnClick(__ev)'); };
  return { box, body, live, fields, log, run, field, click, load: () => run('loadRecords()'), html: () => body.innerHTML, text: () => words(body.innerHTML), sent: () => log.filter(r => r.method !== 'GET').slice(-1)[0] };
}

generateHarness({ schedules: true });
const html = readFileSync(SCHEDULE_HARNESS_PATH, 'utf8');
const S = store();
const as = async (persona, opts) => { S.setItem('sol_fixture_persona', persona); const t = tab(html, S, opts); await t.load(); return t; };
const proposeWith = async (t, { amount = '50', frequency = 'MONTHLY', start = day(3), who = [ANA, OLIVE, CORA], skip = [] } = {}) => {
  t.field('schAmount', amount); t.field('schFrequency', frequency); t.field('schStart', start); t.field('schFormErr');
  t.fields.rows = who.map(id => ({ dataset: { user: id }, querySelector: () => ({ checked: !skip.includes(id) }) }));
  await t.run('schSubmitProposal(null)');
};
const agreeAs = async (persona) => {
  const t = await as(persona), id = (t.html().match(/data-sch-action="agree" data-schedule="([^"]+)"/) || [])[1];
  t.field('schAgreeErr');
  await t.click({ schAction: 'agree', schedule: id });
  return t;
};
const pay = async (persona, turn, amount, extra = {}) => {
  const t = await as(persona);
  t.field('recAmount', amount); t.field('recTurn', turn); t.field('recReportErr');
  if (extra.for) t.field('recFor', extra.for);
  await t.run('recSubmitReport(null)');
  return t;
};
const schedule = async (persona) => { const t = await as(persona); return t.run('_recSchedule'); };

// ── Switched off here: the page is exactly the records page ──────────────────
{
  const off = await as('organizer', { schedules: false });
  ok(!off.log.some(r => /schedule/.test(r.path)), 'switch off: no schedule request is sent');
  ok(!/class="sch|data-sch|recTurn|schPayerChanged/.test(off.html()), 'switch off: nothing about turns is on the page');
  off.field('recAmount', '10'); off.field('recReportErr');
  await off.run('recSubmitReport(null)');
  ok(JSON.stringify(Object.keys(off.sent().body).sort()) === '["amount_cents","request_key"]', 'switch off: a report sends what it sent before');
  S.clear();
}

// ── No schedule yet ──────────────────────────────────────────────────────────
let t = await as('member');
ok(/no agreed schedule yet/.test(t.text()) && !/id="schForm"/.test(t.html()), 'a member sees there is no schedule, and no form to propose one');
ok(!/id="recTurn"/.test(t.html()), 'without an agreed schedule a report names no turn');
t = await as('organizer');
ok(/id="schForm"/.test(t.html()) && /Propose a schedule/.test(t.text()), 'the organizer can propose a schedule');
ok(!/data-sch-action="stop"/.test(t.html()), 'there is nothing to stop yet');

// The form refuses bad input before anything is sent.
for (const [bad, why] of [[{ amount: '0' }, 'amount'], [{ amount: '1.234' }, 'amount'], [{ start: '' }, 'date'], [{ start: day(400) }, 'date'], [{ skip: [ANA, OLIVE, CORA] }, 'turn']]) {
  await proposeWith(t, bad);
  ok(!t.sent() && !t.fields.schFormErr.hidden && new RegExp(why, 'i').test(t.fields.schFormErr.textContent), `form refuses ${JSON.stringify(bad)} and says why`);
}
await proposeWith(t, { skip: [CORA] });
ok(/Give every member a turn/.test(t.fields.schFormErr.textContent), 'the server\'s refusal to skip a member is shown in plain words');

// ── Propose, agree, in effect ────────────────────────────────────────────────
await proposeWith(t, { start: day(-3), frequency: 'WEEKLY' });
let sent = t.sent();
ok(sent.method === 'POST' && sent.path === `/groups/${G}/schedule/proposals`, 'the proposal goes to the schedule route');
ok(sent.body.amount_cents === 5000 && sent.body.frequency === 'WEEKLY' && sent.body.start_date === day(-3)
  && JSON.stringify(sent.body.order) === JSON.stringify([ANA, OLIVE, CORA]) && Object.keys(sent.body).length === 5, 'it carries whole cents, how often, the date, the order and a request key');
ok(/Proposed schedule, waiting for agreement/.test(t.text()) && /You agreed to this/.test(t.text()), 'the organizer sees the proposal and that proposing agreed to it');
ok(/Not yet: Ana, Cora\./.test(t.text()) && /only when every member agreed/.test(t.text()), 'it names who has not agreed yet and that everyone must');
ok(!/data-sch-action="agree"/.test(t.html()), 'someone who agreed gets no Agree button');
ok(/no agreed schedule yet/.test(t.text()) && !/id="recTurn"/.test(t.html()), 'a proposal alone changes nothing');

t = await agreeAs('member');
sent = t.sent();
ok(/\/schedule\/proposals\/[^/]+\/agree$/.test(sent.path) && sent.body === undefined, 'agreeing names exactly that version and sends nothing else');
ok(/Not yet: Cora\./.test(t.text()) && t.live.textContent === 'Your agreement is saved.', 'the page then waits only for Cora');
t = await agreeAs('co_organizer');
ok(!/data-sch-proposal/.test(t.html()) && /Next turn: Olive, due/.test(t.text()), 'the last agreement puts it in effect and shows the next turn');
ok(/Nobody new can join/.test(t.text()), 'it says that nobody new can join meanwhile');
ok(/leave at any time, also after their own turn/.test(t.text()), 'it says plainly that a member may leave after their turn');

const plan = await schedule('member');
const [turn1, turn2, turn3] = plan.turns;
ok(plan.turns.map(x => x.due_date).join() === [day(-3), day(4), day(11)].join(), 'fixture: weekly due dates');

// ── What each person sees ────────────────────────────────────────────────────
t = await as('member');
ok(/You pay Olive \$50\.00 by/.test(t.text()), 'a payer sees whom to pay, how much and by when');
ok(!/Past due/.test(t.text().split('Turn 1:')[0]), 'the receiver of a passed turn owes nothing in it');
t = await as('organizer');
ok(/Past due: \$50\.00 to Ana, due/.test(t.text()), 'a payer sees a turn whose date passed without a report');
ok(/It is your turn\. Each other member pays you \$50\.00 by/.test(t.text()), 'the receiver sees that it is their turn');
ok(/data-sch-action="stop"/.test(t.html()), 'the organizer can now propose to stop');
ok(t.html().split('data-sch-turn=').length === 4, 'all three turns are listed');
t = await as('member');
ok(new RegExp(`<select class="input" id="recTurn"><option value="">Choose a turn</option>`).test(t.html()), 'the report form asks which turn, with none chosen for the member');
ok(!t.html().includes(`<option value="${turn1.id}"`) && t.html().includes(`<option value="${turn2.id}"`), 'it offers no turn in which the member receives');

// ── Reports name their turn ──────────────────────────────────────────────────
t = await pay('member', '', '50');
ok(!t.sent() && /Choose the turn/.test(t.fields.recReportErr.textContent), 'a report without a turn is not sent');
t = await pay('member', turn2.id, '50');
ok(t.sent().body.turn_id === turn2.id && t.sent().body.amount_cents === 5000, 'a report sends its turn');
ok(/For turn 2 \(Olive\)/.test(t.text()), 'the saved record says which turn it was for');
ok((await schedule('member')).turns[1].payers.find(p => p.user_id === ANA).state === 'REPORTED', 'the turn shows it as reported');
t = await as('organizer');
t.run(`document.getElementById = (o => id => id === 'recTurn' ? __turn : id === 'recFor' ? { value: '${ANA}' } : o(id))(document.getElementById); var __turn = { innerHTML: '' }`);
t.run('schPayerChanged()');
const offered = t.run('__turn.innerHTML');
ok(!offered.includes(turn1.id) && offered.includes(turn2.id) && offered.includes(turn3.id), 'reporting for Ana offers the turns Ana pays for');

// Filling the form from a turn saves nothing by itself.
t = await as('member');
t.field('recAmount'); t.field('recTurn');
await t.click({ schAction: 'report', turn: turn3.id });
ok(t.fields.recTurn.value === turn3.id && t.fields.recAmount.value === '50.00' && !t.sent(), '"Report my payment" fills the form and sends nothing');

// ── The member whose turn it was confirms ────────────────────────────────────
await pay('co_organizer', turn1.id, '20');
t = await as('member');
const cora1 = t.run('_recSchedule').turns[0].payers.find(p => p.user_id === CORA);
ok(cora1.state === 'PAST_DUE', 'a part payment leaves the turn open, past due by the server\'s word');
ok(/recorded: \$20\.00 self-reported/.test(t.text()), 'the part payment is shown as recorded, not as a balance');
const root = cora1.payments[0].root_id;
ok(t.html().includes(`data-rec-action="confirm" data-root="${root}"`), 'Ana may confirm a payment made to her in her turn');
ok(!new RegExp(`data-rec-action="confirm" data-root="${plan.turns[1].id}`).test(t.html()) && t.html().split('data-rec-action="confirm"').length === 2, 'and only that one');
ok(/the member whose turn it was can confirm/.test(t.text()), 'the page says who can confirm');
await t.click({ recAction: 'confirm', root, rev: root });
ok(t.run('_recBook').entries.find(e => e.root_id === root).state === 'CONFIRMED', 'the server accepts the receiver\'s confirmation');
{
  const book = t.run('_recBook'), s = t.run('_recSchedule'), e = { root_id: root, subject_id: OLIVE, state: 'SELF_REPORTED', events: [{ kind: 'REPORT', actor_id: OLIVE }] };
  t.box.__a = [e, { ...book, co_organizer_id: null }, ANA];
  ok(t.run('recNeedsIndependent(__a[0], __a[1])') === true && t.run('recNeedsIndependent(...__a)') === false, 'a receiver who may confirm counts as an independent confirmer');
  t.box.__s = { ...s, choices: { ...s.choices, receiver_can_confirm: false } };
  ok(t.run(`schReceiverConfirms(__s, '${root}')`) === null, 'with that choice off, the receiver gets no Confirm');
}

// ── Leaving after a turn is shown plainly ────────────────────────────────────
const state = JSON.parse(S.getItem('sol_fixture_records')); state.gone = [ANA]; S.setItem('sol_fixture_records', JSON.stringify(state));
t = await as('organizer');
ok(/Ana left after a payment for their turn \(turn 1\) was confirmed\./.test(t.text()), 'the circle sees that Ana left after a confirmed turn');
ok(/members changed, so this schedule no longer fits/.test(t.text()), 'and that a new schedule is needed');
ok(/Ana \(left\)/.test(t.text()), 'her open payments stay visible under her name');
ok(!new RegExp(`<li data-user="${ANA}"`).test(t.html()), 'she is not offered a turn in a new schedule');

// ── Stop, and a proposal that changed under someone's hands ──────────────────
t.field('schFormErr');
await t.click({ schAction: 'stop' });
ok(t.sent().body.kind === 'STOP' && Object.keys(t.sent().body).length === 2, 'stopping is proposed with nothing else in it');
ok(/Proposal to stop the schedule/.test(t.text()), 'the circle sees the proposal to stop');
const stale = await as('co_organizer'), staleId = stale.html().match(/data-schedule="([^"]+)"/)[1];
await proposeWith(await as('organizer'), { who: [OLIVE, CORA], amount: '75' });
stale.field('schAgreeErr');
await stale.click({ schAction: 'agree', schedule: staleId });
ok(/newer schedule/.test(stale.fields.schAgreeErr.textContent) && /\$75\.00 from each member/.test(stale.text()), 'agreeing to a replaced proposal is refused, and the new one is shown');
t = await agreeAs('co_organizer');
ok(/Turns from earlier schedules/.test(t.text()), 'turns of the replaced schedule stay readable');

// ── Safe output, plain words ─────────────────────────────────────────────────
{
  const s = t.run('_recSchedule'), evil = '<img src=x onerror=alert(1)>"\'';
  const bad = { ...s, notice: evil, people: s.people.map(p => ({ ...p, display_name: evil })), viewer: { ...s.viewer, role: 'ORGANIZER' }, proposal: { ...s.current, waiting_for: [s.viewer.user_id], agreed: [] } };
  t.box.__s = bad;
  const out = t.run('schSectionHtml(__s) + schTurnFieldHtml(__s)');
  ok(!/<img/.test(out) && /&lt;img/.test(out), 'names and texts are escaped');
  ok(!/"\s*onerror|data-name="[^"]*<|aria-label="[^"]*</.test(out), 'they cannot break out of an attribute');
}
const forbidden = /pay now|balance|send money|payout|wallet|deposit|withdraw|checkout|bank account|penalt|score|late fee|remind/i;
for (const p of ['organizer', 'member', 'co_organizer']) {
  if (p === 'member') continue;   // Ana left above
  const page = await as(p);
  ok(!forbidden.test(page.text()), `${p}: no money-movement, balance, penalty or score wording`);
  ok(!/[0-9a-f]{8}-[0-9a-f]{4}-/.test(page.text()), `${p}: no internal ids are shown as text`);
}
const strings = JSON.stringify(t.run('SCH_STR'));
ok(!forbidden.test(strings), 'no such wording in any text of the section');
for (const code of ['turn_required', 'turn_not_available', 'receiver_does_not_pay', 'not_in_schedule', 'no_schedule', 'needs_members', 'order_has_non_member', 'member_without_turn', 'schedule_changed', 'members_changed', 'circle_closed']) {
  ok(typeof t.run('REC_STR.errors')[code] === 'string', 'refusal in plain words: ' + code);
}

// ── A due date is the same day everywhere ────────────────────────────────────
const tz = process.env.TZ;
for (const zone of ['Pacific/Kiritimati', 'America/Los_Angeles']) {
  process.env.TZ = zone;
  ok(t.run("schDay('2027-01-15')") === 'Jan 15, 2027', `due date is not shifted in ${zone}`);
}
if (tz === undefined) delete process.env.TZ; else process.env.TZ = tz;
ok(t.run("schDay('nonsense')") === '', 'an unreadable date shows nothing');

// ── The server has no schedules, or does not answer ──────────────────────────
{
  const other = tab(html, store());
  other.box.__fxSchedule = null;   // the route is unknown: 404
  await other.load();
  ok(/could not be loaded/.test(other.text()) && /Report a payment made outside MYSOL/.test(other.text()), 'when the schedule fails to load, the records stay and the page says so');
  const real = other.box.api;
  other.box.api = (path, o) => (/schedule$/.test(path) ? Promise.reject(Object.assign(new Error('x'), { detail: { error: 'schedule_unavailable' } })) : real(path, o));
  await other.load();
  ok(!/class="sch"/.test(other.html()), 'switched off on the server: the section is not there');
}
if (existsSync(SCHEDULE_HARNESS_PATH)) unlinkSync(SCHEDULE_HARNESS_PATH);

console.log(`\n${fail ? '✗' : '✓'} schedule page: ${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
