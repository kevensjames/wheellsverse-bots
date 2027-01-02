// SOL member app — core/features.js
// Classic script (shared global scope); loaded FIRST by app.html, and by the
// public pages for the switches that concern them. Centralized
// feature flags. Every flag is OFF by default; a flagged surface (a nav entry,
// a route) appears only when its flag is true. Phase 3 Circle Catalog ships dark
// behind SOL_FEATURES.catalog until the real Phase 3 backend contract is live —
// see docs/sol/PHASE3_API_CONTRACT.md.
window.SOL_FEATURES = {
  catalog: false,   // Phase 3 — Circle Catalog browse (mock-backed; backend is a separate repo)
  password_reset: false,   // "Forgot your password?" on the sign-in page, and reset-password.html
  support_address: false,   // MySol's support address (core/support.js holds it) on the public pages
  record_only: false,   // Record-only circles: members pay outside MYSOL, MYSOL keeps records (pages/records.js)
  record_schedules: false,   // Turns and due dates on the Records page (pages/schedule.js); needs record_only too
  record_leave: false,   // Leaving a record-only circle, on the Records page (pages/leave.js); needs record_only too
  id_checks: false,   // Starting or continuing an ID check (pages/kyc.js); off, the page says checks are paused
};

// MySol's one price, $14 a month. A checkout may only start when the API quotes
// exactly this, so an older price on the server can never be charged from here.
const MEMBERSHIP_CENTS = 1400;

// Reveal flag-gated UI: any element with data-feature="X" is shown iff
// SOL_FEATURES.X is true. Elements ALSO carrying data-admin are shown only when
// the current member is an admin (backend-authoritative — this is UX-only; the
// backend enforces authz on every /admin call). Called at boot AND after `me`
// loads (init), since admin status isn't known until then.
function applyFeatureFlags() {
  document.querySelectorAll('[data-feature]').forEach((el) => {
    let on = !!(window.SOL_FEATURES && window.SOL_FEATURES[el.dataset.feature]);
    if (on && el.hasAttribute('data-admin')) on = isAdmin();
    if (on) el.removeAttribute('hidden');
    else el.setAttribute('hidden', '');
  });
}

// Guard for a flagged route/loader — true when the feature is enabled.
function featureOn(name) {
  return !!(window.SOL_FEATURES && window.SOL_FEATURES[name]);
}

// Admin gate (UX only — backend enforces authz). True when /auth/me marks the
// member an admin. Guarded so it's safe before `me` loads.
function isAdmin() {
  try { return !!(me && me.is_admin === true); } catch (e) { return false; }
}
