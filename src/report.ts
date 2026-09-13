import type { Attempt, Finding, RunState } from './types.js';
import { hasTestRunner } from './checks.js';
import { relative, resolve } from 'node:path';

/** How a remaining finding fared: was there a repair, and did it ship? */
export type FindingRepairStatus =
  | 'applied'      // fixed and verified (should not appear in remaining findings)
  | 'proposed'     // dry run: a mechanical repair exists, nothing applied
  | 'escalated'    // a repair exists but touches a shared file — a human decision
  | 'attempted'    // tried and disproved by the checks (ineffective / regressed / rejected)
  | 'none';        // no mechanical repair exists — quarantined for a human

/**
 * The final report. Distinct buckets, each with a reason to exist:
 *
 *   committed   — applied, verified, kept. The work.
 *   reverted    — tried and disproved by the checks (ineffective, regressed).
 *   escalated   — a real patch existed but touched a shared file, so it was
 *                 reported instead of applied. A decision, not a failure.
 *   rejected    — the critic agents voted it down before it was ever applied.
 *   quarantined — no candidate patch exists at all; surfaced for a human.
 */
export interface Summary {
  runId: string;
  status: string;
  iterations: number;
  committed: Attempt[];
  reverted: Attempt[];
  escalated: Attempt[];
  rejected: Attempt[];
  quarantined: Attempt[];
  findingsRemaining: number;
  actionableRemaining: number;
  /** Everything still wrong after the run, with its repair status. */
  findings: Array<Finding & { repair: FindingRepairStatus }>;
  /**
   * The suite has no test runner — the verify gate could only prove
   * typecheck/lint, not behavior. Machine consumers (CI, the GitHub
   * Action) must know the proof is reduced-strength, so "clean" is
   * never misread as "tests pass".
   */
  noTests: boolean;
}

export function summarise(state: RunState, actionableRemaining: Finding[]): Summary {
  const attempts = state.attempts;
  const committed = attempts.filter((a) => a.outcome === 'committed');
  const reverted = attempts.filter((a) => a.outcome === 'ineffective' || a.outcome === 'regressed');
  const unverifiable = attempts.filter((a) => a.outcome === 'unverifiable');
  const quarantined = unverifiable.filter((a) => a.patch.id === 'none');
  const withPatch = unverifiable.filter((a) => a.patch.id !== 'none');
  const escalated = withPatch.filter((a) => a.patch.scope === 'shared');
  const rejected = withPatch.filter((a) => a.patch.scope !== 'shared');

  // A finding that survives to the report answers "was there a repair?" from
  // the attempt ledger (live runs) or from the dry survey's stamp.
  const repairByFingerprint = new Map<string, FindingRepairStatus>();
  for (const a of committed) repairByFingerprint.set(a.fingerprint, 'applied');
  for (const a of reverted) repairByFingerprint.set(a.fingerprint, 'attempted');
  for (const a of rejected) repairByFingerprint.set(a.fingerprint, 'attempted');
  for (const a of escalated) repairByFingerprint.set(a.fingerprint, 'escalated');
  for (const a of quarantined) repairByFingerprint.set(a.fingerprint, 'none');

  return {
    runId: state.id,
    status: state.status,
    iterations: state.iteration,
    committed,
    reverted,
    escalated,
    rejected,
    quarantined,
    findingsRemaining: state.findings.length,
    actionableRemaining: actionableRemaining.length,
    noTests: !hasTestRunner(state.config.checks),
    findings: state.findings.map((f) => {
      // The dry survey's vocabulary differs from the report's: it says
      // `patchable`, the report says `proposed` (nothing was applied).
      const dry: FindingRepairStatus | undefined =
        f.dryStatus === 'patchable' ? 'proposed' : f.dryStatus;
      return {
        ...f,
        repair: dry ?? repairByFingerprint.get(f.fingerprint) ?? 'none',
      };
    }),
  };
}

export function summaryLines(s: Summary, sourceRoot: string): string[] {
  const rel = (f: string) => relative(resolve(sourceRoot), resolve(f)).replace(/\\/g, '/');
  const lines: string[] = [];

  lines.push(`${s.status.toUpperCase()} after ${s.iterations} iteration(s)`);
  lines.push(`${s.committed.length} committed · ${s.reverted.length} reverted · ` +
    `${s.escalated.length} escalated · ${s.rejected.length} rejected · ${s.quarantined.length} quarantined`);
  lines.push(`${s.actionableRemaining} actionable finding(s) remaining`);
  if (s.noTests) {
    lines.push('⚠ no test runner in the suite — verify gate proved typecheck/lint only, not behavior');
  }

  for (const a of s.committed) {
    lines.push(`✓ ${a.patch.rationale}${a.patch.file ? `  (${rel(a.patch.file)})` : ''}`);
  }
  for (const a of s.escalated) {
    lines.push(`↥ ESCALATED ${a.patch.rationale}  (${rel(a.patch.file)})`);
  }
  for (const a of s.quarantined) {
    lines.push(`? ${a.patch.rationale}`);
  }
  return lines;
}

