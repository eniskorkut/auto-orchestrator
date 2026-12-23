import { expect, test } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { DEMO, clickAgent, demoProjectId, openOffice, trackPageErrors, waitForSettled } from './helpers.mjs';

/*
 * Design foundation: type floor, no page-level horizontal scroll, the sidebar
 * above 860px, the compact sections row at 768px and 390px, tab keys, and text
 * contrast. Each page loads once per theme; the sizes are applied by resizing.
 * AO_DESIGN_SHOTS=<dir> also writes review screenshots (off by default).
 */

const THEMES = ['dark', 'light'];
const ROUTES = ['overview', 'office', 'runs', 'board', 'workspaces', 'models', 'method'];
const SIZES = [
  { width: 1440, height: 900 },
  { width: 1280, height: 800 },
  { width: 1024, height: 768 },
  { width: 768, height: 1024 },
  { width: 390, height: 844 },
];
const SHOTS = process.env.AO_DESIGN_SHOTS || '';

let errors = [];

test.beforeEach(async ({ page }) => {
  errors = trackPageErrors(page);
});

test.afterEach(async () => {
  expect(errors, 'browser console, page and HTTP errors').toEqual([]);
});

async function setTheme(page, theme) {
  await page.addInitScript((value) => {
    try {
      localStorage.setItem('ao-theme', value);
    } catch (error) {
      /* storage unavailable: the page falls back to dark */
    }
  }, theme);
}

async function routeUrl(page, route) {
  if (route === 'overview') return '/#/overview';
  const projectId = await demoProjectId(page, DEMO.ai);
  return `/#/p/${projectId}/${route}`;
}

async function openRoute(page, route) {
  await page.goto(await routeUrl(page, route), { waitUntil: 'domcontentloaded' });
  await page.waitForSelector(`#view-${route}:not(.hidden)`, { timeout: 20_000 });
  await page.waitForTimeout(250);
}

/** Runs inside the page: layout facts for the current viewport. */
function layoutFacts() {
  const visibleText = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let node = walker.nextNode();
  while (node) {
    const text = node.textContent.trim();
    const el = node.parentElement;
    if (text && el && !el.closest('canvas, svg')) {
      const style = getComputedStyle(el);
      const visible = style.visibility !== 'hidden' && el.getClientRects().length > 0;
      const size = parseFloat(style.fontSize);
      if (visible && size < 12) {
        const cls = typeof el.className === 'string' ? el.className.trim().split(/\s+/).filter(Boolean).slice(0, 2).join('.') : '';
        visibleText.push(`${el.tagName.toLowerCase()}${el.id ? '#' + el.id : ''}${cls ? '.' + cls : ''} ${size}px "${text.slice(0, 30)}"`);
      }
    }
    node = walker.nextNode();
  }
  const rect = (selector) => {
    const el = document.querySelector(selector);
    if (!el || el.getClientRects().length === 0) return null;
    const box = el.getBoundingClientRect();
    return { top: box.top, bottom: box.bottom, left: box.left, width: box.width };
  };
  const link = document.querySelector('#all-projects-link');
  return {
    smallText: visibleText.slice(0, 20),
    overflow: document.documentElement.scrollWidth - window.innerWidth,
    sidebar: rect('.sidebar'),
    brand: rect('.brand'),
    sectionsRow: rect('.sidebar-nav'),
    main: rect('main'),
    allProjectsVisible: Boolean(link && link.getClientRects().length > 0 && getComputedStyle(link).visibility !== 'hidden'),
  };
}

