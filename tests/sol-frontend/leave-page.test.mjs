// Leaving a record-only circle, on the Records page (pure Node, zero dependencies).
//   node tests/sol-frontend/leave-page.test.mjs
//
// Loads the REAL pages/records.js, pages/schedule.js and pages/leave.js in a vm
// sandbox and lets them talk to the records fixture (harness.mjs), which mirrors the
// Sol API's leave rule: 204, final, and gone from the member's own list. Synthetic
// data only; nothing leaves the process. Not covered here: layout, focus and real
// clicks (that needs a browser).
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
const words = (html) => html.replace(/<[^>]+>/g, ' ').replace(/&#39;|&#x27;|&apos;/g, "'").replace(/\s+/g, ' ');
const day = (offset) => new Date(Date.now() + offset * 864e5).toISOString().slice(0, 10);

// ── Wiring: off by default, loaded in order ──────────────────────────────────
const appHtml = read('app.html'), apiSrc = read('app/core/api.js'), lvSrc = read('app/pages/leave.js');
ok(/record_leave:\s*false/.test(read('app/core/features.js')), 'record_leave exists and is OFF by default');
const order = [...appHtml.matchAll(/<script src="\/sol\/app\/([^"]+)"><\/script>/g)].map(m => m[1]);
ok(order.indexOf('pages/leave.js') === order.indexOf('pages/schedule.js') + 1, 'app.html loads pages/leave.js right after pages/schedule.js');
ok(!/record_leave|Leave circle/.test(appHtml), 'app.html shows nothing about leaving by itself');
ok(/Kreyol/.test(lvSrc) && /French/.test(lvSrc) && /review/i.test(lvSrc), 'leave.js notes that Kreyol/French copy needs fluent review');

// ── One browser tab ──────────────────────────────────────────────────────────
const store = () => { const m = new Map(); return { getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k), clear: () => m.clear() }; };
const helper = (name) => apiSrc.match(new RegExp('^function ' + name.replace('$', '\\$') + '\\(.*$', 'm'))[0];
const fixtureScripts = (html) => [...html.matchAll(/<script data-fixture="[a-z-]+">([\s\S]*?)<\/script>/g)].map(m => m[1]);

function tab(html, session, features) {
  const fields = {}, log = [], clicks = [];
  const body = { innerHTML: '', addEventListener: (_, fn) => clicks.push(fn), querySelectorAll: () => [], querySelector: () => null, insertAdjacentHTML(_, h) { this.innerHTML = h + this.innerHTML; } };
  const live = { textContent: '' };
  const document = {
    readyState: 'loading', addEventListener() {}, body: null,
    getElementById: (id) => (id === 'recordsBody' ? body : id === 'recordsLive' ? live : fields[id] || null),
    querySelector: () => null, querySelectorAll: () => [],
  };
  const box = {
    console, crypto: globalThis.crypto, setTimeout, clearTimeout, CSS: { escape: String }, URLSearchParams, DOMException, document,
    localStorage: store(), sessionStorage: session, location: { reload() {}, search: '' }, addEventListener() {},
  };
  box.window = box;
  vm.createContext(box);
  for (const src of fixtureScripts(html)) vm.runInContext(src, box);
  box.SOL_FEATURES = { record_only: true, record_schedules: true, record_leave: true, ...features };
  const locks = new Set();
  box.SolGuard = { acquire: (k) => !locks.has(k) && !!locks.add(k), release: (k) => locks.delete(k) };
  box._aborted = () => false;
  box.featureOn = (n) => !!box.SOL_FEATURES[n];
  box.api = async (path, opts = {}) => {
    log.push({ method: opts.method || 'GET', path, body: opts.body });
    const r = await box.fetch('https://api.invalid' + path, opts);
    if (r.status === 204) return null;   // as core/api.js
    const d = await r.json();
    if (!r.ok) throw Object.assign(new Error('refused'), { status: r.status, detail: d.detail });
    return d;
  };
  vm.runInContext([helper('esc'), helper('fmt$'), read('app/pages/records.js'), read('app/pages/schedule.js'), lvSrc].join('\n'), box);
  const run = (expr) => vm.runInContext(expr, box);
  const field = (id, value = '') => (fields[id] = { value, hidden: true, textContent: '', focused: 0, attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, focus() { this.focused++; } });
  // A real click goes to every listener on the page, as in the browser.
  const click = (attr, dataset) => Promise.all(clicks.map(fn => fn({ target: { closest: (sel) => (sel === `[data-${attr}-action]` ? { dataset } : null) } })));
  return { box, body, live, fields, log, run, field, click, load: () => run('loadRecords()'), html: () => body.innerHTML, text: () => words(body.innerHTML), writes: () => log.filter(r => r.method !== 'GET') };
}

