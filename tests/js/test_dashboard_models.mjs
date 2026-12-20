import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import vm from 'node:vm';

const root = process.cwd();
const assets = join(root, 'tools', 'dashboard_assets');
const app = readFileSync(join(assets, 'app.js'), 'utf8');
const css = readFileSync(join(assets, 'app.css'), 'utf8');
const html = readFileSync(join(assets, 'index.html'), 'utf8');

const sandbox = { console };
vm.createContext(sandbox);
vm.runInContext(readFileSync(join(assets, 'i18n.js'), 'utf8'), sandbox, { filename: 'i18n.js' });
const I18n = sandbox.AOI18n;

/** Every models.* key the front-end uses, literal or built from a fixed list. */
function modelKeys() {
  const keys = new Set([...app.matchAll(/'(models\.[A-Za-z0-9.]+)'/g)].map((match) => match[1]));
  for (const role of ['orchestrator', 'subagent']) {
    keys.add(`models.role.${role}`);
    keys.add(`models.role.${role}Hint`);
  }
  for (const status of ['verified', 'unverified', 'invalid', 'unset', 'stale']) {
    keys.add(`models.status.${status}`);
  }
  return [...keys].sort();
}

test('models: every key used by the screen exists in both dictionaries', () => {
  const keys = modelKeys();
  assert.ok(keys.length >= 40, `expected the full models vocabulary, got ${keys.length}`);
  for (const key of keys) {
    assert.ok(key in I18n.dictionary.en, `missing EN translation for ${key}`);
    assert.ok(key in I18n.dictionary.tr, `missing TR translation for ${key}`);
    assert.ok(I18n.dictionary.en[key].trim().length > 0, `EN ${key} must not be empty`);
    assert.ok(I18n.dictionary.tr[key].trim().length > 0, `TR ${key} must not be empty`);
  }
  for (const key of ['nav.models', 'models.eyebrow', 'models.title', 'models.lead', 'models.scope.global',
    'models.scope.project', 'models.scopeAria', 'models.listAria']) {
    assert.ok(key in I18n.dictionary.en && key in I18n.dictionary.tr, `missing ${key}`);
  }
});

test('models: internal role names never appear as visible labels', () => {
  for (const lang of ['en', 'tr']) {
    for (const [key, value] of Object.entries(I18n.dictionary[lang])) {
      if (!key.startsWith('models.') && key !== 'nav.models') continue;
      if (key.startsWith('models.role.')) continue;
      assert.doesNotMatch(value, /orchestrator|subagent/i, `${lang} ${key} must say Lead or Worker, not the internal role`);
    }
  }
  assert.equal(I18n.dictionary.en['models.role.orchestrator'], 'Lead');
  assert.equal(I18n.dictionary.en['models.role.subagent'], 'Worker');
  assert.equal(I18n.dictionary.tr['models.role.orchestrator'], 'Yönetici');
  assert.equal(I18n.dictionary.tr['models.role.subagent'], 'İşçi');
});

test('models: the Lead and Worker descriptions say what each role does', () => {
  assert.match(I18n.dictionary.en['models.role.orchestratorHint'], /Plans/);
  assert.match(I18n.dictionary.en['models.role.subagentHint'], /tests/);
});

test('models: placeholders are the only braces and each one is supplied by the caller', () => {
  for (const lang of ['en', 'tr']) {
    for (const key of modelKeys()) {
      const rendered = I18n.dictionary[lang][key];
      const placeholders = [...rendered.matchAll(/\{(\w+)\}/g)].map((match) => match[1]);
      for (const name of placeholders) {
        assert.equal(name, 'reason', `${lang} ${key} uses an unknown placeholder {${name}}`);
      }
    }
  }
});

test('models: the Models tab is reachable from the project navigation and its view exists', () => {
  assert.match(html, /<button class="tab"[^>]*id="tab-models"[^>]*data-tab="models"[^>]*aria-controls="view-models"/);
  assert.match(html, /<section id="view-models" class="view hidden" role="tabpanel" aria-labelledby="tab-models">/);
  assert.match(app, /const TABS = \['office', 'runs', 'board', 'workspaces', 'models', 'method'\];/);
  assert.match(app, /if \(next === 'models'\) openModels\(\);/);
  assert.match(app, /TABS\.includes\(raw\)/);
});

