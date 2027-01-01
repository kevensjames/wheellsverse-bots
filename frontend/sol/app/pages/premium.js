// SOL member app — pages/premium.js
// Classic script (shared global scope); loaded in order by app.html. Part of the
// buildless multi-file split (Phase 2). See docs / sol-refactor memory.

// ── Membership ──────────────────────────────────────────────────────────────────
// MySol has ONE plan: $14 a month. This page is where a member starts, sees and
// cancels it (see "The $14 membership" below). Until the API says checkout is open,
// it sells nothing.
// The old $14.99 SOL Premium plan is no longer offered; a member who still holds
// it keeps the full view below to see it, get help and cancel it.
// ═══ SOL Premium — subscription & billing-management center ═══════════════════
// Canonical subscription-state model from the REAL backend /subscriptions/me:
//   is_premium (authoritative), status (INCOMPLETE|ACTIVE|PAST_DUE|CANCELED|
//   TRIALING|null), cancel_at_period_end, current_period_end, price_cents.
// Premium state is ALWAYS backend truth — checkout creation, the Stripe redirect,
// the browser return, and any local flag are NEVER treated as activation. The
// responses also carry provider_customer_id / provider_subscription_id / invoice
// provider ids: those are NEVER rendered. There is no resume endpoint, so no
// resume/keep control is fabricated. price comes from backend price_cents only.
const SUB_STATE = {
  ACTIVE:           { key:'ACTIVE',           chip:'active',    label:'Active' },
  CANCEL_SCHEDULED: { key:'CANCEL_SCHEDULED', chip:'warning',   label:'Cancellation scheduled' },
  PAST_DUE:         { key:'PAST_DUE',         chip:'overdue',   label:'Billing action required' },
  INACTIVE:         { key:'INACTIVE',         chip:'pending',   label:'Not subscribed' },
  CANCELLED:        { key:'CANCELLED',        chip:'cancelled', label:'Ended' },
  UNKNOWN:          { key:'UNKNOWN',          chip:'pending',   label:'Status unavailable' },
};
function normalizeSubscriptionState(s) {
  if (!s || typeof s !== 'object') return SUB_STATE.UNKNOWN;
  const status = String(s.status || '').toUpperCase();
  const premium = s.is_premium === true;
  if (status === 'PAST_DUE') return SUB_STATE.PAST_DUE;                 // billing attention first
  if (premium) return s.cancel_at_period_end === true ? SUB_STATE.CANCEL_SCHEDULED : SUB_STATE.ACTIVE;
  if (status === 'CANCELED') return SUB_STATE.CANCELLED;
  return SUB_STATE.INACTIVE;                                            // null/free/INCOMPLETE → inactive (never premium)
}
// Stripe invoice status — deliberately SEPARATE from circle-contribution settlement.
const INV_STATUS = { PAID: { label:'Paid', chip:'verified' }, OPEN: { label:'Pending', chip:'pending' }, FAILED: { label:'Failed', chip:'failed' } };
function normalizeInvoiceStatus(raw) { return INV_STATUS[String(raw || '').toUpperCase()] || { label:'Status unavailable', chip:'pending' }; }

function premiumAnnounce(msg) { const el = document.getElementById('premiumLiveStatus'); if (el) { el.textContent = ''; el.textContent = msg; } }
function premDate(s) { return fmtDate(s) || null; }   // canonical "Jul 19, 2026" via the shared formatter
function premPrice(cents) { return (typeof cents === 'number' && isFinite(cents)) ? fmt$(cents) : null; }
function premShowInlineError(msg) { const e = document.getElementById('premActionErr'); if (e) { e.textContent = msg; e.style.display = 'block'; } }

let premiumState = { sub: null, subOk: false, invoices: [], invOk: false, plan: null };

