"""The no-tests escalation: when a repo has no test runner, the verify gate's
reduced strength must be reported instead of claiming full proof.

A suite of only typecheck/lint checks can prove "no static errors", not
"the behavior is right" — so the report carries a `noTests` flag and the
summary prints a warning line, key-for-key with the TypeScript engine.
"""

from kintsugi.checks import has_test_runner
from kintsugi.report import summarise, summary_lines


def _state(checks):
    return {
        "id": "abc123",
        "config": {"checks": checks},
        "findings": [],
        "attempts": [],
        "iteration": 1,
        "status": "converged",
        "startedAt": "2024-01-01T00:00:00Z",
    }


def test_has_test_runner_detects_named_test_checks():
    assert has_test_runner([{"name": "test", "command": "npm test", "parser": "tap"}])
    assert has_test_runner([{"name": "py:test", "command": "pytest -q", "parser": "strict"}])
    assert not has_test_runner([{"name": "typecheck", "command": "tsc --noEmit", "parser": "tsc"}])
    assert not has_test_runner([{"name": "py:lint", "command": "ruff check .", "parser": "strict"}])


def test_has_test_runner_detects_test_commands_under_other_names():
    assert has_test_runner([{"name": "suite", "command": "go test ./...", "parser": "strict"}])
    assert has_test_runner([{"name": "suite", "command": "cargo test", "parser": "rust"}])
    assert not has_test_runner([{"name": "suite", "command": "cargo clippy -D warnings", "parser": "rust"}])


def test_no_tests_flag_in_report_and_summary():
    s = summarise(_state([{"name": "typecheck", "command": "tsc --noEmit", "parser": "tsc"}]), [])
    assert s["noTests"] is True
    assert any("no test runner" in l for l in summary_lines(s, "."))


def test_test_runner_means_not_flagged():
    s = summarise(_state([{"name": "test", "command": "npm test", "parser": "tap"}]), [])
    assert s["noTests"] is False
    assert not any("no test runner" in l for l in summary_lines(s, "."))