test.describe('Design foundation', () => {
  for (const theme of THEMES) {
    test(`${theme} theme: type floor, no horizontal scroll, sidebar and compact rows at every size`, async ({ page }) => {
      test.setTimeout(120_000);
      await setTheme(page, theme);
      for (const route of ROUTES) {
        await openRoute(page, route);
        for (const size of SIZES) {
          await page.setViewportSize(size);
          await page.waitForTimeout(120);
          const facts = await page.evaluate(layoutFacts);
          const label = `${theme} ${route} ${size.width}x${size.height}`;
          expect(facts.smallText, `${label}: text below 12px`).toEqual([]);
          expect(facts.overflow, `${label}: horizontal page scroll`).toBeLessThanOrEqual(0);
          if (size.width > 860) {
            expect(Math.round(facts.sidebar.width), `${label}: sidebar width`).toBe(232);
            expect(facts.allProjectsVisible, `${label}: All projects link visible`).toBe(true);
          } else {
            expect(facts.sectionsRow.top, `${label}: sections row under the top bar`).toBeGreaterThanOrEqual(facts.brand.bottom - 1);
            expect(facts.main.top, `${label}: main starts below the sections row`).toBeGreaterThanOrEqual(facts.sectionsRow.bottom - 1);
          }
          if (SHOTS && (size.width === 1440 || (size.width === 390 && ['overview', 'runs', 'board'].includes(route)))) {
            mkdirSync(SHOTS, { recursive: true });
            await page.screenshot({ path: join(SHOTS, `${theme}-${route}-${size.width}x${size.height}.png`), fullPage: false });
          }
        }
      }
    });

    test(`${theme} theme: text tokens keep 4.5:1 contrast on every surface`, async ({ page }) => {
      await setTheme(page, theme);
      await openRoute(page, 'runs');
      const result = await page.evaluate(() => {
        const root = getComputedStyle(document.documentElement);
        const hex = (name) => {
          const value = root.getPropertyValue(name).trim();
          const m = /^#([0-9a-f]{6})$/i.exec(value);
          if (!m) return { name, value, rgb: null };
          const n = parseInt(m[1], 16);
          return { name, value, rgb: [(n >> 16) & 255, (n >> 8) & 255, n & 255] };
        };
        const luminance = ([r, g, b]) => {
          const lin = (c) => {
            const s = c / 255;
            return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
          };
          return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
        };
        const ratio = (a, b) => {
          const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
          return (hi + 0.05) / (lo + 0.05);
        };
        const texts = ['--text', '--muted', '--faint'].map(hex);
        const surfaces = ['--bg', '--bg-soft', '--panel', '--panel-2'].map(hex);
        const rows = [];
        for (const t of texts) {
          for (const s of surfaces) {
            if (!t.rgb || !s.rgb) {
              rows.push({ text: t.name, surface: s.name, ratio: 0, note: `unparsed ${t.value} ${s.value}` });
              continue;
            }
            rows.push({ text: t.name, surface: s.name, ratio: Math.round(ratio(t.rgb, s.rgb) * 100) / 100 });
          }
        }
        return { theme: document.documentElement.dataset.theme, rows };
      });
      expect(result.theme).toBe(theme);
      const failing = result.rows.filter((row) => !(row.ratio >= 4.5));
      expect(failing, `${theme}: contrast below 4.5:1`).toEqual([]);
    });
  }

  test('ArrowDown and ArrowUp move the selected section like ArrowRight and ArrowLeft', async ({ page }) => {
    await setTheme(page, 'dark');
    await openRoute(page, 'office');
    await page.locator('#tab-office').focus();
    await page.keyboard.press('ArrowDown');
    await expect(page.locator('#tab-runs')).toHaveAttribute('aria-selected', 'true');
    await expect(page.locator('#tab-runs')).toBeFocused();
    await page.keyboard.press('ArrowUp');
    await expect(page.locator('#tab-office')).toHaveAttribute('aria-selected', 'true');
    await page.keyboard.press('ArrowRight');
    await expect(page.locator('#tab-runs')).toHaveAttribute('aria-selected', 'true');
    await page.keyboard.press('ArrowLeft');
    await expect(page.locator('#tab-office')).toHaveAttribute('aria-selected', 'true');
  });
});

/*
 * Overview, runs and shell: the demo label on every width, the project group,
 * the "Needs attention" links, select arrows inside their boxes, run detail
 * text that is not cut, and the phone top bar edges.
 */
