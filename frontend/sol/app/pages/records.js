// SOL member app — pages/records.js
// Classic script (shared global scope); loaded in order by app.html. Every
// top-level name starts with rec/_rec/REC_ (static-checks.mjs scans for clashes).
//
// Record-only circles (owner decisions 2026-11-30). Members pay each other
// OUTSIDE MYSOL; MYSOL keeps records only. Nothing on this page collects, holds,
// sends or promises money. Shown only behind SOL_FEATURES.record_only.
//   F1  a member reports a payment they made outside MYSOL;
//   F2  the organizer or the designated co-organizer confirms it. Nobody confirms
//       a record they made or one about themselves; the server decides and the
//       page shows its refusal in plain words (never hidden, never guessed);
//   F3  any member disputes the current amount, the organizer corrects it, a
//       confirmer confirms the correction; the history keeps every step with its
//       actor and time.
// Backend: GET/POST /groups/{id}/records... (the Sol API).
// The server is the authority: buttons shown here are UX only.
//
// Turns and due dates (pages/schedule.js) join this page only while
// SOL_FEATURES.record_schedules is on; `schedule` is null otherwise. Leaving the
// circle (pages/leave.js) joins it only while SOL_FEATURES.record_leave is on.
//
// Strings: English only. Kreyol and French versions need review by a fluent
// speaker before they are published; none are shipped here.

const REC_STR = {
  notice: 'Members pay each other outside MYSOL. MYSOL keeps these records only. It never collects, holds or sends money.',
  you: 'You are the {role} of this circle.',
  pick: 'Circle',
  noCircle: 'You are not in a record-only circle yet.',
  empty: 'No records yet. Report a payment you made outside MYSOL to start.',
  formTitle: 'Report a payment made outside MYSOL',
  formHint: 'This saves a record of what you paid outside MYSOL. It does not move any money.',
  amountLabel: 'Amount you paid ($)',
  forLabel: 'Paid by',
  forSelf: 'Me',
  submit: 'Save record',
  amountInvalid: 'Enter an amount like 50 or 50.25.',
  saved: 'Record saved.',
  confirm: 'Confirm', dispute: 'Dispute', correct: 'Correct',
  saveCorrection: 'Save correction', cancel: 'Cancel', newAmount: 'Corrected amount ($)',
  confirmed: 'Confirmed.', disputed: 'Dispute recorded.', corrected: 'Correction saved.',
  history: 'History',
  confirmHint: 'Only the organizer or the co-organizer can confirm.',
  needsIndependent: 'Still needs independent confirmation. Everyone who can confirm records in this circle recorded this amount or is the person it is about. It stays self-reported.',
  state: { SELF_REPORTED: 'Self-reported', CONFIRMED: 'Confirmed', DISPUTED: 'Disputed' },
  role: { ORGANIZER: 'organizer', CO_ORGANIZER: 'co-organizer', MEMBER: 'member', FORMER_MEMBER: 'former member' },
  coTitle: 'Co-organizer',
  coHint: 'A co-organizer can confirm records, including yours. Nobody confirms their own record.',
  coIs: 'Current co-organizer: {name}.',
  coNone: 'No co-organizer yet. Your own records stay self-reported until you choose one.',
  coChoose: 'Choose a member',
  coSet: 'Make co-organizer', coClear: 'Remove co-organizer',
  coSaved: 'Co-organizer updated.',
  line: {
    REPORT: '{actor} reported {amount}',
    DISPUTE: '{actor} disputed {amount}',
    CORRECTION: '{actor} corrected it to {amount}',
    CONFIRMATION: '{actor} confirmed {amount}',
  },
  errors: {
    cannot_confirm_own_record: 'You cannot confirm a payment you recorded or one that is about you. The other confirmer has to do it.',
    confirmer_required: 'Only the organizer or the co-organizer can confirm a record.',
    record_disputed: 'This amount is disputed. The organizer corrects it first.',
    already_confirmed: 'This amount is already confirmed.',
    already_disputed: 'This amount is already disputed.',
    record_version_changed: 'This record changed. The page now shows the latest version; check it and try again.',
    confirmed_record_must_be_disputed_first: 'A confirmed amount can only be corrected after someone disputes it.',
    organizer_required: 'Only the organizer can do this.',
    own_record_only: 'You can only record your own payment.',
    request_key_reused: 'This was already sent with different details. Please try again.',
    record_unavailable: 'This record is not available.',
    record_only_unavailable: 'Record-only circles are not available.',
    co_organizer_must_be_another_member: 'The co-organizer must be another member of this circle.',
    turn_required: 'This circle now has an agreed schedule. Choose the turn this payment was for.',
    turn_not_available: 'That turn is no longer in the schedule. The page now shows the latest one; choose a turn.',
    receiver_does_not_pay: 'The member whose turn it is does not pay in that turn.',
    not_in_schedule: 'This member is not part of that schedule.',
    no_schedule: 'This circle has no agreed schedule to stop.',
    needs_members: 'A schedule needs at least two members.',
    order_has_non_member: 'Only current members can have a turn. Reload the page and try again.',
    member_without_turn: 'Give every member a turn. Only someone whose turn was already confirmed can be left out.',
    schedule_changed: 'There is a newer schedule. The page now shows it; read it first.',
    members_changed: 'The members changed since this was proposed. The organizer has to propose a new schedule.',
    circle_closed: 'This circle is closed.',
    silent_rule_unavailable: 'This proposal counts only when every member agreed.',
    not_about_yourself: 'The other members decide this.',
    not_the_last_one: 'This works only while one last member has not agreed. The page now shows the latest; check it again.',
    too_few_to_go_on: 'At least three members have to agree to go on without someone.',
    too_early: 'This member still has time to answer.',
  },
  genericError: 'Something went wrong. Nothing was saved. Please try again.',
};

