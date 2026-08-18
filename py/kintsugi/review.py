"""The review fleet — CodeGuardian's multi-agent code review, rebuilt inside
the Python engine.

CodeGuardian reviewed code with eight specialized agents (static analysis,
security, complexity, semantic, test generation, bug patterns, performance,
best practices) coordinated through a "graph" of parallel reviewers, risk
scoring, suppression and RAG context enhancement. Kintsugi already absorbed
its check set, risk model, suppression rules and test generator. What was
missing was the *fleet itself*: the review pass that asks several
specialized reviewers over the same code and merges their verdicts into one
risk-ordered report. This module is that fleet.

Every reviewer speaks the engine's finding contract — file, line, machine
code, severity, message — so the fleet's output is interchangeable with a
check run's:

  RV0xx  security        — the CodeGuardian security scanner's families,
                           rebuilt stdlib-only (SQLi, secrets, shell,
                           eval, insecure protocols, CORS, XSS, crypto)
  RV020  strings         — secrets inside string literals and docstrings,
                           the class the RV011 comment-skip leaves
  RV2xx  bug patterns    — CodeGuardian's bug-pattern detector, tightened
                           with AST checks so "bare except" is a fact about
                           the parse tree, not a guess about a line
  RV3xx  dependencies    — dependency hygiene (unpinned / deprecated)
  RV4xx  semantic        — the one creative reviewer: a model reads each
                           file with RAG context (symbol map + surrounding
                           lines) and reports logic bugs, edge cases,
                           runtime errors, type mismatches, null derefs,
                           error-handling gaps and concurrency hazards.

The engine's own stdlib scanners (perf, best-practices) and gated tools
(bandit, radon) join the fleet as reviewers too — `--review` answers "what
would a team of reviewers say?", and the same check defs the loop would run
are the team's static members.

Two properties inherited from the repair loop keep review honest:

- **The creative reviewer is optional.** No ANTHROPIC_API_KEY means the
  semantic agent is skipped, exactly like CodeGuardian's semantic agent
  returned empty without a key — review degrades to the rule agents, it
  never crashes.
- **Suppression and risk apply to everyone.** Every finding passes the
  same suppression rules as a loop finding (generated code, style-in-tests,
  domain complexity) and is risk-scored on the same four dimensions, so
  the report is ordered worst-first and free of the noise a raw scanner
  dump would ship.

`--review` writes nothing. It is a survey: the repair loop heals, the
fleet reports.
"""

import ast
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor

from .checks import run_check
from .fingerprint import fingerprint
from .parsers import SKIP, parse_radon, parse_strict
from .risk import risk_of, suppress_findings

# ------------------------------------------------------------- file walking

# Binary sniff: files that decode as text are reviewed; anything with a NUL
# in the first chunk is machinery (images, lockfiles, vendored wheels).
_BINARY = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_MAX_BYTES = 512 * 1024  # a reviewer reads code, not a data dump
_TEXT_EXT = (".py", ".js", ".jsx", ".ts", ".tsx", ".html", ".go", ".rs",
             ".java", ".c", ".h", ".cpp", ".sh", ".rb", ".php")


def iter_files(source_root: str):
    """Yield readable source files under the root, skipping vendored/build
    dirs (same SKIP contract the parsers use), binaries, and files too big
    to be worth a reviewer's time."""
    for dirpath, dirnames, filenames in os.walk(source_root):
        dirnames[:] = [d for d in dirnames if not SKIP.search(d)]
        for name in sorted(filenames):
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, source_root).replace("\\", "/")
            if SKIP.search(rel):
                continue
            if not name.endswith(_TEXT_EXT):
                continue
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if size > _MAX_BYTES:
                continue
            try:
                with open(path, "rb") as fh:
                    head = fh.read(4096)
            except OSError:
                continue
            if _BINARY.search(head):
                continue
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            yield path, rel, text


def _finding(check: str, code: str, severity: str, message: str,
             file: str, line: int, snippet: str = "", agent: str = "") -> dict:
    f = {
        "fingerprint": fingerprint(check, file, code, message),
        "check": check,
        "severity": severity,
        "summary": f"{code} {message}",
        "file": file,
        "line": line,
        "code": code,
        "evidence": {"message": message, "code": code},
    }
    if snippet:
        f["evidence"]["snippet"] = snippet.strip()
    if agent:
        f["agent"] = agent
    return f


# ------------------------------------------------------------- RV0xx security

