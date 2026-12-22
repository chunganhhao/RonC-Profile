import { test } from '@e2e-dev/web';
import { expect } from 'e2e';

test('profile name search matches canonical Unicode regardless of case', async ({ app, browser }) => {
  const token = 'fixture-token-' + 't'.repeat(32);
  const name = 'Hồ sơ thử tìm kiếm';
  await app.open('/');
  await browser.locator('#token').fill(token);
  await browser.locator('#login-form button').click();
  await expect(browser.locator('#app')).toBeVisible();
  await browser.evaluate(async ({ token, name }) => {
    const res = await fetch('/api/v1/profiles', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
      body: JSON.stringify({ name, os_type: 'macos', engine: 'chrome' }),
    });
    if (!res.ok) throw new Error(`Could not create search test profile (${res.status})`);
  }, { token, name });
  try {
    await browser.reload();
    const row = browser.locator(`[data-row-profile="${name}"]`);
    await expect(row).toBeVisible();
    for (const query of ['Hồ sơ thử', 'Hồ sơ thử'.normalize('NFD'), 'HỒ SƠ THỬ'.normalize('NFD')]) {
      await browser.locator('#search').fill(query);
      await expect(row).toBeVisible();
    }
  } finally {
    await browser.evaluate(async ({ token, name }) => {
      const res = await fetch('/api/v1/profiles/' + encodeURIComponent(name), {
        method: 'DELETE',
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!res.ok) throw new Error(`Could not remove search test profile (${res.status})`);
    }, { token, name });
  }
});

test('keyboard bulk actions keep focus or return it to the list when the bulk bar closes', async ({ app, browser }) => {
  await browser.setViewport({ width: 1450, height: 850 });
  await app.open('/');
  await browser.evaluate(() => {
    const realFetch = window.fetch;
    let running = false;
    let deleted = false;
    window.fetch = async (url, options) => {
      if (url === '/api/v1/browser') return Response.json({ running: running ? ['Studio Gmail'] : [] });
      if (url === '/api/v1/browser/Studio%20Gmail/launch') { running = true; return Response.json({}); }
      if (url === '/api/v1/browser/Studio%20Gmail/stop') { running = false; return Response.json({}); }
      if (url === '/api/v1/profiles/Studio%20Gmail' && options?.method === 'DELETE') {
        deleted = true;
        return Response.json({});
      }
      const response = await realFetch(url, options);
      if (deleted && url === '/api/v1/profiles?panel=true' && response.ok) {
        const data = await response.json();
        return Response.json({ ...data, profiles: data.profiles.filter((p: { name: string }) => p.name !== 'Studio Gmail') });
      }
      return response;
    };
  });
  await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
  await browser.locator('#login-form button').click();
  const checkbox = browser.locator('[data-select-profile="Studio Gmail"]');
  await checkbox.check();
  const bulk = '.bulk button';
  const rowAction = browser.locator('[data-row-profile="Studio Gmail"] .main');
  const press = (i: number) => browser.locator(`${bulk}:nth-of-type(${i})`).press('Enter');
  for (const [i, label] of [[1, 'Stop'], [2, 'Launch']] as const) {
    await press(i);
    await expect(rowAction).toHaveText(label);
    await expect(browser.locator(`${bulk}:nth-of-type(${i}):focus`)).toHaveCount(1);
  }
  await press(3);
  await browser.keyboard.press('Escape');
  await expect(browser.locator(`${bulk}:nth-of-type(3):focus`)).toHaveCount(1);
  await press(4);
  await expect(browser.locator('.bulk')).toHaveCount(0);
  await expect(browser.locator('#select-page:focus')).toHaveCount(1);
  await checkbox.check();
  await browser.setViewport({ width: 900, height: 600 });
  await press(4);
  await expect(browser.locator('#search:focus')).toHaveCount(1);
  await checkbox.check();
  await press(3);
  await browser.locator('#modal-root .btn-danger').press('Enter');
  await expect(checkbox).toHaveCount(0);
  await expect(browser.locator('#search:focus')).toHaveCount(1);
});

for (const [label, fallback] of [['Copy Gmail', false], ['Copy Recovery Email', true]] as const) {
  test(`keyboard row action keeps focus after ${label}`, async ({ app, browser }) => {
    await browser.setViewport({ width: 1450, height: 850 });
    await app.open('/');
    await browser.evaluate((fallback) => {
      const realFetch = window.fetch;
      window.fetch = async (url, options) => {
        const response = await realFetch(url, options);
        if (url !== '/api/v1/profiles?panel=true' || !response.ok) return response;
        const data = await response.json();
        for (const profile of data.profiles) profile.recovery_email = 'recovery@example.test';
        return Response.json(data);
      };
      navigator.clipboard.writeText = async () => {
        if (fallback) throw new Error('Clipboard API unavailable');
      };
      document.execCommand = (command) => command === 'copy';
    }, fallback);
    await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
    await browser.locator('#login-form button').click();
    const action = `[aria-label="${label}: Studio Gmail"]`;
    await expect(browser.locator(action)).toBeVisible();
    await browser.evaluate((selector) => document.querySelector<HTMLButtonElement>(selector)!.focus(), action);
    await browser.keyboard.press('Enter');
    await expect(browser.locator(`${action}.is-copied`)).toBeVisible();
    await expect(browser.locator(`${action}:focus`)).toHaveCount(1);
    await expect(browser.locator(`${action}:not(.is-copied):focus`)).toHaveCount(1);
  });
}

test('keyboard row action keeps focus across Launch and Stop', async ({ app, browser }) => {
  await app.open('/');
  await browser.evaluate(() => {
    const realFetch = window.fetch;
    let running = false;
    window.fetch = async (url, options) => {
      if (url === '/api/v1/browser') return Response.json({ running: running ? ['Studio Gmail'] : [] });
      if (url === '/api/v1/browser/Studio%20Gmail/launch') {
        running = true;
        return Response.json({ message: 'Browser started' });
      }
      if (url === '/api/v1/browser/Studio%20Gmail/stop') {
        running = false;
        return Response.json({});
      }
      return realFetch(url, options);
    };
  });
  await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
  await browser.locator('#login-form button').click();
  const action = '[data-row-profile="Studio Gmail"] .main';
  await expect(browser.locator(action)).toHaveText('Launch');
  await browser.evaluate((selector) => document.querySelector<HTMLButtonElement>(selector)!.focus(), action);
  await browser.keyboard.press('Enter');
  await expect(browser.locator(action)).toHaveText('Stop');
  await expect(browser.locator(`${action}:focus`)).toHaveCount(1);
  await browser.keyboard.press('Enter');
  await expect(browser.locator(action)).toHaveText('Launch');
  await expect(browser.locator(`${action}:focus`)).toHaveCount(1);
});

