import { test } from '@e2e-dev/web';
import { expect } from 'e2e';

for (const [option, selector] of [
  ['language', '[data-lang="vi"]'],
  ['theme', '[data-theme-btn="light"]'],
  ['color', '[data-accent-btn="orange"]'],
]) {
  test(`Appearance Escape resets the menu and restores focus from ${option}`, async ({ app, browser }) => {
    await app.open('/');
    await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
    await browser.locator('#login-form button').click();
    await browser.locator('#prefs-btn').click();
    await browser.locator('#lang-select-btn').click();
    await expect(browser.locator('#lang-menu')).toBeVisible();
    await browser.evaluate((target) => document.querySelector<HTMLElement>(target)!.focus(), selector);
    await expect(browser.locator(`${selector}:focus`)).toHaveCount(1);
    await browser.keyboard.press('Escape');
    await expect(browser.locator('#prefs-popover')).toBeHidden();
    await expect(browser.locator('#prefs-btn')).toHaveAttribute('aria-expanded', 'false');
    await expect(browser.locator('#lang-select-btn')).toHaveAttribute('aria-expanded', 'false');
    await expect(browser.locator('#prefs-btn:focus')).toHaveCount(1);
    await browser.keyboard.press('Enter');
    await expect(browser.locator('#prefs-popover')).toBeVisible();
    await expect(browser.locator('#lang-menu')).toBeHidden();
  });
}

test('Appearance dismissal by outside click keeps focus on the clicked control', async ({ app, browser }) => {
  await app.open('/');
  await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
  await browser.locator('#login-form button').click();
  await browser.locator('#prefs-btn').click();
  await browser.locator('#lang-select-btn').click();
  await browser.locator('#search').click();
  await expect(browser.locator('#prefs-popover')).toBeHidden();
  await expect(browser.locator('#prefs-btn')).toHaveAttribute('aria-expanded', 'false');
  await expect(browser.locator('#lang-select-btn')).toHaveAttribute('aria-expanded', 'false');
  await expect(browser.locator('#search:focus')).toHaveCount(1);
});

test('Appearance language selection keeps the popover open and restores focus to the picker', async ({ app, browser }) => {
  await app.open('/');
  await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
  await browser.locator('#login-form button').click();
  await browser.locator('#prefs-btn').click();
  await browser.locator('#lang-select-btn').click();
  await browser.evaluate(() => document.querySelector<HTMLButtonElement>('[data-lang="vi"]')!.focus());
  await browser.keyboard.press('Enter');
  await expect(browser.locator('#prefs-popover')).toBeVisible();
  await expect(browser.locator('#lang-menu')).toBeHidden();
  await expect(browser.locator('#lang-select-btn')).toHaveAttribute('aria-expanded', 'false');
  await expect(browser.locator('#lang-select-btn:focus')).toHaveCount(1);
  await expect(browser.locator('html')).toHaveAttribute('lang', 'vi');
});

test('Appearance trigger closes its language submenu when toggled off', async ({ app, browser }) => {
  await app.open('/');
  await browser.locator('#token').fill('fixture-token-' + 't'.repeat(32));
  await browser.locator('#login-form button').click();
  await browser.locator('#prefs-btn').click();
  await browser.locator('#lang-select-btn').click();
  await browser.locator('#prefs-btn').click();
  await expect(browser.locator('#prefs-popover')).toBeHidden();
  await expect(browser.locator('#lang-select-btn')).toHaveAttribute('aria-expanded', 'false');
  await browser.locator('#prefs-btn').click();
  await expect(browser.locator('#lang-menu')).toBeHidden();
});

