import { expect, test } from '@playwright/test';
import { existsSync, mkdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { DEMO, demoProjectId, trackPageErrors } from './helpers.mjs';

/*
 * Demo tests run against the default --demo server (editing disabled).
 * The live test runs only when AO_MODELS_E2E_PROJECT and AO_MODELS_E2E_HOME are set,
 * against a real dashboard started with a temporary HOME and a temporary project.
 * It edits the Worker choice through the screen and checks the TOML file on disk.
 */

const LIVE_PROJECT = process.env.AO_MODELS_E2E_PROJECT || '';
const LIVE_HOME = process.env.AO_MODELS_E2E_HOME || '';
const SHOTS = process.env.AO_MODELS_E2E_SHOTS || join(process.cwd(), 'test-results', 'models-e2e');

let errors = [];

test.beforeEach(async ({ page }) => {
  errors = trackPageErrors(page);
});

test.afterEach(async () => {
  expect(errors, 'browser console, page and HTTP errors').toEqual([]);
});

async function openModels(page, projectId) {
  await page.goto(`/#/p/${projectId}/models`, { waitUntil: 'domcontentloaded' });
  await page.waitForSelector('#view-models:not(.hidden) .model-card');
  await page.waitForSelector('.model-card[data-platform="codex"][data-list-state="ready"]', { timeout: 30_000 });
}

test.describe('Models screen (demo)', () => {
  test('lists Lead and Worker for every platform, read-only in demo mode', async ({ page }) => {
    const projectId = await demoProjectId(page, DEMO.ai);
    await openModels(page, projectId);
    await expect(page.locator('.model-card')).toHaveCount(5);
    for (const platform of ['codex', 'opencode', 'claude', 'antigravity', 'cursor']) {
      await expect(page.locator(`#model-card-${platform} .model-role`)).toHaveCount(2);
    }
    await expect(page.locator('#model-codex-orchestrator .model-role-legend .model-role-name')).toHaveText('Lead');
    await expect(page.locator('#model-codex-subagent .model-role-legend .model-role-name')).toHaveText('Worker');
    await expect(page.locator('#models-notice')).toBeVisible();
    await expect(page.locator('#models-notice')).toContainText('Demo data');
    await expect(page.locator('#model-codex-subagent-model')).toBeDisabled();
    await expect(page.locator('#model-codex-subagent-save')).toBeDisabled();
    const visible = await page.locator('#view-models').innerText();
    expect(visible).not.toMatch(/orchestrator|subagent/i);
  });

  test('a platform without a list shows its detail text and no broken selector', async ({ page }) => {
    const projectId = await demoProjectId(page, DEMO.ai);
    await page.route(/\/api\/models\/cursor(\?|$)/, (route) => route.fulfill({
      json: { platform: 'cursor', status: 'auth_required', detail: 'Cursor Agent is not signed in; run `agent login`, then re-run model_setup', models: [], cli_version: null, cached: false },
    }));
    await openModels(page, projectId);
    const card = page.locator('#model-card-cursor');
    await expect(card).toHaveAttribute('data-list-state', 'unavailable');
    await expect(card.locator('.model-note')).toContainText('not signed in');
    await expect(card.locator('select')).toHaveCount(0);
  });

  test('390 px: one column, no horizontal scroll, touch-sized controls', async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const projectId = await demoProjectId(page, DEMO.ai);
    await openModels(page, projectId);
    const columns = await page.locator('#model-card-codex .model-roles').evaluate((node) =>
      getComputedStyle(node).gridTemplateColumns.split(' ').filter(Boolean).length);
    expect(columns).toBe(1);
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    expect(overflow).toBeLessThanOrEqual(0);
    // offsetHeight: the entry animation shifts getBoundingClientRect() by a fraction of a pixel.
    const height = await page.locator('#model-codex-subagent-model').evaluate((node) => node.offsetHeight);
    expect(height).toBeGreaterThanOrEqual(44);
  });

  test('controls have accessible names from their labels, and the role boxes are grouped', async ({ page }) => {
    const projectId = await demoProjectId(page, DEMO.ai);
    await openModels(page, projectId);
    await expect(page.getByLabel('Model', { exact: true }).first()).toHaveAttribute('id', 'model-codex-orchestrator-model');
    await expect(page.getByLabel('Effort', { exact: true }).first()).toHaveAttribute('id', 'model-codex-orchestrator-effort');
    await expect(page.locator('fieldset.model-role')).toHaveCount(10);
    await expect(page.locator('#model-codex-orchestrator-save')).toHaveText('Save');
  });

  test('language switch keeps the screen in Turkish without internal role names', async ({ page }) => {
    const projectId = await demoProjectId(page, DEMO.ai);
    await openModels(page, projectId);
    await page.click('#lang-toggle');
    await expect(page.locator('#model-codex-subagent .model-role-legend .model-role-name')).toHaveText('İşçi');
    await expect(page.locator('#model-codex-orchestrator .model-role-legend .model-role-name')).toHaveText('Yönetici');
    await expect(page.locator('#view-models h1')).toHaveText('Modeller');
    await page.click('#lang-toggle');
  });
});

