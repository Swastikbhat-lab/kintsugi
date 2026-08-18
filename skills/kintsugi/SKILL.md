---
name: kintsugi
description: Self-healing repair loop for codebases. When checks fail (tests, typecheck, lint, build, custom scripts), observe the failures, repair the ones with a provable fix, verify every repair by re-running the checks, and quarantine the rest with evidence. Use when a check command fails and you want minimal, verified, auto-repaired fixes — or to run the observe→diagnose→repair→verify→settle loop over any defect with a measurable check.
---

# Kintsugi

Repair defects in a codebase the way the craft repairs a cracked bowl — fill
the gaps, and only keep what survives being tested. This skill is the
generalized version of the loop that originally repaired web UI: instead of
measuring a rendered page, it measures **anything a check command can
report**.

The loop has five phases. Only one of them is allowed to be creative.

```
observe → diagnose → repair → verify → settle
```

## Quick start

The engine ships in this repo and boots itself. From **any** repo, with this
skill installed:

```bash
~/.claude/skills/kintsugi/scripts/run-loop.sh --source . --dry    # survey, write nothing
~/.claude/skills/kintsugi/scripts/run-loop.sh --source .          # repair
~/.claude/skills/kintsugi/scripts/run-loop.sh --source . --watch  # keep repairing as it drifts
~/.claude/skills/kintsugi/scripts/run-loop.sh --install-agents    # ship the observer/healer/critic/verifier subagents
~/.claude/skills/kintsugi/scripts/run-loop.sh --review --source . # CodeGuardian review fleet: security, bugs, deps, semantic — writes nothing
~/.claude/skills/kintsugi/scripts/run-loop.sh --selfcheck         # verify the install: boots the engine, runs the fixture dry
```

`--watch` keeps the loop resident: it watches the repo and runs a pass a
couple of seconds after each change settles, ignoring its own writes so a
repair never re-triggers itself. `--interval <secs>` adds a periodic
re-check for drift that doesn't touch files.

`--review` runs the **review fleet** — the CodeGuardian multi-agent review
rebuilt into the engine (security, bug patterns, dependency hygiene, perf,
best practices, bandit, radon, and a semantic model reviewer with RAG
context). It writes nothing, reports worst-first, and exits 1 when
blocker/major findings exist, so it gates a PR the way the loop gates a
pipeline. Set `ANTHROPIC_API_KEY` to arm the semantic reviewer; without it
the rule agents still run. `--review --llm-mock reviews.json` replays the
semantic verdicts keyless. The reviewer roles ship as subagents too
(`kintsugi-review-*`).

