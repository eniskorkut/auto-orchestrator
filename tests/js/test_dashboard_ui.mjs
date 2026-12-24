import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, statSync } from 'node:fs';
import { join } from 'node:path';
import vm from 'node:vm';

const root = process.cwd();
const assets = join(root, 'tools', 'dashboard_assets');

function loadScript(name) {
  const sandbox = { console };
  vm.createContext(sandbox);
  vm.runInContext(readFileSync(join(assets, name), 'utf8'), sandbox, { filename: name });
  return sandbox;
}

const i18nSandbox = loadScript('i18n.js');
const I18n = i18nSandbox.AOI18n;
const officeSandbox = loadScript('office.js');
const Office = officeSandbox.AOOffice;

const html = readFileSync(join(assets, 'index.html'), 'utf8');

test('i18n dictionaries are complete, parallel and non-empty', () => {
  assert.ok(I18n, 'i18n.js must expose AOI18n');
  const en = I18n.dictionary.en;
  const tr = I18n.dictionary.tr;
  const enKeys = Object.keys(en).sort();
  const trKeys = Object.keys(tr).sort();
  assert.deepEqual(trKeys, enKeys, 'TR and EN must expose exactly the same keys');
  assert.ok(enKeys.length >= 250, `expected a full UI dictionary, got ${enKeys.length} keys`);
  for (const key of enKeys) {
    assert.equal(typeof en[key], 'string', `EN ${key} must be a string`);
    assert.equal(typeof tr[key], 'string', `TR ${key} must be a string`);
    assert.ok(en[key].trim().length > 0, `EN ${key} must not be empty`);
    assert.ok(tr[key].trim().length > 0, `TR ${key} must not be empty`);
  }
  assert.equal(I18n.t('nav.office'), 'Office');
  I18n.setLanguage('tr', { persist: false, announce: false });
  assert.equal(I18n.t('nav.office'), 'Ofis');
  assert.equal(I18n.t('status.working'), 'Çalışıyor');
  assert.equal(I18n.t('office.summary', { agents: 3, working: 1, unknown: 1, unlinked: 1 }), '3 kayıtlı masa · 1 etkin kanıtlı · 1 bilinmiyor · 1 bağlantısız hayalet');
  I18n.setLanguage('en', { persist: false, announce: false });
  assert.equal(I18n.t('office.summary', { agents: 3, working: 1, unknown: 1, unlinked: 1 }), '3 registered desks · 1 with active evidence · 1 unknown · 1 unlinked ghosts');
  assert.equal(I18n.t('missing.key'), 'missing.key', 'missing keys fall back to the key, never to fake copy');
});

test('every data-i18n key in index.html exists in both dictionaries', () => {
  const keys = new Set();
  for (const match of html.matchAll(/data-i18n(?:-[a-z-]+)?="([^"]+)"/g)) keys.add(match[1]);
  assert.ok(keys.size >= 80, `expected broad static i18n coverage, got ${keys.size} keys`);
  for (const key of keys) {
    assert.ok(key in I18n.dictionary.en, `missing EN translation for ${key}`);
    assert.ok(key in I18n.dictionary.tr, `missing TR translation for ${key}`);
  }
});

test('teamwork 2.0 mode, execution and contract labels are translated', () => {
  const modes = ['solo', 'fast', 'balanced', 'rigorous', 'auto'];
  for (const mode of modes) {
    assert.ok(I18n.dictionary.en[`milestone.mode.${mode}`]);
    assert.ok(I18n.dictionary.tr[`milestone.mode.${mode}`]);
  }
  for (const kind of ['managed', 'native', 'native-planned', 'plan-only', 'unknown']) {
    assert.ok(I18n.dictionary.en[`milestone.execution.${kind}`]);
    assert.ok(I18n.dictionary.tr[`milestone.execution.${kind}`]);
  }
  for (const status of ['verified', 'partially_verified', 'not_verified', 'failed', 'not_run']) {
    assert.ok(I18n.dictionary.en[`memory.contractStatus.${status}`]);
    assert.ok(I18n.dictionary.tr[`memory.contractStatus.${status}`]);
  }
  assert.equal(I18n.t('milestone.mode.auto'), 'AUTO');
  assert.equal(I18n.t('milestone.costUnknown'), 'cost unknown');
  assert.equal(I18n.t('milestone.tokensUnknown'), 'tokens unknown');
  assert.equal(I18n.t('memory.contractNotVerified', { count: 2 }), '2 criteria not verified');
  I18n.setLanguage('tr', { persist: false, announce: false });
  assert.equal(I18n.t('milestone.mode.auto'), 'OTOMATİK');
  assert.equal(I18n.t('memory.contractNotVerified', { count: 2 }), '2 ölçüt doğrulanmadı');
  I18n.setLanguage('en', { persist: false, announce: false });
});

