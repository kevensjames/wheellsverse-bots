// Turns and due dates in real Chromium, loopback only (Playwright).
//   node tests/sol-frontend/schedule-journey.mjs
//   SCHEDULE_SHOTS_DIR=/some/dir node tests/sol-frontend/schedule-journey.mjs   # also save screenshots
//
// Drives the real app against the schedules harness (harness.mjs,
// generateHarness({ schedules: true })) with three synthetic personas: the
// organizer proposes, everyone agrees, a member reports a payment for a turn and
// the member whose turn it is confirms it; then a phone-sized check. No real
// backend, auth, provider, money or PII. The static server binds 127.0.0.1 and
// every request to another host is blocked; only the web fonts are expected.
import { createServer } from 'node:http';
import { readFile, mkdir } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { dirname, join, normalize, sep } from 'node:path';
import { generateHarness, SCHEDULE_HARNESS_URL_PATH } from './harness.mjs';

const FRONTEND = join(dirname(fileURLToPath(import.meta.url)), '..', '..', 'frontend');
const MIME = { '.html': 'text/html', '.js': 'application/javascript', '.css': 'text/css', '.json': 'application/json', '.svg': 'image/svg+xml', '.webp': 'image/webp' };
const SHOTS = process.env.SCHEDULE_SHOTS_DIR || '';
let failures = 0;
const T = (name, cond) => { if (cond) console.log('  ✓', name); else { failures++; console.log('  ✗ FAIL:', name); } };

async function main() {
  let pw;
  try { pw = await import('playwright').catch(() => createRequire(import.meta.url)('playwright')); }
  catch { console.error('playwright not installed — run: npm i -D playwright && npx playwright install chromium'); process.exit(2); }
  const { chromium, devices } = pw;
  generateHarness({ schedules: true });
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

  async function open(options) {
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
    const shot = async (name) => {
      if (!SHOTS) return;
      await mkdir(SHOTS, { recursive: true });
      await page.locator('.sch').scrollIntoViewIfNeeded();
      await page.screenshot({ path: join(SHOTS, name) });
    };
    return { ctx, page, as, shot, says: (re) => page.locator('.sch').getByText(re).first().waitFor({ timeout: 5000 }) };
  }
  const start = new Date(Date.now() + 5 * 864e5).toISOString().slice(0, 10);

  for (const [label, options] of [['desktop', { viewport: { width: 1280, height: 900 } }], ['phone', devices['iPhone 13']]]) {
    const { ctx, page, as, shot, says } = await open(options);
    await as('organizer');
    await page.click('#schForm > summary');
    await page.fill('#schAmount', '50');
    await page.fill('#schStart', start);
    // Move the last member to the top with the arrow button, twice.
    const last = await page.locator('#schOrder > li').last().getAttribute('data-name');
    for (let i = 0; i < 2; i++) await page.locator(`#schOrder > li[data-name="${last}"] [data-sch-action="up"]`).click();
    T(`${label}: the arrows move a member to the first turn`, await page.locator('#schOrder > li').first().getAttribute('data-name') === last);
    T(`${label}: the pressed arrow keeps the focus`, await page.evaluate(() => document.activeElement?.dataset.schAction === 'up'));
    await shot(`schedule-${label}-form.png`);
    await page.click('#schForm button[type="submit"]');
    await says(/waiting for agreement/);
    for (const p of ['member', 'co_organizer']) { await as(p); await page.click('[data-sch-action="agree"]'); await page.locator('[data-sch-action="agree"]').waitFor({ state: 'detached' }); }
    await says(/^Next turn: /);
    T(`${label}: the schedule is in effect once everyone agreed`, await page.locator('.sch-turn').count() === 3);
    await shot(`schedule-${label}-turns.png`);

    // Turn 1 is Cora's when she was moved up, so Ana pays and Cora confirms.
    const receiver = (await page.locator('.sch-turn__who').first().textContent()).includes('Cora') ? 'co_organizer' : 'member';
    await as(receiver === 'member' ? 'co_organizer' : 'member');
    await page.locator('.sch-turn').first().locator('[data-sch-action="report"]').click();
    T(`${label}: "Report my payment" fills amount and turn`, await page.inputValue('#recAmount') === '50.00' && (await page.inputValue('#recTurn')) !== '');
    await page.click('#recReportBtn');
    await page.locator('.rec-entry', { hasText: 'For turn 1' }).waitFor();
    await as(receiver);
    await page.locator('.rec-entry', { hasText: 'For turn 1' }).locator('[data-rec-action="confirm"]').click();
    await page.locator('.sch-turn').first().locator('[data-sch-payer="CONFIRMED"]').waitFor();
    T(`${label}: the member whose turn it is confirms the payment`, true);
    T(`${label}: no horizontal page scroll`, await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth) <= 1);
    const small = await page.locator('.sch .btn:visible').evaluateAll(els => els.filter(e => e.getBoundingClientRect().height < 44).length);
    T(`${label}: buttons are at least 44px tall`, small === 0);
    await ctx.close();
  }
  T('no request reached another host (web fonts blocked)', offHost.every(h => /^fonts\.(googleapis|gstatic)\.com$/.test(h)));
  // The dashboard's decorative canvas can throw while a page reloads (known, see README).
  const other = pageErrors.filter(e => !(/pages\/dashboard\.js/.test(e) && /createRadialGradient/.test(e)));
  T('no page errors outside the known dashboard canvas issue', other.length === 0);
  if (other.length) console.log(other);
  await browser.close();
  await new Promise(r => server.close(r));
  console.log(`\n${failures ? '✗ ' + failures + ' FAILURE(S)' : '✓ schedule journey passed'}`);
  process.exit(failures ? 1 : 0);
}

main().catch(e => { console.error(e); process.exit(1); });
