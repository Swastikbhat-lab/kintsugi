import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync, mkdirSync, readFileSync, existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { createProvider, MockProvider } from '../src/provider.js';
import { dedupe, iterFiles, repairReview, runReview, semanticReview } from '../src/review.js';
import type { Finding } from '../src/types.js';

/** A hermetic fixture with one planted defect per fleet family. */
function makeFixture(): string {
  const root = mkdtempSync(join(tmpdir(), 'kintsugi-review-'));
  mkdirSync(join(root, 'src'), { recursive: true });
  writeFileSync(join(root, 'src', 'creds.py'), [
    'import requests',
    '',
    'API_KEY = "sk-abc123def456"',
    '',
    'def run(query):',
    '    return cursor.execute(f"SELECT * FROM users WHERE id = {query}")',
    '',
    'def parse(data):',
    '    return eval(data)',
    '',
    'def check(items, acc=[]):',
    '    try:',
    '        pass',
    '    except:',
    '        pass',
    '    if len(items) == 0:',
    '        return acc',
    '    return range(len(items))',
    '',
    'def ok_flag(flag):',
    '    return flag == True',
    '',
  ].join('\n'));
  return root;
}

function writeMockReviews(root: string): string {
  const path = join(root, 'reviews.json');
  writeFileSync(path, JSON.stringify([
    {
      match: { contains: 'creds.py' },
      usage: { inputTokens: 1000, outputTokens: 200 },
      reviews: [
        {
          line: 6,
          severity: 'major',
          code: 'RV401',
          message: 'query is interpolated into SQL before validation',
          suggestion: 'bind parameters',
        },
        {
          line: 999,
          severity: 'major',
          code: 'RV402',
          message: 'out of range line must be dropped',
          suggestion: 'n/a',
        },
        {
          line: 1,
          severity: 'invalid',
          code: 'RV403',
          message: 'invalid severity must normalize to minor',
          suggestion: 'n/a',
        },
      ],
    },
  ]));
  return path;
}

test('iterFiles walks text sources and skips vendored dirs', () => {
  const root = makeFixture();
  mkdirSync(join(root, 'node_modules'), { recursive: true });
  writeFileSync(join(root, 'node_modules', 'dep.py'), 'BROKEN = "sk-bad"');
  writeFileSync(join(root, 'blob.bin'), Buffer.from([0, 1, 2, 3, 255]));
  const files = iterFiles(root);
  const rels = files.map((f) => f.rel);
  assert.ok(rels.includes('src/creds.py'));
  assert.ok(!rels.some((r) => r.includes('node_modules')));
  assert.ok(!rels.some((r) => r.endsWith('.bin')));
});

test('runReview finds planted defects, ordered worst-first, semantic skipped without a provider', async () => {
  const root = makeFixture();
  const report = await runReview(root, null);
  assert.ok(report.files >= 1);
  assert.ok(report.semantic.skipped === true);
  const codes = report.findings.map((f) => f.code ?? '');
  // The whole family speaks: security (RV011 secret, RV010 SQLi, RV013
  // eval), bug patterns (RV203 mutable default, RV204 truthiness, RV206
  // open, RV208 bare except).
  for (const want of ['RV011', 'RV010', 'RV013', 'RV203', 'RV204']) {
    assert.ok(codes.includes(want), `missing ${want} in ${codes.join(',')}`);
  }
  // Worst first: the security findings lead the report.
  assert.equal(report.findings[0].severity, 'blocker');
  const severities = report.findings.map((f) => f.severity);
  assert.deepEqual([...severities].sort(), severities);
});

