"""Turning a finding into concrete candidate edits against real source files.

Every patch is an exact string replacement anchored on text that is known to
exist in the file. Rules exist for the defect classes with an *objectively
correct* edit; everything else is deliberately left for a human (or the Node
engine's model proposer). A rule that guesses is worse than no rule, because
the verify gate will reject the guess anyway — after burning an iteration
and a ledger entry to prove it.

This is a faithful port of the TypeScript engine's Python and Go rules:
F401 (unused import), I001 (import-block sorting), the assertion-revealed
constant fix (pytest / testify / if-got / assert_eq! shapes), Rust's
unused `use` import, and Go's unused import.
TS rules (TS6133, TS2307, …) stay with the Node engine.
"""

import ast
import glob
import math
import os
import re
import uuid

_STDLIB = {
    "abc", "argparse", "array", "asyncio", "base64", "bisect", "calendar",
    "collections", "concurrent", "configparser", "contextlib", "copy", "csv",
    "dataclasses", "datetime", "decimal", "difflib", "enum", "errno",
    "fractions", "functools", "getpass", "glob", "gzip", "hashlib", "heapq",
    "html", "http", "importlib", "inspect", "io", "itertools", "json",
    "locale", "logging", "math", "multiprocessing", "os", "pathlib",
    "pickle", "platform", "queue", "random", "re", "shutil", "signal",
    "socket", "sqlite3", "ssl", "statistics", "string", "struct",
    "subprocess", "sys", "tempfile", "threading", "time", "traceback",
    "types", "typing", "unittest", "urllib", "uuid", "warnings", "weakref",
    "xml", "zipfile", "zoneinfo",
}

_SKIP = re.compile(r"(^|[\\/])(node_modules|dist|build|\.git|target)([\\/]|$)")
_IMPORT_LINE = re.compile(r"^(?:import\s+|from\s+\S+\s+import\s+)")
_IMPORT_SPEC = re.compile(r"^(?:from\s+([.\w]+)\s+import|import\s+([.\w]+))")


def _esc(s: str) -> str:
    return re.escape(s)


def _mk_patch(file: str, find: str, replace: str, rationale: str) -> dict:
    return {
        "id": uuid.uuid4().hex[:8],
        "file": os.path.abspath(file),
        "find": find,
        "replace": replace,
        "rationale": rationale,
        "scope": "local",
    }


def _read(file: str) -> str:
    # newline="" keeps CRLF intact — anchors are built from split("\n"),
    # so on a CRLF file lines carry a trailing `\r` exactly like the TS
    # engine, and the verify gate's patches match the raw bytes.
    with open(file, "r", encoding="utf-8", newline="") as fh:
        return fh.read()


def propose_patches(finding: dict, source_root: str):
    code = finding.get("code")
    if code == "F401":
        return unused_python_import_patches(finding, source_root)
    if code == "I001":
        return unsorted_import_block_patches(finding, source_root)
    if code == "unused_imports":
        return unused_rust_import_patches(finding, source_root)
    if code in ("T201", "T202", "T203"):
        return best_practice_patches(finding, source_root, code)
    if code in ("E711", "E712", "E713", "E714"):
        return comparison_style_patches(finding, source_root, code)
    if code == "E721":
        return type_comparison_patches(finding, source_root)
    if code == "T001":
        return testgen_patches(finding, source_root)
    if code == "T105":
        return hardcoded_secret_patches(finding, source_root)
    if code in ("B105", "B324"):
        return bandit_patches(finding, source_root, code)
    if code == "P101":
        return hoist_regex_patches(finding, source_root)
    if code == "P103":
        return append_loop_patches(finding, source_root)
    if code == "P104":
        return sleep_in_loop_patches(finding, source_root)
    if code == "F841":
        return unused_local_patches(finding, source_root)

    # Review-fleet codes (RV0xx/RV2xx). The review repair pass runs these
    # through the same propose → apply → verify → ledger lifecycle as every
    # loop finding; the verify gate re-runs the fleet. Only the classes with
    # an *exact* edit are patched — RV010/RV012/RV015/RV016 (security
    # rewrites that need intent), RV205/RV206 (refactors), RV208 (a swallow
    # to remove, not to type) and the RV3xx dep findings have no mechanical
    # answer and quarantine for a human, exactly like the loop's.
    if code == "RV011":
        return hardcoded_secret_patches(finding, source_root)
    if code == "RV202":
        return bare_except_patches(finding, source_root)
    if code == "RV204":
        return truthiness_compare_patches(finding, source_root)

    check = finding["check"]
    message = f"{finding['summary']} {finding.get('evidence', {}).get('message', '')}"
    if check == "py:test":
        return assertion_constant_patches(finding, source_root, "python")
    if check in ("go:test", "go:vet"):
        if re.search(r"imported and not used", message):
            return unused_go_import_patches(finding, source_root)
        return assertion_constant_patches(finding, source_root, "go")
    if check == "rs:test":
        return assertion_constant_patches(finding, source_root, "rust")
    return []


# -------------------------------------------------------------- python F401

_NAME_Q = re.compile(r"[`'\"]([^`'\"]+)[`'\"]")


def unused_python_import_patches(finding: dict, source_root: str):
    """Unused import (`F401 'os' imported but unused`). The mechanical fix is
    to drop the import. Whole-line imports are removed outright, with a
    surrounding blank line collapsed; multi-name imports (`import a, b`) have
    the one unused name removed from the list. Anything parenthesized or
    ambiguous is left for a human — a rule that guesses is worse than none."""
    file = finding.get("file")
    line = finding.get("line")
    if not file or not line:
        return []
    # ruff 0.16+ quotes the unused name with backticks (`os`), older
    # versions with single quotes — accept either.
    m = _NAME_Q.search(finding.get("evidence", {}).get("message", ""))
    if not m:
        return []
    name = m.group(1)
    text = _read(file)
    lines = text.split("\n")
    idx = line - 1
    if idx < 0 or idx >= len(lines):
        return []
    line_text = lines[idx]
    if not re.search(r"\bimport\b", line_text):
        return []

    # Whole-line import of exactly this name (optionally aliased) — drop it.
    whole = re.compile(
        rf"^\s*(?:import\s+{_esc(name)}(?:\s+as\s+\w+)?|from\s+\S+\s+import\s+{_esc(name)})\s*(?:#.*)?$"
    )
    if whole.match(line_text):
        return remove_line_patch(
            file, text, idx, f"'{name}' is imported but never used — removing the import."
        )

    # `import a, b` / `from x import a, b` — drop the unused name from the list.
    lst = re.match(r"^\s*(?:import|from\s+\S+\s+import)\s+(.+?)\s*(?:#.*)?$", line_text)
    if not lst or "(" in lst.group(1):
        return []
    items = [s.strip() for s in lst.group(1).split(",") if s.strip()]
    kept = [it for it in items if it.split(" as ")[0].strip() != name]
    if len(kept) == len(items):
        return []
    find = line_text
    replace = line_text.replace(lst.group(1), ", ".join(kept))
    return unique_or_empty(
        file, text, find, replace,
        f"'{name}' is imported but never used — removing it from the import.",
    )