let _recGroups = [];          // record-only circles the member belongs to
let _recGroupId = null;       // the circle shown
let _recBook = null;          // last GET /groups/{id}/records
let _recSchedule = null;      // last GET /groups/{id}/schedule, or null (pages/schedule.js)
const _recKeys = new Map();   // pending write -> request key, so a retry replays

function recFill(tpl, vals) { return String(tpl).replace(/\{(\w+)\}/g, (_, k) => (k in vals ? vals[k] : '')); }

// Dollars typed by a member -> whole cents, or null. String arithmetic only: a
// float never touches an amount. Accepts "50", "50.5", "50.25", "$1,250.07".
function recParseCents(v) {
  if (v === null || v === undefined) return null;
  const s = String(v).trim().replace(/^\$/, '').replace(/,/g, '');
  if (!/^\d{1,14}(\.\d{1,2})?$/.test(s)) return null;
  const [whole, frac = ''] = s.split('.');
  const cents = Number(whole) * 100 + Number((frac + '00').slice(0, 2));
  return Number.isSafeInteger(cents) && cents > 0 ? cents : null;
}

// A fresh request key (A-Z a-z 0-9 _ -, at most 64): the server replays the same
// record when a write is retried with the same key and the same details.
function recNewKey() {
  const c = (typeof crypto !== 'undefined') ? crypto : null;
  if (c && typeof c.randomUUID === 'function') return c.randomUUID().replace(/-/g, '');
  const b = new Uint8Array(16);
  if (c && typeof c.getRandomValues === 'function') c.getRandomValues(b);
  else for (let i = 0; i < b.length; i++) b[i] = Math.floor(Math.random() * 256);
  return Array.from(b, x => x.toString(16).padStart(2, '0')).join('');
}

function _recKey(sig) {
  if (!_recKeys.has(sig)) _recKeys.set(sig, recNewKey());
  return _recKeys.get(sig);
}

// Which buttons an entry shows for this viewer (UX only; the server decides).
// Confirm stays visible on a confirmer's own record so the refusal is shown.
// receiverId: the member whose turn the payment was for, when they may confirm it.
function recActions(entry, viewer, receiverId) {
  const role = viewer && viewer.role;
  const state = entry && entry.state;
  return {
    confirm: (role === 'ORGANIZER' || role === 'CO_ORGANIZER' || (!!receiverId && viewer.user_id === receiverId)) && state === 'SELF_REPORTED',
    dispute: state !== 'DISPUTED',
    correct: role === 'ORGANIZER' && state !== 'CONFIRMED',
  };
}

