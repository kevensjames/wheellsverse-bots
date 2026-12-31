// SOL member app — pages/kyc.js
// Classic script (shared global scope); loaded in order by app.html. Part of the
// buildless multi-file split (Phase 2). See docs / sol-refactor memory.

// ═══ Verify ID / KYC — high-trust identity-verification center ════════════════
// Canonical KYC-state model. The backend KYCStatus enum is exactly
// PENDING | SUBMITTED | MANUAL_REVIEW | VERIFIED | REJECTED (app/models/user.py); the ONLY field
// /kyc/submit accepts that affects verification is date_of_birth (address is
// declared but never sent to the provider, and legal name comes from the account
// — so we collect ONLY date of birth and never simulate document/selfie/SSN steps
// the backend doesn't support). SUBMITTED is NEVER shown as VERIFIED, and a
// successful POST is never treated as final verification — status is read from
// the backend response only. The check itself happens on the provider's page: when the
// answer to /kyc/submit has a verification_url we link to it, and submitting again
// gets a fresh link to the same check. Unrecognized/missing → UNKNOWN ("Status unavailable"),
// never defaulted to PENDING. While SOL_FEATURES.id_checks is off, nothing here starts or
// continues a check: the page shows the status and says checks are paused.
const KYC_STATE = {
  PENDING:   { key:'PENDING',   title:'Verification required', chip:'pending',  chipLabel:'Verification required', lead:'Confirm your date of birth to verify your identity.' },
  SUBMITTED: { key:'SUBMITTED', title:'Check in progress',     chip:'active',   chipLabel:'In progress',           lead:"Your ID check is started. If you didn't finish it, you can continue." },
  MANUAL_REVIEW: { key:'MANUAL_REVIEW', title:'Under review',  chip:'active',   chipLabel:'Under review',          lead:'Your ID check needs a closer look by a person.' },
  VERIFIED:  { key:'VERIFIED',  title:'Identity verified',     chip:'verified', chipLabel:'Verified',              lead:'Your identity has been verified.' },
  REJECTED:  { key:'REJECTED',  title:'Action required',       chip:'warning',  chipLabel:'Action required',       lead:"We couldn't verify your identity with the details provided." },
  UNKNOWN:   { key:'UNKNOWN',   title:'Status unavailable',    chip:'pending',  chipLabel:'Status unavailable',    lead:"We can't load your verification status right now." },
};
function normalizeKycState(raw) {
  const k = String(raw || '').toUpperCase();
  if (k === 'VERIFIED' || k === 'APPROVED') return KYC_STATE.VERIFIED;
  if (k === 'SUBMITTED') return KYC_STATE.SUBMITTED;
  if (k === 'MANUAL_REVIEW') return KYC_STATE.MANUAL_REVIEW;
  if (k === 'REJECTED' || k === 'DECLINED') return KYC_STATE.REJECTED;
  if (k === 'PENDING') return KYC_STATE.PENDING;
  return KYC_STATE.UNKNOWN;   // missing/unrecognized — never assume PENDING
}
function kycAnnounce(msg) { const el = document.getElementById('kycLiveStatus'); if (el) { el.textContent = ''; el.textContent = msg; } }

// Focus a stable landmark after an innerHTML swap so keyboard/SR users aren't dumped to <body>.
function kycLandFocus() { const h = document.getElementById('kycHeroTitle') || document.getElementById('kycFbTitle'); if (h && h.focus) { try { h.focus(); } catch (e) {} } }

async function loadKYC(userInitiated) {
  const el = document.getElementById('kycContent');
  if (!el) return;
  el.innerHTML = kycSkeleton();
  let raw = null, ok = false;
  try { const m = await api('/auth/me'); if (m && typeof m === 'object') { me = m; raw = m.kyc_status; ok = true; } }
  catch (e) { if (_aborted(e)) return; ok = false; }
  const st = ok ? normalizeKycState(raw) : KYC_STATE.UNKNOWN;
  el.innerHTML = renderKyc(st);
  if (userInitiated) {   // a Refresh/Retry — announce the resulting state and land focus (the clicked button is gone)
    kycAnnounce(st.key === 'VERIFIED' ? 'Identity verified.' : st.title);
    kycLandFocus();
  }
}

