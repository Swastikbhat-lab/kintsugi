"""P104 classification — the perf scanner must attach its decision to each
finding, because the rule is deliberately never auto-repaired: a blocking
sleep's duration IS the behavior, and the verify gate cannot check timing.
"""

import os
import tempfile
import textwrap

from kintsugi.lint_perf import scan_file


def scan(text):
    fd, path = tempfile.mkstemp(suffix=".py")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        return scan_file(path, "app.py")
    finally:
        os.unlink(path)


def test_p104_classifies_async_constant_zero_and_computed_sleeps():
    out = scan(textwrap.dedent('''
        import asyncio
        import time

        async def poll():
            while True:
                time.sleep(1)

        def pace():
            for _ in range(10):
                time.sleep(0.5)

        def spin():
            for _ in range(10):
                time.sleep(0)

        def retry():
            delay = 2
            while True:
                time.sleep(delay)
    '''))
    assert len(out) == 4, out
    joined = "\n".join(out)
    assert "in an async function" in joined, out
    assert "delay is the behavior" in joined, out
    assert "scheduler yield" in joined, out
    assert "computed-duration" in joined, out
    # Every P104 line carries the leading code token the strict parser lifts.
    assert all(": P104 " in line for line in out)


def test_p104_async_wins_over_the_argument_shape():
    # Even sleep(0) blocks the event loop — the async context is the
    # deciding class, not the argument value.
    out = scan(textwrap.dedent('''
        import asyncio
        import time

        async def spin():
            while True:
                time.sleep(0)
    '''))
    assert len(out) == 1, out
    assert "in an async function" in out[0], out


def test_p104_re_compile_and_append_findings_are_unchanged():
    out = scan(textwrap.dedent('''
        import re

        def scan(lines):
            for line in lines:
                _re = re.compile(r"\\d+")
                _re.match(line)

        def collect(items):
            result = []
            for x in items:
                result.append(x)
            return result
    '''))
    assert len(out) == 2, out
    codes = sorted("P101" if "P101" in line else "P103" for line in out)
    assert codes == ["P101", "P103"], out