test.describe('Overview, runs and shell', () => {
  test.beforeEach(async ({ page }) => {
    await setTheme(page, 'dark');
  });

  test('needs attention lists three blocked tasks and the first row opens that project board', async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto('/#/overview', { waitUntil: 'domcontentloaded' });
    await page.waitForSelector('#project-grid .project-card', { timeout: 20_000 });
    const rows = page.locator('#overview-attention .attn-row');
    await expect(rows).toHaveCount(3);
    await expect(page.locator('#global-totals')).toContainText('3 projects');
    const first = rows.first();
    await expect(first).toHaveAttribute('href', /\/board$/);
    await first.click();
    await expect(page).toHaveURL(/#\/p\/[^/]+\/board$/);
    await expect(page.locator('#view-board')).toBeVisible();
    await expect(page.locator('#view-board .board-col[data-col="blocked"] .board-col-head')).toContainText('Blocked');
    await expect(page.locator('#view-board .board-col[data-col="blocked"] .board-col-head .count')).toHaveText('1');
  });

  test('each project fits inside the one projects group at 1440, 1024 and 390', async ({ page }) => {
    await page.goto('/#/overview', { waitUntil: 'domcontentloaded' });
    await page.waitForSelector('#project-grid .project-card', { timeout: 20_000 });
    await expect(page.locator('#project-grid .project-card')).toHaveCount(3);
    for (const width of [1440, 1024, 390]) {
      await page.setViewportSize({ width, height: 900 });
      await page.waitForTimeout(120);
      const fits = await page.evaluate(() => {
        const group = document.querySelector('.projects-group').getBoundingClientRect();
        return [...document.querySelectorAll('#project-grid .project-card')].map((card) => {
          const box = card.getBoundingClientRect();
          return box.left >= group.left - 0.5 && box.right <= group.right + 0.5;
        });
      });
      expect(fits, `${width}px: project rows inside the group`).toEqual([true, true, true]);
    }
  });

  test('the demo label is visible on the overview and on Runs at 1440 and 390', async ({ page }) => {
    const projectId = await demoProjectId(page, DEMO.ai);
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 900 });
      await page.goto('/#/overview', { waitUntil: 'domcontentloaded' });
      await page.waitForSelector('#project-grid .project-card', { timeout: 20_000 });
      await expect(page.locator('#demo-badge')).toBeVisible();
      await page.goto(`/#/p/${projectId}/runs`, { waitUntil: 'domcontentloaded' });
      await page.waitForSelector('#view-runs:not(.hidden)', { timeout: 20_000 });
      await expect(page.locator('#demo-badge')).toBeVisible();
      await expect(page.locator('#view-runs .runs-head h1')).toHaveText('Runs');
    }
  });

  test('every visible select arrow lies inside its select box', async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    const projectId = await demoProjectId(page, DEMO.ai);
    await page.goto(`/#/p/${projectId}/office`, { waitUntil: 'domcontentloaded' });
    await page.waitForSelector('#view-office:not(.hidden)', { timeout: 20_000 });
    const arrows = await page.evaluate(() => [...document.querySelectorAll('.select-chevron')]
      .filter((icon) => icon.getClientRects().length > 0)
      .map((icon) => {
        const select = icon.parentElement.querySelector('select');
        const arrow = icon.getBoundingClientRect();
        const box = select.getBoundingClientRect();
        return {
          id: select.id,
          inside: arrow.left >= box.left && arrow.right <= box.right && arrow.top >= box.top && arrow.bottom <= box.bottom,
        };
      }));
    expect(arrows.length).toBeGreaterThan(0);
    expect(arrows.filter((arrow) => !arrow.inside), 'arrows outside their select').toEqual([]);
  });

  test('no run detail text is cut at 1440 and 390', async ({ page }) => {
    const projectId = await demoProjectId(page, DEMO.ai);
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 900 });
      await page.goto(`/#/p/${projectId}/runs`, { waitUntil: 'domcontentloaded' });
      await page.waitForSelector('.detail-kpi', { timeout: 20_000 });
      const cut = await page.evaluate(() => [...document.querySelectorAll('.detail-kpi, .detail-kpi .k, .detail-kpi .s')]
        .filter((el) => el.getClientRects().length > 0 && el.scrollWidth > el.clientWidth + 1)
        .map((el) => el.textContent.trim()));
      expect(cut, `${width}px: cut detail text`).toEqual([]);
    }
  });

  test('at 390 the top bar buttons keep 8px from the right edge', async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto('/#/overview', { waitUntil: 'domcontentloaded' });
    await page.waitForSelector('#project-grid .project-card', { timeout: 20_000 });
    const right = await page.evaluate(() => Math.max(...['#approvals-toggle', '#refresh', '#settings-toggle']
      .map((selector) => document.querySelector(selector).getBoundingClientRect().right)));
    expect(right).toBeLessThanOrEqual(390 - 8);
  });
});

