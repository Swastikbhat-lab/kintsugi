"""Cross-engine review-fleet parity.

The review fleet is *one implementation, two engines*: the TypeScript engine
runs the same Python rule-agent script (`review_scan.py`) the Python engine
backs, and both engines' reports go through mirrored risk/suppression/
report code. This test pins that claim down the way test_parity.py pins the
loop's: both engines run as real subprocesses against the same fixture, and
the review report must come out identical.

  - survey parity: `--review --llm-mock reviews.json --json` — the same
    findings (file, line, code, severity, agent, message, risk), the same
    counts, by-agent tallies, engine-reviewer set, and semantic replay
    (tokens/cost), plus the same blocker/major exit code;
  - fix parity: `--review --fix` on separate fixture copies — the same
    repair attempts (outcome, find, replace, rationale, scope) recorded in
    the ledger and byte-identical resulting files, modulo the random
    fallback value the secret repair embeds (both engines draw their own
    uuid, which is the only legitimate difference).
"""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PY_DIR = Path(__file__).resolve().parents[1]
TSX = REPO_ROOT / "node_modules" / "tsx" / "dist" / "cli.mjs"
TS_CLI = REPO_ROOT / "src" / "cli.ts"
NODE = shutil.which("node")
HAS_TS = bool(NODE) and TSX.exists() and TS_CLI.exists()

pytestmark = pytest.mark.skipif(
    not HAS_TS,
    reason="needs the TS engine (node + repo node_modules)",
)

# The secret repair replaces the literal with an os.environ lookup whose
# fallback is a fresh uuid in BOTH engines — normalize it when comparing
# replace strings and final file content.
_RANDOM_FALLBACK = re.compile(r'"([0-9a-f]{32})"')


def _write(path: Path, content: str) -> None:
    # Explicit LF: the rule agents and repair rules anchor on the bytes
    # they read, and the TS engine's find/replace strings are LF-built.
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)


# One planted defect per fleet family: RV011 secrets (vendor prefix +
# credential-like), RV010 SQLi, RV013 eval, RV014 plaintext http, RV019
# timeout-less request, RV203 mutable default, RV202 bare except, RV204
# truthiness, RV206 open-without-with. A JS file exercises cross-language
# scanning (the bug-pattern agent is Python-only, security is not).
CREDS = (
    "import requests\n"
    "\n"
    'API_KEY = "sk-abc123def456"\n'
    'SECRET = "super-secret-value-12345"\n'
    'TOKEN = "ghp_ABC123def456"\n'
    "\n"
    "def run(query):\n"
    '    return cursor.execute(f"SELECT * FROM users WHERE id = {query}")\n'
    "\n"
    "def fetch():\n"
    '    return requests.get("http://example.com/data")\n'
    "\n"
    "def parse(data):\n"
    "    return eval(data)\n"
    "\n"
    "def check(items, acc=[]):\n"
    "    try:\n"
    "        return acc\n"
    "    except:\n"
    "        return None\n"
    "    if len(items) == 0:\n"
    "        return acc\n"
    "    return range(len(items))\n"
    "\n"
    "def swallow():\n"
    "    try:\n"
    "        pass\n"
    "    except:\n"
    "        pass\n"
    "\n"
    "def ok_flag(flag):\n"
    "    return flag == True\n"
)

APP_JS = (
    "function render(user) {\n"
    '  document.getElementById("out").innerHTML = user.name;\n'
    "}\n"
)

REVIEWS = [
    {
        "match": {"contains": "creds.py"},
        "usage": {"inputTokens": 1000, "outputTokens": 200},
        "reviews": [
            {
                "line": 6,
                "severity": "major",
                "code": "RV401",
                "message": "query is interpolated into SQL before validation",
                "suggestion": "bind parameters",
            },
            {
                "line": 999,
                "severity": "major",
                "code": "RV402",
                "message": "out of range line must be dropped",
                "suggestion": "n/a",
            },
        ],
    }
]


def make_fixture(tmp_path: Path, python_marked: bool) -> None:
    src = tmp_path / "src"
    src.mkdir(parents=True, exist_ok=True)
    _write(src / "creds.py", CREDS)
    _write(src / "app.js", APP_JS)
    if python_marked:
        # A Python-marked repo turns on the engine's own reviewers (py:perf,
        # py:best-practices) — shared scripts, so findings must agree too.
        _write(tmp_path / "pyproject.toml",
               '[project]\nname = "review-demo"\nversion = "0.1.0"\n')
    _write(tmp_path / "reviews.json", json.dumps(REVIEWS))


def _decode(r: subprocess.CompletedProcess) -> subprocess.CompletedProcess:
    r.stdout = r.stdout.decode("utf-8", errors="replace")
    r.stderr = r.stderr.decode("utf-8", errors="replace")
    return r


def run_ts(root: Path, *extra: str) -> subprocess.CompletedProcess:
    return _decode(subprocess.run(
        [NODE, str(TSX), str(TS_CLI), "--source", str(root), *extra],
        capture_output=True, timeout=300,
    ))