test('Manage Extensions keeps the unsaved profile editor draft', async ({ app, browser }) => {
  const name = 'Extension Draft Fixture';
  const token = 'fixture-token-' + 't'.repeat(32);
  await app.open('/');
  await browser.locator('#token').fill(token);
  await browser.locator('#login-form button').click();
  await browser.evaluate(async ({ name, token }) => {
    const res = await fetch('/api/v1/profiles', {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, engine: 'chrome', os_type: 'macos' }),
    });
    if (!res.ok) throw new Error(`Profile create failed (${res.status})`);
  }, { name, token });
  try {
    await browser.locator('#sync-btn').click();
    await browser.locator(`[aria-label="Edit: ${name}"]`).click();
    const notes = browser.locator('#f-notes');
    await notes.fill('Unsaved editor note');
    await browser.locator('button:text-is("Manage Extensions")').click();
    await expect(browser.locator('#ext-upload-btn')).toBeVisible();
    await browser.keyboard.press('Escape');
    await expect(browser.locator('#ext-upload-btn')).toHaveCount(0);
    await expect(notes).toHaveValue('Unsaved editor note');
    await expect(browser.locator('button:text-is("Manage Extensions"):focus')).toHaveCount(1);
  } finally {
    await browser.evaluate(async ({ name, token }) => {
      await fetch('/api/v1/profiles/' + encodeURIComponent(name), {
        method: 'DELETE', headers: { Authorization: `Bearer ${token}` },
      });
    }, { name, token });
  }
});

