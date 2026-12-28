import { test, type Browser } from '@e2e-dev/web';
import { expect } from 'e2e';

test('viewer uses the active tab reload endpoint instead of pressing F5', async ({ app, browser }) => {
  await app.open('/');
  await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
  await browser.locator('#login-form button').click();
  await browser.evaluate(() => {
    const png = Uint8Array.from(
      atob('iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAADElEQVR4nGNgGB4AAADIAAGtQHYiAAAAAElFTkSuQmCC'),
      c => c.charCodeAt(0),
    );
    const realFetch = window.fetch;
    const calls: string[] = [];
    Object.assign(window, { reloadCalls: calls });
    window.fetch = (url, options) => {
      if (url === '/api/v1/browser') return Promise.resolve(Response.json({ running: ['Studio Gmail'] }));
      if (String(url).endsWith('/page/tabs')) return Promise.resolve(Response.json({ tabs: [] }));
      if (String(url).endsWith('/page/stream')) return Promise.resolve(new Response(null, { status: 501 }));
      if (String(url).endsWith('/page/screenshot')) return Promise.resolve(new Response(png, { headers: { 'Content-Type': 'image/png' } }));
      if (/\/page\/(reload|press)$/.test(String(url))) {
        calls.push(`${options?.method} ${String(url).split('/').at(-1)}`);
        return Promise.resolve(Response.json({}));
      }
      return realFetch(url, options);
    };
  });
  await browser.locator('#sync-btn').click();
  await browser.locator('[data-view-profile="Studio Gmail"]').click();
  await browser.locator('#v-reload').click();
  expect(await browser.evaluate(() => (window as Window & { reloadCalls: string[] }).reloadCalls)).toEqual(['POST reload']);
});

test('viewer explains why a running desktop browser cannot be viewed', async ({ app, browser }) => {
  await app.open('/');
  await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
  await browser.locator('#login-form button').click();
  await expect(browser.locator('[data-select-profile]')).toHaveCount(2);
  await browser.evaluate(() => {
    const fetchReal = window.fetch;
    window.fetch = (url, options) => {
      if (url === '/api/v1/browser') return Promise.resolve(Response.json({ running: ['Studio Gmail'] }));
      if (String(url).endsWith('/page/stream')) return Promise.resolve(new Response(null, { status: 501 }));
      if (String(url).endsWith('/page/screenshot')) return Promise.resolve(Response.json(
        { detail: 'Browser was launched in no-CDP manual mode (page control disabled).' },
        { status: 409, headers: { 'X-Browser-Error-Code': 'no_cdp_mode' } },
      ));
      return fetchReal(url, options);
    };
  });
  await browser.locator('#sync-btn').click();
  const view = 'button[aria-label="View screen: Studio Gmail"]';
  await browser.locator(view).press('Enter');
  await expect(browser.locator('#toast span')).toHaveText(
    'This profile was launched in the desktop app. Stop it and launch it from the web panel or API to view its screen.',
  );
  await expect(browser.locator('#viewer')).not.toBeVisible();
  await expect(browser.locator(view)).not.toHaveAttribute('disabled', '');
  expect(await browser.evaluate(selector => document.activeElement?.matches(selector), view)).toBe(true);
});

