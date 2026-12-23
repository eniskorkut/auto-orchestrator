// The demo id is fixed (see _demo_project_id in tools/dashboard.py), so the
// ai-lab layout variation is stable. The Python test asserts the same literal.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import vm from 'node:vm';

const officeDir = join(process.cwd(), 'tools', 'dashboard_assets', 'office');
const source = readFileSync(join(officeDir, 'office-layouts.js'), 'utf8');

function boot() {
  const sandbox = { console, window: {} };
  vm.createContext(sandbox);
  vm.runInContext(source, sandbox, { filename: 'office-layouts.js' });
  return sandbox.window.AOOfficeLayouts;
}

test('demo ai-lab layout lets the research room move by +1 twice', () => {
  const L = boot();
  // ai-lab demo id: sha256("auto-orchestrator|demo|ai-lab") prefix. Keep in sync with tools/dashboard.py.
  const layout = L.get('ai', 'p_219c220f120d7a76');
  const first = L.moveRoom(layout, 'research', 1, 0);
  assert.equal(first.ok, true, JSON.stringify(first.errors));
  const second = L.moveRoom(first.layout, 'research', 1, 0);
  assert.equal(second.ok, true, JSON.stringify(second.errors));
});
