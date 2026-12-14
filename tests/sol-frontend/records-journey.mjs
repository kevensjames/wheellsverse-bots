// Record-only pilot flows F1-F3 in real Chromium, loopback only (Playwright).
//   node tests/sol-frontend/records-journey.mjs
//   RECORDS_SHOTS_DIR=/some/dir node tests/sol-frontend/records-journey.mjs   # also save screenshots
//
// Owner decisions 2026-11-30: members pay each other outside MYSOL; MYSOL keeps
// records only. Drives the real app (app.html + modules) against the records
// harness (harness.mjs, generateHarness({records: true})): three synthetic
// personas switched with the fixture-only persona bar, no real backend, auth,
// provider, money or PII.
//
// Loopback only: the static server binds 127.0.0.1 on a free port, and every
// browser request to any other host is blocked and counted (expected: none; the
// harness replaces window.fetch).
//
// Not evidence of native iOS, TestFlight or App Store behaviour. The phone pass
// below is a Chromium screen check at an iPhone-sized viewport only.
import { createServer } from 'node:http';
import { readFile, mkdir } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { dirname, join, normalize } from 'node:path';
import { generateHarness, RECORDS_HARNESS_URL_PATH, PERSONAS } from './harness.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const FRONTEND = join(HERE, '..', '..', 'frontend');
const MIME = { '.html': 'text/html', '.js': 'application/javascript', '.css': 'text/css', '.json': 'application/json', '.svg': 'image/svg+xml', '.webp': 'image/webp' };
const SHOTS = process.env.RECORDS_SHOTS_DIR || '';

let failures = 0;
const T = (name, cond) => { if (cond) console.log('  ✓', name); else { failures++; console.log('  ✗ FAIL:', name); } };

async function loadPlaywright() {
  try { return await import('playwright'); } catch {}
  return createRequire(import.meta.url)('playwright');   // NODE_PATH-installed copies
}

