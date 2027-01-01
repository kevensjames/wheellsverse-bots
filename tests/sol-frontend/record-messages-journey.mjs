// Messages of record-only circles in real Chromium, loopback only (Playwright).
//   node tests/sol-frontend/record-messages-journey.mjs
//   MESSAGES_SHOTS_DIR=/some/dir node tests/sol-frontend/record-messages-journey.mjs   # also save screenshots
//
// Drives the real app against the silent member harness (harness.mjs, --silent) with
// two circles and one message of each type: every message opens its own circle, and the
// Records page's line about a member who has not answered follows the server. Made-up
// data only. The static server binds 127.0.0.1 and every request to another host is
// blocked; only the web fonts are expected.
import { createServer } from 'node:http';
import { readFile, mkdir } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { dirname, join, normalize, sep } from 'node:path';
import { generateHarness, SCHEDULE_HARNESS_URL_PATH, FOURTH_PERSONA, RECORD_CIRCLE_ID } from './harness.mjs';

const FRONTEND = join(dirname(fileURLToPath(import.meta.url)), '..', '..', 'frontend');
const MIME = { '.html': 'text/html', '.js': 'application/javascript', '.css': 'text/css', '.json': 'application/json', '.svg': 'image/svg+xml', '.webp': 'image/webp' };
const SHOTS = process.env.MESSAGES_SHOTS_DIR || '';
const OTHER = '22222222-2222-4222-8222-222222222222';
const NAMES = { [RECORD_CIRCLE_ID]: 'Synthetic records circle', [OTHER]: 'Another records circle' };
// type, title, text (the server's own words, with a made-up date), still asks for something
const MESSAGES = [
  ['RECORD_SCHEDULE_PROPOSED', 'New schedule in your circle', 'Your circle has a new schedule. Please open it and answer by Jan 8. If you don\'t agree, tell your organizer.', true],
  ['RECORD_ANSWER_REMINDER', 'Your circle is waiting for your answer', 'Your circle is still waiting for your answer. Please answer by Jan 8.', true],
  ['RECORD_MARKED_SILENT', 'You were marked as not responding', 'You were marked as not responding. If you don\'t answer by Jan 11, the circle can go on without your answer.', true],
  ['RECORD_SCHEDULE_AGREED', 'Your circle\'s schedule is set', 'Everyone\'s turns and due dates are set. Open your circle to see yours.', false],
  ['RECORD_PAYMENT_DUE', 'Circle payment to make', 'You have a payment to make in your circle by Jan 15.', false],
  ['RECORD_PAYMENT_MISSED', 'Did you make your circle payment?', 'Your circle payment was due on Jan 15. If you paid, record it in the app.', true],
  ['RECORD_PAYMENT_RECORDED', 'A payment to confirm', 'A member says they paid you. Please confirm it or say it didn\'t arrive.', true],
  ['RECORD_PAYMENT_DISPUTED', 'A payment needs a look', 'A payment in your circle needs a look. Open the circle to see it.', true],
].map(([type, title, body, asks], i) => ({ type, title, body, asks, circle: i % 2 ? OTHER : RECORD_CIRCLE_ID,
  id: `3333333${i}-3333-4333-8333-333333333333` }));
let failures = 0;
const T = (name, cond) => { if (cond) console.log('  ✓', name); else { failures++; console.log('  ✗ FAIL:', name); } };