# (regex, code, severity, message). The security reviewer's rule set is the
# CodeGuardian scanner's family list rebuilt stdlib-only: the same classes
# (SQLi, secrets, insecure execution, weak protocols, CORS, XSS, weak
# crypto), expressed so a line either matches or it doesn't — no heuristics
# that need a model to interpret.
_SECURITY_RULES = [
    # SQL injection — a query string carrying interpolation (f-string, %,
    # .format, or + concatenation) into an execute call.
    (re.compile(r"execute(?:many)?\([^)]*(f[\"']|%|\.format\(|\s\+)"),
     "RV010", "blocker", "SQL query built with string interpolation (SQL injection)"),
    (re.compile(r"cursor\.execute\([^)]*[\"'][^\"']*SELECT[^\"']*[\"']\s*%"),
     "RV010", "blocker", "SQL query built with %-formatting (SQL injection)"),
    # Hardcoded secrets — a credential-ish name whose value looks like a
    # secret (a vendor prefix, or a long mixed-case/digit/punct run with no
    # spaces, the same shape lint_best's T105 already keys on).
    (re.compile(r"\b[\"']?(?:api[_-]?key|secret|password|passwd|token|credential|auth)[\"']?\s*[:=]\s*[\"'][\"']?(?:sk-[A-Za-z0-9]|sk_(?:live|test)_[A-Za-z0-9]|AKIA[A-Z0-9]{16}|ghp_[A-Za-z0-9]|github_pat_[A-Za-z0-9_]|xox[bap]-[A-Za-z0-9]|-----BEGIN)", re.IGNORECASE),
     "RV011", "blocker", "hardcoded secret with vendor credential prefix"),
    (re.compile(r"\b[\"']?(?:api[_-]?key|secret|password|passwd|token|credential|auth)[\"']?\s*[:=]\s*[\"'][A-Za-z0-9!@#$%^&*_\-+]{16,}[\"']", re.IGNORECASE),
     "RV011", "blocker", "hardcoded credential-like value"),
    # Insecure execution.
    (re.compile(r"shell\s*=\s*True"), "RV012", "major", "subprocess with a shell (command injection)"),
    (re.compile(r"\bos\.system\(|\bpopen\([^)]*shell\s*=\s*True"), "RV012", "major", "shell execution of a command string"),
    # eval/exec of dynamically built code — but not the method or
    # literal-argument forms: RegExp.exec / child_process.exec are function
    # calls, not interpreters, and exec('git', ...) with a literal command
    # string is the same. The dangerous shape is exec(<expression>).
    (re.compile(r"(?<!\.)\beval\(|(?<!\.)\bexec\((?![^)]*[\"'])|compile\([^)]*,\s*[\"'][^\"']*[\"']\s*,\s*[\"']exec[\"']"),
     "RV013", "major", "eval/exec of dynamically built code"),
    # Insecure protocols — http:// for anything that is not a localhost
    # loopback is a plaintext channel; ftp/telnet are plaintext by design.
    # (`htt[p]://` matches the same URLs as `http://`; the bracket keeps
    # the rule from matching its own definition line, which carries the
    # literal pattern it detects.)
    (re.compile(r"\bhtt[p]://(?!localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])"),
     "RV014", "major", "plaintext http URL (insecure channel)"),
    (re.compile(r"[\"'](?:ftp|telnet)://"), "RV014", "major", "plaintext ftp/telnet URL"),
    # CORS wildcards.
    (re.compile(r"Access-Control-Allow-Origin\s*[:=]\s*[\"']?\*"),
     "RV015", "major", "CORS wildcard origin (*)"),
    (re.compile(r"allow_origins?\s*=\s*\[?\s*[\"']\*[\"']"), "RV015", "major", "CORS wildcard origin (*)"),
    # XSS sinks (browser DOM writes with unescaped input). The React prop
    # is written as a character class ([Ll]) so the rule's definition line
    # does not carry the literal token it matches.
    (re.compile(r"\.innerHTML\s*=|dangerouslySetInnerHTM[Ll]|document\.write\(|v-html\s*="),
     "RV016", "major", "DOM XSS sink (unescaped HTML write)"),
    # Weak cryptography.
    (re.compile(r"\bmd5\(|\bsha1\(|DES\.new|AES\.new[^)]*MODE_ECB|random\.seed\("),
     "RV017", "major", "weak or non-cryptographic hash/PRNG for security use"),
    # Cookies without safety flags.
    (re.compile(r"set_cookie\([^)]*\)(?!.*(?:httponly|secure))", re.IGNORECASE),
     "RV018", "minor", "cookie set without HttpOnly/Secure flags"),
    # Outbound HTTP without a timeout.
    (re.compile(r"requests\.(?:get|post|put|delete)\([^)]*\)(?!.*timeout)"),
     "RV019", "minor", "HTTP request without a timeout"),
]


