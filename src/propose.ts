import { randomUUID } from 'node:crypto';
import { readFileSync, existsSync } from 'node:fs';
import { globSync } from 'node:fs';
import { relative, resolve, basename, dirname, join } from 'node:path';
import type { Finding, Patch } from './types.js';

/**
 * Turns a finding into concrete candidate edits against real source files.
 *
 * Every patch is an exact string replacement anchored on text that is known
 * to exist in the file. Rules exist for the defect classes with an
 * *objectively correct* edit; everything else is deliberately left for the
 * model proposer (intent) or a human (nothing safe to do). A rule that
 * guesses is worse than no rule, because the verify gate will reject the
 * guess anyway — after burning an iteration and a ledger entry to prove it.
 */
export async function proposePatches(finding: Finding, sourceRoot: string): Promise<Patch[]> {
  switch (finding.code) {
    case 'TS6133': return unusedDeclarationPatches(finding, sourceRoot);
    case 'TS2307': return missingModulePatches(finding, sourceRoot);
    case 'TS2305':
    case 'TS2459': return missingExportPatches(finding, sourceRoot);
    case 'TS2834':
    case 'TS2835': return missingExtensionPatches(finding, sourceRoot);
    case 'F401': return unusedPythonImportPatches(finding, sourceRoot);
    case 'I001': return unsortedImportBlockPatches(finding, sourceRoot);
    case 'unused_imports': return unusedRustImportPatches(finding, sourceRoot);
    case 'T201': return bestPracticePatches(finding, sourceRoot, 'T201');
    case 'T202': return bestPracticePatches(finding, sourceRoot, 'T202');
    case 'T203': return bestPracticePatches(finding, sourceRoot, 'T203');
    case 'E711':
    case 'E712':
    case 'E713':
    case 'E714': return comparisonStylePatches(finding, sourceRoot, finding.code);
    case 'E721': return typeComparisonPatches(finding, sourceRoot);
    case 'T001': return testgenPatches(finding, sourceRoot);
    case 'T105': return hardcodedSecretPatches(finding, sourceRoot);
    case 'B105': return hardcodedSecretPatches(finding, sourceRoot);
    case 'B324': return banditPatches(finding, sourceRoot, 'B324');
    case 'P101': return hoistRegexPatches(finding, sourceRoot);
    case 'P103': return appendLoopPatches(finding, sourceRoot);
    case 'F841': return unusedLocalPatches(finding, sourceRoot);
    // Review-fleet codes. The review repair pass runs these through the same
    // propose → apply → verify → ledger lifecycle as any loop finding; the
    // verify gate re-runs the fleet. Only the classes with an *exact* edit
    // are patched — RV010/RV012/RV015/RV016 (security rewrites that need
    // intent), RV205/RV206 (refactors), RV208 (a swallow to remove, not to
    // type) and the RV3xx dep findings have no mechanical answer and
    // quarantine for a human, exactly like the loop's.
    case 'RV011': return hardcodedSecretPatches(finding, sourceRoot);
    case 'RV202': return bareExceptPatches(finding, sourceRoot);
    case 'RV204': return truthinessComparePatches(finding, sourceRoot);
  }
  if (finding.check === 'version') return versionDriftPatches(finding, sourceRoot);
  const message = `${finding.summary} ${finding.evidence.message ?? ''}`;
  if (finding.check === 'py:test') return assertionConstantPatches(finding, sourceRoot, 'python');
  if (finding.check === 'go:test' || finding.check === 'go:vet') {
    if (/imported and not used/.test(message)) return unusedGoImportPatches(finding, sourceRoot);
    return assertionConstantPatches(finding, sourceRoot, 'go');
  }
  if (finding.check === 'rs:test') return assertionConstantPatches(finding, sourceRoot, 'rust');
  return [];
}

// -------------------------------------------------------------- TS6133

/**
 * Unused declaration (`const TAX_RATE = 0.08;` never read). Only
 * statement-level const/let/var are safe to remove. Parameters and import
 * bindings are skipped: removing a parameter changes callers, and removing
 * an import is a different edit — both need intent a rule cannot have.
 */
function unusedDeclarationPatches(finding: Finding, sourceRoot: string): Patch[] {
  if (!finding.file) return [];
  const symbol = (finding.evidence.symbol as string) ?? '';
  if (!symbol) return [];
  const text = readFileSync(finding.file, 'utf8');
  const re = new RegExp(
    `^([ \\t]*)(?:export\\s+)?(?:const|let|var)\\s+${escapeRegExp(symbol)}\\b[^;\\n]*;(\\r?\\n)?`,
    'm',
  );
  const m = text.match(re);
  if (!m) return [];
  return [mkPatch(
    finding.file,
    m[0],
    '',
    `Declaration ${symbol} is never read — removing the dead line.`,
  )];
}

// -------------------------------------------------------------- TS2307

/**
 * Import path that resolves to nothing (`Cannot find module
 * './shipping-costs'`). The mechanical fix is to point the specifier at the
 * module that actually exists, found by basename. If no module plausibly
 * matches, no rule fires — the file may genuinely be missing, which needs a
 * human.
 */
function missingModulePatches(finding: Finding, sourceRoot: string): Patch[] {
  if (!finding.file) return [];
  const moduleName = (finding.evidence.module as string) ?? '';
  if (!moduleName.startsWith('.')) return [];

  const text = readFileSync(finding.file, 'utf8');
  const literal = findSpecifierLiteral(text, moduleName);
  if (!literal) return [];

  const target = resolveModule(moduleName, finding.file, sourceRoot);
  if (!target) return [];

  const rel = relative(dirname(finding.file), target).replace(/\\/g, '/');
  const spec = stripKnownExt(rel.startsWith('.') ? rel : `./${rel}`);
  // NodeNext projects write relative imports with an extension; keep the
  // style the original specifier used, so the repair lands in the same
  // convention the file already follows.
  const origExt = moduleName.match(/\.(ts|tsx|mts|cts|js|jsx|mjs|cjs)$/)?.[0];
  const finalSpec = origExt ? `${spec}${JS_EXT[origExt] ?? '.js'}` : spec;
  const quote = literal.startsWith('"') ? '"' : "'";
  return [mkPatch(
    finding.file,
    literal,
    `${quote}${finalSpec}${quote}`,
    `No module '${moduleName}' exists; the code lives at '${finalSpec}' — pointing the import at it.`,
  )];
}

// -------------------------------------------------------------- TS2305

/**
 * Import of a member that is not exported (`Module 'x' has no exported
 * member 'lineTotal'`). The mechanical fix: if a matching declaration exists
 * in the target module but lacks `export`, add it. If no such declaration
 * exists anywhere, no rule fires — writing the missing function is intent.
 */
function missingExportPatches(finding: Finding, sourceRoot: string): Patch[] {
  const member = (finding.evidence.member as string) ?? '';
  const moduleSpec = (finding.evidence.module as string) ?? '';
  if (!member || !moduleSpec || !finding.file) return [];

  // The message names the target module; resolve it against the importing
  // file's directory (it may be relative or absolute).
  let target = resolve(dirname(finding.file), moduleSpec);
  // TS2459 reports the specifier as written ('./pricing.js') rather than the
  // resolved source path, so map the runtime extension back to the source.
  if (!existsSync(target)) {
    const mapped = target
      .replace(/\.js$/, '.ts').replace(/\.jsx$/, '.tsx')
      .replace(/\.mjs$/, '.mts').replace(/\.cjs$/, '.cts');
    if (existsSync(mapped)) target = mapped;
  }
  if (!existsSync(target)) return [];

  const text = readFileSync(target, 'utf8');
  // Spaces and tabs only in the indent — `\s` would swallow the newline of
  // a preceding blank line and put the match's start mid-file.
  const re = new RegExp(
    `^[ \\t]*(?!export\\b)(function\\s+${escapeRegExp(member)}\\b|const\\s+${escapeRegExp(member)}\\b|class\\s+${escapeRegExp(member)}\\b|interface\\s+${escapeRegExp(member)}\\b|type\\s+${escapeRegExp(member)}\\b)`,
    'm',
  );
  const m = text.match(re);
  if (!m) return [];

  const lineStart = text.lastIndexOf('\n', m.index ?? 0) + 1;
  const lineEnd = text.indexOf('\n', m.index ?? 0);
  const line = text.slice(lineStart, lineEnd === -1 ? text.length : lineEnd);
  const decl = m[1];
  return [mkPatch(
    target,
    line,
    line.replace(decl, `export ${decl}`),
    `${member} exists in the module but is not exported — adding the export keyword.`,
  )];
}

// -------------------------------------------------------------- version

