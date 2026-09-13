"""The final report — same buckets and shape as the TypeScript engine:

  committed   — applied, verified, kept. The work.
  reverted    — tried and disproved by the checks (ineffective, regressed).
  escalated   — a real patch existed but touched a shared file, so it was
                reported instead of applied. A decision, not a failure.
  rejected    — had a patch that was neither committed nor escalated.
  quarantined — no candidate patch exists at all; surfaced for a human.
"""

import os

from .checks import has_test_runner


def summarise(state: dict, actionable_remaining):
    attempts = state["attempts"]
    committed = [a for a in attempts if a["outcome"] == "committed"]
    reverted = [a for a in attempts if a["outcome"] in ("ineffective", "regressed")]
    unverifiable = [a for a in attempts if a["outcome"] == "unverifiable"]
    quarantined = [a for a in unverifiable if a["patch"]["id"] == "none"]
    with_patch = [a for a in unverifiable if a["patch"]["id"] != "none"]
    escalated = [a for a in with_patch if a["patch"]["scope"] == "shared"]
    rejected = [a for a in with_patch if a["patch"]["scope"] != "shared"]

    # A finding that survives to the report answers "was there a repair?" from
    # the attempt ledger (live runs) or from the dry survey's stamp — the same
    # vocabulary the TypeScript engine uses.
    repair_by_fingerprint = {}
    for a in committed:
        repair_by_fingerprint[a["fingerprint"]] = "applied"
    for a in reverted:
        repair_by_fingerprint[a["fingerprint"]] = "attempted"
    for a in rejected:
        repair_by_fingerprint[a["fingerprint"]] = "attempted"
    for a in escalated:
        repair_by_fingerprint[a["fingerprint"]] = "escalated"
    for a in quarantined:
        repair_by_fingerprint[a["fingerprint"]] = "none"

    findings = []
    for f in state["findings"]:
        dry = f.get("dryStatus")
        # The dry survey says `patchable`; the report says `proposed`.
        if dry == "patchable":
            dry = "proposed"
        findings.append({**f, "repair": dry or repair_by_fingerprint.get(f["fingerprint"], "none")})

    return {
        "runId": state["id"],
        "status": state["status"],
        "iterations": state["iteration"],
        "committed": committed,
        "reverted": reverted,
        "escalated": escalated,
        "rejected": rejected,
        "quarantined": quarantined,
        "findings": findings,
        "findingsRemaining": len(state["findings"]),
        "actionableRemaining": len(actionable_remaining),
        # The suite has no test runner — the verify gate could only prove
        # typecheck/lint, not behavior. Same key and semantics as the
        # TypeScript engine (the parity test asserts the reports are
        # byte-identical), so machine consumers cannot misread "clean"
        # as "tests pass".
        "noTests": not has_test_runner(state["config"]["checks"]),
    }


def _rel(source_root: str, f: str) -> str:
    return os.path.relpath(os.path.abspath(f), os.path.abspath(source_root)).replace("\\", "/")


def summary_lines(s: dict, source_root: str):
    lines = [
        f"{s['status'].upper()} after {s['iterations']} iteration(s)",
        f"{len(s['committed'])} committed · {len(s['reverted'])} reverted · "
        f"{len(s['escalated'])} escalated · {len(s['rejected'])} rejected · "
        f"{len(s['quarantined'])} quarantined",
        f"{s['actionableRemaining']} actionable finding(s) remaining",
    ]
    if s.get("noTests"):
        lines.append("⚠ no test runner in the suite — verify gate proved typecheck/lint only, not behavior")

    for a in s["committed"]:
        file = a["patch"]["file"]
        lines.append(f"✓ {a['patch']['rationale']}{f'  ({_rel(source_root, file)})' if file else ''}")
    for a in s["escalated"]:
        lines.append(f"↥ ESCALATED {a['patch']['rationale']}  ({_rel(source_root, a['patch']['file'])})")
    for a in s["quarantined"]:
        lines.append(f"? {a['patch']['rationale']}")
    return lines