def run_py(root: Path, *extra: str) -> subprocess.CompletedProcess:
    return _decode(subprocess.run(
        [sys.executable, "-m", "kintsugi", "--source", str(root), *extra],
        capture_output=True, timeout=300, cwd=str(PY_DIR),
    ))


def norm_finding(f: dict) -> dict:
    return {k: f.get(k) for k in
            ("file", "line", "code", "severity", "agent", "message", "risk")}


# ------------------------------------------------------------- survey parity

def test_review_survey_parity(tmp_path):
    """Same fixture, both engines, same mock semantic replay: identical
    findings, counts, agent tallies, engine-reviewer set, semantic usage,
    and exit code (both must gate on the planted blocker/major)."""
    make_fixture(tmp_path, python_marked=True)
    mock = tmp_path / "reviews.json"

    ts = run_ts(tmp_path, "--review", "--llm-mock", str(mock), "--json")
    py = run_py(tmp_path, "--review", "--llm-mock", str(mock), "--json")

    assert ts.returncode == py.returncode == 1, (
        f"both engines must gate on blocker/major (ts={ts.returncode}, "
        f"py={py.returncode})\n{ts.stderr}\n{py.stderr}"
    )

    a = json.loads(ts.stdout)
    b = json.loads(py.stdout)
    assert a["files"] == b["files"]
    assert a["count"] == b["count"], (a["count"], b["count"])
    assert a["byAgent"] == b["byAgent"], (a["byAgent"], b["byAgent"])
    assert a["engineReviewers"] == b["engineReviewers"]
    assert a["semantic"] == b["semantic"], (a["semantic"], b["semantic"])
    assert [norm_finding(f) for f in a["findings"]] == \
        [norm_finding(f) for f in b["findings"]]

    # The semantic replay landed exactly one in-range RV401.
    assert sum(1 for f in a["findings"] if f["code"] == "RV401") == 1
    # The out-of-range RV402 was dropped by the line-anchor validation.
    assert not any(f["code"] == "RV402" for f in a["findings"])


# ------------------------------------------------------------- fix parity

def test_review_fix_parity(tmp_path):
    """`--review --fix` converges to the same repairs: the same attempts
    recorded in each engine's ledger (modulo the random secret fallback)
    and byte-identical resulting files."""
    ts_root = tmp_path / "ts"
    py_root = tmp_path / "py"
    make_fixture(ts_root, python_marked=False)
    make_fixture(py_root, python_marked=False)

    ts = run_ts(ts_root, "--review", "--fix", "--state", str(ts_root / "ledger.json"))
    py = run_py(py_root, "--review", "--fix", "--state", str(py_root / "ledger.json"))
    assert ts.returncode == py.returncode, (ts.returncode, py.returncode)

    ts_led = json.loads((ts_root / "ledger.json").read_text(encoding="utf-8"))
    py_led = json.loads((py_root / "ledger.json").read_text(encoding="utf-8"))

    def shape(attempt: dict) -> dict:
        return {
            "outcome": attempt["outcome"],
            "find": attempt["patch"]["find"],
            "replace": _RANDOM_FALLBACK.sub(
                '"<random>"', attempt["patch"]["replace"]),
            "rationale": attempt["patch"]["rationale"],
            "scope": attempt["patch"]["scope"],
        }

    ts_shapes = sorted((shape(a) for a in ts_led), key=str)
    py_shapes = sorted((shape(a) for a in py_led), key=str)
    assert ts_shapes == py_shapes, "ledger attempt shapes must match"

    # The mechanical repairs landed: the vendor-prefix secret became an
    # os.environ lookup, the bare except with a real body became
    # `except Exception:`, the truthiness rewrites happened — identically
    # in both engines' files.
    ts_file = (ts_root / "src" / "creds.py").read_text(encoding="utf-8")
    py_file = (py_root / "src" / "creds.py").read_text(encoding="utf-8")
    ts_norm = _RANDOM_FALLBACK.sub('"<random>"', ts_file)
    py_norm = _RANDOM_FALLBACK.sub('"<random>"', py_file)
    assert ts_norm == py_norm, "repaired files must be byte-identical"
    assert 'os.environ.get("API_KEY"' in ts_norm
    assert "except Exception:" in ts_norm
    assert "if not items:" in ts_norm
    assert "return flag" in ts_norm
    # The conservative repair gate holds: weak-entropy values and the
    # pass-only bare except have no mechanical fix — they stand, reported
    # for a human, in both engines.
    assert 'SECRET = "super-secret-value-12345"' in ts_norm
    assert 'TOKEN = "ghp_ABC123def456"' in ts_norm
    assert "except:\n        pass" in ts_norm
    # Unfixable defects stand, reported for a human.
    assert "cursor.execute(f" in ts_norm
    assert "eval(data)" in ts_norm