// True when no confirmer is independent of the entry's current amount: the
// organizer and the co-organizer (when there is one) each recorded an amount of
// it (report or correction) or are the person it is about. The server applies the
// same rule; this only explains why nobody can confirm. No other role is invented.
// A receiver who may confirm (receiverId) counts as one more confirmer.
function recNeedsIndependent(entry, book, receiverId) {
  if (!entry || !book || entry.state !== 'SELF_REPORTED') return false;
  const excluded = new Set([entry.subject_id]);
  for (const e of entry.events || []) {
    if (e.kind === 'REPORT' || e.kind === 'CORRECTION') excluded.add(e.actor_id);
  }
  const confirmers = [book.organizer_id, book.co_organizer_id, receiverId].filter(Boolean);
  return confirmers.every(id => excluded.has(id));
}

function _recPerson(book, uid) {
  const p = (book && book.people || []).find(x => x.user_id === uid);
  return p ? p.display_name : 'Member';
}

function recWhen(iso) {
  const d = new Date(iso);
  if (isNaN(d.getTime())) return '';
  return d.toLocaleString('en-US', { month: 'short', day: 'numeric', year: 'numeric', hour: 'numeric', minute: '2-digit' });
}

// One history line, HTML-safe: "Ana disputed $50.00 · Nov 30, 2026, 12:00 PM".
function recEventLine(e, book) {
  const tpl = REC_STR.line[e.kind] || '{actor} {amount}';
  const text = recFill(tpl, { actor: esc(_recPerson(book, e.actor_id)), amount: esc(fmt$(e.amount_cents)) });
  return text + ' · ' + esc(recWhen(e.recorded_at));
}

// Plain words for a refused request. The server's code picks the text; an
// unknown code falls back to the server's own message.
function recErrorText(err) {
  const d = err && err.detail;
  if (d && typeof d === 'object') {
    if (d.error && REC_STR.errors[d.error]) return REC_STR.errors[d.error];
    if (typeof d.message === 'string' && d.message) return d.message;
  }
  if (typeof d === 'string' && d) return d;
  return (err && err.message) || REC_STR.genericError;
}

function _recChip(state) {
  const v = { SELF_REPORTED: 'pending', CONFIRMED: 'verified', DISPUTED: 'failed' }[state] || 'pending';
  const label = REC_STR.state[state] || state;
  return `<span class="status status--${v}" aria-label="Status: ${esc(label)}">${esc(label)}</span>`;
}

function _recEntryHtml(entry, book, schedule) {
  const receiver = schedule ? schReceiverConfirms(schedule, entry.root_id) : null;
  const a = recActions(entry, book.viewer, receiver);
  const ids = `data-root="${esc(entry.root_id)}" data-rev="${esc(entry.revision_id)}"`;
  const btn = (kind, cls, label) => `<button type="button" class="btn ${cls} btn-sm" data-rec-action="${kind}" ${ids}>${esc(label)}</button>`;
  const actions = [
    a.confirm ? btn('confirm', 'btn-primary', REC_STR.confirm) : '',
    a.dispute ? btn('dispute', 'btn-ghost', REC_STR.dispute) : '',
    a.correct ? btn('correct', 'btn-ghost', REC_STR.correct) : '',
  ].join('');
  const events = entry.events || [];
  return `<article class="rec-entry" data-rec-entry="${esc(entry.root_id)}">
    <div class="rec-entry__head">
      <span class="rec-entry__who">${esc(_recPerson(book, entry.subject_id))}</span>
      <span class="rec-entry__amt">${esc(fmt$(entry.amount_cents))}</span>
      ${_recChip(entry.state)}
    </div>
    ${schedule ? schEntryLineHtml(schedule, entry.root_id) : ''}${recNeedsIndependent(entry, book, receiver) ? `<p class="hint-muted rec-needs" role="note" data-rec-needs-independent>${esc(REC_STR.needsIndependent)}</p>` : ''}
    ${actions ? `<div class="rec-entry__actions">${actions}</div>` : ''}
    ${a.correct ? `<div class="rec-correct" data-rec-correct="${esc(entry.root_id)}" hidden>
      <label class="rec-label">${esc(REC_STR.newAmount)}
        <input class="input" type="text" inputmode="decimal" autocomplete="off" data-rec-amount="${esc(entry.root_id)}"></label>
      <button type="button" class="btn btn-primary btn-sm" data-rec-action="save-correction" ${ids}>${esc(REC_STR.saveCorrection)}</button>
      <button type="button" class="btn btn-ghost btn-sm" data-rec-action="cancel-correction" ${ids}>${esc(REC_STR.cancel)}</button>
    </div>` : ''}
    <p class="err" role="alert" data-rec-err="${esc(entry.root_id)}" hidden></p>
    <details class="rec-history" data-rec-history>
      <summary>${esc(REC_STR.history)} (${events.length})</summary>
      <ol>${events.map(e => `<li data-kind="${esc(e.kind)}">${recEventLine(e, book)}</li>`).join('')}</ol>
    </details>
  </article>`;
}

