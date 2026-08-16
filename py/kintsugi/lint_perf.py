#!/usr/bin/env python
"""Performance-anti-pattern scanner — the Python engine's own `py:perf`
check, ported from CodeGuardian's performance agent into the strict-line
contract (one `path:line: CODE message` per finding, exit 1 when any exist).

Detection is AST-based (not line regex), so a call only counts when it
genuinely sits inside a loop body — the iterable of a `for` is executed
once and never flagged. P101 (hoist a constant re.compile above the loop)
and P103 (rewrite a pure append-loop as a comprehension) have exact repair
rules in the engine proposer. P104 (a blocking sleep) has no mechanical
edit — the delay *is* the behavior, and the verify gate re-runs checks
that cannot observe timing, so a "safe-looking" rewrite would sail
through unverified — therefore each P104 finding is classified at scan
time (async context, sleep(0) yield, constant pacing, computed backoff)
and surfaces quarantined with its decision, for a human or the model
proposer.

    python lint_perf.py <source-root>

Stdlib only.
"""

import ast
import os
import re
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, ValueError):
    pass

_SKIP = re.compile(
    r"(^|[\\/])(node_modules|dist|build|\.git|\.venv|venv|site-packages|"
    r"dist-packages|__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache|"
    r"\.tox|target)([\\/]|$)"
)


def _call_name(node):
    """A call's canonical name for the patterns we care about, else None."""
    f = node.func
    if isinstance(f, ast.Attribute):
        base = f.value
        if isinstance(base, ast.Name):
            if f.attr == "compile" and base.id == "re":
                return "re.compile"
            if f.attr == "append":
                return "list.append"
            if f.attr == "sleep" and base.id == "time":
                return "time.sleep"
    return None


# P104 is deliberately never auto-repaired (the delay is the behavior;
# the gate cannot check timing), so the finding itself carries the
# decision. The four classes a blocking sleep can belong to:
def _sleep_class(call, parent):
    # The nearest enclosing function decides the async class — even a
    # sleep(0) blocks the event loop, so async wins over argument shape.
    # A sync function (or module level) falls through to the argument.
    cur = parent.get(call)
    while cur is not None:
        if isinstance(cur, ast.AsyncFunctionDef):
            return "async"
        if isinstance(cur, ast.FunctionDef):
            break
        cur = parent.get(cur)
    arg = call.args[0] if call.args else None
    if isinstance(arg, ast.Constant) and isinstance(arg.value, (int, float)):
        if arg.value == 0:
            return "zero"  # a scheduler yield, not a delay
        return "constant"  # pacing / polling / rate limiting
    return "computed"  # backoff or another deliberate dynamic delay


_SLEEP_MESSAGE = {
    "async": "blocking time.sleep inside a loop in an async function — the event "
             "loop freezes for the whole delay; the fix is 'await asyncio.sleep(...)' "
             "(needs intent — the verify gate cannot check timing)",
    "zero": "time.sleep(0) inside a loop is a scheduler yield (busy-wait), not a "
            "delay — intentional, keep",
    "constant": "constant-duration time.sleep inside a loop — the delay is the "
                "behavior (pacing, polling, rate limiting); no mechanical rewrite "
                "preserves it",
    "computed": "computed-duration time.sleep inside a loop (backoff?) — a "
                 "deliberate dynamic delay; review intent",
}


def scan_file(path: str, rel: str):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            source = fh.read()
        tree = ast.parse(source)
    except (OSError, SyntaxError):
        return []

    # A parent map so a sleep call can find its enclosing function and
    # classify itself (async context, sleep(0), constant, computed).
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

    out = []
    seen = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.For, ast.While)):
            continue
        for child in ast.walk(node):
            if not isinstance(child, ast.Call):
                continue
            name = _call_name(child)
            if not name:
                continue
            if (child.lineno, name) in seen:
                continue
            seen.add((child.lineno, name))
            if name == "time.sleep":
                code = 104
                message = _SLEEP_MESSAGE[_sleep_class(child, parent)]
            else:
                code = 101 if name == "re.compile" else 103
                message = {
                    "re.compile": "regex compiled inside a loop — hoist it above the loop",
                    "list.append": "list built with .append() inside a loop — a comprehension is faster",
                }[name]
            out.append(f"{rel}:{child.lineno}: P{code} {message}")
    return out


def main(argv):
    root = os.path.abspath(argv[1] if len(argv) > 1 else ".")
    findings = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if not _SKIP.search(os.path.relpath(os.path.join(dirpath, d), root).replace("\\", "/"))
        ]
        for fn in filenames:
            if not fn.endswith(".py"):
                continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root).replace("\\", "/")
            if _SKIP.search(rel):
                continue
            findings.extend(scan_file(full, rel))
    if findings:
        sys.stdout.write("\n".join(findings) + "\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