for (const [editor, label, input] of [
  ['field editor', 'Edit Profile', '#field-value'],
  ['full editor', 'Edit', '#f-name'],
]) {
  test(`keyboard rename restores focus from the ${editor}`, async ({ app, browser }) => {
    const token = 'fixture-token-' + 't'.repeat(32);
    const original = 'Studio Gmail';
    const renamed = 'Hồ sơ [đổi tên]';
    await app.open('/');
    await browser.locator('#token').fill(token);
    await browser.locator('#login-form button').click();
    const action = (name: string) => `[aria-label="${label}: ${name}"]`;
    await expect(browser.locator(action(original))).toBeVisible();
    await browser.evaluate((selector) => document.querySelector<HTMLButtonElement>(selector)!.focus(), action(original));
    await browser.keyboard.press('Enter');
    try {
      await browser.locator(input).fill(renamed);
      await browser.locator('#modal-root .modal-foot .btn-act').click();
      await expect(browser.locator(`[data-row-profile="${renamed}"] ${action(renamed)}`)).toBeVisible();
      await expect(browser.locator('#modal-root [role=dialog]')).toHaveCount(0);
      await expect(browser.locator(`${action(renamed)}:focus`)).toHaveCount(1);
    } finally {
      await browser.evaluate(async ({ token, original, renamed }) => {
        const response = await fetch('/api/v1/profiles/' + encodeURIComponent(renamed), {
          method: 'PATCH', headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
          body: JSON.stringify({ name: original }),
        });
        if (!response.ok && response.status !== 404) throw new Error(`Profile cleanup failed (${response.status})`);
      }, { token, original, renamed });
    }
  });
}

test('Escape restores focus to the profile action after a peer refresh', async ({ app, browser }) => {
  const token = 'fixture-token-' + 't'.repeat(32);
  await app.open('/');
  await browser.locator('#token').fill(token);
  await browser.locator('#login-form button').click();
  const opener = '[aria-label="Edit Tags: Studio Gmail"]';
  await expect(browser.locator(opener)).toBeVisible();
  await browser.evaluate((selector) => document.querySelector<HTMLButtonElement>(selector)!.focus(), opener);
  await browser.keyboard.press('Enter');
  await expect(browser.locator('#tag-input')).toBeVisible();
  const patch = (notes: string) => browser.evaluate(async ({ token, notes }) => {
    const response = await fetch('/api/v1/profiles/Research', {
      method: 'PATCH', headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ notes }),
    });
    if (!response.ok) throw new Error(`Profile PATCH failed (${response.status})`);
  }, { token, notes });
  try {
    await patch('Peer focus update');
    await expect(browser.locator('.notes-line:has-text("Peer focus update")')).toBeVisible({ timeout: 10000 });
    await browser.keyboard.press('Escape');
    await expect(browser.locator('[role=dialog]')).toHaveCount(0);
    await expect(browser.locator(`${opener}:focus`)).toHaveCount(1);
  } finally {
    await patch('Review before signing in');
  }
});

test('Enter-to-save keeps focus on the profile action through the feedback render', async ({ app, browser }) => {
  const token = 'fixture-token-' + 't'.repeat(32);
  await app.open('/');
  await browser.locator('#token').fill(token);
  await browser.locator('#login-form button').click();
  const opener = '[aria-label="Edit Notes: Studio Gmail"]';
  await expect(browser.locator(opener)).toBeVisible();
  await browser.evaluate((selector) => document.querySelector<HTMLButtonElement>(selector)!.focus(), opener);
  await browser.keyboard.press('Enter');
  await browser.locator('#field-value').fill('Keyboard focus update');
  try {
    await browser.evaluate(() => document.querySelector<HTMLButtonElement>('#modal-root .btn-act')!.focus());
    await browser.keyboard.press('Enter');
    await expect(browser.locator('[role=dialog]')).toHaveCount(0);
    await expect(browser.locator('.notes-line:has-text("Keyboard focus update")')).toBeVisible();
    await expect(browser.locator(`${opener}:not(.is-copied)`)).toBeVisible();
    await expect(browser.locator(`${opener}:focus`)).toHaveCount(1);
  } finally {
    await browser.evaluate(async (token) => {
      const response = await fetch('/api/v1/profiles/Studio%20Gmail', {
        method: 'PATCH', headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
        body: JSON.stringify({ notes: 'Review before signing in' }),
      });
      if (!response.ok) throw new Error(`Profile PATCH failed (${response.status})`);
    }, token);
  }
});

test('pager keeps keyboard focus on the page size and Next controls', async ({ app, browser }) => {
  await app.open('/');
  await browser.evaluate(() => {
    const realFetch = window.fetch;
    window.fetch = async (url, options) => {
      const response = await realFetch(url, options);
      if (url !== '/api/v1/profiles?panel=true' || !response.ok) return response;
      const data = await response.json();
      return Response.json({ ...data, profiles: Array.from({ length: 12 }, (_, i) => ({
        ...data.profiles[0], name: 'Pager fixture ' + i,
      })) });
    };
  });
  await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
  await browser.locator('#login-form button').click();
  await expect(browser.locator('#page-size-select')).toBeVisible();
  await browser.evaluate(() => {
    const size = document.querySelector<HTMLSelectElement>('#page-size-select')!;
    size.focus();
    size.value = '5';
    size.dispatchEvent(new Event('change', { bubbles: true }));
  });
  await expect(browser.locator('#page-size-select:focus')).toHaveCount(1);
  await browser.evaluate(() => document.querySelector<HTMLButtonElement>('#page-next')!.focus());
  await browser.keyboard.press('Enter');
  await expect(browser.locator('#page-label')).toHaveText('Page 2 of 3');
  await expect(browser.locator('#page-next:focus')).toHaveCount(1);
  await browser.keyboard.press('Enter');
  await expect(browser.locator('#page-label')).toHaveText('Page 3 of 3');
});

