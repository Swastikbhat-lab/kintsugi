import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync, mkdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { loadDotEnv } from '../src/env.js';

function dir(): string {
  return mkdtempSync(join(tmpdir(), 'kintsugi-env-'));
}

test('loadDotEnv: loads keys, honors quotes and comments, never overrides the shell', () => {
  const root = dir();
  writeFileSync(join(root, '.env'), [
    'ANTHROPIC_API_KEY=sk-ant-test-123',
    'export LANGFUSE_PUBLIC_KEY="pk-lf-abc"',
    "SINGLE_QUOTED='v1'",
    'INLINE=value # a comment',
    '# commented = out',
    'NO_EQUALS',
    '',
  ].join('\n'));
  const before = process.env.ANTHROPIC_API_KEY;
  process.env.ANTHROPIC_API_KEY = 'shell-wins';
  try {
    loadDotEnv(root);
    // Existing environment variables win — .env never overrides the shell.
    assert.equal(process.env.ANTHROPIC_API_KEY, 'shell-wins');
    assert.equal(process.env.LANGFUSE_PUBLIC_KEY, 'pk-lf-abc');
    assert.equal(process.env.SINGLE_QUOTED, 'v1');
    assert.equal(process.env.INLINE, 'value');
    assert.equal(process.env.NO_EQUALS, undefined);
  } finally {
    if (before === undefined) delete process.env.ANTHROPIC_API_KEY;
    else process.env.ANTHROPIC_API_KEY = before;
  }
});

test('loadDotEnv: missing or unreadable .env degrades silently', () => {
  // No .env at all.
  loadDotEnv(dir());

  // A directory named .env makes readFileSync throw — still no crash.
  const root = dir();
  mkdirSync(join(root, '.env'));
  loadDotEnv(root);
});
