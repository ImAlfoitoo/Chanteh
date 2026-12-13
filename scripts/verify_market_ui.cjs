/* Isolated headless Chromium smoke test; no personal profile or Telegram sends.
 * Install Playwright separately and set NODE_PATH if it is outside this project.
 * Usage: node scripts/verify_market_ui.cjs [origin] [output-directory]
 */
const { chromium } = require('playwright');
const fs = require('node:fs/promises');
const path = require('node:path');
const assert = require('node:assert/strict');

async function run() {
  const origin = process.argv[2] || 'http://127.0.0.1:7860';
  const output = path.resolve(process.argv[3] || 'docs/verification/task3-final');
  await fs.mkdir(output, { recursive: true });
  const browser = await chromium.launch({ headless: true });
  const report = { checked_at: new Date().toISOString(), origin, profile: 'isolated temporary Chromium', views: [] };
  try {
    for (const width of [390, 320, 1280]) {
      const context = await browser.newContext({ viewport: { width, height: 844 }, deviceScaleFactor: 1,
        isMobile: width < 600, hasTouch: width < 600, reducedMotion: 'reduce' });
      const page = await context.newPage();
      const errors = [], csp = [], optionalFailures = [];
      page.on('pageerror', error => errors.push(String(error)));
      page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
      page.on('requestfailed', request => {
        if (request.url().startsWith('https://telegram.org/')) optionalFailures.push(request.failure()?.errorText);
      });
      await page.addInitScript(() => {
        window.__csp = [];
        document.addEventListener('securitypolicyviolation', event => window.__csp.push({
          directive: event.violatedDirective, blocked: event.blockedURI,
        }));
      });
      const marketResponse = page.waitForResponse(response => response.url() === origin + '/api/market');
      await page.goto(origin + '/miniapp', { waitUntil: 'domcontentloaded' });
      const snapshot = await (await marketResponse).json();
      assert(snapshot.coins.length && snapshot.everyday.length, 'Live prices must be present for UI verification');
      await page.waitForFunction(() => !document.querySelector('#refresh-market').disabled);
      await page.evaluate(() => document.fonts.ready);
      const layout = async () => page.evaluate(() => ({ width: window.innerWidth, scroll: document.documentElement.scrollWidth }));
      const everydayLayout = await layout();
      assert(everydayLayout.scroll <= width, JSON.stringify(everydayLayout));
      for (const quote of snapshot.everyday.filter(q => q.source === 'TGJU')) {
        const time = page.locator('.price-card').filter({ has: page.getByRole('heading', { name: quote.code === 'GOLD18' ? 'طلای ۱۸ عیار' : quote.name, exact: true }) }).locator('time').first();
        assert.equal(await time.getAttribute('datetime'), quote.updated_at);
      }
      const amount = page.locator('#amount'), from = page.locator('#from-unit'), to = page.locator('#to-unit');
      const calculator = [];
      for (const [value, source, target] of [['۱۰۰', 'USD', 'TOMAN'], ['۱', 'GOLD18', 'USDT'], ['۲', 'BTC', 'ETH']]) {
        await from.selectOption(source); await to.selectOption(target);
        const requests = [];
        const listener = request => requests.push(request.url());
        page.on('request', listener);
        await amount.fill(value);
        const actual = await page.locator('.result-value').textContent();
        const expected = await page.evaluate(async ({ snapshot, value, source, target }) => {
          const { convertAmount, parseAmount } = await import('/miniapp/assets/market/converter.js');
          return convertAmount(snapshot, parseAmount(value), source, target);
        }, { snapshot, value, source, target });
        page.off('request', listener);
        assert(!requests.some(url => url.includes('/api/market')), 'Typing must not request prices');
        if (expected.status === 'ok') assert(/[۰-۹]/u.test(actual), actual);
        else assert(actual.includes('نرخ'), actual);
        calculator.push({ source, target, result: actual, status: expected.status, market_requests_on_input: 0 });
      }
      await page.screenshot({ path: path.join(output, `market-${width}.png`), fullPage: true });
      const historyResponse = page.waitForResponse(response => response.url().includes('/api/market/history?symbol=BTC&days=7'));
      await page.getByRole('tab', { name: 'رمزارزها' }).click();
      const history = await (await historyResponse).json();
      assert.equal(history.status, 'ok');
      assert.equal(history.source, snapshot.trader_source);
      await page.waitForFunction(() => Object.values(window.Chart?.instances || {}).some(chart => chart.data.datasets[0].data.length > 1));
      const chart = await page.evaluate(() => {
        const chart = Object.values(window.Chart.instances)[0];
        return { points: chart.data.datasets[0].data.length, width: chart.width, height: chart.height,
          currency: document.querySelector('.chart-price').textContent, source: document.querySelector('.chart-source').textContent };
      });
      await page.locator('canvas').focus(); await page.keyboard.press('Home');
      const first = await page.locator('.chart-readout time').getAttribute('datetime');
      await page.keyboard.press('End');
      const last = await page.locator('.chart-readout time').getAttribute('datetime');
      assert.notEqual(first, last);
      const cryptoLayout = await layout();
      assert(cryptoLayout.scroll <= width, JSON.stringify(cryptoLayout));
      await page.screenshot({ path: path.join(output, `traders-${width}.png`), fullPage: true });
      csp.push(...await page.evaluate(() => window.__csp));
      // The Telegram SDK is optional outside Telegram; record transport failures separately.
      const appErrors = errors.filter(error => !error.includes('telegram.org/js/telegram-web-app.js') &&
        !optionalFailures.some(reason => reason && error.includes(reason)));
      assert.equal(appErrors.length, 0, JSON.stringify(appErrors));
      assert.equal(csp.length, 0, JSON.stringify(csp));
      report.views.push({ width, everydayLayout, cryptoLayout, calculator, chart, keyboard_chart: true,
        errors: appErrors, optional_sdk_transport_failures: optionalFailures, csp });
      await context.close();
    }
    report.result = 'PASS';
    await fs.writeFile(path.join(output, 'browser.json'), JSON.stringify(report, null, 2) + '\n');
    console.log(JSON.stringify(report, null, 2));
  } finally { await browser.close(); }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