generateHarness({ schedules: true, leave: true });
const html = readFileSync(SCHEDULE_HARNESS_PATH, 'utf8');
ok(/SOL_FEATURES\.record_leave = true/.test(html), 'the test page switches leaving on');
ok(!/SOL_FEATURES\.record_leave = true/.test(readFileSync(generateHarness({ schedules: true }), 'utf8')), 'and only when it is asked to');
const S = store();
const as = async (persona, features) => { S.setItem('sol_fixture_persona', persona); const t = tab(html, S, features); await t.load(); return t; };
const section = (t) => words((t.html().match(/<section class="form-box rec-leave"[\s\S]*?<\/section>/) || [''])[0]);
const post = async (persona, path, body) => { const t = await as(persona); return t.box.api(`/groups/${G}${path}`, { method: 'POST', body: JSON.stringify(body) }); };
let key = 0;
const report = (persona, amount_cents, extra = {}) => post(persona, '/records/reports', { amount_cents, request_key: 'k' + key++, ...extra });
const confirm = (persona, root) => post(persona, `/records/${root}/confirm`, { request_key: 'k' + key++ });
const agreed = async (order_) => {
  const plan = await post('organizer', '/schedule/proposals', { amount_cents: 5000, frequency: 'MONTHLY', start_date: day(3), order: order_, request_key: 'k' + key++ });
  let out;
  for (const p of ['member', 'co_organizer']) if (plan.proposal.waiting_for.includes(PERSONAS[p].id)) out = await post(p, `/schedule/proposals/${plan.proposal.id}/agree`, {});
  return out;
};
const leave = async (persona, features) => {
  const t = await as(persona, features);
  for (const id of ['lvPanel', 'lvOpen', 'lvQuestion', 'lvErr', 'lvDone']) t.field(id);
  await t.click('lv', { lvAction: 'open' });
  await t.click('lv', { lvAction: 'leave' });
  return t;
};

// ── Switched off here: the page is exactly the records page ──────────────────
{
  const off = await as('member', { record_leave: false });
  ok(!/rec-leave|data-lv|Leave circle|In this circle/.test(off.html()), 'switch off: nothing about leaving is on the page');
  await off.click('lv', { lvAction: 'leave' });
  ok(off.writes().length === 0, 'switch off: a stray click sends nothing');
  const on = await as('member');
  ok(on.html().startsWith(off.html().slice(0, -20)), 'switch on: the section comes after the unchanged page');
}

