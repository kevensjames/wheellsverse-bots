# SOL member-app tests

Regression tests for the buildless, multi-file SOL member app (`frontend/sol/app/`).
The `.test.mjs` files and `static-checks.mjs` run with **zero dependencies**; the browser journeys need Playwright.

## Run

```bash
# Pure Node — no install, run these on every change:
node tests/sol-frontend/static-checks.mjs   # syntax + global-scope collisions
node tests/sol-frontend/guard.test.mjs       # SolGuard unit + concurrency
node tests/sol-frontend/route-abort.test.mjs # P3 money-safety: mutations never cancelled
node tests/sol-frontend/logout.test.mjs      # member sign-out: refresh revoked, no late token kept
node tests/sol-frontend/admin-logout.test.mjs # admin sign-out: refresh revoked, no silent refresh after
node tests/sol-frontend/session-tabs.test.mjs # several tabs: sign-out, refresh races, other users, back/forward cache
node tests/sol-frontend/login.test.mjs        # landing sign-in: a replaced session is recorded and revoked
node tests/sol-frontend/idempotency-key.test.mjs # pay, join and bank writes carry the API's Idempotency-Key
node tests/sol-frontend/membership.test.mjs   # the app shows one price, $14, and can't start a checkout at another
node tests/sol-frontend/site-3d.test.mjs      # public pages: the 3D scenes add up, no old prices, no dead links
node tests/sol-frontend/records-page.test.mjs # record-only records page (F1-F3) behind SOL_FEATURES.record_only
node tests/sol-frontend/schedule-page.test.mjs # turns and due dates behind SOL_FEATURES.record_schedules
node tests/sol-frontend/leave-page.test.mjs   # leaving a record-only circle behind SOL_FEATURES.record_leave (not at the same time as schedule-page: same test file)
node tests/sol-frontend/harness-records.test.mjs # records fixture: record routes (unknown -> 404), personas, persona switch

# Browser journeys — needs Playwright (a dev-only tool; the app stays buildless):
npm i -D playwright && npx playwright install chromium
node tests/sol-frontend/journeys.mjs
node tests/sol-frontend/records-journey.mjs   # F1-F3 across three personas, loopback only
node tests/sol-frontend/schedule-journey.mjs  # turns and due dates: propose, agree, report, confirm
```

## What each covers