`--review --fix` closes the circle — the loop consumes the fleet's
findings: RV011 secrets, RV202 bare excepts, and RV204 truthiness (plus
the engine's P/T/F/B codes) are patched and verified by re-running the
fleet, and the rest quarantine in the ledger. `--fix --dry` surveys
patchability and writes nothing.

The script locates (or bootstraps) the engine at `~/.kintsugi/engine` and
resolves relative paths against the repo you run it from. In the engine repo
itself:

```bash
npm install                          # once
npm run demo                         # watch it repair the bundled fixture
npm run cli -- --source <target-repo> --dry    # survey a real repo, write nothing
```

Against a real repo with failing checks, the five phases are:

1. **observe** — run the failing checks. Capture *typed* failures: file,
   line, code, message. A check that crashes with no parseable output is a
   broken harness, not a defect — never heal it.
2. **diagnose** — rank worst-first (blocker → major → minor). Skip anything
   the ledger says is a dead end.
3. **repair** — propose the smallest exact-string edit that could clear the
   finding. Rules first (dead declarations, unresolvable imports, missing
   exports, version drift); a model only when no rule reaches.
4. **verify — the load-bearing phase** — apply the edit, re-run the checks,
   keep the patch only if the finding is gone **and** nothing new appeared.
   Otherwise revert.
5. **settle** — stop when nothing actionable is left, or the budget is
   spent. Quarantine the rest for a human, with the evidence attached.

## What it covers out of the box

Zero config means the engine detects the repo's toolchain and runs what its
own scripts offer — no config file needed for the common cases:

- **npm** — `typecheck` + `test` from `package.json` scripts
- **Python** — `py:test` (pytest) and `py:lint` (ruff), venv-aware
  (`.venv`/`venv` preferred over the system interpreter); plus `py:bandit`
  (security) and `py:radon` (complexity) when those tools are installed,
  and `py:perf` / `py:best-practices` / `py:testgen` — the engine's own
  stdlib-only scanners, always on for Python repos
- **Go** — `go:test` (`go test ./...`) and `go:vet` (`go vet ./...`)
- **Rust** — `rs:test` (`cargo test`) and `rs:lint` (`cargo clippy -D warnings`)
- **Mixed** repos get the union of their toolchains

**Two engines, one loop.** The orchestrator is TypeScript (agent graph
concurrency, all languages); the **Python engine** (`py/`) is a faithful
port that needs no Node runtime — check runner, repair rules, verify gate,
ledger, **watch mode** (polling), and the **model proposer** (optional
`anthropic` SDK, or `--llm-mock` for keyless runs). A Python-only repo (no
`package.json`) is auto-dispatched to it. `run-loop.sh` chooses the engine
automatically (override with `KINTSUGI_RUNNER=python|node`), or run it
directly: `python -m kintsugi --source <repo>` from `py/`.

Every toolchain check is gated on a quick availability probe, so a repo
never gets a check whose tool is missing. `--list-checks` prints what would
run. The mechanical repair rules cover TypeScript (dead declarations,
imports, exports, extensions), Python (unused imports `F401`, unsorted
import blocks `I001`, wrong constants behind failing assertions,
best-practice rewrites `T201`/`T202`/`T203`, comparison-style rewrites
`E711`/`E712`/`E713`/`E714` — `x == None` → `x is None`, `x == True` →
`x is True`, `not x in y` → `x not in y`, `not x is y` → `x is not y` —
and type comparison `E721` — `type(x) == int` → `isinstance(x, int)`, and
`type(a) == type(b)` → `type(a) is type(b)` —
and **test generation**: a function with no tests gets a smoke test file
next to the module, run through the verify gate), Go (unused imports,
wrong constants behind failing assertions), and Rust (unused `use`
imports, wrong constants behind failing `assert_eq!`s). Everything else — security findings from
bandit, C+ complexity from radon, perf anti-patterns, TODOs, prints — is
scored, ranked, and surfaced as a typed, file-anchored finding, quarantined
with evidence or repaired by a model if one is configured.

The Python check set was harvested from the CodeGuardian review system:
its detectors became strict-parseable checks, its risk scoring and
suppression became the prioritization layer over the finding queue, its
Langfuse tracing was rebuilt on real token usage (set `LANGFUSE_PUBLIC_KEY`
and `LANGFUSE_SECRET_KEY` to activate — inert without them), and its test
generator became a repair strategy. Both engines run it identically; a
parity CI test proves it.

## Invariants (do not break these)

- **Verify is the gate.** Never ship a repair you did not re-run the checks
  on. A loop that skips this confidently applies changes that do nothing —
  and one that skips the collateral check trades one defect for two.
- **The proposer is the only creative step.** Observation must not invent a
  failure; ranking is arithmetic; verification is re-running the checks. A
  model proposing a patch is fine — a model grading its own patch is not a
  gate.
- **Blast radius is decided before the patch is applied.** A repair confined
  to one file is safe to apply. A repair to a file other modules import
  moves code the loop is not looking at — report it with the importer
  count, never apply it silently.
- **The ledger makes repetition safe.** Record every attempt as
  `fingerprint → patch → outcome`. A patch shape that failed once is never
  tried again; a finding with no untried candidates left is quarantined,
  not looped on.

## The fleet (agents)

Each iteration deploys a multi-agent work graph. The engine runs it in
-process; the same roles also ship as Claude Code subagents — bundled with
the skill at `agents/` (and in the plugin at `.claude/agents/`), installed
user-wide with `run-loop.sh --install-agents` — for driving the loop by
hand:

- **kintsugi-observer** — one per check, concurrent: run the check, report
  typed findings, never invent a failure, never call a crash a defect.
- **kintsugi-healer** — the only creative step: smallest exact-string repair,
  mechanical rules first, model reasoning for the rest; blast radius decided
  before the patch.
- **kintsugi-critic** — several in parallel, each with a fresh context:
  independent keep/reject vote on a candidate patch.
- **kintsugi-verifier** — strictly serial tail: apply, re-run the checks,
  keep only if the finding is gone and nothing new appeared; otherwise
  revert, byte-for-byte.

The majority of critics decides; the verifier is the gate; the ledger makes
repetition safe. See GRAPH.md for the topology.

## What it refuses to do

- Ship an unverified repair.
- "Heal" a check that crashed instead of failing.
- Patch a shared file without explicit permission.
- Guess when the anchor text is not unique.
- Loop forever on a finding that cannot be fixed — it quarantines with
  evidence.

## Deeper reading

- [LOOP.md](LOOP.md) — the five phases, the ledger, and the watch-mode
  graph of the resident loop.
- [GRAPH.md](GRAPH.md) — the multi-agent work graph, and why the tail is
  serial.
- [REVIEW.md](REVIEW.md) — the review fleet: many reviewers, one gate,
  and the `--fix` repair pass.
- [REFERENCE.md](REFERENCE.md) — check config, parsers, patch format,
  ledger, CLI flags, mock proposals.

## Example

`fixture/` in this repo is a package with six planted defects across four
check domains (tests, typecheck, lint, version drift). `npm run demo`
repairs five of them and quarantines the sixth — including a deliberate
wrong guess that the verify gate rejects and the ledger remembers. Read
`docs/OVERVIEW.md` for the evidence from a real run.