async function loadPremium(userInitiated) {
  const el = document.getElementById('premiumContent');
  if (!el) return;
  // Return from Stripe Checkout (?premium=success|cancel) — NEVER treated as activation; poll backend truth.
  const ret = new URLSearchParams(location.search).get('premium');
  // During the poll show a NEUTRAL pending note — never assert "Payment received" before backend truth.
  let note = '';
  if (ret === 'success') note = `<div class="prem-note" role="status">Confirming your payment — this can take a moment…</div>`;
  else if (ret === 'cancel') note = `<div class="prem-note" role="status">Checkout canceled — no charge was made.</div>`;
  el.innerHTML = note + premiumSkeleton();
  if (ret === 'success') {
    for (let i = 0; i < 3; i++) { try { const s = await api('/subscriptions/me'); if (s && s.is_premium) break; } catch (_) {} await new Promise(r => setTimeout(r, 1500)); }
  }
  const planRet = new URLSearchParams(location.search).get('participation');   // back from paying the $14 plan
  if (ret || planRet) history.replaceState(null, '', location.pathname);   // don't re-trigger on refresh

  const [subRes, invRes, planRes] = await Promise.allSettled([ api('/subscriptions/me'), api('/subscriptions/invoices'), api('/participation/me') ]);
  premiumState.plan = planRes.status === 'fulfilled' ? planRes.value : null;
  premiumState.subOk = subRes.status === 'fulfilled' && subRes.value && typeof subRes.value === 'object';
  premiumState.sub = premiumState.subOk ? subRes.value : null;
  premiumState.invOk = invRes.status === 'fulfilled' && Array.isArray(invRes.value);
  premiumState.invoices = premiumState.invOk ? invRes.value : [];

  const st = premiumState.subOk ? normalizeSubscriptionState(premiumState.sub) : SUB_STATE.UNKNOWN;
  // Recompute the return note from BACKEND TRUTH — only claim "Payment received" when the backend confirms premium.
  const premiumNow = st.key === 'ACTIVE' || st.key === 'CANCEL_SCHEDULED' || st.key === 'PAST_DUE';
  let finalNote = '';
  if (ret === 'success') finalNote = premiumNow
    ? `<div class="prem-note prem-note--ok" role="status">Payment received — your membership is active.</div>`
    : `<div class="prem-note" role="status">We're still confirming your payment. This can take a moment — refresh in a bit.</div>`;
  else if (ret === 'cancel') finalNote = `<div class="prem-note" role="status">Checkout canceled — no charge was made.</div>`;
  if (planRet === 'cancel') finalNote = `<div class="prem-note" role="status">You left the payment page before paying.</div>`;
  if (planRet === 'success') _planWait = PLAN_CHECKS;
  el.innerHTML = finalNote + renderPremium(st, premiumState.sub);
  planKeepChecking();
  if (userInitiated) { const h2 = document.getElementById('premHeroTitle'); premiumAnnounce((h2 && h2.textContent) || st.label); const h = document.getElementById('premHeroTitle'); if (h) h.focus(); }
}

function renderPremium(st, s) {
  // Only someone who still holds the old plan sees its billing controls. An unknown
  // status shows them the refresh button, never "you have no plan".
  const holdsOldPlan = st.key === 'ACTIVE' || st.key === 'CANCEL_SCHEDULED' || st.key === 'PAST_DUE';
  const hasPlan = !!premiumState.plan && String(premiumState.plan.status || 'NONE').toUpperCase() !== 'NONE';
  if (!holdsOldPlan && (st.key !== 'UNKNOWN' || hasPlan)) return renderMembership();
  return `<div class="prem-grid">
    <div class="prem-main">
      ${holdsOldPlan && hasPlan ? planHero(planView(premiumState.plan), 'planHeroTitle') : ''}
      ${premiumHero(st, s)}
      ${billingSummary(st, s)}
      ${holdsOldPlan ? manageSection(st, s) : ''}
      ${billingHistorySection()}
    </div>
    <aside class="prem-side">
      ${holdsOldPlan ? disclosuresCard(s) : ''}
      ${onePlanCard()}
    </aside>
  </div>`;
}

