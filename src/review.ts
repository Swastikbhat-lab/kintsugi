/**
 * The review fleet — the TypeScript engine's port of `py/kintsugi/review.py`.
 *
 * CodeGuardian reviewed code with eight specialized agents coordinated
 * through a graph of parallel reviewers, risk scoring, suppression and RAG
 * context. The Python engine rebuilt that fleet natively; this module makes
 * the Node engine speak the same vocabulary, so `--review` is identical
 * from either engine.
 *
 * Every reviewer speaks the engine's finding contract — file, line, machine
 * code, severity, message:
 *
 *   RV0xx  security        — the CodeGuardian security scanner's families
 *   RV2xx  bug patterns    — CodeGuardian's bug-pattern detector
 *   RV3xx  dependencies    — dependency hygiene (unpinned / deprecated)
 *   RV4xx  semantic        — the one creative reviewer (a model, optional)
 *
 * The rule agents are *one implementation, two engines*: the Node engine
 * cannot parse Python's AST, so it runs the same `review_scan.py` script the
 * Python engine's scanners back, and parses the strict lines with its own
 * `parseReview` — the same relationship the engine already has with
 * lint_perf.py and lint_best.py. Findings are byte-identical by
 * construction, which is exactly what the cross-engine parity test asserts.
 */

import { spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { dirname, join, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { runCheck } from './checks.js';
import { pythonChecks, probeCommand } from './config.js';
import { fingerprint } from './fingerprint.js';
import { Ledger, ledgerPathFor } from './ledger.js';
import { parseRadon, parseReview, parseStrict, SKIP } from './parsers.js';
import { applyEdits } from './patch.js';
import { proposePatches } from './propose.js';
import type { Provider } from './provider.js';
import { riskOf, suppressFindings } from './risk.js';
import { costUsd } from './tracer.js';
import type { CheckDef, Finding, Patch, RunState, Severity } from './types.js';

// ------------------------------------------------------------- file walking

const ENGINE_PY = join(dirname(dirname(fileURLToPath(import.meta.url))), 'py', 'kintsugi');

/** Binary sniff: files that decode as text are reviewed; anything with a NUL
 * in the first chunk is machinery (images, lockfiles, vendored wheels). */
const BINARY_RE = /[\x00-\x08\x0b\x0c\x0e-\x1f]/;
const MAX_BYTES = 512 * 1024; // a reviewer reads code, not a data dump
const TEXT_EXT = new Set([
  '.py', '.js', '.jsx', '.ts', '.tsx', '.html', '.go', '.rs',
  '.java', '.c', '.h', '.cpp', '.sh', '.rb', '.php',
]);

export interface ReviewFile {
  path: string;
  rel: string;
  text: string;
}

/** Readable source files under the root, skipping vendored/build dirs
 * (same SKIP contract the parsers use), binaries, and files too big to be
 * worth a reviewer's time. */
export function iterFiles(sourceRoot: string): ReviewFile[] {
  const out: ReviewFile[] = [];
  const stack = [resolve(sourceRoot)];
  while (stack.length) {
    const dir = stack.pop()!;
    let entries;
    try {
      entries = readdirSync(dir, { withFileTypes: true });
    } catch {
      continue;
    }
    for (const ent of entries.sort((a, b) => (a.name < b.name ? -1 : 1))) {
      const path = join(dir, ent.name);
      const rel = relative(sourceRoot, path).replace(/\\/g, '/');
      if (SKIP.test(rel)) continue;
      if (ent.isDirectory()) {
        stack.push(path);
        continue;
      }
      if (!ent.isFile()) continue;
      const dot = path.lastIndexOf('.');
      if (dot < 0 || !TEXT_EXT.has(path.slice(dot).toLowerCase())) continue;
      let size: number;
      try {
        size = statSync(path).size;
      } catch {
        continue;
      }
      if (size > MAX_BYTES) continue;
      let text: string;
      try {
        const buf = readFileSync(path);
        if (BINARY_RE.test(buf.subarray(0, 4096).toString('latin1'))) continue;
        text = buf.toString('utf8');
      } catch {
        continue;
      }
      out.push({ path, rel, text });
    }
  }
  return out;
}

function finding(
  check: string,
  code: string,
  severity: Severity,
  message: string,
  file: string,
  line: number,
  snippet = '',
  agent = '',
): Finding {
  const f: Finding = {
    fingerprint: fingerprint(check, file, code, message),
    check,
    severity,
    summary: `${code} ${message}`,
    file,
    line,
    code,
    evidence: { message, code },
  };
  if (snippet) (f.evidence as Record<string, unknown>).snippet = snippet.trim();
  if (agent) (f as Finding & { agent?: string }).agent = agent;
  return f;
}

// ------------------------------------------------------------- rule agents

/** Run one Python interpreter command, capturing combined output, or null
 * when the interpreter itself cannot start. */
function runScript(command: string): Promise<string | null> {
  return new Promise((resolvePromise) => {
    const child = spawn(command, { shell: true, windowsHide: true });
    let output = '';
    const timer = setTimeout(() => child.kill(), 120_000);
    child.stdout.on('data', (d) => { output += String(d); });
    child.stderr.on('data', (d) => { output += String(d); });
    child.on('error', () => { clearTimeout(timer); resolvePromise(null); });
    child.on('close', (code) => {
      clearTimeout(timer);
      resolvePromise(code === null ? null : output);
    });
  });
}

/** Find a Python interpreter the same way pythonChecks does: prefer the
 * repo's own venv, then the system interpreters. */
async function findInterpreter(sourceRoot: string): Promise<string | undefined> {
  const venv = ['Scripts/python.exe', 'bin/python']
    .map((p) => resolve(sourceRoot, '.venv', p))
    .concat(
      ['Scripts/python.exe', 'bin/python'].map((p) => resolve(sourceRoot, 'venv', p)),
    )
    .find((p) => { try { statSync(p); return true; } catch { return false; } });
  const interps = venv ? [`"${venv}"`] : ['python', 'python3'];
  for (const interp of interps) {
    if (await probeCommand(`${interp} -c "import ast"`)) return interp;
  }
  return undefined;
}

/** The rule agents (RV0xx security + RV020 strings, RV2xx bugs, RV3xx
 * deps) run as one Python script both engines share; the strict lines
 * parse into the same findings the Python engine builds in-process. */
async function runReviewAgent(
  agent: 'security' | 'strings' | 'bugs' | 'deps',
  root: string,
  interp: string,
): Promise<Finding[]> {
  const script = join(ENGINE_PY, 'review_scan.py');
  const output = await runScript(`${interp} "${script}" --agent ${agent} "${root}"`);
  if (output === null) return [];
  const parsed = parseReview(output, root, `review:${agent}`);
  for (const f of parsed) (f as Finding & { agent?: string }).agent = agent;
  return parsed;
}

// ------------------------------------------------------------- engine reviewers

/** The fleet's static members are the check defs the repair loop itself
 * runs — perf and best-practices are the engine's always-on stdlib
 * scanners; bandit and radon join when their tools are installed. Reusing
 * the defs means the review report and the loop's finding queue speak the
 * same vocabulary (P101, T201, B324, CC_C...). */
async function engineReviewers(sourceRoot: string): Promise<{ findings: Finding[]; ran: string[] }> {
  const defs = await pythonChecks(sourceRoot, probeCommand);
  const wanted = new Set(['py:perf', 'py:best-practices', 'py:bandit', 'py:radon']);
  const findings: Finding[] = [];
  const ran: string[] = [];
  for (const d of defs) {
    if (!wanted.has(d.name)) continue;
    const result = await runCheck(d, sourceRoot);
    if (result.crashed) continue;
    for (const f of result.findings) (f as Finding & { agent?: string }).agent = d.name;
    findings.push(...result.findings);
    ran.push(d.name);
  }
  return { findings, ran };
}

// ------------------------------------------------------------- RV4xx semantic

/** The only creative reviewer, and the only one that is optional. It reads
 * each file with RAG context — the same symbol index + surrounding-lines
 * shape CodeGuardian's CodeRAG produced — and reports findings the rule
 * agents cannot: logic bugs, edge cases, runtime errors, type mismatches,
 * null derefs, error-handling gaps, concurrency hazards. */
const SEMANTIC_CODES: Record<string, string> = {
  RV401: 'logic bug',
  RV402: 'edge case not handled',
  RV403: 'potential runtime error',
  RV404: 'type mismatch',
  RV405: 'possible null/None dereference',
  RV406: 'error-handling gap',
  RV407: 'concurrency/race hazard',
};
const SEMANTIC_SYSTEM =
  'You are one reviewer on a team reviewing source code. ' +
  'You report defects a static scanner cannot see. You did ' +
  'not write this code. Judge only what is in front of you.';
const SEMANTIC_SCHEMA = {
  type: 'object',
  properties: {
    findings: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          line: { type: 'integer' },
          severity: { type: 'string', enum: ['blocker', 'major', 'minor'] },
          code: { type: 'string', enum: Object.keys(SEMANTIC_CODES).sort() },
          message: { type: 'string' },
          suggestion: { type: 'string' },
        },
        required: ['line', 'severity', 'code', 'message', 'suggestion'],
      },
    },
  },
  required: ['findings'],
  additionalProperties: false,
} as const;