| File | Deps | Covers |
|------|------|--------|
| `static-checks.mjs` | none | Reads the module load order from `app.html`; per-file `node --check`; **concatenation parse** (the critical guard for a shared-global-scope split — two files declaring the same top-level `let`/`const`/`class` parse alone but collide at load); duplicate top-level symbol scan; `core/session.js` is loaded first by `app.html` and `index.html`, and stored member tokens are deleted only by `logout()` (and replaced by a sign-in). |
| `guard.test.mjs` | none | Loads the real `core/guard.js` in a `vm` sandbox and asserts every `SolGuard` semantic: synchronous acquire, duplicate-drop, idempotent release, `run()`/`runFor()` release-in-`finally` on success + rejection + sync-throw, and per-record concurrency (record A never blocks record B). |
| `logout.test.mjs` | none | Loads the real `core/router.js` and `core/api.js` in a `vm` sandbox (`API` and `token` injected) with a scripted fetch (synthetic tokens). Sign-out clears both tokens, sends one `POST /auth/logout` with exactly `{refresh_token}` before redirecting, and survives a failing or slow revoke. A refresh in flight (in this tab or another tab sharing `localStorage`) stores nothing afterwards; the session it created is revoked when the refresh answers within the 3 s bound. `init()` keeps the session and tries again after a 5xx, 429, network error or a refresh that could not be done right now; any other failure goes to the sign-in page without deleting anything. Does not prove server-side revocation. |
| `admin-logout.test.mjs` | none | Loads the inline script of `admin.html` in a `vm` sandbox (`sessionStorage`, stub DOM). Admin sign-out clears the access and refresh tokens at once and revokes the refresh session (keepalive); no later 401 or in-flight refresh signs the admin back in, and a request from an earlier session (ended by sign-out, expiry or a new sign-in) is never refreshed or re-sent under the next one. A refresh that fails with 429, 5xx or a network error keeps the session; a sign-out also ends a duplicated tab's copy of the session (`BroadcastChannel` stub). Does not prove server-side revocation. |
| `session-tabs.test.mjs` | none | Loads the real `core/session.js` (when present), `core/state.js`, `core/router.js` and `core/api.js` once per tab in `vm` sandboxes sharing one mock browser and a mock backend that rotates refresh tokens on receipt. By default every tab sees every write at once (one synchronous Map); `lag: true` models Chromium's per-renderer copies, where another tab's writes arrive later and a tab's own write can land last. Sign-ins run the real `finishAuth()` of `index.html` on a newly loaded landing page (`rawSignIn` writes the two tokens only, like the landing page before this branch); pages share a `BroadcastChannel` stub; fetch honours `AbortSignal`. `deliverFirst(n)` delivers part of a held write (a torn read); `holdTab(t)`/`releaseTab(t)` keep one busy tab behind while the others catch up; a tab that navigates (href, reload) loses its pending non-keepalive fetches and sends nothing more, as a page that has gone (a back/forward-cache `pageshow` brings it back); `noSessionJs` loads a tab without `core/session.js` (an older `app.html`). Covers what a newly opened tab accepts after these races, pairs written by a tab still on an earlier version, a refresh answered after the 20 s bound, re-sends under another user's session or after a sign-out, two tabs refreshing at once (with the Web Locks stub, and without it), transient refresh failures, sign-out propagation, the back/forward cache and loading-time races. A model only: it does not prove server-side revocation or Firefox/Safari behaviour. Real cross-process timing is not covered here: the real-Chromium checks used for this work are in the review packets, not in this folder. |
| `login.test.mjs` | none | Loads the real `finishAuth()` of `index.html` (and `core/session.js`) in a `vm` sandbox. A sign-in that replaces a stored session records a sign-out for open app tabs, announces it on the `sol-auth` channel and revokes the replaced session (keepalive); every sign-in ends with the commit tag the app checks. |
| `idempotency-key.test.mjs` | none | Loads the real `core/router.js` and `core/api.js` (and the helper block of `admin.html`) in `vm` sandboxes with a recording fetch. Every write the Sol API protects (pay, bank, create and join a circle; five admin money writes) carries an `Idempotency-Key`; GETs and other writes carry none; each action gets its own key; a caller's own key is kept; the re-send after a token refresh reuses the same key. With `SOL_API_REPO` set it also reads the API's `_PROTECTED` list and checks every route is covered. Does not call the real API. |
| `membership.test.mjs` | none | Loads the real core and page scripts in a `vm` sandbox with a mock API. A member without a plan sees $14 and no checkout, whatever price the API returns; someone who still holds the old Premium plan can see and cancel it; an unknown status never claims there is no plan; the flag-hidden catalog starts a checkout only when the API quotes exactly 1400 cents; a circle's fee shows only when the circle stores one. |
| `site-3d.test.mjs` | none | Runs the public pages' 3D scenes (`assets/js/scenes.js`) through the real painter with a recording sink: every frame of every scene is finite, each person gets exactly one turn, every coin lands with the person whose turn it is, and moving between two steps never jumps. Also reads the four public pages: no old prices or percentage fee, one h1 each, and every local file, link and `#id` they point at exists. Does not judge how anything looks. |
| `records-page.test.mjs` | none | Loads the real `pages/records.js` in a `vm` sandbox with the real `esc()`/`fmt$()` from `core/api.js`, and checks the wiring as text: the Records entries and route are hidden unless `SOL_FEATURES.record_only` (off by default), and `api()` keeps the server's error detail. Covers whole-cent amount parsing (never a float), which actions each role sees per state (Confirm stays visible on a confirmer's own record so the server's refusal is shown), history lines with actor, amount and time, refusal texts, escaping of names, request keys, and that the page has no money-movement wording. |
| `schedule-page.test.mjs` | none | Loads the real `pages/records.js` and `pages/schedule.js` in a `vm` sandbox against the schedules fixture. With `SOL_FEATURES.record_schedules` off (the default) no schedule request is sent and nothing about turns is on the page. Covers proposing, agreeing, whose turn is next, due and past due as the server states them, reports naming their turn, the receiver confirming, a member who left after their turn, stopping, a proposal replaced meanwhile, refusal texts, escaping, wording (no balance, penalty, score or reminder), due dates in other time zones, and a schedule that does not load. |
| `leave-page.test.mjs` | none | Loads the real `pages/records.js`, `pages/schedule.js` and `pages/leave.js` in a `vm` sandbox against the same fixture. With `SOL_FEATURES.record_leave` off (the default) the Records page is unchanged. Covers the question before leaving, amounts that match the records by state, the organizer getting a reason instead of a button, one request per leave, what the others see afterwards with the records unchanged, refusals without internal ids, a lost answer, wording and escaping. Layout, focus and real clicks need a browser. |
| `journeys.mjs` | Playwright | Starts a static server, generates the mock harness, drives real Chromium through primary member journeys A–J (dashboard, KYC, bank, discover, timeline, premium, goals, notifications, community, trust) plus dialogs (`SolDialog`), guards (`SolGuard`), **P3 request cancellation** (GETs carry the route abort signal, mutations do not, in-flight GETs abort on nav), and **P4 circle-detail** (money math, no legacy badge, design-system classes, no PII). |
| `harness-records.test.mjs` | none | Runs the generated fixture scripts in a `vm`: unknown record routes answer 404 in both harness modes; the records harness mirrors the backend rules for F1-F3 (validation, replay, confirm by organizer or co-organizer only, never your own report or correction, dispute, correct, version conflicts); `/auth/me` follows the persona; records survive the persona reload; the switch is phone-sized and labelled test-only; every server here binds 127.0.0.1; the generated records harness is git-ignored. |
| `records-journey.mjs` | Playwright | Real Chromium through F1-F3 with the organizer, member and co-organizer personas (persona bar clicks), including the refusal shown for confirming your own report and your own correction, and the four-step history with actor and time; then a phone-sized screen check (Chromium, iPhone 13 viewport: not native iOS, TestFlight or App Store evidence). Static server on 127.0.0.1 (free port); every off-host request is blocked and listed: only the stylesheet's web fonts are expected, and an API request fails the run. `RECORDS_SHOTS_DIR=dir` saves screenshots. Known and reported, not counted: the dashboard's decorative canvas (`pages/dashboard.js` SolOrb) can keep animating after a fast navigation away and throw a non-finite `createRadialGradient` error. |
| `schedule-journey.mjs` | Playwright | Real Chromium, desktop and phone size: the organizer orders and proposes a schedule, everyone agrees, a member reports a payment for a turn and the member whose turn it is confirms it. Loopback only, as above. `SCHEDULE_SHOTS_DIR=dir` saves screenshots. |
| `harness.mjs` | none | Generates `frontend/sol/boot-test.html` (and, in records mode, `boot-test-records.html` with the record-only fixture, three personas and a fixture-only persona switch; in schedules mode, `boot-test-schedule.html` with the turns and due dates on top) = the current `app.html` + an injected query- and `AbortSignal`-aware **mock backend** with realistic response shapes. Imported by `journeys.mjs`; also runnable directly. |

## Why a mock, not the real backend

The real Sol API is a **separate repo** (deployed at `sol-api-production.up.railway.app`),
not part of this monorepo, so these journeys run against the enriched mock — which
matches the risk of a pure frontend change (the app's API calls are unchanged).
A real-backend authenticated E2E (real login, real API contract) is a valuable
future addition when that repo is available locally.

## The generated harness is not committed

`boot-test.html`, `boot-test-records.html` and `boot-test-schedule.html` are git-ignored: it embeds the internal API route map, which is
harmless locally but would be recon material if served in production. Only the
generator (`harness.mjs`) is committed. Never serve `boot-test.html` from prod.
