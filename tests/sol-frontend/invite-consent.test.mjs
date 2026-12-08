// Invite links never join by themselves (pure Node, zero dependencies, no network).
//   node tests/sol-frontend/invite-consent.test.mjs
//
// The landing page stores any ?invite=CODE in sessionStorage; after sign-in the app's
// init() calls consumePendingInvite(). Anyone can send such a link, so the app must
// show the circle the code points to and join only when the member clicks Join;
// Cancel (or Escape) discards the invite.
//
// Loads the REAL pages/dashboard.js and core/guard.js (SolGuard), and the real esc()
// and fmt$() from core/api.js, in a vm sandbox with a recording api() stub, an
// in-memory sessionStorage, stub DOM elements and a SolDialog stub that keeps the
// real contract (open/close, onClose on close, Escape blocked while data-busy="1").
// Synthetic codes and circles only. Checks:
//   1. a stored code opens a review dialog and sends NO join; the dialog shows what
//      the read-only preview returns (name, contribution, cadence, members) and the
//      obligation; the code stays stored until the member decides
//   2. Join sends exactly one POST /groups/join-by-code {invite_code} (a double click
//      sends one), then discards the code and opens the circle
//   3. Cancel and Escape discard the code and send no join; Escape is ignored while a
//      join is in flight
//   4. when the preview cannot be loaded, the dialog says so and still never joins
//      without the click
//   5. hostile names and codes are escaped, the code never reaches an inline handler
//      and is URL-encoded in the preview path
//   6. a failed join keeps the dialog and the code, shows why, and can be retried
//   7. no stored code: no request, no dialog
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';

const APP = join(dirname(fileURLToPath(import.meta.url)), '..', '..', 'frontend', 'sol', 'app');
const DASH = readFileSync(join(APP, 'pages', 'dashboard.js'), 'utf8');
const GUARD = readFileSync(join(APP, 'core', 'guard.js'), 'utf8');
const API_SRC = readFileSync(join(APP, 'core', 'api.js'), 'utf8');
const pick = (re, what) => { const m = API_SRC.match(re); if (!m) throw new Error(`${what} not found in core/api.js`); return m[0]; };
const HELPERS = pick(/^function esc\(s\)\{.*\}$/m, 'esc()') + '\n' + pick(/^function fmt\$\(c\) \{.*\}$/m, 'fmt$()');
const APP_HTML = readFileSync(join(APP, '..', 'app.html'), 'utf8');

const tick = () => new Promise(r => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 5; i++) await tick(); };

let pass = 0, fail = 0;
const ok = (c, m) => { if (c) { pass++; console.log('  ✓', m); } else { fail++; console.log('  ✗ FAIL:', m); } };

// One app tab. preview(code) / joinRes(body) script the backend; each may throw.
function makeTab({ code = null, preview, joinRes } = {}) {
  const store = new Map(code == null ? [] : [['sol_pending_invite', code]]);
  const calls = [], shown = [];
  const elements = new Map();
  const el = id => {
    if (!elements.has(id)) {
      const cls = new Set();
      elements.set(id, {
        id, innerHTML: '', textContent: '', style: {}, dataset: {}, disabled: false,
        classList: { add: c => cls.add(c), remove: c => cls.delete(c), contains: c => cls.has(c) },
        querySelector: () => null, setAttribute() {}, focus() {}, after() {},
      });
    }
    return elements.get(id);
  };
  const dlg = { opts: null, opens: 0, closes: 0 };
  const sandbox = {
    console, setTimeout, clearTimeout, Promise, JSON, Error, encodeURIComponent, Number, String, Array,
    me: { id: 'u-synthetic-1', email: 'member@example.invalid' },
    sessionStorage: { getItem: k => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k) },
    document: {
      getElementById: el, querySelector: () => null, querySelectorAll: () => [],
      createElement: () => el('created-' + Math.random()), addEventListener() {},
    },
    matchMedia: () => ({ matches: false }), requestAnimationFrame: () => 0, cancelAnimationFrame() {},
    nav() {}, loadDashboard() {}, showGroup: id => shown.push(id),
    SolDialog: {
      open(d, opts = {}) {
        const e = typeof d === 'string' ? el(d) : d;
        e.dataset.busy = '0'; e.classList.add('is-open'); dlg.opts = opts; dlg.opens++;
      },
      close(d) {
        const e = typeof d === 'string' ? el(d) : d;
        e.classList.remove('is-open'); dlg.closes++;
        const o = dlg.opts; dlg.opts = null;
        if (o && typeof o.onClose === 'function') o.onClose(e);
      },
    },
    api: async (path, opts = {}) => {
      const method = (opts.method || 'GET').toUpperCase();
      calls.push({ path, method, body: opts.body === undefined ? undefined : JSON.parse(opts.body) });
      if (method === 'POST' && path === '/groups/join-by-code') {
        if (!joinRes) return { id: 'g-synthetic-1' };
        return joinRes(JSON.parse(opts.body));
      }
      if (method === 'GET' && path.startsWith('/groups/invite/')) {
        if (!preview) { const e = new Error('Not Found'); e.status = 404; throw e; }
        return preview(decodeURIComponent(path.slice('/groups/invite/'.length)));
      }
      const e = new Error('unexpected request ' + method + ' ' + path); e.status = 500; throw e;
    },
  };
  sandbox.window = sandbox; sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(HELPERS, sandbox);
  vm.runInContext(GUARD, sandbox);
  vm.runInContext(DASH, sandbox);
  const V = expr => vm.runInContext(expr, sandbox);
  const has = name => V(`typeof ${name} === 'function'`);
  return {
    V, has, calls, shown, store, dlg, el,
    joins: () => calls.filter(c => c.method === 'POST' && c.path === '/groups/join-by-code'),
    isOpen: () => el('inviteJoinDialog').classList.contains('is-open'),
    html: () => el('inviteJoinContent').innerHTML,
    // Escape as the real SolDialog handles it: closes unless the dialog is busy.
    escape() { const d = el('inviteJoinDialog'); if (d.classList.contains('is-open') && d.dataset.busy !== '1') sandbox.SolDialog.close(d); },
    // Runs expr and lets pending work settle, without waiting on a request that never
    // answers (a held join). A rejection is reported as a failure.
    async run(expr) {
      let r;
      try { r = V(expr); } catch (e) { ok(false, `${expr} threw: ${e.message}`); return; }
      if (r && typeof r.then === 'function') r.then(null, e => ok(false, `${expr} rejected: ${e && e.message}`));
      await settle();
    },
  };
}