// In the page: one message of each type, a second circle (listed first, so the page's
// default is never the circle a test expects by luck), and the server's "messages on".
function fakeServer({ messages, other, otherName, circle, sends }) {
  const real = window.fetch, answer = (body) => ({ ok: true, status: 200, statusText: '', json: async () => body, text: async () => JSON.stringify(body) });
  window.fetch = async (u, o) => {
    const path = String(u).replace(/^https?:\/\/[^/]+/, '').split('?')[0];
    if (path.endsWith('/notifications')) {
      return answer({ unread_count: messages.length, notifications: messages.map((m, i) => ({ id: m.id, type: m.type, title: m.title, body: m.body,
        read_at: null, created_at: new Date(Date.now() - i * 36e5).toISOString(), related_group_id: m.circle, related_payment_id: null })) });
    }
    const r = await real(String(u).replace(other, circle), o);
    if (!r.ok) return r;
    const body = await r.json();
    if (path.endsWith('/groups')) { const g = body.find(x => x.id === circle); return answer(g ? [{ ...g, id: other, name: otherName }, ...body] : body); }
    if (path.includes(other) && body.group_name) return answer({ ...body, group_id: other, group_name: otherName });
    if (path.endsWith('/schedule') && body.choices && sends) body.choices.sends_messages = true;
    return answer(body);
  };
}