test('saving profile edits preserves assignments saved in the extension manager', async ({ app, browser }) => {
  const name = 'Extension Assignment Fixture';
  const token = 'fixture-token-' + 't'.repeat(32);
  const profilePath = '/api/v1/profiles/' + encodeURIComponent(name);
  // ZIP archives containing only a manifest.json for Editor Fixture and Manager Fixture.
  const archives = [
    'UEsDBBQAAAAAAAAAIQAF1FXeQwAAAEMAAAANAAAAbWFuaWZlc3QuanNvbnsibWFuaWZlc3RfdmVyc2lvbiI6IDMsICJuYW1lIjogIkVkaXRvciBGaXh0dXJlIiwgInZlcnNpb24iOiAiMS4wIn1QSwECFAMUAAAAAAAAACEABdRV3kMAAABDAAAADQAAAAAAAAAAAAAAgAEAAAAAbWFuaWZlc3QuanNvblBLBQYAAAAAAQABADsAAABuAAAAAAA=',
    'UEsDBBQAAAAAAAAAIQA6G01TRAAAAEQAAAANAAAAbWFuaWZlc3QuanNvbnsibWFuaWZlc3RfdmVyc2lvbiI6IDMsICJuYW1lIjogIk1hbmFnZXIgRml4dHVyZSIsICJ2ZXJzaW9uIjogIjEuMCJ9UEsBAhQDFAAAAAAAAAAhADobTVNEAAAARAAAAA0AAAAAAAAAAAAAAIABAAAAAG1hbmlmZXN0Lmpzb25QSwUGAAAAAAEAAQA7AAAAbwAAAAAA',
  ];
  await app.open('/');
  await browser.locator('#token').fill(token);
  await browser.locator('#login-form button').click();
  const ids = await browser.evaluate(async ({ name, token, archives }) => {
    const headers = { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' };
    const ids: string[] = [];
    for (const [index, zip_base64] of archives.entries()) {
      const res = await fetch('/api/v1/extensions/upload', {
        method: 'POST', headers, body: JSON.stringify({ filename: `assignment-${index}.zip`, zip_base64 }),
      });
      if (!res.ok) throw new Error(`Extension upload failed (${res.status})`);
      ids.push((await res.json()).id);
    }
    const res = await fetch('/api/v1/profiles', {
      method: 'POST', headers, body: JSON.stringify({ name, engine: 'chrome', os_type: 'macos' }),
    });
    if (!res.ok) throw new Error(`Profile create failed (${res.status})`);
    return ids;
  }, { name, token, archives });
  try {
    await browser.locator('#sync-btn').click();
    await browser.locator(`[aria-label="Edit: ${name}"]`).click();
    await browser.locator('#f-notes').fill('Keep this draft');
    await browser.locator('label:has-text("Editor Fixture") input').click();
    await browser.locator('button:text-is("Manage Extensions")').click();
    await browser.locator('[aria-label="Settings: Manager Fixture"]').click();
    await browser.locator(`label:has-text("${name} (CHROME)") input`).click();
    await browser.evaluate((id) => {
      const original = window.fetch;
      const settings = document.querySelector('[aria-label="Settings: Manager Fixture"]')!;
      settings.setAttribute('data-before-save', '');
      let saved = false;
      let holdNextProfileList = false;
      window.fetch = async (url, options) => {
        if (url === `/api/v1/extensions/${id}` && options?.method === 'PATCH') {
          const res = await original(url, options);
          saved = res.ok;
          return res;
        }
        if (holdNextProfileList && url === '/api/v1/profiles?panel=true') {
          holdNextProfileList = false;
          await new Promise<void>((resolve) => {
            document.addEventListener('release-fixture-refresh', () => resolve(), { once: true });
          });
        }
        if (saved && url === '/api/v1/browser') {
          saved = false;
          holdNextProfileList = true;
          document.querySelector<HTMLButtonElement>('#sync-btn')!.click();
        }
        return original(url, options);
      };
    }, ids[1]);
    await browser.locator('button:text-is("Confirm")').click();
    await expect(browser.locator('[data-before-save]')).toHaveCount(0);
    const readProfile = () => browser.evaluate(async ({ profilePath, token }) => {
      const res = await fetch(profilePath, { headers: { Authorization: `Bearer ${token}` } });
      if (!res.ok) throw new Error(`Profile read failed (${res.status})`);
      const { extension_ids, notes } = await res.json();
      return { extension_ids, notes };
    }, { profilePath, token });
    expect((await readProfile()).extension_ids).toEqual([ids[1]]);
    await browser.keyboard.press('Escape');
    await browser.locator('button:text-is("Save changes")').click();
    await expect(browser.locator('#f-notes')).toHaveCount(0);
    const saved = await readProfile();
    expect(saved.extension_ids.sort()).toEqual([...ids].sort());
    expect(saved.notes).toBe('Keep this draft');
  } finally {
    await browser.evaluate(async ({ profilePath, token, ids }) => {
      document.dispatchEvent(new Event('release-fixture-refresh'));
      const headers = { Authorization: `Bearer ${token}` };
      await fetch(profilePath, { method: 'DELETE', headers });
      for (const id of ids) await fetch('/api/v1/extensions/' + id, { method: 'DELETE', headers });
    }, { profilePath, token, ids });
  }
});

test('cookie import retries when the same file is selected again', async ({ app, browser }) => {
  const name = 'Cookie Retry Fixture';
  const token = 'fixture-token-' + 't'.repeat(32);
  await app.open('/');
  await browser.locator('#token').fill(token);
  await browser.locator('#login-form button').click();
  await browser.evaluate(async ({ name, token }) => {
    const res = await fetch('/api/v1/profiles', {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, engine: 'chrome', os_type: 'macos' }),
    });
    if (!res.ok) throw new Error(`Profile create failed (${res.status})`);
  }, { name, token });
  try {
    await browser.locator('#sync-btn').click();
    await browser.locator(`[aria-label="Cookies & fingerprint: ${name}"]`).click();
    const chooser = browser.locator('.modal .choice button:has(b:text-is("Import cookies"))');
    const status = browser.locator('.modal [role=status]');
    const fixture = 'tests/fixtures/empty-cookies.json';
    const path = `/api/v1/profiles/${encodeURIComponent(name)}/cookies`;
    await chooser.setInputFiles(fixture);
    await expect(status).toHaveText('No valid cookies found in the input');
    const [response] = await Promise.all([
      browser.waitForResponse(`**${path}`, { timeout: 3000 }),
      chooser.setInputFiles(fixture),
    ]);
    expect(response.status).toBe(200);
    await expect(status).toHaveText('No valid cookies found in the input');
  } finally {
    await browser.evaluate(async ({ name, token }) => {
      await fetch('/api/v1/profiles/' + encodeURIComponent(name), {
        method: 'DELETE', headers: { Authorization: `Bearer ${token}` },
      });
    }, { name, token });
  }
});