function _recCoOrganizerHtml(book) {
  const members = (book.people || []).filter(p => p.role === 'MEMBER' || p.role === 'CO_ORGANIZER');
  const current = book.co_organizer_id ? recFill(REC_STR.coIs, { name: esc(_recPerson(book, book.co_organizer_id)) }) : esc(REC_STR.coNone);
  const options = members.map(p => `<option value="${esc(p.user_id)}"${p.user_id === book.co_organizer_id ? ' selected' : ''}>${esc(p.display_name)}</option>`).join('');
  return `<section class="form-box rec-coorg" data-rec-coorg aria-labelledby="recCoTitle">
    <h3 id="recCoTitle">${esc(REC_STR.coTitle)}</h3>
    <p class="hint-muted">${esc(REC_STR.coHint)}</p>
    <p class="rec-coorg__now">${current}</p>
    <label class="rec-label">${esc(REC_STR.coChoose)}
      <select class="input" id="recCoSelect"><option value="">—</option>${options}</select></label>
    <div class="rec-row">
      <button type="button" class="btn btn-primary btn-sm" data-rec-action="co-set">${esc(REC_STR.coSet)}</button>
      ${book.co_organizer_id ? `<button type="button" class="btn btn-ghost btn-sm" data-rec-action="co-clear">${esc(REC_STR.coClear)}</button>` : ''}
    </div>
    <p class="err" role="alert" id="recCoErr" hidden></p>
  </section>`;
}

function _recReportHtml(book, schedule) {
  const organizer = book.viewer && book.viewer.role === 'ORGANIZER';
  const members = (book.people || []).filter(p => p.role !== 'FORMER_MEMBER' && p.user_id !== book.viewer.user_id);
  const forField = organizer && members.length ? `<label class="rec-label">${esc(REC_STR.forLabel)}
      <select class="input" id="recFor"${schedule ? ' onchange="schPayerChanged()"' : ''}><option value="">${esc(REC_STR.forSelf)}</option>${members.map(p => `<option value="${esc(p.user_id)}">${esc(p.display_name)}</option>`).join('')}</select></label>` : '';
  return `<section class="form-box rec-report" aria-labelledby="recReportTitle">
    <h3 id="recReportTitle">${esc(REC_STR.formTitle)}</h3>
    <p class="hint-muted">${esc(REC_STR.formHint)}</p>
    <form data-rec-report onsubmit="recSubmitReport(event)" novalidate>
      ${forField}${schedule ? schTurnFieldHtml(schedule) : ''}
      <label class="rec-label">${esc(REC_STR.amountLabel)}
        <input class="input" id="recAmount" type="text" inputmode="decimal" autocomplete="off" placeholder="50.00"></label>
      <p class="err" role="alert" id="recReportErr" hidden></p>
      <button type="submit" class="btn btn-primary" id="recReportBtn">${esc(REC_STR.submit)}</button>
    </form>
  </section>`;
}