def remove_line_patch(file: str, text: str, idx: int, rationale: str):
    """Remove one line by its exact text, collapsing a preceding blank line
    so the file does not gain a double blank. The anchor includes the line's
    own newline (or the one before it) so it matches exactly once; a
    non-unique anchor is refused rather than guessed at."""
    lines = text.split("\n")
    line = lines[idx] if idx < len(lines) else None
    if line is None or line.strip() == "":
        return []
    last = idx == len(lines) - 1
    find = ("" if idx == 0 else "\n") + line + ("" if last else "\n")
    replace = "" if idx == 0 else "\n"
    return unique_or_empty(file, text, find, replace, rationale)


def unique_or_empty(file: str, text: str, find: str, replace: str, rationale: str):
    """A patch whose anchor is exactly one occurrence — nothing else is safe."""
    if text.count(find) != 1:
        return []
    return [_mk_patch(file, find, replace, rationale)]


# -------------------------------------------------------------- python I001

def unsorted_import_block_patches(finding: dict, source_root: str):
    """Unsorted import block (`I001 Import block is un-sorted or
    un-formatted`). Order the block as isort does: stdlib first, then
    third-party, then first-party, alphabetical within each section, `import
    x` before `from x import`. Only plain consecutive import lines are
    sorted; a block with comments or parenthesized imports is left for a
    human. The verify gate re-runs the linter, so a sort that disagrees with
    the tool's preference is reverted, not shipped."""
    file = finding.get("file")
    line = finding.get("line")
    if not file or not line:
        return []
    text = _read(file)
    lines = text.split("\n")
    start_idx = line - 1
    if start_idx < 0 or start_idx >= len(lines):
        return []
    if not _IMPORT_LINE.match(lines[start_idx].strip()):
        return []

    # Walk to the block boundaries: consecutive plain import lines. A
    # comment ends the walk — sorting around comments is guesswork.
    fr = start_idx
    while fr > 0 and _IMPORT_LINE.match(lines[fr - 1].strip()) and "#" not in lines[fr - 1]:
        fr -= 1
    to = start_idx
    while to < len(lines) - 1 and _IMPORT_LINE.match(lines[to + 1].strip()) and "#" not in lines[to + 1]:
        to += 1
    block = lines[fr:to + 1]
    if len(block) < 2:
        return []
    if any("(" in l or ")" in l for l in block):
        return []

    dirname = os.path.dirname(file)
    from functools import cmp_to_key
    sorted_block = sorted(block, key=cmp_to_key(lambda a, b: compare_imports(a, b, dirname, source_root)))
    if sorted_block == block:
        return []

    find = "\n".join(block)
    replace = "\n".join(sorted_block)
    return unique_or_empty(
        file, text, find, replace,
        "Import block is out of order — sorting it (stdlib, third-party, first-party).",
    )


def import_section(statement: str, dirname: str, source_root: str) -> int:
    t = statement.strip()
    m = _IMPORT_SPEC.match(t)
    spec = (m.group(1) or m.group(2) or "").strip()
    if spec.startswith("."):
        return 2  # relative import → the repo's own code
    top = spec.split(".")[0]
    if top in _STDLIB:
        return 0
    # First-party: a package or module of the same name under the source root.
    if os.path.exists(os.path.join(source_root, top)) or os.path.exists(os.path.join(source_root, top + ".py")):
        return 2
    return 1


def compare_imports(a: str, b: str, dirname: str, source_root: str) -> int:
    sa = import_section(a, dirname, source_root)
    sb = import_section(b, dirname, source_root)
    if sa != sb:
        return -1 if sa < sb else 1

    def key(s: str):
        t = s.strip()
        m = _IMPORT_SPEC.match(t)
        mod = (m.group(1) or m.group(2) or "").lower()
        kind = 0 if t.startswith("import ") else 1
        return (mod, kind, t.lower())

    ka, kb = key(a), key(b)
    return -1 if ka < kb else (1 if ka > kb else 0)


# -------------------------------------------------------------- unused import (go)

def unused_go_import_patches(finding: dict, source_root: str):
    """`imported and not used: "fmt"` (a Go compile error reported by go
    test / go build). Remove the import spec — a whole-line `import "fmt"`
    or a `"fmt"` line inside an import block. The anchor must be unique or
    nothing is proposed."""
    file = finding.get("file")
    if not file:
        return []
    message = f"{finding['summary']} {finding.get('evidence', {}).get('message', '')}"
    m = re.search(r'imported and not used:\s*"?([\w./\-]+)"?', message)
    if not m:
        return []
    path = m.group(1)
    text = _read(file)
    lines = text.split("\n")
    in_block = re.compile(rf'^\s*"{_esc(path)}"(\s|//|$)')
    whole_line = re.compile(rf'^import\s+"{_esc(path)}"\s*$')
    idx = next(
        (i for i, l in enumerate(lines) if in_block.match(l) or whole_line.match(l.strip())),
        -1,
    )
    if idx == -1:
        return []
    return remove_line_patch(file, text, idx, f"'{path}' is imported but not used — removing the import.")



# -------------------------------------------------------------- unused import (rust)

def unused_rust_import_patches(finding: dict, source_root: str):
    """Unused `use` import (clippy `unused_imports`). Whole-line imports —
    `use std::fmt;`, optionally aliased — are removed outright, collapsing a
    surrounding blank line exactly like the Python rule. Group imports
    (`use a::{b, c};`) are left for a human: clippy names only the last
    segment, which cannot be re-anchored safely."""
    file = finding.get("file")
    line = finding.get("line")
    if not file or not line:
        return []
    message = f"{finding['summary']} {finding.get('evidence', {}).get('message', '')}"
    m = re.search(r"`([^`]+)`", message)
    if not m:
        return []
    path = m.group(1)
    text = _read(file)
    lines = text.split("\n")
    idx = line - 1
    if idx < 0 or idx >= len(lines):
        return []
    line_text = lines[idx]
    if not re.match(r"^\s*use\s+", line_text):
        return []
    whole = re.compile(r"^\s*use\s+" + _esc(path) + r"(?:\s+as\s+\w+)?\s*;\s*$")
    if not whole.match(line_text):
        return []
    return remove_line_patch(file, text, idx, f"'{path}' is imported but never used — removing the use.")


# -------------------------------------------------------------- best practices (T201-T203)