test('async modals deduplicate opens and restore opener focus on Escape', async ({ app, browser }) => {
  const token = 'fixture-token-' + 't'.repeat(32);
  await app.open('/');
  await browser.locator('#token').fill(token);
  await browser.locator('#login-form button').click();
  await expect(browser.locator('#cores-btn')).toBeVisible();

  await browser.evaluate(() => {
    const original = window.fetch;
    window.fetch = async (url, options) => {
      if (typeof url === 'string' && (url === '/api/v1/cores' || url.startsWith('/api/v1/mcp/setup'))) {
        await new Promise((r) => setTimeout(r, 250));
      }
      return original(url, options);
    };
  });

  // Double-activate Browser cores while /cores is in flight and move focus away mid-flight.
  await browser.locator('#cores-btn').focus();
  await browser.evaluate(() => {
    document.getElementById('cores-btn')!.click();
    document.getElementById('cores-btn')!.click();
    document.getElementById('new-btn')!.focus();
  });
  await expect(browser.locator('#modal-root .modal')).toHaveCount(1);
  await browser.keyboard.press('Escape');
  await expect(browser.locator('#modal-root .modal')).toHaveCount(0);
  await expect(browser.locator('#cores-btn:focus')).toHaveCount(1);

  // Double-activate Connect AI (MCP) while /mcp/setup is in flight and move focus away mid-flight.
  await browser.locator('#mcp-btn').focus();
  await browser.evaluate(() => {
    document.getElementById('mcp-btn')!.click();
    document.getElementById('mcp-btn')!.click();
    document.getElementById('new-btn')!.focus();
  });
  await expect(browser.locator('#modal-root .modal')).toHaveCount(1);
  await browser.keyboard.press('Escape');
  await expect(browser.locator('#modal-root .modal')).toHaveCount(0);
  await expect(browser.locator('#mcp-btn:focus')).toHaveCount(1);
});

test('MCP Guide client chips keep keyboard focus when switched with Enter', async ({ app, browser }) => {
  const token = 'fixture-token-' + 't'.repeat(32);
  await app.open('/');
  await browser.locator('#token').fill(token);
  await browser.locator('#login-form button').click();
  await browser.locator('#mcp-btn').click();
  const chips = browser.locator('#modal-root .modal .chips button');
  await expect(chips.nth(1)).toBeVisible();
  await chips.nth(1).focus();
  await browser.keyboard.press('Enter');
  await expect(browser.locator('#modal-root .modal .chips button.active:focus')).toHaveCount(1);
});

test('Edit Tags remove button keeps keyboard focus on remaining tags or tag input', async ({ app, browser }) => {
  const name = 'Tag Focus Fixture';
  const token = 'fixture-token-' + 't'.repeat(32);
  await app.open('/');
  await browser.locator('#token').fill(token);
  await browser.locator('#login-form button').click();
  await browser.evaluate(async ({ name, token }) => {
    const res = await fetch('/api/v1/profiles', {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, engine: 'chrome', os_type: 'macos', tags: ['alpha', 'beta'] }),
    });
    if (!res.ok) throw new Error(`Profile create failed (${res.status})`);
  }, { name, token });
  try {
    await browser.locator('#sync-btn').click();
    await browser.locator(`[aria-label="Edit Tags: ${name}"]`).click();
    const removeAlpha = browser.locator('#modal-root .modal .tag button').first();
    await removeAlpha.focus();
    await browser.keyboard.press('Enter');
    await expect(browser.locator('#modal-root .modal .tag button:focus')).toHaveCount(1);
    await browser.keyboard.press('Enter');
    await expect(browser.locator('#tag-input:focus')).toHaveCount(1);
  } finally {
    await browser.evaluate(async ({ name, token }) => {
      await fetch('/api/v1/profiles/' + encodeURIComponent(name), {
        method: 'DELETE', headers: { Authorization: `Bearer ${token}` },
      });
    }, { name, token });
  }
});