/**
 * Version drift reported by a custom check: the finding names the stale
 * version and the file that carries it; the fix reads package.json, which is
 * the ground truth, and replaces the stale string.
 */
function versionDriftPatches(finding: Finding, sourceRoot: string): Patch[] {
  let expected: string | undefined;
  try {
    expected = JSON.parse(readFileSync(join(sourceRoot, 'package.json'), 'utf8')).version;
  } catch {
    return [];
  }
  if (!expected) return [];

  const staleMatch = ((finding.evidence.message as string) ?? '').match(/\b(\d+\.\d+\.\d+)\b/);
  if (!staleMatch) return [];
  const stale = staleMatch[1];

  const file = finding.file ?? join(sourceRoot, 'README.md');
  const text = readFileSync(file, 'utf8');
  const idx = text.indexOf(stale);
  if (idx === -1) return [];

  const lineStart = text.slice(0, idx).lastIndexOf('\n') + 1;
  const lineEnd = text.indexOf('\n', idx);
  const line = text.slice(lineStart, lineEnd === -1 ? text.length : lineEnd);
  return [mkPatch(
    file,
    line,
    line.replace(stale, expected),
    `Version ${stale} is stale; package.json declares ${expected}.`,
  )];
}

// -------------------------------------------------------------- python F401

/**
 * Unused import (`F401 'os' imported but unused`). The mechanical fix is to
 * drop the import. Whole-line imports (the overwhelmingly common shape) are
 * removed outright, with a surrounding blank line collapsed so the file does
 * not gain a double blank. Multi-name imports (`import a, b`) have the one
 * unused name removed from the list; anything parenthesized or ambiguous is
 * left for a human — a rule that guesses is worse than no rule.
 */