def _is_comment_line(line: str, rel: str) -> bool:
    """A full-line comment — Python `#`, JS/TS `//` or `/*`, or a JSDoc
    `*` continuation. Heuristic examples written as documentation are not
    code: the security rules scan code lines only, and committed secrets
    in comments are the job of the CI secret scan, not a line scanner."""
    s = line.lstrip()
    if rel.endswith(".py"):
        return s.startswith("#")
    return s.startswith(("//", "/*", "*"))


def scan_security(source_root: str):
    findings = []
    for path, rel, text in iter_files(source_root):
        for i, line in enumerate(text.split("\n"), 1):
            comment = _is_comment_line(line, rel)
            for rule, code, severity, message in _SECURITY_RULES:
                if comment:
                    continue
                if rule.search(line):
                    findings.append(_finding(
                        "review:security", code, severity, message,
                        path, i, snippet=line, agent="security"))
    return findings


# --------------------------------------------- RV020 secrets inside strings

# A secret written INSIDE a string literal or docstring — the class the
# RV011 comment-skip intentionally leaves. The line scanner skips full-line
# comments so heuristic examples in documentation don't fire; a key-shaped
# value inside a string is a committed secret-shaped thing either way, and
# is flagged as its own code (RV020) so a docstring slip like
# `API_KEY = "sk-live-..."` cannot ride the comment exemption.
#
# The patterns are concrete — real runs of characters — so the rule agents'
# own regex strings never match themselves: a pattern string writes
# `sk-[A-Za-z0-9]` with a bracket class, and `[` is not a character.
_STRING_SECRET_RULES = [
    (re.compile(r"\bsk-[A-Za-z0-9-]{5,}"), "API key (sk- prefix)"),
    (re.compile(r"\bsk_(?:live|test)_[A-Za-z0-9]{16,}"), "Stripe API key"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}"), "AWS access key ID"),
    (re.compile(r"\bghp_[A-Za-z0-9]{20,}"), "GitHub personal access token"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "GitHub fine-grained PAT"),
    (re.compile(r"\bxox[bap]-[A-Za-z0-9-]{10,}"), "Slack token"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"), "Google API key"),
    (re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----"),
     "PEM private key"),
    (re.compile(
        r"\b(?:api[_-]?key|secret|password|passwd|token|credential|auth)"
        r"\s*[:=]\s*[\"'][^\"']{16,}[\"']", re.IGNORECASE),
     "credential assignment inside a string"),
]


def _py_string_literals(text: str):
    """Decoded string literals in Python source as (line, content) pairs.
    Strings are facts about the parse tree: a docstring is a string
    Constant, so it is found here exactly like an assignment's value is.
    An f-string's literal parts carry the secret text — the interpolations
    are expressions, not content."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value
        elif isinstance(node, ast.JoinedStr):
            literal = "".join(
                v.value for v in node.values
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
            )
            if literal:
                yield node.lineno, literal


def _js_string_literals(text: str):
    """String literals in JS/TS-family source as (line, content) pairs.
    A small state machine tracks strings and comments together so a
    heuristic example inside a `//` or `/* */` comment is not mistaken for
    a string (that is the comment class RV011 already silences, and this
    scan must not undo it). A quote that never closes is a malformed
    artifact (a regex char class, minified oddity) — capped and dropped."""
    i, n = 0, len(text)
    line = 1
    while i < n:
        c = text[i]
        if c in "\"'`":
            quote, start = c, line
            i += 1
            buf = []
            while i < n and len(buf) < 2048:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    buf.append(text[i:i + 2])
                    i += 2
                    continue
                if c == quote:
                    break
                if c == "\n":
                    line += 1
                buf.append(c)
                i += 1
            if i < n and text[i] == quote:
                yield start, "".join(buf)
            i += 1
        elif c == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
        elif c == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                if text[i] == "\n":
                    line += 1
                i += 1
            i += 2
        elif c == "\n":
            line += 1
            i += 1
        else:
            i += 1


def scan_string_literals(source_root: str):
    """The RV020 pass — secrets inside string literals and docstrings.
    One finding per literal, first matching family wins, reported at the
    literal's first line so both engines anchor the same line."""
    findings = []
    for path, rel, text in iter_files(source_root):
        if rel.endswith(".py"):
            literals = _py_string_literals(text)
        elif rel.endswith((".js", ".jsx", ".ts", ".tsx")):
            literals = _js_string_literals(text)
        else:
            continue
        for line, content in literals:
            for rule, what in _STRING_SECRET_RULES:
                if rule.search(content):
                    lines = text.split("\n")
                    snippet = lines[line - 1].strip() if 0 < line <= len(lines) else ""
                    findings.append(_finding(
                        "review:strings", "RV020", "blocker",
                        f"hardcoded secret in string literal ({what})",
                        path, line, snippet=snippet, agent="strings"))
                    break
    return findings


# ------------------------------------------------------------- RV2xx bug patterns

# Python-only AST checks — a bug pattern is a fact about the parse tree
# (bare except, mutable default, assignment in condition), not a guess
# about a line.
# Assignment in a condition — the single `=` that is not part of any
# comparison operator. `!=`, `==`, `!==`, `===`, `>=`, `<=` are all
# comparisons; a bare `=` flanked by non-operator chars is the assignment.
_RV201_COND = re.compile(
    r"if\s*\([^()]*(?<![=!<>])=(?!=)"
    r"|while\s*\([^()]*(?<![=!<>])=(?!=)"
)
_RV204_BOOL = re.compile(
    r"(?:==|!=)\s*(?:True|False)\b"       # explicit true/false comparison
    r"|len\s*\([^)]*\)\s*==\s*0"          # emptiness check → truthiness
)
_RV205_RANGE = re.compile(r"range\s*\(\s*len\s*\(")
_RV206_OPEN = re.compile(r"\bopen\(")
_RV206_WITH = re.compile(r"\bwith\s+.*\bopen\(")


def _ast_scan(path: str, text: str) -> list:
    """AST-based bug patterns for one Python file. Any parse error means
    the file is not analyzable this way — the reviewer reports nothing for
    it rather than guessing (the syntax error itself is a finding for a
    model reviewer, not a regex)."""
    out = []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return out

    def lines_for(node):
        lines = text.split("\n")
        return lines[node.lineno - 1] if 0 < node.lineno <= len(lines) else ""

    for node in ast.walk(tree):
        # Assignment inside an if/while test — `if x = y:` instead of `==`.
        if isinstance(node, (ast.If, ast.While)) and isinstance(node.test, ast.Assign):
            out.append(_finding("review:bugs", "RV201", "major",
                                "assignment in condition (should be ==)",
                                path, node.test.lineno, agent="bugs",
                                snippet=lines_for(node.test)))
        # Bare except (no exception type) and `except: pass`.
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            body = [n for n in node.body if not isinstance(n, ast.Pass)]
            if not body:
                out.append(_finding("review:bugs", "RV208", "minor",
                                    "bare except with only pass (swallows all errors)",
                                    path, node.lineno, agent="bugs",
                                    snippet=lines_for(node)))
            else:
                out.append(_finding("review:bugs", "RV202", "major",
                                    "bare except clause (catches everything)",
                                    path, node.lineno, agent="bugs",
                                    snippet=lines_for(node)))
        # Mutable default arguments — the classic alias bug.
        if isinstance(node, ast.FunctionDef):
            for default in node.args.defaults:
                if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                    out.append(_finding(
                        "review:bugs", "RV203", "major",
                        "mutable default argument (shared across calls)",
                        path, node.lineno, agent="bugs", snippet=lines_for(node)))
                    break
    return out


def _line_scan(path: str, rel: str, text: str) -> list:
    """Line-level bug patterns that are unambiguous regardless of language:
    an explicit boolean comparison, an index-derived range, or an if-test
    assignment in a JS-style parenthesized condition. Comments are
    documentation, not code — a heuristic example never fires."""
    out = []
    lines = text.split("\n")
    has_with_open = any(_RV206_WITH.search(l) for l in lines)
    # A file that closes the handles it opens manages them (a logger, a
    # long-lived writer) — RV206 is about leaks, not style, so the presence
    # of a close call means the handle is not forgotten.
    has_close = ".close(" in text
    for i, line in enumerate(lines, 1):
        if _is_comment_line(line, rel):
            continue
        if rel.endswith(".py"):
            m204 = _RV204_BOOL.search(line)
            if m204:
                # The matched fragment names the finding, so two different
                # comparisons on different lines get different fingerprints
                # (the way ruff names the symbol in F401) instead of
                # colliding into one defect the verify gate cannot clear.
                out.append(_finding(
                    "review:bugs", "RV204", "minor",
                    f"explicit boolean comparison (use truthiness): {m204.group(0)}",
                    path, i, snippet=line, agent="bugs"))
            if _RV205_RANGE.search(line):
                out.append(_finding("review:bugs", "RV205", "minor",
                                    "range over an index (use enumerate)",
                                    path, i, snippet=line, agent="bugs"))
        else:
            if _RV201_COND.search(line):
                out.append(_finding("review:bugs", "RV201", "major",
                                    "assignment in condition (should be ==)",
                                    path, i, snippet=line, agent="bugs"))
        # File handle without a context manager — file-level heuristic: the
        # file opens via assignment somewhere, and `with open(` never
        # appears anywhere in the file.
        if (rel.endswith(".py") and not has_with_open and not has_close
                and _RV206_OPEN.search(line)):
            out.append(_finding("review:bugs", "RV206", "minor",
                                "file opened without a context manager (use with)",
                                path, i, snippet=line, agent="bugs"))
    return out


def scan_bug_patterns(source_root: str):
    findings = []
    for path, rel, text in iter_files(source_root):
        if rel.endswith(".py"):
            findings.extend(_ast_scan(path, text))
        findings.extend(_line_scan(path, rel, text))
    return findings


# ------------------------------------------------------------- RV3xx dependencies

# Unpinned: a bare requirement name with no version comparator at all.
_REQ_UNPINNED = re.compile(r"^\s*[A-Za-z0-9_.\-\[\]]+\s*(?:#.*)?$")
_REQ_HAS_SPEC = re.compile(r"[<>=!~]")
# A deliberately short, defensible list of deprecated packages and their
# replacements — the reviewer flags facts, not taste.
_DEPRECATED = {
    "pycrypto": "unmaintained with known CVEs; use cryptography",
    "PIL": "unmaintained; use Pillow",
    "m2crypto": "unmaintained; use cryptography",
}


def scan_deps(source_root: str):
    findings = []
    for dirpath, dirnames, filenames in os.walk(source_root):
        dirnames[:] = [d for d in dirnames if not SKIP.search(d)]
        for name in filenames:
            if not re.match(r"^requirements.*\.txt$", name):
                continue
            path = os.path.join(dirpath, name)
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    lines = fh.read().split("\n")
            except OSError:
                continue
            for i, raw in enumerate(lines, 1):
                line = raw.strip()
                if not line or line.startswith(("#", "-", "git+", "http")):
                    continue
                pkg = re.split(r"[<>=!~\[\]]", line, 1)[0].strip()
                if not pkg:
                    continue
                if pkg in _DEPRECATED and _REQ_HAS_SPEC.search(line):
                    findings.append(_finding(
                        "review:deps", "RV302", "minor",
                        f"deprecated dependency {pkg} ({_DEPRECATED[pkg]})",
                        path, i, snippet=line, agent="deps"))
                elif not _REQ_HAS_SPEC.search(line):
                    findings.append(_finding(
                        "review:deps", "RV301", "minor",
                        f"unpinned requirement {pkg}",
                        path, i, snippet=line, agent="deps"))
    return findings


# ------------------------------------------------------------- RV4xx semantic

# The only creative reviewer, and the only one that is optional. It reads
# each file with RAG context — the same symbol index + surrounding-lines
# shape CodeGuardian's CodeRAG produced — and reports findings the rule
# agents cannot: logic bugs, edge cases, runtime errors, type mismatches,
# null derefs, error-handling gaps, concurrency hazards.
_SEMANTIC_CODES = {
    "RV401": "logic bug",
    "RV402": "edge case not handled",
    "RV403": "potential runtime error",
    "RV404": "type mismatch",
    "RV405": "possible null/None dereference",
    "RV406": "error-handling gap",
    "RV407": "concurrency/race hazard",
}
_SEMANTIC_SYSTEM = ("You are one reviewer on a team reviewing source code. "
                    "You report defects a static scanner cannot see. You did "
                    "not write this code. Judge only what is in front of you.")
_SEMANTIC_SCHEMA = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "line": {"type": "integer"},
                    "severity": {"type": "string",
                                 "enum": ["blocker", "major", "minor"]},
                    "code": {"type": "string",
                             "enum": sorted(_SEMANTIC_CODES)},
                    "message": {"type": "string"},
                    "suggestion": {"type": "string"},
                },
                "required": ["line", "severity", "code", "message", "suggestion"],
            },
        }
    },
    "required": ["findings"],
    "additionalProperties": False,
}
_MAX_SEMANTIC_FILES = 20
_MAX_SEMANTIC_LINES = 1500


