// The ID check page of the member app, and the admin's KYC queue (pure Node, zero
// dependencies, no network, made-up data).
//   node tests/sol-frontend/kyc-page.test.mjs
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';
import assert from 'node:assert/strict';

const SOL = join(dirname(fileURLToPath(import.meta.url)), '..', '..', 'frontend', 'sol');
const APP = join(SOL, 'app');
const noop = () => {};
let els, sent, answer, me, listeners, box;

function load() {
  els = {}; sent = []; listeners = {}; answer = {}; me = { id: 'u1', kyc_status: 'PENDING' };
  const el = (id) => (els[id] ??= { id, innerHTML: '', textContent: '', value: '', style: {}, dataset: {}, classList: { add: noop, remove: noop, toggle: noop, contains: () => false }, setAttribute: noop, removeAttribute: noop, focus: noop, querySelector: () => null, querySelectorAll: () => [], addEventListener: noop });
  box = {
    console, setTimeout, clearTimeout, Promise, AbortController, DOMException, URLSearchParams, URL, Intl, Date, crypto: globalThis.crypto,
    API: '', token: 'tok', me: null,
    location: { search: '', href: '', pathname: '/sol/app', origin: 'https://example.test' }, history: { replaceState: noop },
    localStorage: { getItem: () => null, setItem: noop, removeItem: noop }, sessionStorage: { getItem: () => null, setItem: noop, removeItem: noop },
    matchMedia: () => ({ matches: true, addEventListener: noop }), requestAnimationFrame: noop, addEventListener: noop,
    document: { hidden: false, getElementById: el, querySelector: () => null, querySelectorAll: () => [], addEventListener: (t, f) => { (listeners[t] ??= []).push(f); }, createElement: () => el('new'), activeElement: null, documentElement: el('root'), body: el('body') },
  };
  box.window = box; box.globalThis = box;
  vm.createContext(box);
  for (const f of ['core/features.js', 'core/state.js', 'core/router.js', 'core/api.js', 'core/guard.js', 'pages/kyc.js']) {
    vm.runInContext(readFileSync(join(APP, f), 'utf8'), box, { filename: f });
  }
  box.__api = async (path, opts = {}) => {
    if (path === '/auth/me') return { ...me };
    sent.push([opts.method, path, JSON.parse(opts.body)]);
    if (answer instanceof Error) throw answer;
    if (answer.kyc_status) me.kyc_status = answer.kyc_status;
    return answer;
  };
  vm.runInContext('api = __api; SOL_FEATURES.id_checks = true;', box);
}
const V = (code) => vm.runInContext(code, box);
const html = () => els.kycContent.innerHTML;
const open = async (status) => { me.kyc_status = status; await V('loadKYC()'); return html(); };
const submit = async (a) => { answer = a; V("document.getElementById('kDob')"); els.kDob.value = '1990-02-03'; await V('submitKyc()'); return html(); };
const go = async (a) => { answer = a; await V('continueKyc()'); return html(); };
const LINK = 'https://inquiry.withpersona.com/verify?code=made-up';
const VERIFIED = /you're verified|identity verified/i;

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

