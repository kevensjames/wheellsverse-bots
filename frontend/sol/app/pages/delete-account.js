// SOL member app — pages/delete-account.js
// Classic script (shared global scope); loaded by app.html right after pages/leave.js.
// Every top-level name starts with da/_da/DA_.
//
// A member deletes their own account: the Settings page, with this one section. Shown
// only when SOL_FEATURES.account_delete is on (off). The server has its own switch
// (account_close_enabled, off) and decides; this page only asks.
//   GET  /account/close   {enabled, totp_required, has_plan, reasons}. Changes nothing.
//   POST /account/close   {password, confirm: "DELETE", totp_code?}. Final.
//
// Two steps: what will happen, then the password. While something is in the way the page
// says what and where to settle it, and shows no delete button.
//
// Strings: English only. Kreyol and French versions need review by a fluent speaker
// before they are published; none are shipped here.

const DA_STR = {
  title: 'Delete your account',
  final: 'This can\'t be undone. We\'ll erase your name, email, phone number, photo, goals and posts, and unlink your bank.',
  kept: 'Your past circles keep their payment records, without your name. We also keep records that the law asks us to keep.',
  plan: 'Your membership stops today.',
  open: 'Delete my account',
  question: 'Enter your password to delete your account',
  password: 'Password',
  code: '6-digit code from your authenticator app',
  confirm: 'Delete my account',
  keep: 'Keep my account',
  working: 'Deleting…',
  off: 'Deleting your account here isn\'t available yet.',
  loadFailed: 'This could not be loaded. Nothing was changed.',
  retry: 'Try again',
  wayTitle: 'You can\'t delete your account yet',
  leave: 'You\'re still in {name}. Leave it first, then you can delete your account.',
  leaveBtn: 'Leave {name}',
  recordsBtn: 'Open {name}',
  left: 'You left {name}.',
  leaveFailed: 'You did not leave. Please try again.',
  leaveUnanswered: 'There was no answer, so you may or may not have left. Reload the page to see.',
  end: 'You organize {name} and other members are still in it. It has to end before you can delete your account. Contact support to end it.',
  wait: '{name} is still running. You can delete your account once every payment in it is settled.',
  waitBtn: 'See {name}',
  needPassword: 'Enter your password.',
  needCode: 'Enter the 6-digit code from your app.',
  wrongPassword: 'That password is not right. Nothing was changed.',
  wrongCode: 'That code did not work. Nothing was changed.',
  tooMany: 'Too many tries. Please wait an hour and try again. Nothing was changed.',
  unanswered: 'There was no answer, so your account may or may not be deleted. Reload the page to see.',
  failed: 'Your account was not deleted. Please try again.',
  doneTitle: 'Your account is deleted',
  done: 'We\'re sending you one last email to confirm it. You are signed out on every device.',
  doneBtn: 'Go to the MySol home page',
};

let _daInfo = null;     // the last answer of GET /account/close
let _daDone = false;    // deleted: this page shows nothing else any more

const _daFill = (text, vals) => String(text).replace(/\{(\w+)\}/g, (_, k) => (k in vals ? vals[k] : ''));
const _daBody = () => document.getElementById('settingsBody');
function _daSay(text) { const el = document.getElementById('settingsLive'); if (el) el.textContent = text; }

// ── HTML (every value escaped) ────────────────────────────────────────────────

const _daP = (text, cls = '') => `<p${cls ? ` class="${cls}"` : ''}>${esc(text)}</p>`;
const _daBtn = (action, text, cls = 'btn-ghost', attrs = '') => `<button type="button" class="btn ${cls}" data-da-action="${action}"${attrs}>${esc(text)}</button>`;

// One thing in the way. A circle gets its own line with what to do about it; the other
// reasons are the server's own plain sentence.
function daReasonHtml(reason) {
  if (reason.code !== 'circle_not_finished' || !Array.isArray(reason.circles)) return `<li>${_daP(reason.message)}</li>`;
  return reason.circles.map(c => {
    const fill = (text) => _daFill(text, { name: c.name });
    const go = ` data-id="${esc(c.id)}" data-name="${esc(c.name)}"`;
    if (c.action === 'end') return `<li>${_daP(fill(DA_STR.end))}</li>`;
    if (c.action === 'wait') return `<li>${_daP(fill(DA_STR.wait))}${_daBtn('circle', fill(DA_STR.waitBtn), 'btn-ghost', go)}</li>`;
    // Leaving a circle without a bank is final and has its own page (pages/leave.js).
    const button = !c.record_only ? _daBtn('leave', fill(DA_STR.leaveBtn), 'btn-ghost', go)
      : featureOn('record_only') && featureOn('record_leave') ? _daBtn('records', fill(DA_STR.recordsBtn), 'btn-ghost', go) : '';
    return `<li>${_daP(fill(DA_STR.leave))}${button}</li>`;
  }).join('');
}