// panel: replaces the state's own panel right after a submit (the link, or "nothing left to do").
function renderKyc(st, panel) {
  return `<div class="kyc-grid">
    <div class="kyc-main">
      ${kycHero(st)}
      ${panel || kycStatePanel(st)}
    </div>
    <aside class="kyc-side">
      ${kycWhyPanel()}
      ${kycPrivacyPanel()}
      ${kycHelpPanel()}
    </aside>
  </div>`;
}

// States that need a check started or continued, which waits while checks are paused.
function kycPaused(st) { return !featureOn('id_checks') && ['PENDING', 'SUBMITTED', 'REJECTED'].includes(st.key); }

function kycHero(st) {
  let actions = '', lead = st.lead;
  if (kycPaused(st)) {
    lead = 'ID checks are paused for now.';
    actions = `<button type="button" class="btn btn-ghost" onclick="loadKYC(true)">Refresh status</button><button type="button" class="btn btn-ghost" onclick="nav('notifications')">Get help</button>`;
  }
  else if (st.key === 'PENDING')       actions = `<button type="button" class="btn btn-primary" onclick="kycFocusForm()">Start verification</button>`;
  else if (st.key === 'REJECTED') actions = `<button type="button" class="btn btn-primary" onclick="kycFocusForm()">Try again</button><button type="button" class="btn btn-ghost" onclick="nav('notifications')">Get help</button>`;
  else if (st.key === 'SUBMITTED' || st.key === 'MANUAL_REVIEW') actions = `<button type="button" class="btn btn-ghost" onclick="loadKYC(true)">Refresh status</button><button type="button" class="btn btn-ghost" onclick="nav('notifications')">Get help</button>`;
  else if (st.key === 'UNKNOWN')  actions = `<button type="button" class="btn btn-primary" onclick="loadKYC(true)">Retry</button>`;
  return `<section class="kyc-hero kyc-hero--${st.chip}" aria-labelledby="kycHeroTitle">
    <div class="kyc-hero__icon" aria-hidden="true"><svg class="ic"><use href="#ic-verify"/></svg></div>
    <div class="kyc-hero__body">
      <span class="status status--${st.chip}">${esc(st.chipLabel)}</span>
      <h2 id="kycHeroTitle" class="kyc-hero__title" tabindex="-1">${esc(st.title)}</h2>
      <p class="kyc-hero__lead">${esc(lead)}</p>
      ${actions ? `<div class="kyc-hero__actions">${actions}</div>` : ''}
    </div>
  </section>`;
}

function kycStatePanel(st) {
  if (kycPaused(st)) return kycPausedPanel();
  if (st.key === 'VERIFIED')  return kycVerifiedPanel();
  if (st.key === 'SUBMITTED') return kycContinuePanel();
  if (st.key === 'MANUAL_REVIEW') return kycReviewPanel();
  if (st.key === 'REJECTED')  return kycFormPanel(true);
  if (st.key === 'PENDING')   return kycFormPanel(false);
  return kycUnknownPanel();
}

function kycFormPanel(rejected) {
  const maxDate = new Date().toISOString().slice(0, 10);
  return `<section class="kyc-panel" aria-labelledby="kycFormTitle">
    ${rejected ? `<div class="kyc-reject"><strong>We could not verify your identity.</strong><p>We could not verify the submitted information. Review your details and try again, or contact support.</p></div>` : ''}
    <h3 id="kycFormTitle">${rejected ? 'Try verification again' : 'Confirm your details'}</h3>
    <p class="hint-muted">We use your date of birth and the legal name on your account to confirm your identity. We never display these back to you in full.</p>
    <form id="kycForm" onsubmit="submitKyc(event)" novalidate>
      <div class="field">
        <label for="kDob">Date of birth</label>
        <input id="kDob" type="date" class="input" autocomplete="bday" max="${maxDate}" aria-describedby="kDobHelp kDobErr" required>
        <p id="kDobHelp" class="field-help">You must be at least 18 to verify.</p>
        <p id="kDobErr" class="err" style="display:none" role="alert"></p>
      </div>
      <p class="kyc-errsum err" id="kycErr" tabindex="-1" role="alert" style="display:none"></p>
      <button type="submit" class="btn btn-primary" id="kBtn">${rejected ? 'Resubmit for verification' : 'Submit for verification'}</button>
    </form>
    ${kycWhatNextPanel()}
  </section>`;
}