test('models: every element id used by the screen exists in index.html', () => {
  for (const id of ['models-scope', 'models-notice', 'models-notice-text', 'models-list', 'screen-reader-status']) {
    assert.match(app, new RegExp(`\\$\\('#${id}'\\)`), `${id} is used by app.js`);
    assert.match(html, new RegExp(`id="${id}"`), `${id} exists in index.html`);
  }
  for (const pattern of [/`model-\$\{platform\}-\$\{role\}`/, /`model-card-\$\{platform\}`/]) {
    assert.match(app, pattern, 'dynamic ids follow the model-<platform>-<role> and model-card-<platform> pattern');
  }
});

test('models: effort follows the chosen model; fixed and unlisted efforts are hidden, not offered', () => {
  assert.match(app, /if \(found\.fixed_effort\) return \{ efforts: \[\], hint: 'models\.effortFixed' \};/);
  assert.match(app, /if \(!Array\.isArray\(found\.efforts\)\) return \{ efforts: \[\], hint: 'models\.effortUnknown' \};/);
  assert.match(app, /if \(!found\.efforts\.length\) return \{ efforts: \[\], hint: 'models\.effortNone' \};/);
  assert.match(app, /disabled: !editable \|\| busy \|\| !draft\.model \|\| Boolean\(choices\.hint\)/);
});

test('models: a platform without a usable list shows its detail text instead of a selector', () => {
  assert.match(app, /const usable = catalog\.state === 'ready' && MODEL_LIST_STATES\.includes\(catalog\.data\?\.status\);/);
  assert.match(app, /if \(!usable\) \{\s*return h\('fieldset', \{ class: 'model-role', id, dataset: \{ role, status \} \},/);
  assert.deepEqual([...app.matchAll(/MODEL_LIST_STATES = \[([^\]]*)\]/g)][0][1].replace(/'/g, '').split(', '), ['ok', 'static', 'demo']);
});

test('models: writes send the same CSRF token and JSON content type as the approvals', () => {
  assert.match(app, /fetch|requestJSON\('\/api\/models', \{\s*method: 'POST',\s*headers: \{ 'Content-Type': 'application\/json', 'X-AO-CSRF': models\.csrf \|\| state\.approvals\.csrf/);
  assert.match(app, /requestJSON\(`\/api\/models\/\$\{encodeURIComponent\(platform\)\}\$\{suffix\}`/);
  assert.match(app, /requestJSON\(`\/api\/models\?project=\$\{encodeURIComponent\(state\.projectId\)\}`/);
});

test('models: server text is inserted with textContent only', () => {
  const start = app.indexOf('/* ── Models:');
  const end = app.indexOf('/* ── Event wiring and boot');
  assert.ok(start > 0 && end > start, 'models section is delimited');
  const section = app.slice(start, end);
  assert.doesNotMatch(section, /innerHTML|insertAdjacentHTML|outerHTML/);
  assert.doesNotMatch(section, /\beval\(|new Function\(/);
  assert.match(section, /visibleText\(/, 'model names and reasons pass through the visible-text escape');
});

test('models: layout has a single column at 560px and a 390px touch target', () => {
  assert.match(css, /@media \(max-width: 560px\) \{[\s\S]*?\.model-roles \{ grid-template-columns: 1fr; \}/);
  assert.match(css, /@media \(max-width: 560px\) \{[\s\S]*?\.model-select \{ min-height: 44px; \}/);
  assert.match(css, /\.model-select:disabled \{ opacity: \.55; cursor: not-allowed; \}/);
  assert.match(css, /\.model-result\[data-tone="bad"\] \{ color: var\(--bad\); \}/);
});

test('models: the theme uses variables only, so light and dark stay in step', () => {
  const start = css.indexOf('V8 — Models');
  assert.ok(start > 0, 'the models stylesheet section exists');
  const section = css.slice(start);
  assert.doesNotMatch(section, /#[0-9a-fA-F]{3,6}\b/, 'no hard-coded colours in the models section');
});

test('models: demo mode is announced and editing is disabled from the server flag', () => {
  assert.match(app, /models\.overview\?\.demo/);
  assert.match(app, /overview\.editable === true/);
  assert.match(app, /if \(!overview \|\| overview\.editable !== true \|\| models\.saving\.has\(key\)\) return;/);
});
