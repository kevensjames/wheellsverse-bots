// SOL member app — pages/schedule.js
// Classic script (shared global scope); loaded by app.html right after
// pages/records.js. Every top-level name starts with sch/_sch/SCH_.
//
// Turns and due dates of a record-only circle (owner decisions 2026-12-28). It is
// a section of the Records page, shown only when BOTH SOL_FEATURES.record_only and
// SOL_FEATURES.record_schedules are on (both off). While record_schedules is off,
// nothing here runs: no request is sent and the Records page is unchanged.
//
// A schedule is a plan the members agree to. Members pay each other OUTSIDE MYSOL.
// Nothing here collects, holds, sends or promises money, or adds amounts up into a
// balance, a penalty or a score.
//   - the organizer proposes the amount, how often, the start date and the order;
//   - it counts once the members agreed to exactly that version;
//   - each turn shows who receives it, when it is due and what each payer recorded;
//   - someone who left stays visible, with what was recorded for their turn;
//   - when one last member does not answer, the others can go on without them, only
//     if the server offers it (proposal.silent; its switch is off, an open owner
//     choice). The server says whether it also sends members messages
//     (choices.sends_messages); without that they see the notice only when they look.
// Backend: GET /groups/{id}/schedule and POST .../schedule/proposals[/{id}/agree].
// The server is the authority: due dates and states are its answers, never worked
// out here.
//
// Strings: English only. Kreyol and French versions need review by a fluent
// speaker before they are published; none are shipped here.