function kycContinuePanel() {
  return `<section class="kyc-panel" aria-labelledby="kycContinueTitle">
    <h3 id="kycContinueTitle">Finish your ID check</h3>
    <p>If you closed the check before the end, continue where you left off. If you finished it, there is nothing more to do: your status changes here once there is a decision.</p>
    <p class="kyc-errsum err" id="kycErr" tabindex="-1" role="alert" style="display:none"></p>
    <div class="kyc-panel__actions">
      <button type="button" class="btn btn-primary" id="kBtn" onclick="continueKyc()">Continue my ID check</button>
    </div>
  </section>`;
}

// The member taps this link themselves: a window opened after a request is blocked by
// browsers. A new tab keeps this page, so the status can refresh when they come back.
function kycLinkPanel(url) {
  return `<section class="kyc-panel" aria-labelledby="kycLinkTitle">
    <h3 id="kycLinkTitle">One step left: your ID check</h3>
    <p>It opens in a new tab, on the page of Persona, the company that checks IDs for us. Come back here when you're done.</p>
    <div class="kyc-panel__actions">
      <a class="btn btn-primary" id="kycLink" href="${esc(url)}" target="_blank" rel="noopener noreferrer" onclick="kycLinkOpened()">Open my ID check</a>
    </div>
    <p class="hint-muted">The link works once. If it has expired, come back to this page and continue from here.</p>
  </section>`;
}

function kycWaitPanel() {
  return `<section class="kyc-panel" aria-labelledby="kycWaitTitle">
    <h3 id="kycWaitTitle">Nothing more to do right now</h3>
    <p>We have your ID check and are waiting for the decision. Your status changes here once there is one.</p>
  </section>`;
}

function kycPausedPanel() {
  return `<section class="kyc-panel" aria-labelledby="kycPausedTitle">
    <h3 id="kycPausedTitle">ID checks are paused</h3>
    <p>You can't start or continue an ID check right now. There is nothing you need to do: come back to this page later.</p>
    <p class="hint-muted">You can keep exploring circles in the meantime.</p>
  </section>`;
}

function kycReviewPanel() {
  return `<section class="kyc-panel" aria-labelledby="kycReviewTitle">
    <h3 id="kycReviewTitle">Your ID check is under review</h3>
    <p>A person is looking at it. Your status changes here once there is a decision.</p>
    <ul class="kyc-meanwhile">
      <li>You don't need to send anything again.</li>
      <li>You can keep exploring circles while you wait.</li>
    </ul>
  </section>`;
}

function kycVerifiedPanel() {
  return `<section class="kyc-panel" aria-labelledby="kycVerifiedTitle">
    <h3 id="kycVerifiedTitle">You're verified</h3>
    <p>Your identity has been verified. Identity verification is one step — connecting and verifying a bank account is separate and may still be needed before you can contribute.</p>
    <div class="kyc-links">
      <button type="button" class="btn btn-ghost" onclick="nav('bank')">Bank &amp; payment methods</button>
      <button type="button" class="btn btn-ghost" onclick="nav('payments')">Payments</button>
      <button type="button" class="btn btn-ghost" onclick="nav('groups')">Circles</button>
    </div>
  </section>`;
}

function kycUnknownPanel() {
  return `<section class="kyc-panel" aria-labelledby="kycUnknownTitle">
    <h3 id="kycUnknownTitle">Status unavailable</h3>
    <p class="hint-muted">We couldn't load your verification status right now — please try again in a moment.</p>
    <button type="button" class="btn btn-primary" onclick="loadKYC(true)">Retry</button>
  </section>`;
}

function kycWhatNextPanel() {
  return `<div class="kyc-next">
    <h4>What happens next</h4>
    <ol class="kyc-steps">
      <li>Enter your date of birth.</li>
      <li>If we ask for a photo ID check, open the link we show you and follow the steps.</li>
      <li>Your status updates here — no need to check your email.</li>
    </ol>
  </div>`;
}

function kycWhyPanel() {
  return `<div class="side-card">
    <h3>Why we verify</h3>
    <ul class="kyc-why">
      <li>Confirm you own this account.</li>
      <li>Help reduce fraud across circles.</li>
      <li>Meet requirements for eligible payment features.</li>
    </ul>
  </div>`;
}