test('full editor preserves a peer recovery email update and permits clearing it', async ({ app, browser }) => {
  const token = 'fixture-token-' + 't'.repeat(32);
  await browser.setViewport({ width: 1450, height: 850 });
  await app.open('/');
  await browser.locator('#token').fill(token);
  await browser.locator('#login-form button').click();
  const edit = browser.locator('[aria-label="Edit: Studio Gmail"]');
  const patch = (changes: Record<string, string>) => browser.evaluate(async ({ token, changes }) => {
    const res = await fetch('/api/v1/profiles/Studio%20Gmail', {
      method: 'PATCH', headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
      body: JSON.stringify(changes),
    });
    if (!res.ok) throw new Error(`Profile PATCH failed (${res.status})`);
  }, { token, changes });
  try {
    await edit.click();
    await expect(browser.locator('#f-recovery')).toHaveValue('');
    await patch({ recovery_email: 'peer@example.test' });
    await browser.locator('#f-notes').fill('Edited notes');
    await browser.locator('#modal-root .modal-foot .btn-act').click();
    await expect(browser.locator('[role=dialog]')).toHaveCount(0);
    await expect(browser.locator('.row.body').first()).toContainText('peer@example.test');
    await expect(browser.locator('.row.body').first()).toContainText('Edited notes');
    await edit.click();
    await browser.locator('#f-recovery').fill('');
    await browser.locator('#modal-root .modal-foot .btn-act').click();
    await expect(browser.locator('[role=dialog]')).toHaveCount(0);
    await expect(browser.locator('.row.body').first()).not.toContainText('peer@example.test');
  } finally {
    await patch({ recovery_email: '', notes: 'Review before signing in' });
  }
});

test('full editor preserves a peer WebRTC update and permits toggling it', async ({ app, browser }) => {
  const token = 'fixture-token-' + 't'.repeat(32);
  await browser.setViewport({ width: 1450, height: 850 });
  await app.open('/');
  await browser.locator('#token').fill(token);
  await browser.locator('#login-form button').click();
  const edit = browser.locator('[aria-label="Edit: Studio Gmail"]');
  const apiReq = (method: string, body: Record<string, string> | null = null) =>
    browser.evaluate(async ({ token, method, body }) => {
      const res = await fetch('/api/v1/profiles/Studio%20Gmail', {
        method, headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
        body: body ? JSON.stringify(body) : null,
      });
      if (!res.ok) throw new Error(`Profile ${method} failed (${res.status})`);
      return method === 'GET' ? await res.json() : null;
    }, { token, method, body });
  try {
    await edit.click();
    await expect(browser.locator('#f-webrtc')).toHaveValue('proxy');
    await apiReq('PATCH', { webrtc_mode: 'disable' });
    await browser.locator('#f-notes').fill('Edited notes');
    await browser.locator('#modal-root .modal-foot .btn-act').click();
    await expect(browser.locator('[role=dialog]')).toHaveCount(0);
    let saved = await apiReq('GET');
    expect(saved.webrtc_mode).toBe('disable');
    expect(saved.notes).toBe('Edited notes');
    await edit.click();
    await expect(browser.locator('#f-webrtc')).toHaveValue('disable');
    await browser.locator('#f-webrtc').selectOption({ value: 'proxy' });
    await browser.locator('#modal-root .modal-foot .btn-act').click();
    await expect(browser.locator('[role=dialog]')).toHaveCount(0);
    saved = await apiReq('GET');
    expect(saved.webrtc_mode).toBe('proxy');
  } finally {
    await apiReq('PATCH', { webrtc_mode: 'proxy', notes: 'Review before signing in' });
  }
});

test('full editor saves Chrome hardware with its OS after a peer OS change', async ({ app, browser }) => {
  const token = 'fixture-token-' + 't'.repeat(32);
  const name = 'Hardware Fixture';
  const route = '/api/v1/profiles/Hardware%20Fixture';
  await app.open('/');
  await browser.locator('#token').fill(token);
  await browser.locator('#login-form button').click();
  const request = (method: string, path: string, body: Record<string, string> | null = null) =>
    browser.evaluate(async ({ token, method, path, body }) => {
      const res = await fetch(path, {
        method, headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
        body: body ? JSON.stringify(body) : null,
      });
      if (!res.ok) throw new Error(`${method} ${path} failed (${res.status})`);
      return method === 'GET' ? (await res.json()).os_type : null;
    }, { token, method, path, body });
  await request('POST', '/api/v1/profiles', { name, engine: 'chrome', os_type: 'macos' });
  try {
    await browser.locator('#sync-btn').click();
    await browser.locator('[aria-label="Edit: Hardware Fixture"]').click();
    await request('PATCH', route, { os_type: 'linux' });
    await browser.locator('#f-roll-fp').click();
    await browser.locator('#modal-root .modal-foot .btn-act').click();
    await expect(browser.locator('[role=dialog]')).toHaveCount(0);
    expect(await request('GET', route)).toBe('macos');
  } finally {
    await request('DELETE', route);
  }
});

test('Select all keeps keyboard focus through both Space presses', async ({ app, browser }) => {
  await browser.setViewport({ width: 1450, height: 850 });
  await app.open('/');
  await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
  await browser.locator('#login-form button').click();
  const header = '.head-row input[type=checkbox]';
  await expect(browser.locator(header)).toBeVisible();
  await browser.evaluate((selector) => document.querySelector<HTMLInputElement>(selector)!.focus(), header);
  await browser.keyboard.press('Space');
  await expect(browser.locator(header)).toBeChecked();
  await expect(browser.locator(`${header}:focus`)).toHaveCount(1);
  await browser.keyboard.press('Space');
  await expect(browser.locator(header)).not.toBeChecked();
  await expect(browser.locator(`${header}:focus`)).toHaveCount(1);
});

test('table keeps its horizontal scroll after a changed background refresh', async ({ app, browser }) => {
  const token = 'fixture-token-' + 't'.repeat(32);
  await browser.setViewport({ width: 1450, height: 850 });
  await app.open('/');
  await browser.locator('#token').fill(token);
  await browser.locator('#login-form button').click();
  await expect(browser.locator('#sheet-scroll')).toBeVisible();
  const scroll = () => browser.evaluate(() => document.querySelector('#sheet-scroll')!.scrollLeft);
  const before = await browser.evaluate(() => {
    const table = document.querySelector('#sheet-scroll')!;
    table.scrollLeft = table.scrollWidth;
    return table.scrollLeft;
  });
  expect(before).toBeGreaterThan(0);
  const patch = (notes: string) => browser.evaluate(async ({ token, notes }) => {
    const res = await fetch('/api/v1/profiles/Studio%20Gmail', {
      method: 'PATCH', headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ notes }),
    });
    if (!res.ok) throw new Error(`Profile PATCH failed (${res.status})`);
  }, { token, notes });
  try {
    await patch('Peer updated the note');
    await expect(browser.locator('.row.body').first()).toContainText('Peer updated the note');
    expect(await scroll()).toBe(before);
  } finally {
    await patch('Review before signing in');
  }
});