// ═══ The $14 membership ("participation" in the API) ══════════════════════════
// One screen to start, see and cancel it. Everything shown comes from
// /participation/me: no date, access or outcome is worked out here, and coming back
// from Stripe is never treated as having paid. A checkout is offered only when the
// API says it is open AND quotes exactly $14.
const PLAN_CENTS = 1400;
const PLAN_CHECKS = 10, PLAN_CHECK_MS = 3000;   // how long to keep asking after paying
let _planWait = 0;                              // checks left; 0 = not waiting
let _planTimer = null;

// What the member sees for what the server said: { key, chip, label, title, lead, buttons }.
function planView(p) {
  const v = (key, chip, label, title, lead, buttons = []) => ({ key, chip, label, title, lead, buttons });
  if (!p || typeof p !== 'object') {
    return v('UNKNOWN', 'pending', 'Status unavailable', 'Status unavailable', "We couldn't load your membership right now.", ['refresh']);
  }
  const status = String(p.status || 'NONE').toUpperCase();
  const open = p.checkout_open === true && p.price_cents === PLAN_CENTS;
  const until = premDate(p.current_period_end), price = planPrice(p.price_cents);

  if (status === 'ACTIVE' || status === 'TRIALING') {
    if (p.cancel_at_period_end === true) {
      return v('ENDING', 'warning', 'Set to end', until ? `Your membership ends on ${until}.` : 'Your membership is set to end.',
        `You won't be charged again.${p.can_undo_cancel === true ? '' : ' You can start again after that.'}`, p.can_undo_cancel === true ? ['resume'] : []);
    }
    const first = status === 'TRIALING' && premDate(p.trial_end);
    const next = first || until;
    return v('ACTIVE', 'active', 'Active', 'Your membership is on.',
      next ? `Your ${first ? 'first' : 'next'} ${price} payment is on ${next}.` : 'It repeats every month until you cancel.', ['cancel']);
  }
  if (status === 'PAST_DUE') {
    // Access still on: pay the bill. Access off: starting again stops the old bill first.
    return p.can_join === true
      ? v('PAST_DUE', 'overdue', 'Payment needed', "Your last payment didn't go through.",
        'You can pay it now with any card. The card used next month may not change.', ['pay', 'cancel'])
      : v('PAUSED', 'overdue', 'Payment needed', "Your last payment didn't go through.",
        'Your membership is paused. Starting again replaces the old payment, so you only pay once.', open ? ['again', 'cancel'] : ['cancel']);
  }
  if (status === 'INCOMPLETE' && p.cancel_at_period_end === true) {
    return v('CANCELLED_EARLY', 'cancelled', 'Cancelled', 'You cancelled before your payment was confirmed.',
      "If it still goes through, it won't repeat.", open ? ['start'] : []);
  }
  if (status === 'INCOMPLETE') {
    if (_planWait > 0) {
      return v('CONFIRMING', 'pending', 'Confirming', 'Your payment is being confirmed.',
        'This can take a minute. Your membership starts as soon as it is done.', ['refresh', 'cancel']);
    }
    return v('UNFINISHED', 'pending', 'Not finished', "Your payment isn't finished yet.",
      'If you already paid, check again in a minute.', open ? ['continue', 'refresh', 'cancel'] : ['refresh', 'cancel']);
  }
  if (status === 'CANCELED') {
    return v('ENDED', 'cancelled', 'Ended', 'Your membership has ended.',
      open ? `Starting again costs ${price} a month until you cancel.` : 'Nobody is charged right now.', open ? ['again'] : []);
  }
  if (status !== 'NONE') {
    return v('UNKNOWN', 'pending', 'Status unavailable', 'Status unavailable', "We couldn't load your membership right now.", ['refresh']);
  }
  if (!open) {
    return v('NOT_OPEN', 'active', 'Nobody is charged during the beta', '$14 a month',
      "It starts when you join your first circle. You'll see the price and agree to it before your first payment.", ['circles']);
  }
  return v('NONE', 'pending', 'Not started', 'MySol costs $14 a month.', 'It repeats every month until you cancel.', ['start']);
}
// "$14", or "$14.50" if the server ever says so. The amount is always the server's.
function planPrice(cents) { const t = premPrice(cents); return t ? t.replace(/\.00$/, '') : 'monthly'; }

