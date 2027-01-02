// Blocking, reporting and posting on the Community page, and the admin's Reports
// screen (pure Node, zero dependencies, no network, made-up data).
//   node tests/sol-frontend/community-safety.test.mjs
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';
import assert from 'node:assert/strict';

const SOL = join(dirname(fileURLToPath(import.meta.url)), '..', '..', 'frontend', 'sol');
const APP = join(SOL, 'app');
const HTML = readFileSync(join(SOL, 'app.html'), 'utf8');
const noop = () => {};
const id = (n) => `00000000-0000-4000-8000-${String(n).padStart(12, '0')}`;
const ME = id(1), ANN = id(2), BEN = id(3);
const MINE = id(11), ANNS = id(12), BENS = id(13), ANNS_COMMENT = id(21), MY_COMMENT = id(22);
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise((r) => setTimeout(r, 0)); };
const refusal = (status, error, message) => Object.assign(new Error(message), { status, detail: { error, message } });

// A made-up server that applies blocks the way the real one does.
let els, sent, server, box;
const makeEl = (key) => ({
  id: key, innerHTML: '', textContent: '', value: '', hidden: false, disabled: false, checked: false, style: {}, dataset: {}, attrs: {},
  classList: { add: noop, remove: noop, toggle: noop, contains: () => false },
  setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; }, focus() { box.focused = key; },
  querySelector: () => null, querySelectorAll: () => [], addEventListener: noop, scrollIntoView: noop,
});
const el = (key) => (els[key] ??= makeEl(key));

function load({ flag = true } = {}) {
  els = {}; sent = [];
  server = { safety: { enabled: true, posting_paused: false, support_email: 'help@example.test', answer_within_hours: 24 }, blocked: new Map(), fail: {}, already: false };
  box = {
    console, setTimeout, clearTimeout, Promise, AbortController, DOMException, URLSearchParams, URL, Intl, Date, crypto: globalThis.crypto,
    API: '', token: 'tok', location: { search: '', href: '', pathname: '/sol/app', origin: 'https://example.test' }, history: { replaceState: noop },
    localStorage: { getItem: () => null, setItem: noop, removeItem: noop }, sessionStorage: { getItem: () => null, setItem: noop, removeItem: noop },
    matchMedia: () => ({ matches: true, addEventListener: noop }), requestAnimationFrame: noop, addEventListener: noop,
    document: { hidden: false, getElementById: el, querySelector: (s) => (s.includes(':checked') ? { value: 'Spam or scam' } : null), querySelectorAll: () => [], addEventListener: noop, createElement: () => makeEl('new'), activeElement: null, documentElement: makeEl('root'), body: makeEl('body') },
  };
  box.window = box; box.globalThis = box;
  vm.createContext(box);
  for (const f of ['core/features.js', 'core/state.js', 'core/router.js', 'core/api.js', 'core/guard.js', 'pages/notifications.js', 'pages/community.js', 'pages/community-safety.js']) {
    vm.runInContext(readFileSync(join(APP, f), 'utf8'), box, { filename: f });
  }
  box.__api = async (path, opts = {}) => {
    const method = opts.method || 'GET';
    sent.push(`${method} ${path}`);
    if (opts.body) sent.bodies = [...(sent.bodies || []), JSON.parse(opts.body)];
    const failing = server.fail[`${method} ${path}`];
    if (failing) throw failing;
    const see = (who) => !server.blocked.has(who);
    if (path === '/auth/me') return { id: ME };
    if (path === '/community/safety') { if (!server.safety) throw refusal(404, '', 'Not Found'); return server.safety; }
    if (path.startsWith('/feed?')) {
      return [[BENS, BEN, 'Ben here'], [ANNS, ANN, 'Ann here'], [MINE, ME, 'My own']].filter(([, who]) => see(who))
        .map(([ref, who, body]) => ({ id: ref, author_id: who, group_id: null, body, created_at: '2027-01-01T00:00:00Z' }));
    }
    if (path.endsWith('/comments') && method === 'GET') {
      return [[ANNS_COMMENT, ANN, 'Ann replies'], [MY_COMMENT, ME, 'I reply']].filter(([, who]) => see(who))
        .map(([ref, who, body]) => ({ id: ref, post_id: MINE, user_id: who, body, created_at: '2027-01-01T00:00:00Z' }));
    }
    if (path === '/community/blocks') return [...server.blocked].map(([user_id, r]) => ({ user_id, ...r }));
    if (path.startsWith('/community/blocks/')) {
      const who = path.split('/').pop();
      if (method === 'PUT') server.blocked.set(who, { blocked_at: '2027-01-01T00:00:00Z', first_name: 'Ann', circles: ['Made-up circle'] });
      else server.blocked.delete(who);
      return {};
    }
    if (path === '/community/report') return server.already ? { already_reported: true } : {};
    return {};
  };
  vm.runInContext(`api = __api; me = { id: '${ME}' }; SOL_FEATURES.community_safety = ${flag};
    window.SolDialog = { open: (d, o) => { globalThis.opened = d; globalThis.openOpts = o; }, close: () => { globalThis.opened = null; if (globalThis.openOpts && openOpts.onClose) openOpts.onClose(); } };`, box);
}
const V = (code) => vm.runInContext(code, box);
const open = async () => { await V('loadCommunity()'); await settle(); return els.feedList.innerHTML; };
const blocking = async (ref) => { V(`openBlockDialog('${ref}', null)`); assert.equal(box.opened, 'commBlockDialog'); };
const count = (s, part) => s.split(part).length - 1;

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