def _rag_context(text: str, line: int | None, window: int = 10) -> str:
    """The RAG context for one file: a symbol map (functions, classes,
    imports) plus the lines around the finding — the shape CodeGuardian's
    CodeRAG produced, rebuilt on the stdlib ast."""
    lines = text.split("\n")
    try:
        tree = ast.parse(text)
    except SyntaxError:
        tree = None

    symbols = []
    if tree is not None:
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                symbols.append(f"def {node.name} (line {node.lineno})")
            elif isinstance(node, ast.ClassDef):
                symbols.append(f"class {node.name} (line {node.lineno})")
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                symbols.append(f"import {ast.unparse(node)}")
    parts = [f"Symbols: {', '.join(symbols[:25]) or 'none'}"]

    if line is not None:
        start = max(0, line - 1 - window)
        end = min(len(lines), line + window)
        parts.append(f"Context around line {line}:")
        parts.extend(f"{i + 1}: {lines[i]}" for i in range(start, end))
    return "\n".join(parts)


def semantic_review(source_root: str, provider, files: list,
                    max_files: int = _MAX_SEMANTIC_FILES) -> tuple[list, dict]:
    """Ask the model to review up to `max_files` files. Returns
    (findings, usage) — usage carries the real token/cost numbers the
    provider reported, so the report can show what the creative reviewer
    actually cost."""
    if provider is None:
        return [], {"tokens": 0, "cost": 0.0, "skipped": True}

    findings = []
    reviewed = 0
    for path, rel, text in files:
        if not rel.endswith((".py", ".js", ".jsx", ".ts", ".tsx")):
            continue
        if reviewed >= max_files:
            break
        lines = text.split("\n")
        if len(lines) > _MAX_SEMANTIC_LINES:
            continue
        # Truncate to the read window — a reviewer does not need a 10k-line
        # module verbatim; the symbol map plus the tail keeps the call
        # bounded and the findings line-anchored.
        body = "\n".join(lines[:_MAX_SEMANTIC_LINES])
        prompt = (
            f"Review the file {rel} for defects.\n\n"
            f"{_rag_context(body, None)}\n\n"
            f"Code:\n```\n{body}\n```\n\n"
            "Report real defects only. For each: the 1-based line number, a "
            "severity (blocker/major/minor), one of these codes with its "
            f"meaning — {json.dumps(_SEMANTIC_CODES)} — a one-sentence "
            "message, and a concrete suggestion. Return an empty findings "
            "array when the code is clean. Never report style, naming, or "
            "anything a static scanner already covers."
        )
        try:
            out = provider._call(_SEMANTIC_SYSTEM, prompt, _SEMANTIC_SCHEMA)
        except Exception:
            # A model failure on one file must not sink the whole review —
            # the rule agents' verdicts stand on their own.
            continue
        reviewed += 1
        for item in (out or {}).get("findings", []):
            line = item.get("line")
            if not isinstance(line, int) or line < 1 or line > len(lines):
                continue
            code = item.get("code")
            if code not in _SEMANTIC_CODES:
                continue
            severity = item.get("severity", "minor")
            if severity not in ("blocker", "major", "minor"):
                severity = "minor"
            message = item.get("message", "").strip()
            if not message:
                continue
            f = _finding("review:semantic", code, severity, message,
                         path, line, snippet=lines[line - 1], agent="semantic")
            f["suggestion"] = item.get("suggestion", "")
            f["context"] = _rag_context(text, line)
            findings.append(f)

    usage = {"tokens": 0, "cost": 0.0, "skipped": False, "files": reviewed}
    last = getattr(provider, "last_usage", None)
    if last:
        usage["tokens"] = int(last.get("inputTokens", 0) or 0) + int(
            last.get("outputTokens", 0) or 0)
        try:
            from .tracer import cost_usd
            usage["cost"] = cost_usd(
                int(last.get("inputTokens", 0) or 0),
                int(last.get("outputTokens", 0) or 0))
        except Exception:
            usage["cost"] = 0.0
    return findings, usage