test('runReview replays the semantic agent through --llm-mock semantics', async () => {
  const root = makeFixture();
  const mockPath = writeMockReviews(root);
  const provider = await createProvider({ llmMock: mockPath });
  assert.ok(provider, 'mock provider must exist');
  const report = await runReview(root, provider);
  assert.equal(report.semantic.skipped, false);
  assert.equal(report.semantic.files, 1);
  assert.equal(report.semantic.tokens, 1200);
  const semantic = report.findings.filter((f) => f.code === 'RV401' || f.code === 'RV403');
  assert.equal(semantic.length, 2, 'the in-range RV401 and the normalized RV403 survive');
  const rv401 = semantic.find((f) => f.code === 'RV401')!;
  assert.equal(rv401.line, 6);
  assert.equal(rv401.severity, 'major');
  assert.equal((rv401 as Finding & { agent?: string }).agent, 'semantic');
  assert.equal((rv401 as Finding & { suggestion?: string }).suggestion, 'bind parameters');
  // The out-of-range RV402 is dropped by the line-anchor validation.
  assert.ok(!report.findings.some((f) => f.code === 'RV402'));
});

test('semanticReview returns skipped when no provider can review', async () => {
  const root = makeFixture();
  const { findings, usage } = await semanticReview(root, null, iterFiles(root));
  assert.deepEqual(findings, []);
  assert.equal(usage.skipped, true);
});

test('dedupe: same (file, line, code) twice is one finding', () => {
  const base = {
    fingerprint: 'a',
    check: 'review:security',
    severity: 'minor' as const,
    summary: 'x',
    evidence: { message: 'x' },
  };
  const a: Finding = { ...base, file: '/r/a.py', line: 1, code: 'RV011' };
  const b: Finding = { ...base, fingerprint: 'b', file: '/r/a.py', line: 1, code: 'RV011' };
  const c: Finding = { ...base, fingerprint: 'c', file: '/r/a.py', line: 2, code: 'RV011' };
  assert.equal(dedupe([a, b, c]).length, 2);
});

test('repairReview --dry surveys patchability and writes nothing', async () => {
  const root = makeFixture();
  const before = readFileSync(join(root, 'src', 'creds.py'), 'utf8');
  const statePath = join(root, 'ledger.json');
  const state = await repairReview(root, true, statePath);
  assert.equal(state.status, 'converged');
  assert.equal(readFileSync(join(root, 'src', 'creds.py'), 'utf8'), before);
  assert.ok(!existsSync(statePath), 'dry writes no ledger');
  const stamps = state.findings.map((f) => (f as Finding & { dryStatus?: string }).dryStatus);
  assert.ok(stamps.includes('patchable'), 'a mechanical rule exists for at least one finding');
  assert.ok(stamps.includes('none'), 'unfixable findings are stamped none');
});

test('repairReview fixes the RV011 secret, quarantines unfixable, records attempts', async () => {
  const root = makeFixture();
  const statePath = join(root, 'ledger.json');
  const state = await repairReview(root, false, statePath);
  const after = readFileSync(join(root, 'src', 'creds.py'), 'utf8');
  assert.ok(!after.includes('sk-abc123def456'), 'the hardcoded secret is gone');
  assert.ok(after.includes('os.environ'), 'the secret is read from the environment');
  const outcomes = state.attempts.map((a) => a.outcome);
  assert.ok(outcomes.includes('committed'), 'the secret repair committed');
  assert.ok(outcomes.includes('unverifiable'), 'unfixable findings quarantine');
  const ledger = JSON.parse(readFileSync(statePath, 'utf8'));
  assert.ok(ledger.length >= 2, 'attempts are recorded in the shared ledger');
  // What remains is the fleet's truth — the SQLi and eval findings stand.
  const codes = state.findings.map((f) => f.code);
  assert.ok(codes.includes('RV010'));
  assert.ok(codes.includes('RV013'));
});

test('MockProvider.review targets files by name and reports usage', async () => {
  const root = makeFixture();
  const mockPath = writeMockReviews(root);
  const provider = new MockProvider(mockPath);
  const out = await provider.review!('system', 'Review the file src/creds.py for defects.', {});
  assert.ok(out);
  assert.equal(out.findings.length, 3);
  const usage = (provider as MockProvider & { lastUsage: unknown }).lastUsage;
  assert.deepEqual(usage, { inputTokens: 1000, outputTokens: 200 });
});