test('off by default: nothing new is asked for or shown', async () => {
  assert.match(readFileSync(join(APP, 'core/features.js'), 'utf8'), /community_safety: false/);
  load({ flag: false });
  const page = await open();
  assert.deepEqual(sent, ['GET /feed?limit=30&offset=0']);
  assert(page.includes('Ann here') && !page.includes('Block this member'));
  V(`openReportDialog('POST', '${ANNS}', null)`); await V('submitReport()');
  assert.equal(els.commLive.textContent, 'Thanks — your report was submitted for review.');
  for (const part of ['id="commBlocked" hidden', 'id="commNotice" hidden', 'id="commPaused" hidden', 'id="commSupportLine" hidden']) assert(HTML.includes(part), part);
});
test('the page waits for the server: switched off there, or an older server, and nothing shows', async () => {
  for (const s of [{ ...server.safety, enabled: false }, null, {}]) {
    load(); server.safety = s;
    const page = await open();
    assert(page.includes('Ann here') && !page.includes('Block this member'));
    assert.equal(els.commBlocked.hidden, true);
    assert(!sent.includes('GET /community/blocks'));
  }
});
test('Block sits on what others wrote, never on your own', async () => {
  const page = await open();
  assert.equal(count(page, 'Block this member'), 2);
  assert(!page.includes(`openBlockDialog('${MINE}'`));
  await V(`commToggleComments('${MINE}', null)`);
  const comments = els['comm-c-' + MINE].innerHTML;
  assert.equal(count(comments, 'Block this member'), 1);
  assert(comments.includes(`openBlockDialog('${ANNS_COMMENT}'`));
});
test('member ids never reach the page', async () => {
  server.blocked.set(BEN, { blocked_at: '2027-01-01T00:00:00Z', first_name: 'Ben', circles: [] });
  await open(); await V(`commToggleComments('${MINE}', null)`);
  const all = Object.values(els).map((e) => e.innerHTML + e.textContent).join('\n');
  assert(all.includes('Ben')); for (const who of [ANN, BEN, ME]) assert(!all.includes(who));
});
test('blocking removes their posts at once, and tells MySol what they wrote', async () => {
  await open(); await blocking(ANNS);
  assert.equal(els.commBlockReport.checked, true);
  await V('submitBlock()'); await settle();
  assert(sent.includes(`PUT /community/blocks/${ANN}`));
  assert.deepEqual(sent.bodies, [{ target_type: 'POST', target_id: ANNS, reason: 'Sent when blocking this member' }]);
  assert(!els.feedList.innerHTML.includes('Ann here')); assert(els.feedList.innerHTML.includes('Ben here'));
  assert(els.commBlockedList.innerHTML.includes('<strong>Ann</strong> in Made-up circle'));
  assert.match(els.commNotice.textContent, /^Member blocked\..*within 24 hours\.$/);
  assert.equal(box.opened, null);
});
test('blocking from a comment reports the comment; without the tick nothing is reported', async () => {
  await open(); await V(`commToggleComments('${MINE}', null)`);
  await blocking(ANNS_COMMENT); await V('submitBlock()');
  assert.deepEqual(sent.bodies, [{ target_type: 'COMMENT', target_id: ANNS_COMMENT, reason: 'Sent when blocking this member' }]);
  load(); await open(); await blocking(ANNS); els.commBlockReport.checked = false; await V('submitBlock()');
  assert(server.blocked.has(ANN)); assert.equal(sent.bodies, undefined);
});
test('a block that fails says so and stays open; a report that fails never hides the block', async () => {
  await open(); await blocking(ANNS);
  server.fail[`PUT /community/blocks/${ANN}`] = new Error('boom at db.internal');
  await V('submitBlock()');
  assert.equal(els.commBlockErr.textContent, 'Something went wrong. Please try again.');
  assert.equal(els.commBlockSubmit.disabled, false); assert.equal(box.opened, 'commBlockDialog');
  server.fail = { 'POST /community/report': refusal(429, 'too_many_reports', 'You have many open reports.') };
  await V('submitBlock()');
  assert.match(els.commNotice.textContent, /^Member blocked\..*didn't go through: You have many open reports\.$/);
});
test('two quick taps block once', async () => {
  await open(); await blocking(ANNS);
  await Promise.all([V('submitBlock()'), V('submitBlock()')]);
  assert.equal(sent.filter((s) => s.startsWith('PUT')).length, 1);
});
test('unblocking brings their posts back', async () => {
  server.blocked.set(ANN, { blocked_at: '2027-01-01T00:00:00Z', first_name: null, circles: [] });
  assert(!(await open()).includes('Ann here'));
  assert(els.commBlockedList.innerHTML.includes('<strong>SOL member</strong>'));
  await V('commUnblock(0, null)'); await settle();
  assert(sent.includes(`DELETE /community/blocks/${ANN}`));
  assert(els.feedList.innerHTML.includes('Ann here')); assert(els.commBlockedList.innerHTML.includes("haven't blocked anyone"));
});
test('a report says when it will be looked at, and a repeat says it is already there', async () => {
  await open(); V(`openReportDialog('POST', '${ANNS}', null)`); await V('submitReport()');
  assert.equal(els.commNotice.textContent, "Thanks for your report. We'll look at it within 24 hours.");
  server.already = true; V(`openReportDialog('POST', '${ANNS}', null)`); await V('submitReport()');
  assert.match(els.commNotice.textContent, /^You already reported this\./);
});
test('a refused post keeps the draft and says why, in the server\'s words', async () => {
  await open();
  for (const code of ['text_not_allowed', 'link_not_allowed', 'posting_paused']) {
    server.fail['POST /feed'] = refusal(422, code, `Words for ${code}`);
    els.feedBody ??= el('feedBody'); els.feedBody.value = 'My draft';
    await V('postFeed()');
    assert.equal(els.feedErr.textContent, `Words for ${code}`); assert.equal(els.feedBody.value, 'My draft');
  }
  server.fail['POST /feed'] = refusal(500, 'db_error', 'relation "x" does not exist');
  await V('postFeed()');
  assert.equal(els.feedErr.textContent, 'Something went wrong. Please try again.');
  await V(`commToggleComments('${MINE}', null)`);
  el('comm-cbox-' + MINE).value = 'My comment';
  server.fail[`POST /feed/${MINE}/comments`] = refusal(422, 'text_not_allowed', 'Please change the wording.');
  await V(`postComment('${MINE}', null)`);
  assert.equal(els['comm-cerr-' + MINE].textContent, 'Please change the wording.');
});
test('a member who can\'t post is told so before they write', async () => {
  server.safety.posting_paused = true; await open();
  assert.equal(els.feedBtn.disabled, true); assert.equal(els.feedBody.disabled, true);
  assert.equal(els.commPaused.hidden, false);
  assert.match(els.commPaused.textContent, /circles and payments are not affected.*help@example\.test/);
  server.safety.posting_paused = false; await open();
  assert.equal(els.feedBtn.disabled, false); assert.equal(els.commPaused.hidden, true);
});
test('names, circles and the support address are shown as text', async () => {
  const bad = '<img src=x onerror=1>';
  server.safety.support_email = bad;
  server.blocked.set(ANN, { blocked_at: '2027-01-01T00:00:00Z', first_name: bad, circles: [bad] });
  await open();
  const all = Object.values(els).map((e) => e.innerHTML).join('\n');
  assert(!all.includes('<img')); assert(all.includes('&lt;img'));
});
test('the block dialog says what stays visible', () => {
  const dialog = HTML.slice(HTML.indexOf('id="commBlockDialog"'), HTML.indexOf('submitBlock()'));
  assert(dialog.includes('Circle payments and due dates stay visible to both of you.'));
  assert(/id="commBlockReport" checked/.test(dialog)); assert(dialog.includes('aria-modal="true"'));
});

// ── The admin page ────────────────────────────────────────────────────────────
const ADMIN = readFileSync(join(SOL, 'admin.html'), 'utf8');
const ADMIN_SRC = [...ADMIN.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]).find((s) => s.includes('function loadReports'));
function admin(routes, { confirm = true } = {}) {
  const e = {}, calls = [], asked = [];
  const get = (k) => (e[k] ??= makeEl(k));
  const session = new Map();
  const sb = {
    console, setTimeout, clearTimeout, Promise, JSON, URLSearchParams,
    window: { location: { href: '', search: '', pathname: '/sol/admin', replace: noop, reload: noop }, addEventListener: noop, open: () => null },
    sessionStorage: { getItem: (k) => session.get(k) ?? null, setItem: (k, v) => session.set(k, String(v)), removeItem: (k) => session.delete(k) },
    localStorage: { getItem: () => null, setItem: noop, removeItem: noop },
    document: { getElementById: get, querySelector: () => null, querySelectorAll: () => [], addEventListener: noop, createElement: () => makeEl('new') },
    alert: noop, confirm: (q) => { asked.push(q); return confirm; },
    fetch: async (url, opts = {}) => {
      const key = `${opts.method || 'GET'} ${new URL(url).pathname}`;
      calls.push(opts.body ? `${key} ${opts.body}` : key);
      const [status, body] = routes[key] ?? [404, { detail: 'Not Found' }];
      return { status, ok: status < 300, statusText: '', json: async () => body };
    },
  };
  sb.globalThis = sb; vm.createContext(sb);
  vm.runInContext(ADMIN_SRC.replace(/const API = '[^']*';/, "const API = 'https://sol-api.invalid';"), sb);
  vm.runInContext("adminToken = 'made-up'", sb);
  return { V: (c) => vm.runInContext(c, sb), e, get, calls, asked };
}
const report = (over) => ({ id: 'r1', target_type: 'POST', target_id: 'p1', reason: 'Spam or scam', status: 'OPEN', created_at: '2027-01-01T00:00:00Z', text: 'Send me money', hidden: false, author_id: ANN, author_name: 'Ann Example', author_paused: false, circle: 'Made-up circle', overdue: false, ...over });
const LIST = 'GET /admin/community/reports', PAUSES = 'GET /admin/community/posting-pauses', RESOLVE = 'POST /admin/community/reports/r1/resolve';

test('admin: the Reports entry shows only when the server says it is on', async () => {
  assert.match(ADMIN, /id="reportsNav" style="display:none"/);
  for (const [answer, shown] of [[[200, { enabled: true, answer_within_hours: 24 }], ''], [[200, { enabled: false }], 'none'], [[404, { detail: 'Not Found' }], 'none']]) {
    const a = admin({ 'GET /community/safety': answer });
    await a.V('checkReportsOn()');
    assert.equal(a.get('reportsNav').style.display, shown); assert.deepEqual(a.calls, ['GET /community/safety']);
  }
});
test('admin: each open report shows the words, who, where, and whether it is late', async () => {
  const a = admin({ [LIST]: [200, [report({ id: 'r2', created_at: '2027-01-02T00:00:00Z', text: 'Newer one' }), report({ overdue: true })]], [PAUSES]: [200, []] });
  await a.V('loadReports()');
  const t = a.get('reportsTable').innerHTML;
  for (const s of ['Send me money', 'Ann Example', 'Post in Made-up circle', 'Spam or scam', 'Late', 'Hide it', 'Nothing wrong', 'Stop them posting']) assert(t.includes(s), s);
  assert(t.indexOf('Send me money') < t.indexOf('Newer one'), 'oldest first'); assert.equal(count(t, 'Late'), 1);
  assert(a.get('pausesTable').innerHTML.includes('Nobody'));
});
test('admin: Hide is offered only where there is something to hide', async () => {
  for (const over of [{ target_type: 'MEMBER', text: null, hidden: null }, { text: null, hidden: null }, { hidden: true }]) {
    const a = admin({ [LIST]: [200, [report(over)]], [PAUSES]: [200, []] });
    await a.V('loadReports()');
    const t = a.get('reportsTable').innerHTML; assert(!t.includes('Hide it')); assert(t.includes('Dealt with'));
  }
});
test('admin: each answer sends exactly what it says', async () => {
  for (const [what, body] of [['hide', { status: 'ACTIONED', hide: true }], ['close', { status: 'ACTIONED' }], ['dismiss', { status: 'DISMISSED' }]]) {
    const a = admin({ [LIST]: [200, []], [PAUSES]: [200, []], [RESOLVE]: [200, {}] });
    await a.V(`answerReport('r1', '${what}')`);
    assert.equal(a.calls[0], `${RESOLVE} ${JSON.stringify(body)}`); assert.equal(a.get('reportsMsg').style.display, 'block');
    assert(a.calls.includes(LIST), 'the list is read again');
  }
});
test('admin: a refusal is shown in words', async () => {
  const a = admin({ [LIST]: [200, []], [PAUSES]: [200, []], [RESOLVE]: [409, { detail: { error: 'report_already_open', message: 'A newer report on this item is already open.' } }] });
  await a.V("answerReport('r1', 'close')");
  assert.equal(a.get('reportsErr').textContent, 'A newer report on this item is already open.'); assert.equal(a.get('reportsMsg').style.display, 'none');
});
test('admin: stopping a member posting asks first; letting them post again does not', async () => {
  const path = `/admin/community/members/${ANN}/posting-pause`;
  const routes = { [LIST]: [200, []], [PAUSES]: [200, [{ user_id: ANN, name: 'Ann Example', paused_at: '2027-01-01T00:00:00Z' }]], [`PUT ${path}`]: [200, {}], [`DELETE ${path}`]: [200, {}] };
  const no = admin(routes, { confirm: false }); await no.V(`setPosting('${ANN}', 'pause')`);
  assert.equal(no.asked.length, 1); assert.deepEqual(no.calls, []);
  const yes = admin(routes); await yes.V(`setPosting('${ANN}', 'pause')`); assert.equal(yes.calls[0], `PUT ${path}`);
  assert(yes.get('pausesTable').innerHTML.includes('Ann Example'));
  const back = admin(routes); await back.V(`setPosting('${ANN}', 'allow')`); assert.equal(back.calls[0], `DELETE ${path}`); assert.equal(back.asked.length, 0);
});

let failed = 0;
for (const [name, fn] of tests) {
  try { load(); await fn(); console.log('  ✓', name); } catch (e) { failed++; console.log('  ✗ FAIL:', name, '\n   ', String(e && e.stack || e).split('\n').slice(0, 4).join('\n    ')); }
}
console.log(`\ncommunity safety: ${tests.length - failed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
