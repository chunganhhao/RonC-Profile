import { test } from '@e2e-dev/web';
import { expect } from 'e2e';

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