def _finding_json(f: dict, source_root: str) -> dict:
    """Per-finding detail, key-for-key with the TypeScript engine's report.
    Keys TS omits (undefined) are omitted here too — the parity test asserts
    the two JSON reports are identical."""
    entry = {
        "check": f["check"],
        "severity": f["severity"],
        "summary": f["summary"],
        "repair": f.get("repair", "none"),
    }
    if f.get("file"):
        entry["file"] = _rel(source_root, f["file"])
    if f.get("line"):
        entry["line"] = f["line"]
    if f.get("code"):
        entry["code"] = f["code"]
    return entry


def report_json(s: dict, source_root: str):
    return {
        "runId": s["runId"],
        "status": s["status"],
        "iterations": s["iterations"],
        "committed": [
            {"rationale": a["patch"]["rationale"], "file": _rel(source_root, a["patch"]["file"])}
            for a in s["committed"]
        ],
        "reverted": [
            {"outcome": a["outcome"], "rationale": a["patch"]["rationale"],
             "file": _rel(source_root, a["patch"]["file"])}
            for a in s["reverted"]
        ],
        "escalated": [
            {"rationale": a["patch"]["rationale"], "file": _rel(source_root, a["patch"]["file"])}
            for a in s["escalated"]
        ],
        "quarantined": [{"finding": a["fingerprint"]} for a in s["quarantined"]],
        "findings": [_finding_json(f, source_root) for f in s["findings"]],
        "findingsRemaining": s["findingsRemaining"],
        "actionableRemaining": s["actionableRemaining"],
        "noTests": s["noTests"],
    }


def exit_code_for(s: dict, quarantined_ok: bool) -> int:
    """0 when nothing actionable remains (or only quarantined, with
    --quarantined-ok)."""
    if s["findingsRemaining"] == 0:
        return 0
    if quarantined_ok and s["actionableRemaining"] == 0:
        return 0
    return 1


# ------------------------------------------------------------- review fleet

# The review report — CodeGuardian's review-only output, rebuilt on the
# engine's report conventions. `--review` writes nothing to the repo; the
# report is the entire deliverable.


def review_json(report: dict, source_root: str) -> dict:
    """Machine-readable review report: every finding with its file, line,
    code, severity, reviewer, message and risk score."""
    findings = []
    for f in report["findings"]:
        entry = {
            "file": _rel(source_root, f["file"]),
            "line": f.get("line"),
            "code": f.get("code"),
            "severity": f.get("severity"),
            "agent": f.get("agent") or f.get("check"),
            "message": f.get("evidence", {}).get("message", ""),
            "risk": (f.get("risk") or {}).get("level", ""),
        }
        if f.get("repair"):
            entry["repair"] = f["repair"]
        if f.get("suggestion"):
            entry["suggestion"] = f["suggestion"]
        findings.append(entry)
    return {
        "files": report["files"],
        "findings": findings,
        "count": len(findings),
        "byAgent": report["agents"],
        "engineReviewers": report["engineReviewers"],
        "semantic": report["semantic"],
    }