test.describe('Redesign checks: board, office, models, language and phone top row', () => {
  test('board comes before the milestones and its five columns fit at 1440', async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await openRoute(page, 'board');
    const facts = await page.evaluate(() => {
      const board = document.querySelector('#board');
      const milestones = document.querySelector('#board-milestones');
      const columns = [...document.querySelectorAll('#board .board-col')].map((el) => el.getBoundingClientRect());
      return {
        boardFirst: Boolean(board.compareDocumentPosition(milestones) & Node.DOCUMENT_POSITION_FOLLOWING),
        columnCount: columns.length,
        allInside: columns.every((box) => box.width > 0 && box.left >= 0 && box.right <= window.innerWidth),
        overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      };
    });
    expect(facts.boardFirst).toBe(true);
    expect(facts.columnCount).toBe(5);
    expect(facts.allInside).toBe(true);
    expect(facts.overflow).toBeLessThanOrEqual(0);
  });

  test('office room chips sit above the canvas and cover no room', async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await openRoute(page, 'office');
    const facts = await page.evaluate(() => {
      const canvas = document.querySelector('.office-canvas').getBoundingClientRect();
      const chips = [...document.querySelectorAll('.room-chip')].map((el) => el.getBoundingClientRect());
      return { canvasTop: canvas.top, chipBottoms: chips.map((box) => box.bottom), count: chips.length };
    });
    expect(facts.count).toBeGreaterThan(0);
    for (const bottom of facts.chipBottoms) expect(bottom).toBeLessThanOrEqual(facts.canvasTop + 0.5);
  });

  test('models: space above the first platform and equal Lead and Worker tops at 1440', async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await openRoute(page, 'models');
    const facts = await page.evaluate(() => {
      const top = (id) => document.getElementById(id)?.getBoundingClientRect().top ?? null;
      const notice = document.getElementById('models-notice');
      const noticeVisible = notice && !notice.classList.contains('hidden');
      const first = document.querySelector('.model-card')?.getBoundingClientRect().top ?? null;
      return {
        gap: noticeVisible ? first - notice.getBoundingClientRect().bottom : null,
        lead: top('model-codex-orchestrator'),
        worker: top('model-codex-subagent'),
      };
    });
    if (facts.gap !== null) expect(facts.gap).toBeGreaterThanOrEqual(12);
    expect(facts.lead).not.toBeNull();
    expect(Math.abs(facts.lead - facts.worker)).toBeLessThanOrEqual(1);
  });

  test('Turkish overview has no English "of" or "ago" in its visible text', async ({ page }) => {
    await page.addInitScript(() => {
      try {
        localStorage.setItem('ao-language', 'tr');
      } catch (error) {
        /* storage unavailable: the page stays in English */
      }
    });
    await page.setViewportSize({ width: 1440, height: 900 });
    await openRoute(page, 'overview');
    const text = await page.locator('#view-overview').innerText();
    expect(text).not.toMatch(/\bof\b|\bago\b/);
  });

  test('at 390 the project picker is at least 120px wide inside a project', async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await openRoute(page, 'office');
    const box = await page.locator('#project-select').boundingBox();
    expect(box.width).toBeGreaterThanOrEqual(120);
  });
});

