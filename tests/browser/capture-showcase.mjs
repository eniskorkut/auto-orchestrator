// Capture the README showcase screenshots from the real dashboard demo server.
// Usage: python3.11 tools/dashboard.py --demo --port 8791 &
//        node tests/browser/capture-showcase.mjs
// AO_SHOWCASE_OUT overrides the output folder (default: docs/assets/). Write to a
// scratch folder when testing so the committed images are not replaced.
import { chromium } from '@playwright/test';
import { mkdir } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const BASE = process.env.AO_SHOWCASE_URL || 'http://127.0.0.1:8791';
const OUT = process.env.AO_SHOWCASE_OUT
  ? resolve(process.env.AO_SHOWCASE_OUT)
  : fileURLToPath(new URL('../../docs/assets/', import.meta.url));
const browser = await chromium.launch({
  channel: process.env.AO_BROWSER_CHANNEL || 'chrome',
  headless: true,
});
const page = await browser.newPage({
  viewport: { width: 1440, height: 900 },
  deviceScaleFactor: 1,
  reducedMotion: 'reduce',
});

async function capture(name, path, prepare, options = {}) {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(`${BASE}/${path}`, { waitUntil: 'domcontentloaded' });
  await page.waitForSelector('.view:not(.hidden)');
  await prepare();
  if (options.fullPage) {
    // The sidebar is 100vh, so grow the viewport to the page height instead of
    // using fullPage, which would cut the sidebar at the first screen.
    const height = await page.evaluate(() => document.documentElement.scrollHeight);
    await page.setViewportSize({ width: 1440, height });
  }
  await page.screenshot({ path: join(OUT, name), type: 'png' });
}

await mkdir(OUT, { recursive: true });

// All projects: one link card per registered project.
await capture('dashboard-overview.png', '#/overview', async () => {
  await page.locator('#view-overview .project-card').first().waitFor();
});

// Global overview for the MULTIPROJECT doc (same screen, second image).
await capture('global-overview-demo.png', '#/overview', async () => {
  await page.locator('#view-overview .project-card').first().waitFor();
});

const projects = await (await page.request.get(`${BASE}/api/projects`)).json();
const project = projects.projects.find((item) => item.name === 'AI Research Lab');
if (!project) throw new Error('demo project AI Research Lab missing');
const base = `#/p/${project.project_id}`;

// Task board with milestones (full page).
await capture('teamwork-workflow.png', `${base}/board`, async () => {
  await page.locator('#board-milestones:not(:empty)').waitFor();
  await page.locator('#board .board-col').first().waitFor();
}, { fullPage: true });

// Runs: verified demo run selected, evidence chain visible.
async function openVerifiedRun() {
  await page.locator('.run-item[data-run-id="demo-verified"]').click();
  await page.locator('.run-item[data-run-id="demo-verified"][aria-current="true"]').waitFor();
}

await capture('verified-completion.png', `${base}/runs`, openVerifiedRun);
await capture('dashboard-demo.png', `${base}/runs`, openVerifiedRun);

// Virtual office: one continuous canvas per project.
await capture('agent-office-demo.png', `${base}/office`, async () => {
  await page.locator('#office-summary:not(:empty)').waitFor();
  await page.locator('canvas.office-canvas').waitFor();
});

await browser.close();
console.log('showcase screenshots written to', OUT);