function daSectionHtml(info) {
  const wrap = (inner) => `<section class="form-box da" aria-labelledby="daTitle"><h2 id="daTitle" tabindex="-1">${esc(DA_STR.title)}</h2>${inner}</section>`;
  if (!info || info.enabled !== true) return wrap(_daP(DA_STR.off));
  const facts = _daP(DA_STR.final) + _daP(DA_STR.kept) + (info.has_plan ? _daP(DA_STR.plan) : '');
  const reasons = info.reasons || [];
  if (reasons.length) {
    return wrap(`${facts}<h3 id="daWay" tabindex="-1">${esc(DA_STR.wayTitle)}</h3><ul aria-labelledby="daWay">${reasons.map(daReasonHtml).join('')}</ul>
      <p class="err" role="alert" id="daErr" hidden></p>`);
  }
  return wrap(`${facts}
    ${_daBtn('open', DA_STR.open, 'btn-danger', ' id="daOpen" aria-expanded="false" aria-controls="daPanel"')}
    <form id="daPanel" aria-labelledby="daQuestion" novalidate hidden>
      <h3 id="daQuestion">${esc(DA_STR.question)}</h3>
      <div class="field"><label for="daPassword">${esc(DA_STR.password)}</label>
        <input id="daPassword" type="password" maxlength="128" autocomplete="current-password" aria-describedby="daErr"></div>
      ${info.totp_required ? `<div class="field"><label for="daCode">${esc(DA_STR.code)}</label>
        <input id="daCode" type="text" inputmode="numeric" maxlength="6" autocomplete="one-time-code" aria-describedby="daErr"></div>` : ''}
      <p class="err" role="alert" id="daErr" hidden></p>
      <div class="da-row">
        <button type="submit" class="btn btn-danger" id="daConfirm">${esc(DA_STR.confirm)}</button>
        ${_daBtn('keep', DA_STR.keep)}
      </div>
    </form>`);
}

// ── Loading ───────────────────────────────────────────────────────────────────

async function loadDeleteAccount(say) {
  if (!featureOn('account_delete') || _daDone) return;
  const body = _daBody();
  if (!body) return;
  if (!body.dataset.daBound) {
    body.dataset.daBound = '1';
    body.addEventListener('click', daOnClick);
    body.addEventListener('submit', ev => { ev.preventDefault(); return daDelete(); });
  }
  body.innerHTML = '<div class="spinner"></div>';
  try {
    _daInfo = await api('/account/close');
  } catch (e) {
    if (_aborted(e)) return;
    _daInfo = null;
    // An older server has no such route.
    if (e && (e.status === 404 || e.status === 405)) { body.innerHTML = daSectionHtml(null); return; }
    body.innerHTML = `<div class="form-box da">${_daP(DA_STR.loadFailed, 'err')}${_daBtn('retry', DA_STR.retry)}</div>`;
    return;
  }
  body.innerHTML = daSectionHtml(_daInfo);
  if (say) {
    _daSay(say);
    document.getElementById('daTitle')?.focus();
  }
}

function _daShowErr(text, fieldId) {
  const el = document.getElementById('daErr');
  if (el) { el.textContent = text; el.hidden = !text; }
  if (fieldId) document.getElementById(fieldId)?.focus();
}

function _daToggle(open) {
  const panel = document.getElementById('daPanel'), btn = document.getElementById('daOpen');
  if (!panel || !btn) return;
  panel.hidden = !open;
  btn.hidden = open;
  btn.setAttribute('aria-expanded', String(open));
  // Closing it never leaves a typed password behind.
  for (const id of ['daPassword', 'daCode']) { const f = document.getElementById(id); if (f) f.value = ''; }
  _daShowErr('');
  (open ? document.getElementById('daPassword') : btn)?.focus();
}

// ── Deleting ──────────────────────────────────────────────────────────────────

const DA_REFUSED = /^(Invalid password|2FA code required|Invalid code)$/;

// This route answers a wrong password with 401, which api() reads as an expired session:
// it would renew the session and send the password a second time. So the session is renewed
// first when it has to be, and _retry then hands the 401 back. Only a 401 about the session
// itself (this device's clock is wrong, say) renews it, once.
async function _daPost(body) {
  const send = () => api('/account/close', { method: 'POST', body: JSON.stringify(body), _retry: true });
  const renew = () => api('/auth/me', { noAbort: true });
  if (_expiresSoon(token)) await renew();
  try { return await send(); }
  catch (e) {
    if (!e || e.status !== 401 || DA_REFUSED.test(String(e.detail))) throw e;
    await renew();
    return send();
  }
}