test('IDE ownership labels are translated and distinguish unknown from released', () => {
  const keys = [
    'ide.eyebrow', 'ide.title', 'ide.activeIde', 'ide.previousIde', 'ide.lastIde',
    'ide.fence', 'ide.fenceUnknown', 'ide.owner', 'ide.ownerUnknown',
    'ide.handoff', 'ide.handoffNone', 'ide.handoffRoute', 'ide.handoffAge',
    'ide.handoffDigest', 'ide.driftYes', 'ide.driftNo', 'ide.driftUnknown',
    'ide.current', 'ide.currentRun', 'ide.currentMilestone', 'ide.currentTask',
    'ide.currentNone', 'ide.nextAction', 'ide.requirements', 'ide.question',
    'ide.questionWhy', 'ide.questionRationale', 'ide.questionAlternatives',
    'ide.recovery', 'ide.ownerProcess', 'ide.blocked', 'ide.orphaned',
    'ide.stale', 'ide.staleUnknown', 'ide.nativeUnknown', 'ide.demo',
    'ide.snapshots', 'ide.state.demo', 'ide.state.unknown',
    'ide.dispatches', 'ide.dispatchesCount',
    'ide.requirementsStatus.verified', 'ide.requirementsStatus.partial',
    'ide.requirementsStatus.review_needed', 'ide.requirementsStatus.failed',
    'ide.requirementsStatus.not_run', 'ide.requirementsStatus.unknown',
  ];
  for (const key of keys) {
    assert.ok(I18n.dictionary.en[key], `missing EN translation for ${key}`);
    assert.ok(I18n.dictionary.tr[key], `missing TR translation for ${key}`);
  }
  for (const code of ['resolve_recovery', 'review_handoff_drift', 'answer_grill_me',
    'request_review', 'verify_requirements', 'continue_milestone', 'start_milestone',
    'confirm_ownership', 'none', 'demo']) {
    assert.ok(I18n.dictionary.en[`ide.nextAction.${code}`], `missing EN ${code}`);
    assert.ok(I18n.dictionary.tr[`ide.nextAction.${code}`], `missing TR ${code}`);
  }
  assert.equal(I18n.t('ide.activeIde', { platform: 'cursor' }), 'active IDE: cursor');
  assert.equal(I18n.t('ide.previousIde', { platform: 'codex' }), 'previous IDE: codex');
  assert.equal(I18n.t('ide.state.unknown'), 'unknown');
  assert.match(I18n.t('ide.dispatchesCount',
    { active: 1, verified: 2, unknown: 0 }), /1.*2.*0/);
  assert.equal(I18n.t('ide.nativeUnknown'),
    'Native connection unknown — no client evidence was reported');
  I18n.setLanguage('tr', { persist: false, announce: false });
  assert.equal(I18n.t('ide.activeIde', { platform: 'cursor' }), 'etkin IDE: cursor');
  assert.equal(I18n.t('ide.requirementsStatus.review_needed'), 'review gerekli');
  for (const key of keys) {
    const rendered = I18n.t(key, {
      platform: 'cursor', host: 'abc', session: 'def', fence: 2, generation: 3,
      source: 'codex', target: 'cursor', age: '2m', digest: 'abc', state: 'unknown',
      count: 2, reasons: 'head_mismatch', why: 'W', rationale: 'R',
      run: 'r1', status: 'verifying', milestone: 'M2', task: 'api',
      active: 1, verified: 2, unknown: 0,
    });
    assert.doesNotMatch(rendered, /\{\w+\}/, `TR ${key} must not leak a placeholder`);
  }
  I18n.setLanguage('en', { persist: false, announce: false });
});

