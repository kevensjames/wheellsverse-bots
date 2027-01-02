// SOL member app — pages/community-safety.js
// Classic script (shared global scope); loaded after pages/community.js.
// Blocking a member, the list of blocked members, and the messages that go with
// reporting and posting. Behind SOL_FEATURES.community_safety (off by default), and
// even then only when the server says it is on (GET /community/safety).
//
// Backend contract:
//   GET    /community/safety          → {enabled, posting_paused, support_email, answer_within_hours}
//   GET    /community/blocks          → [{user_id, blocked_at, first_name|null, circles:[name]}]
//   PUT    /community/blocks/{user}   → neither sees the other's posts and comments
//   DELETE /community/blocks/{user}
// A block never changes circles, due dates or payments. Member ids stay in
// _commAuthors / _commBlocked and never reach the page's markup.
const commSafety = { enabled: false, paused: false, support: '', hours: 24 };
const _commAuthors = {};   // post or comment ref → who wrote it
let _commBlocked = [];     // the blocked list, in page order
let _commBlockTarget = null;

function commSafetyOn() { return featureOn('community_safety') && commSafety.enabled; }

// The server's own words, for the refusals written for members. Anything else
// goes through safeError(), so no technical text is ever shown.
const COMM_SAID_BY_SERVER = ['text_not_allowed', 'link_not_allowed', 'posting_paused', 'too_many_reports'];
function commErrorText(e) {
  const d = e && e.detail;
  if (d && COMM_SAID_BY_SERVER.includes(d.error) && typeof d.message === 'string') return d.message;
  return safeError(e);
}

// Visible and announced.
function commNotice(msg) {
  commAnnounce(msg);
  const el = document.getElementById('commNotice');
  if (el) { el.textContent = msg; el.hidden = !msg; }
}

// Asked each time the page loads. An older server, or one with this switched off,
// leaves the page as it was.
async function commLoadSafety() {
  commSafety.enabled = false; commSafety.paused = false;
  if (!featureOn('community_safety')) return;
  try {
    const s = await api('/community/safety');
    if (s && s.enabled === true) {
      commSafety.enabled = true;
      commSafety.paused = s.posting_paused === true;
      commSafety.support = typeof s.support_email === 'string' ? s.support_email : '';
      if (Number.isInteger(s.answer_within_hours)) commSafety.hours = s.answer_within_hours;
    }
  } catch (_) { /* stays off */ }
  commRenderSafety();
  if (commSafety.enabled) commLoadBlocked();                // on its own: the feed doesn't wait for it
}

function commRenderSafety() {
  const on = commSafetyOn();
  const box = document.getElementById('commBlocked'); if (box) box.hidden = !on;
  const line = document.getElementById('commSupportLine');
  if (line) {
    line.hidden = !on || !commSafety.support;
    if (!line.hidden) line.innerHTML = `We aim to answer reports within ${esc(commSafety.hours)} hours. For anything urgent, write to <a href="mailto:${esc(commSafety.support)}">${esc(commSafety.support)}</a>.`;
  }
  const paused = on && commSafety.paused;
  const note = document.getElementById('commPaused');
  if (note) {
    note.hidden = !paused;
    note.textContent = paused ? `You can't post right now. Your circles and payments are not affected.${commSafety.support ? ` Questions: ${commSafety.support}` : ''}` : '';
  }
  for (const id of ['feedBody', 'feedBtn']) { const el = document.getElementById(id); if (el) el.disabled = paused; }
}

// The button next to Report. Nothing on your own posts, or while this is off.
function commBlockButton(ref, authorId, cls) {
  if (!commSafetyOn() || !_isUuid(ref) || !_isUuid(authorId)) return '';
  _commAuthors[ref] = authorId;
  return `<button type="button" class="${cls}" onclick="openBlockDialog('${esc(ref)}',this)">Block this member</button>`;
}

function commReportThanks(r) {
  if (!commSafetyOn()) return null;
  const when = `We'll look at it within ${commSafety.hours} hours.`;
  return r && r.already_reported ? `You already reported this. ${when}` : `Thanks for your report. ${when}`;
}