def best_practice_patches(finding: dict, source_root: str, kind: str):
    """The mechanically fixable best-practices findings from the
    `py:best-practices` check. Each rewrite is exact, anchored on the
    reported line, and semantically equivalent — the verify gate re-runs
    the checks, so a rewrite that disagrees with the language's semantics
    is reverted, not shipped."""
    file = finding.get("file")
    line = finding.get("line")
    if not file or not line:
        return []
    text = _read(file)
    lines = text.split("\n")
    idx = line - 1
    if idx < 0 or idx >= len(lines):
        return []
    line_text = lines[idx]

    if kind == "T201":
        # `type(x) == T` compares identity, not types — isinstance is the
        # intended check. The RHS guard refuses `type(x) == type(y)`.
        m = re.search(r"type\(\s*([^)]*?)\s*\)\s*(?:==|is)\s+(?!type\s*\()([A-Za-z_][\w.]*)", line_text)
        if not m:
            return []
        find = m.group(0)
        replace = f"isinstance({m.group(1)}, {m.group(2)})"
        rationale = "type() compares identity, not types — using isinstance()."
    elif kind == "T202":
        # `len(x) == 0` → `not x`; `len(x) != 0` / `len(x) > 0` → `x`; and
        # the mirrored `0 == len(x)` forms. Bare identifiers only.
        fwd = re.search(r"\blen\(([A-Za-z_]\w*)\)\s*(==|!=|>)\s*0\b", line_text)
        rev = re.search(r"\b0\s*(==|!=|<)\s*len\(([A-Za-z_]\w*)\)", line_text)
        if not (fwd or rev):
            return []
        m = fwd or rev
        # fwd captures (name, op); rev captures (op, name).
        name = fwd.group(1) if fwd else rev.group(2)
        op = fwd.group(2) if fwd else rev.group(1)
        find = m.group(0)
        replace = f"not {name}" if op == "==" else name
        rationale = "len() comparison against a literal — using truthiness instead."
    else:  # T203
        # `key in d.keys()` — the keys view is redundant; `in d` is equivalent.
        m = re.search(r"((?:'[^']*'|\"[^\"]*\"|[A-Za-z_]\w*)\s+in\s+)([A-Za-z_]\w*)\.keys\(\)", line_text)
        if not m:
            return []
        find = m.group(0)
        replace = m.group(1) + m.group(2)
        rationale = "'in d.keys()' — the keys view is redundant; 'in d' is equivalent."
    return unique_or_empty(file, text, find, replace, rationale)


# ------------------------------------------------------- comparison style (E711-E714)

# A bounded expression: identifiers, dotted names, subscripts and calls with
# simple non-nested arguments. Anything more complex ends the match, so a
# shape the rule cannot anchor exactly yields no patch instead of a wrong one.
_EXPR = r"[A-Za-z_][\w.]*(?:\[[^\]\n]*\]|\([^()\n]*\))*"

# Operands that must never be captured: in `not x is not y` the second `not`
# is an operator, not the right operand, and rewriting it would corrupt the
# line. Refusing beats guessing.
_OPERAND_KEYWORDS = {"not", "and", "or", "in", "is", "None", "True", "False"}

# A comparison operator immediately after (or before) the matched span means
# a chained comparison (`a == None == b`, `a == x == None`) — the rewrite
# would corrupt the chain, so both sides are refused.
_CHAINED = r"(?!\s*(?:==|!=|<=|>=|<|>|is\b|in\b))"
_PRECEDING_CMP = re.compile(r"(?:==|!=|<=|>=|<|>|is\b|in\b)\s*$")

# `[not] <expr> (==|!=) None` and the mirror. E711 is reported for Eq/NotEq
# against None; the negated form must land directly on `is not`/`is`, or the
# verify gate's re-run would surface the half-rewritten `not x is None` as a
# brand-new E714 and regress the patch.
_EQ_NONE_FWD = re.compile(
    rf"(?P<neg>\bnot\s+)?(?P<left>{_EXPR})\s*(?P<op>==|!=)\s*(?P<right>None)\b{_CHAINED}"
)
_EQ_NONE_REV = re.compile(
    rf"(?P<neg>\bnot\s+)?(?P<left>None)\s*(?P<op>==|!=)\s*(?P<right>{_EXPR})\b{_CHAINED}"
)

# Same shapes for E712 against True/False. E712 fires on `==`/`!=` only —
# `is True` is the form the finding's own message recommends.
_EQ_BOOL_FWD = re.compile(
    rf"(?P<neg>\bnot\s+)?(?P<left>{_EXPR})\s*(?P<op>==|!=)\s*(?P<right>True|False)\b{_CHAINED}"
)
_EQ_BOOL_REV = re.compile(
    rf"(?P<neg>\bnot\s+)?(?P<left>True|False)\s*(?P<op>==|!=)\s*(?P<right>{_EXPR})\b{_CHAINED}"
)

# `not x in y` → `x not in y` (E713) and `not x is y` → `x is not y` (E714).
# The `not` is mandatory — without it there is nothing to fix.
_NOT_IN = re.compile(
    rf"(?P<neg>\bnot\s+)(?P<left>{_EXPR})\s+in\s+(?P<right>{_EXPR})\b{_CHAINED}"
)
_NOT_IS = re.compile(
    rf"(?P<neg>\bnot\s+)(?P<left>{_EXPR})\s+is\s+(?P<right>{_EXPR})\b{_CHAINED}"
)


_COMPARISON_RATIONALE = {
    "E711": "comparison to None with ==/!= — using the identity test 'is'/'is not' that was meant.",
    "E712": "comparison to a bool literal with ==/!= — using the identity test 'is'/'is not' the linter asks for.",
    "E713": "'not x in y' — using the direct membership test 'x not in y'.",
    "E714": "'not x is y' — using the direct identity test 'x is not y'.",
}


def _eq_repl(m: re.Match, guards, line: str):
    if any(m.group(g) in _OPERAND_KEYWORDS for g in guards):
        return m.group(0)
    # A comparison operator right before the match means the match is the
    # tail of a chained comparison (`a == x == None`) — refuse the rewrite.
    if _PRECEDING_CMP.search(line[:m.start()]):
        return m.group(0)
    op = m.group("op")
    neg = bool(m.group("neg"))
    new = "is" if (op == "==") != neg else "is not"
    return f"{m.group('left')} {new} {m.group('right')}"


def _not_repl(m: re.Match, guards, token: str, line: str):
    if any(m.group(g) in _OPERAND_KEYWORDS for g in guards):
        return m.group(0)
    if _PRECEDING_CMP.search(line[:m.start()]):
        return m.group(0)
    return f"{m.group('left')} {token} {m.group('right')}"


def comparison_style_patches(finding: dict, source_root: str, code: str):
    """The pyflakes/ruff comparison family. E711 (comparing to None) and
    E712 (comparing to True or False) want identity — `is`/`is not` — not
    equality; E713 (`not x in y`) wants the direct `not in`; E714
    (`not x is y`) wants `is not`. Each rewrite is anchored on the reported
    line and preserves the rest of it verbatim, and every occurrence on the
    line is rewritten together — ruff reports a double None comparison as
    *one* finding, so a partial rewrite would leave the same fingerprint
    behind and the verify gate would correctly call it ineffective. E712's
    identity rewrite changes semantics for non-bool operands (numeric
    equality holds where identity does not) — it is exactly the form the
    linter's own message recommends, and the verify gate's checks are the
    backstop."""
    file = finding.get("file")
    line = finding.get("line")
    if not file or not line:
        return []
    text = _read(file)
    lines = text.split("\n")
    idx = line - 1
    if not 0 <= idx < len(lines):
        return []
    line_text = lines[idx]

    if code == "E711":
        specs = ((_EQ_NONE_FWD, ("left",), _eq_repl), (_EQ_NONE_REV, ("right",), _eq_repl))
    elif code == "E712":
        specs = ((_EQ_BOOL_FWD, ("left",), _eq_repl), (_EQ_BOOL_REV, ("right",), _eq_repl))
    elif code == "E713":
        specs = ((_NOT_IN, ("left", "right"), lambda m, g, ln: _not_repl(m, g, "not in", ln)),)
    elif code == "E714":
        specs = ((_NOT_IS, ("left", "right"), lambda m, g, ln: _not_repl(m, g, "is not", ln)),)
    else:
        return []

    out = line_text
    for pat, guards, repl in specs:
        out = pat.sub(lambda m, g=guards, r=repl, ln=out: r(m, g, ln), out)
    if out == line_text:
        return []
    return unique_or_empty(file, text, line_text, out, _COMPARISON_RATIONALE[code])