test('IDE ownership UI uses text nodes, not HTML, and keeps native unknown', () => {
  const app = readFileSync(join(assets, 'app.js'), 'utf8');
  for (const className of ['ide-ownership', 'ide-state-chip', 'ide-handoff-drift',
    'ide-requirements', 'ide-question', 'ide-native', 'ide-dispatches']) {
    assert.match(app, new RegExp(className), `missing ${className}`);
  }
  assert.match(app, /ide\.nativeUnknown/);
  assert.match(app, /payload\?\.ide/);
  assert.match(app, /ide\.requirementsStatus\./);
  assert.doesNotMatch(app, /native\.connected\s*===?\s*true/);
  assert.doesNotMatch(app, /Native connection (?:is )?(?:live|connected)/i);
});

test('status vocabulary covers every required evidence status and alias', () => {
  const required = [
    'idle',
    'dispatching',
    'working',
    'running-tests',
    'reviewing',
    'awaiting-approval',
    'blocked',
    'failed',
    'completed',
    'unknown',
  ];
  for (const status of required) {
    assert.ok(I18n.requiredStatuses.includes(status), `status ${status} must be mapped`);
    const meta = I18n.statusMeta(status, 'en');
    assert.equal(meta.key, status);
    assert.ok(meta.label.length > 0);
    assert.ok(meta.symbol.length > 0, `${status} needs a non-colour symbol cue`);
    assert.ok(meta.labelKey.startsWith('status.'));
  }
  assert.equal(I18n.statusLabel('Working', 'en'), 'Working');
  assert.equal(I18n.statusLabel('running_tests', 'en'), 'Running Tests');
  assert.equal(I18n.statusLabel('awaiting_approval', 'tr'), 'Onay Bekliyor');
  assert.equal(I18n.statusLabel('disconnected', 'en'), 'Unknown / Disconnected');
  assert.equal(I18n.statusLabel('done', 'tr'), 'Tamamlandı');
  assert.equal(I18n.statusLabel('unlinked', 'en'), 'Unknown / Disconnected');
  assert.equal(I18n.normalizeStatus('not-a-real-status'), 'unknown');
  assert.equal(I18n.statusLabel('uh-oh', 'en'), 'Unknown / Disconnected');
  // The label alone is not the only cue: tones differ for outcomes.
  assert.notEqual(I18n.statusMeta('failed', 'en').tone, I18n.statusMeta('completed', 'en').tone);
  assert.equal(I18n.statusMeta('working', 'en').tone, 'accent');
});

test('sequence dedupe accepts new updates, rejects stale ones and always accepts snapshots', () => {
  assert.ok(Office, 'office.js must expose AOOffice');
  assert.equal(Office.shouldApplyEvent({ type: 'update', sequenceId: 4, lastSequenceId: 5 }), false);
  assert.equal(Office.shouldApplyEvent({ type: 'update', sequenceId: 5, lastSequenceId: 5 }), false);
  assert.equal(Office.shouldApplyEvent({ type: 'update', sequenceId: 6, lastSequenceId: 5 }), true);
  assert.equal(Office.shouldApplyEvent({ type: 'snapshot', sequenceId: 3, lastSequenceId: 5 }), true);
  assert.equal(Office.shouldApplyEvent({ type: 'update', sequenceId: null, lastSequenceId: 5 }), true);
  assert.equal(Office.shouldApplyEvent({ type: 'update' }), true);
  assert.equal(Office.nextSequence(5, 7, 'update'), 7);
  assert.equal(Office.nextSequence(5, 3, 'snapshot'), 3);
  assert.equal(Office.shouldApplyEvent({ type: 'update', sequenceId: 4, lastSequenceId: Office.nextSequence(5, 3, 'snapshot') }), true);
  assert.equal(Office.nextSequence(null, 2, 'update'), 2);
});