function kycPrivacyPanel() {
  return `<div class="side-card">
    <h3>Your privacy</h3>
    <ul class="kyc-why">
      <li>We ask for your date of birth; your legal name comes from your account.</li>
      <li>We never display sensitive details back to you in full.</li>
      <li>Identity checks may be handled by a verification provider.</li>
    </ul>
    <p class="hint-muted" style="margin-top:.6rem">Questions about your data? <button type="button" class="link-btn" onclick="nav('notifications')">Contact support</button>.</p>
  </div>`;
}

function kycHelpPanel() {
  return `<div class="side-card">
    <h3>Need help?</h3>
    <p class="hint-muted">Having trouble verifying? We can help you get unblocked.</p>
    <button type="button" class="btn btn-ghost btn--sm" onclick="nav('notifications')">Get support</button>
  </div>`;
}

function kycSkeleton() {
  return `<div class="kyc-grid"><div class="kyc-main">
    <section class="kyc-hero"><div class="kyc-hero__icon"></div><div class="kyc-hero__body" style="flex:1"><span class="sk sk-line" style="width:30%"></span><span class="sk sk-line" style="width:55%;height:1.6rem;margin-top:.4rem"></span><span class="sk sk-line" style="width:80%;margin-top:.4rem"></span></div></section>
    <section class="kyc-panel"><span class="sk sk-line" style="width:40%"></span><span class="sk sk-block" style="margin-top:.6rem"></span></section>
  </div><aside class="kyc-side"><div class="side-card"><span class="sk sk-line" style="width:50%"></span><span class="sk sk-block" style="margin-top:.6rem"></span></div></aside></div>`;
}

function kycFocusForm() {
  const inp = document.getElementById('kDob');
  if (!inp) return;
  const reduce = matchMedia('(prefers-reduced-motion: reduce)').matches;
  inp.scrollIntoView({ behavior: reduce ? 'auto' : 'smooth', block: 'center' });
  setTimeout(() => inp.focus(), reduce ? 0 : 180);
}

function validateDob(dob) {
  if (!dob) return 'Enter your date of birth.';
  const d = new Date(dob);
  if (isNaN(d.getTime())) return 'Enter a valid date.';
  const today = new Date(); today.setHours(0, 0, 0, 0);
  if (d > today) return 'Date of birth cannot be in the future.';
  const age = (today - d) / (365.25 * 24 * 3600 * 1000);
  if (age < 18) return 'You must be at least 18 to verify your identity.';
  if (age > 120) return 'Enter a valid date of birth.';
  return null;
}

// Map to a safe, generic message — never surface raw provider/vendor payloads.
function kycSafeError(ex) {
  const m = (ex && ex.message) ? String(ex.message) : '';
  if (/already verified/i.test(m)) return 'Your identity is already verified.';
  if (/temporarily unavailable/i.test(m)) return 'ID checks are not available right now. Nothing was lost: please try again later.';
  return "We couldn't start your ID check. Please check your details and try again, or contact support.";
}

async function submitKyc(e) {
  if (e && e.preventDefault) e.preventDefault();
  if (!featureOn('id_checks') || SolGuard.isLocked('kyc:submit')) return;
  const dobEl = document.getElementById('kDob');
  const dobErr = document.getElementById('kDobErr');
  const errSum = document.getElementById('kycErr');
  if (dobErr) dobErr.style.display = 'none';
  if (errSum) errSum.style.display = 'none';
  const dob = dobEl ? dobEl.value : '';
  const invalid = validateDob(dob);
  if (invalid) { if (dobErr) { dobErr.textContent = invalid; dobErr.style.display = 'block'; } if (dobEl) dobEl.focus(); return; }
  SolGuard.acquire('kyc:submit');   // sync validation above returned already if in-flight; acquire after it (no stuck lock on invalid DOB)
  const btn = document.getElementById('kBtn');
  const label = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = 'Submitting…'; }
  try {
    // Only date_of_birth is sent — the sole field the provider actually uses.
    // Not persisted to storage, not logged, not echoed back after submission.
    const resp = await api('/kyc/submit', { method: 'POST', body: JSON.stringify({ date_of_birth: dob }) });
    await kycShowAnswer(resp);
  } catch (ex) {
    const msg = kycSafeError(ex);
    if (/already verified/i.test((ex && ex.message) || '')) { SolGuard.release('kyc:submit'); loadKYC(); return; }
    if (errSum) { errSum.textContent = msg; errSum.style.display = 'block'; if (errSum.focus) errSum.focus(); }
    if (btn) { btn.disabled = false; btn.textContent = label || 'Submit for verification'; }   // DOB preserved for retry
    SolGuard.release('kyc:submit');
  }
}