const PREVIEW = { name: 'Synthetic Circle', contribution_cents: 20000, frequency: 'MONTHLY', payout_day_of_month: 15, max_members: 2, member_count: 1, status: 'FORMING' };
const CODE = 'SYNTH123';

console.log('\n[1] a stored invite opens a review dialog and sends no join');
{
  const t = makeTab({ code: CODE, preview: () => PREVIEW });
  await t.run('consumePendingInvite()');
  ok(t.joins().length === 0, `no POST /groups/join-by-code before the member clicks Join (saw ${t.joins().length})`);
  ok(t.calls.some(c => c.method === 'GET' && c.path === '/groups/invite/' + CODE), 'the circle is looked up read-only (GET /groups/invite/{code})');
  ok(t.isOpen(), 'the invite review dialog is open');
  const h = t.html();
  ok(h.includes('Synthetic Circle'), 'the dialog shows the circle name');
  ok(h.includes('$200.00'), 'the dialog shows the contribution');
  ok(/monthly/i.test(h) && h.includes('15'), 'the dialog shows the cadence');
  ok(/1\s*\/\s*2/.test(h), 'the dialog shows the member count');
  ok(/recurring contribution obligation/i.test(h), 'the dialog states the contribution obligation');
  ok(h.includes(CODE), 'the dialog shows the invite code');
  ok(t.store.get('sol_pending_invite') === CODE, 'the code stays stored until the member decides');
  ok(t.shown.length === 0, 'no circle is opened as if joined');
}

console.log('\n[2] Join sends one join request, then discards the code');
{
  const t = makeTab({ code: CODE, preview: () => PREVIEW });
  await t.run('consumePendingInvite()');
  if (!t.has('confirmInviteJoin')) ok(false, 'confirmInviteJoin() exists (the Join button handler)');
  else {
    t.V('globalThis.__btn = document.getElementById("inviteJoinBtn")');
    t.V('confirmInviteJoin(__btn); confirmInviteJoin(__btn)');   // double click
    await settle();
    const j = t.joins();
    ok(j.length === 1, `exactly one POST /groups/join-by-code (saw ${j.length})`);
    ok(j[0] && JSON.stringify(j[0].body) === JSON.stringify({ invite_code: CODE }), 'the join carries exactly {invite_code}');
    ok(!t.store.has('sol_pending_invite'), 'the code is discarded after the join');
    ok(!t.isOpen(), 'the dialog is closed');
    ok(t.shown.length === 1 && t.shown[0] === 'g-synthetic-1', 'the joined circle is opened');
  }
}

console.log('\n[3] Cancel and Escape discard the invite and send no join');
{
  const t = makeTab({ code: CODE, preview: () => PREVIEW });
  await t.run('consumePendingInvite()');
  if (!t.has('cancelInviteJoin')) ok(false, 'cancelInviteJoin() exists (the Cancel button handler)');
  else {
    await t.run('cancelInviteJoin()');
    ok(!t.store.has('sol_pending_invite'), 'Cancel discards the code');
    ok(!t.isOpen(), 'Cancel closes the dialog');
    ok(t.joins().length === 0, 'Cancel sends no join');
    await t.run('consumePendingInvite()');
    ok(!t.isOpen() && t.joins().length === 0, 'after Cancel nothing asks again or joins');
  }
  const e = makeTab({ code: CODE, preview: () => PREVIEW });
  await e.run('consumePendingInvite()');
  e.escape(); await settle();
  ok(!e.store.has('sol_pending_invite') && !e.isOpen() && e.joins().length === 0, 'Escape discards the code too, with no join');

  // Escape while a join is in flight does nothing (the join decides).
  let release;
  const b = makeTab({ code: CODE, preview: () => PREVIEW, joinRes: () => new Promise(r => { release = () => r({ id: 'g-synthetic-2' }); }) });
  await b.run('consumePendingInvite()');
  if (b.has('confirmInviteJoin')) {
    b.V('confirmInviteJoin(document.getElementById("inviteJoinBtn"))'); await settle();
    b.escape(); await settle();
    ok(b.isOpen() && b.store.get('sol_pending_invite') === CODE, 'Escape is ignored while the join is in flight');
    if (release) release(); await settle();
    ok(!b.isOpen() && !b.store.has('sol_pending_invite') && b.shown[0] === 'g-synthetic-2', 'the join then completes normally');
  } else ok(false, 'confirmInviteJoin() exists');
}