test('desk ordering is stable, project-local and exposes bounded earlier/later moves', () => {
  const keys = ['a:1', 'a:2', 's:run:3', 'a:1'];
  assert.deepEqual([...Office.sortKeys(keys, [])], ['a:1', 'a:2', 's:run:3']);
  assert.deepEqual([...Office.sortKeys(keys, ['s:run:3', 'a:2'])], ['s:run:3', 'a:2', 'a:1']);
  assert.deepEqual([...Office.moveDesk([], ['a:1', 'a:2', 'a:3'], 'a:2', 1)], ['a:1', 'a:3', 'a:2']);
  assert.deepEqual([...Office.moveDesk([], ['a:1', 'a:2', 'a:3'], 'a:1', -1)], ['a:1', 'a:2', 'a:3']);
  // The arrange UI uses adjacent earlier/later moves, which stay correct at 1, 2 or 3 columns.
  assert.deepEqual([...Office.moveDesk([], ['a:1', 'a:2', 'a:3', 'a:4'], 'a:4', -1)], ['a:1', 'a:2', 'a:4', 'a:3']);
  assert.deepEqual([...Office.moveDesk([], ['a:1', 'a:2'], 'a:2', 1)], ['a:1', 'a:2']);
  const officeSource = readFileSync(join(assets, 'office.js'), 'utf8');
  assert.doesNotMatch(officeSource, /delta:\s*(?:-?3)\b/, 'the arrange UI must not hard-code a three-column jump');
  const payload = {
    agents: [
      { agent_definition_id: 'a_1', name: 'One' },
      { agent_definition_id: 'a_2', name: 'Two' },
    ],
    unlinked_sessions: [{ run_id: 'r1', agent_id: 'x', platform: 'opencode' }],
  };
  const entries = [...Office.officeEntries(payload, ['s:r1:x'])];
  assert.deepEqual(entries.map((entry) => entry.key), ['s:r1:x', 'a:a_1', 'a:a_2']);
  assert.equal(entries[0].kind, 'session');
});

test('office summary reconciles agent and ghost status buckets instead of trusting summary.working', () => {
  const payload = {
    summary: { agents: 4, working: 0, unknown: 0, completed: 0, unlinked: 0 },
    agents: [
      { agent_definition_id: 'a_1', name: 'Completed', status: 'completed' },
      { agent_definition_id: 'a_2', name: 'Working', status: 'working' },
      { agent_definition_id: 'a_3', name: 'Dispatching', status: 'dispatching' },
      { agent_definition_id: 'a_4', name: 'Unknown', status: 'unknown' },
    ],
    unlinked_sessions: [
      { run_id: 'r1', agent_id: 'x', platform: 'opencode', status: 'completed' },
      { run_id: 'r2', agent_id: 'y', platform: 'codex', status: 'working' },
      { run_id: 'r3', agent_id: 'z', platform: 'cursor', status: 'failed' },
    ],
  };
  const entries = [...Office.officeEntries(payload, [])];
  const summary = Office.summaryCounts(payload, entries);
  assert.equal(summary.desks, 7);
  assert.equal(summary.agents, 4);
  assert.equal(summary.unlinked, 3);
  assert.equal(summary.completed, 2, 'completed ghosts count too');
  assert.equal(summary.working, 2);
  assert.equal(summary.dispatching, 1, 'a dispatching desk is its own bucket, never folded into a zero active count');
  assert.equal(summary.unknown, 1);
  assert.equal(summary.failed, 1);
});