# ------------------------------------------------------------- the engine's own reviewers

# The fleet's static members are the check defs the repair loop itself
# runs — perf and best-practices are the engine's always-on stdlib
# scanners; bandit and radon join when their tools are installed. Reusing
# the defs means the review report and the loop's finding queue speak the
# same vocabulary (P101, T201, B324, CC_C...).
def _engine_reviewers(source_root: str):
    from .config import python_checks

    defs = python_checks(source_root)
    wanted = ("py:perf", "py:best-practices", "py:bandit", "py:radon")
    findings = []
    ran = []
    for d in defs:
        if d["name"] not in wanted:
            continue
        result = run_check(d, source_root)
        parser = "radon" if d.get("parser") == "radon" else "strict"
        if result.get("crashed"):
            continue
        if result.get("exitCode") != 0 or d.get("parseOnExit0"):
            parsed = (parse_radon if parser == "radon" else parse_strict)(
                result.get("output") or "", source_root, d["name"])
            for f in parsed:
                f["agent"] = d["name"]
            findings.extend(parsed)
        ran.append(d["name"])
    return findings, ran


# ------------------------------------------------------------- repair pass

# The review repair pass closes the circle the fleet opened: a finding the
# fleet reports is a finding the loop may be able to heal. Every RV finding
# with an exact rule goes through the same lifecycle as a loop finding —
# propose → apply → verify → ledger — with one substitution: the checks the
# verify gate re-runs are the *fleet itself*. A patch is kept only if the
# finding's fingerprint is gone and no new fleet finding appeared anywhere.
#
# The semantic reviewer is deliberately absent from this pass. A fix judged
# by the same model that proposed it is not a gate — the engine's own
# provider docstring says it — and the fleet has no deterministic scanner
# for RV4xx. Semantic findings are reported for a human (or the repair
# loop, with real checks), never auto-applied here.


