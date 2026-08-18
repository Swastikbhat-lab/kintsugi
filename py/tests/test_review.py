"""The review fleet — the CodeGuardian multi-agent review rebuilt into the
Python engine. The rule agents (security, bug patterns, deps) must be exact
and deterministic; the semantic reviewer must go through the provider seam
and degrade gracefully when no model is configured; the orchestration must
dedupe, suppress, risk-score and order worst-first."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from kintsugi.provider import create_provider
from kintsugi.report import (
    exit_code_for,
    review_html,
    review_json,
    review_markdown,
    summarise,
)
from kintsugi.review import (
    repair_review,
    run_review,
    scan_bug_patterns,
    scan_deps,
    scan_security,
    scan_string_literals,
    semantic_review,
)
from kintsugi.risk import risk_of


def make_repo(tmp_path, files):
    for path, content in files.items():
        full = tmp_path / path
        full.parent.mkdir(parents=True, exist_ok=True)
        with open(full, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
    return str(tmp_path)


# ------------------------------------------------------------- security agent

def test_security_finds_sqli_hardcoded_secret_and_shell(tmp_path):
    root = make_repo(tmp_path, {
        "app.py": (
            "import sqlite3, subprocess, os\n"
            "def get_user(name):\n"
            "    con = sqlite3.connect('db.sqlite')\n"
            "    cur = con.cursor()\n"
            "    cur.execute(f\"SELECT * FROM users WHERE name = '{name}'\")\n"
            "    subprocess.run(cmd, shell=True)\n"
            "    os.system('curl http://example.com/x')\n"
            "API_KEY = 'sk-live-3f9a2c8d1b4e5f6a7c8d9e0f1a2b3c4d'\n"
        ),
    })
    findings = scan_security(root)
    by_code = {f["code"] for f in findings}
    assert "RV010" in by_code      # SQL injection
    assert "RV011" in by_code      # hardcoded secret
    assert "RV012" in by_code      # shell=True / os.system
    assert "RV014" in by_code      # plaintext http://
    sqli = next(f for f in findings if f["code"] == "RV010")
    assert sqli["severity"] == "blocker"
    assert sqli["line"] == 5
    # A security finding must score as security, not as generic noise.
    assert risk_of(sqli)["score"] >= 8


def test_security_scans_js_xss_sinks(tmp_path):
    root = make_repo(tmp_path, {
        "view.js": "el.innerHTML = userInput;\n",
    })
    findings = scan_security(root)
    assert any(f["code"] == "RV016" for f in findings)


def test_security_ignores_vendored_and_binary(tmp_path):
    root = make_repo(tmp_path, {
        "src/ok.py": "x = 1\n",
        "node_modules/pkg/index.js": "el.innerHTML = x;\n",
        "data.bin": "not\x00text",
    })
    findings = scan_security(root)
    assert all("node_modules" not in f["file"] for f in findings)


# ------------------------------------------------------------- bug patterns

def test_bug_patterns_ast_and_line(tmp_path):
    root = make_repo(tmp_path, {
        "bugs.py": (
            "def f(items, acc=[]):\n"
            "    try:\n"
            "        risky()\n"
            "    except:\n"
            "        raise\n"
            "    try:\n"
            "        pass\n"
            "    except:\n"
            "        pass\n"
            "    if len(items) == 0:\n"
            "        return acc\n"
            "    return range(len(items))\n"
        ),
        "logic.js": "if (x = y) { run(); }\n",
        # Every comparison operator — none of these is an assignment, and
        # none may be flagged as one.
        "logic-clean.js": (
            "if (a === b) { run(); }\n"
            "if (x !== y) { run(); }\n"
            "if (p == q) { run(); }\n"
            "if (r != s) { run(); }\n"
            "while (i >= n) { i++; }\n"
            "while (j <= m) { j++; }\n"
        ),
    })
    findings = scan_bug_patterns(root)
    by_code = {f["code"] for f in findings}
    assert "RV202" in by_code      # bare except
    assert "RV208" in by_code      # bare except: pass
    assert "RV203" in by_code      # mutable default arg
    assert "RV204" in by_code      # len() == 0 / explicit comparison
    assert "RV205" in by_code      # range(len(..))
    assert "RV201" in by_code      # assignment in condition (JS)
    clean = [f for f in findings if f["file"].endswith("logic-clean.js")]
    assert not any(f["code"] == "RV201" for f in clean), \
        "comparison operators are not assignments: " + str(clean)


def test_security_exec_not_exec_method(tmp_path):
    root = make_repo(tmp_path, {
        "clean.js": (
            "const m = pattern.exec(text);\n"
            "child_process.exec('git', ['status']);\n"
        ),
        "bad.py": (
            "eval(user_input)\n"
            "exec(dynamic_code)\n"
        ),
    })
    findings = scan_security(root)
    flagged = {(f["file"].replace("\\", "/").rsplit("/", 1)[-1], f["line"])
               for f in findings if f["code"] == "RV013"}
    assert ("clean.js", 1) not in flagged   # RegExp.exec — a method call
    assert ("clean.js", 2) not in flagged   # child_process.exec — a method call
    assert ("bad.py", 1) in flagged         # eval( is an interpreter
    assert ("bad.py", 2) in flagged         # exec( is an interpreter


def test_security_ignores_heuristic_examples_in_comments(tmp_path):
    """RV011 must not flag heuristic examples written as documentation:
    `# API_KEY = "sk-live-…"` in a comment is the rule explaining itself,
    not a hardcoded secret. A real assignment on a code line still is."""
    root = make_repo(tmp_path, {
        "notes.py": (
            "# API_KEY = \"sk-live-3f9a2c8d1b4e5f6a7c8d9e0f1a2b3c4d\" — the detector's example\n"
            "# SECRET = \"hunter2hunter2hunter2\" stays; CACHE_KEY = \"cart\" does not.\n"
        ),
        "notes.ts": (
            "// API_KEY = \"sk-live-3f9a2c8d1b4e5f6a7c8d9e0f1a2b3c4d\" — hardcoded credential\n"
            " * JSDoc continuation: TOKEN = \"ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab\"\n"
        ),
        "app.py": "API_KEY = \"sk-live-3f9a2c8d1b4e5f6a7c8d9e0f1a2b3c4d\"\n",
    })
    findings = scan_security(root)
    rv011 = [f for f in findings if f["code"] == "RV011"]
    # The comments yield nothing; the real assignment yields both RV011
    # rules (vendor prefix and credential-like value) on the same line.
    assert rv011, rv011
    assert all(f["file"].endswith("app.py") for f in rv011), [f["file"] for f in rv011]


def test_security_ignores_all_rule_examples_in_comments(tmp_path):
    """The security scanner is comment-aware for every rule, not just
    RV011: a heuristic example in a full-line comment is documentation,
    not code, so no rule may fire on it — RV012 shell=True, RV014 http://,
    RV016 innerHTML, RV017 md5(, RV013 eval(. The same pattern on a real
    code line still fires."""
    root = make_repo(tmp_path, {
        "notes.py": (
            "# subprocess.run(cmd, shell=True) — command injection example\n"
            "# url = \"http://example.com/x\" — plaintext channel example\n"
            "# el.innerHTML = userInput — XSS sink example\n"
            "# md5(password) — weak crypto example\n"
            "# eval(user_input) — interpreter example\n"
        ),
        "real.py": (
            "import subprocess\n"
            "subprocess.run(cmd, shell=True)\n"
            'url = "http://example.com/x"\n'
            "el.innerHTML = userInput\n"
        ),
    })
    findings = scan_security(root)
    notes = [f for f in findings if f["file"].endswith("notes.py")]
    assert notes == [], f"comments are documentation, not findings: {notes}"
    by_code = {f["code"] for f in findings}
    assert {"RV012", "RV014", "RV016"} <= by_code, by_code


def test_security_flags_stripe_and_github_fine_grained_keys(tmp_path):
    """The newer secret families are covered too: Stripe `sk_live_` keys
    and GitHub fine-grained PATs (`github_pat_`) fire RV011 on the line
    and RV020 in string content — the classic prefix list didn't reach
    the underscore forms."""
    root = make_repo(tmp_path, {
        "pay.py": (
            'API_KEY = "sk_' 'live_51H3XyJk9zTpQwErYuIoPaSdFgHjKlZx2vB4nM6"\n'
            'TOKEN = "github_pat_' '11ABCDEFG0abcdefghijklmnopqrstuvwxyz2345678901_XXXX"\n'
        ),
    })
    # Both lines fire the vendor-prefix rule (plus the credential-like
    # rule — the established multi-fire), proving the new prefixes reached
    # the prefix list.
    vendor = [f for f in scan_security(root)
              if f["code"] == "RV011" and "vendor" in f["summary"]]
    assert len(vendor) == 2, [f["summary"] for f in vendor]
    strings = scan_string_literals(root)
    by_loc = {(f["file"].replace("\\", "/").rsplit("/", 1)[-1], f["line"]) for f in strings}
    assert ("pay.py", 1) in by_loc  # sk_live_ in a string literal
    assert ("pay.py", 2) in by_loc  # github_pat_ in a string literal


def test_string_literals_flag_secrets_in_docstrings_and_strings(tmp_path):
    """RV020: a secret-shaped value inside a string literal or docstring
    is a committed secret-shaped thing — the class the RV011 comment-skip
    leaves. Full-line comments stay exempt (heuristic examples are
    documentation, not strings), and the rule agents' own regex-pattern
    strings never match themselves: a pattern writes `sk-[A-Za-z0-9]` with
    a bracket class, and `[` is not a character."""
    root = make_repo(tmp_path, {
        "doc.py": (
            '"""Use API_KEY = "sk-ant-api03-9f8e7d6c5b4a3f2e1d0c9b8a7f6e5d4c3b2a1f0" here."""\n'
            "def f():\n"
            '    """sk-live-3f9a2c8d1b4e5f6a7c8d9e0f1a2b3c4d is the value."""\n'
            '    secret = "AKIAIOSFODNN7EXAMPLE"\n'
            "    return secret\n"
        ),
        "notes.ts": (
            '    // API_KEY = "sk-live-3f9a2c8d1b4e5f6a7c8d9e0f1a2b3c4d" — heuristic example\n'
            '    /* TOKEN = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab" in a block comment */\n'
            '    const client = "sk-abc123def456ghi789jkl012";\n'
        ),
        "rules.py": (
            "import re\n"
            '_RE = re.compile(r"\\b(?:sk-[A-Za-z0-9]|AKIA[A-Z0-9]{16}|ghp_[A-Za-z0-9]|xox[bap]-[A-Za-z0-9]|-----BEGIN)")\n'
        ),
    })
    findings = scan_string_literals(root)
    by_loc = {(f["file"].replace("\\", "/").rsplit("/", 1)[-1], f["line"])
              for f in findings}
    assert ("doc.py", 1) in by_loc   # module docstring
    assert ("doc.py", 3) in by_loc   # function docstring
    assert ("doc.py", 4) in by_loc   # string literal value
    assert ("notes.ts", 3) in by_loc  # JS string literal
    # Heuristic examples in comments are comments, not strings.
    assert ("notes.ts", 1) not in by_loc
    assert ("notes.ts", 2) not in by_loc
    # Regex-pattern strings describe the pattern; they are not secrets.
    assert not any(f["file"].endswith("rules.py") for f in findings)
    assert findings and all(f["severity"] == "blocker" for f in findings)
    assert all(f["agent"] == "strings" for f in findings)


def test_bug_patterns_file_handle(tmp_path):
    root = make_repo(tmp_path, {
        "fh.py": "f = open('data.txt')\nread = f.read()\n",
        "ok.py": "with open('data.txt') as fh:\n    data = fh.read()\n",
        "managed.py": (
            "class Log:\n"
            "    def __init__(self, path):\n"
            "        self._fh = open(path, 'a')\n"
            "    def close(self):\n"
            "        self._fh.close()\n"
        ),
    })
    findings = scan_bug_patterns(root)
    rv206 = [f for f in findings if f["code"] == "RV206"]
    # The leak flags; the with-managed and explicitly-closed handles do not
    # (RV206 is about forgotten handles, not style).
    assert len(rv206) == 1
    assert rv206[0]["file"].endswith("fh.py")


def test_bug_patterns_ignore_rule_examples_in_comments(tmp_path):
    """The bug-pattern line rules are comment-aware like the security
    scanner: a heuristic example in a full-line comment is documentation,
    not code, so RV204/RV205/RV206 (and RV201 in JS) never fire on it."""
    root = make_repo(tmp_path, {
        "notes.py": (
            "# if x == True: — explicit comparison example\n"
            "# for i in range(len(items)): — range example\n"
            "# f = open('data.txt') — file handle example\n"
        ),
        "notes.js": "// if (x = y) { — assignment-in-condition example\n",
        "real.py": (
            "def f(ok, items):\n"
            "    if ok == True:\n"
            "        return range(len(items))\n"
            "    return open('data.txt')\n"
        ),
    })
    findings = scan_bug_patterns(root)
    notes = [f for f in findings if "notes" in f["file"]]
    assert notes == [], f"comments are documentation, not findings: {notes}"
    by_code = {f["code"] for f in findings}
    assert {"RV204", "RV205", "RV206"} <= by_code, by_code


# ------------------------------------------------------------- dependency agent

def test_deps_unpinned_and_deprecated(tmp_path):
    root = make_repo(tmp_path, {
        "requirements.txt": "requests\nflask==2.3.0\npycrypto==2.6.1\n",
    })
    findings = scan_deps(root)
    by_code = {f["code"] for f in findings}
    assert "RV301" in by_code      # unpinned requests
    assert "RV302" in by_code      # deprecated pycrypto
    pinned = [f for f in findings if "flask" in f["summary"]]
    assert pinned == []            # pinned, maintained dep is fine


# ------------------------------------------------------------- semantic agent

def _mock_provider(tmp_path, entries):
    mock_path = tmp_path / "mock.json"
    with open(mock_path, "w", encoding="utf-8") as fh:
        json.dump(entries, fh)
    return create_provider({"llmMock": str(mock_path)})


def test_semantic_review_uses_provider_and_attaches_context(tmp_path):
    root = make_repo(tmp_path, {
        "pay.py": (
            "def charge(total):\n"
            "    if total > 100:\n"
            "        return apply_fee(total)\n"
            "    return total\n"
        ),
    })
    provider = _mock_provider(tmp_path, [{
        "match": {"contains": "pay.py"},
        "reviews": [{
            "line": 2, "severity": "major", "code": "RV401",
            "message": "fee skipped when total exactly equals 100",
            "suggestion": "use >= to include the boundary",
        }],
    }])
    findings, usage = semantic_review(root, provider, _collect(root))
    assert len(findings) == 1
    f = findings[0]
    assert f["code"] == "RV401"
    assert f["severity"] == "major"
    assert f["line"] == 2
    assert f["suggestion"]
    assert "Symbols" in f["context"]        # RAG context attached
    assert "def charge" in f["context"]
    assert usage["skipped"] is False


def _collect(root):
    from kintsugi.review import iter_files
    return list(iter_files(root))


def test_semantic_review_skipped_without_provider(tmp_path):
    root = make_repo(tmp_path, {"a.py": "x = 1\n"})
    findings, usage = semantic_review(root, None, _collect(root))
    assert findings == []
    assert usage["skipped"] is True


def test_semantic_review_ignores_bad_lines_and_codes(tmp_path):
    root = make_repo(tmp_path, {"a.py": "x = 1\n"})
    provider = _mock_provider(tmp_path, [{
        "match": {"contains": "a.py"},
        "reviews": [
            {"line": 99, "severity": "major", "code": "RV401",
             "message": "out of range", "suggestion": "s"},
            {"line": 1, "severity": "major", "code": "RV999",
             "message": "unknown code", "suggestion": "s"},
            {"line": 1, "severity": "major", "code": "RV401",
             "message": "kept", "suggestion": "s"},
        ],
    }])
    findings, _ = semantic_review(root, provider, _collect(root))
    assert len(findings) == 1
    assert findings[0]["evidence"]["message"] == "kept"


# ------------------------------------------------------------- orchestration

def test_run_review_dedupes_suppresses_and_orders(tmp_path):
    root = make_repo(tmp_path, {
        "pyproject.toml": "[project]\nname = 'demo'\nversion = '0.1'\n",
        "creds.py": (
            "API_KEY = 'sk-live-3f9a2c8d1b4e5f6a7c8d9e0f1a2b3c4d'\n"
            "def f(x):\n"
            "    try:\n"
            "        return x\n"
            "    except:\n"
            "        return None\n"
        ),
    })
    report = run_review(root, provider=None)
    codes = {f["code"] for f in report["findings"]}
    assert "RV011" in codes
    assert "RV202" in codes
    # Worst first: the hardcoded secret (blocker) precedes the bare except.
    assert report["findings"][0]["severity"] == "blocker"
    assert report["findings"][0]["code"] == "RV011"
    # Risk score is attached and reflects the security family.
    assert report["findings"][0]["risk"]["score"] >= 8
    # No semantic findings without a provider, and the report says so.
    assert report["semantic"]["skipped"] is True


def test_run_review_semantic_with_mock(tmp_path):
    root = make_repo(tmp_path, {
        "pyproject.toml": "[project]\nname = 'demo'\nversion = '0.1'\n",
        "pay.py": "def charge(total):\n    return total\n",
    })
    provider = _mock_provider(tmp_path, [{
        "match": {"contains": "pay.py"},
        "reviews": [{
            "line": 1, "severity": "minor", "code": "RV402",
            "message": "negative totals not rejected", "suggestion": "validate input",
        }],
    }])
    report = run_review(root, provider=provider)
    assert any(f["code"] == "RV402" for f in report["findings"])
    assert report["semantic"]["skipped"] is False


# ------------------------------------------------------------- repair pass

def _summarise(state):
    s = summarise(state, state.get("_actionable", []))
    s["findingsRemaining"] = len(state.get("_remaining", []))
    return s


def test_repair_review_fixes_rv011_secret(tmp_path):
    root = make_repo(tmp_path, {
        "app.py": "API_KEY = \"sk-prod-abc123def456xyz789\"\n",
    })
    state = repair_review(root, state_path=str(tmp_path / "ledger.json"))
    s = _summarise(state)
    assert len(s["committed"]) == 1
    assert "os.environ" in (tmp_path / "app.py").read_text(encoding="utf-8")
    assert exit_code_for(s, False) == 0


def test_repair_review_fixes_rv202_bare_except(tmp_path):
    root = make_repo(tmp_path, {
        "app.py": "def f(x):\n    try:\n        return x\n    except:\n        return None\n",
    })
    state = repair_review(root, state_path=str(tmp_path / "ledger.json"))
    s = _summarise(state)
    assert any("RV202" in a["patch"]["rationale"] for a in s["committed"])
    text = (tmp_path / "app.py").read_text(encoding="utf-8")
    assert "except Exception:" in text
    assert "    except:\n" not in text


def test_repair_review_fixes_rv204_truthiness(tmp_path):
    root = make_repo(tmp_path, {
        "app.py": (
            "def f(ok, items):\n"
            "    if ok == True:\n"
            "        return 1\n"
            "    if len(items) == 0:\n"
            "        return 0\n"
            "    return 2\n"
        ),
    })
    state = repair_review(root, state_path=str(tmp_path / "ledger.json"))
    s = _summarise(state)
    assert len(s["committed"]) == 2
    text = (tmp_path / "app.py").read_text(encoding="utf-8")
    assert "if ok:" in text
    assert "if not items:" in text


def test_repair_review_quarantines_unfixable(tmp_path):
    root = make_repo(tmp_path, {
        "app.py": "def f(items):\n    return range(len(items))\n",
    })
    before = (tmp_path / "app.py").read_text(encoding="utf-8")
    state = repair_review(root, state_path=str(tmp_path / "ledger.json"))
    s = _summarise(state)
    assert s["committed"] == []
    assert len(s["quarantined"]) >= 1   # RV205 has no mechanical rule
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == before
    assert exit_code_for(s, False) == 1          # still actionable
    assert exit_code_for(s, True) == 0           # quarantined-ok relaxes it


def test_repair_review_reverts_regression(tmp_path, monkeypatch):
    root = make_repo(tmp_path, {
        "app.py": "def f(ok):\n    if ok == True:\n        return 1\n    return 0\n",
    })
    before = (tmp_path / "app.py").read_text(encoding="utf-8")

    def bad_propose(finding, source_root):
        if finding.get("code") == "RV204":
            return [{
                "file": finding["file"],
                "find": "if ok == True:",
                "replace": "if subprocess.run(cmd, shell=True):",
                "rationale": "bad patch for the regression test",
                "scope": "local",
            }]
        return []

    monkeypatch.setattr("kintsugi.propose.propose_patches", bad_propose)
    state = repair_review(root, state_path=str(tmp_path / "ledger.json"))
    s = _summarise(state)
    assert len(s["reverted"]) == 1               # regressed: cleared but collateral
    assert "RV012" in s["reverted"][0]["collateral"][0]  # the shell=True call
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == before


def test_repair_review_ledger_skips_dead_end(tmp_path, monkeypatch):
    root = make_repo(tmp_path, {
        "app.py": "def f(ok):\n    if ok == True:\n        return 1\n    return 0\n",
    })
    ledger_path = str(tmp_path / "ledger.json")

    def bad_propose(finding, source_root):
        if finding.get("code") == "RV204":
            return [{
                "file": finding["file"],
                "find": "if ok == True:",
                "replace": "if subprocess.run(cmd, shell=True):",
                "rationale": "bad patch for the ledger test",
                "scope": "local",
            }]
        return []

    monkeypatch.setattr("kintsugi.propose.propose_patches", bad_propose)
    repair_review(root, state_path=ledger_path)
    repair_review(root, state_path=ledger_path)

    import json
    with open(ledger_path, encoding="utf-8") as fh:
        attempts = json.loads(fh.read())
    rv204 = [a for a in attempts if a["patch"].get("find") == "if ok == True:"]
    assert len(rv204) == 1                        # dead end tried once, then remembered
    assert rv204[0]["outcome"] == "regressed"
    # The second run quarantines the finding instead of re-trying it.
    quarantined = [a for a in attempts if a["patch"].get("id") == "none"]
    assert any("RV204" in a["patch"]["rationale"] for a in quarantined)


def test_repair_review_dry_writes_nothing(tmp_path):
    root = make_repo(tmp_path, {
        "app.py": "API_KEY = \"sk-prod-abc123def456xyz789\"\n",
    })
    before = (tmp_path / "app.py").read_text(encoding="utf-8")
    state = repair_review(root, dry=True, state_path=str(tmp_path / "ledger.json"))
    assert any(f.get("dryStatus") == "patchable" for f in state["findings"])
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == before
    assert not os.path.exists(str(tmp_path / "ledger.json"))


def test_cli_review_fix_end_to_end(tmp_path):
    dirty = make_repo(tmp_path / "dirty", {
        "app.py": (
            "API_KEY = \"sk-prod-abc123def456xyz789\"\n"
            "def f(x):\n"
            "    try:\n"
            "        return x\n"
            "    except:\n"
            "        return None\n"
        ),
    })
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run(
        [sys.executable, "-m", "kintsugi", "--review", "--fix",
         "--source", dirty, "--state", str(tmp_path / "ledger.json")],
        capture_output=True, text=True, env=env, timeout=120, check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    text = (tmp_path / "dirty" / "app.py").read_text(encoding="utf-8")
    assert "os.environ" in text
    assert "except Exception:" in text

    # Unfixable findings still gate: a deps-only repo quarantines (exit 1),
    # and --quarantined-ok relaxes it.
    deps = make_repo(tmp_path / "deps", {"requirements.txt": "requests\n"})
    base = [sys.executable, "-m", "kintsugi", "--review", "--fix", "--source", deps,
            "--state", str(tmp_path / "ledger2.json")]
    r1 = subprocess.run(base, capture_output=True, text=True, env=env,
                        timeout=120, check=False)
    assert r1.returncode == 1, r1.stdout + r1.stderr
    r2 = subprocess.run(base + ["--quarantined-ok"], capture_output=True,
                        text=True, env=env, timeout=120, check=False)
    assert r2.returncode == 0, r2.stdout + r2.stderr


# ------------------------------------------------------------- reports

def test_review_reports_markdown_json_html(tmp_path):
    root = make_repo(tmp_path, {
        "app.py": "API_KEY = 'sk-live-3f9a2c8d1b4e5f6a7c8d9e0f1a2b3c4d'\n",
    })
    report = run_review(root, provider=None)
    md = review_markdown(report, root)
    assert "Kintsugi review fleet" in md
    assert "BLOCKER" in md
    assert "RV011" in md
    js = review_json(report, root)
    assert js["count"] >= 1
    assert js["findings"][0]["code"] == "RV011"
    assert js["findings"][0]["file"] == "app.py"
    html = review_html(report, root)
    assert "<table>" in html
    assert "RV011" in html


def test_cli_review_gates_and_clean_exits_zero(tmp_path):
    dirty = make_repo(tmp_path / "dirty", {
        "app.py": "import subprocess\nsubprocess.run(cmd, shell=True)\n",
    })
    clean = make_repo(tmp_path / "clean", {"app.py": "x = 1\n"})
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    base = [sys.executable, "-m", "kintsugi", "--review"]
    r1 = subprocess.run(base + ["--source", dirty], capture_output=True,
                        text=True, env=env, timeout=120, check=False)
    assert r1.returncode == 1, r1.stdout + r1.stderr   # blocker/major findings gate
    assert "RV012" in r1.stdout
    r2 = subprocess.run(base + ["--source", clean], capture_output=True,
                        text=True, env=env, timeout=120, check=False)
    assert r2.returncode == 0, r2.stdout + r2.stderr


def test_fleet_self_review_phantom_classes_stay_zero():
    """Dogfood regression: the full fleet over kintsugi itself.

    Two phantom classes were real bugs in the rule agents — RV201's
    assignment-in-condition regex matched every comparison operator
    (`===`, `!==`, `==`, `>=`), and RV013 flagged RegExp.exec /
    child_process.exec method calls and `exec('literal', ...)`
    invocations as eval. Both are fixed; this test keeps them at zero.

    RV201 must be zero everywhere: a genuine `if (x = y)` is a defect
    and should fail here until it is fixed. RV013 may only flag
    interpreter forms (`eval(...)`, `exec(<expression>)`) — the planted
    eval/exec in test fixtures are fake by design, and the rule's own
    doc comment is a tolerated self-reference, but a `.exec()` method
    call or a literal-argument `exec('cmd', ...)` is a phantom.
    """
    root = Path(__file__).resolve().parents[2]  # py/tests/ -> repo root
    findings = run_review(str(root)).get("findings", [])

    rv201 = [f for f in findings if f["code"] == "RV201"]
    assert not rv201, (
        "phantom RV201 (comparison operator flagged as assignment): "
        + ", ".join(f"{f['file']}:{f['line']}" for f in rv201)
    )

    phantoms = []
    for f in findings:
        if f["code"] != "RV013":
            continue
        snippet = (f.get("evidence") or {}).get("snippet", "")
        if re.search(r"\.exec\s*\(", snippet) or re.search(
            r"\bexec\s*\(\s*['\"]", snippet
        ):
            phantoms.append(f"{f['file']}:{f['line']} {snippet!r}")
    assert not phantoms, (
        "phantom RV013 (method/literal exec flagged as eval): " + "; ".join(phantoms)
    )


def test_fleet_self_review_secrets_clean_outside_tests():
    """Dogfood regression: the hardcoded-secret classes stay at zero in
    real engine code. RV011 (line-level secrets) must not flag heuristic
    examples in doc comments — the comment-skip — and RV020 (secrets inside
    string literals and docstrings) must not flag docstring slips. Test
    fixtures deliberately plant key-shaped strings — that is their job —
    so findings are only legal under test/fixture/demo trees. Either class
    surfacing in engine code fails here."""
    root = Path(__file__).resolve().parents[2]  # py/tests/ -> repo root
    findings = run_review(str(root)).get("findings", [])
    outside = [
        f for f in findings if f["code"] in ("RV011", "RV020")
        and not re.search(r"(^|/)(tests?|fixture|demo)(/|$)",
                          f["file"].replace("\\", "/"))
    ]
    assert not outside, (
        "hardcoded-secret finding in engine code: "
        + "; ".join(f"{f['file']}:{f['line']} {f['summary']}" for f in outside)
    )


def test_fleet_self_review_security_rules_clean_outside_tests():
    """Dogfood regression: the security rule agents must not flag their
    own documentation or rule definitions. Every security-rule finding
    (RV0xx line rules) outside test/fixture/demo trees must be one of the
    documented by-design classes — the engine genuinely shells out
    (checks.py, config.py) and fingerprints with sha1 (fingerprint.py,
    ledger.py). A comment example, a docstring example, or a rule-string
    self-match outside the allowlist is a regression of the
    comment-awareness or the anti-self-match rule rewrites."""
    root = Path(__file__).resolve().parents[2]  # py/tests/ -> repo root
    findings = run_review(str(root)).get("findings", [])
    SECURITY = {"RV010", "RV012", "RV013", "RV014", "RV015",
                "RV016", "RV017", "RV018", "RV019"}
    ALLOW = {
        ("checks.py", "RV012"),      # the engine shells out to check commands
        ("config.py", "RV012"),      # same, in the interpreter probe
        ("fingerprint.py", "RV017"), # sha1 for non-crypto fingerprinting
        ("ledger.py", "RV017"),      # sha1 for the ledger path key
    }
    outside = [
        f for f in findings if f["code"] in SECURITY
        and not re.search(r"(^|/)(tests?|fixture|demo)(/|$)",
                          f["file"].replace("\\", "/"))
        and (os.path.basename(f["file"]), f["code"]) not in ALLOW
    ]
    assert not outside, (
        "security self-reference in engine code: "
        + "; ".join(f"{f['file']}:{f['line']} {f['summary']}" for f in outside)
    )


def test_fleet_self_review_bug_patterns_clean_outside_tests():
    """Dogfood regression: the line-level bug-pattern rules (RV204
    truthiness, RV205 range-over-index, RV206 file handles) must not flag
    their own rule strings, docstrings, or comment examples — the same
    self-reference class the security scanner was cleaned of. Every finding
    of these codes outside test/fixture/demo trees is a regression.
    (RV201 is gated at zero everywhere in the phantom-class test; the
    AST-based RV202/RV203/RV208 can't fire on comments or strings.)"""
    root = Path(__file__).resolve().parents[2]  # py/tests/ -> repo root
    findings = run_review(str(root)).get("findings", [])
    outside = [
        f for f in findings if f["code"] in ("RV204", "RV205", "RV206")
        and not re.search(r"(^|/)(tests?|fixture|demo)(/|$)",
                          f["file"].replace("\\", "/"))
    ]
    assert not outside, (
        "bug-pattern self-reference in engine code: "
        + "; ".join(f"{f['file']}:{f['line']} {f['summary']}" for f in outside)
    )