const SCH_STR = {
  title: 'Turns and due dates',
  notice: 'This is a plan the members agree to. Members pay each other outside MYSOL. MYSOL never collects, holds or sends money, and it cannot make anyone pay.',
  loadFailed: 'Turns and due dates could not be loaded. The records below are complete. Reload to try again.',
  none: 'This circle has no agreed schedule yet.',
  noneMember: 'The organizer can propose one.',
  next: 'Next turn: {name}, due {date}.',
  noNext: 'Every due date in this schedule has passed. The organizer can propose the next one.',
  youReceive: 'It is your turn. Each other member pays you {amount} by {date}, outside MYSOL.',
  youPay: 'You pay {name} {amount} by {date}, outside MYSOL.',
  youLate: 'Past due: {amount} to {name}, due {date}.',
  summary: '{amount} from each member, {frequency}, starting {date}.',
  frequency: { WEEKLY: 'every week', BIWEEKLY: 'every two weeks', MONTHLY: 'every month' },
  frequencyPick: { WEEKLY: 'Every week', BIWEEKLY: 'Every two weeks', MONTHLY: 'Every month' },
  turnLine: 'Turn {n}: {name} receives',
  turnDue: 'Due {date}, {amount} from each member',
  turnOption: 'Turn {n}, {name}, due {date}',
  entryTurn: 'For turn {n} ({name}), due {date}',
  nextTag: 'Next',
  earlier: 'Turns from earlier schedules',
  payer: { DUE: 'Due', PAST_DUE: 'Past due', REPORTED: 'Reported', CONFIRMED: 'Confirmed', DISPUTED: 'Disputed' },
  recorded: 'recorded: {list}',
  reportThis: 'Report my payment',
  you: '{name} (you)',
  left: '{name} (left)',
  leftTitle: 'Members who left',
  leftWhen: {
    NO_TURN: '{name} left without having had a turn.',
    BEFORE_PAYMENTS: '{name} left. No undisputed payment is recorded for their turn (turn {n}).',
    AFTER_REPORTED: '{name} left after members reported payments for their turn (turn {n}). None is confirmed.',
    AFTER_CONFIRMED: '{name} left after a payment for their turn (turn {n}) was confirmed.',
  },
  canLeave: 'A member can leave at any time, also after their own turn. The circle then sees it here.',
  joiningClosed: 'Nobody new can join while this schedule is in effect.',
  needsNew: 'The members changed, so this schedule no longer fits. The organizer proposes a new one, and the members agree again.',
  proposalTitle: 'Proposed schedule, waiting for agreement',
  stopTitle: 'Proposal to stop the schedule',
  proposedBy: 'Proposed by {name}.',
  stopText: 'If the members agree, the circle has no schedule and new members can join again. The records stay.',
  ruleEveryone: 'It counts only when every member agreed.',
  ruleMajority: 'It counts when {n} members agreed.',
  ruleAnswering: 'It counts when every member agreed. If one last member does not answer for 7 days, another member can mark them as not responding. After 3 more days it can count without them, if all the others agree, three at least.',
  silentLast: '{name} is the only one who has not agreed yet. If they do not answer, you can mark them as not responding from {when}.',
  silentFew: '{name} is the only one who has not agreed yet. This circle is too small to go on without them: at least three others have to agree.',
  silentCanMark: '{name} is the only one who has not agreed, and the time to answer is over. MYSOL does not send them a message, so try to reach them yourself first.',
  silentCanMarkTold: '{name} is the only one who has not agreed, and the time to answer is over. MYSOL sends messages, but people can miss them, so try to reach them yourself first.',
  silentMarkHint: 'Everyone sees this, {name} too. It also counts as your own agreement to go on without them.',
  silentStays: 'They stay in the circle and in the records, with their turn and the payments in the plan.',
  silentMark: 'Mark {name} as not responding',
  silentNotice: '{opener} marked {name} as not responding on {when}. If they do not answer, this can count without them from {until}.',
  silentAgreed: 'Agreed to go on without {name}: {list}.',
  silentWaiting: 'Not yet: {list}.',
  silentAgree: 'I agree to go on without {name}',
  silentNow: 'Go on without {name} now',
  silentReady: 'The time to answer is over and all the others agreed.',
  silentSaved: 'Saved.',
  silentYouLast: 'Everyone else agreed. If you do not answer, the others can mark you as not responding from {when}.',
  silentYouFew: 'Everyone else agreed. It counts only when you agree too.',
  silentYou: '{opener} marked you as not responding on {when}. If you do not answer, this can count without you from {until}.',
  silentYouPlan: 'You would stay in the circle, with your turn and the payments in this plan.',
  silentHere: 'I\'m here',
  silentHereHint: 'This stops it, and the 7 days start again. It agrees to nothing.',
  silentHereSaved: 'The circle sees that you are here.',
  silentTook: 'It took effect without an answer from {list}.',
  silentTookYou: 'This schedule took effect without your answer. If it does not fit you, tell the organizer, who can propose a new one.',
  agreed: 'Agreed: {list}.',
  waiting: 'Not yet: {list}.',
  agree: 'I agree to this plan',
  agreeStop: 'I agree to stop',
  agreeHint: 'Your agreement is saved and the circle sees it. It moves no money. You cannot take it back, but the organizer can propose a new plan.',
  youAgreed: 'You agreed to this.',
  saidYes: 'Your agreement is saved.',
  formNew: 'Propose a schedule',
  formChange: 'Propose a new schedule',
  formHint: 'The members see it and agree before it counts. Proposing it counts as your own agreement.',
  formReplaces: 'It replaces the proposal above, and the members agree again.',
  amountLabel: 'Amount each member pays per turn ($)',
  frequencyLabel: 'How often',
  startLabel: 'First due date',
  orderLabel: 'Order of turns, first at the top',
  orderHint: 'Everyone needs a turn. Only someone whose turn was already confirmed can be left out.',
  hasTurn: '{name} has a turn',
  up: 'Move {name} up', down: 'Move {name} down',
  moved: '{name} is now number {n}.',
  submit: 'Send proposal',
  sent: 'Proposal saved.',
  stop: 'Propose to stop the schedule',
  amountInvalid: 'Enter an amount like 50 or 50.25.',
  dateInvalid: 'Choose the first due date, within a year of today.',
  orderInvalid: 'Give at least one member a turn.',
  turnLabel: 'Which turn was it for?',
  turnPick: 'Choose a turn',
  turnMissing: 'Choose the turn this payment was for.',
  turnNone: 'There is no turn this person pays for.',
  confirmHint: 'The organizer, the co-organizer or the member whose turn it was can confirm.',
};

// ── Reading the server's answer ───────────────────────────────────────────────