console.log('\n[4] preview unavailable: the dialog says so and still waits for the click');
{
  const t = makeTab({ code: CODE });   // GET /groups/invite/{code} answers 404
  await t.run('consumePendingInvite()');
  ok(t.joins().length === 0, `no join without the click (saw ${t.joins().length})`);
  ok(t.isOpen(), 'the dialog is open');
  const h = t.html();
  ok(/couldn.t load/i.test(h), 'the dialog says the circle details could not be loaded');
  ok(h.includes(CODE) && /recurring contribution obligation/i.test(h), 'it still shows the code and the obligation');
  ok(t.store.get('sol_pending_invite') === CODE, 'the code stays stored');
  if (t.has('confirmInviteJoin')) {
    await t.run('confirmInviteJoin(document.getElementById("inviteJoinBtn"))');
    ok(t.joins().length === 1, 'an explicit Join still works');
  } else ok(false, 'confirmInviteJoin() exists');
}

console.log('\n[5] hostile names and codes are inert');
{
  const evil = `x'");alert(1)//<img src=x onerror=alert(2)>`;
  const t = makeTab({ code: evil, preview: () => ({ ...PREVIEW, name: '<img src=x onerror=alert(3)>', frequency: '<b>MONTHLY</b>' }) });
  await t.run('consumePendingInvite()');
  const h = t.html();
  ok(t.calls.some(c => c.path === '/groups/invite/' + encodeURIComponent(evil)), 'the code is URL-encoded in the preview path');
  ok(!/<img/i.test(h) && !/<b>/i.test(h), 'no markup from the API or the code is rendered');
  ok(h.includes('&lt;img src=x onerror=alert(3)&gt;'), 'the circle name is shown escaped');
  const handlers = [...h.matchAll(/on\w+="([^"]*)"/g)].map(m => m[1]);
  ok(handlers.length > 0 && handlers.every(x => /^(cancelInviteJoin\(\)|confirmInviteJoin\(this\))$/.test(x)), `inline handlers are fixed strings only (saw ${JSON.stringify(handlers)})`);
  ok(t.joins().length === 0, 'no join');
  if (t.has('confirmInviteJoin')) {
    await t.run('confirmInviteJoin(document.getElementById("inviteJoinBtn"))');
    ok(t.joins()[0] && t.joins()[0].body.invite_code === evil, 'Join sends the stored code unchanged');
  } else ok(false, 'confirmInviteJoin() exists');
}

console.log('\n[6] a failed join keeps the dialog and the code, and can be retried');
{
  let n = 0;
  const t = makeTab({ code: CODE, preview: () => PREVIEW, joinRes: () => { n++; if (n === 1) { const e = new Error('KYC verification required'); e.status = 400; throw e; } return { id: 'g-synthetic-3' }; } });
  await t.run('consumePendingInvite()');
  if (t.has('confirmInviteJoin')) {
    await t.run('confirmInviteJoin(document.getElementById("inviteJoinBtn"))');
    const err = t.el('inviteJoinErr');
    ok(t.isOpen() && t.store.get('sol_pending_invite') === CODE, 'the dialog and the code are kept');
    ok(err.style.display === 'block' && /identity|verif/i.test(err.textContent), `the reason is shown (saw ${JSON.stringify(err.textContent)})`);
    ok(t.el('inviteJoinBtn').disabled === false, 'the Join button is usable again');
    await t.run('confirmInviteJoin(document.getElementById("inviteJoinBtn"))');
    ok(t.joins().length === 2 && t.shown[0] === 'g-synthetic-3' && !t.store.has('sol_pending_invite'), 'a retry joins and discards the code');
  } else ok(false, 'confirmInviteJoin() exists');
}

console.log('\n[7] no stored code: nothing happens');
{
  const t = makeTab({ preview: () => PREVIEW });
  await t.run('consumePendingInvite()');
  ok(t.calls.length === 0 && !t.isOpen(), 'no request and no dialog');
}

console.log('\n[8] app.html has the invite dialog');
ok(/id="inviteJoinDialog"[^>]*role="dialog"/.test(APP_HTML) && APP_HTML.includes('id="inviteJoinContent"'), 'app.html declares #inviteJoinDialog with #inviteJoinContent');

console.log(`\ninvite consent: ${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