// ── What a member sees first ─────────────────────────────────────────────────
let t = await as('member');
ok(/Members In this circle: Olive, Ana \(you\), Cora\./.test(section(t)), 'the section names who is in the circle');
ok(/id="lvPanel"[^>]*hidden/.test(t.html()) && /data-lv-action="open" aria-expanded="false" aria-controls="lvPanel"/.test(t.html()), 'the question is closed until the member opens it');
ok(/You can't rejoin this circle later, and you can't open its records here any more\. Your past records stay in the circle, and the other members will see that you are no longer in it\./.test(section(t)), 'it says that leaving is final, what stays and what the others see');
ok(/MYSOL doesn't hold or move this circle's money\. Leaving doesn't cancel anything you've agreed to pay the other members\./.test(section(t)), 'it says that leaving cancels nothing');
ok(/No payment is recorded as made by you\. This circle has no agreed schedule, so the records don't say who received a payment\./.test(section(t)), 'without records or a schedule it says so');

for (const id of ['lvPanel', 'lvOpen', 'lvQuestion']) t.field(id);
await t.click('lv', { lvAction: 'open' });
ok(t.fields.lvPanel.hidden === false && t.fields.lvOpen.hidden === true && t.fields.lvQuestion.focused === 1 && t.fields.lvOpen.attrs['aria-expanded'] === 'true', 'the first tap only opens the question and moves the focus there');
await t.click('lv', { lvAction: 'stay' });
ok(t.fields.lvPanel.hidden === true && t.fields.lvOpen.hidden === false && t.fields.lvOpen.focused === 1, 'Stay closes it again');
ok(t.writes().length === 0, 'neither sends anything');

t = await as('organizer');
ok(!/data-lv-action/.test(t.html()) && /Only you can propose a schedule or correct a record, so you cannot leave it here\./.test(section(t)), 'the organizer gets a reason and no button');
ok(/data-lv-action="leave"/.test((await as('co_organizer')).html()), 'a co-organizer can leave like any member');

// ── The figures match the records ────────────────────────────────────────────
await report('member', 1234);   // before any schedule
let s = await agreed([ANA, CORA, OLIVE]);
const [anaTurn, coraTurn] = s.turns;
t = await as('member');
ok(/Your turn 1, due [A-Z][a-z]{2} \d+, \d{4}\. No payment is recorded for it\. 2 other members have a turn with no confirmed payment yet\./.test(section(t)), 'before the turn: nothing recorded for it, two others still waiting');
ok(/the schedule no longer fits the circle\. The organizer has to propose a new one, and the members agree again\./.test(section(t)), 'it says what leaving does to the schedule');
const fromCora = await report('co_organizer', 5000, { turn_id: anaTurn.id });
await report('organizer', 5000, { turn_id: anaTurn.id });
await confirm('member', fromCora.id);
const toCora = await report('member', 2000, { turn_id: coraTurn.id });
await report('member', 3000, { turn_id: coraTurn.id });
t = await as('member');
ok(/Payments recorded as made by you: \$62\.34 self-reported\./.test(section(t)), 'what the member paid, as recorded');
ok(/Your turn 1, due [^.]+\. Recorded for it: \$50\.00 confirmed, \$50\.00 self-reported\./.test(section(t)), 'what was recorded for their turn, by state');
await confirm('co_organizer', toCora.id);
await post('organizer', `/records/${(await report('member', 700, { turn_id: coraTurn.id })).id}/dispute`, { request_key: 'k' + key++ });
t = await as('member');
ok(/made by you: \$20\.00 confirmed, \$42\.34 self-reported, \$7\.00 disputed\./.test(section(t)), 'confirmed, self-reported and disputed amounts stay apart');
ok(/ 1 other member has a turn with no confirmed payment yet\./.test(section(t)), 'one other member still waits');
ok(!/net|owe|\$100\.00|\$69\.34/i.test(section(t)), 'no figure adds the states together or sets paid against received');
{
  const book = t.run('_recBook'), sum = book.entries.filter(e => e.subject_id === ANA).reduce((n, e) => n + e.amount_cents, 0);
  ok(sum === 2000 + 4234 + 700, 'the figures are the records of this member, all of them');
}

// ── Leaving ──────────────────────────────────────────────────────────────────
const before = (await as('organizer')).run('JSON.stringify(_recBook.entries)');
t = await leave('member');
const sent = t.writes();
ok(sent.length === 1 && sent[0].method === 'POST' && sent[0].path === `/groups/${G}/leave` && sent[0].body === undefined, 'one request, to the leave route, carrying nothing');
ok(/^ ?You left Synthetic records circle\. Your past records stay in it\./.test(t.text()) && /not in a record-only circle/.test(t.text()), 'the page confirms it and the circle is gone from the member\'s page');
ok(t.live.textContent === 'You left Synthetic records circle. Your past records stay in it.' && t.fields.lvDone.focused === 1, 'and it is announced');
t = await as('organizer');
ok(t.run('JSON.stringify(_recBook.entries)') === before, 'the records did not change');
ok(/In this circle: Olive \(you\), Cora\. Left this circle: Ana\./.test(section(t)), 'the others see who left');
ok(/Ana left after a payment for their turn \(turn 1\) was confirmed\./.test(t.text()) && /no longer fits/.test(t.text()), 'the schedule section shows it too');
t = await leave('co_organizer');
ok(/In this circle: Olive \(you\)\. Left this circle: Ana, Cora\./.test(section(await as('organizer'))), 'the co-organizer left too');

// ── When it does not work ────────────────────────────────────────────────────
S.clear();
t = await as('member');
const real = t.box.api;
const failing = async (err, { outAlready = false } = {}) => {
  const x = tab(html, S, {});
  S.setItem('sol_fixture_persona', 'member');
  await x.load();
  for (const id of ['lvErr', 'lvDone']) x.field(id);
  const good = x.box.api;
  x.box.api = async (path, o = {}) => {
    if (!/\/leave$/.test(path)) return good(path, o);
    if (outAlready) await good(path, o);
    throw Object.assign(new Error('x'), err);
  };
  await x.click('lv', { lvAction: 'leave' });
  return x;
};
ok(typeof real === 'function', 'a fresh circle');
let x = await failing({ status: 409, detail: 'Your turn was already confirmed, so you can leave once the turns are finished.' });
ok(x.fields.lvErr.hidden === false && /leave once the turns are finished/.test(x.fields.lvErr.textContent) && /Leave this circle\?/.test(x.text()), 'the server\'s plain refusal is shown and the page stays');
x = await failing({ status: 409, detail: 'Cannot leave a group that is not in FORMING status' });
ok(x.fields.lvErr.textContent === 'This circle is closed.', 'a closed circle is said in plain words');
x = await failing({ status: 404, detail: `User ${ANA} is not a member of ${G}` });
ok(x.fields.lvErr.textContent === 'You did not leave. Please try again.', 'internal ids are never shown');
x = await failing({ transient: true });
ok(/may or may not have left/.test(x.fields.lvErr.textContent), 'no answer: the page does not claim either way');
x = await failing({ transient: true }, { outAlready: true });
ok(/You left Synthetic records circle/.test(x.text()), 'the answer was lost but the member is out: the page says so');
S.clear();
x = await as('member'); x.field('lvErr'); x.field('lvDone');
await Promise.all([x.click('lv', { lvAction: 'leave' }), x.click('lv', { lvAction: 'leave' })]);
ok(x.writes().length === 1, 'a double tap sends one request');

// ── Schedules switched off, or not loading ───────────────────────────────────
S.clear();
x = await as('member', { record_schedules: false });
ok(/No payment is recorded as made by you\./.test(section(x)) && !/schedule|turn/i.test(section(x)), 'without schedules the section says nothing about turns');
x = tab(html, S, {}); x.box.__fxSchedule = null; await x.load();
ok(/Turns and due dates could not be loaded, so they are missing here\. Reload before you decide\./.test(section(x)), 'a schedule that does not load is said, not hidden');

// ── Wording and escaping ─────────────────────────────────────────────────────
const forbidden = /pay now|balance|send money|payout|wallet|deposit|withdraw|checkout|bank account|penalt|score|late fee|remind|debt|owe/i;
ok(!forbidden.test(JSON.stringify(x.run('LV_STR'))), 'no money-movement, balance, penalty or score wording');
const evil = '<img src=x onerror=1>';
x.box.__book = { ...JSON.parse(JSON.stringify(x.run('_recBook'))), people: [{ user_id: ANA, display_name: evil, role: 'MEMBER' }, { user_id: CORA, display_name: evil, role: 'FORMER_MEMBER' }] };
ok(!x.run('lvSectionHtml(__book, null)').includes('<img'), 'names are escaped');

if (existsSync(SCHEDULE_HARNESS_PATH)) unlinkSync(SCHEDULE_HARNESS_PATH);
console.log(`\n${fail ? '✗' : '✓'} leave page: ${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
