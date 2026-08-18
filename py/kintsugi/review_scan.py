#!/usr/bin/env python
"""The review fleet's rule agents as a CLI — one implementation, two engines.

The Python engine runs the fleet in-process (`scan_security`,
`scan_bug_patterns`, `scan_deps`). The TypeScript engine cannot parse
Python's AST, so it runs THIS script and parses the strict lines with its
own `parseReview` — the same relationship the engine already has with
lint_perf.py and lint_best.py: both engines point at the same Python
implementation, so findings are byte-identical by construction.

Line contract (one finding per line, consumed by parseReview in both
engines):

    <relpath>:<line>: <CODE> <severity> <message>

The severity rides in the line because the rule tables attach it per rule
(RV011 is blocker, RV202 is major, RV204 is minor) — the parser must
recover it, not derive it.

    python review_scan.py --agent security <source-root>
    python review_scan.py --agent strings  <source-root>
    python review_scan.py --agent bugs     <source-root>
    python review_scan.py --agent deps     <source-root>

Exit 0 even when findings exist — the engine parses the text, the exit
code carries nothing (unlike a check, a review agent has no "pass" state).
"""

import os
import sys

# The script lives in py/kintsugi/ — make the package importable no matter
# what cwd the engine runs it from.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from kintsugi.review import (
    scan_bug_patterns,
    scan_deps,
    scan_security,
    scan_string_literals,
)

_AGENTS = {
    "security": scan_security,
    "strings": scan_string_literals,
    "bugs": scan_bug_patterns,
    "deps": scan_deps,
}


def main(argv) -> int:
    agent = None
    root = None
    i = 0
    while i < len(argv):
        if argv[i] == "--agent" and i + 1 < len(argv):
            agent = argv[i + 1]
            i += 2
        elif not argv[i].startswith("--") and root is None:
            root = argv[i]
            i += 1
        else:
            i += 1
    if agent not in _AGENTS or not root:
        sys.stderr.write(
            "usage: review_scan.py --agent security|strings|bugs|deps <source-root>\n")
        return 2
    if not os.path.isdir(root):
        sys.stderr.write(f"review_scan.py: {root} is not a directory\n")
        return 2

    root = os.path.abspath(root)
    for f in _AGENTS[agent](root):
        rel = os.path.relpath(f["file"], root).replace("\\", "/")
        message = f.get("evidence", {}).get("message", "")
        print(f"{rel}:{f['line']}: {f['code']} {f['severity']} {message}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