async function main() {
  let pw;
  try { pw = await loadPlaywright(); }
  catch { console.error('playwright not installed — run: npm i -D playwright && npx playwright install chromium'); process.exit(2); }
  const { chromium, devices } = pw;

  generateHarness({ records: true });
  const server = createServer(async (req, res) => {
    try {
      const path = decodeURIComponent(req.url.split('?')[0]);
      const file = normalize(join(FRONTEND, path));
      if (!file.startsWith(FRONTEND)) { res.writeHead(403).end(); return; }
      const body = await readFile(file);
      res.writeHead(200, { 'Content-Type': MIME[file.slice(file.lastIndexOf('.'))] || 'application/octet-stream' }).end(body);
    } catch { res.writeHead(404).end(); }
  });
  await new Promise(r => server.listen(0, '127.0.0.1', r));
  const { address, port } = server.address();
  T('static server is bound to 127.0.0.1 only', address === '127.0.0.1');
  const BASE = `http://127.0.0.1:${port}`;

  const browser = await chromium.launch();
  const offHost = [];
  const pageErrors = [], consoleErrors = [];
  async function newPage(options) {
    const ctx = await browser.newContext(options);
    await ctx.route('**/*', route => {
      const u = new URL(route.request().url());
      if (u.hostname === '127.0.0.1') return route.continue();
      offHost.push(u.host + u.pathname.slice(0, 40));
      return route.abort();
    });
    const page = await ctx.newPage();
    page.on('pageerror', e => pageErrors.push({ ctx: options && options.viewport ? options.viewport.width + 'px' : 'default', msg: String(e), stack: String(e && e.stack || '') }));
    page.on('console', m => { if (m.type() === 'error') consoleErrors.push(m.text()); });
    return { ctx, page };
  }
  // Viewport screenshots (a full-page one draws the fixed persona bar mid-page).
  const shot = async (page, name, target) => {
    if (!SHOTS) return;
    await mkdir(SHOTS, { recursive: true });
    if (target) await target.scrollIntoViewIfNeeded();
    await page.screenshot({ path: join(SHOTS, name) });
  };

  // ── Desktop pass: F1, F2, F3 across three personas ──────────────────────────
  const { ctx, page } = await newPage({ viewport: { width: 1280, height: 900 }, deviceScaleFactor: 2 });
  const as = async (persona) => {
    await page.click(`[data-testid="persona-${persona}"]`);
    await page.waitForLoadState('load');
    await page.waitForSelector('#page-records.active #recordsBody .rec-notice', { timeout: 5000 });
  };
  const entry = (name) => page.locator('.rec-entry', { has: page.locator('.rec-entry__who', { hasText: name }) });
  const report = async (amount) => {
    await page.fill('#recAmount', amount);
    await page.click('#recReportBtn');
  };

  await page.goto(`${BASE}${RECORDS_HARNESS_URL_PATH}`);
  await page.evaluate(() => { sessionStorage.clear(); });
  await as('organizer');
  const notice = await page.textContent('.rec-notice');
  T('records page shows the records-only notice', /outside MYSOL/.test(notice) && /never collects, holds or sends money/.test(notice));
  T('organizer sees the co-organizer control', await page.isVisible('[data-rec-coorg]'));
  await page.selectOption('#recCoSelect', PERSONAS.co_organizer.id);
  await page.click('[data-rec-action="co-set"]');
  await page.waitForSelector('.rec-coorg__now:has-text("Cora")');
  T('organizer designates Cora as co-organizer', true);

  // F1 by the organizer, then the refusal for their own report (F2 rule).
  await report('50');
  await entry('Olive').waitFor();
  T('the correction editor stays hidden until Correct is clicked', !(await entry('Olive').locator('.rec-correct').isVisible()));
  T('F1: organizer\'s $50.00 is recorded as Self-reported', /\$50\.00/.test(await entry('Olive').textContent()) && /Self-reported/.test(await entry('Olive').textContent()));
  await entry('Olive').locator('[data-rec-action="confirm"]').click();
  await entry('Olive').locator('[data-rec-err]:not([hidden])').waitFor();
  const refusal = await entry('Olive').locator('[data-rec-err]').textContent();
  T('F2: Confirm on your own report shows the refusal', /cannot confirm a payment you recorded/i.test(refusal));
  T('F2: the refused confirmation changed nothing', /Self-reported/.test(await entry('Olive').textContent()));
  await shot(page, 'records-desktop-organizer-refusal.png', entry('Olive'));

  // Member: F1, no Confirm, F3 dispute.
  await as('member');
  T('member sees no co-organizer control', !(await page.isVisible('[data-rec-coorg]')));
  await report('40.00');
  await entry('Ana').waitFor();
  T('F1: member reports $40.00 paid outside MYSOL', /\$40\.00/.test(await entry('Ana').textContent()) && /Self-reported/.test(await entry('Ana').textContent()));
  T('member never sees a Confirm button', (await page.locator('[data-rec-action="confirm"]').count()) === 0);
  await entry('Olive').locator('[data-rec-action="dispute"]').click();
  await page.waitForFunction(() => /Disputed/.test([...document.querySelectorAll('.rec-entry')].find(e => /Olive/.test(e.querySelector('.rec-entry__who')?.textContent || ''))?.textContent || ''));
  T('F3: member disputes the organizer\'s amount', /Disputed/.test(await entry('Olive').textContent()));

  // Organizer corrects; still cannot confirm the correction they made.
  await as('organizer');
  await entry('Olive').locator('[data-rec-action="correct"]').click();
  T('Correct opens the correction editor', await entry('Olive').locator('.rec-correct').isVisible());
  await entry('Olive').locator('[data-rec-amount]').fill('45');
  await entry('Olive').locator('[data-rec-action="save-correction"]').click();
  await page.waitForFunction(() => /\$45\.00/.test([...document.querySelectorAll('.rec-entry')].find(e => /Olive/.test(e.querySelector('.rec-entry__who')?.textContent || ''))?.textContent || ''));
  T('F3: organizer corrects the disputed entry to $45.00', /Self-reported/.test(await entry('Olive').textContent()));
  await entry('Olive').locator('[data-rec-action="confirm"]').click();
  await entry('Olive').locator('[data-rec-err]:not([hidden])').waitFor();
  T('F2: organizer cannot confirm their own correction', /cannot confirm/i.test(await entry('Olive').locator('[data-rec-err]').textContent()));

  // Co-organizer confirms both.
  await as('co_organizer');
  await entry('Olive').locator('[data-rec-action="confirm"]').click();
  await page.waitForFunction(() => /Confirmed/.test([...document.querySelectorAll('.rec-entry')].find(e => /Olive/.test(e.querySelector('.rec-entry__who')?.textContent || ''))?.textContent || ''));
  T('F2: co-organizer confirms the organizer\'s corrected entry', /Confirmed/.test(await entry('Olive').textContent()));
  await entry('Ana').locator('[data-rec-action="confirm"]').click();
  await page.waitForFunction(() => /Confirmed/.test([...document.querySelectorAll('.rec-entry')].find(e => /Ana/.test(e.querySelector('.rec-entry__who')?.textContent || ''))?.textContent || ''));
  T('F2: co-organizer confirms the member\'s report', true);

  // History: original, dispute, correction, confirmation, each with actor and time.
  await entry('Olive').locator('details[data-rec-history] summary').click();
  const lines = await entry('Olive').locator('details[data-rec-history] li').allTextContents();
  T('F3: history has four steps', lines.length === 4);
  T('F3: original kept — "Olive reported $50.00"', /^Olive reported \$50\.00/.test(lines[0] || ''));
  T('F3: dispute kept — "Ana disputed $50.00"', /^Ana disputed \$50\.00/.test(lines[1] || ''));
  T('F3: correction kept — "Olive corrected it to $45.00"', /^Olive corrected it to \$45\.00/.test(lines[2] || ''));
  T('F3: confirmation kept — "Cora confirmed $45.00"', /^Cora confirmed \$45\.00/.test(lines[3] || ''));
  T('F3: every step shows its time', lines.length === 4 && lines.every(l => /\b20\d\d\b/.test(l)));
  const bodyText = await page.textContent('#page-records');
  T('no money-movement wording on the records page', !/pay now|balance|send money|payout|wallet|deposit|withdraw|checkout/i.test(bodyText));
  await shot(page, 'records-desktop-history.png', entry('Olive'));
  await ctx.close();

  // ── Phone screen check (Chromium, iPhone-sized viewport; not native iOS) ────
  const phone = await newPage({ ...devices['iPhone 13'] });
  const p = phone.page;
  await p.goto(`${BASE}${RECORDS_HARNESS_URL_PATH}`);
  await p.evaluate(() => { sessionStorage.clear(); });
  await p.click('[data-testid="persona-member"]');
  await p.waitForLoadState('load');
  const bar = await p.locator('#fxPersonaBar').boundingBox();
  const btn = await p.locator('[data-testid="persona-co_organizer"]').boundingBox();
  T('phone: persona switch is on screen', !!bar && bar.y >= 0 && bar.width <= 390 + 1);
  T('phone: persona buttons are at least 44px tall', !!btn && btn.height >= 44);
  const overflow = await p.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  T('phone: no horizontal page scroll', overflow <= 1);
  await p.waitForSelector('#page-records.active .rec-notice', { timeout: 5000 });
  T('phone: records page opens after a persona switch', true);
  await p.fill('#recAmount', '25');
  await p.click('#recReportBtn');
  await p.locator('.rec-entry', { hasText: '$25.00' }).waitFor();
  T('phone: F1 report works at phone size', true);
  await shot(p, 'records-phone-member.png', p.locator('.rec-entry', { hasText: '$25.00' }));
  await phone.ctx.close();

  // Loopback only. The app's stylesheet asks for web fonts (fonts.googleapis.com);
  // those requests are blocked here and the page falls back to system fonts. Any
  // other off-host request (an API call above all) fails the run.
  const FONT_HOSTS = /^(fonts\.googleapis\.com|fonts\.gstatic\.com)\//;
  const unexpected = offHost.filter(h => !FONT_HOSTS.test(h));
  console.log('  · blocked off-host requests:', offHost.length ? [...new Set(offHost)].join(', ') : 'none');
  T('no request reached any host but 127.0.0.1 (all ' + offHost.length + ' off-host attempts blocked; web fonts only)', unexpected.length === 0);
  T('no API request was attempted (the harness serves every API call)', !offHost.some(h => /sol-api|railway\.app/.test(h)));
  // A blocked font logs one "Failed to load resource" console error each.
  const blockedLoads = consoleErrors.filter(m => m === 'Failed to load resource: net::ERR_FAILED');
  const otherConsole = consoleErrors.filter(m => m !== 'Failed to load resource: net::ERR_FAILED');
  T('console errors are only the blocked font loads', otherConsole.length === 0 && blockedLoads.length <= offHost.length);
  // The dashboard's decorative canvas (pages/dashboard.js SolOrb) can throw a
  // non-finite createRadialGradient error while a page reloads; it predates this
  // work and is reported, not counted. Every other page error fails the run.
  const known = pageErrors.filter(e => /pages\/dashboard\.js/.test(e.stack) && /createRadialGradient/.test(e.msg));
  const other = pageErrors.filter(e => !known.includes(e));
  if (known.length) console.log('  · known, unrelated (dashboard SolOrb):', known.length, 'page error(s) in', [...new Set(known.map(e => e.ctx))].join(', '), '::', known[0].stack.split('\n').slice(0, 3).join(' / '));
  T('no page errors outside the known dashboard canvas issue', other.length === 0);
  if (other.length) console.log(other);
  if (otherConsole.length) console.log(otherConsole);

  await browser.close();
  await new Promise(r => server.close(r));
  console.log(`\n${failures ? '✗ ' + failures + ' FAILURE(S)' : '✓ records journey passed'}`);
  process.exit(failures ? 1 : 0);
}

main().catch(e => { console.error(e); process.exit(1); });