const PLAN_BUTTONS = {
  start:     ['btn-primary', 'Start membership', 'startMembership(this)'],
  continue:  ['btn-primary', 'Continue to payment', 'startMembership(this)'],
  again:     ['btn-primary', 'Start again', 'startMembership(this)'],
  pay:       ['btn-primary', 'Pay now', 'payMembershipBill(this)'],
  resume:    ['btn-primary', 'Keep my membership', 'resumeMembership(this)'],
  cancel:    ['btn-ghost', 'Cancel membership', 'openPlanCancel()'],
  refresh:   ['btn-ghost', 'Check again', 'loadPremium(true)'],
  circles:   ['btn-primary', 'Go to your circles', "nav('groups')"],
};
function planHero(view, titleId) {
  const buttons = view.buttons.map(b => { const [cls, text, run] = PLAN_BUTTONS[b]; return `<button type="button" class="btn ${cls}" onclick="${run}">${text}</button>`; }).join('');
  return `<section class="prem-hero${view.key === 'NOT_OPEN' ? '' : ` prem-hero--${view.chip}`}" data-plan-state="${view.key}" aria-labelledby="${titleId}">
        <div class="prem-hero__icon" aria-hidden="true"><svg class="ic"><use href="#ic-circles"/></svg></div>
        <div class="prem-hero__body">
          <span class="status status--${view.chip}">${esc(view.label)}</span>
          <h2 id="${titleId}" class="prem-hero__title" tabindex="-1">${esc(view.title)}</h2>
          <p class="prem-hero__lead">${esc(view.lead)}</p>
          <div class="prem-hero__actions">${buttons}</div>
          <p class="err" id="planActionErr" role="alert" style="display:none"></p>
        </div>
      </section>`;
}
function renderMembership() {
  const history = premiumState.invoices.length || !premiumState.invOk ? billingHistorySection() : '';
  return `<div class="prem-grid">
    <div class="prem-main">
      ${planHero(planView(premiumState.plan), 'premHeroTitle')}
      ${history}
    </div>
    <aside class="prem-side">${onePlanCard()}</aside>
  </div>`;
}

// After paying, Stripe tells the server, and the server tells us. Keep asking for a
// short while, then leave the member a "Check again" button.
function planKeepChecking() {
  clearTimeout(_planTimer);
  const view = planView(premiumState.plan);
  if (view.key !== 'CONFIRMING' && view.key !== 'UNKNOWN') _planWait = 0;   // it's settled
  if (_planWait <= 0) return;
  _planTimer = setTimeout(async () => {
    const page = document.getElementById('page-premium');
    if (!page || !page.classList.contains('active')) { _planWait = 0; return; }   // they moved on
    let fresh = null;
    try { fresh = await api('/participation/me'); } catch (e) { if (_aborted(e)) { _planWait = 0; return; } }
    if (SolDialog.isOpen('planCancelDialog') || SolGuard.isLocked('participation:cancel')) { planKeepChecking(); return; }   // never redraw under an open question
    _planWait--;
    if (fresh) premiumState.plan = fresh;
    const now = planView(premiumState.plan);
    if (now.key === 'CONFIRMING') { planKeepChecking(); return; }
    premiumAnnounce(`${now.title} ${now.lead}`);
    await loadPremium();
  }, PLAN_CHECK_MS);
}

function planError(msg) { const e = document.getElementById('planActionErr'); if (e) { e.textContent = msg; e.style.display = 'block'; } premiumAnnounce(msg); }