test.describe('Models screen (live dashboard, temporary home)', () => {
  test.skip(!LIVE_PROJECT || !LIVE_HOME, 'set AO_MODELS_E2E_PROJECT and AO_MODELS_E2E_HOME to run the live check');

  const tomlPath = () => join(LIVE_HOME, '.auto-orchestrator', 'models.toml');
  const readToml = () => (existsSync(tomlPath()) ? readFileSync(tomlPath(), 'utf8') : '');

  test('changing the Worker model and effort saves to the file and shows after reload', async ({ page }) => {
    mkdirSync(SHOTS, { recursive: true });
    await page.setViewportSize({ width: 1440, height: 900 });
    await openModels(page, LIVE_PROJECT);
    const modelSelect = page.locator('#model-codex-subagent-model');
    await expect(modelSelect.locator('option[value="gpt-6-luna"]')).toHaveCount(1);
    await modelSelect.selectOption('gpt-6-luna');
    await page.locator('#model-codex-subagent-effort').selectOption('high');
    await expect(page.locator('#model-codex-subagent-save')).toBeEnabled();
    await page.click('#model-codex-subagent-save');
    await expect(page.locator('#model-codex-subagent-result')).toHaveText('Saved.', { timeout: 60_000 });

    const toml = readToml();
    expect(toml).toMatch(/\[codex\]/);
    expect(toml).toMatch(/subagent = \{ model = "gpt-6-luna", effort = "high" \}/);

    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.waitForSelector('.model-card[data-platform="codex"][data-list-state="ready"]', { timeout: 30_000 });
    await expect(page.locator('#model-codex-subagent .model-value')).toHaveText('GPT-6-Luna · high');
    await expect(page.locator('#model-codex-subagent .model-badge')).toHaveText('Verified');
    await page.screenshot({ path: join(SHOTS, 'models-desktop-1440x900.png'), fullPage: true });
  });

  test('the same screen at 390 px after the change, then removing the choice', async ({ page }) => {
    mkdirSync(SHOTS, { recursive: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await openModels(page, LIVE_PROJECT);
    await expect(page.locator('#model-codex-subagent .model-value')).toHaveText('GPT-6-Luna · high');
    await page.screenshot({ path: join(SHOTS, 'models-mobile-390x844.png'), fullPage: true });

    await page.locator('#model-codex-subagent-model').selectOption('');
    await page.click('#model-codex-subagent-save');
    await expect(page.locator('#model-codex-subagent-result')).toHaveText('Choice removed.', { timeout: 60_000 });
    expect(readToml()).not.toMatch(/subagent = \{ model = "gpt-6-luna"/);
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.waitForSelector('.model-card[data-platform="codex"][data-list-state="ready"]', { timeout: 30_000 });
    await expect(page.locator('#model-codex-subagent .model-value')).toHaveText('Not set');
  });
});