// "2027-01-15" -> "Jan 15, 2027". A due date is a calendar day, so it is shown as
// that same day in every time zone.
function schDay(iso) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(iso));
  if (!m) return '';
  return new Date(Date.UTC(+m[1], +m[2] - 1, +m[3]))
    .toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' });
}

function _schName(s, uid) {
  const p = (s.people || []).find(x => x.user_id === uid);
  const name = p ? p.display_name : 'Member';
  if (s.viewer && uid === s.viewer.user_id) return recFill(SCH_STR.you, { name });
  return p && p.role === 'FORMER_MEMBER' ? recFill(SCH_STR.left, { name }) : name;
}

function _schNames(s, ids) { return (ids || []).map(id => _schName(s, id)).join(', '); }

function _schTurn(s, id) { return (s && s.turns || []).find(t => t.id === id) || null; }

// The turn a record was reported for, or null (older records name no turn).
function schTurnOf(s, rootId) {
  return (s && s.turns || []).find(t => t.payers.some(p => p.payments.some(x => x.root_id === rootId))) || null;
}

// The member whose turn a record was for, when that member may confirm it.
function schReceiverConfirms(s, rootId) {
  const t = s && s.choices && s.choices.receiver_can_confirm ? schTurnOf(s, rootId) : null;
  return t ? t.receiver_id : null;
}

// Turns this person pays for, so a report can name one of them.
function schTurnsPaidBy(s, uid) {
  return (s && s.turns || []).filter(t => t.payers.some(p => p.user_id === uid));
}

function _schTurnVals(s, t) {
  return { n: t.turn_number, name: _schName(s, t.receiver_id), date: schDay(t.due_date), amount: fmt$(t.amount_cents) };
}

// ── HTML (every value escaped) ────────────────────────────────────────────────

function _schP(cls, text) { return `<p class="${cls}">${esc(text)}</p>`; }

function _schChip(state) {
  const v = { DUE: 'pending', PAST_DUE: 'overdue', REPORTED: 'pending', CONFIRMED: 'verified', DISPUTED: 'failed' }[state] || 'pending';
  const label = SCH_STR.payer[state] || state;
  return `<span class="status status--${v}" aria-label="Status: ${esc(label)}">${esc(label)}</span>`;
}

// What the viewer pays or receives: their past due turns, then the next turn.
function _schMineHtml(s) {
  const me_ = s.viewer.user_id;
  const lines = (s.turns || [])
    .filter(t => t.payers.some(p => p.user_id === me_ && p.state === 'PAST_DUE'))
    .map(t => _schP('sch-late', recFill(SCH_STR.youLate, _schTurnVals(s, t))));
  const next = _schTurn(s, s.next_turn_id);
  if (next) {
    const mine = next.payers.find(p => p.user_id === me_);
    if (next.receiver_id === me_) lines.push(_schP('sch-mine', recFill(SCH_STR.youReceive, _schTurnVals(s, next))));
    else if (mine) lines.push(`<p class="sch-mine">${esc(recFill(SCH_STR.youPay, _schTurnVals(s, next)))} ${_schChip(mine.state)}</p>`);
  }
  return lines.join('');
}

function _schTurnHtml(s, t) {
  const v = _schTurnVals(s, t);
  const payers = t.payers.map(p => {
    const paid = p.payments.map(x => `${fmt$(x.amount_cents)} ${(REC_STR.state[x.state] || x.state).toLowerCase()}`).join(', ');
    const canReport = p.user_id === s.viewer.user_id && (p.state === 'DUE' || p.state === 'PAST_DUE');
    return `<li data-sch-payer="${esc(p.state)}"><span class="sch-payer__who">${esc(_schName(s, p.user_id))}</span> ${_schChip(p.state)}
      ${paid ? `<span class="hint-muted">${esc(recFill(SCH_STR.recorded, { list: paid }))}</span>` : ''}
      ${canReport ? `<button type="button" class="btn btn-ghost btn-sm" data-sch-action="report" data-turn="${esc(t.id)}">${esc(SCH_STR.reportThis)}</button>` : ''}</li>`;
  }).join('');
  return `<li class="sch-turn" data-sch-turn="${esc(t.id)}">
    <div class="sch-turn__head"><span class="sch-turn__who">${esc(recFill(SCH_STR.turnLine, v))}</span>
      ${t.id === s.next_turn_id ? `<span class="status status--active">${esc(SCH_STR.nextTag)}</span>` : ''}</div>
    ${_schP('hint-muted', recFill(SCH_STR.turnDue, v))}
    <ul class="sch-payers">${payers}</ul>
  </li>`;
}