// Hand the member to a page hosted by Stripe. The server's own error text is never
// shown: an older server names its settings in it.
async function goToStripe(btn, path, field, failed) {
  if (!SolGuard.acquire('participation:checkout')) return;
  const label = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = 'Opening Stripe…'; }
  try {
    const url = safeUrl((await api(path, { method: 'POST' }) || {})[field]);
    if (!url) throw new Error('no address');
    window.location.href = url;   // leaves the lock on, so a second press can't open a second page
  } catch (e) {
    SolGuard.release('participation:checkout');
    if (btn) { btn.disabled = false; btn.textContent = label; }
    if (e && (e.status === 409 || e.status === 404)) { await loadPremium(true); return; }   // the server knows something newer: show it
    planError(e && e.status === 403 ? "Membership payments aren't open yet." : failed);
  }
}
function startMembership(btn) {
  const p = premiumState.plan;
  if (!p || p.checkout_open !== true || p.price_cents !== PLAN_CENTS) return;
  return goToStripe(btn, '/participation/checkout', 'checkout_url', "We couldn't open the payment page. Please try again in a few minutes.");
}
function payMembershipBill(btn) {
  return goToStripe(btn, '/participation/pay', 'payment_url', "We couldn't open the payment page. Please try again in a few minutes.");
}
// Back from Stripe with the browser's Back button: the page is restored as it was
// left, with the button still saying "Opening Stripe…".
window.addEventListener('pageshow', (e) => {
  if (e.persisted && SolGuard.isLocked('participation:checkout')) { SolGuard.release('participation:checkout'); loadPremium(); }
});

async function resumeMembership(btn) {
  if (!SolGuard.acquire('participation:resume')) return;
  if (btn) btn.disabled = true;
  try {
    await api('/participation/resume', { method: 'POST' });
    await loadPremium(true);   // the next payment date comes from the server
  } catch (e) {
    if (btn) btn.disabled = false;
    if (e && (e.status === 404 || e.status === 403)) await loadPremium(true);
    else planError("We couldn't keep your membership, so it is still set to end. Please try again in a few minutes.");
  } finally { SolGuard.release('participation:resume'); }
}

// Cancel: one press, one question.
function openPlanCancel() {
  const p = premiumState.plan || {}, key = planView(p).key, until = premDate(p.current_period_end);
  document.getElementById('planCancelBody').textContent =
    key === 'ACTIVE' ? `Your membership stays on until ${until || "the end of the month you paid for"}. Then it ends, and you won't be charged again.`
    : key === 'PAST_DUE' || key === 'PAUSED' ? "Your membership ends now. We won't try the failed payment again."
    : "If you have paid, your membership lasts for the month you paid for and doesn't repeat. If you haven't, the payment page is closed.";
  document.getElementById('planCancelErr').style.display = 'none';
  const btn = document.getElementById('planCancelConfirm'); btn.disabled = false; btn.textContent = 'Cancel membership';
  SolDialog.open('planCancelDialog', { opener: document.activeElement, initialFocus: '.btn-ghost', canClose: () => !SolGuard.isLocked('participation:cancel') });
}
function closePlanCancel() { if (!SolGuard.isLocked('participation:cancel')) SolDialog.close('planCancelDialog'); }
async function confirmPlanCancel() {
  if (!SolGuard.acquire('participation:cancel')) return;
  const btn = document.getElementById('planCancelConfirm'); btn.disabled = true; btn.textContent = 'Cancelling…';
  const keep = document.querySelector('#planCancelDialog .btn-ghost'); if (keep) keep.disabled = true;
  try {
    await api('/participation/cancel', { method: 'POST' });
    SolDialog.close('planCancelDialog', { restoreFocus: false });
    _planWait = 0;
    await loadPremium(true);   // show what the server now says, never assume
  } catch (e) {
    const err = document.getElementById('planCancelErr');
    err.textContent = "We couldn't cancel your membership, so it is still on. Please try again in a few minutes.";
    err.style.display = 'block';
    btn.disabled = false; btn.textContent = 'Cancel membership';
  } finally { if (keep) keep.disabled = false; SolGuard.release('participation:cancel'); }
}