test('index.html loads external modules in order and exposes required containers', () => {
  const i18nIndex = html.indexOf('/assets/i18n.js');
  const officeIndex = html.indexOf('/assets/office.js');
  const appIndex = html.indexOf('/assets/app.js');
  assert.ok(i18nIndex > 0, 'index.html must reference /assets/i18n.js');
  assert.ok(officeIndex > i18nIndex, 'office.js must load after i18n.js');
  assert.ok(appIndex > officeIndex, 'app.js must load after office.js');
  for (const id of [
    'project-select', 'project-tabs', 'tab-office', 'tab-runs', 'tab-board', 'tab-workspaces', 'tab-method',
    'view-overview', 'view-office', 'view-runs', 'view-board', 'view-workspaces', 'view-method',
    'global-totals', 'project-grid', 'overview-state', 'overview-notice',
    'office-root', 'office-summary', 'office-status', 'office-theme', 'office-arrange', 'office-motion',
    'agent-inspector', 'inspector-shell', 'inspector-content', 'inspector-pinned',
    'settings', 'settings-toggle', 'set-language', 'set-appearance', 'set-office-theme', 'set-reduced-motion',
    'run-list', 'run-detail', 'run-search', 'filters', 'board', 'board-kpis', 'workspaces',
    'toast', 'tooltip', 'live-badge', 'live-text', 'demo-badge',
  ]) {
    assert.match(html, new RegExp(`id="${id}"`), `missing required container #${id}`);
  }
  assert.match(html, /Evidence Console/, 'the existing product title must be preserved');
  assert.match(html, /#i-office/, 'office tab icon symbol must exist');
});

test('focus and live-region semantics avoid duplicate chatter', () => {
  for (const id of ['updated', 'run-detail', 'office-summary']) {
    const tag = html.match(new RegExp(`<[^>]+id="${id}"[^>]*>`))?.[0] || '';
    assert.doesNotMatch(tag, /aria-live=/, `#${id} must not announce every refresh`);
  }
  assert.match(html, /id="screen-reader-status"[^>]*class="sr-only"[^>]*role="status"[^>]*aria-live="polite"/, 'a single polite status region must exist');
  assert.match(html, /id="all-projects-link"[^>]*aria-label="All projects"[^>]*data-i18n-aria-label="nav.back"/, 'the icon-only back link keeps an accessible name');
  assert.match(html, /id="settings"[^>]*role="dialog"[^>]*aria-modal="true"/, 'the settings surface is the single modal dialog container');
  assert.doesNotMatch(html, /aria-modal="false"/, 'no modal container may declare itself non-modal');
});

test('office summary and inspector copy have translated, placeholder-free keys', () => {
  const keys = [
    'office.summary.completed',
    'office.summary.working',
    'office.summary.dispatching',
    'office.summary.unknown',
    'office.summary.failed',
    'office.summary.unlinked',
    'office.summaryBucket',
    'office.inspectStatus',
    'office.openSessionStatus',
    'office.moveEarlier',
    'office.moveLater',
    'inspector.nativeStopNotAttested',
    'inspector.nativeStopNotObserved',
    'inspector.verificationNoRun',
  ];
  for (const key of keys) {
    assert.ok(key in I18n.dictionary.en, `missing EN translation for ${key}`);
    assert.ok(key in I18n.dictionary.tr, `missing TR translation for ${key}`);
  }
  assert.equal(I18n.t('office.summary.completed', { count: 2 }), '2 completed');
  assert.equal(I18n.t('office.summary.dispatching', { count: 1 }), '1 dispatching');
  I18n.setLanguage('tr', { persist: false, announce: false });
  assert.equal(I18n.t('office.summary.completed', { count: 2 }), '2 tamamlandı');
  assert.equal(I18n.t('office.inspectStatus', { name: 'Ada', status: 'Tamamlandı' }), 'Ada için ajan denetçisini aç — Tamamlandı');
  for (const key of keys) {
    const rendered = I18n.t(key, { count: 2, label: 'X', name: 'Ada', status: 'Tamamlandı', platform: 'opencode' });
    assert.doesNotMatch(rendered, /\{\w+\}/, `TR ${key} must not leak a raw placeholder`);
  }
  I18n.setLanguage('en', { persist: false, announce: false });
  for (const key of keys) {
    const rendered = I18n.t(key, { count: 2, label: 'X', name: 'Ada', status: 'Completed', platform: 'opencode' });
    assert.doesNotMatch(rendered, /\{\w+\}/, `EN ${key} must not leak a raw placeholder`);
  }
});

test('CSP-safe markup: no inline scripts, handlers or external subresources', () => {
  assert.doesNotMatch(html, /<script(?![^>]*\bsrc=)/i, 'inline <script> is forbidden by CSP');
  assert.doesNotMatch(html, /<style[\s>]/i, 'inline <style> is forbidden by CSP');
  assert.doesNotMatch(html, /\son[a-z]+\s*=/i, 'inline event handlers are forbidden');
  assert.doesNotMatch(html, /\sstyle\s*=/i, 'inline style attributes are unnecessary and CSP-hostile');
  for (const match of html.matchAll(/\b(?:src|href)="([^"]+)"/g)) {
    const value = match[1];
    assert.ok(
      value.startsWith('#') || value.startsWith('/assets/'),
      `unexpected external or remote subresource: ${value}`,
    );
  }
  for (const name of ['i18n.js', 'office.js', 'app.js', 'app.css']) {
    assert.ok(statSync(join(assets, name)).size > 0, `${name} must exist`);
  }
  const combined = ['app.js', 'office.js', 'i18n.js']
    .map((name) => readFileSync(join(assets, name), 'utf8'))
    .join('\n');
  assert.doesNotMatch(combined, /https?:\/\/(?!www\.w3\.org\/2000\/svg)/, 'no remote URLs or CDNs');
  assert.doesNotMatch(combined, /\.innerHTML\s*=/, 'dynamic content must use textContent');
  assert.match(combined, /EventSource/, 'live updates must use EventSource');
});