test('viewer traps keyboard focus and returns it to View screen on Escape', async ({ app, browser }) => {
  await app.open('/');
  await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
  await browser.locator('#login-form button').click();
  await expect(browser.locator('[data-select-profile]')).toHaveCount(2);
  await browser.evaluate(() => {
    const png = Uint8Array.from(
      atob('iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAADElEQVR4nGNgGB4AAADIAAGtQHYiAAAAAElFTkSuQmCC'),
      c => c.charCodeAt(0),
    );
    const fetchReal = window.fetch;
    window.fetch = (url, options) => {
      if (url === '/api/v1/browser') return Promise.resolve(Response.json({ running: ['Studio Gmail'] }));
      if (String(url).endsWith('/page/tabs')) return Promise.resolve(Response.json({ tabs: [] }));
      if (String(url).endsWith('/page/stream')) return Promise.resolve(new Response(null, { status: 501 }));
      if (String(url).endsWith('/page/screenshot')) return Promise.resolve(new Response(png, { headers: { 'Content-Type': 'image/png' } }));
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
    const png = Uint8Array.from(
      atob('iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAADElEQVR4nGNgGB4AAADIAAGtQHYiAAAAAElFTkSuQmCC'),
      c => c.charCodeAt(0),
    );
    const fetchReal = window.fetch;
    let landed = 0;
    let finish: () => void;
    window.fetch = (url, options) => {
      if (url === '/api/v1/browser') return Promise.resolve(Response.json({ running: ['Studio Gmail'] }));
      if (String(url).endsWith('/page/tabs')) return Promise.resolve(Response.json({
        tabs: [{ index: 0, active: true, title: 'tab ' + landed, url: 'https://example.test/landed/' + landed }],
      }));
      if (String(url).endsWith('/page/stream')) return Promise.resolve(new Response(null, { status: 501 }));
      if (String(url).endsWith('/page/screenshot')) return Promise.resolve(new Response(png, { headers: { 'Content-Type': 'image/png' } }));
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
      const png = Uint8Array.from(
        atob('iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAADElEQVR4nGNgGB4AAADIAAGtQHYiAAAAAElFTkSuQmCC'),
        c => c.charCodeAt(0),
      );
      const fetchReal = window.fetch;
      const set = window.setInterval;
      let tick: () => void;
      let pollingStarted: () => void;
      const pollingReady = new Promise<void>(resolve => { pollingStarted = resolve; });
      let release: (() => void) | undefined;
      let hold = false;
      let active = 0;
      const screenshot = () => new Response(png, { headers: { 'Content-Type': 'image/png' } });
      Object.assign(window, {
        setInterval(cb, ms) {
          if (ms === 1100) { tick = cb; pollingStarted(); return 90001; }
          return set(cb, ms);
        },
        fetch(url, options) {
          if (url === '/api/v1/browser') return Promise.resolve(Response.json({ running: ['Studio Gmail'] }));
          if (String(url).endsWith('/page/stream')) return Promise.resolve(new Response(null, { status: 501 }));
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
          async start() { await pollingReady; hold = true; tick(); },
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
    await browser.evaluate(() => (window as Window & { viewerPoll: { start(): Promise<void> } }).viewerPoll.start());
    await browser.locator('#v-tabs button').nth(1).click();
    await browser.evaluate(() => (window as Window & { viewerPoll: { finish(): Promise<void> } }).viewerPoll.finish());
    await expect(browser.locator('#v-tabs .active')).toHaveText('second');
    await expect(browser.locator('#v-url')).toHaveValue('https://example.test/second');
  });
}

function viewerTabChanges() {
  const png = Uint8Array.from(
    atob('iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAADElEQVR4nGNgGB4AAADIAAGtQHYiAAAAAElFTkSuQmCC'),
    c => c.charCodeAt(0),
  );
  const fetchReal = window.fetch;
  const set = window.setInterval;
  let tick: () => void;
  let pollingStarted: () => void;
  const pollingReady = new Promise<void>(resolve => { pollingStarted = resolve; });
  let active = 0;
  let revision = 0;
  let tabsRequests = 0;
  const tabs = [
    { index: 0, url: 'https://example.test/first', title: 'First' },
    { index: 1, url: 'https://example.test/second', title: 'Second' },
  ];
  Object.assign(window, {
    setInterval(cb: () => void, ms: number) {
      if (ms === 1100) { tick = cb; pollingStarted(); return 90002; }
      return set(cb, ms);
    },
    fetch(url: string, options?: RequestInit) {
      if (url === '/api/v1/browser') return Promise.resolve(Response.json({ running: ['Studio Gmail'] }));
      if (url.endsWith('/page/stream')) return Promise.resolve(new Response(null, { status: 501 }));
      if (url.endsWith('/page/screenshot')) return Promise.resolve(new Response(png, {
        headers: { 'Content-Type': 'image/png', 'X-Viewer-Tabs-Revision': String(revision) },
      }));
      if (url.endsWith('/page/tabs')) {
        tabsRequests += 1;
        return Promise.resolve(Response.json({ tabs: tabs.map(t => ({ ...t, active: t.index === active })) }));
      }
      if (url.endsWith('/page/click-at')) {
        tabs[active] = { index: active, url: 'https://example.test/landed', title: 'Landed' };
        revision += 1;
        return Promise.resolve(Response.json({ success: true }));
      }
      if (/\/page\/tabs\/\d+\/select$/.test(url)) {
        active = Number(url.split('/').at(-2));
        revision += 1;
        return Promise.resolve(Response.json({ success: true }));
      }
      return fetchReal(url, options);
    },
    viewerTabs: {
      async poll() { await pollingReady; tick(); },
      async selectPeer() { await pollingReady; active = 1; revision += 1; tick(); },
      countRequests() { return tabsRequests; },
    },
  });
}

async function openViewerWithTabs(browser: Browser) {
  await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
  await browser.locator('#login-form button').click();
  await expect(browser.locator('[data-select-profile]')).toHaveCount(2);
  await browser.evaluate(viewerTabChanges);
  await browser.locator('#sync-btn').click();
  await browser.locator('button[aria-label="View screen: Studio Gmail"]').click();
  await expect(browser.locator('#v-tabs .active')).toHaveText('First');
}

test('viewer Go retries the submitted URL after Enter navigation fails', async ({ app, browser }) => {
  await app.open('/');
  await openViewerWithTabs(browser);
  await browser.evaluate(() => {
    const fetchReal = window.fetch;
    const urls: string[] = [];
    Object.assign(window, { navigationURLs: urls });
    window.fetch = (url, options) => {
      if (!String(url).endsWith('/page/navigate')) return fetchReal(url, options);
      urls.push(JSON.parse(String(options?.body)).url);
      if (urls.length === 1) return Promise.resolve(Response.json({ detail: 'Navigation failed' }, { status: 502 }));
      return Promise.resolve(Response.json({ url: urls.at(-1) }));
    };
  });
  const target = 'https://example.test/retry';
  const address = browser.locator('#v-url');
  await address.fill(target);
  await address.press('Enter');
  await expect(browser.locator('#toast')).toHaveText('Navigation failed');
  await browser.locator('#v-nav button').click();
  expect(await browser.evaluate(() => (window as Window & { navigationURLs: string[] }).navigationURLs)).toEqual([target, target]);
});

test('viewer clears an abandoned draft after same-tab navigation', async ({ app, browser }) => {
  await app.open('/');
  await openViewerWithTabs(browser);
  const address = browser.locator('#v-url');
  const draft = 'https://example.test/unsent';
  await address.fill(draft);
  await browser.evaluate(() => document.getElementById('v-screen')!.click());
  await expect(browser.locator('#v-tabs .active')).toHaveText('Landed');
  await expect(address).toHaveValue(draft);
  await browser.keyboard.press('Tab');
  await expect(address).toHaveValue('https://example.test/landed');
});

test('viewer peer poll syncs tabs only when screenshot metadata changes', async ({ app, browser }) => {
  await app.open('/');
  await openViewerWithTabs(browser);
  await browser.evaluate(async () => {
    const state = (window as Window & { viewerTabs: { poll(): Promise<void>; selectPeer(): Promise<void>; countRequests(): number } }).viewerTabs;
    const img = document.querySelector<HTMLImageElement>('#v-screen')!;
    const count = state.countRequests();
    const changed = new Promise<void>(resolve => {
      const observer = new MutationObserver(() => {
        observer.disconnect();
        img.addEventListener(
          'load',
          () => { img.decode().catch(() => {}).then(() => setTimeout(resolve, 10)); },
          { once: true },
        );
      });
      observer.observe(img, { attributes: true, attributeFilter: ['src'] });
    });
    await state.poll();
    await changed;
    if (state.countRequests() !== count) throw new Error('unchanged screen refetched tabs');
    await state.selectPeer();
  });
  await expect(browser.locator('#v-tabs .active')).toHaveText('Second');
  await expect(browser.locator('#v-url')).toHaveValue('https://example.test/second');
});

test('viewer keeps focus on the selected tab after Enter and click', async ({ app, browser }) => {
  await app.open('/');
  await openViewerWithTabs(browser);
  const tabs = browser.locator('#v-tabs button');
  await browser.evaluate(() => document.querySelectorAll<HTMLButtonElement>('#v-tabs button')[1].focus());
  await browser.keyboard.press('Enter');
  await expect(browser.locator('#v-tabs .active')).toHaveText('Second');
  expect(await browser.evaluate(() => document.activeElement?.matches('#v-tabs .active'))).toBe(true);
  await tabs.first().click();
  await expect(browser.locator('#v-tabs .active')).toHaveText('First');
  expect(await browser.evaluate(() => document.activeElement?.matches('#v-tabs .active'))).toBe(true);
});

for (const reopen of [false, true]) {
  test(`viewer ignores a screenshot from a closed session (reopen=${reopen})`, async ({ app, browser }) => {
    await app.open('/');
    await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
    await browser.locator('#login-form button').click();
    await expect(browser.locator('[data-select-profile]')).toHaveCount(2);
    await browser.evaluate(() => {
      const png = Uint8Array.from(
        atob('iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAADElEQVR4nGNgGB4AAADIAAGtQHYiAAAAAElFTkSuQmCC'),
        c => c.charCodeAt(0),
      );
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
          if (ms === 1100) { pollers.add(id); pollerStarted(); }
          return id;
        },
        clearInterval(id) {
          pollers.delete(id);
          clear(id);
        },
        fetch(url, options) {
          if (url === '/api/v1/browser') return Promise.resolve(Response.json({ running: ['Studio Gmail'] }));
          if (String(url).endsWith('/page/stream')) return Promise.resolve(new Response(null, { status: 501 }));
          if (String(url).endsWith('/page/tabs')) return Promise.resolve(Response.json({ tabs: [] }));
          if (String(url).endsWith('/page/screenshot')) {
            requests++;
            if (requests === 1) return new Promise(resolve => {
              release = () => resolve(new Response('old screenshot', { status: 409 }));
            });
            return Promise.resolve(new Response(png, { headers: { 'Content-Type': 'image/png' } }));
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