function onePlanCard() {
  return `<div class="side-card">
    <h3>One plan</h3>
    <ul class="kyc-why">
      <li>Signing up and looking around are free.</li>
      <li>$14 a month for each member, whatever the size of the circle.</li>
      <li>MySol takes nothing from the pot.</li>
    </ul>
    <p class="hint-muted"><a class="link-btn" href="/sol/fees" target="_blank" rel="noopener">See the price page</a></p>
  </div>`;
}

function premiumHero(st, s) {
  const price = premPrice(s && s.price_cents);
  const priceStr = price ? `${price}/month` : 'Price unavailable';
  const end = premDate(s && s.current_period_end);
  let title, lead, actions = '';
  if (st.key === 'ACTIVE') {
    title = 'SOL Premium'; lead = `${priceStr}${end ? ` · renews on ${end}` : ''}`;
    actions = `<button type="button" class="btn btn-ghost" onclick="premScrollManage()">Manage membership</button>`;
  } else if (st.key === 'CANCEL_SCHEDULED') {
    title = 'SOL Premium'; lead = end ? `Active through ${end} — automatic renewal is off.` : 'Cancellation scheduled — automatic renewal is off.';
    actions = `<button type="button" class="btn btn-ghost" onclick="premScrollManage()">Manage membership</button>`;
  } else if (st.key === 'PAST_DUE') {
    title = 'Billing action required'; lead = `We couldn't process your latest payment.${end ? ` Premium access continues through ${end}.` : ''}`;
    actions = `<button type="button" class="btn btn-ghost" onclick="nav('notifications')">Get billing help</button>`;
  } else {
    title = 'Status unavailable'; lead = `We couldn't load your membership status right now.`;
    actions = `<button type="button" class="btn btn-primary" onclick="loadPremium(true)">Refresh status</button>`;
  }
  return `<section class="prem-hero prem-hero--${st.chip}" aria-labelledby="premHeroTitle">
    <div class="prem-hero__icon" aria-hidden="true"><svg class="ic"><use href="#ic-premium"/></svg></div>
    <div class="prem-hero__body">
      <span class="status status--${st.chip}">${esc(st.label)}</span>
      <h2 id="premHeroTitle" class="prem-hero__title" tabindex="-1">${esc(title)}</h2>
      <p class="prem-hero__lead">${esc(lead)}</p>
      <div class="prem-hero__actions">${actions}</div>
      <p class="err" id="premActionErr" role="alert" style="display:none"></p>
    </div>
  </section>`;
}

function premSum(label, val, chip) {
  const inner = chip ? `<span class="status status--${chip}">${esc(val)}</span>` : `<span class="tnum">${esc(val)}</span>`;
  return `<div class="sum-card"><div class="sum-label">${esc(label)}</div><div class="sum-val">${inner}</div></div>`;
}
function billingSummary(st, s) {
  const price = premPrice(s && s.price_cents);
  const end = premDate(s && s.current_period_end);
  let dateLabel = 'Next billing', dateVal = '—';
  if (st.key === 'ACTIVE') { dateLabel = 'Renews on'; dateVal = end || 'Status unavailable'; }
  else if (st.key === 'CANCEL_SCHEDULED') { dateLabel = 'Active through'; dateVal = end || 'Status unavailable'; }
  else if (st.key === 'PAST_DUE') { dateLabel = 'Access through'; dateVal = end || 'Status unavailable'; }
  else if (st.key === 'CANCELLED') { dateLabel = 'Ended on'; dateVal = end || '—'; }
  else if (st.key === 'UNKNOWN') { dateVal = 'Status unavailable'; }
  let histVal = '—';
  if (!premiumState.invOk) histVal = 'Unavailable';
  else if (!premiumState.invoices.length) histVal = 'None yet';
  else histVal = `${premiumState.invoices.length} invoice${premiumState.invoices.length === 1 ? '' : 's'}`;
  return `<div class="dash-summary prem-summary" aria-label="Billing summary">
    ${premSum('Membership', st.label, st.chip)}
    ${premSum('Plan price', price ? `${price}/mo` : 'Price unavailable', null)}
    ${premSum(dateLabel, dateVal, null)}
    ${premSum('Billing history', histVal, null)}
  </div>`;
}

