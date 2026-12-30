// SOL member app — pages/leave.js
// Classic script (shared global scope); loaded by app.html right after
// pages/schedule.js. Every top-level name starts with lv/_lv/LV_.
//
// Leaving a record-only circle (owner decision 2026-12-28: a member may leave, also
// after their own turn, and the circle sees it). A section at the end of the Records
// page, shown only when BOTH SOL_FEATURES.record_only and SOL_FEATURES.record_leave
// are on (both off). While record_leave is off the Records page is unchanged.
//
// Leaving is final: the server lets nobody back into a record-only circle they left.
// So a first tap only opens the question, with what the records say about this member.
//   - amounts are listed by state, never added up into one figure for a member;
//   - due dates come from the server and are never judged here;
//   - the organizer gets no button: nobody else can propose a schedule or correct a
//     record, so the circle would be stuck. The page says so.
// Backend: POST /groups/{id}/leave (the server decides; 204 when it is done).
//
// Strings: English only. Kreyol and French versions need review by a fluent speaker
// before they are published; none are shipped here.

const LV_STR = {
  title: 'Members',
  inCircle: 'In this circle: {list}.',
  left: 'Left this circle: {list}.',
  open: 'Leave circle',
  organizer: 'You organize this circle. Only you can propose a schedule or correct a record, so you cannot leave it here.',
  question: 'Leave this circle?',
  final: 'You can\'t rejoin this circle later, and you can\'t open its records here any more. Your past records stay in the circle, and the other members will see that you are no longer in it.',
  money: 'MYSOL doesn\'t hold or move this circle\'s money. Leaving doesn\'t cancel anything you\'ve agreed to pay the other members.',
  recordsTitle: 'What the records say today',
  paid: 'Payments recorded as made by you: {list}.',
  paidNone: 'No payment is recorded as made by you.',
  turn: 'Your turn {n}, due {date}. Recorded for it: {list}.',
  turnNone: 'Your turn {n}, due {date}. No payment is recorded for it.',
  noTurn: 'You have not had a turn in an agreed schedule.',
  noSchedule: 'This circle has no agreed schedule, so the records don\'t say who received a payment.',
  scheduleFailed: 'Turns and due dates could not be loaded, so they are missing here. Reload before you decide.',
  othersOne: '1 other member has a turn with no confirmed payment yet.',
  othersMany: '{n} other members have a turn with no confirmed payment yet.',
  othersNone: 'Every other member\'s turn has a confirmed payment.',
  newSchedule: 'If you leave, the schedule no longer fits the circle. The organizer has to propose a new one, and the members agree again.',
  confirm: 'Leave circle',
  stay: 'Stay',
  done: 'You left {name}. Your past records stay in it.',
  unanswered: 'There was no answer, so you may or may not have left. Reload the page to see.',
  failed: 'You did not leave. Please try again.',
};

// ── Reading the records ───────────────────────────────────────────────────────

// Amounts by state: "$50.00 confirmed, $20.00 disputed"; '' when there are none.
// The states stay apart, so a disputed amount never looks like a paid one.
function lvByState(items) {
  return ['CONFIRMED', 'SELF_REPORTED', 'DISPUTED'].map(state => {
    const own = items.filter(x => x.state === state);
    return own.length ? `${fmt$(own.reduce((n, x) => n + x.amount_cents, 0))} ${REC_STR.state[state].toLowerCase()}` : '';
  }).filter(Boolean).join(', ');
}

// What the records say about the viewer, one plain sentence each. schedule: the
// circle's turns and due dates, or null while they are not shown.
function lvFacts(book, schedule) {
  const me_ = book.viewer.user_id;
  const paid = lvByState((book.entries || []).filter(e => e.subject_id === me_));
  const facts = [paid ? recFill(LV_STR.paid, { list: paid }) : LV_STR.paidNone];
  if (!schedule) return facts;
  if (schedule.failed) return [...facts, LV_STR.scheduleFailed];
  const mine = schedule.turns.filter(t => t.receiver_id === me_);
  for (const t of mine) {
    const list = lvByState(t.payers.flatMap(p => p.payments));
    facts.push(recFill(list ? LV_STR.turn : LV_STR.turnNone, { n: t.turn_number, date: schDay(t.due_date), list }));
  }
  if (!mine.length) facts.push(schedule.current ? LV_STR.noTurn : LV_STR.noSchedule);
  if (schedule.current) {
    const others = schedule.turns.filter(t => t.current && t.receiver_id !== me_);
    const open = others.filter(t => !t.payers.some(p => p.payments.some(x => x.state === 'CONFIRMED'))).length;
    if (others.length) facts.push(open === 0 ? LV_STR.othersNone : open === 1 ? LV_STR.othersOne : recFill(LV_STR.othersMany, { n: open }));
    facts.push(LV_STR.newSchedule);
  }
  return facts;
}

