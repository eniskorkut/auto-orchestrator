import { expect, test } from '@playwright/test';
import { trackPageErrors } from './helpers.mjs';

const CSRF = 'csrf-test-token-for-approvals';
const BIDI_LRO = '\u202e';

const now = () => Date.now() / 1000;

function approval(id, overrides = {}) {
  return {
    id,
    task_id: 'task-9',
    vault_task_id: null,
    agent: 'codex.reviewer',
    platform: 'codex',
    role: 'reviewer',
    kind: 'bash',
    title: 'Run the test suite',
    command: 'python -m unittest tests.test_dashboard',
    command_truncated: false,
    paths: ['tests/test_dashboard.py'],
    reason: 'command',
    outside_project: false,
    diff: [],
    created_at: now() - 12,
    expires_at: now() + 120,
    ...overrides,
  };
}

/** Two requests: a command with markup and a bidi override, and an outside-project edit with a diff. */
function twoRequests() {
  return [
    approval('ap-command', {
      title: `Run${BIDI_LRO}tset`,
      command: `echo "<script>window.__pwned = 1</script>" <img src="x" onerror="window.__pwned = 2">${BIDI_LRO}gnp.exe`,
      command_truncated: true,
    }),
    approval('ap-outside', {
      title: 'Edit a file outside the project',
      command: null,
      reason: 'outside_project',
      outside_project: true,
      kind: 'edit',
      paths: ['../shared/config.toml'],
      diff: [{
        path: '../shared/config.toml',
        old_text: 'retries = 1\ntimeout = 30\nname = "one"\n',
        new_text: 'retries = 3\ntimeout = 30\nname = "two"\n',
        truncated: true,
      }],
    }),
  ];
}