function _schSummary(v) {
  return recFill(SCH_STR.summary, { amount: fmt$(v.amount_cents), frequency: SCH_STR.frequency[v.frequency] || '', date: schDay(v.start_date) });
}

function _schCurrentHtml(s) {
  if (!s.current) {
    return _schP('sch-none', SCH_STR.none + (s.viewer.role === 'ORGANIZER' || s.proposal ? '' : ' ' + SCH_STR.noneMember));
  }
  const next = _schTurn(s, s.next_turn_id);
  return `${_schP('sch-next', next ? recFill(SCH_STR.next, _schTurnVals(s, next)) : SCH_STR.noNext)}
    ${_schMineHtml(s)}
    ${s.needs_new_schedule ? `<p class="sch-warn" role="note">${esc(SCH_STR.needsNew)}</p>` : ''}
    ${_schP('hint-muted', _schSummary(s.current))}
    ${_schTookHtml(s)}${s.joining_closed ? _schP('hint-muted', SCH_STR.joiningClosed) : ''}
    ${s.choices.can_leave_after_turn ? _schP('hint-muted', SCH_STR.canLeave) : ''}
    <ol class="sch-turns">${s.turns.filter(t => t.current).map(t => _schTurnHtml(s, t)).join('')}</ol>`;
}

// A schedule that took effect without the last member's answer.
function _schTookHtml(s) {
  const c = s.current;
  if (c.agreement_rule !== 'EVERYONE_ANSWERING' || !c.waiting_for.length) return '';
  return c.waiting_for.includes(s.viewer.user_id) ? `<p class="sch-warn" role="note">${esc(SCH_STR.silentTookYou)}</p>`
    : _schP('hint-muted', recFill(SCH_STR.silentTook, { list: _schNames(s, c.waiting_for) }));
}

// The one last member who has not agreed, and the notice about them. '' unless the
// server sends it. Times are the server's; the device clock only picks the button,
// and the server refuses a tap that comes too early.
function _schSilentHtml(s) {
  const p = s.proposal, q = p.silent;
  if (!q) return '';
  const me_ = s.viewer.user_id, n = q.notice, stop = p.kind === 'STOP', over = (iso) => Date.now() >= new Date(iso).getTime();
  const vals = { name: _schName(s, q.user_id), when: recWhen(n ? n.opened_at : q.can_mark_from), until: n && recWhen(n.can_go_on_from), opener: n && _schName(s, n.opened_by) };
  const line = (key, cls = '') => _schP(cls, recFill(SCH_STR[key], vals));
  const btn = (action, key) => `<button type="button" class="btn btn-primary" data-sch-action="${action}" data-schedule="${esc(p.id)}" data-user="${esc(q.user_id)}">${esc(recFill(SCH_STR[key], vals))}</button>`;
  const stays = stop ? '' : line('silentStays', 'hint-muted');
  const box = (html) => `<div class="sch-warn sch-silent" role="note">${html}</div>`;
  if (q.user_id === me_) {
    if (n) return box(line('silentYou') + (stop ? '' : line('silentYouPlan')) + line('silentHereHint', 'hint-muted') + btn('here', 'silentHere'));
    return line(q.enough_others ? 'silentYouLast' : 'silentYouFew', 'hint-muted');
  }
  if (!q.enough_others) return line('silentFew', 'hint-muted');
  if (!n) {
    return over(q.can_mark_from) ? box(line(s.choices.sends_messages ? 'silentCanMarkTold' : 'silentCanMark') + line('silentMarkHint', 'hint-muted') + stays + btn('without', 'silentMark')) : line('silentLast', 'hint-muted');
  }
  const ready = over(n.can_go_on_from) && !n.waiting_for.length;
  return box(line('silentNotice')
    + _schP('', recFill(SCH_STR.silentAgreed, { ...vals, list: _schNames(s, n.agreed) }))
    + (n.waiting_for.length ? _schP('', recFill(SCH_STR.silentWaiting, { list: _schNames(s, n.waiting_for) })) : '')
    + (n.waiting_for.includes(me_) ? stays + btn('without', 'silentAgree') : ready ? line('silentReady') + btn('without', 'silentNow') : ''));
}