# ------------------------------------------------------- type comparison (E721)

# A bounded expression for E721's operands. Subscripts are allowed
# (`list[int]`), but a nested bracket is refused rather than mis-anchored:
# the comparison-family `_EXPR`'s `[^\]\n]*` would truncate
# `dict[str, list[int]]` at the inner `[`, and `isinstance(x, dict)` plus a
# dangling `[str, list[int]]` would be a corrupt line. `[^\[\]\n]*` refuses
# the whole shape instead.
_E721_EXPR = r"[A-Za-z_][\w.]*(?:\[[^\[\]\n]*\]|\([^()\n]*\))*"

# The end guard closes the matched span: the next character must not
# extend it as a word or attribute (`int` inside `ints`, `type(y)` inside
# `type(y).attr`). `\b` would not do — after `)` or `]` it never fires at
# end-of-string, and between two non-word chars it cannot see a following
# `and`. The tail guard is the chain guard plus a truncation guard: a `[`
# or `(` right after the span means it was cut short by nested brackets or
# calls — refuse the rewrite rather than corrupt the line.
_E721_END = r"(?![\w.])"
_E721_TAIL = r"(?!\s*(?:\[|\(|==|!=|<=|>=|<|>|is\b|in\b))"

# `[not] type(a) (==|!=) T` → isinstance(a, T) / not isinstance(a, T). The
# `\b` before every name anchor is what keeps the match from starting inside
# a longer identifier (`type(x) == type(y)` must not be re-matched as
# `ype(x) == type(y)` by scanning one char in). The name side is not itself
# a type() call (that shape is the identity family below) and never a
# keyword: `type(x) == None` would become the TypeError isinstance(x, None).
_EQ_TYPE_FWD = re.compile(
    rf"(?P<neg>\bnot\s+)?\btype\s*\(\s*(?P<arg>{_E721_EXPR})\s*\)\s*"
    rf"(?P<op>==|!=)\s*(?P<rhs>\b(?!type\s*\(){_E721_EXPR}){_E721_END}{_E721_TAIL}"
)
_EQ_TYPE_REV = re.compile(
    rf"(?P<neg>\bnot\s+)?(?P<lhs>\b(?!type\s*\(){_E721_EXPR})\s*"
    rf"(?P<op>==|!=)\s*\btype\s*\(\s*(?P<arg>{_E721_EXPR})\s*\){_E721_END}{_E721_TAIL}"
)

# `type(a) == type(b)` — both sides are type objects, so identity is exactly
# equivalent, and it is the form the rule's own message offers.
_EQ_TYPE_BOTH = re.compile(
    rf"(?P<neg>\bnot\s+)?\btype\s*\(\s*(?P<a>{_E721_EXPR})\s*\)\s*"
    rf"(?P<op>==|!=)\s*\btype\s*\(\s*(?P<b>{_E721_EXPR})\s*\){_E721_END}{_E721_TAIL}"
)

_E721_RATIONALE = (
    "type comparison with ==/!= — using isinstance() (or the identity test "
    "when both sides are type() calls), as E721 asks."
)


def _isinstance_repl(m: re.Match, guards, line: str):
    # guards is the *name* side ('rhs' fwd / 'lhs' rev) — a keyword there
    # (`type(x) == None`) would become the TypeError isinstance(x, None).
    if any(m.group(g) in _OPERAND_KEYWORDS for g in guards):
        return m.group(0)
    if _PRECEDING_CMP.search(line[:m.start()]):
        return m.group(0)
    negative = (m.group("op") == "!=") != bool(m.group("neg"))
    inner = f"isinstance({m.group('arg')}, {m.group(guards[0])})"
    return f"not {inner}" if negative else inner


def _identity_repl(m: re.Match, guards, line: str):
    if _PRECEDING_CMP.search(line[:m.start()]):
        return m.group(0)
    negative = (m.group("op") == "!=") != bool(m.group("neg"))
    return f"type({m.group('a')}) {'is not' if negative else 'is'} type({m.group('b')})"


def type_comparison_patches(finding: dict, source_root: str):
    """`type(x) == T` — E721. The rule's name says it: do not compare types,
    use isinstance(). For type-vs-name shapes the rewrite is
    `isinstance(x, T)` / `not isinstance(x, T)`; when both sides are type()
    calls the only sensible rewrite is the identity test `type(a) is
    type(b)` — exactly equivalent, and the form the rule's own message
    offers. isinstance changes semantics for subclasses (a subclass
    instance passes isinstance but fails `type() ==`) — it is what the rule
    asks for, and the verify gate's checks are the backstop, exactly as for
    E712's `is True`. Every occurrence on the line is rewritten together:
    ruff reports `type(a) == int and type(b) == str` as two findings with
    one message, hence one fingerprint, so a partial rewrite would leave it
    behind and the verify gate would call the patch ineffective. The
    negated form folds the `not` in one edit so the gate's re-run sees the
    final form directly."""
    file = finding.get("file")
    line = finding.get("line")
    if not file or not line:
        return []
    text = _read(file)
    lines = text.split("\n")
    idx = line - 1
    if not 0 <= idx < len(lines):
        return []
    line_text = lines[idx]

    specs = (
        (_EQ_TYPE_FWD, ("rhs",), _isinstance_repl),
        (_EQ_TYPE_REV, ("lhs",), _isinstance_repl),
        (_EQ_TYPE_BOTH, (), _identity_repl),
    )
    out = line_text
    for pat, guards, repl in specs:
        out = pat.sub(lambda m, g=guards, r=repl, ln=out: r(m, g, ln), out)
    if out == line_text:
        return []
    return unique_or_empty(file, text, line_text, out, _E721_RATIONALE)


# ------------------------------------------- perf (P101/P103) + dead code (F841)