_HTML_ESCAPE = str.maketrans({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"})


def review_markdown(report: dict, source_root: str) -> str:
    """Human review report — findings grouped blocker → major → minor, each
    with its file:line anchor, reviewer, risk level, and the offending
    line, so a human (or the repair loop's planner) can act on it."""
    out = []
    out.append("# Kintsugi review fleet")
    out.append("")
    findings = report["findings"]
    counts = ", ".join(f"{a} {c}" for a, c in sorted(report["agents"].items()))
    head = f"{report['files']} file(s) reviewed · {len(findings)} finding(s)"
    if counts:
        head += f" · {counts}"
    out.append(head)
    sem = report["semantic"]
    if sem.get("skipped"):
        out.append("Semantic reviewer: skipped — no model configured (set ANTHROPIC_API_KEY)")
    elif sem.get("files"):
        out.append(f"Semantic reviewer: {sem['files']} file(s) · "
                   f"{sem.get('tokens', 0)} tokens · ${sem.get('cost', 0):.3f}")
    if report["dropped"]:
        out.append(f"Suppressed: {report['dropped']} finding(s) — generated code, "
                   "style in tests, or domain complexity")
    out.append("")

    groups = {}
    for f in findings:
        groups.setdefault(f["severity"], []).append(f)
    for sev in ("blocker", "major", "minor"):
        group = groups.get(sev) or []
        if not group:
            continue
        out.append(f"## {sev.upper()} ({len(group)})")
        for f in group:
            rel = _rel(source_root, f["file"])
            code = f.get("code") or ""
            message = f.get("evidence", {}).get("message", "")
            agent = f.get("agent") or f.get("check")
            risk = (f.get("risk") or {}).get("level", "")
            out.append(f"\n- **{code}** `{rel}:{f.get('line')}` — {message} "
                       f"[{agent} · {risk}]")
            snippet = f.get("evidence", {}).get("snippet")
            if snippet:
                out.append(f"  ```\n  {snippet}\n  ```")
            if f.get("suggestion"):
                out.append(f"  → {f['suggestion']}")
    if not findings:
        out.append("No findings — the fleet is quiet.")
    out.append("")
    return "\n".join(out)


def review_html(report: dict, source_root: str) -> str:
    """Self-contained HTML report (no external assets) — the CodeGuardian
    report.html shape, rebuilt for the fleet. Escaped throughout."""
    findings = report["findings"]
    rows = []
    for f in findings:
        rel = _rel(source_root, f["file"])
        code = (f.get("code") or "").translate(_HTML_ESCAPE)
        message = (f.get("evidence", {}).get("message", "")).translate(_HTML_ESCAPE)
        snippet = (f.get("evidence", {}).get("snippet", "")).translate(_HTML_ESCAPE)
        agent = (f.get("agent") or f.get("check") or "").translate(_HTML_ESCAPE)
        risk = (f.get("risk") or {}).get("level", "").translate(_HTML_ESCAPE)
        suggestion = (f.get("suggestion") or "").translate(_HTML_ESCAPE)
        sev = (f.get("severity") or "minor").translate(_HTML_ESCAPE)
        rows.append(
            f'<tr class="{sev}"><td><span class="sev">{sev}</span></td>'
            f'<td><code>{code}</code></td>'
            f'<td><code>{rel}:{f.get("line")}</code></td>'
            f'<td>{message}</td>'
            f'<td>{agent}</td><td>{risk}</td></tr>'
        )
        if snippet:
            rows.append(
                f'<tr class="{sev} snippet"><td></td><td colspan="5">'
                f'<pre>{snippet}</pre></td></tr>'
            )
        if suggestion:
            rows.append(
                f'<tr class="{sev} suggestion"><td></td><td colspan="5">'
                f'→ {suggestion}</td></tr>'
            )
    counts = "".join(
        f'<span class="agent">{a.translate(_HTML_ESCAPE)}: {c}</span>'
        for a, c in sorted(report["agents"].items())
    )
    sem = report["semantic"]
    if sem.get("skipped"):
        sem_line = "Semantic reviewer skipped (no model configured)"
    elif sem.get("files"):
        sem_line = (f"Semantic reviewer: {sem['files']} file(s), "
                    f"{sem.get('tokens', 0)} tokens, ${sem.get('cost', 0):.3f}")
    else:
        sem_line = "Semantic reviewer: not run"
    return (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        "<title>Kintsugi review</title><style>"
        "body{font-family:system-ui,sans-serif;margin:2rem;color:#1a1a1a}"
        "h1{font-size:1.4rem}.agent{margin-right:1rem;font-size:.85rem;color:#555}"
        "table{border-collapse:collapse;width:100%;margin-top:1rem}"
        "td,th{border:1px solid #ddd;padding:.4rem .6rem;font-size:.9rem;"
        "vertical-align:top;text-align:left}"
        "pre{white-space:pre-wrap;margin:0;font-size:.8rem;color:#444}"
        ".blocker .sev{color:#c00;font-weight:700}.major .sev{color:#d2691e;"
        "font-weight:700}.minor .sev{color:#888}"
        "tr.snippet td{background:#f7f7f7}.tr.suggestion td{color:#333}"
        "</style></head><body>"
        f"<h1>Kintsugi review fleet — {report['files']} file(s), "
        f"{len(findings)} finding(s)</h1><div>{counts}</div><div>{sem_line}</div>"
        "<table><thead><tr><th>severity</th><th>code</th><th>location</th>"
        "<th>message</th><th>reviewer</th><th>risk</th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table></body></html>"
    )