/*
 * Office map geometry, the compact sections row and the sections scroll.
 */
test.describe('Office map geometry and compact sections row', () => {
  for (const width of [1440, 1024, 390]) {
    test(`office map sits under its bar at ${width}px and the camera matches the canvas`, async ({ page }) => {
      test.setTimeout(90_000);
      await setTheme(page, 'light');
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      await openOffice(page);
      await waitForSettled(page);
      const check = async (label) => {
        await page.waitForTimeout(300);
        const facts = await page.evaluate(() => {
          const stage = document.querySelector('.office-stage').getBoundingClientRect();
          const bar = document.querySelector('.office-map-toolbar').getBoundingClientRect();
          const canvas = document.querySelector('.office-canvas').getBoundingClientRect();
          const camera = window.AOOffice.officeDebugState().scene.getCamera();
          return {
            stageBottom: stage.bottom,
            barBottom: bar.bottom,
            canvasTop: canvas.top,
            canvasBottom: canvas.bottom,
            canvasHeight: canvas.height,
            viewHeight: camera.viewHeight,
          };
        });
        expect(facts.canvasBottom, `${label}: canvas bottom inside the stage`).toBeLessThanOrEqual(facts.stageBottom + 1);
        expect(facts.canvasTop, `${label}: canvas starts under the bar`).toBeGreaterThanOrEqual(facts.barBottom - 1);
        expect(Math.abs(facts.viewHeight - facts.canvasHeight), `${label}: camera viewHeight vs canvas height`).toBeLessThanOrEqual(2);
      };
      await check(`${width} normal`);
      await page.locator('[data-office-zoom="reset"]').click();
      await check(`${width} fit`);
      await page.locator('.office-canvas').scrollIntoViewIfNeeded();
      const onScreen = await page.evaluate(() => {
        const debug = window.AOOffice.officeDebugState();
        const scene = debug.scene;
        const rect = document.querySelector('.office-canvas').getBoundingClientRect();
        const cam = scene.getCamera();
        for (const pos of scene.getAgentPositions()) {
          const entry = debug.entries.find((item) => item.key === pos.key && item.kind === 'agent');
          if (!entry || pos.walking) continue;
          const x = rect.x + pos.x * cam.scale + cam.x;
          const y = rect.y + pos.y * cam.scale + cam.y - 9 * cam.scale;
          if (x > rect.left + 20 && x < rect.right - 20 && y > rect.top + 20 && y < rect.bottom - 20) return entry.agent.name;
        }
        return null;
      });
      expect(onScreen, 'an agent is drawn inside the map').toBeTruthy();
      await clickAgent(page, onScreen);
      await check(`${width} inspector open`);
    });
  }

  test('at 390 the sections row keeps its height on Workspaces', async ({ page }) => {
    await setTheme(page, 'light');
    await page.setViewportSize({ width: 390, height: 844 });
    await openRoute(page, 'workspaces');
    const box = await page.locator('.sidebar-nav').boundingBox();
    expect(box.height).toBeLessThanOrEqual(52);
  });

  test('at 390 opening Method scrolls the sections row so the Method section is fully visible', async ({ page }) => {
    await setTheme(page, 'light');
    await page.setViewportSize({ width: 390, height: 844 });
    await openRoute(page, 'workspaces');
    // DOM click: no Playwright scroll, so only the app's own scrolling can bring the section into view.
    await page.evaluate(() => document.getElementById('tab-method').click());
    await expect(page.locator('#tab-method')).toHaveAttribute('aria-selected', 'true');
    await expect.poll(() => page.evaluate(() => {
      const row = document.querySelector('.sidebar-nav').getBoundingClientRect();
      const tab = document.getElementById('tab-method').getBoundingClientRect();
      return tab.left >= row.left - 0.5 && tab.right <= row.right + 0.5;
    }), { timeout: 5_000 }).toBe(true);
  });
});