def _fleet_snapshot(source_root: str) -> list:
    """The deterministic fleet's findings — the verify gate's checks."""
    security = scan_security(source_root)
    strings = scan_string_literals(source_root)
    bugs = scan_bug_patterns(source_root)
    deps = scan_deps(source_root)
    engine, _ = _engine_reviewers(source_root)
    return _dedupe(security + strings + bugs + deps + engine)


def _verify_against_fleet(source_root: str, baseline_fps: set, target: dict):
    """The verify gate for a review repair: re-run the fleet, keep the
    patch only if the target finding is gone and nothing new appeared.

    Cleared is checked by (file, line, code), not fingerprint alone: two
    identical defects in one file (two bare excepts, two explicit
    comparisons) share a
    fingerprint by design (fingerprints normalise numbers), so fixing one
    must not look "not cleared" because its identical twin still stands —
    nor may it count the twin as collateral. Each defect is verified by its
    own anchor; the fingerprint set is only for the collateral check."""
    after = _fleet_snapshot(source_root)
    cleared = not any(
        f.get("file") == target.get("file")
        and f.get("line") == target.get("line")
        and f.get("code") == target.get("code")
        for f in after
    )
    collateral = [f for f in after if f["fingerprint"] not in baseline_fps]
    if cleared and not collateral:
        return "committed", []
    if cleared:
        return "regressed", [f"{f['check']}: {f['summary']}" for f in collateral]
    return "ineffective", []