test('changing Startup URL preserves a multiline inline note', async ({ app, browser }) => {
  const note = 'Line one\nLine two';
  await app.open('/');
  await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
  await browser.locator('#login-form button').click();
  await browser.locator('[aria-label="Edit Notes: Studio Gmail"]').click();
  await browser.locator('#field-value').fill(note);
  await browser.locator('#modal-root .btn-act').click();
  await expect(browser.locator('.row.body:has([aria-label="Edit Notes: Studio Gmail"]) .notes-line')).toHaveAttribute('title', note);
  await browser.locator('[aria-label="Edit: Studio Gmail"]').click();
  await browser.locator('#f-start-url').fill('https://example.test/start');
  await browser.locator('#modal-root .btn-act').click();
  await expect(browser.locator('[role=dialog]')).toHaveCount(0);
  await browser.reload();
  await browser.locator('[aria-label="Edit Notes: Studio Gmail"]').click();
  await expect(browser.locator('#field-value')).toHaveValue(note);
});

test('Space keeps keyboard focus on the selected row', async ({ app, browser }) => {
  await browser.setViewport({ width: 1400, height: 1000 });
  await app.open('/');
  await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
  await browser.locator('#login-form button').click();
  const header = browser.locator('.head-row input[type=checkbox]');
  const checkbox = browser.locator('.row.body input[type=checkbox]').first();
  await expect(header).toBeVisible();
  await browser.evaluate(() => document.querySelector<HTMLInputElement>('.head-row input[type=checkbox]')!.focus());
  await browser.keyboard.press('Tab');
  await expect(browser.locator('.row.body input[type=checkbox]:focus')).toHaveCount(1);
  await browser.keyboard.press('Space');
  await expect(checkbox).toBeChecked();
  await expect(browser.locator('.row.body input[type=checkbox]:focus')).toHaveCount(1);
  await browser.keyboard.press('Tab');
  await expect(browser.locator('.row.body .c-id button:focus')).toHaveCount(1);
});

test('removing the last use of the active tag returns to All', async ({ app, browser }) => {
  const token = 'fixture-token-' + 't'.repeat(32);
  await app.open('/');
  await browser.locator('#token').fill(token);
  await browser.locator('#login-form button').click();
  const tag = browser.locator('#filters button[title="Temporary QA (1)"]');
  const search = browser.locator('#search');
  const editTags = browser.locator('[aria-label="Edit Tags: Research"]');
  try {
    await editTags.click();
    await browser.locator('#tag-input').fill('Temporary QA');
    await browser.locator('#modal-root .btn-act').click();
    await tag.click();
    await expect(browser.locator('#total-count')).toContainText('Total: 1');

    await search.fill('no matching profile');
    await expect(browser.locator('.row.body')).toHaveCount(0);
    await expect(tag).toHaveAttribute('aria-pressed', 'true');
    await search.fill('Research');

    await editTags.click();
    await browser.locator('[aria-label="Remove Temporary QA"]').click();
    await browser.locator('#modal-root .btn-act').click();
    await expect(tag).toHaveCount(0);
    await expect(browser.locator('#filters button[title="All (2)"]')).toHaveAttribute('aria-pressed', 'true');
    await expect(search).toHaveValue('Research');
    await expect(browser.locator('.row.body')).toHaveCount(1);
    await expect(browser.locator('.row.body')).toContainText('Research');
    await browser.locator('#filters button[title="All (2)"]').click();
    await expect(search).toHaveValue('');
    await expect(browser.locator('.row.body')).toHaveCount(2);
  } finally {
    await browser.evaluate(async (tok) => {
      const auth = { Authorization: `Bearer ${tok}` };
      const list = await fetch('/api/v1/profiles', { headers: auth });
      if (!list.ok) throw new Error(`Could not read tag test fixture (${list.status})`);
      const { profiles } = await list.json();
      const research = profiles.find((p: { name: string }) => p.name === 'Research');
      if (!research || !research.tags.includes('Temporary QA')) return;
      const res = await fetch('/api/v1/profiles/Research', {
        method: 'PATCH',
        headers: { ...auth, 'Content-Type': 'application/json' },
        body: JSON.stringify({ tags: research.tags.filter((tag: string) => tag !== 'Temporary QA') }),
      });
      if (!res.ok) throw new Error(`Could not restore Research tags (${res.status})`);
    }, token);
  }
});

test('activating a sidebar filter keeps keyboard focus on that filter', async ({ app, browser }) => {
  await app.open('/');
  await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
  await browser.locator('#login-form button').click();
  const agy = browser.locator('#filters button[title="AGY (1)"]');
  await expect(agy).toBeVisible();
  await browser.evaluate(() => document.querySelector<HTMLButtonElement>('#filters button[title="AGY (1)"]')!.focus());
  await browser.keyboard.press('Enter');
  await expect(agy).toHaveAttribute('aria-pressed', 'true');
  await expect(browser.locator('#filters button[title="AGY (1)"]:focus')).toHaveCount(1);
  await browser.keyboard.press('Tab');
  await expect(browser.locator('#filters button[title="Gemini Pixel (2)"]:focus')).toHaveCount(1);
});