function manageSection(st, s) {
  const end = premDate(s && s.current_period_end);
  let body;
  if (st.key === 'ACTIVE') {
    body = `<p class="hint-muted">Your membership renews automatically${end ? ` on ${end}` : ''}. You can cancel anytime — you'll keep Premium through the end of the current billing period.</p>
      <button type="button" class="btn btn-danger prem-cancel-btn" onclick="openCancelDialog()">Cancel membership</button>`;
  } else if (st.key === 'CANCEL_SCHEDULED') {
    body = `<p class="hint-muted">Your membership is set to end${end ? ` on ${end}` : ' at the end of the current period'}. You'll keep Premium until then. To keep your membership, contact support before that date.</p>
      <button type="button" class="btn btn-ghost" onclick="nav('notifications')">Contact support</button>`;
  } else {
    body = `<p class="hint-muted">We couldn't process your most recent payment. To avoid losing Premium, contact support for help with your billing.</p>
      <button type="button" class="btn btn-ghost" onclick="nav('notifications')">Get billing help</button>`;
  }
  return `<section class="prem-panel prem-manage" id="premManage" aria-labelledby="premManageTitle"><h3 id="premManageTitle">Manage membership</h3>${body}</section>`;
}
function premScrollManage() { const m = document.getElementById('premManage'); if (m) { const reduce = matchMedia('(prefers-reduced-motion: reduce)').matches; m.scrollIntoView({ behavior: reduce ? 'auto' : 'smooth', block: 'start' }); } }

function billingHistorySection() {
  if (!premiumState.invOk) {
    return `<section class="prem-panel" aria-labelledby="premHistTitle"><h3 id="premHistTitle">Billing history</h3>
      <p class="prem-hist-err">We couldn't load your billing history. <button type="button" class="link-btn" onclick="loadPremium(true)">Retry</button></p></section>`;
  }
  if (!premiumState.invoices.length) {
    return `<section class="prem-panel" aria-labelledby="premHistTitle"><h3 id="premHistTitle">Billing history</h3>
      <p class="hint-muted">No billing history yet. Your invoices and receipts will appear here after your first payment.</p></section>`;
  }
  const rows = premiumState.invoices.map(inv => {
    const iv = normalizeInvoiceStatus(inv && inv.status);
    const date = premDate(inv && inv.created_at) || '—';
    const amt = (inv && typeof inv.amount_cents === 'number') ? fmt$(inv.amount_cents) : '—';
    const receipt = safeUrl(inv && inv.hosted_url);   // http(s) only; never render provider ids
    return `<tr>
      <td data-label="Date">${esc(date)}</td>
      <td data-label="Amount" class="tnum">${esc(amt)}</td>
      <td data-label="Plan">${inv && inv.amount_cents === PLAN_CENTS ? 'Membership' : 'SOL Premium'}</td>
      <td data-label="Status"><span class="status status--${iv.chip}">${esc(iv.label)}</span></td>
      <td data-label="Receipt" class="prem-receipt">${receipt ? `<a class="link-btn" href="${esc(receipt)}" target="_blank" rel="noopener noreferrer">Receipt</a>` : ''}</td>
    </tr>`;
  }).join('');
  return `<section class="prem-panel" aria-labelledby="premHistTitle"><h3 id="premHistTitle">Billing history</h3>
    <div class="table-wrap"><table class="prem-table"><thead><tr><th>Date</th><th>Amount</th><th>Plan</th><th>Status</th><th><span class="sr-only">Receipt</span></th></tr></thead><tbody>${rows}</tbody></table></div></section>`;
}