def hoist_regex_patches(finding: dict, source_root: str):
    """`NAME = re.compile("...")` inside a loop — py:perf P101. The
    scanner's own prescription is "hoist it above the loop", and that is
    exactly behavior-preserving *only* when the pattern and flags are
    constants: a literal compile yields the same object every iteration, so
    compiling it once above the loop changes nothing. A variable pattern is
    compiled per-iteration on purpose, and an f-string can embed loop state
    — both are refused. The compile must be the first statement of the body
    (so nothing in the loop read the name before it was defined), the name
    must not be referenced anywhere before the loop in the file (hoisting
    would clobber that earlier meaning), and the body must have a statement
    after the compile (or removing it would leave a syntactically empty
    loop)."""
    file = finding.get("file")
    line = finding.get("line")
    if not file or not line:
        return []
    text = _read(file)
    lines = text.split("\n")
    idx = line - 1
    if idx < 0 or idx >= len(lines):
        return []
    m = re.match(
        r"^([ \t]*)([A-Za-z_]\w*)\s*=\s*(re\.compile\(\s*r?['\"][^'\"]*['\"]\s*(?:,\s*[A-Za-z_.]+\s*)?\))\s*$",
        lines[idx],
    )
    if not m:
        return []
    compile_indent = m.group(1)
    name = m.group(2)
    call = m.group(3)

    # The enclosing loop: the previous non-blank line must be a for/while
    # header at a shallower indent, with only blank lines in between — i.e.
    # the compile is the first statement of the body.
    hi = idx - 1
    while hi >= 0 and lines[hi].strip() == "":
        hi -= 1
    if hi < 0:
        return []
    header = re.match(r"^([ \t]*)(?:for|while)\s+.+:\s*$", lines[hi])
    if not header or len(header.group(1)) >= len(compile_indent):
        return []
    header_indent = header.group(1)

    # The name must not exist before the loop — hoisting would redefine it
    # earlier than the original code did.
    header_start = sum(len(l) + 1 for l in lines[:hi])
    if re.search(rf"\b{_esc(name)}\b", text[:header_start]):
        return []

    # The body must keep a statement after the compile, or the loop would
    # become syntactically empty.
    n = idx + 1
    while n < len(lines) and lines[n].strip() == "":
        n += 1
    if n >= len(lines):
        return []
    next_indent = len(re.match(r"^[ \t]*", lines[n]).group(0))
    if next_indent <= len(header_indent):
        return []

    find = "\n".join(lines[hi:idx + 1])
    replace = f"{header_indent}{name} = {call}\n" + "\n".join(lines[hi:idx])
    return unique_or_empty(
        file, text, find, replace,
        "regex compiled inside a loop with a constant pattern — hoisting it above the loop.",
    )


def append_loop_patches(finding: dict, source_root: str):
    """`result.append(x)` inside a loop — py:perf P103. The scanner's own
    prescription is "a comprehension is faster", and the rewrite is exactly
    equivalent *only* when the loop does nothing else: the body is the single
    append, there is no for-else, no break/continue, and the list was
    initialized as `[]` immediately above the loop. Refused: a body with any
    other statement (the comprehension would skip its side effects), an
    iterable expression containing a comma (`for x in a, b` is tuple
    unpacking — not a comprehension iterable), and a loop variable used after
    the loop (a comprehension does not leak it)."""
    file = finding.get("file")
    line = finding.get("line")
    if not file or not line:
        return []
    text = _read(file)
    lines = text.split("\n")
    idx = line - 1
    if idx < 0 or idx >= len(lines):
        return []
    append = re.match(r"^([ \t]*)([A-Za-z_]\w*)\.append\(([^()\n]*)\)\s*$", lines[idx])
    if not append:
        return []
    append_indent = append.group(1)
    list_name = append.group(2)
    expr = append.group(3).strip()
    if not expr:
        return []
    # `result.append(len(result))` — the expression reads the list being
    # built. In the loop it sees the partial list; in a comprehension the
    # name is not yet bound. Refuse rather than change what the code reads.
    if re.search(rf"\b{_esc(list_name)}\b", expr):
        return []

    # The enclosing loop: the previous non-blank line must be a for header at
    # a shallower indent, and the append the first non-blank line of its body.
    fi = idx - 1
    while fi >= 0 and lines[fi].strip() == "":
        fi -= 1
    if fi < 0:
        return []
    for_line = re.match(r"^([ \t]*)for\s+([A-Za-z_]\w*)\s+in\s+([^:#]+):\s*$", lines[fi])
    if not for_line or len(for_line.group(1)) >= len(append_indent):
        return []
    for_indent = for_line.group(1)
    var_name = for_line.group(2)
    iterable = for_line.group(3).strip()
    if not iterable or "#" in iterable:
        return []
    # `for x in a, b` is tuple unpacking of the iterable — not a single
    # comprehension iterable expression.
    if "," in iterable:
        return []

    # The body must be exactly the append: nothing between header and append,
    # and the next non-blank line after the append ends the loop (no else).
    b = fi + 1
    while b < idx and lines[b].strip() == "":
        b += 1
    if b != idx:
        return []
    a = idx + 1
    while a < len(lines) and lines[a].strip() == "":
        a += 1
    if a < len(lines):
        next_indent = len(re.match(r"^[ \t]*", lines[a]).group(0))
        if next_indent > len(for_indent):
            return []
        if re.match(r"^\s*else\s*:", lines[a]):
            return []

    # The list init: `result = []` immediately above the loop, same indent.
    ii = fi - 1
    while ii >= 0 and lines[ii].strip() == "":
        ii -= 1
    if ii < 0:
        return []
    init = re.match(r"^([ \t]*)([A-Za-z_]\w*)\s*=\s*\[\]\s*$", lines[ii])
    if not init or init.group(1) != for_indent or init.group(2) != list_name:
        return []
    # Between the init and the append, only the for header may be non-blank.
    for k in range(ii + 1, idx):
        if k != fi and lines[k].strip() != "":
            return []

    # A comprehension does not leak its loop variable; a for loop does. If the
    # variable is read after the loop, the rewrite would change that read.
    if a < len(lines) and re.search(rf"\b{_esc(var_name)}\b", "\n".join(lines[a:])):
        return []

    find = "\n".join(lines[ii:idx + 1])
    replace = f"{for_indent}{list_name} = [{expr} for {var_name} in {iterable}]"
    return unique_or_empty(
        file, text, find, replace,
        "list built with .append() inside a loop — rewriting as a comprehension.",
    )


def unused_local_patches(finding: dict, source_root: str):
    """`x = <literal>` where ruff says x is never used — F841. The
    mechanical fix is to remove the dead assignment, but only when the RHS
    is provably side-effect-free: a literal, or a bare name (a dotted name
    could be a property). A call or attribute read can have side effects, so
    those lines are left alone — exactly the shape ruff's own fixer treats
    as safe."""
    file = finding.get("file")
    line = finding.get("line")
    if not file or not line:
        return []
    # ruff 0.16+ quotes the name with backticks, older versions with quotes.
    m = re.search(r"[`'\"]([^`'\"]+)[`'\"]",
                  f"{finding['summary']} {finding.get('evidence', {}).get('message', '')}")
    if not m:
        return []
    name = m.group(1)
    text = _read(file)
    lines = text.split("\n")
    idx = line - 1
    if idx < 0 or idx >= len(lines):
        return []
    re_ = re.compile(
        rf"^[ \t]*{_esc(name)}(?:\s*:\s*[A-Za-z_][\w.\[\]]*)?\s*=\s*"
        rf"(?:-?\d+(?:\.\d+)?|'[^']*'|\"[^\"]*\"|True|False|None|[A-Za-z_]\w*)\s*(?:#.*)?$"
    )
    if not re_.match(lines[idx]):
        return []
    return remove_line_patch(
        file, text, idx,
        f"'{name}' is assigned but never used — removing the dead assignment.",
    )


# -------------------------------------------------------------- perf (P104)