test('profile field editors persist only their fields', async ({ app, browser }) => {
  const token = 'fixture-token-' + 't'.repeat(32);
  await app.open('/');
  await browser.locator('#token').fill(token);
  await browser.locator('#login-form button').click();
  await expect(browser.locator('#app')).toBeVisible();
  await browser.evaluate(async (tok) => {
    const res = await fetch('/api/v1/profiles', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${tok}` },
      body: JSON.stringify({
        name: 'Editor fixture',
        os_type: 'macos',
        account_uid: 'studio@example.test',
        tags: ['Gmail', 'Gemini Pixel'],
      }),
    });
    if (!res.ok) throw new Error(`Could not create editor test profile (${res.status})`);
  }, token);
  try {
    await browser.reload();
    await expect(browser.locator('.row.body').last()).toContainText('Editor fixture');
    await browser.locator('[aria-label="Edit ID: Editor fixture"]').click();
    await browser.locator('#field-value').fill('1');
    await browser.locator('#modal-root .btn-act').click();
    await expect(browser.locator('.row.body').first()).toContainText('Editor fixture');
    await browser.locator('[aria-label="Edit Profile: Editor fixture"]').click();
    await browser.locator('#field-value').fill('Studio renamed');
    await browser.locator('#modal-root .btn-act').click();
    const renamed = () => browser.locator('.row.body').filter({ hasText: 'Studio renamed' });
    await expect(renamed()).toContainText('studio@example.test');
    await browser.locator('[aria-label="Edit Tags: Studio renamed"]').click();
    await browser.locator('#tag-input').fill('QA');
    await browser.locator('#tag-input').press('Enter');
    await browser.locator('#tag-input').fill('Antigravity');
    await browser.locator('#tag-input').press('Enter');
    await browser.locator('#modal-root .btn-act').click();
    // All 4 tags must be visible directly on the row without "+1 / +2" hiding
    await expect(renamed()).toContainText('Gmail');
    await expect(renamed()).toContainText('Gemini Pixel');
    await expect(renamed()).toContainText('QA');
    await expect(renamed()).toContainText('Antigravity');
    await browser.locator('[aria-label="Edit Tags: Studio renamed"]').click();
    await expect(browser.locator('[aria-label="Remove QA"]')).toBeVisible();
    await browser.locator('#modal-root .btn-line').last().click();
    // Backup Codes editor (synthetic fixture sheet + on-demand read + generic toast without leaking code)
    await browser.locator('[aria-label="Backup Codes: Studio renamed"]').click();
    await expect(browser.locator('#field-value')).toBeEnabled();
    await browser.locator('#field-value').fill('FIXTURE BACKUP CODES\n1. 1111 0001   6. 1111 0006\n2. 1111 0002   7. 1111 0007');
    await expect(browser.locator('[data-backup-code="1111 0001"]')).toBeVisible();
    await expect(browser.locator('[data-backup-code="1111 0006"]')).toBeVisible();
    await browser.locator('[data-backup-code="1111 0001"]').click();
    await expect(browser.locator('#toast')).toContainText('Backup codes copied');
    await expect(browser.locator('#toast')).not.toContainText('1111 0001');
    await browser.locator('#modal-root .btn-act').click();
    await expect(browser.locator('[role=dialog]')).toHaveCount(0);
    // Notes-only edit via full dialog must preserve saved backup codes when not revealed/changed
    await browser.locator('[aria-label="Edit: Studio renamed"]').click();
    await browser.locator('#f-notes').fill('Preserve backup check');
    await browser.locator('#modal-root .btn-act').click();
    await expect(browser.locator('[role=dialog]')).toHaveCount(0);
    await browser.locator('[aria-label="Backup Codes: Studio renamed"]').click();
    await expect(browser.locator('#field-value')).toHaveValue(/1111 0001/);
    await browser.locator('#modal-root .btn-line').last().click();
    // Rows-per-page selector (5, 10, 20, 50, 100, 200) & horizontal scroll container
    await expect(browser.locator('#sheet-scroll')).toBeVisible();
    await expect(browser.locator('#page-size-select')).toHaveValue('20');
    await expect(browser.locator('#total-count')).toContainText('Total: 3');
    await browser.locator('[aria-label="Edit Proxy: Studio renamed"]').click();
    await browser.locator('#field-value').fill('not valid');
    await browser.locator('#modal-root .btn-act').click();
    await expect(browser.locator('#modal-root .msg.err')).toHaveText(/.+/);
    await browser.locator('#field-value').fill('socks5://127.0.0.1:1080');
    await browser.locator('#modal-root .btn-act').click();
    await expect(renamed()).toContainText('127.0.0.1:1080');
    await browser.locator('[aria-label="Edit Notes: Studio renamed"]').click();
    await browser.locator('#field-value').fill('New reminder');
    await browser.locator('#modal-root .btn-act').click();
    await expect(renamed()).toContainText('New reminder');
    await browser.locator('[aria-label="Copy Gmail: Studio renamed"]').click();
    await expect(browser.locator('#toast')).toContainText('Gmail copied');
    await browser.reload();
    await expect(browser.locator('.row.body').first()).toContainText('Studio renamed');
    await expect(renamed()).toContainText('studio@example.test');
    await expect(renamed()).toContainText('New reminder');
  } finally {
    await browser.evaluate(async (tok) => {
      for (const name of ['Editor fixture', 'Studio renamed']) {
        const res = await fetch(`/api/v1/profiles/${encodeURIComponent(name)}`, {
          method: 'DELETE',
          headers: { Authorization: `Bearer ${tok}` },
        });
        if (!res.ok && res.status !== 404) throw new Error(`Could not delete ${name} (${res.status})`);
      }
    }, token);
  }
});

test('sidebar tag filters clear stale search and keep rail footer reachable', async ({ app, browser }) => {
  await browser.setViewport({ width: 1400, height: 720 });
  await app.open('/');
  await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
  await browser.locator('#login-form button').click();
  await expect(browser.locator('#app')).toBeVisible();
  await expect(browser.locator('#total-count')).toContainText('Total: 2');

  // Narrow with search, then click an unrelated sidebar tag filter: stale search must clear.
  await browser.locator('#search').fill('Studio');
  await expect(browser.locator('#total-count')).toContainText('Total: 1');
  await expect(browser.locator('.row.body')).toHaveCount(1);

  const agyBtn = browser.locator('#filters button').filter({ hasText: 'AGY' });
  await agyBtn.click();
  await expect(browser.locator('#search')).toHaveValue('');
  await expect(agyBtn).toHaveAttribute('aria-pressed', 'true');
  await expect(browser.locator('#total-count')).toContainText('Total: 1');
  await expect(browser.locator('.row.body').first()).toContainText('Research');

  await browser.locator('#filters button').filter({ hasText: 'All' }).click();
  await expect(browser.locator('#total-count')).toContainText('Total: 2');

  // Verify rail nav is independently scrollable with scrollbar gutter and footer stays inside viewport.
  const layoutMetrics = await browser.evaluate(() => {
    const nav = document.getElementById('filters')!;
    const foot = document.querySelector('.rail-foot')!;
    const navStyle = getComputedStyle(nav);
    const navRect = nav.getBoundingClientRect();
    const footRect = foot.getBoundingClientRect();
    const firstCount = nav.querySelector('button .count')!.getBoundingClientRect();
    return {
      overflowY: navStyle.overflowY,
      scrollbarGutter: navStyle.scrollbarGutter,
      footBottom: footRect.bottom,
      viewportHeight: window.innerHeight,
      countRightClearance: navRect.right - firstCount.right,
    };
  });
  expect(layoutMetrics.overflowY).toBe('auto');
  expect(layoutMetrics.scrollbarGutter).toContain('stable');
  expect(layoutMetrics.footBottom).toBeLessThanOrEqual(layoutMetrics.viewportHeight);
  expect(layoutMetrics.countRightClearance).toBeGreaterThanOrEqual(8);
});

test('overflowing Web rail stays reachable at normal, short, and mobile viewports', async ({ app, browser }) => {
  const token = 'fixture-token-' + 't'.repeat(32);
  const longTag = 'LongMobileTag-' + 'x'.repeat(50);
  const createdNames: string[] = [];

  await browser.setViewport({ width: 1400, height: 720 });
  await app.open('/');
  await browser.locator('#token').fill(token);
  await browser.locator('#login-form button').click();
  await expect(browser.locator('#app')).toBeVisible();

  try {
    // Seed 18 synthetic profiles with 18 unique tags (21 total tags) to force genuine nav overflow.
    await browser.evaluate(async ({ tok, longTagName }) => {
      for (let i = 1; i <= 18; i++) {
        const tag = i === 18 ? longTagName : `Overflow Tag ${String(i).padStart(2, '0')}`;
        const res = await fetch('/api/v1/profiles', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${tok}` },
          body: JSON.stringify({
            name: `Overflow-${String(i).padStart(2, '0')}`,
            os_type: 'macos',
            tags: [tag],
          }),
        });
        if (!res.ok) throw new Error(`Seed failed (${res.status}) for profile ${i}`);
      }
    }, { tok: token, longTagName: longTag });
    for (let i = 1; i <= 18; i++) createdNames.push(`Overflow-${String(i).padStart(2, '0')}`);

    await browser.reload();
    await expect(browser.locator('#app')).toBeVisible();
    await expect(browser.locator('#filters button').filter({ hasText: 'Overflow Tag 17' })).toHaveCount(1);
    expect(await browser.locator('#filters button').count()).toBeGreaterThanOrEqual(23);

    // 1. Desktop normal height (1400x720): nav overflows independently while footer stays in view.
    const normalMetrics = await browser.evaluate(() => {
      const nav = document.getElementById('filters')!;
      nav.scrollTop = nav.scrollHeight;
      const foot = document.querySelector('.rail-foot')!.getBoundingClientRect();
      const logout = document.getElementById('logout-btn')!.getBoundingClientRect();
      return {
        scrollHeight: nav.scrollHeight,
        clientHeight: nav.clientHeight,
        footBottom: foot.bottom,
        logoutBottom: logout.bottom,
        viewportHeight: window.innerHeight,
      };
    });
    expect(normalMetrics.scrollHeight).toBeGreaterThan(normalMetrics.clientHeight + 100);
    expect(normalMetrics.footBottom).toBeLessThanOrEqual(normalMetrics.viewportHeight);
    expect(normalMetrics.logoutBottom).toBeLessThanOrEqual(normalMetrics.viewportHeight);

    // Toolbar Running toggle preserves search while sidebar tag click clears search.
    await browser.locator('#search').fill('Studio');
    await browser.locator('#running-filter-btn').click();
    await expect(browser.locator('#search')).toHaveValue('Studio');
    await browser.locator('#running-filter-btn').click();
    await expect(browser.locator('#search')).toHaveValue('Studio');

    const lowTagBtn = browser.locator('#filters button').filter({ hasText: 'Overflow Tag 17' });
    await lowTagBtn.click();
    await expect(browser.locator('#search')).toHaveValue('');
    await expect(lowTagBtn).toHaveAttribute('aria-pressed', 'true');
    await expect(browser.locator('.row.body')).toHaveCount(1);
    await expect(browser.locator('.row.body').first()).toContainText('Overflow-17');

    // 2. Short wide desktop viewport (1024x350): rail scrolls as a unit; tags & Logout stay reachable.
    await browser.setViewport({ width: 1024, height: 350 });
    const shortNavHeight = await browser.evaluate(
      () => document.getElementById('filters')!.getBoundingClientRect().height,
    );
    expect(shortNavHeight).toBeGreaterThan(100);

    await browser.evaluate(() => {
      const btn = Array.from(document.querySelectorAll('#filters button')).find((b) =>
        (b.textContent || '').includes('Overflow Tag 16'),
      );
      btn?.scrollIntoView({ block: 'center' });
    });
    const tag16Btn = browser.locator('#filters button').filter({ hasText: 'Overflow Tag 16' });
    await tag16Btn.click();
    await expect(tag16Btn).toHaveAttribute('aria-pressed', 'true');
    await expect(browser.locator('.row.body').first()).toContainText('Overflow-16');

    const logoutCheck = await browser.evaluate(() => {
      const btn = document.getElementById('logout-btn')!;
      btn.scrollIntoView({ block: 'center' });
      const r = btn.getBoundingClientRect();
      const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
      return {
        top: r.top,
        bottom: r.bottom,
        height: r.height,
        vh: window.innerHeight,
        hitIsLogout: Boolean(hit && (hit === btn || btn.contains(hit))),
      };
    });
    expect(logoutCheck.height).toBeGreaterThan(20);
    expect(logoutCheck.top).toBeGreaterThanOrEqual(0);
    expect(logoutCheck.bottom).toBeLessThanOrEqual(logoutCheck.vh + 1);
    expect(logoutCheck.hitIsLogout).toBe(true);

    // 3. Mobile viewport (390x760): valid 64-char tag chip caps width and keeps badge on same chip.
    await browser.setViewport({ width: 390, height: 760 });
    const mobileMetrics = await browser.evaluate((longTagName) => {
      const nav = document.getElementById('filters')!;
      const btn = Array.from(nav.querySelectorAll('button')).find((b) =>
        (b.getAttribute('title') || '').startsWith(longTagName),
      );
      if (!btn) return null;
      btn.scrollIntoView({ inline: 'center' });
      const navR = nav.getBoundingClientRect();
      const btnR = btn.getBoundingClientRect();
      const countR = btn.querySelector('.count')!.getBoundingClientRect();
      return {
        navWidth: navR.width,
        btnWidth: btnR.width,
        countRight: countR.right,
        btnRight: btnR.right,
        title: btn.getAttribute('title') || '',
      };
    }, longTag);
    expect(mobileMetrics).not.toBeNull();
    expect(mobileMetrics!.btnWidth).toBeLessThanOrEqual(245);
    expect(mobileMetrics!.btnWidth).toBeLessThan(mobileMetrics!.navWidth);
    expect(mobileMetrics!.countRight).toBeLessThanOrEqual(mobileMetrics!.btnRight + 1);
    expect(mobileMetrics!.title).toContain(longTag);
  } finally {
    await browser.evaluate(async ({ tok, names }) => {
      for (const name of names) {
        await fetch(`/api/v1/profiles/${encodeURIComponent(name)}`, {
          method: 'DELETE',
          headers: { Authorization: `Bearer ${tok}` },
        }).catch(() => {});
      }
    }, { tok: token, names: createdNames });
  }
});