function disclosuresCard(s) {
  const price = premPrice(s && s.price_cents);
  return `<div class="side-card">
    <h3>Billing details</h3>
    <ul class="kyc-why">
      <li>${price ? `${price} per month` : 'A monthly price'}, billed automatically until you cancel.</li>
      <li>Cancel anytime — Premium stays active through the current billing period, then renewal stops.</li>
      <li>Your billing history and receipts stay available here.</li>
    </ul>
  </div>`;
}

function premiumSkeleton() {
  return `<div class="prem-grid"><div class="prem-main">
    <section class="prem-hero"><div class="prem-hero__icon"></div><div class="prem-hero__body" style="flex:1"><span class="sk sk-line" style="width:25%"></span><span class="sk sk-line" style="width:50%;height:1.6rem;margin-top:.4rem"></span><span class="sk sk-line" style="width:70%;margin-top:.4rem"></span></div></section>
    <div class="dash-summary">${Array.from({ length: 4 }).map(() => `<div class="sum-card"><span class="sk sk-line" style="width:55%"></span><span class="sk sk-line" style="width:40%;height:1.3rem;margin-top:.3rem"></span></div>`).join('')}</div>
    </div><aside class="prem-side"><div class="side-card"><span class="sk sk-line" style="width:50%"></span><span class="sk sk-block" style="margin-top:.6rem"></span></div></aside></div>`;
}

// ── Cancel membership — accessible dialog, backend-authoritative, no optimistic change ──
let _premCancel = { trigger: null };
function openCancelDialog() {
  _premCancel = { trigger: document.activeElement };
  const s = premiumState.sub || {};
  const end = premDate(s.current_period_end);
  const body = document.getElementById('premCancelBody');
  body.innerHTML = `<p>You're about to turn off automatic renewal for <strong>SOL Premium</strong>.</p>
    <ul class="bank-remove-list">
      <li>Your renewal stops — you won't be charged again.</li>
      <li>${end ? `You'll keep Premium through <strong>${esc(end)}</strong>.` : "You'll keep Premium through the end of the current billing period."}</li>
      <li>After that date, Premium access ends.</li>
      <li>Your billing history and receipts stay available.</li>
      <li>To undo this, contact support before it takes effect.</li>
    </ul>`;
  document.getElementById('premCancelErr').style.display = 'none';
  const btn = document.getElementById('premCancelConfirm'); btn.disabled = false; btn.textContent = 'Cancel membership';
  // canClose blocks Escape while the cancel request is in flight (preserved).
  SolDialog.open('premCancelDialog', { opener: _premCancel.trigger, initialFocus: '.btn-ghost', canClose: () => !SolGuard.isLocked('subscription:cancel'), onClose: () => { _premCancel = { trigger: null }; } });
}
function closeCancelDialog(skipRestore) {
  SolDialog.close('premCancelDialog', { restoreFocus: !skipRestore });
  _premCancel = { trigger: null };
}
async function confirmCancelPremium() {
  if (!SolGuard.acquire('subscription:cancel')) return;
  const btn = document.getElementById('premCancelConfirm'); btn.disabled = true; btn.textContent = 'Cancelling…';
  const keep = document.querySelector('#premCancelDialog .btn-ghost'); if (keep) keep.disabled = true;   // commit-until-resolved: no dismiss mid-flight
  try {
    await api('/subscriptions/cancel', { method: 'POST' });   // backend-authoritative; at-period-end default
    closeCancelDialog(true);
    premiumAnnounce('Renewal turned off. You keep Premium through the end of the current period.');
    await loadPremium();   // re-fetch backend truth — no optimistic cancellation
    const h = document.getElementById('premHeroTitle'); if (h) h.focus();
  } catch (e) {
    const err = document.getElementById('premCancelErr');
    err.textContent = "We couldn't cancel your membership. Please try again, or contact support.";
    err.style.display = 'block';
    btn.disabled = false; btn.textContent = 'Cancel membership';
    if (keep) keep.disabled = false;   // restore the dismiss path only after a failed attempt
  } finally { SolGuard.release('subscription:cancel'); }
}
// Legacy alias → accessible dialog.
function cancelPremium() { openCancelDialog(); }