async function main() {
  let pw;
  try { pw = await import('playwright').catch(() => createRequire(import.meta.url)('playwright')); }
  catch { console.error('playwright not installed — run: npm i -D playwright && npx playwright install chromium'); process.exit(2); }
  const { chromium, devices } = pw;
  generateHarness({ silent: true });
  const server = createServer(async (req, res) => {
    try {
      const file = normalize(join(FRONTEND, decodeURIComponent(req.url.split('?')[0])));
      if (!file.startsWith(FRONTEND + sep)) { res.writeHead(403).end(); return; }
      const body = await readFile(file);
      res.writeHead(200, { 'Content-Type': MIME[file.slice(file.lastIndexOf('.'))] || 'application/octet-stream' }).end(body);
    } catch { res.writeHead(404).end(); }
  });
  await new Promise(r => server.listen(0, '127.0.0.1', r));
  const URL_ = `http://127.0.0.1:${server.address().port}${SCHEDULE_HARNESS_URL_PATH}`;
  const browser = await chromium.launch();
  const offHost = [], pageErrors = [];

  for (const [label, options] of [['desktop', { viewport: { width: 1280, height: 900 } }], ['phone', devices['iPhone 13']]]) {
    const ctx = await browser.newContext(options);
    await ctx.route('**/*', route => {
      const u = new URL(route.request().url());
      if (u.hostname === '127.0.0.1') return route.continue();
      offHost.push(u.host);
      return route.abort();
    });
    const page = await ctx.newPage();
    page.on('pageerror', e => pageErrors.push(String(e && e.stack || e)));
    await page.goto(URL_);
    await page.evaluate(() => sessionStorage.clear());
    const as = async (persona) => {
      await page.click(`[data-testid="persona-${persona}"]`);
      await page.waitForLoadState('load');
      await page.waitForSelector('#page-records.active .sch', { timeout: 5000 });
    };
    const pretend = (sends) => page.evaluate(fakeServer, { messages: MESSAGES, other: OTHER, otherName: NAMES[OTHER], circle: RECORD_CIRCLE_ID, sends });
    const shot = async (name) => {
      if (!SHOTS) return;
      await mkdir(SHOTS, { recursive: true });
      await page.screenshot({ path: join(SHOTS, `messages-${label}-${name}.png`), fullPage: true });
    };
    const fits = () => page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth <= 1);
    const inbox = async () => { await page.evaluate(() => nav('notifications')); await page.locator('#page-notifications.active .notif-item').first().waitFor({ timeout: 5000 }); };
    const card = (m) => page.locator('#page-notifications .notif-item', { has: page.getByText(m.title, { exact: true }) });

    await as('member');
    await pretend(false);
    await inbox();
    T(`${label}: one card for each message`, await page.locator('#page-notifications .notif-item').count() === MESSAGES.length);
    let words = true, marked = true, clipped = 0, small = 0;
    for (const m of MESSAGES) {
      const text = (await card(m).innerText()).replace(/\s+/g, ' ');
      if (!text.includes(m.body) || !/Circle/i.test(text)) words = false;
      if (/Action needed/i.test(text) !== m.asks) marked = false;
      clipped += await card(m).locator('.notif-item__title, .notif-item__body, .btn').evaluateAll(els => els.filter(e => e.scrollWidth > e.clientWidth + 1).length);
      small += await card(m).locator('.btn').evaluateAll(els => els.filter(e => e.getBoundingClientRect().height < 44).length);
    }
    T(`${label}: each card shows the whole message as a circle update`, words);
    T(`${label}: only messages that ask for something say "Action needed"`, marked);
    T(`${label}: no text is cut off`, clipped === 0);
    T(`${label}: buttons are at least 44px tall`, small === 0);
    T(`${label}: no horizontal page scroll on Notifications`, await fits());
    await shot('inbox');

    for (const [i, m] of MESSAGES.entries()) {
      if (i) await inbox();
      const button = card(m).getByRole('button', { name: 'Open circle' });
      if (i === 0) { await button.focus(); await page.keyboard.press('Enter'); } else await button.click();   // the first one with the keyboard
      const title = page.locator('#page-records.active .rec-circle', { hasText: NAMES[m.circle] });
      T(`${label}: ${m.type} opens ${NAMES[m.circle]}`, await title.waitFor({ timeout: 5000 }).then(() => true, () => false));
    }
    await shot('circle');
    await page.evaluate(() => { window.SOL_FEATURES.record_only = false; });
    await inbox();
    T(`${label}: with the feature off, the words show without a button`, await page.getByRole('button', { name: 'Open circle' }).count() === 0
      && await page.locator('#page-notifications .notif-item').count() === MESSAGES.length);

    // One last member has not answered for 7 days: what the others read.
    await as('organizer');
    await page.click('#schForm > summary');
    await page.fill('#schAmount', '50');
    await page.fill('#schStart', new Date(Date.now() + 5 * 864e5).toISOString().slice(0, 10));
    await page.click('#schForm button[type="submit"]');
    await page.locator('.sch').getByText(/waiting for agreement/).first().waitFor();
    for (const p of ['member', 'co_organizer']) { await as(p); await page.click('[data-sch-action="agree"]'); await page.locator('[data-sch-action="agree"]').waitFor({ state: 'detached' }); }
    await page.evaluate(() => {
      const s = JSON.parse(sessionStorage.getItem('sol_fixture_records'));
      for (const v of s.versions) v.proposed_at = new Date(Date.parse(v.proposed_at) - 7 * 864e5).toISOString();
      sessionStorage.setItem('sol_fixture_records', JSON.stringify(s));
    });
    await as('member');
    const box = page.locator('.sch-silent'), who = FOURTH_PERSONA.full_name.split(' ')[0];
    T(`${label}: messages off, the page says MYSOL sends none`, /MYSOL does not send them a message/.test(await box.innerText()));
    await pretend(true);
    await page.evaluate((id) => recPickCircle(id), RECORD_CIRCLE_ID);
    await box.getByText(/MYSOL sends messages, but people can miss them/).waitFor({ timeout: 5000 }).catch(() => {});
    const now = await box.innerText();
    T(`${label}: messages on, the page says so and names the member`, now.includes(who) && /MYSOL sends messages, but people can miss them/.test(now) && !/does not send/.test(now));
    T(`${label}: no horizontal page scroll on Records`, await fits());
    await shot('not-answered');
    await ctx.close();
  }
  T('no request reached another host (web fonts blocked)', offHost.every(h => /^fonts\.(googleapis|gstatic)\.com$/.test(h)));
  // The dashboard's decorative canvas can throw while a page reloads (known, see README).
  const other = pageErrors.filter(e => !(/pages\/dashboard\.js/.test(e) && /createRadialGradient/.test(e)));
  T('no page errors outside the known dashboard canvas issue', other.length === 0);
  if (other.length) console.log(other);
  await browser.close();
  await new Promise(r => server.close(r));
  console.log(`\n${failures ? '✗ ' + failures + ' FAILURE(S)' : '✓ record messages journey passed'}`);
  process.exit(failures ? 1 : 0);
}

main().catch(e => { console.error(e); process.exit(1); });
