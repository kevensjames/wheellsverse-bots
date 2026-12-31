// Test branch only. Leaving a circle and going on without a silent member, in real
// Chromium at desktop and phone size, loopback only (Playwright). Same fixture as
// schedule-journey.mjs: made-up members, a mock backend in the page, no real API.
import { createServer } from 'node:http';
import { readFile, mkdir } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { dirname, join, normalize, sep } from 'node:path';
import { generateHarness, SCHEDULE_HARNESS_URL_PATH } from './harness.mjs';

const FRONTEND = join(dirname(fileURLToPath(import.meta.url)), '..', '..', 'frontend');
const MIME = { '.html': 'text/html', '.js': 'application/javascript', '.css': 'text/css', '.json': 'application/json', '.svg': 'image/svg+xml', '.webp': 'image/webp' };
const SHOTS = process.env.WALK_SHOTS_DIR || '';
let failures = 0, passed = 0, lastPage = null;
const T = (name, cond, extra = '') => {
  if (cond) { passed++; console.log('  ✓', name); } else { failures++; console.log('  ✗ FAIL:', name, extra); }
};

// Lowest text contrast inside a box, against the nearest solid background colors.
const contrast = (sel) => {
  const parse = (c) => { const m = c.match(/[\d.]+/g).map(Number); return { r: m[0], g: m[1], b: m[2], a: m[3] ?? 1 }; };
  const over = (t, u) => ({ r: t.r * t.a + u.r * (1 - t.a), g: t.g * t.a + u.g * (1 - t.a), b: t.b * t.a + u.b * (1 - t.a), a: 1 });
  const lum = ({ r, g, b }) => { const f = (v) => { v /= 255; return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; }; return .2126 * f(r) + .7152 * f(g) + .0722 * f(b); };
  const out = [];
  for (const box of document.querySelectorAll(sel)) for (const el of [box, ...box.querySelectorAll('*')]) {
    if (!el.getClientRects().length || ![...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim())) continue;
    const layers = []; let gradient = false;
    for (let e = el; e; e = e.parentElement) { const s = getComputedStyle(e); if (s.backgroundImage !== 'none') gradient = true; const c = parse(s.backgroundColor); if (c.a > 0) layers.push(c); if (c.a === 1) break; }
    const bg = layers.reverse().reduce((under, c) => over(c, under), { r: 255, g: 255, b: 255, a: 1 });
    const fg = over(parse(getComputedStyle(el).color), bg), [x, y] = [lum(fg), lum(bg)].sort((a, b) => b - a);
    out.push({ ratio: Math.round((x + .05) / (y + .05) * 100) / 100, gradient, how: getComputedStyle(el).color + ' on ' + getComputedStyle(el).backgroundColor, text: el.textContent.trim().slice(0, 50) });
  }
  return out.sort((a, b) => a.ratio - b.ratio)[0] || null;
};