/** Route stubs for /api/approvals. The GET returns the live list; POST answers via postReply. */
async function stubApprovals(page, options = {}) {
  const state = {
    gateway: 'running',
    root: '/work/project',
    approvals: twoRequests(),
    posts: [],
    postReply: null,
    ...options,
  };
  await page.route(/\/api\/approvals(\/[^/?#]*)?$/, async (route) => {
    const request = route.request();
    if (request.method() === 'GET') {
      return route.fulfill({
        json: {
          gateway: state.gateway,
          root: state.root,
          csrf: CSRF,
          timeout_seconds: 120,
          approvals: state.approvals,
        },
      });
    }
    const id = decodeURIComponent(new URL(request.url()).pathname.split('/').pop());
    const body = request.postDataJSON();
    state.posts.push({ id, body, headers: request.headers() });
    const reply = state.postReply
      ? state.postReply({ id, body, state })
      : { status: 200, json: { id, decision: body.decision, status: 'resolved' } };
    if (reply.status === 200) {
      state.approvals = state.approvals.filter((item) => item.id !== id);
    }
    return route.fulfill({ status: reply.status, json: reply.json });
  });
  return state;
}

async function openPanel(page) {
  await page.click('#approvals-toggle');
  await page.waitForSelector('#approvals-panel:not([hidden])');
}

let errors = [];
// A test that exercises a rejected decision expects exactly that HTTP status to be logged.
let expectedStatus = null;

test.beforeEach(async ({ page }) => {
  errors = trackPageErrors(page);
  expectedStatus = null;
});

test.afterEach(async () => {
  const unexpected = expectedStatus === null
    ? errors
    : errors.filter((message) => !(
      message.includes(`/api/approvals/`) && message.includes(String(expectedStatus))
      || message.includes('Failed to load resource') && message.includes(String(expectedStatus))
    ));
  expect(unexpected, 'browser console, page and HTTP errors').toEqual([]);
});

test('pending requests appear in the header count, title and panel with safe text', async ({ page }) => {
  await stubApprovals(page);
  await page.goto('/#/overview', { waitUntil: 'domcontentloaded' });
  await expect(page.locator('#approvals-count')).toHaveText('2');
  await expect(page).toHaveTitle(/^\(2\) /);
  await openPanel(page);
  const cards = page.locator('.approval-card');
  await expect(cards).toHaveCount(2);
  const command = cards.nth(0).locator('pre.approval-command');
  await expect(command).toContainText('<script>window.__pwned = 1</script>');
  await expect(command).toContainText('<img src="x" onerror="window.__pwned = 2">');
  await expect(cards.nth(0).locator('script, img')).toHaveCount(0);
  const pwned = await page.evaluate(() => window.__pwned);
  expect(pwned).toBeUndefined();
  const title = await cards.nth(0).locator('.approval-title').textContent();
  expect(title).toBe('Run\\u202Etset');
  const commandText = await command.textContent();
  expect(commandText).toContain('\\u202Egnp.exe');
  expect(commandText).not.toContain(BIDI_LRO);
  await expect(cards.nth(0).locator('.approval-warning')).toContainText('truncated');
  await expect(cards.nth(0).locator('.approval-reason')).toHaveText('Runs a command');
  await expect(cards.nth(1).locator('.approval-reason')).toHaveText('Writes outside the project');
  await expect(cards.nth(1).locator('.approval-chip.warn')).toHaveText('Outside project root');
});

test('no card is focused on open and no shortcut approves a request', async ({ page }) => {
  await stubApprovals(page);
  await page.goto('/#/overview', { waitUntil: 'domcontentloaded' });
  await openPanel(page);
  const focusedAllow = await page.evaluate(() => document.activeElement?.classList.contains('approval-allow'));
  expect(focusedAllow).toBeFalsy();
  await page.keyboard.press('a');
  await page.keyboard.press('Enter');
  await page.waitForTimeout(200);
  const state = await page.evaluate(() => document.querySelectorAll('.approval-card').length);
  expect(state).toBe(2);
});

test('allow posts the exact body with the CSRF header and the card disappears', async ({ page }) => {
  const state = await stubApprovals(page);
  await page.goto('/#/overview', { waitUntil: 'domcontentloaded' });
  await openPanel(page);
  await page.locator('.approval-card').nth(0).locator('.approval-allow').click();
  await expect(page.locator('.approval-card')).toHaveCount(1);
  expect(state.posts).toHaveLength(1);
  expect(state.posts[0].id).toBe('ap-command');
  expect(state.posts[0].body).toEqual({ decision: 'allow' });
  expect(state.posts[0].headers['x-ao-csrf']).toBe(CSRF);
  await expect(page.locator('#approvals-count')).toHaveText('1');
  await expect(page.locator('#approvals-live')).toHaveText('Allowed once.');
});

test('deny posts deny and empties the list', async ({ page }) => {
  const state = await stubApprovals(page, { approvals: [approval('ap-only')] });
  await page.goto('/#/overview', { waitUntil: 'domcontentloaded' });
  await openPanel(page);
  await page.locator('.approval-deny').click();
  await expect(page.locator('.approval-card')).toHaveCount(0);
  await expect(page.locator('#approvals-empty')).toContainText('No pending requests');
  expect(state.posts[0].body).toEqual({ decision: 'deny' });
  await expect(page.locator('#approvals-count')).toBeHidden();
});

test('409 says the request is already resolved and keeps the buttons off', async ({ page }) => {
  expectedStatus = 409;
  const state = await stubApprovals(page, {
    postReply: () => ({ status: 409, json: { error: 'already decided' } }),
  });
  await page.goto('/#/overview', { waitUntil: 'domcontentloaded' });
  await openPanel(page);
  const card = page.locator('.approval-card').nth(0);
  await card.locator('.approval-allow').click();
  await expect(card.locator('.approval-result')).toHaveText('This request is already resolved or expired.');
  await expect(card.locator('.approval-allow')).toBeDisabled();
  await expect(card.locator('.approval-deny')).toBeDisabled();
  expect(state.posts).toHaveLength(1);
});

test('403 refreshes the token, does not resend the decision and shows a clear message', async ({ page }) => {
  expectedStatus = 403;
  const state = await stubApprovals(page, {
    postReply: () => ({ status: 403, json: { error: 'Missing or invalid CSRF token' } }),
  });
  await page.goto('/#/overview', { waitUntil: 'domcontentloaded' });
  await openPanel(page);
  const card = page.locator('.approval-card').nth(0);
  await card.locator('.approval-allow').click();
  await expect(card.locator('.approval-result')).toContainText('The security check failed');
  await expect(card.locator('.approval-allow')).toBeEnabled();
  await page.waitForTimeout(2600);
  expect(state.posts, 'the decision is not resent automatically').toHaveLength(1);
});

test('503 from the gateway is reported without a retry loop', async ({ page }) => {
  expectedStatus = 503;
  const state = await stubApprovals(page, {
    postReply: () => ({ status: 503, json: { error: 'agent gateway is unreachable' } }),
  });
  await page.goto('/#/overview', { waitUntil: 'domcontentloaded' });
  await openPanel(page);
  await page.locator('.approval-card').nth(0).locator('.approval-deny').click();
  await expect(page.locator('.approval-card').nth(0).locator('.approval-result'))
    .toContainText('did not accept the decision');
  expect(state.posts).toHaveLength(1);
});

test('a stopped gateway shows a quiet empty state with no alert', async ({ page }) => {
  await stubApprovals(page, { gateway: 'stopped', approvals: [] });
  await page.goto('/#/overview', { waitUntil: 'domcontentloaded' });
  await expect(page.locator('#approvals-count')).toBeHidden();
  await openPanel(page);
  await expect(page.locator('#approvals-empty')).toContainText('Nothing can be approved');
  await expect(page.locator('#approvals-empty')).toContainText('No agent gateway is running');
  await expect(page.locator('#approvals-panel [role="alert"]')).toHaveCount(0);
  await expect(page.locator('#approvals-panel .approval-card')).toHaveCount(0);
});

test('an open diff and the focus survive the two-second poll', async ({ page }) => {
  await stubApprovals(page);
  await page.goto('/#/overview', { waitUntil: 'domcontentloaded' });
  await openPanel(page);
  const outside = page.locator('.approval-card').nth(1);
  const diff = outside.locator('details.approval-diff');
  await diff.locator('summary').click();
  await expect(diff).toHaveJSProperty('open', true);
  await expect(diff.locator('.diff-line.del').first()).toContainText('retries = 1');
  await expect(diff.locator('.diff-line.add').first()).toContainText('retries = 3');
  await outside.locator('.approval-deny').focus();
  await page.waitForTimeout(2600);
  await expect(diff).toHaveJSProperty('open', true);
  await expect(outside.locator('.approval-deny')).toBeFocused();
});

test('Escape closes the panel and returns focus to the header control', async ({ page }) => {
  await stubApprovals(page);
  await page.goto('/#/overview', { waitUntil: 'domcontentloaded' });
  await page.click('#approvals-toggle');
  await expect(page.locator('#approvals-panel')).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(page.locator('#approvals-panel')).toBeHidden();
  await expect(page.locator('#approvals-toggle')).toBeFocused();
});

test('the panel is available inside a project view too', async ({ page }) => {
  await stubApprovals(page);
  await page.goto('/#/overview', { waitUntil: 'domcontentloaded' });
  await page.waitForSelector('#project-grid .project-card', { timeout: 20_000 });
  await page.locator('#project-grid .project-card').first().click();
  await page.waitForSelector('#project-tabs:not(.hidden)');
  await expect(page.locator('#approvals-count')).toHaveText('2');
  await openPanel(page);
  await expect(page.locator('.approval-card')).toHaveCount(2);
});

test.describe('390 px phone', () => {
  test.use({ viewport: { width: 390, height: 844 } });

  test('the panel fits without horizontal overflow', async ({ page }) => {
    await stubApprovals(page);
    await page.goto('/#/overview', { waitUntil: 'domcontentloaded' });
    await openPanel(page);
    await page.locator('.approval-card').nth(1).locator('summary').click();
    await page.waitForTimeout(150);
    const overflow = await page.evaluate(() => {
      const panel = document.querySelector('#approvals-panel');
      const rect = panel.getBoundingClientRect();
      return {
        documentWidth: document.documentElement.scrollWidth,
        viewport: window.innerWidth,
        panelLeft: rect.left,
        panelRight: rect.right,
        panelScroll: panel.scrollWidth,
        panelClient: panel.clientWidth,
        cardOverflow: [...document.querySelectorAll('.approval-card, .approval-command, .approval-diff-body')]
          .filter((node) => node.scrollWidth > node.clientWidth + 1).length,
      };
    });
    expect(overflow.documentWidth).toBeLessThanOrEqual(overflow.viewport);
    expect(overflow.panelLeft).toBeGreaterThanOrEqual(0);
    expect(overflow.panelRight).toBeLessThanOrEqual(overflow.viewport);
    expect(overflow.panelScroll).toBeLessThanOrEqual(overflow.panelClient + 1);
    expect(overflow.cardOverflow).toBe(0);
    const buttons = await page.locator('.approval-card').nth(0).locator('.approval-actions .btn').evaluateAll(
      (nodes) => nodes.map((node) => Math.round(node.getBoundingClientRect().width)),
    );
    expect(buttons).toHaveLength(2);
  });
});
