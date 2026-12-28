'use strict';
// Browser-only fixture. It never touches a real Grafana, alert receiver or network.
const assert = require('node:assert/strict');
const {chromium} = require('playwright');
const path = require('node:path');

async function run() {
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.CHROME_BIN || undefined,
  });
  try {
    const boards = ['vip-infra', 'vip-pg-ha', 'vip-latency'];
    const events = boards.map(dashboard => ({
      state: 'firing', labels: {dashboard, alertname: dashboard, severity: 'critical'},
      activeAt: new Date().toISOString(), annotations: {summary: dashboard},
    }));
    for (const board of boards) {
      const page = await browser.newPage({viewport: {width: 1746, height: 983}});
      let alerts = [...events, {...events[0], state: 'pending'}];
      await page.route('**/*', route => route.request().url().endsWith('/api/v1/alerts')
        ? route.fulfill({json: {status: 'success', data: {alerts}}})
        : route.fulfill({contentType: 'text/html', body: '<body></body>'}));
      await page.goto('https://grafana.invalid/d/' + board + '/view?kiosk');
      await page.addScriptTag({path: path.join(__dirname, 'vip-alarms.js')});
      const card = page.locator('vip-active-alerts .card');
      await card.waitFor({timeout: 5000});
      assert.equal((await card.boundingBox()).width, 750);
      assert.deepEqual(await card.locator('article strong').allTextContents(), [board]);
      alerts = events.filter(e => e.labels.dashboard !== board);
      await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
      await card.waitFor({state: 'hidden', timeout: 5000});
      await page.close();
      console.log(board, 'scoped popup cleared');
    }
  } finally {
    await browser.close();
  }
}
run().catch(err => {console.error(err); process.exitCode = 1;});