async function main() {
  let pw;
  try { pw = await import('playwright').catch(() => createRequire(import.meta.url)('playwright')); }
  catch { console.error('playwright not installed'); process.exit(2); }
  const { chromium, devices } = pw;
  const server = createServer(async (req, res) => {
    try {
      const file = normalize(join(FRONTEND, decodeURIComponent(req.url.split('?')[0])));
      if (!file.startsWith(FRONTEND + sep)) { res.writeHead(403).end(); return; }
      const body = await readFile(file);
      res.writeHead(200, { 'Content-Type': MIME[file.slice(file.lastIndexOf('.'))] || 'application/octet-stream', 'Cache-Control': 'no-store' }).end(body);
    } catch { res.writeHead(404).end(); }
  });
  await new Promise(r => server.listen(0, '127.0.0.1', r));
  const URL_ = `http://127.0.0.1:${server.address().port}${SCHEDULE_HARNESS_URL_PATH}`;
  const browser = await chromium.launch();
  const offHost = [], pageErrors = [];
  const start = new Date(Date.now() + 5 * 864e5).toISOString().slice(0, 10);

  async function open(label, options) {
    const ctx = await browser.newContext(options);
    await ctx.route('**/*', route => {
      const u = new URL(route.request().url());
      if (u.hostname === '127.0.0.1') return route.continue();
      offHost.push(u.host);
      return route.abort();
    });
    const page = await ctx.newPage();
    page.setDefaultTimeout(6000);
    lastPage = page;
    page.on('pageerror', e => pageErrors.push(String(e && e.stack || e)));
    await page.goto(URL_);
    await page.evaluate(() => sessionStorage.clear());
    // The persona bar reloads the page; wait for the new page, not the old one.
    const as = async (persona, ready = '#page-records.active .sch') => {
      await page.evaluate(() => { window.__old = true; });
      await page.click(`[data-testid="persona-${persona}"]`);
      await page.waitForFunction(sel => !window.__old && !!document.querySelector(sel), ready);
    };
    const press = async (persona, action) => {
      await as(persona);
      await page.click(`[data-sch-action="${action}"]`);
      await page.locator(`[data-sch-action="${action}"]`).waitFor({ state: 'detached' });
    };
    const daysPass = (n) => page.evaluate(days => {
      const s = JSON.parse(sessionStorage.getItem('sol_fixture_records'));
      const back = (iso) => iso && new Date(Date.parse(iso) - days * 864e5).toISOString();
      for (const v of s.versions) { v.proposed_at = back(v.proposed_at); for (const x of v.notices || []) { x.opened_at = back(x.opened_at); x.answered_at = back(x.answered_at); } }
      sessionStorage.setItem('sol_fixture_records', JSON.stringify(s));
    }, n);
    const propose = async () => {
      await as('organizer');
      await page.click('#schForm > summary');
      await page.fill('#schAmount', '50');
      await page.fill('#schStart', start);
      await page.click('#schForm button[type="submit"]');
      await page.locator('.sch-proposal').waitFor();
    };
    const shot = async (name, sel) => {
      if (!SHOTS) return;
      await mkdir(SHOTS, { recursive: true });
      await page.locator(sel).first().scrollIntoViewIfNeeded();
      await page.screenshot({ path: join(SHOTS, `${label}-${name}.png`) });
    };
    const has = (sel) => page.locator(sel).count().then(n => n > 0);
    const text = (sel = '#recordsBody') => page.locator(sel).first().innerText().then(t => t.replace(/\s+/g, ' '));
    // Size, reach and reading of one box, as it stands on the screen.
    const looks = async (what, sel) => {
      T(`${label}: ${what}: the page doesn't scroll sideways`, await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth) <= 1);
      const m = await page.evaluate(async s => {
        const box = document.querySelector(s), r = box.getBoundingClientRect(), bad = [];
        for (const b of box.querySelectorAll('button')) {
          if (!b.getClientRects().length) continue;
          b.scrollIntoView({ block: 'end', behavior: 'instant' });
          await new Promise(x => requestAnimationFrame(() => requestAnimationFrame(x)));
          let q = b.getBoundingClientRect();
          // At the very end of the page nothing fixed may still cover the button.
          window.scrollTo({ top: document.documentElement.scrollHeight, behavior: 'instant' });
          await new Promise(x => requestAnimationFrame(() => requestAnimationFrame(x)));
          q = b.getBoundingClientRect();
          if (q.top < 0 || q.bottom > innerHeight) { b.scrollIntoView({ block: 'center', behavior: 'instant' }); q = b.getBoundingClientRect(); }
          const hit = document.elementFromPoint(q.left + q.width / 2, q.top + q.height / 2);
          if (q.height < 44 || q.left < 0 || q.right > innerWidth || !(hit === b || b.contains(hit)) || b.scrollWidth > b.clientWidth + 1) bad.push([b.textContent.trim(), Math.round(q.width) + 'x' + Math.round(q.height), hit && hit.className].join(' | '));
        }
        return { inside: r.left >= 0 && r.right <= innerWidth + 1, bad };
      }, sel);
      T(`${label}: ${what}: the box fits the screen`, m.inside);
      T(`${label}: ${what}: every button is 44px tall, whole and uncovered`, m.bad.length === 0, m.bad.join('; '));
      const c = await page.evaluate(contrast, sel);
      T(`${label}: ${what}: text contrast is at least 4.5 (lowest ${c && c.ratio}${c && c.gradient ? ', over a gradient' : ''})`, !!c && c.ratio >= 4.5, c && c.text + ' ' + c.how);
    };
    return { ctx, page, as, press, daysPass, propose, shot, has, text, looks };
  }
  const SIZES = [['desktop', { viewport: { width: 1280, height: 900 } }], ['phone', devices['iPhone 13']]];

  // ── Switched off, as the drafts ship ────────────────────────────────────────
  console.log('Switched off');
  generateHarness({ schedules: true });
  for (const [label, options] of SIZES) {
    const w = await open(label, options);
    await w.propose();
    await w.as('member');
    T(`${label}: off: no way to leave and no silent member rule on the page`, !await w.has('.rec-leave') && !/responding/.test(await w.text()) && /It counts only when every member agreed\./.test(await w.text()));
    await w.ctx.close();
  }

  // ── Leaving a circle ────────────────────────────────────────────────────────
  console.log('Leaving a circle');
  generateHarness({ schedules: true, leave: true });
  for (const [label, options] of SIZES) {
    const w = await open(label, options), { page } = w;
    await w.propose();
    T(`${label}: the organizer reads why there is no button`, /You organize this circle\./.test(await w.text('.rec-leave')) && !await w.has('#lvOpen'));
    await w.press('member', 'agree');
    await w.press('co_organizer', 'agree');
    // Ana records a payment for a turn that isn't hers.
    await w.as('member');
    await page.locator('.sch-turn').filter({ has: page.locator('.sch-turn__who', { hasNotText: 'Ana' }) }).first().locator('[data-sch-action="report"]').click();
    await page.click('#recReportBtn');
    await page.locator('.rec-entry').waitFor();

    await page.locator('#lvOpen').focus();
    await page.keyboard.press('Enter');
    await page.locator('#lvPanel').waitFor();
    T(`${label}: the question opens from the keyboard and takes the focus`, await page.evaluate(() => document.activeElement?.id) === 'lvQuestion' && !await page.locator('#lvOpen').isVisible());
    const asked = await w.text('#lvPanel');
    T(`${label}: it says leaving is final, what it does to the plan and what is recorded`, /can't rejoin this circle later/.test(asked) && /doesn't cancel anything you've agreed to pay/.test(asked) && /recorded as made by you: \$50\.00/.test(asked) && /Your turn \d, due/.test(asked), asked);
    await w.looks('leave question', '.rec-leave');
    await w.shot('leave-question', '#lvPanel');
    await page.click('[data-lv-action="stay"]');
    T(`${label}: "Stay" closes it and gives the focus back`, !await page.locator('#lvPanel').isVisible() && await page.evaluate(() => document.activeElement?.id) === 'lvOpen');

    // Slow the answer down, count the requests, and refuse the first one.
    await page.evaluate(() => {
      const real = window.fetch; window.__leaves = 0; window.__refuse = true;
      window.fetch = async (u, o) => {
        if (!/\/leave$/.test(String(u))) return real(u, o);
        window.__leaves++;
        await new Promise(r => setTimeout(r, 400));
        if (window.__refuse) { const d = { detail: 'Member 0aaa0002-0000-4000-8000-00000000a002 is busy' }; return { ok: false, status: 409, statusText: '', json: async () => d, text: async () => JSON.stringify(d) }; }
        return real(u, o);
      };
    });
    await page.click('#lvOpen');
    await page.click('[data-lv-action="leave"]');
    await page.locator('#lvErr:not([hidden])').waitFor();
    T(`${label}: a refusal is said in plain words, without an id, and Ana is still in`, await w.text('#lvErr') === 'You did not leave. Please try again.' && await w.has('.sch'));
    await w.shot('leave-refused', '#lvErr');
    await page.evaluate(() => { window.__refuse = false; window.__leaves = 0; });
    await page.dblclick('[data-lv-action="leave"]');
    await page.locator('#lvDone').waitFor();
    T(`${label}: a double tap sends one request`, await page.evaluate(() => window.__leaves) === 1);
    T(`${label}: the page says Ana left, and the focus goes there`, /^You left Synthetic records circle\./.test(await w.text('#lvDone')) && await page.evaluate(() => document.activeElement?.id) === 'lvDone');
    T(`${label}: the circle's records are closed to Ana now`, !await w.has('.sch') && !await w.has('.rec-entry') && /You are not in a record-only circle yet\./.test(await w.text()));
    const seen = await page.locator('#lvDone').evaluate(e => {
      document.getElementById('fxPersonaBar').style.visibility = 'hidden';   // the test's own bar; the app has nothing fixed there
      const r = e.getBoundingClientRect(), h = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
      return { ok: r.top >= 0 && r.bottom <= innerHeight && (h === e || e.contains(h)), at: `top ${Math.round(r.top)} bottom ${Math.round(r.bottom)} of ${innerHeight}, scrolled ${Math.round(scrollY)} of ${document.documentElement.scrollHeight}, there: ${h && (h.id || h.className || h.tagName)}` };
    });
    await page.evaluate(() => { document.getElementById('fxPersonaBar').style.visibility = ''; });
    T(`${label}: that message is on the screen, not hidden above it`, seen.ok, seen.at);
    await w.shot('left', '#lvDone');

    await w.as('co_organizer');
    T(`${label}: the others see that Ana left`, /Left this circle: Ana\./.test(await w.text('.rec-leave')) && /The members changed, so this schedule no longer fits\./.test(await w.text('.sch')));
    T(`${label}: Ana's record is still there`, await page.locator('.rec-entry', { hasText: 'Ana' }).count() === 1);
    await w.shot('others-after', '.rec-leave');
    await w.ctx.close();
  }

  // ── Going on without a silent member ────────────────────────────────────────
  console.log('A silent member');
  generateHarness({ silent: true, leave: true });
  for (const [label, options] of SIZES) {
    const w = await open(label, options), { page } = w;
    await w.propose();
    T(`${label}: the rule is said before anyone agrees: 7 days, then 3 more, three at least`, /does not answer for 7 days.*After 3 more days.*three at least/.test(await w.text('.sch-proposal')));
    await w.press('member', 'agree');
    await w.press('co_organizer', 'agree');
    T(`${label}: before 7 days there is a date and no button`, /you can mark them as not responding from/.test(await w.text('.sch-proposal')) && !await w.has('[data-sch-action="without"]'));
    await w.daysPass(7);
    await w.as('member');
    T(`${label}: after 7 days: MYSOL sends no message, Ben sees it too`, /MYSOL does not send them a message/.test(await w.text('.sch-silent')) && /Everyone sees this, Ben too\./.test(await w.text('.sch-silent')));
    await w.looks('mark a member', '.sch-silent');
    await w.shot('silent-can-mark', '.sch-silent');
    await w.press('member', 'without');
    T(`${label}: the notice names who opened it and who has not agreed`, /Ana \(you\) marked Ben as not responding/.test(await w.text('.sch-silent')) && /Not yet: Olive, Cora\./.test(await w.text('.sch-silent')));
    await w.as('fourth');
    T(`${label}: Ben reads what it means and has one tap to stop it`, /marked you as not responding/.test(await w.text('.sch-silent')) && /I'm here/.test(await w.text('.sch-silent')));
    await w.looks('the marked member', '.sch-silent');
    await w.shot('silent-ben', '.sch-silent');
    await page.click('[data-sch-action="here"]');
    await page.locator('[data-sch-action="here"]').waitFor({ state: 'detached' });
    T(`${label}: "I'm here" stops it and agrees to nothing`, !await w.has('.sch-silent') && await w.has('[data-sch-action="agree"]') && !/marked you/.test(await w.text('.sch')));

    await w.daysPass(7);
    for (const p of ['member', 'organizer', 'co_organizer']) await w.press(p, 'without');
    T(`${label}: all others agreed, 3 days not over: no button yet`, !await w.has('[data-sch-action="without"]') && await w.has('.sch-proposal'));
    await w.daysPass(3);
    await w.as('member');
    T(`${label}: after 3 more days there is a button to go on`, /Go on without Ben now/.test(await w.text('.sch-silent')));
    await w.looks('go on', '.sch-silent');
    await w.shot('silent-go-on', '.sch-silent');
    await page.click('[data-sch-action="without"]');
    await page.locator('.sch-turn').first().waitFor();
    T(`${label}: the schedule takes effect, and says without whose answer`, await page.locator('.sch-turn').count() === 4 && /It took effect without an answer from Ben\./.test(await w.text('.sch')) && !await w.has('.sch-proposal'));
    await w.as('fourth');
    T(`${label}: Ben reads that it took effect, and can still leave`, /This schedule took effect without your answer\./.test(await w.text('.sch')) && await w.has('#lvOpen'));
    await w.looks('Ben afterwards', '.sch');
    await w.shot('silent-ben-after', '.sch');
    await w.ctx.close();
  }

  T('no request reached another host (web fonts blocked)', offHost.every(h => /^fonts\.(googleapis|gstatic)\.com$/.test(h)), [...new Set(offHost)].join());
  const other = pageErrors.filter(e => !(/pages\/dashboard\.js/.test(e) && /createRadialGradient/.test(e)));
  T('no page errors outside the known dashboard canvas issue', other.length === 0, other.join('\n'));
  await browser.close();
  await new Promise(r => server.close(r));
  console.log(`\n${failures ? '✗ ' + failures + ' FAILURE(S)' : '✓ walk-through passed'}, ${passed} passed`);
  process.exit(failures ? 1 : 0);
}

main().catch(async e => {
  console.error('✗ FAIL: stopped:', String(e && e.stack || e));
  if (lastPage) console.log('✗ page then:', (await lastPage.locator('#recordsBody').innerText().catch(() => '?')).replace(/\s+/g, ' '));
  process.exit(1);
});