// The whole page body for one circle's book (HTML string; every value escaped).
// schedule: the circle's turns and due dates, or null while they are not shown.
// canLeave: show the members and the way out (pages/leave.js).
function recRenderBook(book, schedule, canLeave) {
  const receiverConfirms = !!(schedule && schedule.current && schedule.choices.receiver_can_confirm);
  const role = book.viewer && book.viewer.role;
  const entries = book.entries || [];
  return `<div class="rec-notice" role="note">${esc(book.notice || REC_STR.notice)}</div>
  <h2 class="rec-circle">${esc(book.group_name)}</h2>
  <p class="hint-muted rec-you">${esc(recFill(REC_STR.you, { role: REC_STR.role[role] || REC_STR.role.MEMBER }))}${role === 'MEMBER' ? ' ' + esc(receiverConfirms ? SCH_STR.confirmHint : REC_STR.confirmHint) : ''}</p>
  ${schedule ? schSectionHtml(schedule) : ''}${role === 'ORGANIZER' ? _recCoOrganizerHtml(book) : ''}
  ${_recReportHtml(book, schedule)}
  <section class="rec-entries" aria-label="Records">
    ${entries.length ? entries.map(e => _recEntryHtml(e, book, schedule)).join('') : `<p class="hint-muted rec-empty">${esc(REC_STR.empty)}</p>`}
  </section>${canLeave ? lvSectionHtml(book, schedule) : ''}`;
}

// ── Browser glue ──────────────────────────────────────────────────────────────
function _recBody() { return document.getElementById('recordsBody'); }
function _recSay(msg) { const live = document.getElementById('recordsLive'); if (live) live.textContent = msg; }
function _recShowErr(el, err) { if (!el) return; el.textContent = typeof err === 'string' ? err : recErrorText(err); el.hidden = false; }
function _recPath(suffix) { return '/groups/' + encodeURIComponent(_recGroupId) + '/records' + (suffix || ''); }

function _recPickerHtml() {
  if (_recGroups.length < 2) return '';
  return `<label class="rec-label rec-picker">${esc(REC_STR.pick)}
    <select class="input" id="recCircle" onchange="recPickCircle(this.value)">${_recGroups.map(g => `<option value="${esc(g.id)}"${g.id === _recGroupId ? ' selected' : ''}>${esc(g.name)}</option>`).join('')}</select></label>`;
}

async function loadRecords() {
  if (!featureOn('record_only')) return;   // hard gate — dark unless SOL_FEATURES.record_only
  const box = _recBody();
  if (!box) return;
  if (!box._recWired) { box.addEventListener('click', recOnClick); box.addEventListener('click', schOnClick); if (featureOn('record_leave')) box.addEventListener('click', lvOnClick); box._recWired = true; }
  box.innerHTML = '<div class="spinner"></div>';
  try {
    const groups = await api('/groups');
    _recGroups = (Array.isArray(groups) ? groups : []).filter(g => g && g.record_only === true && g.is_member === true);
    if (!_recGroups.length) { box.innerHTML = `<p class="hint-muted">${esc(REC_STR.noCircle)}</p>`; return; }
    if (!_recGroups.some(g => g.id === _recGroupId)) _recGroupId = _recGroups[0].id;
    await recRefresh();
  } catch (e) {
    if (_aborted(e)) return;
    box.innerHTML = `<p class="err" role="alert">${esc(recErrorText(e))}</p>`;
  }
}

// Open this page on one circle (from a message about it). A circle the member is no
// longer in falls back to their first one, as loadRecords() does.
function recOpen(id) { if (id) _recGroupId = id; nav('records'); }

async function recRefresh() {
  const box = _recBody();
  [_recBook, _recSchedule] = await Promise.all([api(_recPath('')), schLoad(_recGroupId)]);
  const open = new Set([...box.querySelectorAll('details[data-rec-history][open]')].map(d => d.closest('[data-rec-entry]')?.dataset.recEntry));
  box.innerHTML = _recPickerHtml() + recRenderBook(_recBook, _recSchedule, featureOn('record_leave'));
  box.querySelectorAll('[data-rec-entry]').forEach(el => { if (open.has(el.dataset.recEntry)) el.querySelector('details')?.setAttribute('open', ''); });
}

function recPickCircle(id) { _recGroupId = id; recRefresh().catch(e => { if (!_aborted(e)) _recShowErr(_recBody().querySelector('.err'), e); }); }