function _schProposalHtml(s) {
  const p = s.proposal;
  if (!p) return '';
  const stop = p.kind === 'STOP', me_ = s.viewer.user_id;
  const canAgree = p.waiting_for.includes(me_);
  const rule = p.agreement_rule === 'MAJORITY' ? recFill(SCH_STR.ruleMajority, { n: p.agreements_needed })
    : p.agreement_rule === 'EVERYONE_ANSWERING' ? SCH_STR.ruleAnswering : SCH_STR.ruleEveryone;
  const turns = p.turns.map(t => `<li>${esc(_schName(s, t.receiver_id))}, ${esc(schDay(t.due_date))}</li>`).join('');
  return `<section class="form-box sch-proposal" data-sch-proposal="${esc(p.id)}" aria-labelledby="schProposalTitle">
    <h4 id="schProposalTitle">${esc(stop ? SCH_STR.stopTitle : SCH_STR.proposalTitle)}</h4>
    ${_schP('hint-muted', recFill(SCH_STR.proposedBy, { name: _schName(s, p.proposed_by) }))}
    ${stop ? _schP('', SCH_STR.stopText) : `${_schP('', _schSummary(p))}<ol class="sch-plan">${turns}</ol>`}
    ${_schP('hint-muted', rule)}
    ${p.agreed.length ? _schP('', recFill(SCH_STR.agreed, { list: _schNames(s, p.agreed) })) : ''}
    ${p.waiting_for.length ? _schP('sch-waiting', recFill(SCH_STR.waiting, { list: _schNames(s, p.waiting_for) })) : ''}
    ${_schSilentHtml(s)}
    ${canAgree ? `${_schP('hint-muted', SCH_STR.agreeHint)}
      <button type="button" class="btn btn-primary" data-sch-action="agree" data-schedule="${esc(p.id)}">${esc(stop ? SCH_STR.agreeStop : SCH_STR.agree)}</button>` : ''}
    ${p.agreed.includes(me_) ? _schP('hint-muted', SCH_STR.youAgreed) : ''}
  </section>`;
}

function _schLeftHtml(s) {
  if (!s.left.length) return '';
  // Their name already comes with "left" in the sentence, so no "(left)" here.
  const name = uid => ((s.people || []).find(p => p.user_id === uid) || { display_name: 'Member' }).display_name;
  return `<section class="sch-left"><h4>${esc(SCH_STR.leftTitle)}</h4><ul>${s.left.map(l =>
    `<li>${esc(recFill(SCH_STR.leftWhen[l.when] || SCH_STR.leftWhen.NO_TURN, { name: name(l.user_id), n: l.turn_number }))}</li>`).join('')}</ul></section>`;
}