// ── Block dialog ──────────────────────────────────────────────────────────────
function openBlockDialog(ref, trigger) {
  if (!_commAuthors[ref]) return;
  const comment = !commState.posts.some(p => p.ref === ref);
  _commBlockTarget = { ref, type: comment ? 'COMMENT' : 'POST' };
  const err = document.getElementById('commBlockErr'); if (err) err.style.display = 'none';
  const also = document.getElementById('commBlockReport'); if (also) also.checked = true;
  const btn = document.getElementById('commBlockSubmit'); if (btn) { btn.disabled = false; btn.textContent = 'Block'; }
  SolDialog.open('commBlockDialog', { opener: trigger || document.activeElement, onClose: () => { _commBlockTarget = null; } });
}
function closeBlockDialog() { SolDialog.close('commBlockDialog'); _commBlockTarget = null; }

async function submitBlock() {
  if (!_commBlockTarget || !SolGuard.acquire('community:block')) return;
  const { ref, type } = _commBlockTarget;
  const dlg = document.getElementById('commBlockDialog'), btn = document.getElementById('commBlockSubmit');
  const err = document.getElementById('commBlockErr'), also = document.getElementById('commBlockReport');
  dlg.dataset.busy = '1';
  if (err) err.style.display = 'none';
  if (btn) { btn.disabled = true; btn.textContent = 'Blocking…'; }
  try {
    await api(`/community/blocks/${_commAuthors[ref]}`, { method: 'PUT' });
    let said = "Member blocked. You won't see each other's posts or comments.";
    if (also && also.checked) {
      try {
        await api('/community/report', { method: 'POST', body: JSON.stringify({ target_type: type, target_id: ref, reason: 'Sent when blocking this member' }) });
        said += ` We'll look at what they wrote within ${commSafety.hours} hours.`;
      } catch (e) { said += ` Your report didn't go through: ${commErrorText(e)}`; }
    }
    dlg.dataset.busy = '0'; closeBlockDialog();
    await loadCommunity();
    commNotice(said);
    const back = document.getElementById('commF-all'); if (back) back.focus();   // the button that opened this is gone
  } catch (e) {
    dlg.dataset.busy = '0';
    if (err) { err.textContent = commErrorText(e); err.style.display = 'block'; }
    if (btn) { btn.disabled = false; btn.textContent = 'Block'; }
  } finally { SolGuard.release('community:block'); }
}

// ── Blocked members ───────────────────────────────────────────────────────────
async function commLoadBlocked() {
  const el = document.getElementById('commBlockedList');
  if (!el) return;
  try {
    const rows = await api('/community/blocks');
    _commBlocked = (Array.isArray(rows) ? rows : []).filter(r => r && _isUuid(r.user_id));
    el.innerHTML = _commBlocked.length ? _commBlocked.map(commBlockedRow).join('') : '<li class="comm-comments__empty">You haven\'t blocked anyone.</li>';
  } catch (_) {
    el.innerHTML = '<li class="comm-comments__empty">This list isn\'t available right now.</li>';
  }
}
function commBlockedRow(r, i) {
  const name = typeof r.first_name === 'string' && r.first_name ? r.first_name : 'SOL member';
  const circles = (Array.isArray(r.circles) ? r.circles : []).filter(c => typeof c === 'string');
  const where = circles.length ? ` in ${circles.join(', ')}` : '';
  const day = fmtDate(r.blocked_at);
  return `<li class="comm-blocked__row"><span><strong>${esc(name)}</strong>${esc(where)}${day ? `<span class="comm-comment__meta">Blocked ${esc(day)}</span>` : ''}</span>
    <button type="button" class="btn btn-ghost btn--sm" aria-label="Unblock ${esc(name)}" onclick="commUnblock(${i},this)">Unblock</button></li>`;
}
async function commUnblock(i, btn) {
  const row = _commBlocked[i];
  if (!row || !SolGuard.acquire('community:block')) return;
  if (btn) btn.disabled = true;
  try {
    await api(`/community/blocks/${row.user_id}`, { method: 'DELETE' });
    await loadCommunity();
    commNotice("Member unblocked. You'll see each other's posts and comments again.");
    const head = document.getElementById('commBlockedHead'); if (head) head.focus();
  } catch (e) {
    commNotice(commErrorText(e));
    if (btn) btn.disabled = false;
  } finally { SolGuard.release('community:block'); }
}
