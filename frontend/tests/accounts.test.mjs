import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import test from 'node:test';

for (const mode of ['password', 'admin', 'denied']) {
  test(`Account interface: ${mode}`, () => {
    const fixture = fileURLToPath(new URL('./accounts.fixture.mjs', import.meta.url));
    const result = spawnSync(process.execPath, [fixture, mode], { encoding: 'utf8', timeout: 20000 });
    assert.equal(result.status, 0, result.stderr || result.stdout || String(result.error));
  });
}