// ── HTML (every value escaped) ────────────────────────────────────────────────

function lvSectionHtml(book, schedule) {
  const names = (left) => (book.people || []).filter(p => (p.role === 'FORMER_MEMBER') === left)
    .map(p => (p.user_id === book.viewer.user_id ? recFill(SCH_STR.you, { name: p.display_name }) : p.display_name)).join(', ');
  const p = (cls, text) => `<p class="${cls}">${esc(text)}</p>`;
  const gone = names(true);
  return `<section class="form-box rec-leave" aria-labelledby="lvTitle">
    <h3 id="lvTitle">${esc(LV_STR.title)}</h3>
    ${p('', recFill(LV_STR.inCircle, { list: names(false) }))}
    ${gone ? p('', recFill(LV_STR.left, { list: gone })) : ''}
    ${book.viewer.role === 'ORGANIZER' ? p('hint-muted', LV_STR.organizer) : `<button type="button" class="btn btn-ghost" id="lvOpen" data-lv-action="open" aria-expanded="false" aria-controls="lvPanel">${esc(LV_STR.open)}</button>
    <div id="lvPanel" role="group" aria-labelledby="lvQuestion" hidden>
      <h4 id="lvQuestion" tabindex="-1">${esc(LV_STR.question)}</h4>
      ${p('', LV_STR.final)}
      ${p('', LV_STR.money)}
      <p class="rec-leave__facts" id="lvFactsTitle">${esc(LV_STR.recordsTitle)}</p>
      <ul aria-labelledby="lvFactsTitle">${lvFacts(book, schedule).map(f => `<li>${esc(f)}</li>`).join('')}</ul>
      <p class="err" role="alert" id="lvErr" hidden></p>
      <div class="rec-row">
        <button type="button" class="btn btn-danger" data-lv-action="leave">${esc(LV_STR.confirm)}</button>
        <button type="button" class="btn btn-ghost" data-lv-action="stay">${esc(LV_STR.stay)}</button>
      </div>
    </div>`}
  </section>`;
}

// ── Browser glue ──────────────────────────────────────────────────────────────

function _lvToggle(open) {
  const panel = document.getElementById('lvPanel'), btn = document.getElementById('lvOpen');
  if (!panel || !btn) return;
  panel.hidden = !open;
  btn.hidden = open;
  btn.setAttribute('aria-expanded', String(open));
  (open ? document.getElementById('lvQuestion') : btn)?.focus();
}

// The refusal in plain words. This route answers with text, sometimes with internal
// ids in it; those are never shown.
function lvErrorText(err) {
  if (err && err.transient) return LV_STR.unanswered;
  const d = err && err.detail;
  if (typeof d === 'string' && /FORMING/.test(d)) return REC_STR.errors.circle_closed;
  if (typeof d === 'string' && d && !/[0-9a-f]{8}-[0-9a-f]{4}-/i.test(d)) return d;
  return LV_STR.failed;
}

// The circle is gone from the member's own list, so they left: also when the answer to
// an earlier try was lost. false when that can't be read.
async function _lvIsOut(groupId) {
  try {
    const groups = await api('/groups', { noAbort: true });
    return Array.isArray(groups) && !groups.some(g => g && g.id === groupId && g.is_member === true);
  } catch { return false; }
}

async function lvLeave() {
  const id = _recGroupId, name = _recBook ? _recBook.group_name : '';
  if (!id || !SolGuard.acquire('lv:leave')) return;
  const errEl = document.getElementById('lvErr');
  if (errEl) errEl.hidden = true;
  try {
    try { await api('/groups/' + encodeURIComponent(id) + '/leave', { method: 'POST' }); }
    catch (e) {
      if (_aborted(e)) return;
      if (!await _lvIsOut(id)) { _recShowErr(errEl, lvErrorText(e)); return; }
    }
    const text = recFill(LV_STR.done, { name });
    _recGroupId = null;
    await loadRecords();
    _recBody()?.insertAdjacentHTML('afterbegin', `<p class="rec-notice" id="lvDone" tabindex="-1">${esc(text)}</p>`);
    document.getElementById('lvDone')?.focus();
    _recSay(text);
  } finally { SolGuard.release('lv:leave'); }
}

function lvOnClick(ev) {
  const el = ev.target.closest('[data-lv-action]');
  if (!el) return;
  const kind = el.dataset.lvAction;
  if (kind === 'leave') return lvLeave();
  _lvToggle(kind === 'open');
}