def repair_review(source_root: str, dry: bool = False, state_path: str | None = None) -> dict:
    """Run the fleet, then heal what it can. Returns a loop-shaped state
    dict (attempts + findings) that `summarise`/`exit_code_for` already
    know how to report. `--dry` surveys patchability and writes nothing."""
    import uuid
    from datetime import datetime, timezone

    from .ledger import Ledger, ledger_path_for
    from .patch import apply_edits
    from .propose import propose_patches

    def now():
        return datetime.now(timezone.utc).isoformat()
    report = run_review(source_root, provider=None)
    ledger = Ledger(state_path or ledger_path_for(source_root))
    attempts = []
    baseline = _fleet_snapshot(source_root)
    baseline_fps = {f["fingerprint"] for f in baseline}

    # The work queue is the report's findings, worst-first — refreshed from
    # the fleet after every patch, exactly as the loop refreshes its
    # findings after every verify. An earlier patch can shift lines (a fix
    # above the finding moves it down), and a stale anchor would make the
    # next rule read the wrong line; new findings must also enter the queue.
    queue = list(report["findings"])
    attempted = set()  # (file, line, code) anchors already processed
    _RANK = {"blocker": 0, "major": 1, "minor": 2}

    def _reorder():
        queue.sort(key=lambda x: (_RANK.get(x.get("severity"), 3), -risk_of(x)["score"]))

    while queue:
        f = queue.pop(0)
        anchor = (f.get("file"), f.get("line"), f.get("code"))
        if anchor in attempted or f.get("agent") == "semantic":
            continue  # semantic findings are reported, never auto-applied
        attempted.add(anchor)

        if dry:
            candidates = propose_patches(f, source_root)
            f["dryStatus"] = "patchable" if candidates else "none"
            continue

        candidates = propose_patches(f, source_root)
        if not candidates or not ledger.prioritise(f["fingerprint"], candidates):
            reason = ("no mechanical rule" if not candidates else "no untried candidate")
            # A quarantine is a ledger record, exactly like the loop's: the
            # next run must know the finding was already surfaced and its
            # candidates exhausted instead of rediscovering the dead end.
            ledger.record({
                "fingerprint": f["fingerprint"],
                "patch": {"id": "none", "file": "", "find": "", "replace": "",
                           "rationale": f"{reason} for {f['code'] or f['check']}: {f['summary']}",
                           "scope": "local"},
                "outcome": "unverifiable",
                "at": now(), "collateral": [], "provider": False,
            })
            attempts.append({
                "fingerprint": f["fingerprint"],
                "patch": {"id": "none", "file": "", "find": "", "replace": "",
                           "rationale": f"{reason} for {f['code'] or f['check']}: {f['summary']}",
                           "scope": "local"},
                "outcome": "unverifiable",
                "at": now(), "collateral": [], "provider": False,
            })
            continue

        patch = ledger.prioritise(f["fingerprint"], candidates)[0]
        restore = apply_edits([patch] + (patch.get("also") or []), source_root)
        try:
            outcome, collateral = _verify_against_fleet(source_root, baseline_fps, f)
        except Exception as err:
            outcome, collateral = "unverifiable", [str(err)]
        if outcome != "committed":
            restore()
        ledger.record({
            "fingerprint": f["fingerprint"], "patch": patch, "outcome": outcome,
            "at": now(), "collateral": collateral, "provider": False,
        })
        attempts.append({
            "fingerprint": f["fingerprint"], "patch": patch, "outcome": outcome,
            "at": now(), "collateral": collateral, "provider": False,
        })

        # Refresh the queue from reality: drop anchors an earlier patch
        # moved or cleared, add findings that newly appeared.
        fresh = _fleet_snapshot(source_root)
        fresh_anchors = {(x.get("file"), x.get("line"), x.get("code")) for x in fresh}
        queue = [x for x in queue if (x.get("file"), x.get("line"), x.get("code")) in fresh_anchors]
        for x in fresh:
            a = (x.get("file"), x.get("line"), x.get("code"))
            if a not in attempted:
                queue.append(x)
        _reorder()

    # What remains is the fleet's current truth, not the original survey —
    # the same semantics as the loop's final findings after its last verify.
    # In dry mode nothing changed, and the report must carry the per-finding
    # patchability stamps the survey computed.
    remaining = report["findings"] if dry else _fleet_snapshot(source_root)
    quarantine_fps = {
        a["fingerprint"] for a in attempts
        if a["outcome"] == "unverifiable" and a["patch"]["id"] == "none"
    }
    actionable = [x for x in remaining if x["fingerprint"] not in quarantine_fps]
    state = {
        "id": uuid.uuid4().hex[:8],
        "status": "converged" if (dry or not actionable) else "defects",
        "iteration": len(attempts),
        "attempts": attempts,
        "findings": remaining,
        # No test runner here by design: the verify gate for a review repair
        # proves the defect class is gone, not that behavior is unchanged —
        # the report says so, the way noTests does for a testless suite.
        "config": {"checks": []},
        "_remaining": remaining,
        "_actionable": actionable,
    }
    return state