function _schFormHtml(s) {
  if (s.viewer.role !== 'ORGANIZER') return '';
  const rows = s.people.filter(p => p.role !== 'FORMER_MEMBER').map(p => {
    const name = p.display_name;
    return `<li data-user="${esc(p.user_id)}" data-name="${esc(name)}">
      <label class="sch-order__who"><input type="checkbox" checked aria-label="${esc(recFill(SCH_STR.hasTurn, { name }))}"> ${esc(_schName(s, p.user_id))}</label>
      <button type="button" class="btn btn-ghost btn-sm" data-sch-action="up" aria-label="${esc(recFill(SCH_STR.up, { name }))}">↑</button>
      <button type="button" class="btn btn-ghost btn-sm" data-sch-action="down" aria-label="${esc(recFill(SCH_STR.down, { name }))}">↓</button></li>`;
  }).join('');
  return `<details class="form-box sch-form" id="schForm">
    <summary>${esc(s.current || s.proposal ? SCH_STR.formChange : SCH_STR.formNew)}</summary>
    ${_schP('hint-muted', SCH_STR.formHint + (s.proposal ? ' ' + SCH_STR.formReplaces : ''))}
    <form onsubmit="schSubmitProposal(event)" novalidate>
      <label class="rec-label">${esc(SCH_STR.amountLabel)}
        <input class="input" id="schAmount" type="text" inputmode="decimal" autocomplete="off" placeholder="50.00"></label>
      <label class="rec-label">${esc(SCH_STR.frequencyLabel)}
        <select class="input" id="schFrequency">${['MONTHLY', 'BIWEEKLY', 'WEEKLY'].map(f => `<option value="${f}">${esc(SCH_STR.frequencyPick[f])}</option>`).join('')}</select></label>
      <label class="rec-label">${esc(SCH_STR.startLabel)}
        <input class="input" id="schStart" type="date"></label>
      <p class="sch-order__title" id="schOrderTitle">${esc(SCH_STR.orderLabel)}</p>
      ${_schP('hint-muted', SCH_STR.orderHint)}
      <ol class="sch-order" id="schOrder" aria-labelledby="schOrderTitle">${rows}</ol>
      <p class="err" role="alert" id="schFormErr" hidden></p>
      <div class="rec-row"><button type="submit" class="btn btn-primary">${esc(SCH_STR.submit)}</button>
      ${s.current ? `<button type="button" class="btn btn-ghost" data-sch-action="stop">${esc(SCH_STR.stop)}</button>` : ''}</div>
    </form>
  </details>`;
}

// The whole section for one circle; '' when the schedule is not shown.
function schSectionHtml(s) {
  if (!s) return '';
  if (s.failed) return `<section class="sch"><h3>${esc(SCH_STR.title)}</h3><p class="err" role="alert">${esc(SCH_STR.loadFailed)}</p></section>`;
  const earlier = s.turns.filter(t => !t.current);
  return `<section class="sch" aria-labelledby="schTitle">
    <h3 id="schTitle">${esc(SCH_STR.title)}</h3>
    ${_schP('hint-muted', s.notice || SCH_STR.notice)}
    <p class="err" role="alert" id="schAgreeErr" hidden></p>
    ${_schProposalHtml(s)}
    ${_schCurrentHtml(s)}
    ${_schLeftHtml(s)}
    ${earlier.length ? `<details class="rec-history sch-earlier"><summary>${esc(SCH_STR.earlier)} (${earlier.length})</summary><ol class="sch-turns">${earlier.map(t => _schTurnHtml(s, t)).join('')}</ol></details>` : ''}
    ${_schFormHtml(s)}
  </section>`;
}

// Options of the report form's turn field for this payer. Nothing is chosen for
// them: a record cannot be deleted, so the turn is always picked on purpose.
function schTurnOptions(s, uid) {
  const turns = schTurnsPaidBy(s, uid);
  return `<option value="">${esc(turns.length ? SCH_STR.turnPick : SCH_STR.turnNone)}</option>`
    + turns.map(t => `<option value="${esc(t.id)}">${esc(recFill(SCH_STR.turnOption, _schTurnVals(s, t)))}</option>`).join('');
}

// The report form names a turn only while an agreed schedule is in effect.
function schTurnFieldHtml(s) {
  if (!s || !s.current) return '';
  return `<label class="rec-label">${esc(SCH_STR.turnLabel)}
      <select class="input" id="recTurn">${schTurnOptions(s, s.viewer.user_id)}</select></label>`;
}

function schEntryLineHtml(s, rootId) {
  const t = schTurnOf(s, rootId);
  return t ? `<p class="hint-muted sch-entry-turn">${esc(recFill(SCH_STR.entryTurn, _schTurnVals(s, t)))}</p>` : '';
}

// ── Browser glue ──────────────────────────────────────────────────────────────

// The circle's schedule; null when it is not shown (switched off here or on the
// server). A failed load never hides the records: the section says so instead.
async function schLoad(groupId) {
  if (!featureOn('record_schedules')) return null;
  try { return await api('/groups/' + encodeURIComponent(groupId) + '/schedule'); }
  catch (e) {
    if (_aborted(e)) throw e;
    return e && e.detail && e.detail.error === 'schedule_unavailable' ? null : { failed: true };
  }
}

function _schPath(suffix) { return '/groups/' + encodeURIComponent(_recGroupId) + '/schedule/proposals' + (suffix || ''); }

