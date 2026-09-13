import { spawn } from 'node:child_process';
import type { CheckDef, CheckResult } from './types.js';
import { parseTsc, parseTap, parseLines, parseSpec, parseStrict, parseRust, parseRadon } from './parsers.js';

/**
 * Does the suite contain a check that actually runs the repo's tests?
 *
 * The verify gate's strength depends on the answer: a suite of only
 * typecheck/lint checks can prove "no static errors", not "the behavior
 * is right". When there is no test runner, the loop says so instead of
 * claiming full proof — the certification and the report both qualify
 * what "clean" means.
 */
const TEST_RUNNER_RE =
  /\b(npm test|npm run test|pytest|go test|cargo test|vitest|jest|mocha|node --test|tsx --test|deno test)\b/i;

export function hasTestRunner(checks: CheckDef[]): boolean {
  return checks.some(
    (c) => c.name === 'test' || c.name.endsWith(':test') || TEST_RUNNER_RE.test(c.command),
  );
}

/**
 * ANSI CSI color sequences — CI hosts force tool color (`CARGO_TERM_COLOR=
 * always` is set by rustup actions, and many check scripts default to color
 * when a terminal is detected). A colored diagnostic has escape codes before
 * the `warning:`/`-->`/`panicked at` anchors, so every parser would miss it:
 *
 *   \x1b[1m\x1b[93mwarning\x1b[0m\x1b[1m: unused import: `std::fmt`\x1b[0m
 *    \x1b[1m\x1b[96m--> \x1b[0msrc/lib.rs:1:5
 *
 * Output is sanitized at this one funnel, so every parser sees plain text.
 * (The stripped form is also what the report displays.)
 */
const ANSI_RE = /\x1B\[[0-9;?]*[ -/]*[@-~]/g;

function stripAnsi(s: string): string {
  return s.replace(ANSI_RE, '');
}

/**
 * Run one check command and turn its output into findings.
 *
 * Checks run with cwd = source root, shell-resolved, so `npm run typecheck`
 * finds the repo's own toolchain. A non-zero exit with no parseable finding
 * is a *crash*, not a defect: the loop reports it and refuses to heal it,
 * because a repair loop that "heals" a broken harness is a repair loop that
 * rewrites working code because its own plumbing failed.
 */
export function runCheck(
  def: CheckDef,
  cwd: string,
  timeoutMs = def.timeoutMs ?? 120_000,
): Promise<CheckResult> {
  return new Promise((resolvePromise) => {
    const started = Date.now();
    let output = '';
    let killed = false;

    // Checks are external commands and must behave as if a scheduler ran
    // them — never as a nested child of whatever harness Kintsugi itself is
    // running under. Without this, a `node --test` parent sets
    // NODE_TEST_CONTEXT and the repo's own `npm test` silently skips its
    // files ("recursively within a test file"), exiting 0 with no results.
    const env = { ...process.env };
    delete env.NODE_TEST_CONTEXT;
    const child = spawn(def.command, { cwd, shell: true, windowsHide: true, env });
    const timer = setTimeout(() => {
      killed = true;
      child.kill();
    }, timeoutMs);

    child.stdout.on('data', (d) => { output += stripAnsi(String(d)); });
    child.stderr.on('data', (d) => { output += stripAnsi(String(d)); });

    child.on('error', (err) => {
      clearTimeout(timer);
      resolvePromise({
        check: def.name,
        findings: [],
        exitCode: -1,
        durationMs: Date.now() - started,
        crashed: true,
        output: `failed to start: ${err.message}`,
      });
    });

    child.on('close', (code) => {
      clearTimeout(timer);
      const durationMs = Date.now() - started;
      // Exit 0 means the check passed — its output may still *look* like
      // findings (a version check that prints "version: ok"), but a passing
      // check contributes no findings by definition. Except when the check
      // declares parseOnExit0 (analysis tools like radon always exit 0 —
      // their findings live in the text, not the status).
      // pytest exits 5 with "no tests ran" for an empty suite — that is a
      // clean state, not a defect and not a broken harness, and it must not
      // block the verify gate (test generation exists precisely to give a
      // testless repo its first tests).
      const emptySuite = /no tests ran/i.test(output);
      // Crash means *no typed output at all* — a broken harness. Exit non-zero
      // with parseable findings is a defect, even when the filter below drops
      // every one of them (another check owns that defect class).
      const parsed = emptySuite || (code === 0 && !def.parseOnExit0)
        ? []
        : parseWithFallback(def, output, cwd);
      // A check owns its defect class: tsc-based lint only keeps the codes
      // it was configured for, so the same type error is not reported twice
      // by two checks and repaired (or quarantined) twice. A configured
      // severity overrides the parser's default — the config says what a
      // check means.
      const findings = (def.filterCodes?.length
        ? parsed.filter((f) => def.filterCodes!.includes(f.code ?? ''))
        : parsed)
        .map((f) => (def.severity ? { ...f, severity: def.severity } : f));
      resolvePromise({
        check: def.name,
        findings,
        exitCode: killed ? -2 : (code ?? -1),
        durationMs,
        crashed: killed || (!emptySuite && code !== 0 && parsed.length === 0),
        output,
      });
    });
  });
}

function parse(def: CheckDef, output: string, cwd: string) {
  switch (def.parser) {
    case 'tsc': return parseTsc(output, cwd, def.name);
    case 'tap': return parseTap(output, cwd, def.name);
    case 'lines': return parseLines(output, cwd, def.name);
    case 'strict': return parseStrict(output, cwd, def.name);
    case 'rust': return parseRust(output, cwd, def.name);
    case 'radon': return parseRadon(output, cwd, def.name);
    default: return [];
  }
}

/**
 * A check that exits non-zero must still speak in typed findings. A repo
 * whose `npm test` runs `tsx --test` without a reporter emits *spec*
 * output (✔/✖) when piped on newer Node — indistinguishable from a crash
 * to a TAP-only parser. If the declared parser yields nothing but the
 * output is clearly spec-shaped, parse it as spec: a failing test is a
 * defect, never a broken harness.
 */
function parseWithFallback(def: CheckDef, output: string, cwd: string) {
  const parsed = parse(def, output, cwd);
  if (parsed.length === 0 && /^[✔✖ℹ]/m.test(output)) {
    return parseSpec(output, cwd, def.name);
  }
  return parsed;
}
