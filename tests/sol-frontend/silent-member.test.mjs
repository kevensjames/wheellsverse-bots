// Going on without a member who stopped answering, on the Records page (pure Node,
// zero dependencies).
//   node tests/sol-frontend/silent-member.test.mjs
//
// Loads the REAL pages/records.js and pages/schedule.js in a vm sandbox against the
// schedules fixture with the silent member rule on (harness.mjs --silent), which
// mirrors the Sol API: 7 days, a notice, 3 more days, all the others agree (three at
// least), one answer stops it. Synthetic data only; nothing leaves the process. Time
// passes by moving the stored dates back. Not covered here: layout and real clicks.
import { readFileSync, unlinkSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';
import { generateHarness, SCHEDULE_HARNESS_PATH, PERSONAS, FOURTH_PERSONA, RECORD_CIRCLE_ID as G } from './harness.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const read = (p) => readFileSync(join(HERE, '..', '..', 'frontend', 'sol', p), 'utf8');
let pass = 0, fail = 0;
const ok = (cond, msg) => { if (cond) pass++; else { fail++; console.log('  ✗ FAIL:', msg); } };
const ID = { organizer: PERSONAS.organizer.id, member: PERSONAS.member.id, co_organizer: PERSONAS.co_organizer.id, fourth: FOURTH_PERSONA.id };
const words = (html) => html.replace(/<[^>]+>/g, ' ').replace(/&#39;|&#x27;|&apos;/g, "'").replace(/\s+/g, ' ');
const apiSrc = read('app/core/api.js');
const store = () => { const m = new Map(); return { getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k), clear: () => m.clear() }; };
const helper = (name) => apiSrc.match(new RegExp('^function ' + name.replace('$', '\\$') + '\\(.*$', 'm'))[0];
const fixtureScripts = (html) => [...html.matchAll(/<script data-fixture="[a-z-]+">([\s\S]*?)<\/script>/g)].map(m => m[1]);

function tab(html, session) {
  const err = { hidden: true, textContent: '' }, log = [];
  const body = { innerHTML: '', addEventListener() {}, querySelectorAll: () => [], querySelector: () => null }, live = { textContent: '' };
  const document = {
    readyState: 'loading', addEventListener() {}, body: null, querySelectorAll: () => [],
    getElementById: (id) => (id === 'recordsBody' ? body : id === 'recordsLive' ? live : null),
    querySelector: (sel) => (sel === '#schAgreeErr' ? err : null),
  };
  const box = {
    console, crypto: globalThis.crypto, setTimeout, clearTimeout, CSS: { escape: String }, URLSearchParams, DOMException, document,
    localStorage: store(), sessionStorage: session, location: { reload() {}, search: '' }, addEventListener() {},
  };
  box.window = box;
  vm.createContext(box);
  for (const src of fixtureScripts(html)) vm.runInContext(src, box);
  Object.assign(box, { SOL_FEATURES: { record_only: true, record_schedules: true }, SolGuard: { acquire: () => true, release() {} }, _aborted: () => false });
  box.featureOn = (n) => !!box.SOL_FEATURES[n];
  box.api = async (path, opts = {}) => {
    log.push({ method: opts.method || 'GET', path, body: opts.body });
    const r = await box.fetch('https://api.invalid' + path, opts), d = await r.json();
    if (!r.ok) throw Object.assign(new Error('refused'), { status: r.status, detail: d.detail });
    return d;
  };
  vm.runInContext([helper('esc'), helper('fmt$'), read('app/pages/records.js'), read('app/pages/schedule.js')].join('\n'), box);
  const run = (expr) => vm.runInContext(expr, box);
  const click = (dataset) => { box.__ev = { target: { closest: (sel) => (sel === '[data-sch-action]' ? { dataset } : null) } }; return run('schOnClick(__ev)'); };
  // Press the button with this action as it stands on the page, or fail the test.
  const press = async (action) => {
    const m = body.innerHTML.match(new RegExp(`data-sch-action="${action}" data-schedule="([^"]+)"(?: data-user="([^"]+)")?`));
    ok(!!m, `there is a button to ${action}`);
    if (m) await click({ schAction: action, schedule: m[1], user: m[2] });
  };
  return { box, err, live, log, run, click, press, load: () => run('loadRecords()'), html: () => body.innerHTML, text: () => words(body.innerHTML), sent: () => log.filter(r => r.method !== 'GET').slice(-1)[0] };
}

generateHarness({ silent: true });
const html = readFileSync(SCHEDULE_HARNESS_PATH, 'utf8');
const S = store();
const as = async (persona) => { S.setItem('sol_fixture_persona', persona); const t = tab(html, S); await t.load(); return t; };
const press = async (persona, action) => { const t = await as(persona); await t.press(action); return t; };
const state = (fn) => { const s = JSON.parse(S.getItem('sol_fixture_records')); fn(s); S.setItem('sol_fixture_records', JSON.stringify(s)); };
const daysPass = (n) => state(s => {
  const back = (iso) => iso && new Date(Date.parse(iso) - n * 864e5).toISOString();
  for (const v of s.versions) { v.proposed_at = back(v.proposed_at); for (const x of v.notices || []) { x.opened_at = back(x.opened_at); x.answered_at = back(x.answered_at); } }
});
let key = 0;
const propose = async (extra = {}) => {
  const t = await as('organizer'), start = new Date(Date.now() + 3 * 864e5).toISOString().slice(0, 10);
  const body = { amount_cents: 5000, frequency: 'MONTHLY', start_date: start, order: Object.values(ID), ...extra };
  return (await t.box.api(`/groups/${G}/schedule/proposals`, { method: 'POST', body: JSON.stringify({ ...body, request_key: 'k' + key++ }) })).proposal.id;
};
const waitingForBen = async () => { const id = await propose(); for (const p of ['member', 'co_organizer']) await press(p, 'agree'); return id; };
const silentBtn = /data-sch-action="(without|here)"/;

// ── Not offered by the server (its switch is off): as before ─────────────────
{
  generateHarness({ schedules: true });
  const plain = tab(readFileSync(SCHEDULE_HARNESS_PATH, 'utf8'), store());
  const start = new Date(Date.now() + 3 * 864e5).toISOString().slice(0, 10);
  await plain.box.api(`/groups/${G}/schedule/proposals`, { method: 'POST', body: JSON.stringify({ amount_cents: 5000, frequency: 'MONTHLY', start_date: start, order: Object.values(ID).slice(0, 3), request_key: 'p' }) });
  await plain.load();
  ok(/It counts only when every member agreed\./.test(plain.text()) && !silentBtn.test(plain.html()) && !/responding/.test(plain.text()), 'rule off: everyone has to agree and nothing about a silent member shows');
}

// ── Waiting ──────────────────────────────────────────────────────────────────
const id = await propose();
let t = await as('member');
ok(/If one last member does not answer for 7 days.*After 3 more days.*three at least\./.test(t.text()), 'the rule is said before anyone agrees');
await press('member', 'agree');
ok(!/is the only one who has not agreed/.test((await as('member')).text()), 'two members missing: nobody is singled out');
await press('co_organizer', 'agree');
t = await as('member');
ok(/Ben is the only one who has not agreed yet\. If they do not answer, you can mark them as not responding from [A-Z]/.test(t.text()) && !silentBtn.test(t.html()), 'before 7 days: a date, no button');
t = await as('fourth');
ok(/Everyone else agreed\. If you do not answer, the others can mark you as not responding from/.test(t.text()) && !silentBtn.test(t.html()) && /data-sch-action="agree"/.test(t.html()), 'the last member sees it too, and can agree');

// ── Marked ───────────────────────────────────────────────────────────────────
daysPass(7);
t = await as('member');
ok(/MYSOL does not send them a message, so try to reach them yourself first\./.test(t.text()) && /Everyone sees this, Ben too\./.test(t.text()) && /They stay in the circle and in the records/.test(t.text()), 'after 7 days: what marking does, before the button');
t.run('_recSchedule.choices.sends_messages = true');
ok(/MYSOL sends messages, but people can miss them, so try to reach them yourself first\./.test(words(t.run('schSectionHtml(_recSchedule)'))) && !/does not send/.test(t.run('schSectionHtml(_recSchedule)')), 'once the server sends messages, the page says so');
ok(!silentBtn.test((await as('fourth')).html()), 'nobody gets a button about themselves');
t = await press('member', 'without');
ok(t.sent().path === `/groups/${G}/schedule/proposals/${id}/without/${ID.fourth}` && t.sent().body === undefined && t.live.textContent === 'Saved.', 'the request names the version and the member, and carries nothing else');
ok(/Ana \(you\) marked Ben as not responding on/.test(t.text()) && /Agreed to go on without Ben: Ana \(you\)\. /.test(t.text()) && /Not yet: Olive, Cora\./.test(t.text()) && !silentBtn.test(t.html()), 'who marked them, who agreed, who has not, and no second button');
t = await as('fourth');
ok(/Ana marked you as not responding on .* this can count without you from .* You would stay in the circle, with your turn and the payments in this plan\./.test(t.text()), 'the marked member reads what it means for them');

// ── One answer stops it ──────────────────────────────────────────────────────
t = await press('fourth', 'here');
ok(t.sent().path === `/groups/${G}/schedule/proposals/${id}/here` && t.live.textContent === 'The circle sees that you are here.', 'I\'m here goes to its own route');
ok(!/marked you/.test(t.text()) && /data-sch-action="agree"/.test(t.html()), 'the notice is gone; answering agreed to nothing');
t = await as('member');
ok(/you can mark them as not responding from/.test(t.text()) && !silentBtn.test(t.html()), 'the 7 days started again');

// ── The whole wait, then it goes on ──────────────────────────────────────────
daysPass(7);
await press('co_organizer', 'without');
daysPass(3);
t = await press('member', 'without');
ok(/Not yet: Olive\./.test(t.text()) && !silentBtn.test(t.html()), 'time is over but Olive has not agreed: no button to go on');
t = await press('organizer', 'without');
ok(!/data-sch-proposal/.test(t.html()) && /It took effect without an answer from Ben\./.test(t.text()), 'the last of the others puts it in effect, and the page says without whom');
t = await as('fourth');
ok(/This schedule took effect without your answer\. If it does not fit you, tell the organizer/.test(t.text()) && /Ben \(you\) receives/.test(t.text()), 'Ben sees it, and still has a turn');

// All agreed before the 3 days are over: one of them goes on afterwards. A stop works the same.
await propose({ kind: 'STOP', amount_cents: undefined, frequency: undefined, start_date: undefined, order: undefined });
for (const p of ['member', 'co_organizer']) await press(p, 'agree');
daysPass(7);
for (const p of ['member', 'co_organizer', 'organizer']) await press(p, 'without');
t = await as('member');
ok(!silentBtn.test(t.html()) && !/time to answer is over and all/.test(t.text()), 'all agreed, 3 days not over: nothing to press');
ok(!/with their turn|with your turn/.test(t.text() + (await as('fourth')).text()), 'a stop says nothing about turns to come');
daysPass(3);
t = await as('member');
ok(/The time to answer is over and all the others agreed\. Go on without Ben now/.test(t.text()), 'then one of them can go on');
await t.press('without');
ok(/no agreed schedule yet/.test(t.text()), 'the stop is in effect');

// ── Refusals and small circles ───────────────────────────────────────────────
S.clear();
await waitingForBen();
daysPass(7);
t = await as('member');
state(s => { s.versions[0].proposed_at = new Date().toISOString(); });   // this device's clock is ahead
await t.press('without');
ok(t.err.hidden === false && t.err.textContent === 'This member still has time to answer.', 'too early: the server\'s refusal in plain words');
daysPass(7);
t = await as('member');
await press('fourth', 'agree');
await t.press('without');
ok(/took effect|Next turn/.test(t.text()), 'the member agreed meanwhile: the page shows the schedule in effect');
S.clear();
state0();
function state0() { S.setItem('sol_fixture_records', JSON.stringify({ co: null, events: [], keys: {}, roleAudits: [], last: 0, gone: [ID.co_organizer] })); }
await propose({ order: [ID.organizer, ID.member, ID.fourth] });
await press('member', 'agree');
daysPass(30);
t = await as('member');
ok(/too small to go on without them: at least three others have to agree\./.test(t.text()) && !silentBtn.test(t.html()), 'three members: the page says why nobody can be passed over');
ok(/It counts only when you agree too\./.test((await as('fourth')).text()), 'and the last member is not told otherwise');

// ── Wording and escaping ─────────────────────────────────────────────────────
const forbidden = /pay now|balance|send money|payout|wallet|deposit|withdraw|checkout|bank account|penalt|score|late fee|remind|ignored|refus/i;
ok(!forbidden.test(JSON.stringify(t.run('SCH_STR'))), 'no money-movement, penalty, reminder or blaming wording');
for (const code of ['silent_rule_unavailable', 'not_about_yourself', 'not_the_last_one', 'too_few_to_go_on', 'too_early']) ok(typeof t.run('REC_STR.errors')[code] === 'string', 'refusal in plain words: ' + code);
const evil = JSON.parse(JSON.stringify(t.run('_recSchedule')));
evil.people.forEach(p => { p.display_name = '<img src=x onerror=1>'; });
evil.proposal.silent = { user_id: ID.fourth, enough_others: true, can_mark_from: '2020-01-01T00:00:00Z', notice: { opened_by: ID.organizer, opened_at: '2020-01-01T00:00:00Z', agreed: [ID.organizer], waiting_for: [ID.member], can_go_on_from: '2020-01-04T00:00:00Z' } };
t.box.__s = evil;
ok(/responding/.test(t.run('schSectionHtml(__s)')) && !t.run('schSectionHtml(__s)').includes('<img'), 'names are escaped');

if (existsSync(SCHEDULE_HARNESS_PATH)) unlinkSync(SCHEDULE_HARNESS_PATH);
console.log(`\n${fail ? '✗' : '✓'} silent member: ${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