test('Extensions modal keeps keyboard focus across toggle and delete', async ({ app, browser }) => {
  const token = 'fixture-token-' + 't'.repeat(32);
  const archives = [
    'UEsDBBQAAAAAAAAAIQAF1FXeQwAAAEMAAAANAAAAbWFuaWZlc3QuanNvbnsibWFuaWZlc3RfdmVyc2lvbiI6IDMsICJuYW1lIjogIkVkaXRvciBGaXh0dXJlIiwgInZlcnNpb24iOiAiMS4wIn1QSwECFAMUAAAAAAAAACEABdRV3kMAAABDAAAADQAAAAAAAAAAAAAAgAEAAAAAbWFuaWZlc3QuanNvblBLBQYAAAAAAQABADsAAABuAAAAAAA=',
    'UEsDBBQAAAAAAAAAIQA6G01TRAAAAEQAAAANAAAAbWFuaWZlc3QuanNvbnsibWFuaWZlc3RfdmVyc2lvbiI6IDMsICJuYW1lIjogIk1hbmFnZXIgRml4dHVyZSIsICJ2ZXJzaW9uIjogIjEuMCJ9UEsBAhQDFAAAAAAAAAAhADobTVNEAAAARAAAAA0AAAAAAAAAAAAAAIABAAAAAG1hbmlmZXN0Lmpzb25QSwUGAAAAAAEAAQA7AAAAbwAAAAAA',
  ];
  await app.open('/');
  await browser.locator('#token').fill(token);
  await browser.locator('#login-form button').click();
  const ids = await browser.evaluate(async ({ token, archives }) => {
    const headers = { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' };
    const ids: string[] = [];
    for (const [index, zip_base64] of archives.entries()) {
      const res = await fetch('/api/v1/extensions/upload', {
        method: 'POST', headers, body: JSON.stringify({ filename: `focus-ext-${index}.zip`, zip_base64 }),
      });
      if (!res.ok) throw new Error(`Extension upload failed (${res.status})`);
      ids.push((await res.json()).id);
    }
    return ids;
  }, { token, archives });
  try {
    await browser.locator('#ext-btn').click();
    const firstSwitch = browser.locator('#modal-root .modal .ext-switch').first();
    await expect(firstSwitch).toBeVisible();
    const settings = browser.locator('#modal-root .modal .ext-acts button:not(.danger)').first();
    await settings.focus();
    await browser.keyboard.press('Enter');
    const confirm = browser.locator('#modal-root .modal:last-child .modal-foot .btn-act');
    await confirm.focus();
    await browser.keyboard.press('Enter');
    await expect(browser.locator('#modal-root .modal')).toHaveCount(1);
    await expect(browser.locator('#modal-root .modal .ext-acts button:not(.danger):focus')).toHaveCount(1);

    await firstSwitch.focus();
    await Promise.all([
      browser.waitForResponse('**/api/v1/extensions', { timeout: 3000 }),
      browser.keyboard.press('Space'),
    ]);
    await expect(browser.locator('#modal-root .modal .ext-switch:focus')).toHaveCount(1);

    const firstDelete = browser.locator('#modal-root .modal .ext-acts .danger').first();
    await firstDelete.focus();
    await browser.keyboard.press('Enter');
    await expect(browser.locator('#modal-root .modal .ext-card')).toHaveCount(1);
    await expect(browser.locator('#modal-root .modal .ext-switch:focus')).toHaveCount(1);
    await browser.locator('#modal-root .modal .ext-acts .danger').first().focus();
    await browser.keyboard.press('Enter');
    await expect(browser.locator('#modal-root .modal .ext-card')).toHaveCount(0);
    await expect(browser.locator('#ext-upload-btn:focus')).toHaveCount(1);
  } finally {
    await browser.evaluate(async ({ token, ids }) => {
      const headers = { Authorization: `Bearer ${token}` };
      for (const id of ids) await fetch('/api/v1/extensions/' + id, { method: 'DELETE', headers });
    }, { token, ids });
  }
});