test('submitting sends only the date of birth, then shows the link', async () => {
  await open('PENDING');
  const page = await submit({ kyc_status: 'SUBMITTED', verification_url: LINK });
  assert.deepEqual(sent, [['POST', '/kyc/submit', { date_of_birth: '1990-02-03' }]]);
  assert(page.includes(`href="${LINK}"`) && page.includes('target="_blank"') && page.includes('noopener'));
  assert(!VERIFIED.test(page)); assert(!page.includes('1990'));
});
test('an unfinished check can be continued, with a fresh link', async () => {
  const page = await open('SUBMITTED');
  assert(page.includes('continueKyc()')); assert(!VERIFIED.test(page));
  assert((await go({ kyc_status: 'SUBMITTED', verification_url: LINK })).includes(`href="${LINK}"`));
  assert.deepEqual(sent, [['POST', '/kyc/submit', {}]]);
});
test('a finished check waits for the decision and offers nothing to redo', async () => {
  await open('SUBMITTED');
  const page = await go({ kyc_status: 'SUBMITTED', verification_url: null });
  assert(page.includes('waiting for the decision')); assert(!page.includes('continueKyc()')); assert(!VERIFIED.test(page));
});
test('a check under review says so', async () => {
  const page = await open('MANUAL_REVIEW');
  assert(page.includes('under review')); assert(!page.includes('Status unavailable'));
  assert(!page.includes('continueKyc()')); assert(!VERIFIED.test(page));
});
test('only the server saying VERIFIED reads as verified', async () => {
  for (const s of ['PENDING', 'SUBMITTED', 'MANUAL_REVIEW', 'REJECTED', 'COMPLETED', '', null]) {
    assert(!VERIFIED.test(await open(s)), 'verified at ' + s);
  }
  assert(VERIFIED.test(await open('VERIFIED')));
});
test('a link anywhere but on Persona\'s https pages is never shown', async () => {
  for (const url of ['http://withpersona.com/v', 'https://withpersona.com.evil.example/v', 'https://notwithpersona.com/v',
    'https://withpersona.com@evil.example/v', 'https://evil.example/?withpersona.com', 'javascript:alert(1)//withpersona.com', 'x']) {
    load(); await open('SUBMITTED');
    const page = await go({ kyc_status: 'SUBMITTED', verification_url: url });
    assert(!page.includes('kycLink"') && !page.includes('evil') && !page.includes('javascript:'), url);
  }
});
test('a server that sends no link yet still works', async () => {
  await open('PENDING');
  assert(VERIFIED.test(await submit({ kyc_status: 'VERIFIED' })));
  load(); await open('PENDING');
  assert((await submit({ kyc_status: 'SUBMITTED' })).includes('continueKyc()'));
});
test('checks unavailable: the page says so and the button works again', async () => {
  await open('SUBMITTED');
  await go(new Error('Identity checks are temporarily unavailable. Please try again later.'));
  assert(/not available right now/.test(els.kycErr.textContent)); assert.equal(els.kBtn.disabled, false);
  assert((await go({ kyc_status: 'SUBMITTED', verification_url: LINK })).includes('kycLink'));
});
test('two quick taps ask once', async () => {
  await open('SUBMITTED'); answer = { kyc_status: 'SUBMITTED', verification_url: LINK };
  await Promise.all([V('continueKyc()'), V('continueKyc()')]);
  assert.equal(sent.length, 1);
});
test('coming back from the check reads the status again', async () => {
  await open('SUBMITTED'); await go({ kyc_status: 'SUBMITTED', verification_url: LINK });
  const back = async () => { for (const f of listeners.visibilitychange) f(); await new Promise((r) => setTimeout(r, 5)); };
  me.kyc_status = 'VERIFIED';
  await back(); assert(html().includes('kycLink'), 'changed before the link was opened');
  V('kycLinkOpened()'); await back(); assert(VERIFIED.test(html()));
});
test('while checks are paused, no member can start or continue one', async () => {
  for (const s of ['PENDING', 'SUBMITTED', 'REJECTED']) {
    load(); V('SOL_FEATURES.id_checks = false');
    const page = await open(s);
    assert(page.includes('ID checks are paused'), s);
    assert(!/kycForm|kDob|continueKyc|kycFocusForm|Start verification|Try again/.test(page), s); assert(!VERIFIED.test(page), s);
    await submit({ kyc_status: 'SUBMITTED' }); await go({ kyc_status: 'SUBMITTED' });
    assert.deepEqual(sent, [], s);
  }
});
test('paused checks change nothing for members who are verified or under review', async () => {
  V('SOL_FEATURES.id_checks = false');
  assert(VERIFIED.test(await open('VERIFIED'))); assert(!html().includes('paused'));
  assert((await open('MANUAL_REVIEW')).includes('under review')); assert(!html().includes('paused'));
  assert((await open('')).includes('Status unavailable'));
});
test('the page never asks for a social security number', () => {
  assert(!/ssn|social security/i.test(readFileSync(join(APP, 'pages/kyc.js'), 'utf8').replace(/^\/\/.*$/gm, '')));
});
test('admin: members under review are in the queue and in the count', () => {
  const admin = readFileSync(join(SOL, 'admin.html'), 'utf8');
  const fn = admin.match(/function renderKYC\(\) \{[\s\S]*?\n\}\n/)[0];
  const t = {};
  const c = { allUsers: ['PENDING', 'SUBMITTED', 'MANUAL_REVIEW', 'REJECTED', 'VERIFIED'].map((s) => ({ id: s, email: s, kyc_status: s })), esc: String, badge: String, fmtDate: String, jsArg: String, document: { getElementById: () => t } };
  vm.runInNewContext(fn + 'renderKYC()', c);
  assert.equal(t.innerHTML.match(/<tr>/g).length, 4); assert(t.innerHTML.includes('approveKYC(MANUAL_REVIEW)'));
  assert(/pendingKyc = .*MANUAL_REVIEW/.test(admin));
});

let pass = 0, fail = 0;
for (const [name, fn] of tests) {
  load();
  try { await fn(); pass++; } catch (e) { fail++; console.log('  ✗ FAIL:', name, '\n     ', e.message); }
}
console.log(`\nkyc-page: ${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