const MAX_SEMANTIC_FILES = 20;
const MAX_SEMANTIC_LINES = 1500;

/** The RAG context for one file: a symbol map (functions, classes,
 * imports) plus the lines around the finding — the shape CodeGuardian's
 * CodeRAG produced, rebuilt stdlib-only. */
function ragContext(text: string, line: number | undefined, window = 10): string {
  const lines = text.split('\n');
  const symbols: string[] = [];
  const fnRe = /^\s*(?:async\s+)?function\s+([A-Za-z_$][\w$]*)|^\s*(?:export\s+)?(?:class|function|const|let|var|type|interface|enum)\s+([A-Za-z_$][\w$]*)/gm;
  let m: RegExpExecArray | null;
  const lineOf = (offset: number) => text.slice(0, offset).split('\n').length;
  while ((m = fnRe.exec(text)) !== null) {
    const name = m[1] ?? m[2];
    const ln = lineOf(m.index);
    symbols.push(`def ${name} (line ${ln})`);
  }
  // Python files are scanned by the shared script, but the semantic agent
  // reads any file with a model — mirror the Python engine's symbol shape
  // for the languages the RAG context advertises.
  const parts = [`Symbols: ${symbols.slice(0, 25).join(', ') || 'none'}`];
  if (line !== undefined) {
    const start = Math.max(0, line - 1 - window);
    const end = Math.min(lines.length, line + window);
    parts.push(`Context around line ${line}:`);
    for (let i = start; i < end; i++) parts.push(`${i + 1}: ${lines[i]}`);
  }
  return parts.join('\n');
}

