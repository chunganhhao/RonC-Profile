import { test } from '@e2e-dev/web';
import { expect } from 'e2e';

for (const reopen of [false, true]) {
  test(`viewer ignores a screenshot from a closed session (reopen=${reopen})`, async ({ app, browser }) => {
    await app.open('/');
    await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
    await browser.locator('#login-form button').click();
    await expect(browser.locator('[data-select-profile]')).toHaveCount(2);
    await browser.evaluate(() => {
      const fetchReal = window.fetch;
      const set = window.setInterval;
      const clear = window.clearInterval;
      const pollers = new Set<number>();
      let release: () => void;
      let requests = 0;
      Object.assign(window, {
        setInterval(cb, ms) {
          const id = set(cb, ms);
          if (ms === 2000) pollers.add(id);
          return id;
        },
        clearInterval(id) {
          pollers.delete(id);
          clear(id);
        },
        fetch(url, options) {
          if (url === '/api/v1/browser') return Promise.resolve(Response.json({ running: ['Studio Gmail'] }));
          if (String(url).endsWith('/page/tabs')) return Promise.resolve(Response.json({ tabs: [] }));
          if (String(url).endsWith('/page/screenshot')) {
            requests++;
            if (requests === 1) return new Promise(resolve => {
              release = () => resolve(new Response('old screenshot', { status: 409 }));
            });
            return Promise.resolve(new Response('current screenshot', { headers: { 'Content-Type': 'image/png' } }));
          }
          return fetchReal(url, options);
        },
        viewerTest: { release: () => release(), snapshot: () => [requests, pollers.size] },
      });
    });
    await browser.locator('#sync-btn').click();
    const view = browser.locator('button[aria-label="View screen: Studio Gmail"]');
    await view.click();
    await browser.locator('#v-close').click();
    if (reopen) await view.click();
    const result = await browser.evaluate(async () => {
      const { viewerTest } = window as Window & {
        viewerTest: { release(): void; snapshot(): number[] };
      };
      viewerTest.release();
      await new Promise(resolve => setTimeout(resolve, 0));
      return viewerTest.snapshot();
    });
    expect(result).toEqual(reopen ? [2, 1] : [1, 0]);
    if (reopen) {
      await expect(browser.locator('#viewer')).toBeVisible();
      await expect(browser.locator('#v-screen')).toHaveAttribute('src', /^blob:/);
    } else {
      await expect(browser.locator('#viewer')).not.toBeVisible();
      await expect(browser.locator('#v-screen')).toHaveAttribute('src', '');
    }
  });
}