// The organizer reports for someone else: offer the turns that person pays for.
function schPayerChanged() {
  const el = document.getElementById('recTurn');
  if (el) el.innerHTML = schTurnOptions(_recSchedule, document.getElementById('recFor')?.value || _recSchedule.viewer.user_id);
}

// Everyone ticked, in the order shown.
function _schOrder() {
  return [...document.querySelectorAll('#schOrder > li')].filter(li => li.querySelector('input').checked).map(li => li.dataset.user);
}

function _schDateOk(v) {
  const t = /^\d{4}-\d{2}-\d{2}$/.test(v) ? Date.parse(v + 'T00:00:00Z') : NaN;
  return Math.abs(t - Date.now()) <= 366 * 864e5;   // NaN is never <=
}

async function schSubmitProposal(ev) {
  if (ev) ev.preventDefault();
  const errEl = document.getElementById('schFormErr');
  if (errEl) errEl.hidden = true;
  const amount_cents = recParseCents(document.getElementById('schAmount')?.value);
  const frequency = document.getElementById('schFrequency')?.value;
  const start_date = document.getElementById('schStart')?.value || '';
  const order = _schOrder();
  if (amount_cents === null) { _recShowErr(errEl, SCH_STR.amountInvalid); return; }
  if (!_schDateOk(start_date)) { _recShowErr(errEl, SCH_STR.dateInvalid); return; }
  if (!order.length) { _recShowErr(errEl, SCH_STR.orderInvalid); return; }
  const body = { amount_cents, frequency, start_date, order };
  await _recWrite(`schedule:${_recGroupId}:${JSON.stringify(body)}`, 'POST', _schPath(), body, '#schFormErr', SCH_STR.sent);
}

function _schMove(li, up) {
  const list = li.parentElement, other = up ? li.previousElementSibling : li.nextElementSibling;
  if (!other) return;
  list.insertBefore(up ? li : other, up ? other : li);
  li.querySelector(`[data-sch-action="${up ? 'up' : 'down'}"]`)?.focus();
  _recSay(recFill(SCH_STR.moved, { name: li.dataset.name, n: [...list.children].indexOf(li) + 1 }));
}

// Fill the report form for one turn; nothing is saved until the member submits.
function _schStartReport(turnId) {
  const t = _schTurn(_recSchedule, turnId), amount = document.getElementById('recAmount');
  if (!t || !amount) return;
  const who = document.getElementById('recFor');
  if (who) { who.value = ''; schPayerChanged(); }
  const turn = document.getElementById('recTurn');
  if (turn) turn.value = turnId;
  amount.value = (t.amount_cents / 100).toFixed(2);
  amount.focus();
}

async function schOnClick(ev) {
  const el = ev.target.closest('[data-sch-action]');
  if (!el) return;
  const kind = el.dataset.schAction;
  if (kind === 'up' || kind === 'down') { _schMove(el.closest('li'), kind === 'up'); return; }
  if (kind === 'report') { _schStartReport(el.dataset.turn); return; }
  const errSel = kind === 'stop' ? '#schFormErr' : '#schAgreeErr';
  const errEl = document.querySelector(errSel);
  if (errEl) errEl.hidden = true;
  if (kind === 'agree') {
    const id = el.dataset.schedule;
    await _recWrite(`agree:${id}`, 'POST', _schPath(`/${encodeURIComponent(id)}/agree`), null, errSel, SCH_STR.saidYes);
  } else if (kind === 'without' || kind === 'here') {
    const enc = encodeURIComponent, id = el.dataset.schedule, user = el.dataset.user;
    if (kind === 'without') await _recWrite(`without:${id}:${user}`, 'POST', _schPath(`/${enc(id)}/without/${enc(user)}`), null, errSel, SCH_STR.silentSaved);
    else await _recWrite(`here:${id}`, 'POST', _schPath(`/${enc(id)}/here`), null, errSel, SCH_STR.silentHereSaved);
  } else if (kind === 'stop') {
    await _recWrite(`schedule-stop:${_recGroupId}:${_recSchedule.current.id}`, 'POST', _schPath(), { kind: 'STOP' }, errSel, SCH_STR.sent);
  }
}