export interface SemanticUsage {
  tokens: number;
  cost: number;
  skipped: boolean;
  files?: number;
}

/** Ask the model to review up to `maxFiles` files. Returns (findings,
 * usage) — usage carries the real token/cost numbers the provider
 * reported, so the report can show what the creative reviewer actually
 * cost. */
export async function semanticReview(
  sourceRoot: string,
  provider: Provider | null,
  files: ReviewFile[],
  maxFiles = MAX_SEMANTIC_FILES,
): Promise<{ findings: Finding[]; usage: SemanticUsage }> {
  if (!provider?.review) {
    return { findings: [], usage: { tokens: 0, cost: 0, skipped: true } };
  }
  const findings: Finding[] = [];
  let reviewed = 0;
  for (const { path, rel, text } of files) {
    if (!/\.(py|js|jsx|ts|tsx)$/.test(rel)) continue;
    if (reviewed >= maxFiles) break;
    const lines = text.split('\n');
    if (lines.length > MAX_SEMANTIC_LINES) continue;
    const body = lines.slice(0, MAX_SEMANTIC_LINES).join('\n');
    const prompt =
      `Review the file ${rel} for defects.\n\n` +
      `${ragContext(body, undefined)}\n\n` +
      `Code:\n\`\`\`\n${body}\n\`\`\`\n\n` +
      'Report real defects only. For each: the 1-based line number, a ' +
      'severity (blocker/major/minor), one of these codes with its ' +
      `meaning — ${JSON.stringify(SEMANTIC_CODES)} — a one-sentence ` +
      'message, and a concrete suggestion. Return an empty findings ' +
      'array when the code is clean. Never report style, naming, or ' +
      'anything a static scanner already covers.';
    let out: { findings: any[] } | null;
    try {
      out = await provider.review!(SEMANTIC_SYSTEM, prompt, SEMANTIC_SCHEMA);
    } catch {
      // A model failure on one file must not sink the whole review — the
      // rule agents' verdicts stand on their own.
      continue;
    }
    reviewed += 1;
    for (const item of (out ?? { findings: [] }).findings ?? []) {
      const line = item?.line;
      if (!Number.isInteger(line) || line < 1 || line > lines.length) continue;
      const code = item?.code;
      if (!(code in SEMANTIC_CODES)) continue;
      let severity: Severity = item?.severity ?? 'minor';
      if (!['blocker', 'major', 'minor'].includes(severity)) severity = 'minor';
      const message = String(item?.message ?? '').trim();
      if (!message) continue;
      const f = finding('review:semantic', code, severity, message, path, line, lines[line - 1], 'semantic');
      (f as Finding & { suggestion?: string }).suggestion = item?.suggestion ?? '';
      (f as Finding & { context?: string }).context = ragContext(text, line);
      findings.push(f);
    }
  }
  const usage: SemanticUsage = { tokens: 0, cost: 0, skipped: false, files: reviewed };
  const last = (provider as Provider & { lastUsage?: { inputTokens?: number; outputTokens?: number } }).lastUsage;
  if (last) {
    usage.tokens = (last.inputTokens ?? 0) + (last.outputTokens ?? 0);
    usage.cost = costUsd(last.inputTokens ?? 0, last.outputTokens ?? 0);
  }
  return { findings, usage };
}