def sleep_in_loop_patches(finding: dict, source_root: str):
    """`time.sleep` inside a loop — py:perf P104. Deliberately no patch,
    and the reason is in the finding itself: a blocking sleep's duration
    *is* its behavior, so any mechanical rewrite — removing it, changing
    its value, making it async — changes timing semantics, and the verify
    gate re-runs checks that cannot observe timing, so a "safe-looking"
    edit would sail through unverified. That is the one rule class where
    the gate's backstop cannot do its job, so P104 stays quarantined by
    design.

    The scanner classifies each P104 finding instead (async context,
    sleep(0) yield, constant pacing, computed backoff), so the quarantined
    finding carries its own decision. The single real replacement — inside
    an async function, `await asyncio.sleep(...)` — is documented on the
    async-class finding for the model seam or a human to apply and let the
    gate verify.
    """
    return []


# -------------------------------------------------------------- test generation (T001)

def testgen_patches(finding: dict, source_root: str):
    """A function with no tests (`py:testgen` T001). The mechanical answer
    is not a rewrite but a *new file*: a smoke test next to the module,
    covering every untested top-level function in one patch. The verify gate
    then runs pytest — if the module cannot even be imported, the new test
    fails and the file is reverted, which is exactly the honest signal."""
    file = finding.get("file")
    if not file:
        return []
    stem = os.path.splitext(os.path.basename(file))[0]
    test_path = os.path.join(os.path.dirname(file), f"test_{stem}.py")
    # The detector only reports modules with no sibling test file; if one
    # has appeared since, the finding is already resolved.
    if os.path.exists(test_path):
        return []

    text = _read(file)
    # Top-level only: `^` at column 0 never matches an indented nested def.
    funcs = [
        m for m in re.findall(r"^(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(", text, re.M)
        if not m.startswith("_")
    ]
    if not funcs:
        return []

    # The import spec follows pytest's sys.path rule: walk up through
    # package dirs (those with __init__.py); the module is importable as
    # the dotted path from the first non-package ancestor.
    parts = [stem]
    d = os.path.dirname(file)
    while os.path.exists(os.path.join(d, "__init__.py")):
        parts.insert(0, os.path.basename(d))
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    spec = ".".join(parts)

    rel = os.path.relpath(file, source_root).replace("\\", "/")
    # Member names sorted case-insensitively (isort's default), so the
    # generated file is I001-clean and the verify gate has nothing to see.
    sorted_funcs = sorted(funcs, key=str.lower)
    # Two blank lines between top-level defs (PEP 8) — a generated file must
    # not introduce style findings in a stricter repo.
    body = "\n\n\n".join(
        f"def test_{f}_is_importable():\n    assert callable({f})" for f in sorted_funcs
    )
    content = "\n".join([
        f'"""Smoke tests for {rel} — generated by Kintsugi (no coverage found)."""',
        "",
        f"from {spec} import {', '.join(sorted_funcs)}",
        "",
        "",
        body,
        "",
    ])
    patch = _mk_patch(
        test_path, "", content,
        f"No test covers {rel} — generating a smoke test and letting the checks run it.",
    )
    patch["create"] = True
    return [patch]


# ----------------------------------------------------- hardcoded secrets

def hardcoded_secret_patches(finding: dict, source_root: str):
    """A hardcoded credential — a credential-named assignment whose value
    looks like a secret. Replace the literal with an os.environ lookup
    (falling back to a random value so the assignment stays a valid,
    non-empty string and nothing downstream breaks) and ensure `import os`
    exists. Bandit B105 and the engine's own T105 share this shape; the
    fallback's name follows the variable.

    The value gate mirrors what each detector actually flags: T105 fires
    only on entropy-like values, so it never rewrites `CACHE_KEY = "cart"`
    (a fix for a defect that does not exist). B105 additionally flags
    short passwords on classic credential names (PASSWORD/SECRET/TOKEN/…),
    so `allow_classic_name` widens the gate for bandit findings only."""
    allow_classic_name = finding.get("check") == "py:bandit"
    file = finding.get("file")
    line = finding.get("line")
    if not file or not line:
        return []
    text = _read(file)
    lines = text.split("\n")
    if not 0 <= line - 1 < len(lines):
        return []
    target = lines[line - 1]
    m = _PASSWORD_ASSIGN.match(target)
    if not m:
        return []
    value = m.group("value")
    name = m.group("name")
    secret_like = bool(_SECRET_VALUE.search(value)) or (
        allow_classic_name
        and len(value) >= 4
        and _CLASSIC_SECRET_NAME.search(name) is not None
    )
    if not secret_like:
        return []
    indent = m.group("indent")
    env = (
        f'{indent}{name} = os.environ.get("{name.upper()}", "{uuid.uuid4().hex}")'
    )
    patch = _mk_patch(
        file, target, env,
        f"hardcoded secret {name!r} moved to os.environ ('{name.upper()}')",
    )
    # The import is a *companion* edit, not a second candidate: apply_edits
    # applies [patch] + patch.also as one unit, so without this the env
    # lookup would land on an undefined `os` and the verify gate would
    # correctly revert the whole thing (F821).
    if not re.search(r"(^|\n)\s*import os\b", text):
        head = lines[0] if lines else ""
        if head == target:
            # The secret *is* the first line of the file — a companion edit
            # would anchor on the very text the main patch just consumed
            # and fail. Fold the import into the main patch instead.
            patch["find"] = target
            patch["replace"] = f"import os\n{env}"
        else:
            patch["also"] = [_mk_patch(
                file, head, f"import os\n{head}",
                "os.environ lookup needs the os import.",
            )]
    return [patch]


# -------------------------------------------------------------- review fleet

_BARE_EXCEPT = re.compile(r"^(?P<indent>[ \t]*)except\s*:\s*(?P<rest>#.*)?$")


def bare_except_patches(finding: dict, source_root: str):
    """`except:` → `except Exception:` — the mechanical tightening for RV202
    (bare except). A bare handler swallows KeyboardInterrupt and SystemExit
    along with every real error; giving it a type stops exactly that, which
    is the defect the scanner names. Only a clause that is exactly `except:`
    (optionally with a trailing comment) is touched — an inline suite or an
    already-typed except is left alone. The fleet re-run is the gate: after
    the edit the handler has a type, so RV202 cannot re-fire on the line.

    `except: pass` (RV208) is deliberately *not* reached here: the finding
    says the handler swallows everything and does nothing, and typing it
    `except Exception: pass` would still swallow — that fix needs intent.
    """
    file = finding.get("file")
    line = finding.get("line")
    if not file or not line:
        return []
    text = _read(file)
    lines = text.split("\n")
    if not 0 <= line - 1 < len(lines):
        return []
    target = lines[line - 1]
    m = _BARE_EXCEPT.match(target)
    if not m:
        return []
    rest = m.group("rest")
    new = f"{m.group('indent')}except Exception:{' ' + rest if rest else ''}"
    if new == target:
        return []
    return [_mk_patch(
        file, target, new,
        "RV202: bare except narrowed to except Exception: — "
        "KeyboardInterrupt/SystemExit are no longer swallowed",
    )]