export function reportJson(s: Summary, sourceRoot: string) {
  const rel = (f: string) => relative(resolve(sourceRoot), resolve(f)).replace(/\\/g, '/');
  const finding = (f: Finding) => ({
    check: f.check,
    severity: f.severity,
    summary: f.summary,
    file: f.file ? rel(f.file) : undefined,
    line: f.line,
    code: f.code,
    repair: (f as Finding & { repair?: FindingRepairStatus }).repair ?? 'none',
  });
  return {
    runId: s.runId,
    status: s.status,
    iterations: s.iterations,
    committed: s.committed.map((a) => ({ rationale: a.patch.rationale, file: rel(a.patch.file) })),
    reverted: s.reverted.map((a) => ({ outcome: a.outcome, rationale: a.patch.rationale, file: rel(a.patch.file) })),
    escalated: s.escalated.map((a) => ({ rationale: a.patch.rationale, file: rel(a.patch.file) })),
    quarantined: s.quarantined.map((a) => ({ finding: a.fingerprint })),
    findings: s.findings.map(finding),
    findingsRemaining: s.findingsRemaining,
    actionableRemaining: s.actionableRemaining,
    noTests: s.noTests,
  };
}

/** 0 when nothing actionable remains (or only quarantined, with --quarantined-ok). */
export function exitCodeFor(s: Summary, quarantinedOk: boolean): number {
  if (s.findingsRemaining === 0) return 0;
  if (quarantinedOk && s.actionableRemaining === 0) return 0;
  return 1;
}

// ------------------------------------------------------------- review fleet

// The review report — CodeGuardian's review-only output, rebuilt on the
// engine's report conventions. `--review` writes nothing to the repo; the
// report is the entire deliverable.

const relPath = (sourceRoot: string, f: string) =>
  relative(resolve(sourceRoot), resolve(f)).replace(/\\/g, '/');

const esc = (s: string) =>
  s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

interface ReviewReportLike {
  findings: Array<Finding & { agent?: string; risk?: { level?: string }; suggestion?: string; repair?: string }>;
  dropped: number;
  files: number;
  agents: Record<string, number>;
  engineReviewers: string[];
  semantic: { skipped?: boolean; files?: number; tokens?: number; cost?: number };
}

/** Machine-readable review report: every finding with its file, line,
 * code, severity, reviewer, message and risk score. */
export function reviewJson(report: ReviewReportLike, sourceRoot: string) {
  const findings = report.findings.map((f) => {
    const entry: Record<string, unknown> = {
      file: relPath(sourceRoot, f.file ?? ''),
      line: f.line,
      code: f.code,
      severity: f.severity,
      agent: f.agent ?? f.check,
      message: (f.evidence.message ?? '') as string,
      risk: f.risk?.level ?? '',
    };
    if (f.repair) entry.repair = f.repair;
    if (f.suggestion) entry.suggestion = f.suggestion;
    return entry;
  });
  return {
    files: report.files,
    findings,
    count: findings.length,
    byAgent: report.agents,
    engineReviewers: report.engineReviewers,
    semantic: report.semantic,
  };
}

/** Human review report — findings grouped blocker → major → minor, each
 * with its file:line anchor, reviewer, risk level, and the offending
 * line, so a human (or the repair loop's planner) can act on it. */