// ------------------------------------------------------------- orchestration

/** Same (file, line, code) twice is one finding — the fleet meets and
 * merges, it does not shout in unison. */
export function dedupe(findings: Finding[]): Finding[] {
  const seen = new Set<string>();
  const out: Finding[] = [];
  for (const f of findings) {
    const key = `${f.file}|${f.line}|${f.code}`;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(f);
  }
  return out;
}

export interface ReviewReport {
  findings: Finding[];
  dropped: number;
  files: number;
  agents: Record<string, number>;
  engineReviewers: string[];
  semantic: SemanticUsage;
}

/** Run the fleet over a source root. Returns the merged, suppressed,
 * risk-ordered report — the CodeGuardian review output, rebuilt. */
export async function runReview(
  sourceRoot: string,
  provider: Provider | null = null,
  maxSemanticFiles?: number,
): Promise<ReviewReport> {
  const files = iterFiles(sourceRoot);
  const cap = maxSemanticFiles ?? MAX_SEMANTIC_FILES;
  const interp = (await findInterpreter(sourceRoot)) ?? 'python';

  const [security, strings, bugs, deps, engine, semantic] = await Promise.all([
    runReviewAgent('security', sourceRoot, interp),
    runReviewAgent('strings', sourceRoot, interp),
    runReviewAgent('bugs', sourceRoot, interp),
    runReviewAgent('deps', sourceRoot, interp),
    engineReviewers(sourceRoot),
    semanticReview(sourceRoot, provider, files, cap),
  ]);

  const findings = dedupe([...security, ...strings, ...bugs, ...deps, ...engine.findings, ...semantic.findings]);
  const suppressed = suppressFindings(findings);
  const kept = suppressed.kept;

  for (const f of kept) (f as Finding & { risk?: unknown }).risk = riskOf(f);
  const RANK: Record<string, number> = { blocker: 0, major: 1, minor: 2 };
  kept.sort((a, b) => {
    const ra = RANK[a.severity] ?? 3;
    const rb = RANK[b.severity] ?? 3;
    if (ra !== rb) return ra - rb;
    return (riskOf(b).score) - (riskOf(a).score);
  });

  const counts: Record<string, number> = {};
  for (const f of kept) {
    const agent = (f as Finding & { agent?: string }).agent ?? f.check;
    counts[agent] = (counts[agent] ?? 0) + 1;
  }

  return {
    findings: kept,
    dropped: suppressed.dropped.length,
    files: files.length,
    agents: counts,
    engineReviewers: engine.ran,
    semantic: semantic.usage,
  };
}