// Render exactly what the backend answered to a submit, never an optimistic guess.
async function kycShowAnswer(resp) {
  let status = (resp && typeof resp.kyc_status === 'string') ? resp.kyc_status : null;   // backend truth only
  if (status) { me = me || {}; me.kyc_status = status; }
  else {
    // POST accepted but status unreadable — try one refresh, else honest fallback.
    try { const m = await api('/auth/me'); if (m && m.kyc_status) { me = m; status = m.kyc_status; } } catch (_) {}
  }
  SolGuard.release('kyc:submit');
  if (!status) { renderKycSubmittedFallback(); return; }   // never PENDING, never VERIFIED
  const st = normalizeKycState(status);
  let panel, said = st.key === 'VERIFIED' ? 'Identity verified.' : st.title;
  // A server that sends no verification_url at all is an older one: keep the state's own panel.
  if (st.key === 'SUBMITTED' && resp && 'verification_url' in resp) {
    const url = kycSafeLink(resp.verification_url);
    if (url) { panel = kycLinkPanel(url); said = 'Your ID check is ready to open.'; }
    else if (!resp.verification_url) { panel = kycWaitPanel(); said = 'Waiting for the decision.'; }
  }
  kycAnnounce(said);
  const cEl = document.getElementById('kycContent');
  if (cEl) { cEl.innerHTML = renderKyc(st, panel); kycLandFocus(); }   // form + entered DOB removed — never echoed back
}

// Only the provider's own https pages: this is where a member shows their ID.
function kycSafeLink(raw) {
  try {
    const u = new URL(raw);
    return u.protocol === 'https:' && !u.username && /(^|\.)withpersona\.com$/.test(u.hostname) ? u.href : null;
  } catch (_) { return null; }
}

// A fresh link to the check already started. No date of birth: the check has it.
async function continueKyc() {
  if (!featureOn('id_checks') || SolGuard.isLocked('kyc:submit')) return;
  SolGuard.acquire('kyc:submit');
  const btn = document.getElementById('kBtn');
  const errSum = document.getElementById('kycErr');
  if (errSum) errSum.style.display = 'none';
  if (btn) { btn.disabled = true; btn.textContent = 'Opening…'; }
  try {
    await kycShowAnswer(await api('/kyc/submit', { method: 'POST', body: '{}' }));
  } catch (ex) {
    SolGuard.release('kyc:submit');
    if (/already verified/i.test((ex && ex.message) || '')) { loadKYC(); return; }
    if (errSum) { errSum.textContent = kycSafeError(ex); errSum.style.display = 'block'; if (errSum.focus) errSum.focus(); }
    if (btn) { btn.disabled = false; btn.textContent = 'Continue my ID check'; }
  }
}

// The link works once: when the member comes back to this tab after opening it, show
// their status again in its place.
let _kycLinkOpen = false;
function kycLinkOpened() { _kycLinkOpen = true; }
document.addEventListener('visibilitychange', () => {
  if (document.hidden || !_kycLinkOpen) return;
  _kycLinkOpen = false;
  loadKYC();
});

// POST succeeded but the status couldn't be read — honest interim state (not PENDING, not VERIFIED).
function renderKycSubmittedFallback() {
  const el = document.getElementById('kycContent');
  if (!el) return;
  el.innerHTML = `<div class="kyc-grid"><div class="kyc-main">
    <section class="kyc-panel" aria-labelledby="kycFbTitle">
      <span class="status status--active">Submitted</span>
      <h2 id="kycFbTitle" class="kyc-fb-title" tabindex="-1">Submission received</h2>
      <p>Your information was submitted. Your verification status is temporarily unavailable — refresh in a moment to see the latest.</p>
      <button type="button" class="btn btn-ghost" onclick="loadKYC(true)">Refresh status</button>
    </section></div>
    <aside class="kyc-side">${kycWhyPanel()}${kycPrivacyPanel()}${kycHelpPanel()}</aside></div>`;
  kycAnnounce('Submission received. Status temporarily unavailable.');
  kycLandFocus();
}