// One record write. errSel is a selector, looked up after any re-render. The
// request key stays with the same write until it succeeds, so a retry after a
// lost answer replays the saved record instead of adding a second one.
// body null: the request carries nothing (the server repeats it safely by itself).
const REC_STALE = ['record_version_changed', 'turn_required', 'turn_not_available', 'schedule_changed', 'members_changed', 'not_the_last_one'];   // reload, then say why
async function _recWrite(sig, method, path, body, errSel, okMsg) {
  if (!SolGuard.acquire('rec:' + sig)) return false;
  try {
    await api(path, body === null ? { method } : { method, body: JSON.stringify({ ...body, request_key: _recKey(sig) }) });
    _recKeys.delete(sig);
    _recSay(okMsg);
    await recRefresh();
    return true;
  } catch (e) {
    if (_aborted(e)) return false;
    if (e && e.detail && REC_STALE.includes(e.detail.error)) {
      _recKeys.delete(sig);
      try { await recRefresh(); } catch {}
    }
    _recShowErr(document.querySelector(errSel), e);
    return false;
  } finally {
    SolGuard.release('rec:' + sig);
  }
}

async function recSubmitReport(ev) {
  if (ev) ev.preventDefault();
  const errEl = document.getElementById('recReportErr');
  if (errEl) errEl.hidden = true;
  const cents = recParseCents(document.getElementById('recAmount')?.value);
  if (cents === null) { _recShowErr(errEl, REC_STR.amountInvalid); return; }
  const subject = document.getElementById('recFor')?.value || '';
  const turnEl = document.getElementById('recTurn');   // there only with an agreed schedule
  const turn = turnEl ? turnEl.value : '';
  if (turnEl && !turn) { _recShowErr(errEl, SCH_STR.turnMissing); return; }
  const body = { amount_cents: cents };
  if (subject) body.subject_id = subject;
  if (turn) body.turn_id = turn;
  await _recWrite(`report:${_recGroupId}:${subject}:${cents}${turn && ':' + turn}`, 'POST', _recPath('/reports'), body, '#recReportErr', REC_STR.saved);
}

async function recOnClick(ev) {
  const el = ev.target.closest('[data-rec-action]');
  if (!el) return;
  const kind = el.dataset.recAction, root = el.dataset.root || '', rev = el.dataset.rev || '';
  const errSel = root ? `[data-rec-err="${CSS.escape(root)}"]` : '#recCoErr';
  const errEl = document.querySelector(errSel);
  if (errEl) errEl.hidden = true;
  const enc = encodeURIComponent;
  if (kind === 'confirm' || kind === 'dispute') {
    await _recWrite(`${kind}:${root}:${rev}`, 'POST', _recPath(`/${enc(root)}/${kind}`), { revision_id: rev }, errSel,
      kind === 'confirm' ? REC_STR.confirmed : REC_STR.disputed);
  } else if (kind === 'correct' || kind === 'cancel-correction') {
    const box = document.querySelector(`[data-rec-correct="${CSS.escape(root)}"]`);
    if (box) { box.hidden = kind === 'cancel-correction'; if (!box.hidden) box.querySelector('input')?.focus(); }
  } else if (kind === 'save-correction') {
    const cents = recParseCents(document.querySelector(`[data-rec-amount="${CSS.escape(root)}"]`)?.value);
    if (cents === null) { _recShowErr(errEl, REC_STR.amountInvalid); return; }
    await _recWrite(`correct:${root}:${rev}:${cents}`, 'POST', _recPath(`/${enc(root)}/corrections`),
      { previous_id: rev, amount_cents: cents }, errSel, REC_STR.corrected);
  } else if (kind === 'co-set') {
    const uid = document.getElementById('recCoSelect')?.value;
    if (!uid) return;
    if (!SolGuard.acquire('rec:co')) return;
    try { await api(_recPath('/co-organizer'), { method: 'PUT', body: JSON.stringify({ user_id: uid }) }); _recSay(REC_STR.coSaved); await recRefresh(); }
    catch (e) { _recShowErr(document.getElementById('recCoErr'), e); }
    finally { SolGuard.release('rec:co'); }
  } else if (kind === 'co-clear') {
    if (!SolGuard.acquire('rec:co')) return;
    try { await api(_recPath('/co-organizer'), { method: 'DELETE' }); _recSay(REC_STR.coSaved); await recRefresh(); }
    catch (e) { _recShowErr(document.getElementById('recCoErr'), e); }
    finally { SolGuard.release('rec:co'); }
  }
}