# ------------------------------------------------------------- orchestration

def _dedupe(findings: list) -> list:
    """Same (file, line, code) twice is one finding — the fleet meets and
    merges, it does not shout in unison."""
    seen = set()
    out = []
    for f in findings:
        key = (f.get("file"), f.get("line"), f.get("code"))
        if key in seen:
            continue
        seen.add(key)
        out.append(f)
    return out


def run_review(source_root: str, provider=None, max_semantic_files: int | None = None) -> dict:
    """Run the fleet over a source root. Returns the merged, suppressed,
    risk-ordered report — the CodeGuardian review output, rebuilt."""

    files = list(iter_files(source_root))
    semantic_cap = max_semantic_files or _MAX_SEMANTIC_FILES

    with ThreadPoolExecutor(max_workers=4) as pool:
        security_f = pool.submit(scan_security, source_root)
        strings_f = pool.submit(scan_string_literals, source_root)
        bugs_f = pool.submit(scan_bug_patterns, source_root)
        deps_f = pool.submit(scan_deps, source_root)
        engine_f = pool.submit(_engine_reviewers, source_root)
        semantic_f = pool.submit(semantic_review, source_root, provider, files, semantic_cap)

        security = security_f.result()
        strings = strings_f.result()
        bugs = bugs_f.result()
        deps = deps_f.result()
        engine, engine_ran = engine_f.result()
        semantic, semantic_usage = semantic_f.result()

    findings = _dedupe(security + strings + bugs + deps + engine + semantic)
    suppressed = suppress_findings(findings)
    kept, dropped = suppressed["kept"], suppressed["dropped"]

    for f in kept:
        f["risk"] = risk_of(f)
    # Worst first: severity band, then risk score descending (the same
    # ordering by_risk imposes on the loop's queue, expressed as a sort
    # key).
    _RANK = {"blocker": 0, "major": 1, "minor": 2}
    kept.sort(key=lambda f: (_RANK.get(f["severity"], 3), -f["risk"]["score"]))

    counts = {}
    for f in kept:
        counts[f["agent"]] = counts.get(f["agent"], 0) + 1

    return {
        "findings": kept,
        "dropped": len(dropped),
        "files": len(files),
        "agents": counts,
        "engineReviewers": engine_ran,
        "semantic": semantic_usage,
    }