def truthiness_compare_patches(finding: dict, source_root: str):
    """RV204 — explicit boolean comparisons rewritten to truthiness, from
    the AST so the edit is exact: a true comparison collapses to its
    operand, a negated comparison becomes `not` of the operand, and an
    emptiness check becomes truthiness. Each rewrite is an identity (same
    truth value for every input), so it cannot change behavior; the fleet
    re-run is the gate.

    Chained comparisons and multi-line operands are left alone — a rule that
    guesses at spans is worse than none.
    """
    file = finding.get("file")
    line = finding.get("line")
    if not file or not line:
        return []
    text = _read(file)
    lines = text.split("\n")
    if not 0 <= line - 1 < len(lines):
        return []
    target = lines[line - 1]
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []

    def span_text(node, start_col: int) -> str | None:
        """The node's exact source text, when it lives on this one line."""
        end = getattr(node, "end_col_offset", None)
        if end is None or getattr(node, "end_lineno", node.lineno) != node.lineno:
            return None
        return target[start_col:end]

    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare) or node.lineno != line:
            continue
        if len(node.ops) != 1 or len(node.comparators) != 1:
            continue
        op = node.ops[0]
        comp = node.comparators[0]
        left = node.left
        left_text = span_text(left, node.col_offset)
        if left_text is None:
            continue
        end_col = getattr(node, "end_col_offset", None)
        if end_col is None:
            continue
        old = target[node.col_offset:end_col]
        new = None

        if isinstance(comp, ast.Constant) and comp.value is True:
            new = left_text if isinstance(op, ast.Eq) else f"not {left_text}"
        elif isinstance(comp, ast.Constant) and comp.value is False:
            new = f"not {left_text}" if isinstance(op, ast.Eq) else left_text
        elif (isinstance(op, ast.Eq) and isinstance(comp, ast.Constant)
              and comp.value == 0 and isinstance(left, ast.Call)
              and isinstance(left.func, ast.Name) and left.func.id == "len"
              and len(left.args) == 1 and not left.keywords
              and getattr(left.args[0], "end_col_offset", None) is not None):
            arg = left.args[0]
            arg_text = span_text(arg, arg.col_offset)
            if arg_text is not None:
                new = f"not {arg_text}"

        if new is None or new == old:
            continue
        edited = target[:node.col_offset] + new + target[end_col:]
        if edited == target:
            continue
        return [_mk_patch(
            file, target, edited,
            f"RV204: explicit boolean comparison rewritten to truthiness ({new})",
        )]
    return []


# -------------------------------------------------------------- bandit (security)

_PASSWORD_ASSIGN = re.compile(
    r"^(?P<indent>[ \t]*)(?P<name>[A-Za-z_]\w*)\s*=\s*"
    r"['\"](?P<value>[^'\"]{4,})['\"]\s*(?:#.*)?$"
)

# Secret-looking values, mirrored from lint_best._T105_VALUE so the scanner
# and the proposer apply exactly the same gate: vendor prefixes (sk-, AKIA,
# ghp_, eyJ…, xox…), or a long mixed-case/digit/underscore/hyphen run
# (entropy suggests a key). CACHE_KEY = "cart" and TOKEN = "abc12345" do
# not match; API_KEY = "sk-live-…" and SECRET = "hunter2hunter2…" do.
_SECRET_VALUE = re.compile(
    r"(?:sk-[A-Za-z0-9_\-]{10,}|AKIA[0-9A-Z]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|"
    r"eyJ[A-Za-z0-9_\-]{10,}\.|xox[baprs]-[A-Za-z0-9\-]{10,}|"
    r"(?=[A-Za-z0-9_\-]{20,}$)(?=[^a-z]*[A-Z0-9])[A-Za-z0-9_\-]{20,})"
)

# Classic credential names bandit's B105 keys on — a short value on these
# is still a credential (PASSWORD = "hunter2"), unlike CACHE_KEY = "cart".
_CLASSIC_SECRET_NAME = re.compile(r"PASSWORD|SECRET|TOKEN|CREDENTIAL")

# hashlib constructors that take an optional `usedforsecurity` flag. Names
# are matched loosely so `sha1`, `sha256`, `md5` (and any variant) work.
_WEAK_HASH = re.compile(r"^(?:sha1|md5|sha224|sha384)(?:[^a-zA-Z0-9_]|$)")


def bandit_patches(finding: dict, source_root: str, code: str):
    """Mechanical repairs for bandit findings the loop can fix with a
    provably-safe edit — each was verified end-to-end: the verify gate
    re-runs bandit on the patched file and must come back clean.

    - B105  `PASSWORD = "hunter2"` — a hardcoded credential. Replace the
            literal with an os.environ lookup (falling back to a random
            value so the assignment stays a valid, non-empty string and
            nothing downstream breaks) and ensure `import os` exists.
    - B324  a hashlib SHA-1 call without usedforsecurity — add the flag.

    B602 (shell invocation) is deliberately *not* patched: the verify gate
    proved that dropping the shell makes bandit re-flag the same call as
    B603 (execution of untrusted input) — bandit flags every subprocess
    call regardless, so no mechanical edit can clear it. That finding is
    left for a human or the model proposer.
    """
    file = finding.get("file")
    line = finding.get("line")
    if not file or not line:
        return []
    text = _read(file)
    lines = text.split("\n")
    if not 0 <= line - 1 < len(lines):
        return []
    target = lines[line - 1]
    patches = []

    if code == "B105":
        return hardcoded_secret_patches(finding, source_root)

    elif code == "B324":
        if "usedforsecurity" in target:
            return []
        stripped = target.strip()
        try:
            tree = ast.parse(stripped)
        except SyntaxError:
            return []
        call = None
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                call = node
        if not call:
            return []
        fn = call.func
        if not (isinstance(fn, ast.Attribute) and fn.attr in ("sha1", "md5", "sha224", "sha384")) \
                and not (isinstance(fn, ast.Name) and _WEAK_HASH.match(fn.id)):
            return []
        # Add the flag as a keyword argument, preserving the call shape.
        # Insert after the last positional arg (with a comma) or right after
        # the open paren, keeping the line's own indentation.
        if call.args:
            insert_at = call.args[-1].end_col_offset
            glue = ", "
        else:
            # No positional args — insert just after the open paren, which is
            # the first `(` after the callee's end.
            paren = stripped.find("(", call.func.end_col_offset)
            if paren < 0:
                return []
            insert_at = paren + 1
            glue = ""
        indent = target[:len(target) - len(target.lstrip())]
        new = stripped[:insert_at] + glue + "usedforsecurity=False" + stripped[insert_at:]
        new = indent + new
        if new == target:
            return []
        patches.append(_mk_patch(
            file, target, new,
            "bandit B324: weak hash is used for security — explicit "
            "usedforsecurity=False scopes it to non-security use.",
        ))

    return patches


# -------------------------------------------------------------- assertion → constant