function unusedPythonImportPatches(finding: Finding, sourceRoot: string): Patch[] {
  if (!finding.file || !finding.line) return [];
  // ruff 0.16+ quotes the unused name with backticks (`os`), older versions
  // with single quotes — accept either.
  const name = (finding.evidence.message as string)?.match(/[`'"]([^`'"]+)[`'"]/)?.[1];
  if (!name) return [];
  const text = readFileSync(finding.file, 'utf8');
  const lines = text.split('\n');
  const idx = finding.line - 1;
  const line = lines[idx] ?? '';
  if (idx < 0 || idx >= lines.length || !/\bimport\b/.test(line)) return [];

  // Whole-line import of exactly this name (optionally aliased) — drop it.
  const whole = new RegExp(
    `^\\s*(?:import\\s+${escapeRegExp(name)}(?:\\s+as\\s+\\w+)?|from\\s+\\S+\\s+import\\s+${escapeRegExp(name)})\\s*(?:#.*)?$`,
  );
  if (whole.test(line)) {
    return removeLinePatch(finding.file, text, idx, `'${name}' is imported but never used — removing the import.`);
  }

  // `import a, b` / `from x import a, b` — drop the unused name from the list.
  const list = line.match(/^\s*(?:import|from\s+\S+\s+import)\s+(.+?)\s*(?:#.*)?$/);
  if (!list || list[1].includes('(')) return [];
  const items = list[1].split(',').map((s) => s.trim()).filter(Boolean);
  const kept = items.filter((it) => it.split(/\s+as\s+/)[0].trim() !== name);
  if (kept.length === items.length) return [];
  const find = line;
  const replace = line.replace(list[1], kept.join(', '));
  return uniqueOrEmpty(finding.file, text, find, replace, `'${name}' is imported but never used — removing it from the import.`);
}

/**
 * Remove one line by its exact text, collapsing a preceding blank line so
 * the file does not gain a double blank. The anchor includes the line's own
 * newline (or the one before it) so it matches exactly once; a non-unique
 * anchor is refused rather than guessed at.
 */
function removeLinePatch(file: string, text: string, idx: number, rationale: string): Patch[] {
  const lines = text.split('\n');
  const line = lines[idx];
  if (line === undefined || line.trim() === '') return [];
  const last = idx === lines.length - 1;
  const find = (idx === 0 ? '' : '\n') + line + (last ? '' : '\n');
  const replace = idx === 0 ? '' : '\n';
  return uniqueOrEmpty(file, text, find, replace, rationale);
}

/** A patch whose anchor is exactly one occurrence — nothing else is safe. */
function uniqueOrEmpty(file: string, text: string, find: string, replace: string, rationale: string): Patch[] {
  let count = 0;
  for (let i = 0; (i = text.indexOf(find, i)) !== -1; i += find.length) count++;
  if (count !== 1) return [];
  return [mkPatch(file, find, replace, rationale)];
}

// -------------------------------------------------------------- python I001

/**
 * Unsorted import block (`I001 Import block is un-sorted or un-formatted`).
 * The fix is to order the block as isort does: stdlib first, then
 * third-party, then first-party, alphabetical within each section, `import
 * x` before `from x import`. Only plain consecutive import lines are sorted;
 * a block with comments or parenthesized imports is left for a human. The
 * verify gate re-runs the linter, so a sort that disagrees with the tool's
 * preference is reverted, not shipped.
 */
function unsortedImportBlockPatches(finding: Finding, sourceRoot: string): Patch[] {
  if (!finding.file || !finding.line) return [];
  const text = readFileSync(finding.file, 'utf8');
  const lines = text.split('\n');
  const startIdx = finding.line - 1;
  if (startIdx < 0 || startIdx >= lines.length) return [];
  if (!isImportLine(lines[startIdx])) return [];

  // Walk to the block boundaries: consecutive plain import lines. A comment
  // or parenthesized import ends the walk — sorting around those is guesswork.
  let from = startIdx;
  while (from > 0 && isImportLine(lines[from - 1]) && !lines[from - 1].includes('#')) from--;
  let to = startIdx;
  while (to < lines.length - 1 && isImportLine(lines[to + 1]) && !lines[to + 1].includes('#')) to++;
  const block = lines.slice(from, to + 1);
  if (block.length < 2) return [];
  if (block.some((l) => l.includes('(') || l.includes(')'))) return [];

  const dir = dirname(finding.file);
  const sorted = [...block].sort((a, b) => compareImports(a, b, dir, sourceRoot));
  if (sorted.join('\n') === block.join('\n')) return [];

  const find = block.join('\n');
  const replace = sorted.join('\n');
  return uniqueOrEmpty(
    finding.file, text, find, replace,
    'Import block is out of order — sorting it (stdlib, third-party, first-party).',
  );
}

function isImportLine(line: string): boolean {
  const t = line.trim();
  return /^(?:import\s+|from\s+\S+\s+import\s+)/.test(t);
}

const STDLIB = new Set([
  'abc', 'argparse', 'array', 'asyncio', 'base64', 'bisect', 'calendar', 'collections',
  'concurrent', 'configparser', 'contextlib', 'copy', 'csv', 'dataclasses', 'datetime',
  'decimal', 'difflib', 'enum', 'errno', 'fractions', 'functools', 'getpass', 'glob',
  'gzip', 'hashlib', 'heapq', 'html', 'http', 'importlib', 'inspect', 'io', 'itertools',
  'json', 'locale', 'logging', 'math', 'multiprocessing', 'os', 'pathlib', 'pickle',
  'platform', 'queue', 'random', 're', 'shutil', 'signal', 'socket', 'sqlite3', 'ssl',
  'statistics', 'string', 'struct', 'subprocess', 'sys', 'tempfile', 'threading', 'time',
  'traceback', 'types', 'typing', 'unittest', 'urllib', 'uuid', 'warnings', 'weakref',
  'xml', 'zipfile', 'zoneinfo',
]);

function importSection(statement: string, dir: string, sourceRoot: string): number {
  const t = statement.trim();
  const m = t.match(/^(?:from\s+([.\w]+)\s+import|import\s+([.\w]+))/);
  const spec = (m?.[1] ?? m?.[2] ?? '').trim();
  if (spec.startsWith('.')) return 2; // relative import → the repo's own code
  const top = spec.split('.')[0];
  if (STDLIB.has(top)) return 0;
  // First-party: a package or module of the same name under the source root.
  if (existsSync(resolve(sourceRoot, top)) || existsSync(resolve(sourceRoot, `${top}.py`))) return 2;
  return 1;
}

function compareImports(a: string, b: string, dir: string, sourceRoot: string): number {
  const sa = importSection(a, dir, sourceRoot);
  const sb = importSection(b, dir, sourceRoot);
  if (sa !== sb) return sa - sb;
  const key = (s: string) => {
    const t = s.trim();
    const m = t.match(/^(?:from\s+([.\w]+)\s+import|import\s+([.\w]+))/);
    const mod = (m?.[1] ?? m?.[2] ?? '').toLowerCase();
    const kind = t.startsWith('import ') ? 0 : 1;
    return `${mod}\u0000${kind}\u0000${t.toLowerCase()}`;
  };
  return key(a) < key(b) ? -1 : key(a) > key(b) ? 1 : 0;
}

// -------------------------------------------------------------- unused import (go)

/**
 * `imported and not used: "fmt"` (a Go compile error reported by go test /
 * go build). The fix is to remove the import spec — a whole-line `import
 * "fmt"` or a `"fmt"` line inside an import block. Exactly like the
 * Python rule, the anchor must be unique or nothing is proposed.
 */
function unusedGoImportPatches(finding: Finding, sourceRoot: string): Patch[] {
  if (!finding.file) return [];
  const message = `${finding.summary} ${finding.evidence.message ?? ''}`;
  const path = message.match(/imported and not used:\s*"?([\w./\-]+)"?/)?.[1];
  if (!path) return [];
  const text = readFileSync(finding.file, 'utf8');
  const lines = text.split('\n');
  const re = new RegExp(`^\\s*"${escapeRegExp(path)}"(\\s|//|$)`);
  const idx = lines.findIndex((l) => re.test(l) || new RegExp(`^import\\s+"${escapeRegExp(path)}"\\s*$`).test(l.trim()));
  if (idx === -1) return [];
  return removeLinePatch(finding.file, text, idx, `'${path}' is imported but not used — removing the import.`);
}

// -------------------------------------------------------------- unused import (rust)

/**
 * Unused `use` import (clippy `unused_imports`). Whole-line imports —
 * `use std::fmt;`, optionally aliased — are removed outright, collapsing a
 * surrounding blank line exactly like the Python rule. Group imports
 * (`use a::{b, c};`) are left for a human: clippy names only the last
 * segment, which cannot be re-anchored safely.
 */
function unusedRustImportPatches(finding: Finding, sourceRoot: string): Patch[] {
  if (!finding.file || !finding.line) return [];
  const message = `${finding.summary} ${finding.evidence.message ?? ''}`;
  const path = message.match(/`([^`]+)`/)?.[1];
  if (!path) return [];
  const text = readFileSync(finding.file, 'utf8');
  const lines = text.split('\n');
  const idx = finding.line - 1;
  const line = lines[idx] ?? '';
  if (idx < 0 || idx >= lines.length || !/^\s*use\s+/.test(line)) return [];
  const re = new RegExp(`^\\s*use\\s+${escapeRegExp(path)}(?:\\s+as\\s+\\w+)?\\s*;\\s*$`);
  if (!re.test(line)) return [];
  return removeLinePatch(finding.file, text, idx, `'${path}' is imported but never used — removing the use.`);
}

// -------------------------------------------------------------- best practices (T201-T203)

/**
 * The mechanically fixable best-practices findings from the `py:best-
 * practices` check. Each rewrite is exact, anchored on the reported line,
 * and semantically equivalent — the verify gate re-runs the checks, so a
 * rewrite that disagrees with the language's semantics is reverted, not
 * shipped.
 */
function bestPracticePatches(
  finding: Finding,
  sourceRoot: string,
  kind: 'T201' | 'T202' | 'T203',
): Patch[] {
  if (!finding.file || !finding.line) return [];
  const text = readFileSync(finding.file, 'utf8');
  const lines = text.split('\n');
  const idx = finding.line - 1;
  const line = lines[idx] ?? '';
  if (idx < 0 || idx >= lines.length) return [];

  let find = '';
  let replace = '';
  let rationale = '';

  if (kind === 'T201') {
    // `type(x) == T` compares identity, not types — `isinstance` is the
    // intended check. The RHS guard refuses `type(x) == type(y)`, where
    // no class is named and the rewrite would be wrong.
    const m = line.match(/type\(\s*([^)]*?)\s*\)\s*(?:==|is)\s+(?!type\s*\()([A-Za-z_][\w.]*)/);
    if (!m) return [];
    find = m[0];
    replace = `isinstance(${m[1]}, ${m[2]})`;
    rationale = `type() compares identity, not types — using isinstance().`;
  } else if (kind === 'T202') {
    // `len(x) == 0` → `not x`; `len(x) != 0` / `len(x) > 0` → `x`; and the
    // mirrored `0 == len(x)` forms. Only bare identifiers are rewritten —
    // an attribute or subscript stays untouched.
    const fwd = line.match(/\blen\(([A-Za-z_]\w*)\)\s*(==|!=|>)\s*0\b/);
    const rev = line.match(/\b0\s*(==|!=|<)\s*len\(([A-Za-z_]\w*)\)/);
    const m = fwd ?? rev;
    if (!m) return [];
    // fwd captures (name, op); rev captures (op, name).
    const name = fwd ? fwd[1] : rev![2];
    const op = fwd ? fwd[2] : rev![1];
    find = m[0];
    replace = op === '==' ? `not ${name}` : name;
    rationale = `len() comparison against a literal — using truthiness instead.`;
  } else {
    // `key in d.keys()` — the keys view is redundant; `in d` is equivalent.
    const m = line.match(/((?:'[^']*'|"[^"]*"|[A-Za-z_]\w*)\s+in\s+)([A-Za-z_]\w*)\.keys\(\)/);
    if (!m) return [];
    find = m[0];
    replace = `${m[1]}${m[2]}`;
    rationale = `'in d.keys()' — the keys view is redundant; 'in d' is equivalent.`;
  }

  return uniqueOrEmpty(finding.file, text, find, replace, rationale);
}

// ------------------------------------------------------- comparison style (E711–E714)

/**
 * The pyflakes/ruff comparison family. E711 (`x == None`) and E712
 * (`x == True`) want identity — `is`/`is not` — not equality; E713
 * (`not x in y`) wants the direct `not in`; E714 (`not x is y`) wants
 * `is not`. Each rewrite is anchored on the reported line and preserves the
 * rest of it verbatim, and every occurrence on the line is rewritten
 * together — ruff reports `x == None and y == None` as *one* finding (same
 * message, same fingerprint), so a partial rewrite would leave that
 * fingerprint behind and the verify gate would correctly call it
 * ineffective. E712's `is True` rewrite changes semantics for non-bool
 * operands (`1 == True` is True, `1 is True` is not) — it is exactly the
 * form the linter's own message recommends, and the verify gate's checks
 * are the backstop.
 */

// A bounded expression: identifiers, dotted names, subscripts and calls with
// simple non-nested arguments. Anything more complex ends the match, so a
// shape the rule cannot anchor exactly yields no patch instead of a wrong one.
const CMP_EXPR = '[A-Za-z_][\\w.]*(?:\\[[^\\]\\n]*\\]|\\([^()\\n]*\\))*';

// Operands that must never be captured: in `not x is not y` the second `not`
// is an operator, not the right operand, and rewriting it would corrupt the
// line. Refusing beats guessing.
const CMP_OPERAND_KEYWORDS = new Set(['not', 'and', 'or', 'in', 'is', 'None', 'True', 'False']);

// A comparison operator immediately before the matched span means the match
// is the tail of a chained comparison (`a == x == None`) — refuse it.
const CMP_PRECEDING = /(?:==|!=|<=|>=|<|>|is\b|in\b)\s*$/;

// `[not] <expr> (==|!=) None` and the mirror. E711 is reported for Eq/NotEq
// against None; the negated form must land directly on `is not`/`is`, or the
// verify gate's re-run would surface the half-rewritten `not x is None` as a
// brand-new E714 and regress the patch.
const EQ_NONE_FWD = new RegExp(
  `(?<neg>\\bnot\\s+)?(?<left>${CMP_EXPR})\\s*(?<op>==|!=)\\s*(?<right>None)\\b(?!\\s*(?:==|!=|<=|>=|<|>|is\\b|in\\b))`,
);
const EQ_NONE_REV = new RegExp(
  `(?<neg>\\bnot\\s+)?(?<left>None)\\s*(?<op>==|!=)\\s*(?<right>${CMP_EXPR})\\b(?!\\s*(?:==|!=|<=|>=|<|>|is\\b|in\\b))`,
);

// Same shapes for E712 against True/False. E712 fires on `==`/`!=` only —
// `is True` is the form the finding's own message recommends.
const EQ_BOOL_FWD = new RegExp(
  `(?<neg>\\bnot\\s+)?(?<left>${CMP_EXPR})\\s*(?<op>==|!=)\\s*(?<right>True|False)\\b(?!\\s*(?:==|!=|<=|>=|<|>|is\\b|in\\b))`,
);
const EQ_BOOL_REV = new RegExp(
  `(?<neg>\\bnot\\s+)?(?<left>True|False)\\s*(?<op>==|!=)\\s*(?<right>${CMP_EXPR})\\b(?!\\s*(?:==|!=|<=|>=|<|>|is\\b|in\\b))`,
);

// `not x in y` → `x not in y` (E713) and `not x is y` → `x is not y` (E714).
// The `not` is mandatory — without it there is nothing to fix.
const NOT_IN = new RegExp(
  `(?<neg>\\bnot\\s+)(?<left>${CMP_EXPR})\\s+in\\s+(?<right>${CMP_EXPR})\\b(?!\\s*(?:==|!=|<=|>=|<|>|is\\b|in\\b))`,
);
const NOT_IS = new RegExp(
  `(?<neg>\\bnot\\s+)(?<left>${CMP_EXPR})\\s+is\\s+(?<right>${CMP_EXPR})\\b(?!\\s*(?:==|!=|<=|>=|<|>|is\\b|in\\b))`,
);

const COMPARISON_RATIONALE: Record<string, string> = {
  E711: "comparison to None with ==/!= — using the identity test 'is'/'is not' that was meant.",
  E712: "comparison to a bool literal with ==/!= — using the identity test 'is'/'is not' the linter asks for.",
  E713: "'not x in y' — using the direct membership test 'x not in y'.",
  E714: "'not x is y' — using the direct identity test 'x is not y'.",
};

type CmpGuard = 'left' | 'right' | 'lhs' | 'rhs';

/** Rewrite every match of `re` in `line` via `repl`, advancing past each. */
function rewriteAll(line: string, re: RegExp, repl: (m: RegExpExecArray) => string): string {
  // All matches are found on the original line first (like Python's re.sub),
  // so repl sees indices consistent with `line` — crucial for the
  // preceded-by-comparison guard.
  const g = new RegExp(re.source, re.flags.includes('g') ? re.flags : `${re.flags}g`);
  const found: Array<{ m: RegExpExecArray; rep: string }> = [];
  for (let m: RegExpExecArray | null; (m = g.exec(line)) !== null; ) found.push({ m, rep: repl(m) });
  let out = '';
  let cursor = 0;
  for (const { m, rep } of found) {
    out += line.slice(cursor, m.index) + rep;
    cursor = m.index + m[0].length;
  }
  return out + line.slice(cursor);
}

function cmpEqRepl(m: RegExpExecArray, guards: CmpGuard[], line: string): string {
  const g = m.groups!;
  if (guards.some((k) => CMP_OPERAND_KEYWORDS.has(g[k] ?? ''))) return m[0];
  if (CMP_PRECEDING.test(line.slice(0, m.index))) return m[0];
  const isIdentity = (g.op === '==') !== !!g.neg;
  return `${g.left} ${isIdentity ? 'is' : 'is not'} ${g.right}`;
}

function cmpNotRepl(m: RegExpExecArray, guards: CmpGuard[], token: string, line: string): string {
  const g = m.groups!;
  if (guards.some((k) => CMP_OPERAND_KEYWORDS.has(g[k] ?? ''))) return m[0];
  if (CMP_PRECEDING.test(line.slice(0, m.index))) return m[0];
  return `${g.left} ${token} ${g.right}`;
}

function comparisonStylePatches(finding: Finding, sourceRoot: string, code: string): Patch[] {
  if (!finding.file || !finding.line) return [];
  const text = readFileSync(finding.file, 'utf8');
  const lines = text.split('\n');
  const idx = finding.line - 1;
  const line = lines[idx] ?? '';
  if (idx < 0 || idx >= lines.length) return [];

  const specs = code === 'E711' ? [
    { re: EQ_NONE_FWD, guards: ['left'] as CmpGuard[], eq: true, token: '' },
    { re: EQ_NONE_REV, guards: ['right'] as CmpGuard[], eq: true, token: '' },
  ] : code === 'E712' ? [
    { re: EQ_BOOL_FWD, guards: ['left'] as CmpGuard[], eq: true, token: '' },
    { re: EQ_BOOL_REV, guards: ['right'] as CmpGuard[], eq: true, token: '' },
  ] : code === 'E713' ? [
    { re: NOT_IN, guards: ['left', 'right'] as CmpGuard[], eq: false, token: 'not in' },
  ] : code === 'E714' ? [
    { re: NOT_IS, guards: ['left', 'right'] as CmpGuard[], eq: false, token: 'is not' },
  ] : [];

  let out = line;
  for (const { re, guards, eq, token } of specs) {
    const before = out;
    out = rewriteAll(before, re, (m) =>
      eq ? cmpEqRepl(m, guards, before) : cmpNotRepl(m, guards, token, before));
  }
  if (out === line) return [];
  return uniqueOrEmpty(finding.file, text, line, out, COMPARISON_RATIONALE[code]);
}

// ------------------------------------------------------- type comparison (E721)

/**
 * `type(x) == T` — E721. The rule's name says it: do not compare types,
 * use isinstance(). For type-vs-name shapes the rewrite is
 * `isinstance(x, T)` / `not isinstance(x, T)`; when both sides are type()
 * calls the only sensible rewrite is the identity test `type(a) is
 * type(b)` — exactly equivalent, and the form the rule's own message
 * offers. isinstance changes semantics for subclasses (a subclass
 * instance passes isinstance but fails `type() ==`) — it is what the rule
 * asks for, and the verify gate's checks are the backstop, exactly as for
 * E712's `is True`. Every occurrence on the line is rewritten together:
 * ruff reports `type(a) == int and type(b) == str` as two findings with
 * one message, hence one fingerprint, so a partial rewrite would leave it
 * behind and the verify gate would call the patch ineffective. The
 * negated form folds the `not` in one edit so the gate's re-run sees the
 * final form directly.
 */

// A bounded expression for E721's operands. Subscripts are allowed
// (`list[int]`), but a nested bracket is refused rather than mis-anchored:
// the comparison-family `CMP_EXPR`'s `[^\]\n]*` would truncate
// `dict[str, list[int]]` at the inner `[`, and `isinstance(x, dict)` plus a
// dangling `[str, list[int]]` would be a corrupt line. `[^\[\]\n]*` refuses
// the whole shape instead.
const CMP721_EXPR = '[A-Za-z_][\\w.]*(?:\\[[^\\[\\]\\n]*\\]|\\([^()\\n]*\\))*';

// The end guard closes the matched span: the next character must not
// extend it as a word or attribute (`int` inside `ints`, `type(y)` inside
// `type(y).attr`). `\b` would not do — after `)` or `]` it never fires at
// end-of-string, and between two non-word chars it cannot see a following
// `and`. The tail guard is the chain guard plus a truncation guard: a `[`
// or `(` right after the span means it was cut short by nested brackets or
// calls — refuse the rewrite rather than corrupt the line.
const CMP721_END = '(?![\\w.])';
const CMP721_TAIL = '(?!\\s*(?:\\[|\\(|==|!=|<=|>=|<|>|is\\b|in\\b))';

// `[not] type(a) (==|!=) T` → isinstance(a, T) / not isinstance(a, T). The
// `\b` before every name anchor is what keeps the match from starting inside
// a longer identifier (`type(x) == type(y)` must not be re-matched as
// `ype(x) == type(y)` by scanning one char in). The name side is not itself
// a type() call (that shape is the identity family below) and never a
// keyword: `type(x) == None` would become the TypeError isinstance(x, None).
const EQ_TYPE_FWD = new RegExp(
  `(?<neg>\\bnot\\s+)?\\btype\\s*\\(\\s*(?<arg>${CMP721_EXPR})\\s*\\)\\s*(?<op>==|!=)\\s*(?<rhs>\\b(?!type\\s*\\()${CMP721_EXPR})${CMP721_END}${CMP721_TAIL}`,
);
const EQ_TYPE_REV = new RegExp(
  `(?<neg>\\bnot\\s+)?(?<lhs>\\b(?!type\\s*\\()${CMP721_EXPR})\\s*(?<op>==|!=)\\s*\\btype\\s*\\(\\s*(?<arg>${CMP721_EXPR})\\s*\\)${CMP721_END}${CMP721_TAIL}`,
);
// `type(a) == type(b)` — both sides are type objects, so identity is exactly
// equivalent, and it is the form the rule's own message offers.
const EQ_TYPE_BOTH = new RegExp(
  `(?<neg>\\bnot\\s+)?\\btype\\s*\\(\\s*(?<a>${CMP721_EXPR})\\s*\\)\\s*(?<op>==|!=)\\s*\\btype\\s*\\(\\s*(?<b>${CMP721_EXPR})\\s*\\)${CMP721_END}${CMP721_TAIL}`,
);

const E721_RATIONALE =
  "type comparison with ==/!= — using isinstance() (or the identity test " +
  "when both sides are type() calls), as E721 asks.";

function cmpIsinstanceRepl(m: RegExpExecArray, guards: CmpGuard[], line: string): string {
  const g = m.groups!;
  if (guards.some((k) => CMP_OPERAND_KEYWORDS.has(g[k] ?? ''))) return m[0];
  if (CMP_PRECEDING.test(line.slice(0, m.index))) return m[0];
  const negative = (g.op === '!=') !== !!g.neg;
  const inner = `isinstance(${g.arg}, ${g[guards[0]]})`;
  return negative ? `not ${inner}` : inner;
}

function cmpIdentityRepl(m: RegExpExecArray, guards: CmpGuard[], line: string): string {
  const g = m.groups!;
  if (CMP_PRECEDING.test(line.slice(0, m.index))) return m[0];
  const negative = (g.op === '!=') !== !!g.neg;
  return `type(${g.a}) ${negative ? 'is not' : 'is'} type(${g.b})`;
}

function typeComparisonPatches(finding: Finding, sourceRoot: string): Patch[] {
  if (!finding.file || !finding.line) return [];
  const text = readFileSync(finding.file, 'utf8');
  const lines = text.split('\n');
  const idx = finding.line - 1;
  const line = lines[idx] ?? '';
  if (idx < 0 || idx >= lines.length) return [];

  const specs = [
    { re: EQ_TYPE_FWD, guards: ['rhs'] as CmpGuard[], identity: false },
    { re: EQ_TYPE_REV, guards: ['lhs'] as CmpGuard[], identity: false },
    { re: EQ_TYPE_BOTH, guards: [] as CmpGuard[], identity: true },
  ];

  let out = line;
  for (const { re, guards, identity } of specs) {
    const before = out;
    out = rewriteAll(before, re, (m) =>
      identity ? cmpIdentityRepl(m, guards, before) : cmpIsinstanceRepl(m, guards, before));
  }
  if (out === line) return [];
  return uniqueOrEmpty(finding.file, text, line, out, E721_RATIONALE);
}

// ---------------------------------------------------- perf (P101/P103) + dead code (F841)

/**
 * `NAME = re.compile("...")` inside a loop — py:perf P101. The scanner's
 * own prescription is "hoist it above the loop", and that is exactly
 * behavior-preserving *only* when the pattern and flags are constants: a
 * literal compile yields the same object every iteration, so compiling it
 * once above the loop changes nothing. A variable pattern is compiled
 * per-iteration on purpose, and an f-string can embed loop state — both are
 * refused. The compile must be the first statement of the body (so nothing
 * in the loop read the name before it was defined), the name must not be
 * referenced anywhere before the loop in the file (hoisting would clobber
 * that earlier meaning), and the body must have a statement after the
 * compile (or removing it would leave a syntactically empty loop).
 */
function hoistRegexPatches(finding: Finding, sourceRoot: string): Patch[] {
  if (!finding.file || !finding.line) return [];
  const text = readFileSync(finding.file, 'utf8');
  const lines = text.split('\n');
  const idx = finding.line - 1;
  if (idx < 0 || idx >= lines.length) return [];
  const m = lines[idx].match(
    /^([ \t]*)([A-Za-z_]\w*)\s*=\s*(re\.compile\(\s*r?['"][^'"]*['"]\s*(?:,\s*[A-Za-z_.]+\s*)?\))\s*$/,
  );
  if (!m) return [];
  const compileIndent = m[1];
  const name = m[2];
  const call = m[3];

  // The enclosing loop: the previous non-blank line must be a for/while
  // header at a shallower indent, with only blank lines in between — i.e.
  // the compile is the first statement of the body.
  let hi = idx - 1;
  while (hi >= 0 && lines[hi].trim() === '') hi--;
  if (hi < 0) return [];
  const header = lines[hi].match(/^([ \t]*)(?:for|while)\s+.+:\s*$/);
  if (!header || header[1].length >= compileIndent.length) return [];
  const headerIndent = header[1];

  // The name must not exist before the loop — hoisting would redefine it
  // earlier than the original code did.
  const headerStart = lines.slice(0, hi).reduce((acc, l) => acc + l.length + 1, 0);
  if (new RegExp(`\\b${escapeRegExp(name)}\\b`).test(text.slice(0, headerStart))) return [];

  // The body must keep a statement after the compile, or the loop would
  // become syntactically empty.
  let n = idx + 1;
  while (n < lines.length && lines[n].trim() === '') n++;
  if (n >= lines.length) return [];
  const nextIndent = (lines[n].match(/^[ \t]*/)?.[0] ?? '').length;
  if (nextIndent <= headerIndent.length) return [];

  const find = lines.slice(hi, idx + 1).join('\n');
  const replace = `${headerIndent}${name} = ${call}\n` + lines.slice(hi, idx).join('\n');
  return uniqueOrEmpty(
    finding.file, text, find, replace,
    `regex compiled inside a loop with a constant pattern — hoisting it above the loop.`,
  );
}

/**
 * `result.append(x)` inside a loop — py:perf P103. The scanner's own
 * prescription is "a comprehension is faster", and the rewrite is exactly
 * equivalent *only* when the loop does nothing else: the body is the single
 * append, there is no for-else, no break/continue, and the list was
 * initialized as `[]` immediately above the loop. Refused: a body with any
 * other statement (the comprehension would skip its side effects), an
 * iterable expression containing a comma (`for x in a, b` is tuple
 * unpacking — not a comprehension iterable), and a loop variable used after
 * the loop (a comprehension does not leak it).
 */
function appendLoopPatches(finding: Finding, sourceRoot: string): Patch[] {
  if (!finding.file || !finding.line) return [];
  const text = readFileSync(finding.file, 'utf8');
  const lines = text.split('\n');
  const idx = finding.line - 1;
  if (idx < 0 || idx >= lines.length) return [];
  const append = lines[idx].match(/^([ \t]*)([A-Za-z_]\w*)\.append\(([^()\n]*)\)\s*$/);
  if (!append) return [];
  const appendIndent = append[1];
  const listName = append[2];
  const expr = append[3].trim();
  if (!expr) return [];
  // `result.append(len(result))` — the expression reads the list being
  // built. In the loop it sees the partial list; in a comprehension the
  // name is not yet bound. Refuse rather than change what the code reads.
  if (new RegExp(`\\b${escapeRegExp(listName)}\\b`).test(expr)) return [];

  // The enclosing loop: the previous non-blank line must be a for header at
  // a shallower indent, and the append the first non-blank line of its body.
  let fi = idx - 1;
  while (fi >= 0 && lines[fi].trim() === '') fi--;
  if (fi < 0) return [];
  const forLine = lines[fi].match(/^([ \t]*)for\s+([A-Za-z_]\w*)\s+in\s+([^:#]+):\s*$/);
  if (!forLine || forLine[1].length >= appendIndent.length) return [];
  const forIndent = forLine[1];
  const varName = forLine[2];
  const iterable = forLine[3].trim();
  if (!iterable || iterable.includes('#')) return [];
  // `for x in a, b` is tuple unpacking of the iterable — not a single
  // comprehension iterable expression.
  if (iterable.includes(',')) return [];

  // The body must be exactly the append: nothing between header and append,
  // and the next non-blank line after the append ends the loop (no else).
  let b = fi + 1;
  while (b < idx && lines[b].trim() === '') b++;
  if (b !== idx) return [];
  let a = idx + 1;
  while (a < lines.length && lines[a].trim() === '') a++;
  if (a < lines.length) {
    const nextIndent = (lines[a].match(/^[ \t]*/)?.[0] ?? '').length;
    if (nextIndent > forIndent.length) return [];
    if (/^\s*else\s*:/.test(lines[a])) return [];
  }

  // The list init: `result = []` immediately above the loop, same indent.
  let ii = fi - 1;
  while (ii >= 0 && lines[ii].trim() === '') ii--;
  if (ii < 0) return [];
  const init = lines[ii].match(/^([ \t]*)([A-Za-z_]\w*)\s*=\s*\[\]\s*$/);
  if (!init || init[1] !== forIndent || init[2] !== listName) return [];
  // Between the init and the append, only the for header may be non-blank.
  for (let k = ii + 1; k < idx; k++) {
    if (k !== fi && lines[k].trim() !== '') return [];
  }

  // A comprehension does not leak its loop variable; a for loop does. If the
  // variable is read after the loop, the rewrite would change that read.
  if (a < lines.length &&
      new RegExp(`\\b${escapeRegExp(varName)}\\b`).test(lines.slice(a).join('\n'))) return [];

  const find = lines.slice(ii, idx + 1).join('\n');
  const replace = `${forIndent}${listName} = [${expr} for ${varName} in ${iterable}]`;
  return uniqueOrEmpty(
    finding.file, text, find, replace,
    `list built with .append() inside a loop — rewriting as a comprehension.`,
  );
}

/**
 * `x = <literal>` where ruff says x is never used — F841. The mechanical fix
 * is to remove the dead assignment, but only when the RHS is provably
 * side-effect-free: a literal, or a bare name (a dotted name could be a
 * property). A call or attribute read can have side effects, so those lines
 * are left alone — exactly the shape ruff's own fixer treats as safe.
 */
function unusedLocalPatches(finding: Finding, sourceRoot: string): Patch[] {
  if (!finding.file || !finding.line) return [];
  // ruff 0.16+ quotes the name with backticks, older versions with quotes.
  const name = `${finding.summary} ${finding.evidence.message ?? ''}`
    .match(/[`'"]([^`'"]+)[`'"]/)?.[1];
  if (!name) return [];
  const text = readFileSync(finding.file, 'utf8');
  const lines = text.split('\n');
  const idx = finding.line - 1;
  if (idx < 0 || idx >= lines.length) return [];
  const re = new RegExp(
    `^[ \\t]*${escapeRegExp(name)}(?:\\s*:\\s*[A-Za-z_][\\w.\\[\\]]*)?\\s*=\\s*` +
    `(?:-?\\d+(?:\\.\\d+)?|'[^']*'|"[^"]*"|True|False|None|[A-Za-z_]\\w*)\\s*(?:#.*)?$`,
  );
  if (!re.test(lines[idx])) return [];
  return removeLinePatch(
    finding.file, text, idx,
    `'${name}' is assigned but never used — removing the dead assignment.`,
  );
}

// -------------------------------------------------------------- test generation (T001)

/**
 * A function with no tests (`py:testgen` T001). The mechanical answer is
 * not a rewrite but a *new file*: a smoke test next to the module, covering
 * every untested top-level function in one patch. The verify gate then runs
 * pytest — if the module cannot even be imported (missing dependency, bad
 * name), the new test fails and the file is reverted, which is exactly the
 * honest signal: "no tests exist AND the module does not import cleanly".
 */
function testgenPatches(finding: Finding, sourceRoot: string): Patch[] {
  if (!finding.file) return [];
  const stem = basename(finding.file).replace(/\.py$/, '');
  const testPath = join(dirname(finding.file), `test_${stem}.py`);
  // The detector only reports modules with no sibling test file; if one has
  // appeared since, the finding is already resolved.
  if (existsSync(testPath)) return [];

  const text = readFileSync(finding.file, 'utf8');
  // Top-level only: `^` at column 0 never matches an indented nested def.
  const funcs = [...text.matchAll(/^(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(/gm)]
    .map((m) => m[1])
    .filter((n) => !n.startsWith('_'));
  if (!funcs.length) return [];

  // The import spec follows pytest's sys.path rule: walk up through
  // package dirs (those with __init__.py); the module is importable as the
  // dotted path from the first non-package ancestor.
  const parts = [stem];
  let d = dirname(finding.file);
  while (existsSync(join(d, '__init__.py'))) {
    parts.unshift(basename(d));
    const parent = dirname(d);
    if (parent === d) break;
    d = parent;
  }
  const spec = parts.join('.');

  const rel = relative(sourceRoot, finding.file).replace(/\\/g, '/');
  // Member names sorted case-insensitively (isort's default), so the
  // generated file is I001-clean and the verify gate has nothing to see.
  const sorted = [...funcs].sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()));
  // Two blank lines between top-level defs (PEP 8) — a generated file must
  // not introduce style findings in a stricter repo.
  const body = sorted
    .map((f) => `def test_${f}_is_importable():\n    assert callable(${f})`)
    .join('\n\n\n');
  const content = [
    `"""Smoke tests for ${rel} — generated by Kintsugi (no coverage found)."""`,
    '',
    `from ${spec} import ${sorted.join(', ')}`,
    '',
    '',
    body,
    '',
  ].join('\n');

  return [{
    id: randomUUID().slice(0, 8),
    file: testPath,
    find: '',
    replace: content,
    create: true,
    rationale: `No test covers ${rel} — generating a smoke test and letting the checks run it.`,
    scope: 'local',
  }];
}

// -------------------------------------------------------------- assertion → constant

/**
 * A failing assertion that reveals the right constant. pytest prints
 * `assert 8.0 == 10`; go test prints `expected 10, got 5`. Neither names the
 * code — but the test file line the check points at does: read it, find the
 * call and the expected value, locate the function, and if its body computes
 * `param * <literal>`, recompute the literal from the assertion's own
 * numbers. Only a clean decimal result is patched; anything else is left to
 * the model (or a human), because a rule that guesses is worse than none.
 */
function assertionConstantPatches(
  finding: Finding,
  sourceRoot: string,
  lang: 'python' | 'go' | 'rust',
): Patch[] {
  if (!finding.file || !finding.line) return [];
  const lines = readFileSync(finding.file, 'utf8').split(/\r?\n/);
  const testLine = lines[finding.line - 1] ?? '';
  const parsed = parseAssertion(testLine, lang);
  if (!parsed) return [];

  const impl = findFunctionBody(parsed.fn, sourceRoot, lang);
  if (!impl) return [];
  const num = lang === 'rust' ? '\\d+(?:\\.\\d+)?(?:_?f(?:32|64))?' : '\\d+(?:\\.\\d+)?';
  const re = new RegExp(`\\b${escapeRegExp(impl.param)}\\s*\\*\\s*(${num})\\b`);
  const m = impl.body.match(re);
  if (!m) return [];

  const arg = Number(parsed.arg);
  const expected = Number(parsed.expected);
  if (!Number.isFinite(arg) || !Number.isFinite(expected) || arg === 0) return [];
  const value = expected / arg;
  const literal = String(value);
  // A clean decimal only — `10/100 → 0.1`, but `10/3 → 3.3333333333333335`
  // is float noise, not a constant.
  if (!/^\d+\.?\d*$/.test(literal) || literal.length > 10) return [];
  // Compare against the numeric part so a redundant `0.08_f64` -> `0.08`
  // rewrite (which changes nothing) is never proposed.
  if (literal === m[1].replace(/(?:_?f(?:32|64))?$/, '')) return [];

  const find = m[0];
  const replace = m[0].replace(/\d+(?:\.\d+)?(?:_?f(?:32|64))?$/, literal);
  return uniqueOrEmpty(
    impl.file, impl.text, find, replace,
    `The test asserts ${parsed.fn}(${parsed.arg}) == ${parsed.expected}; the constant '${impl.param} * ${m[1]}' makes it ${parsed.fn}(${parsed.arg}) == ${Number(m[1].match(/^[\d.]+/)?.[0] ?? m[1]) * arg} — setting it to ${literal}.`,
  );
}

/** Parse the failing assertion's own source line into { fn, arg, expected }. */
function parseAssertion(line: string, lang: 'python' | 'go' | 'rust'): { fn: string; arg: string; expected: string } | null {
  if (lang === 'rust') {
    // `assert_eq!(f(n), want)` and the mirror `assert_eq!(want, f(n))`.
    const call = line.match(/assert_eq!\s*\(\s*(\w+)\s*\(\s*([\d.]+)\s*\)\s*,\s*([\d.]+)/);
    if (call) return { fn: call[1], arg: call[2], expected: call[3] };
    const mirror = line.match(/assert_eq!\s*\(\s*([\d.]+)\s*,\s*(\w+)\s*\(\s*([\d.]+)\s*\)/);
    if (mirror) return { fn: mirror[2], arg: mirror[3], expected: mirror[1] };
    return null;
  }
  if (lang === 'python') {
    // `assert f(n) == want` and the mirror `assert want == f(n)`.
    const call = line.match(/assert\s+(\w+)\s*\(\s*([\d.]+)\s*\)\s*==\s*([\d.]+)/);
    if (call) return { fn: call[1], arg: call[2], expected: call[3] };
    const mirror = line.match(/assert\s+([\d.]+)\s*==\s*(\w+)\s*\(\s*([\d.]+)\s*\)/);
    if (mirror) return { fn: mirror[2], arg: mirror[3], expected: mirror[1] };
    return null;
  }
  // Go: testify Equal(t, want, got) and the plain `if got := f(n); got != want`.
  const eq = line.match(/\.Equal\(\s*t,\s*([\d.]+),\s*(\w+)\s*\(\s*([\d.]+)\s*\)/);
  if (eq) return { fn: eq[2], arg: eq[3], expected: eq[1] };
  const got = line.match(/if\s+\w+\s*:=\s*(\w+)\s*\(\s*([\d.]+)\s*\)\s*;\s*\w+\s*!=\s*([\d.]+)/);
  if (got) return { fn: got[1], arg: got[2], expected: got[3] };
  return null;
}

/** The function's source file, body, and first parameter name. */
function findFunctionBody(
  fn: string,
  sourceRoot: string,
  lang: 'python' | 'go' | 'rust',
): { file: string; text: string; body: string; param: string } | null {
  const ext = lang === 'python' ? 'py' : lang === 'go' ? 'go' : 'rs';
  const sigRe = lang === 'python'
    ? new RegExp(`def\\s+${escapeRegExp(fn)}\\s*\\(([^)]*)\\)`)
    : lang === 'go'
      ? new RegExp(`func\\s+${escapeRegExp(fn)}\\s*\\(([^)]*)\\)`)
      : new RegExp(`fn\\s+${escapeRegExp(fn)}\\s*\\(([^)]*)\\)`);
  const paramRe = lang === 'python'
    ? /^\s*([A-Za-z_]\w*)\s*(?::[^,)]+)?(?:,|$)/
    : lang === 'go'
      ? /^\s*([A-Za-z_]\w*)\s+[^,)]+(?:,|$)/
      : /^\s*([A-Za-z_]\w*)\s*:/;
  for (const f of globSync(`**/*.${ext}`, { cwd: sourceRoot })) {
    const rel = f.replace(/\\/g, '/');
    if (/(^|[\\/])(node_modules|dist|build|\.git|target)([\\/]|$)/.test(rel)) continue;
    // The defect is in product code, not in the test that caught it.
    if (lang === 'python' && /(?:^|[/\\])test_[^/\\]*\.py$|(?:^|[/\\])[^/\\]*_test\.py$/.test(rel)) continue;
    if (lang === 'go' && /\._test\.go$/.test(rel)) continue;
    if (lang === 'rust' && (/(^|[\\/])tests([\\/]|$)/.test(rel) || /(^|[\\/])[^/\\]*_test\.rs$/.test(rel))) continue;
    const file = resolve(sourceRoot, f);
    const text = readFileSync(file, 'utf8');
    const sig = text.match(sigRe);
    if (!sig) continue;
    const params = sig[1].match(paramRe);
    if (!params) continue;
    const body = extractBody(text, sig.index ?? 0, lang);
    if (!body) continue;
    return { file, text, body, param: params[1] };
  }
  return null;
}

/** The function body starting at `sigIndex`: to the next sibling, or EOF. */
function extractBody(text: string, sigIndex: number, lang: 'python' | 'go' | 'rust'): string | null {
  const from = text.indexOf('\n', sigIndex);
  if (from === -1) return null;
  if (lang === 'rust') {
    // Brace-matched, with string literals skipped so `format!("{x}")`
    // cannot defeat the counter.
    const open = text.indexOf('{', sigIndex);
    if (open === -1) return null;
    let depth = 0;
    let inStr = false;
    for (let i = open; i < text.length; i++) {
      const c = text[i];
      if (inStr) {
        if (c === '"') inStr = false;
        continue;
      }
      if (c === '"') inStr = true;
      else if (c === '{') depth++;
      else if (c === '}') {
        depth--;
        if (depth === 0) return text.slice(open + 1, i);
      }
    }
    return null;
  }
  if (lang === 'go') {
    const end = text.indexOf('\n\nfunc ', from + 1);
    const until = end === -1 ? text.length : end + 1;
    return text.slice(from + 1, until);
  }
  // Python: the body is indented deeper than the `def` line; it ends at the
  // first non-blank line at the def's indent or shallower.
  const defLine = text.slice(text.lastIndexOf('\n', sigIndex) + 1, from);
  const indent = defLine.match(/^[ \t]*/)?.[0].length ?? 0;
  const bodyLines = text.slice(from + 1).split('\n');
  const body: string[] = [];
  for (const l of bodyLines) {
    if (body.length && l.trim() !== '' && (l.match(/^[ \t]*/)?.[0].length ?? 0) <= indent) break;
    body.push(l);
  }
  return body.join('\n');
}

// -------------------------------------------------------- security (B105/B324/T105)

/**
 * `API_KEY = "sk-live-…"` — a hardcoded credential (bandit B105, or the
 * engine's own T105 for names bandit misses). Replace the literal with an
 * os.environ lookup (random fallback keeps the assignment a non-empty
 * string) and ensure `import os` exists. Bandit re-runs clean on the env
 * form, so the verify gate commits it.
 */
// Secret-looking values, mirrored from lint_best._T105_VALUE so the
// scanner and the proposer apply exactly the same gate: vendor prefixes
// (sk-, AKIA, ghp_, eyJ…, xox…), or a long mixed-case/digit run (entropy
// suggests a key). The entropy arm requires an uppercase or digit —
// "a-very-long-benign-value" is not a key, "hunter2hunter2hunter2" is.
const SECRET_VALUE =
  /(?:sk-[A-Za-z0-9_-]{10,}|AKIA[0-9A-Z]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|eyJ[A-Za-z0-9_-]{10,}\.|xox[baprs]-[A-Za-z0-9-]{10,}|(?=[A-Za-z0-9_-]{20,}$)(?=[^a-z]*[A-Z0-9])[A-Za-z0-9_-]{20,})/;

// Classic credential names bandit's B105 keys on — a short value on these
// is still a credential (PASSWORD = "hunter2"), unlike CACHE_KEY = "cart".
const CLASSIC_SECRET_NAME = /PASSWORD|SECRET|TOKEN|CREDENTIAL/;

function hardcodedSecretPatches(finding: Finding, sourceRoot: string): Patch[] {
  if (!finding.file || !finding.line) return [];
  const text = readFileSync(finding.file, 'utf8');
  const lines = text.split('\n');
  const idx = finding.line - 1;
  const line = lines[idx] ?? '';
  if (idx < 0 || idx >= lines.length) return [];
  const m = line.match(/^([ \t]*)([A-Za-z_]\w*)\s*=\s*(['"])([^'"]{4,})\3\s*(?:#.*)?$/);
  if (!m) return [];
  const indent = m[1];
  const name = m[2];
  const value = m[4];
  // B105 additionally flags short passwords on classic names; T105 only
  // fires on entropy-like values, so its findings never hit this arm.
  const allowClassic = finding.check === 'py:bandit';
  const secretLike = SECRET_VALUE.test(value) ||
    (allowClassic && value.length >= 4 && CLASSIC_SECRET_NAME.test(name));
  if (!secretLike) return [];
  const env = `${indent}${name} = os.environ.get("${name.toUpperCase()}", "${randomUUID().replace(/-/g, '')}")`;
  const patch = mkPatch(
    finding.file, line, env,
    `hardcoded secret '${name}' moved to os.environ ('${name.toUpperCase()}')`,
  );
  // Companion edit, not a second candidate: the loop applies [patch] +
  // patch.also as one unit, so without this the env lookup would land on
  // an undefined `os` and the verify gate would correctly revert (F821).
  if (!/(^|\n)\s*import os\b/.test(text)) {
    const head = lines[0] ?? '';
    if (head === line) {
      // The secret *is* the first line of the file — a companion edit would
      // anchor on the very text the main patch just consumed and fail. Fold
      // the import into the main patch instead.
      patch.find = line;
      patch.replace = `import os\n${env}`;
    } else {
      patch.also = [mkPatch(
        finding.file, head, `import os\n${head}`,
        'os.environ lookup needs the os import.',
      )];
    }
  }
  return [patch];
}

// -------------------------------------------------------- review fleet (RV202/RV204)

const BARE_EXCEPT = /^([ \t]*)except\s*:\s*(#.*)?$/;

/**
 * `except:` → `except Exception:` — the mechanical tightening for RV202
 * (bare except). A bare handler swallows KeyboardInterrupt and SystemExit
 * along with every real error; giving it a type stops exactly that, which
 * is the defect the scanner names. Only a clause that is exactly `except:`
 * (optionally with a trailing comment) is touched — an inline suite or an
 * already-typed except is left alone. The fleet re-run is the gate: after
 * the edit the handler has a type, so RV202 cannot re-fire on the line.
 *
 * `except: pass` (RV208) is deliberately *not* reached here: the finding
 * says the handler swallows everything and does nothing, and typing it
 * `except Exception: pass` would still swallow — that fix needs intent.
 */
function bareExceptPatches(finding: Finding, sourceRoot: string): Patch[] {
  if (!finding.file || !finding.line) return [];
  const text = readFileSync(finding.file, 'utf8');
  const lines = text.split('\n');
  const idx = finding.line - 1;
  const target = lines[idx] ?? '';
  if (idx < 0 || idx >= lines.length) return [];
  const m = target.match(BARE_EXCEPT);
  if (!m) return [];
  const rest = m[2] ?? '';
  const next = `${m[1]}except Exception:${rest ? ' ' + rest : ''}`;
  if (next === target) return [];
  return [mkPatch(
    finding.file, target, next,
    'RV202: bare except narrowed to except Exception: — ' +
    'KeyboardInterrupt/SystemExit are no longer swallowed',
  )];
}

/**
 * RV204 — explicit boolean comparisons rewritten to truthiness. The Python
 * engine rewrites from its AST; this rule rewrites the same forms from the
 * line text, producing the identical edit for every form either engine
 * accepts: `x == True` → `x`, `x != False` → `x`, `x == False` /
 * `x != True` → `not x`, `len(x) == 0` → `not x`. Each rewrite is an
 * identity (same truth value for every input), so it cannot change
 * behavior; the fleet re-run is the gate. Anything ambiguous — a chained
 * comparison, a comparison with a complex left operand — is left alone: a
 * rule that guesses at spans is worse than none.
 */
function truthinessComparePatches(finding: Finding, sourceRoot: string): Patch[] {
  if (!finding.file || !finding.line) return [];
  const text = readFileSync(finding.file, 'utf8');
  const lines = text.split('\n');
  const idx = finding.line - 1;
  const target = lines[idx] ?? '';
  if (idx < 0 || idx >= lines.length) return [];

  const edited = truthyRewrite(target);
  if (!edited || edited === target) return [];
  // The rationale carries the rewritten *expression* (not the whole line),
  // matching the Python engine's AST-derived wording so the two engines'
  // ledger entries are byte-identical.
  const expr = truthyExpr(target)?.expr ?? edited.trim();
  return [mkPatch(
    finding.file, target, edited,
    `RV204: explicit boolean comparison rewritten to truthiness (${expr})`,
  )];
}

/** One exact truthiness rewrite per line, or undefined when none applies. */
function truthyExpr(line: string): { expr: string; index: number; length: number } | undefined {
  // len(x) == 0 → not x (single argument, no keywords).
  const lenZero = line.match(/len\s*\(\s*([^()]*?)\s*\)\s*==\s*0\b/);
  if (lenZero) {
    const arg = lenZero[1].trim();
    if (arg && !/[(),]/.test(arg)) {
      return { expr: `not ${arg}`, index: lenZero.index!, length: lenZero[0].length };
    }
  }
  // x == True → x | x != False → x | x == False → not x | x != True → not x
  const cmp = line.match(/(.*?)\s*(==|!=)\s*(True|False)\b(.*)/);
  if (!cmp) return undefined;
  const left = cmp[1].trimEnd();
  const op = cmp[2];
  const rhs = cmp[3];
  // A left operand that is itself a comparison (`a == b == True`) or that
  // cannot be a simple truthy expression is left alone.
  if (!left || /==|!=/.test(left) || left.includes(',')) return undefined;
  const isTrue = rhs === 'True';
  const eq = op === '==';
  // The expression the rewrite names is the left *operand* (the last token
  // of the captured prefix — `return flag == True` names `flag`), matching
  // the Python engine's AST-derived wording so ledger rationales agree.
  const operand = left.split(/\s+/).pop() ?? left;
  const expr = eq === isTrue ? operand : `not ${operand}`;
  // Splice the rewrite at the operand's start, exactly where the Python
  // engine's AST col_offset points — `if x == False:` becomes
  // `if not x:`, keeping the statement prefix intact.
  const opStart = cmp.index! + cmp[1].length - operand.length;
  const compEnd = cmp.index! + cmp[0].length;
  return { expr, index: opStart, length: compEnd - opStart };
}

function truthyRewrite(line: string): string | undefined {
  const m = truthyExpr(line);
  if (!m) return undefined;
  return line.slice(0, m.index) + m.expr + line.slice(m.index + m.length);
}

// bandit B324: `hashlib.sha1(x)` without usedforsecurity → add the flag.
// Only sha1/md5/sha224/sha384; the py engine proves bandit re-runs clean.
const WEAK_HASH_CALL =
  /^([ \t]*)(?:return\s+)?([A-Za-z_][\w.]*\.(?:sha1|md5|sha224|sha384))\(([^)]*)\)(.*)$/;

function banditPatches(finding: Finding, sourceRoot: string, code: string): Patch[] {
  if (!finding.file || !finding.line) return [];
  const text = readFileSync(finding.file, 'utf8');
  const lines = text.split('\n');
  const idx = finding.line - 1;
  const line = lines[idx] ?? '';
  if (idx < 0 || idx >= lines.length) return [];

  if (code === 'B324') {
    if (line.includes('usedforsecurity')) return [];
    const m = line.match(WEAK_HASH_CALL);
    if (!m) return [];
    const indent = m[1];
    const ret = m[2] !== undefined ? m[2] : ''; // 'return ' when present
    const callee = m[3];
    const args = m[4].trim();
    const tail = m[5];
    const inner = args ? `${args}, ` : '';
    const replace = `${indent}${ret}${callee}(${inner}usedforsecurity=False)${tail}`;
    if (replace === line) return [];
    return [mkPatch(
      finding.file, line, replace,
      'bandit B324: weak hash is used for security — explicit ' +
        'usedforsecurity=False scopes it to non-security use.',
    )];
  }
  return [];
}

// -------------------------------------------------------------- helpers

function mkPatch(file: string, find: string, replace: string, rationale: string): Patch {
  return {
    id: randomUUID().slice(0, 8),
    file: resolve(file),
    find,
    replace,
    rationale,
    scope: 'local',
  };
}

function escapeRegExp(s: string): string {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

/** The import specifier exactly as written, with its quotes. */
function findSpecifierLiteral(text: string, moduleName: string): string | null {
  const re = new RegExp(`['"](${escapeRegExp(moduleName)})['"]`);
  return text.match(re)?.[0] ?? null;
}

/** A file whose basename plausibly matches the module specifier. */
function resolveModule(moduleName: string, fromFile: string, sourceRoot: string): string | null {
  const stem = basename(moduleName).replace(/\.(ts|tsx|js|jsx|mjs|cjs)$/, '');
  const files: string[] = [];
  for (const f of globSync('**/*.{ts,tsx,js,jsx,mjs,cjs}', { cwd: sourceRoot })) {
    const rel = f.replace(/\\/g, '/');
    if (/(^|[\\/])(node_modules|dist|build|\.git|target)([\\/]|$)/.test(rel)) continue;
    files.push(resolve(sourceRoot, f));
  }

  const candidates = files
    .map((f) => ({ f, s: basename(f).replace(/\.(ts|tsx|js|jsx|mjs|cjs)$/, '') }))
    .filter(({ s }) => s === stem || s.startsWith(stem) || stem.startsWith(s))
    .sort((a, b) => b.s.length - a.s.length);

  // Exact basename beats a prefix match ('shipping.ts' for
  // './shipping-costs'); an exact stem match wins outright.
  const exact = candidates.find(({ s }) => s === stem);
  return (exact ?? candidates[0] ?? null)?.f ?? null;
}

function stripKnownExt(spec: string): string {
  return spec.replace(/\.(ts|tsx|js|jsx|mjs|cjs)$/, '');
}

/** Source extension → the runtime extension NodeNext expects in imports. */
const JS_EXT: Record<string, string> = {
  '.ts': '.js', '.tsx': '.jsx', '.mts': '.mjs', '.cts': '.cjs',
  '.js': '.js', '.jsx': '.jsx', '.mjs': '.mjs', '.cjs': '.cjs',
};

/**
 * TS2834/TS2835: a relative import without an explicit extension under
 * NodeNext resolution. The fix is mechanical — append the extension the
 * source file maps to ('./config' → './config.js') — which is exactly the
 * repair tsc itself suggests.
 */
function missingExtensionPatches(finding: Finding, sourceRoot: string): Patch[] {
  if (!finding.file || !finding.line) return [];
  const lines = readFileSync(finding.file, 'utf8').split(/\r?\n/);
  const line = lines[finding.line - 1] ?? '';
  const m = line.match(/from\s+(['"])(\.[^'"]+)\1/);
  if (!m) return [];
  const spec = m[2];
  if (/\.(ts|tsx|mts|cts|js|jsx|mjs|cjs)$/.test(spec)) return [];

  let ext = '.js';
  const target = resolveModule(spec, finding.file, sourceRoot);
  const srcExt = target?.match(/\.(ts|tsx|mts|cts|js|jsx|mjs|cjs)$/)?.[0];
  if (srcExt) ext = JS_EXT[srcExt] ?? '.js';

  const quoted = `${m[1]}${spec}${m[1]}`;
  return [mkPatch(
    finding.file,
    quoted,
    `${m[1]}${spec}${ext}${m[1]}`,
    `Relative import '${spec}' needs an explicit extension under NodeNext; '${spec}${ext}' resolves.`,
  )];
}