export function reviewMarkdown(report: ReviewReportLike, sourceRoot: string): string {
  const out: string[] = [];
  out.push('# Kintsugi review fleet');
  out.push('');
  const findings = report.findings;
  const counts = Object.entries(report.agents).sort(([a], [b]) => (a < b ? -1 : 1))
    .map(([a, c]) => `${a} ${c}`).join(', ');
  let head = `${report.files} file(s) reviewed · ${findings.length} finding(s)`;
  if (counts) head += ` · ${counts}`;
  out.push(head);
  const sem = report.semantic;
  if (sem.skipped) {
    out.push('Semantic reviewer: skipped — no model configured (set ANTHROPIC_API_KEY)');
  } else if (sem.files) {
    out.push(`Semantic reviewer: ${sem.files} file(s) · ${sem.tokens ?? 0} tokens · $${(sem.cost ?? 0).toFixed(3)}`);
  }
  if (report.dropped) {
    out.push(`Suppressed: ${report.dropped} finding(s) — generated code, style in tests, or domain complexity`);
  }
  out.push('');

  const groups: Record<string, Array<Finding & { agent?: string; risk?: { level?: string }; suggestion?: string }>> = {};
  for (const f of findings) (groups[f.severity] ??= []).push(f);
  for (const sev of ['blocker', 'major', 'minor']) {
    const group = groups[sev] ?? [];
    if (!group.length) continue;
    out.push(`## ${sev.toUpperCase()} (${group.length})`);
    for (const f of group) {
      const rel = relPath(sourceRoot, f.file ?? '');
      const code = f.code ?? '';
      const message = (f.evidence.message ?? '') as string;
      const agent = f.agent ?? f.check;
      const risk = f.risk?.level ?? '';
      out.push(`\n- **${code}** \`${rel}:${f.line}\` — ${message} [${agent} · ${risk}]`);
      const snippet = f.evidence.snippet as string | undefined;
      if (snippet) out.push(`  \`\`\`\n  ${snippet}\n  \`\`\``);
      if (f.suggestion) out.push(`  → ${f.suggestion}`);
    }
  }
  if (!findings.length) out.push('No findings — the fleet is quiet.');
  out.push('');
  return out.join('\n');
}

/** Self-contained HTML report (no external assets) — the CodeGuardian
 * report.html shape, rebuilt for the fleet. Escaped throughout. */
export function reviewHtml(report: ReviewReportLike, sourceRoot: string): string {
  const findings = report.findings;
  const rows: string[] = [];
  for (const f of findings) {
    const rel = esc(relPath(sourceRoot, f.file ?? ''));
    const code = esc(f.code ?? '');
    const message = esc((f.evidence.message ?? '') as string);
    const snippet = esc((f.evidence.snippet ?? '') as string);
    const agent = esc(f.agent ?? f.check ?? '');
    const risk = esc(f.risk?.level ?? '');
    const suggestion = esc(f.suggestion ?? '');
    const sev = esc(f.severity);
    rows.push(
      `<tr class="${sev}"><td><span class="sev">${sev}</span></td>` +
      `<td><code>${code}</code></td>` +
      `<td><code>${rel}:${f.line}</code></td>` +
      `<td>${message}</td>` +
      `<td>${agent}</td><td>${risk}</td></tr>`,
    );
    if (snippet) {
      rows.push(`<tr class="${sev} snippet"><td></td><td colspan="5"><pre>${snippet}</pre></td></tr>`);
    }
    if (suggestion) {
      rows.push(`<tr class="${sev} suggestion"><td></td><td colspan="5">→ ${suggestion}</td></tr>`);
    }
  }
  const counts = Object.entries(report.agents).sort(([a], [b]) => (a < b ? -1 : 1))
    .map(([a, c]) => `<span class="agent">${esc(a)}: ${c}</span>`).join('');
  const sem = report.semantic;
  let semLine: string;
  if (sem.skipped) semLine = 'Semantic reviewer skipped (no model configured)';
  else if (sem.files) semLine = `Semantic reviewer: ${sem.files} file(s), ${sem.tokens ?? 0} tokens, $${(sem.cost ?? 0).toFixed(3)}`;
  else semLine = 'Semantic reviewer: not run';
  return (
    '<!DOCTYPE html><html><head><meta charset="utf-8">' +
    '<title>Kintsugi review</title><style>' +
    'body{font-family:system-ui,sans-serif;margin:2rem;color:#1a1a1a}' +
    'h1{font-size:1.4rem}.agent{margin-right:1rem;font-size:.85rem;color:#555}' +
    'table{border-collapse:collapse;width:100%;margin-top:1rem}' +
    'td,th{border:1px solid #ddd;padding:.4rem .6rem;font-size:.9rem;' +
    'vertical-align:top;text-align:left}' +
    'pre{white-space:pre-wrap;margin:0;font-size:.8rem;color:#444}' +
    '.blocker .sev{color:#c00;font-weight:700}.major .sev{color:#d2691e;' +
    'font-weight:700}.minor .sev{color:#888}' +
    'tr.snippet td{background:#f7f7f7}.tr.suggestion td{color:#333}' +
    '</style></head><body>' +
    `<h1>Kintsugi review fleet</h1>` +
    `<p>${report.files} file(s) reviewed · ${findings.length} finding(s) · ${counts}</p>` +
    `<p>${semLine}</p>` +
    `<table><thead><tr><th>Severity</th><th>Code</th><th>Location</th>` +
    '<th>Message</th><th>Reviewer</th><th>Risk</th></tr></thead><tbody>' +
    rows.join('') +
    '</tbody></table></body></html>'
  );
}