// True when the server no longer knows this account as open: also when the answer to the
// delete itself was lost. Anything unclear is false.
async function _daIsGone() {
  try { await api('/account/close', { noAbort: true }); return false; }
  catch (e) { return !!(e && e.status === 403); }
}

async function daDelete() {
  const pass = document.getElementById('daPassword'), code = document.getElementById('daCode');
  if (!pass || _daDone) return;
  const totp = code ? code.value.trim() : '';
  if (!pass.value) return _daShowErr(DA_STR.needPassword, 'daPassword');
  if (code && !/^\d{6}$/.test(totp)) return _daShowErr(DA_STR.needCode, 'daCode');
  if (!SolGuard.acquire('da:delete')) return;
  const btn = document.getElementById('daConfirm');
  const busy = (on) => { if (btn) { btn.setAttribute('aria-disabled', String(on)); btn.textContent = on ? DA_STR.working : DA_STR.confirm; } };
  _daShowErr('');
  busy(true);
  try {
    const body = { password: pass.value, confirm: 'DELETE' };
    if (code) body.totp_code = totp;
    try { await _daPost(body); }
    catch (e) {
      // No answer, or one from a server in trouble that says nothing about the account: ask
      // once before saying either way.
      const unclear = !e || !e.status || (e.status >= 500 && !(e.detail && e.detail.error));
      if (!unclear || !await _daIsGone()) return await _daRefused(e, unclear);
    }
    _daFinished();
  } finally {
    busy(false);
    SolGuard.release('da:delete');
  }
}

async function _daRefused(e, unclear) {
  if (unclear) return _daShowErr(DA_STR.unanswered);
  const d = e.detail;
  if (e.status === 401) {
    if (d === 'Invalid password') return _daShowErr(DA_STR.wrongPassword, 'daPassword');
    if (DA_REFUSED.test(String(d))) return _daShowErr(DA_STR.wrongCode, 'daCode');
  }
  if (e.status === 429) return _daShowErr(DA_STR.tooMany);
  // Something got in the way since the page loaded: show what, or that it is off.
  if (e.status === 409 || (d && d.error === 'account_close_disabled')) return loadDeleteAccount(DA_STR.wayTitle);
  _daShowErr(d && typeof d.message === 'string' ? d.message : DA_STR.failed);
}

// The server ended every session. Nothing of the account stays on screen, and the one
// button signs this browser out (core/router.js), which also tells its other tabs.
function _daFinished() {
  _daDone = true;
  for (const sel of ['.sidebar', '.mobile-nav']) { const el = document.querySelector(sel); if (el) el.style.display = 'none'; }
  document.querySelectorAll('.page').forEach(p => { if (p.id !== 'page-settings') p.innerHTML = ''; });
  const body = _daBody();
  if (!body) { logout(); return; }
  body.innerHTML = `<section class="form-box da" aria-labelledby="daTitle"><h2 id="daTitle" tabindex="-1">${esc(DA_STR.doneTitle)}</h2>${_daP(DA_STR.done)}${_daBtn('home', DA_STR.doneBtn, 'btn-primary')}</section>`;
  document.getElementById('daTitle')?.focus();
  _daSay(DA_STR.doneTitle);
}

// ── What is in the way ────────────────────────────────────────────────────────

// Leave a circle that has not started. The server decides; then the page loads again.
async function _daLeave(id, name) {
  if (!SolGuard.acquire('da:leave')) return;
  _daShowErr('');
  try {
    await api('/groups/' + encodeURIComponent(id) + '/leave', { method: 'POST' });
    await loadDeleteAccount(_daFill(DA_STR.left, { name }));
  } catch (e) {
    if (!_aborted(e)) _daShowErr(e && e.transient ? DA_STR.leaveUnanswered : DA_STR.leaveFailed);
  } finally { SolGuard.release('da:leave'); }
}

function daOnClick(ev) {
  const el = ev.target.closest('[data-da-action]');
  if (!el) return;
  const { daAction, id, name } = el.dataset;
  if (daAction === 'open' || daAction === 'keep') return _daToggle(daAction === 'open');
  if (daAction === 'retry') return loadDeleteAccount();
  if (daAction === 'home') return logout();
  if (daAction === 'leave') return _daLeave(id, name);
  if (daAction === 'circle') return showGroup(id);
  if (daAction === 'records') { _recGroupId = id; nav('records'); }
}
