import { test } from '@e2e-dev/web';
import { expect } from 'e2e';

test('viewer traps keyboard focus and returns it to View screen on Escape', async ({ app, browser }) => {
  await app.open('/');
  await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
  await browser.locator('#login-form button').click();
  await expect(browser.locator('[data-select-profile]')).toHaveCount(2);
  await browser.evaluate(() => {
    const fetchReal = window.fetch;
    window.fetch = (url, options) => {
      if (url === '/api/v1/browser') return Promise.resolve(Response.json({ running: ['Studio Gmail'] }));
      if (String(url).endsWith('/page/tabs')) return Promise.resolve(Response.json({ tabs: [] }));
      if (String(url).endsWith('/page/screenshot')) return Promise.resolve(new Response('screenshot'));
      return fetchReal(url, options);
    };
  });
  await browser.locator('#sync-btn').click();
  const view = 'button[aria-label="View screen: Studio Gmail"]';
  await expect(browser.locator(view)).not.toHaveAttribute('disabled', '');
  await browser.evaluate((selector) => document.querySelector<HTMLElement>(selector)!.focus(), view);
  await browser.keyboard.press('Enter');
  await expect(browser.locator('#viewer')).toBeVisible();
  const active = () => browser.evaluate(() => document.activeElement?.closest('#viewer')?.id);
  expect(await active()).toBe('viewer');
  await browser.keyboard.press('Shift+Tab');
  expect(await active()).toBe('viewer');
  await browser.keyboard.press('Tab');
  expect(await active()).toBe('viewer');
  await browser.keyboard.press('Escape');
  await expect(browser.locator('#viewer')).not.toBeVisible();
  expect(await browser.evaluate(selector => document.activeElement?.matches(selector), view)).toBe(true);
});

test('viewer Enter navigation shows the landed address without replacing a new draft', async ({ app, browser }) => {
  await app.open('/');
  await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
  await browser.locator('#login-form button').click();
  await expect(browser.locator('[data-select-profile]')).toHaveCount(2);
  await browser.evaluate(() => {
    const fetchReal = window.fetch;
    let landed = 0;
    let finish: () => void;
    window.fetch = (url, options) => {
      if (url === '/api/v1/browser') return Promise.resolve(Response.json({ running: ['Studio Gmail'] }));
      if (String(url).endsWith('/page/tabs')) return Promise.resolve(Response.json({
        tabs: [{ index: 0, active: true, title: 'tab ' + landed, url: 'https://example.test/landed/' + landed }],
      }));
      if (String(url).endsWith('/page/screenshot')) return Promise.resolve(new Response('screenshot'));
      if (String(url).endsWith('/page/navigate')) return new Promise(resolve => {
        finish = () => {
          landed += 1;
          resolve(Response.json({ url: 'https://example.test/landed/' + landed, title: 'tab ' + landed }));
        };
      });
      return fetchReal(url, options);
    };
    Object.assign(window, { finishNavigation: () => finish() });
  });
  await browser.locator('#sync-btn').click();
  await browser.locator('button[aria-label="View screen: Studio Gmail"]').click();
  await expect(browser.locator('#v-tabs .active')).toHaveText('tab 0');
  const address = browser.locator('#v-url');
  const finish = () => browser.evaluate(() => (window as Window & { finishNavigation(): void }).finishNavigation());
  await address.fill('https://example.test/redirect');
  await address.press('Enter');
  await finish();
  await expect(browser.locator('#v-tabs .active')).toHaveText('tab 1');
  await expect(address).toHaveValue('https://example.test/landed/1');
  await address.fill('https://example.test/redirect-again');
  await address.press('Enter');
  await address.fill('https://example.test/draft');
  await finish();
  await expect(browser.locator('#v-tabs .active')).toHaveText('tab 2');
  await expect(address).toHaveValue('https://example.test/draft');
});

for (const draft of [false, true]) {
  test(draft ? 'viewer switches to the active tab address instead of the previous draft' :
    'viewer refreshes active tab after an action during an in-flight poll', async ({ app, browser }) => {
    await app.open('/');
    await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
    await browser.locator('#login-form button').click();
    await expect(browser.locator('[data-select-profile]')).toHaveCount(2);
    await browser.evaluate(() => {
      const fetchReal = window.fetch;
      const set = window.setInterval;
      let tick: () => void;
      let release: (() => void) | undefined;
      let hold = false;
      let active = 0;
      const screenshot = () => new Response('screenshot', { headers: { 'Content-Type': 'image/png' } });
      Object.assign(window, {
        setInterval(cb, ms) {
          if (ms === 2000) { tick = cb; return 90001; }
          return set(cb, ms);
        },
        fetch(url, options) {
          if (url === '/api/v1/browser') return Promise.resolve(Response.json({ running: ['Studio Gmail'] }));
          if (String(url).endsWith('/page/tabs')) return Promise.resolve(Response.json({
            tabs: ['first', 'second'].map((title, index) => ({
              index, title, active: index === active, url: 'https://example.test/' + title,
            })),
          }));
          if (String(url).endsWith('/page/tabs/1/select')) {
            active = 1;
            return Promise.resolve(Response.json({ success: true }));
          }
          if (String(url).endsWith('/page/screenshot')) {
            if (!hold) return Promise.resolve(screenshot());
            hold = false;
            return new Promise(resolve => { release = () => resolve(screenshot()); });
          }
          return fetchReal(url, options);
        },
        viewerPoll: {
          start() { hold = true; tick(); },
          async finish() {
            if (!release || active !== 1) throw new Error('tab selection did not overlap a poll');
            release();
          },
        },
      });
    });
    await browser.locator('#sync-btn').click();
    await browser.locator('button[aria-label="View screen: Studio Gmail"]').click();
    await expect(browser.locator('#v-tabs .active')).toHaveText('first');
    if (draft) await browser.locator('#v-url').fill('https://example.test/unsent');
    await browser.evaluate(() => (window as Window & { viewerPoll: { start(): void } }).viewerPoll.start());
    await browser.locator('#v-tabs button').nth(1).click();
    await browser.evaluate(() => (window as Window & { viewerPoll: { finish(): Promise<void> } }).viewerPoll.finish());
    await expect(browser.locator('#v-tabs .active')).toHaveText('second');
    await expect(browser.locator('#v-url')).toHaveValue('https://example.test/second');
  });
}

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
      let pollerStarted: () => void;
      const polling = new Promise<void>(resolve => { pollerStarted = resolve; });
      let release: () => void;
      let requests = 0;
      Object.assign(window, {
        setInterval(cb, ms) {
          const id = set(cb, ms);
          if (ms === 2000) { pollers.add(id); pollerStarted(); }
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
        viewerTest: { release: () => release(), polling, snapshot: () => [requests, pollers.size] },
      });
    });
    await browser.locator('#sync-btn').click();
    const view = browser.locator('button[aria-label="View screen: Studio Gmail"]');
    await view.click();
    await browser.locator('#v-close').click();
    if (reopen) await view.click();
    const result = await browser.evaluate(async (reopen) => {
      const { viewerTest } = window as Window & {
        viewerTest: { release(): void; polling: Promise<void>; snapshot(): number[] };
      };
      viewerTest.release();
      if (reopen) await viewerTest.polling;
      await new Promise(resolve => setTimeout(resolve, 0));
      return viewerTest.snapshot();
    }, reopen);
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