// ------------------------------------------------------------- repair pass

/** The deterministic fleet's findings — the verify gate's checks. */
async function fleetSnapshot(sourceRoot: string, interp: string): Promise<Finding[]> {
  const [security, strings, bugs, deps, engine] = await Promise.all([
    runReviewAgent('security', sourceRoot, interp),
    runReviewAgent('strings', sourceRoot, interp),
    runReviewAgent('bugs', sourceRoot, interp),
    runReviewAgent('deps', sourceRoot, interp),
    engineReviewers(sourceRoot),
  ]);
  return dedupe([...security, ...strings, ...bugs, ...deps, ...engine.findings]);
}

/** The verify gate for a review repair: re-run the fleet, keep the patch
 * only if the target finding is gone and nothing new appeared. */
async function verifyAgainstFleet(
  sourceRoot: string,
  baselineFps: Set<string>,
  target: Finding,
  interp: string,
): Promise<{ outcome: 'committed' | 'regressed' | 'ineffective'; collateral: string[] }> {
  const after = await fleetSnapshot(sourceRoot, interp);
  const cleared = !after.some(
    (f) => f.file === target.file && f.line === target.line && f.code === target.code,
  );
  const collateral = after.filter((f) => !baselineFps.has(f.fingerprint));
  if (cleared && collateral.length === 0) return { outcome: 'committed', collateral: [] };
  if (cleared) {
    return {
      outcome: 'regressed',
      collateral: collateral.map((f) => `${f.check}: ${f.summary}`),
    };
  }
  return { outcome: 'ineffective', collateral: [] };
}

export interface RepairState extends RunState {
  remaining: Finding[];
  actionable: Finding[];
}

/** Run the fleet, then heal what it can. Returns a loop-shaped state dict
 * (attempts + findings) that `summarise`/`exitCodeFor` already know how to
 * report. `dry` surveys patchability and writes nothing. */