test('recovery email search shows contextual smart hint and empty-state reveal on web', async ({ app, browser }) => {
  const token = 'fixture-token-' + 't'.repeat(32);
  const ownerName = 'Recovery Owner';
  const childName = 'Linked Child';
  const createdNames = [ownerName, childName];
  await app.open('/');
  await browser.locator('#token').fill(token);
  await browser.locator('#login-form button').click();
  await expect(browser.locator('#app')).toBeVisible();

  await browser.evaluate(async ({ tok, ownerName, childName }) => {
    const auth = { 'Content-Type': 'application/json', Authorization: `Bearer ${tok}` };
    const fixtures = [
      { name: ownerName, os_type: 'macos', engine: 'chrome', account_uid: 'owner-rec@example.test', recovery_email: 'backup-root@example.test' },
      { name: childName, os_type: 'macos', engine: 'chrome', account_uid: 'child-acc@example.test', recovery_email: 'owner-rec@example.test' },
    ];
    for (const payload of fixtures) {
      const res = await fetch('/api/v1/profiles', { method: 'POST', headers: auth, body: JSON.stringify(payload) });
      if (!res.ok) throw new Error(`Could not create ${payload.name} (${res.status})`);
    }
  }, { tok: token, ownerName, childName });

  try {
    await browser.reload();
    const ownerRow = browser.locator(`[data-row-profile="${ownerName}"]`);
    const childRow = browser.locator(`[data-row-profile="${childName}"]`);
    const search = browser.locator('#search');
    const hint = browser.locator('#search-hint');
    const hintToggle = browser.locator('#recovery-search-toggle');

    // 1. Mixed match: default search shows primary match only and displays contextual hint banner.
    await search.fill('owner-rec@example.test');
    await expect(ownerRow).toBeVisible();
    await expect(childRow).toHaveCount(0);
    await expect(hint).toBeVisible();
    await expect(hintToggle).toContainText('1');

    // Expand to include recovery matches with primary match ranked first.
    await hintToggle.click();
    await expect(ownerRow).toBeVisible();
    await expect(childRow).toBeVisible();
    const order = await browser.evaluate(() =>
      Array.from(document.querySelectorAll('.row.body')).map((el) => el.getAttribute('data-row-profile')),
    );
    expect(order).toEqual([ownerName, childName]);
    await expect(hintToggle).toContainText('Hide');

    // Trailing whitespace keeps expansion; real character change collapses it.
    await search.fill('owner-rec@example.test ');
    await expect(childRow).toBeVisible();
    await expect(hintToggle).toContainText('Hide');
    await search.fill('owner-rec@example.tes');
    await expect(childRow).toHaveCount(0);
    await expect(hintToggle).toContainText('Show');

    await search.fill('owner-rec@example.test');
    await expect(ownerRow).toBeVisible();
    await expect(childRow).toHaveCount(0);

    // Legacy notes-only recovery profile is treated as recovery-only, not primary.
    const notesChild = 'Notes Linked Child';
    createdNames.push(notesChild);
    await browser.evaluate(async ({ tok, notesChild }) => {
      const res = await fetch('/api/v1/profiles', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${tok}` },
        body: JSON.stringify({
          name: notesChild,
          os_type: 'macos',
          engine: 'chrome',
          notes: 'Recovery: owner-rec@example.test',
        }),
      });
      if (!res.ok) throw new Error(`Could not create ${notesChild} (${res.status})`);
    }, { tok: token, notesChild });
    await browser.evaluate(() => (window as unknown as { refresh: () => Promise<void> }).refresh());
    await expect(hintToggle).toContainText('2');
    await expect(browser.locator(`[data-row-profile="${notesChild}"]`)).toHaveCount(0);

    // 2. Pure recovery-only match: keyboard Enter & changed polling refresh preserve focus.
    await search.fill('backup-root@example.test');
    await expect(hint).toBeHidden();
    await expect(ownerRow).toHaveCount(0);
    const emptyReveal = browser.locator('#empty-show-recovery');
    await expect(emptyReveal).toBeVisible();

    await browser.evaluate(() => document.getElementById('empty-show-recovery')!.focus());
    const extraBackupChild = 'Backup Extra Child';
    createdNames.push(extraBackupChild);
    await browser.evaluate(async ({ tok, extraBackupChild }) => {
      const res = await fetch('/api/v1/profiles', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${tok}` },
        body: JSON.stringify({
          name: extraBackupChild,
          os_type: 'macos',
          engine: 'chrome',
          recovery_email: 'backup-root@example.test',
        }),
      });
      if (!res.ok) throw new Error(`Could not create ${extraBackupChild} (${res.status})`);
    }, { tok: token, extraBackupChild });
    await browser.evaluate(() => (window as unknown as { refresh: () => Promise<void> }).refresh());
    await expect(emptyReveal).toContainText('2');
    expect(await browser.evaluate(() => document.activeElement?.id)).toBe('empty-show-recovery');

    // Enter on #empty-show-recovery expands and moves focus to #recovery-search-toggle.
    await browser.keyboard.press('Enter');
    await expect(ownerRow).toBeVisible();
    await expect(browser.locator(`[data-row-profile="${extraBackupChild}"]`)).toBeVisible();
    await expect(hint).toBeVisible();
    await expect(hintToggle).toContainText('Hide');
    expect(await browser.evaluate(() => document.activeElement?.id)).toBe('recovery-search-toggle');

    // Enter on #recovery-search-toggle collapses back to #empty-show-recovery and keeps focus.
    await browser.keyboard.press('Enter');
    await expect(ownerRow).toHaveCount(0);
    await expect(emptyReveal).toBeVisible();
    expect(await browser.evaluate(() => document.activeElement?.id)).toBe('empty-show-recovery');

    // Unrelated focus is preserved across changed refresh.
    await browser.evaluate(() => document.getElementById('running-filter-btn')!.focus());
    const unrelatedChild = 'Unrelated Refresh Child';
    createdNames.push(unrelatedChild);
    await browser.evaluate(async ({ tok, unrelatedChild }) => {
      const res = await fetch('/api/v1/profiles', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${tok}` },
        body: JSON.stringify({ name: unrelatedChild, os_type: 'macos', engine: 'chrome' }),
      });
      if (!res.ok) throw new Error(`Could not create ${unrelatedChild} (${res.status})`);
    }, { tok: token, unrelatedChild });
    await browser.evaluate(() => (window as unknown as { refresh: () => Promise<void> }).refresh());
    expect(await browser.evaluate(() => document.activeElement?.id)).toBe('running-filter-btn');

    // If neither recovery control remains after refresh, focus falls back to #search.
    await browser.evaluate(() => document.getElementById('empty-show-recovery')!.focus());
    await browser.evaluate(async ({ tok, names }) => {
      for (const name of names) {
        const res = await fetch(`/api/v1/profiles/${encodeURIComponent(name)}`, {
          method: 'DELETE',
          headers: { Authorization: `Bearer ${tok}` },
        });
        if (!res.ok) throw new Error(`Could not delete ${name} (${res.status})`);
      }
    }, { tok: token, names: [ownerName, extraBackupChild] });
    await browser.evaluate(() => (window as unknown as { refresh: () => Promise<void> }).refresh());
    await expect(emptyReveal).toHaveCount(0);
    await expect(hint).toBeHidden();
    expect(await browser.evaluate(() => document.activeElement?.id)).toBe('search');

    // 3. Re-search owner-rec@example.test (now pure-recovery after owner deletion) keeps expansion off.
    await search.fill('owner-rec@example.test');
    await expect(childRow).toHaveCount(0);
    await expect(emptyReveal).toBeVisible();
    await expect(emptyReveal).toContainText('2');
    await expect(hint).toBeHidden();
  } finally {
    await browser.evaluate(async ({ tok, names }) => {
      for (const name of names) {
        await fetch(`/api/v1/profiles/${encodeURIComponent(name)}`, {
          method: 'DELETE',
          headers: { Authorization: `Bearer ${tok}` },
        }).catch(() => {});
      }
    }, { tok: token, names: createdNames });
  }
});

test('keyboard create, rename and delete keep the dialog input, the selection and the list focused', async ({ app, browser }) => {
  const token = 'fixture-token-' + 't'.repeat(32);
  const name = 'Keyboard flow';
  const renamed = 'Keyboard flow renamed';
  const focused = () => browser.evaluate(() => {
    const el = document.activeElement as HTMLElement | null;
    return el?.id || el?.dataset.rowAction || el?.tagName;
  });
  const focusedRow = () => browser.evaluate(
    () => (document.activeElement?.closest('[data-row-profile]') as HTMLElement | null)?.dataset.rowProfile);
  const removeLeftovers = () => browser.evaluate(async ({ token, names }) => {
    for (const leftover of names) {
      await fetch('/api/v1/profiles/' + encodeURIComponent(leftover), {
        method: 'DELETE',
        headers: { Authorization: `Bearer ${token}` },
      }).catch(() => {});
    }
  }, { token, names: [name, renamed] });

  for (const viewport of [{ width: 900, height: 600 }, { width: 1440, height: 900 }]) {
    await browser.setViewport(viewport);
    await app.open('/');
    if (await browser.locator('#token').isVisible()) {
      await browser.locator('#token').fill(token);
      await browser.locator('#login-form button').click();
    }
    await expect(browser.locator('#app')).toBeVisible();
    try {
      // Create: the dialog opens on the name field, so typing and Enter create the profile.
      await browser.locator('#new-btn').focus();
      await browser.keyboard.press('Enter');
      await expect(browser.locator('#f-name')).toBeVisible();
      expect(await focused()).toBe('f-name');
      await browser.keyboard.type(name);
      await browser.keyboard.press('Enter');
      const rowSel = `[data-row-profile="${name}"]`;
      const row = browser.locator(rowSel);
      await expect(row).toBeVisible();
      await expect(browser.locator('#modal-root .modal')).toHaveCount(0);

      // Rename: the field editor opens on its input, and a selected profile stays selected.
      await browser.locator(`${rowSel} [data-select-profile]`).check();
      await browser.locator(`${rowSel} [data-row-action="field_name"]`).focus();
      await browser.keyboard.press('Enter');
      await expect(browser.locator('#field-value')).toBeVisible();
      expect(await focused()).toBe('field-value');
      await browser.locator('#field-value').fill(renamed);
      await browser.keyboard.press('Enter');
      const renamedSel = `[data-row-profile="${renamed}"]`;
      const renamedRow = browser.locator(renamedSel);
      await expect(renamedRow).toBeVisible();
      await expect(row).toHaveCount(0);
      await expect(browser.locator(`${renamedSel} [data-select-profile]`)).toBeChecked();
      await expect(browser.locator('[data-bulk-action="delete"]')).toBeVisible();

      // The full editor renames too: there and back, the selection follows the new name.
      await browser.locator(`${renamedSel} [data-row-action="edit"]`).focus();
      await browser.keyboard.press('Enter');
      await expect(browser.locator('#f-name')).toBeVisible();
      expect(await focused()).toBe('f-name');
      await browser.locator('#f-name').fill(name);
      await browser.keyboard.press('Enter');
      await expect(row).toBeVisible();
      await expect(browser.locator(`${rowSel} [data-select-profile]`)).toBeChecked();
      await browser.locator(`${rowSel} [data-row-action="field_name"]`).focus();
      await browser.keyboard.press('Enter');
      await browser.locator('#field-value').fill(renamed);
      await browser.keyboard.press('Enter');
      await expect(renamedRow).toBeVisible();
      await expect(browser.locator(`${renamedSel} [data-select-profile]`)).toBeChecked();

      // Delete: Escape cancels, and confirming moves focus to the neighbouring row instead of dropping it.
      const neighbour = await browser.evaluate((profile) => {
        const rows = [...document.querySelectorAll<HTMLElement>('#sheet [data-row-profile]')];
        const index = rows.findIndex((el) => el.dataset.rowProfile === profile);
        return (rows[index + 1] ?? rows[index - 1])?.dataset.rowProfile;
      }, renamed);
      expect(neighbour).toBeTruthy();
      await browser.locator(`${renamedSel} [data-row-action="delete"]`).focus();
      await browser.keyboard.press('Enter');
      await expect(browser.locator('#modal-root .btn-danger')).toBeVisible();
      await browser.keyboard.press('Escape');
      await expect(browser.locator('#modal-root .modal')).toHaveCount(0);
      await expect(renamedRow).toBeVisible();
      expect(await focusedRow()).toBe(renamed);
      await browser.keyboard.press('Enter');
      await browser.locator('#modal-root .btn-danger').focus();
      await browser.keyboard.press('Enter');
      await expect(renamedRow).toHaveCount(0);
      await expect.poll(focusedRow).toBe(neighbour);
      expect(await focused()).toBe('delete');
    } finally {
      await removeLeftovers();
    }
  }
});