test('successful finish is not labelled verified without evidence', () => {
  const app = readFileSync(join(assets, 'app.js'), 'utf8');
  assert.match(app, /status === 'success'\) return t\('runStatus\.completed'\)/);
  assert.doesNotMatch(app, /status === 'success'\) return t\('runStatus\.verified'\)/);
});

test('project-scoped endpoints and legacy fallbacks are wired', () => {
  const app = readFileSync(join(assets, 'app.js'), 'utf8');
  assert.match(app, /\/api\/global/);
  assert.match(app, /\/api\/projects/);
  assert.match(app, /\/state/);
  assert.match(app, /\/runs\//);
  assert.match(app, /\/office/);
  assert.match(app, /\/agents\//);
  assert.match(app, /\/events/);
  assert.match(app, /\/api\/state/, 'the legacy ETag endpoint must remain as a fallback');
  assert.match(app, /\/api\/run\//, 'the legacy run endpoint must remain as a fallback');
  assert.match(app, /If-None-Match/, 'ETag polling fallback must be kept');
  assert.match(app, /encodeURIComponent\(projectId\)/);
  assert.match(app, /state\.projectId !== projectId/, 'stale responses from another project must be rejected');
});

test('inspector never invents terminal content', () => {
  const office = readFileSync(join(assets, 'office.js'), 'utf8');
  assert.match(office, /terminalUnsupported/);
  assert.match(office, /terminalNoFake/);
  assert.match(office, /supported/);
  assert.doesNotMatch(office, /command:|prompt|\$ .*&&/i);
  assert.match(office, /agent_definition_id/);
  assert.match(office, /unlinked_sessions/);
});

test('permission requests: every approvals key used by app.js exists in both dictionaries', () => {
  const app = readFileSync(join(assets, 'app.js'), 'utf8');
  const keys = new Set([...app.matchAll(/'(approvals\.[A-Za-z0-9.]+)'/g)].map((match) => match[1]));
  assert.ok(keys.size >= 40, `expected the full approvals vocabulary, got ${keys.size}`);
  for (const reason of ['command', 'delete', 'outside_project', 'other']) {
    keys.add(`approvals.reason.${reason}`);
  }
  for (const key of keys) {
    assert.ok(key in I18n.dictionary.en, `missing EN translation for ${key}`);
    assert.ok(key in I18n.dictionary.tr, `missing TR translation for ${key}`);
  }
});

test('permission requests: no autofocus, approve-all, always-allow or key-approve wording', () => {
  const app = readFileSync(join(assets, 'app.js'), 'utf8');
  const css = readFileSync(join(assets, 'app.css'), 'utf8');
  const en = JSON.stringify(I18n.dictionary.en);
  assert.doesNotMatch(html + app + css, /autofocus/i, 'no control may take focus on load');
  assert.doesNotMatch(en, /always allow|approve all|allow all/i, 'no blanket approval wording');
  assert.equal([...app.matchAll(/decideApproval\(/g)].length, 2, 'decideApproval is reached only from the card buttons');
  assert.doesNotMatch(app, /addEventListener\('keydown'[\s\S]{0,400}decideApproval/, 'no key shortcut may approve');
});

test('permission requests: bidi and invisible characters are rendered as escapes', () => {
  const app = readFileSync(join(assets, 'app.js'), 'utf8');
  assert.match(app, /\\p\{Cf\}/u, 'format characters (bidi overrides, zero-width) are made visible');
  assert.match(app, /\\p\{Cc\}/u, 'control characters are made visible');
  assert.match(app, /function visibleText\(/);
});

test('permission requests: every element id used by app.js exists in index.html', () => {
  const app = readFileSync(join(assets, 'app.js'), 'utf8');
  const ids = new Set([...app.matchAll(/\$\('#([a-z-]+)'\)/g)].map((match) => match[1]));
  for (const id of ['approvals-toggle', 'approvals-count', 'approvals-panel', 'approvals-close', 'approvals-list',
    'approvals-empty', 'approvals-notice', 'approvals-timeout', 'approvals-live', 'approvals-title']) {
    assert.ok(ids.has(id), `${id} is used by app.js`);
    assert.match(html, new RegExp(`id="${id}"`), `${id} exists in index.html`);
  }
});

/* Office roster model line and delegated tasks. office.js reads the i18n
 * dictionary through globalThis.AOI18n, so both files share one sandbox here. */
function loadOfficeWithI18n() {
  const sandbox = { console };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  for (const name of ['i18n.js', 'office.js']) {
    vm.runInContext(readFileSync(join(assets, name), 'utf8'), sandbox, { filename: name });
  }
  return sandbox.AOOffice;
}

test('office roster model line shows recorded, configured and none in both languages', () => {
  const O = loadOfficeWithI18n();
  const recorded = { kind: 'session', session: { platform: 'codex', model_info: { model: 'gpt-6-luna', effort: 'max', source: 'recorded' } } };
  const configured = { kind: 'agent', agent: { platform: 'codex', model_info: { model: 'demo-large', effort: 'high', source: 'configured' } } };
  const none = { kind: 'delegated', task: { platform: 'opencode', model_info: { model: null, effort: null, source: 'none' } } };
  const delegated = { kind: 'delegated', task: { platform: 'opencode', model_info: { model: 'opencode-go/deepseek-v4.1-flash', effort: null, source: 'recorded' } } };

  assert.equal(O.officeModelText(recorded, 'en').source, 'recorded');
  assert.equal(O.officeModelText(recorded, 'en').text, 'codex · gpt-6-luna · max');
  assert.equal(O.officeModelText(configured, 'en').text, 'codex · set: demo-large · high');
  assert.equal(O.officeModelText(configured, 'en').source, 'configured');
  assert.equal(O.officeModelText(configured, 'tr').text, 'codex · ayarlanan: demo-large · high');
  assert.equal(O.officeModelText(none, 'en').text, 'opencode · model not recorded');
  assert.equal(O.officeModelText(none, 'en').source, 'none');
  assert.equal(O.officeModelText(none, 'tr').text, 'opencode · model kaydı yok');
  assert.equal(O.officeModelText(delegated, 'en').text, 'opencode · opencode-go/deepseek-v4.1-flash', 'effort null is left out');
  for (const entry of [recorded, configured, none]) {
    const en = O.officeModelText(entry, 'en').title;
    const tr = O.officeModelText(entry, 'tr').title;
    assert.ok(en && tr && en !== tr, 'each source has a one-sentence title in both languages');
  }
});

test('office roster model line tolerates missing model_info, unknown platform and old payloads', () => {
  const O = loadOfficeWithI18n();
  const legacy = { kind: 'agent', agent: { platform: 'codex', agent_definition_id: 'a_1' } };
  assert.equal(O.officeModelText(legacy, 'en').source, 'none');
  assert.equal(O.officeModelText(legacy, 'en').text, 'codex · model not recorded');
  const noPlatform = { kind: 'session', session: { platform: 'unknown', model_info: { model: 'gpt-6-luna', effort: null, source: 'recorded' } } };
  assert.equal(O.officeModelText(noPlatform, 'en').text, 'gpt-6-luna', 'unknown platform is left out');
  const unknownSource = { kind: 'session', session: { platform: 'codex', model_info: { model: 'x', effort: null, source: 'guessed' } } };
  assert.equal(O.officeModelText(unknownSource, 'en').source, 'none', 'an unknown source is never shown as recorded');
  const modelWithoutSource = { kind: 'session', session: { platform: 'codex', model_info: { model: 'x', source: null } } };
  assert.equal(O.modelInfo(modelWithoutSource.session).source, 'none');
  const payload = {
    agents: [{ agent_definition_id: 'a_1', name: 'One', platform: 'codex' }],
    unlinked_sessions: [{ run_id: 'r1', agent_id: 'x', platform: 'opencode', status: 'working' }],
  };
  const entries = O.normalizedOfficeEntries(payload);
  assert.equal(entries.length, 2, 'payloads without delegated_tasks still build');
  assert.equal(O.summaryCounts(payload, O.officeEntries(payload, [])).delegated, 0);
});

test('hostile model text stays text: no markup is parsed and no HTML sink is used', () => {
  const O = loadOfficeWithI18n();
  const hostile = '<img src=x onerror="alert(1)"><script>x()</script>';
  const entry = { kind: 'delegated', task: { platform: 'opencode', model_info: { model: hostile, effort: '<b>max</b>', source: 'recorded' } } };
  assert.equal(O.officeModelText(entry, 'en').text, `opencode · ${hostile} · <b>max</b>`);
  const office = readFileSync(join(assets, 'office.js'), 'utf8');
  assert.doesNotMatch(office, /innerHTML|insertAdjacentHTML|outerHTML/);
});

test('delegated tasks are listed, counted apart and never spawnable', () => {
  const O = loadOfficeWithI18n();
  const payload = {
    agents: [{ agent_definition_id: 'a_1', name: 'One', status: 'working', platform: 'codex' }],
    unlinked_sessions: [{ run_id: 'r1', agent_id: 'x', platform: 'codex', status: 'working' }],
    managed_sessions: [],
    delegated_tasks: [
      { kind: 'delegated', task_id: 't1', name: 'implementer · ab565ec8', role: 'implementer', platform: 'opencode', status: 'working', task_state: 'running', room: 'lobby', session_key: 'd:t1', spawnable: false, model_info: { model: 'opencode-go/deepseek-v4.1-flash', effort: null, source: 'recorded' } },
      { kind: 'delegated', task_id: 't2', name: 'qa · 3f01aa77', role: 'qa', platform: 'opencode', status: 'failed', task_state: 'failed', room: 'lobby', session_key: 'd:t2', spawnable: false, model_info: { source: 'none' } },
    ],
  };
  const before = O.summaryCounts({ ...payload, delegated_tasks: undefined }, O.officeEntries({ ...payload, delegated_tasks: undefined }, []));
  const listed = O.officeEntries(payload, []);
  assert.deepEqual([...listed.map((entry) => entry.kind)], ['agent', 'session', 'delegated', 'delegated']);
  assert.equal(listed[2].key, 'd:t1');
  const after = O.summaryCounts(payload, listed);
  assert.equal(after.delegated, 2);
  assert.equal(after.desks, before.desks, 'desk count is unchanged by delegated tasks');
  assert.equal(after.agents, before.agents, 'character count is unchanged');
  assert.equal(after.unlinked, before.unlinked, 'ghost count is unchanged');
  assert.equal(after.working, before.working, 'delegated status never joins the status buckets');
  const normalized = O.normalizedOfficeEntries(payload);
  const delegated = normalized.filter((entry) => entry.kind === 'delegated');
  assert.equal(delegated.length, 2);
  assert.ok(delegated.every((entry) => entry.spawnable === false), 'delegated tasks are not drawn');
  assert.equal(delegated[0].room, 'lobby');
  assert.equal(O.officeEntryName(delegated[0]), 'implementer · ab565ec8', 'the backend name already carries the role: no role repeated');
  assert.equal(O.officeEntryName({ kind: 'delegated', task: { task_id: 't9' } }), 't9');
  assert.equal(normalized.filter((entry) => entry.spawnable).length, 1, 'only the observed session is drawable; the unbound agent and delegated tasks are not');
  assert.equal(O.officeModelText(delegated[1], 'en').text, 'opencode · model not recorded');
});

test('delegated and model copy is translated and the roster row has a muted model style', () => {
  for (const key of ['office.model.setPrefix', 'office.model.none', 'office.model.titleRecorded',
    'office.model.titleConfigured', 'office.model.titleNone', 'inspector.delegatedTitle', 'inspector.delegatedLead', 'inspector.taskState']) {
    assert.ok(key in I18n.dictionary.en && key in I18n.dictionary.tr, `${key} exists in both languages`);
  }
  assert.equal(I18n.dictionary.en['inspector.delegatedTitle'], 'Delegated task');
  assert.match(I18n.dictionary.en['inspector.delegatedLead'], /not a native or managed session/);
  const css = readFileSync(join(assets, 'app.css'), 'utf8');
  assert.match(css, /\.office-agent-copy \.office-agent-model \{[^}]*overflow-wrap: anywhere/);
});