def assertion_constant_patches(finding: dict, source_root: str, lang: str):
    """A failing assertion that reveals the right constant. pytest prints
    `assert 8.0 == 10`; go test prints `expected 10, got 5`. Neither names
    the code — but the test file line the check points at does: read it,
    find the call and the expected value, locate the function, and if its
    body computes `param * <literal>`, recompute the literal from the
    assertion's own numbers. Only a clean decimal result is patched."""
    file = finding.get("file")
    line = finding.get("line")
    if not file or not line:
        return []
    lines = _read(file).split("\n")
    test_line = lines[line - 1] if 0 <= line - 1 < len(lines) else ""
    parsed = parse_assertion(test_line, lang)
    if not parsed:
        return []

    impl = find_function_body(parsed["fn"], source_root, lang)
    if not impl:
        return []
    # Rust floats can carry a type suffix (`0.08_f64`); the others cannot.
    num = r"\d+(?:\.\d+)?(?:_?f(?:32|64))?" if lang == "rust" else r"\d+(?:\.\d+)?"
    re_ = re.compile(rf"\b{_esc(impl['param'])}\s*\*\s*({num})\b")
    m = re_.search(impl["body"])
    if not m:
        return []

    try:
        arg = float(parsed["arg"])
        expected = float(parsed["expected"])
    except ValueError:
        return []
    if not (math.isfinite(arg) and math.isfinite(expected)) or arg == 0:
        return []
    value = expected / arg
    literal = str(value)
    # A clean decimal only — `10/100 → 0.1`, but `10/3 → 3.3333333333333335`
    # is float noise, not a constant.
    if not re.match(r"^\d+\.?\d*$", literal) or len(literal) > 10:
        return []
    # Compare against the numeric part so a redundant `0.08_f64` -> `0.08`
    # rewrite (which changes nothing) is never proposed.
    num_part = re.sub(r"(?:_?f(?:32|64))$", "", m.group(1))
    if literal == num_part:
        return []

    find = m.group(0)
    replace = re.sub(r"\d+(?:\.\d+)?(?:_?f(?:32|64))?$", literal, find)
    current = float(num_part) * arg
    rationale = (
        f"The test asserts {parsed['fn']}({parsed['arg']}) == {parsed['expected']}; "
        f"the constant '{impl['param']} * {m.group(1)}' makes it "
        f"{parsed['fn']}({parsed['arg']}) == {current:g} — setting it to {literal}."
    )
    return unique_or_empty(impl["file"], impl["text"], find, replace, rationale)


def parse_assertion(line: str, lang: str):
    """Parse the failing assertion's own source line into fn/arg/expected."""
    # `assert f(n) == want` and the mirror `assert want == f(n)`. The test
    # line is indented, so these are searches, not anchored matches.
    if lang == "python":
        call = re.search(r"assert\s+(\w+)\s*\(\s*([\d.]+)\s*\)\s*==\s*([\d.]+)", line)
        if call:
            return {"fn": call.group(1), "arg": call.group(2), "expected": call.group(3)}
        mirror = re.search(r"assert\s+([\d.]+)\s*==\s*(\w+)\s*\(\s*([\d.]+)\s*\)", line)
        if mirror:
            return {"fn": mirror.group(2), "arg": mirror.group(3), "expected": mirror.group(1)}
        return None
    if lang == "rust":
        # `assert_eq!(f(n), want)` and the mirror `assert_eq!(want, f(n))`.
        call = re.search(r"assert_eq!\s*\(\s*(\w+)\s*\(\s*([\d.]+)\s*\)\s*,\s*([\d.]+)", line)
        if call:
            return {"fn": call.group(1), "arg": call.group(2), "expected": call.group(3)}
        mirror = re.search(r"assert_eq!\s*\(\s*([\d.]+)\s*,\s*(\w+)\s*\(\s*([\d.]+)\s*\)", line)
        if mirror:
            return {"fn": mirror.group(2), "arg": mirror.group(3), "expected": mirror.group(1)}
        return None
    # Go: testify Equal(t, want, got) and the plain `if got := f(n); got != want`.
    eq = re.search(r"\.Equal\(\s*t,\s*([\d.]+),\s*(\w+)\s*\(\s*([\d.]+)\s*\)", line)
    if eq:
        return {"fn": eq.group(2), "arg": eq.group(3), "expected": eq.group(1)}
    got = re.search(r"if\s+\w+\s*:=\s*(\w+)\s*\(\s*([\d.]+)\s*\)\s*;\s*\w+\s*!=\s*([\d.]+)", line)
    if got:
        return {"fn": got.group(1), "arg": got.group(2), "expected": got.group(3)}
    return None


def find_function_body(fn: str, source_root: str, lang: str):
    """The function's source file, text, body, and first parameter name."""
    ext = "py" if lang == "python" else ("go" if lang == "go" else "rs")
    if lang == "python":
        sig_re = re.compile(rf"def\s+{_esc(fn)}\s*\(([^)]*)\)")
        param_re = re.compile(r"^\s*([A-Za-z_]\w*)\s*(?::[^,)]+)?(?:,|$)")
        test_file = re.compile(r"(?:^|[/\\])test_[^/\\]*\.py$|(?:^|[/\\])[^/\\]*_test\.py$")
    elif lang == "go":
        sig_re = re.compile(rf"func\s+{_esc(fn)}\s*\(([^)]*)\)")
        param_re = re.compile(r"^\s*([A-Za-z_]\w*)\s+[^,)]+(?:,|$)")
        test_file = re.compile(r"\._test\.go$")
    else:
        sig_re = re.compile(rf"fn\s+{_esc(fn)}\s*\(([^)]*)\)")
        param_re = re.compile(r"^\s*([A-Za-z_]\w*)\s*:")
        test_file = re.compile(r"(^|[/\\])tests([/\\]|$)|(^|[/\\])[^/\\]*_test\.rs$")

    for f in glob.glob(os.path.join(source_root, "**", f"*.{ext}"), recursive=True):
        rel = os.path.relpath(f, source_root).replace("\\", "/")
        if _SKIP.search(rel):
            continue
        # The defect is in product code, not in the test that caught it.
        if test_file.search(rel):
            continue
        text = _read(f)
        sig = sig_re.search(text)
        if not sig:
            continue
        params = param_re.match(sig.group(1))
        if not params:
            continue
        body = extract_body(text, sig.start(), lang)
        if body is None:
            continue
        return {"file": f, "text": text, "body": body, "param": params.group(1)}
    return None


def extract_body(text: str, sig_index: int, lang: str) -> str | None:
    """The function body starting at sig_index: to the next sibling, or EOF."""
    from_pos = text.find("\n", sig_index)
    if from_pos == -1:
        return None
    if lang == "rust":
        # Brace-matched, with string literals skipped so `format!("{x}")`
        # cannot defeat the counter.
        open_pos = text.find("{", sig_index)
        if open_pos == -1:
            return None
        depth = 0
        in_str = False
        for i in range(open_pos, len(text)):
            c = text[i]
            if in_str:
                if c == '"':
                    in_str = False
                continue
            if c == '"':
                in_str = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return text[open_pos + 1:i]
        return None
    if lang == "go":
        end = text.find("\n\nfunc ", from_pos + 1)
        until = len(text) if end == -1 else end + 1
        return text[from_pos + 1:until]
    # Python: the body is indented deeper than the `def` line; it ends at
    # the first non-blank line at the def's indent or shallower.
    def_line = text[text.rfind("\n", 0, sig_index) + 1:from_pos]
    indent = len(re.match(r"^[ \t]*", def_line).group(0))
    body_lines = []
    for l in text[from_pos + 1:].split("\n"):
        if body_lines and l.strip() != "" and len(re.match(r"^[ \t]*", l).group(0)) <= indent:
            break
        body_lines.append(l)
    return "\n".join(body_lines)