export async function repairReview(
  sourceRoot: string,
  dry = false,
  statePath?: string,
): Promise<RepairState> {
  const report = await runReview(sourceRoot, null);
  const ledger = new Ledger(statePath ?? ledgerPathFor(sourceRoot));
  const attempts: import('./types.js').Attempt[] = [];
  const interp = (await findInterpreter(sourceRoot)) ?? 'python';
  const baseline = await fleetSnapshot(sourceRoot, interp);
  const baselineFps = new Set(baseline.map((f) => f.fingerprint));

  // The work queue is the report's findings, worst-first — refreshed from
  // the fleet after every patch, exactly as the loop refreshes its
  // findings after every verify. An earlier patch can shift lines (a fix
  // above the finding moves it down), and a stale anchor would make the
  // next rule read the wrong line; new findings must also enter the queue.
  const queue: Finding[] = [...report.findings];
  const attempted = new Set<string>(); // (file, line, code) anchors already processed
  const RANK: Record<string, number> = { blocker: 0, major: 1, minor: 2 };

  const reorder = () => {
    queue.sort((a, b) => {
      const ra = RANK[a.severity] ?? 3;
      const rb = RANK[b.severity] ?? 3;
      if (ra !== rb) return ra - rb;
      return riskOf(b).score - riskOf(a).score;
    });
  };
  reorder();

  while (queue.length) {
    const f = queue.shift()!;
    const anchor = `${f.file}|${f.line}|${f.code}`;
    const agent = (f as Finding & { agent?: string }).agent;
    if (attempted.has(anchor) || agent === 'semantic') {
      continue; // semantic findings are reported, never auto-applied
    }
    attempted.add(anchor);

    if (dry) {
      const candidates = await proposePatches(f, sourceRoot);
      (f as Finding & { dryStatus?: string }).dryStatus = candidates.length ? 'patchable' : 'none';
      continue;
    }

    const candidates = await proposePatches(f, sourceRoot);
    const now = () => new Date().toISOString();
    if (!candidates.length || !ledger.prioritise(f.fingerprint, candidates).length) {
      const reason = !candidates.length ? 'no mechanical rule' : 'no untried candidate';
      const rationale = `${reason} for ${f.code ?? f.check}: ${f.summary}`;
      const nonePatch: Patch = {
        id: 'none', file: '', find: '', replace: '', rationale, scope: 'local',
      };
      // A quarantine is a ledger record, exactly like the loop's: the next
      // run must know the finding was already surfaced and its candidates
      // exhausted instead of rediscovering the dead end.
      ledger.record({
        fingerprint: f.fingerprint, patch: nonePatch, outcome: 'unverifiable',
        at: now(), collateral: [], provider: false,
      });
      attempts.push({
        fingerprint: f.fingerprint, patch: nonePatch, outcome: 'unverifiable',
        at: now(), collateral: [], provider: false,
      });
      continue;
    }

    const patch = ledger.prioritise(f.fingerprint, candidates)[0];
    const restore = applyEdits([patch, ...(patch.also ?? [])], sourceRoot);
    let outcome: import('./types.js').Outcome;
    let collateral: string[];
    try {
      const v = await verifyAgainstFleet(sourceRoot, baselineFps, f, interp);
      outcome = v.outcome;
      collateral = v.collateral;
    } catch (err) {
      outcome = 'unverifiable';
      collateral = [(err as Error).message];
    }
    if (outcome !== 'committed') restore();
    ledger.record({
      fingerprint: f.fingerprint, patch, outcome,
      at: now(), collateral, provider: false,
    });
    attempts.push({
      fingerprint: f.fingerprint, patch, outcome,
      at: now(), collateral, provider: false,
    });

    // Refresh the queue from reality: drop anchors an earlier patch moved
    // or cleared, add findings that newly appeared.
    const fresh = await fleetSnapshot(sourceRoot, interp);
    const freshAnchors = new Set(fresh.map((x) => `${x.file}|${x.line}|${x.code}`));
    for (let i = queue.length - 1; i >= 0; i--) {
      const q = queue[i];
      if (!freshAnchors.has(`${q.file}|${q.line}|${q.code}`)) queue.splice(i, 1);
    }
    for (const x of fresh) {
      if (!attempted.has(`${x.file}|${x.line}|${x.code}`)) queue.push(x);
    }
    reorder();
  }

  // What remains is the fleet's current truth, not the original survey —
  // the same semantics as the loop's final findings after its last verify.
  // In dry mode nothing changed, and the report must carry the per-finding
  // patchability stamps the survey computed.
  const remaining = dry ? report.findings : await fleetSnapshot(sourceRoot, interp);
  const quarantineFps = new Set(
    attempts.filter((a) => a.outcome === 'unverifiable' && a.patch.id === 'none')
      .map((a) => a.fingerprint),
  );
  const actionable = remaining.filter((x) => !quarantineFps.has(x.fingerprint));
  return {
    id: randomUUID().slice(0, 8),
    status: dry || actionable.length === 0 ? 'converged' : 'exhausted',
    iteration: attempts.length,
    attempts,
    findings: remaining,
    // No test runner here by design: the verify gate for a review repair
    // proves the defect class is gone, not that behavior is unchanged —
    // the report says so, the way noTests does for a testless suite.
    config: {
      sourceRoot,
      checks: [],
      budget: 0,
      maxIterations: 0,
      dryRun: dry,
      allowShared: false,
    },
    startedAt: new Date().toISOString(),
    remaining,
    actionable,
  };
}
