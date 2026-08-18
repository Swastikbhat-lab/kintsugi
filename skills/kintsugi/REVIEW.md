# The review fleet: many reviewers, one gate

GRAPH.md is the loop's graph — many agents, one serial tail. The review
fleet is the same shape pointed outward: many specialized reviewers over
the same code, one merge, one gate. A node is one reviewer with one
defined input (the source) and one defined output (findings); an edge is a
genuine dependency — the merge consumes every reviewer's verdict, and the
repair pass consumes the merge's worst-first queue.

The reviewer roles ship as Claude Code subagents
(`agents/kintsugi-review-*.md`, also installed user-wide) so the graph can
be driven by hand; the engine runs the same graph in-process via
`python -m kintsugi --review`.

```
scan_security   scan_bug_patterns   scan_deps   engine scanners    semantic
  (RV0xx)          (RV2xx)            (RV3xx)   (P/T/B/CC)       (RV4xx, model)
        └───────────────┬─────────────────────────────┘
                    merge + dedupe                      ← plain code, no model
                    suppression (generated · test-style · domain complexity)
                    risk-score (impact · likelihood · fix cost · blast radius)
                    worst-first queue
                        │
                    report (markdown / JSON / HTML)
                        │
                    gate: exit 1 when blocker/major remain
```

The five rule reviewers are independent and start immediately. The merge
is the fan-in: it waits only for the slowest reviewer, dedupes by
(file, line, code), and orders the queue worst-first on the same four
dimensions the loop's diagnose phase uses — so a fleet verdict and a loop
finding are interchangeable, by construction.

## The repair pass: the loop inside the graph

`--review --fix` closes the circle — the fleet's findings become the
loop's queue, with the fleet itself as the verify gate:

```
   fleet finding ──► propose (exact rules only: RV011 · RV202 · RV204
                          │          + the engine's P/T/F/B codes)
                       apply
                          │
                verify: re-run the fleet
                ├─ target anchor gone?        (file, line, code)
                └─ nothing new appeared?      (fingerprint set)
                          │
         ┌────────────────┴──────────────────┐
      committed                            regressed / ineffective / unverifiable
         │                                   │
     keep the patch                       revert, byte-for-byte
         │                                   │
         └─────────────► ledger ◄────────────┘
                          │
        refresh the queue from reality ──► next finding (worst-first)
```

The tail is strictly serial: one patch at a time, verified before the
next. Two patches applied at once destroy the verify step's ability to say
which one caused what — the same rule GRAPH.md states for the loop.

## The rules the shape enforces

**Every reviewer speaks the finding contract.** A verdict must name a
file, a line, a machine code, a severity, and a message — a reviewer that
cannot anchor its finding is noise, the same way a check that cannot name
a file is a broken harness. The merge refuses nothing it cannot anchor.

**One creative node, and it never proposes patches.** The semantic
reviewer (RV4xx) reads each file with RAG context — symbol map plus
surrounding lines — and is skipped entirely when no model is configured,
so review degrades to the rule agents, never crashes. It is deliberately
absent from the repair pass: a fix judged by the model that proposed it is
not a gate, and the fleet has no deterministic scanner for RV4xx. Semantic
findings are reported for a human (or the repair loop with real checks),
never auto-applied.

**The queue refreshes from reality after every patch.** An earlier fix
shifts lines; a stale anchor would make the next rule read the wrong line
(or re-fix what was already healed). After every verify the queue is
rebuilt from the fleet's current findings, and new findings enter it — the
loop refreshes its findings between iterations for exactly this reason.

**Suppression and risk apply to everyone.** Generated code, style-in-test
findings, and complexity in domain-heavy files are dropped before the
queue — the same suppression rules as the loop — so the report is free of
the noise a raw scanner dump would ship, and the repair pass heals
worst-first, never in scan order.

**The gate's honesty is stated, not implied.** The verify gate proves the
defect class is gone from that line and nothing new appeared — not that
behavior is unchanged. The report's `noTests` line says so, exactly as the
loop qualifies a testless suite. A security fix that clears the scanner
but breaks behavior would pass the fleet gate; that is the strength of the
claim, stated in the output.

## What the concurrency buys

The five rule reviewers are regex/AST passes over the file set —
milliseconds — so their fan-in costs nothing. The only expensive node is
the semantic reviewer: one model call per file, capped at 20 by default
(`--review-max` to raise it), and its usage is reported with real token
and cost numbers. The fan-in waits only for the slowest reviewer, which is
the only unavoidable wait — the same arithmetic as the loop's observers.

## The fleet and the loop

Two passes, one shape. The fleet is **breadth** — many reviewers judging
the same code at once, merged and risk-ordered. The loop is **depth** —
one finding healed, verified, and remembered in the ledger. `--review`
runs the breadth pass and gates on it; `--review --fix` runs both: breadth
finds, depth heals, the fleet is the verify gate, and the ledger is the
shared memory that makes repetition safe — a dead end is tried once, then
quarantined for a human with its evidence attached.
