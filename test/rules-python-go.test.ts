import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync, mkdirSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { proposePatches } from '../src/propose.js';
import type { Finding } from '../src/types.js';

function makeRepo(files: Record<string, string>): string {
  const root = mkdtempSync(join(tmpdir(), 'kintsugi-rules-'));
  for (const [path, content] of Object.entries(files)) {
    const full = join(root, path);
    mkdirSync(join(full, '..'), { recursive: true });
    writeFileSync(full, content);
  }
  return root;
}

function finding(over: Partial<Finding>): Finding {
  return {
    fingerprint: 'f',
    check: 'py:lint',
    severity: 'minor',
    summary: 's',
    evidence: {},
    ...over,
  };
}

const apply = (text: string, p: { find: string; replace: string }) => {
  assert.ok(text.includes(p.find), `anchor ${JSON.stringify(p.find)} not in file`);
  return text.replace(p.find, p.replace);
};

// ------------------------------------------------------------- F401

test('F401: removes a whole-line unused import, collapsing a blank line', async () => {
  const root = makeRepo({
    'src/util.py': 'import os\n\n\ndef greet(name: str) -> str:\n    return f"hello {name}"\n',
  });
  const file = join(root, 'src/util.py');
  const [p] = await proposePatches(finding({
    file, line: 1, code: 'F401',
    summary: "F401 [*] `os` imported but unused",
    evidence: { message: "F401 [*] `os` imported but unused", col: 8, code: 'F401' },
  }), root);

  assert.ok(p, 'expected a patch');
  assert.equal(p.find, 'import os\n');
  assert.equal(p.replace, '');
  const text = await import('node:fs').then((f) => f.readFileSync(file, 'utf8'));
  const after = text.replace(p.find, p.replace);
  assert.ok(!after.includes('import os'));
  assert.ok(!after.includes('\n\n\ndef'), 'no double blank left behind');
});

test('F401: accepts the single-quote spelling older ruff versions use', async () => {
  const root = makeRepo({ 'u.py': "import os\n\n\ndef g() -> str:\n    return 'x'\n" });
  const [p] = await proposePatches(finding({
    file: join(root, 'u.py'), line: 1, code: 'F401',
    summary: "F401 [*] 'os' imported but unused",
    evidence: { message: "F401 [*] 'os' imported but unused", code: 'F401' },
  }), root);
  assert.ok(p);
});

test('F401: removes one name from a multi-name import', async () => {
  const root = makeRepo({ 'u.py': 'import os, sys\n\n\ndef g() -> str:\n    return sys.platform\n' });
  const file = join(root, 'u.py');
  const [p] = await proposePatches(finding({
    file, line: 1, code: 'F401',
    summary: "F401 [*] `os` imported but unused",
    evidence: { message: "F401 [*] `os` imported but unused", code: 'F401' },
  }), root);

  assert.ok(p);
  assert.equal(p.replace, 'import sys');
});

test('F401: refuses a non-unique anchor rather than guessing', async () => {
  const root = makeRepo({
    // The comment repeats the import text, so `import os\n` is not unique.
    'u.py': 'import os\n# import os\n\n\ndef g() -> str:\n    return "x"\n',
  });
  const patches = await proposePatches(finding({
    file: join(root, 'u.py'), line: 1, code: 'F401',
    summary: "F401 [*] `os` imported but unused",
    evidence: { message: "F401 [*] `os` imported but unused", code: 'F401' },
  }), root);
  assert.deepEqual(patches, []);
});

// ------------------------------------------------------------- I001

test('I001: sorts an unsorted stdlib import block', async () => {
  const root = makeRepo({
    'src/app.py': 'import sys\nimport os\n\n\ndef run() -> str:\n    return f"{os.name}:{sys.platform}"\n',
  });
  const file = join(root, 'src/app.py');
  const [p] = await proposePatches(finding({
    file, line: 1, code: 'I001',
    summary: 'I001 [*] Import block is un-sorted or un-formatted',
    evidence: { message: 'I001 [*] Import block is un-sorted or un-formatted', code: 'I001' },
  }), root);

  assert.ok(p);
  assert.equal(p.find, 'import sys\nimport os');
  assert.equal(p.replace, 'import os\nimport sys');
});

test('I001: groups stdlib before third-party, third-party before first-party', async () => {
  const root = makeRepo({
    'app.py': 'from src import tax\nimport requests\nimport os\n\n\ndef run() -> str:\n    return str(tax)\n',
  });
  const [p] = await proposePatches(finding({
    file: join(root, 'app.py'), line: 1, code: 'I001',
    summary: 'I001 [*] Import block is un-sorted or un-formatted',
    evidence: { message: 'I001 [*] Import block is un-sorted or un-formatted', code: 'I001' },
  }), root);

  assert.ok(p);
  assert.equal(p.replace, 'import os\nimport requests\nfrom src import tax');
});

test('I001: refuses blocks with comments or parenthesized imports', async () => {
  const root = makeRepo({
    'a.py': 'import sys\nimport os  # keep\n\n\ndef run() -> str:\n    return "x"\n',
    'b.py': 'from x import (a, b)\n\n\ndef run() -> str:\n    return str(a)\n',
  });
  const [a] = await proposePatches(finding({
    file: join(root, 'a.py'), line: 1, code: 'I001',
    summary: 'I001 [*] Import block is un-sorted or un-formatted',
    evidence: { message: 'I001 [*] Import block is un-sorted or un-formatted', code: 'I001' },
  }), root);
  const [b] = await proposePatches(finding({
    file: join(root, 'b.py'), line: 1, code: 'I001',
    summary: 'I001 [*] Import block is un-sorted or un-formatted',
    evidence: { message: 'I001 [*] Import block is un-sorted or un-formatted', code: 'I001' },
  }), root);
  assert.ok(!a);
  assert.ok(!b);
});

// ------------------------------------------------------------- stale constant

test('py:test: a failing assertion reveals the right constant', async () => {
  const root = makeRepo({
    'src/tax.py': 'def apply_tax(amount: float) -> float:\n    return amount * 0.08\n',
    'test_tax.py': 'from src.tax import apply_tax\n\n\ndef test_apply_tax():\n    assert apply_tax(100) == 10\n',
  });
  const [p] = await proposePatches(finding({
    check: 'py:test', severity: 'blocker',
    file: join(root, 'test_tax.py'), line: 5,
    summary: 'assert 8.0 == 10',
    evidence: { message: 'assert 8.0 == 10' },
  }), root);

  assert.ok(p, 'expected the constant to be repaired');
  assert.equal(p.find, 'amount * 0.08');
  assert.equal(p.replace, 'amount * 0.1');
  assert.equal(p.file, join(root, 'src/tax.py'));
});

test('py:test: supports the mirrored assertion `assert want == f(n)`', async () => {
  const root = makeRepo({
    'tax.py': 'def apply_tax(amount: float) -> float:\n    return amount * 0.08\n',
    'test_tax.py': 'from tax import apply_tax\n\n\ndef test():\n    assert 10 == apply_tax(100)\n',
  });
  const [p] = await proposePatches(finding({
    check: 'py:test', severity: 'blocker',
    file: join(root, 'test_tax.py'), line: 5,
    summary: 'assert 8.0 == 10',
    evidence: { message: 'assert 8.0 == 10' },
  }), root);
  assert.ok(p);
  assert.equal(p.replace, 'amount * 0.1');
});

test('py:test: refuses a non-clean ratio like 10/3', async () => {
  const root = makeRepo({
    'tax.py': 'def split(amount: float) -> float:\n    return amount * 3\n',
    'test_tax.py': 'from tax import split\n\n\ndef test():\n    assert split(3) == 10\n',
  });
  const patches = await proposePatches(finding({
    check: 'py:test', severity: 'blocker',
    file: join(root, 'test_tax.py'), line: 5,
    summary: 'assert 9 == 10',
    evidence: { message: 'assert 9 == 10' },
  }), root);
  assert.deepEqual(patches, []);
});

// ------------------------------------------------------------- go

test('go:test: removes an unused import spec from an import block', async () => {
  const root = makeRepo({
    'main.go': 'package main\n\nimport (\n\t"fmt"\n\t"os"\n)\n\nfunc main() {\n\t_ = os.Args\n}\n',
  });
  const file = join(root, 'main.go');
  const [p] = await proposePatches(finding({
    check: 'go:test', severity: 'blocker',
    file, line: 4,
    summary: 'imported and not used: "fmt"',
    evidence: { message: 'imported and not used: "fmt"' },
  }), root);

  assert.ok(p);
  assert.equal(p.find, '\n\t"fmt"\n');
  assert.equal(p.replace, '\n');
});

test('go:test: removes a whole-line unused import', async () => {
  const root = makeRepo({
    'main.go': 'package main\n\nimport "fmt"\n\nfunc main() {\n\tfmt.Println("x")\n}\n',
  });
  const file = join(root, 'main.go');
  const [p] = await proposePatches(finding({
    check: 'go:test', severity: 'blocker',
    file, line: 3,
    summary: 'imported and not used: "fmt"',
    evidence: { message: 'imported and not used: "fmt"' },
  }), root);
  assert.ok(p);
  // Line 3 is not the first line, so the anchor includes the preceding newline.
  assert.equal(p.find, '\nimport "fmt"\n');
  assert.equal(p.replace, '\n');
});

test('go:test: Equal(t, want, f(n)) reveals the constant', async () => {
  const root = makeRepo({
    'tax.go': 'package tax\n\nfunc applyTax(amount float64) float64 {\n\treturn amount * 0.08\n}\n',
    'tax_test.go': 'package tax\n\nimport "testing"\n\nfunc TestApplyTax(t *testing.T) {\n\tassert.Equal(t, 10, applyTax(100))\n}\n',
  });
  const [p] = await proposePatches(finding({
    check: 'go:test', severity: 'blocker',
    file: join(root, 'tax_test.go'), line: 6,
    summary: 'expected 10, got 5',
    evidence: { message: 'expected 10, got 5' },
  }), root);
  assert.ok(p, 'expected the constant to be repaired');
  assert.equal(p.find, 'amount * 0.08');
  assert.equal(p.replace, 'amount * 0.1');
  assert.equal(p.file, join(root, 'tax.go'));
});

test('go:test: the plain `if got := f(n); got != want` shape works too', async () => {
  const root = makeRepo({
    'tax.go': 'package tax\n\nfunc applyTax(amount float64) float64 {\n\treturn amount * 0.08\n}\n',
    'tax_test.go': 'package tax\n\nimport "testing"\n\nfunc TestApplyTax(t *testing.T) {\n\tif got := applyTax(100); got != 10 {\n\t\tt.Fatalf("expected %v, got %v", 10, got)\n\t}\n}\n',
  });
  const [p] = await proposePatches(finding({
    check: 'go:test', severity: 'blocker',
    file: join(root, 'tax_test.go'), line: 6,
    summary: 'expected 10, got 5',
    evidence: { message: 'expected 10, got 5' },
  }), root);
  assert.ok(p);
  assert.equal(p.replace, 'amount * 0.1');
});

test('a rule patch applies cleanly through applyEdits', async () => {
  const root = makeRepo({
    'src/tax.py': 'def apply_tax(amount: float) -> float:\n    return amount * 0.08\n',
    'test_tax.py': 'from src.tax import apply_tax\n\n\ndef test_apply_tax():\n    assert apply_tax(100) == 10\n',
  });
  const [p] = await proposePatches(finding({
    check: 'py:test', severity: 'blocker',
    file: join(root, 'test_tax.py'), line: 5,
    summary: 'assert 8.0 == 10',
    evidence: { message: 'assert 8.0 == 10' },
  }), root);
  assert.ok(p);
  const { applyEdits } = await import('../src/patch.js');
  const restore = applyEdits([p], root);
  const after = await import('node:fs').then((f) => f.readFileSync(join(root, 'src/tax.py'), 'utf8'));
  assert.ok(after.includes('amount * 0.1'));
  assert.ok(!after.includes('amount * 0.08'));
  restore();
  const back = await import('node:fs').then((f) => f.readFileSync(join(root, 'src/tax.py'), 'utf8'));
  assert.ok(back.includes('amount * 0.08'));
});

// ------------------------------------------------------------- E711–E714

async function e7Patches(root: string, content: string, line: number, code: string) {
  const file = join(root, 'a.py');
  writeFileSync(file, content);
  const message = `${code} Comparison`;
  return proposePatches(finding({
    file, line, code,
    summary: message, evidence: { message, col: 12, code },
  }), root);
}

test('E711: rewrites `== None` to `is None`', async () => {
  const root = makeRepo({});
  const [p] = await e7Patches(root, 'def c(x):\n    return x == None\n', 2, 'E711');
  assert.ok(p);
  assert.equal(p.find, '    return x == None');
  assert.equal(p.replace, '    return x is None');
});

test('E711: rewrites `!= None` to `is not None`', async () => {
  const root = makeRepo({});
  const [p] = await e7Patches(root, 'def c(x):\n    return x != None\n', 2, 'E711');
  assert.ok(p);
  assert.equal(p.replace, '    return x is not None');
});

test('E711: the negated form lands directly on the final edit', async () => {
  // `not x == None` half-rewritten would come back as a brand-new E714 on
  // the verify gate's re-run and regress the patch.
  const root = makeRepo({});
  const [p] = await e7Patches(root, 'def c(x):\n    return not x == None\n', 2, 'E711');
  assert.ok(p);
  assert.equal(p.replace, '    return x is not None');
});

test('E711: rewrites every occurrence on the line together', async () => {
  // ruff reports `x == None and y == None` as one finding (same message,
  // same fingerprint) — a partial rewrite would leave it behind.
  const root = makeRepo({});
  const [p] = await e7Patches(root, 'def c(x, y):\n    return x == None and y == None\n', 2, 'E711');
  assert.ok(p);
  assert.equal(p.replace, '    return x is None and y is None');
});

test('E711: refuses chained comparisons', async () => {
  const root = makeRepo({});
  const fwd = await e7Patches(root, 'def c(x, y):\n    return x == None == y\n', 2, 'E711');
  const rev = await e7Patches(root, 'def c(a, x):\n    return a == x == None\n', 2, 'E711');
  assert.deepEqual(fwd, []);
  assert.deepEqual(rev, []);
});

test('E711: handles attribute operands', async () => {
  const root = makeRepo({});
  const [p] = await e7Patches(
    root, 'class C:\n    def m(self):\n        return self.x == None\n', 3, 'E711');
  assert.ok(p);
  assert.equal(p.replace, '        return self.x is None');
});

test('E712: rewrites bool comparisons to identity', async () => {
  const root = makeRepo({});
  const cases: Array<[string, string]> = [
    ['def c(x):\n    return x == True\n', '    return x is True'],
    ['def c(x):\n    return x != False\n', '    return x is not False'],
    ['def c(x):\n    return not x == True\n', '    return x is not True'],
  ];
  for (const [content, want] of cases) {
    const [p] = await e7Patches(root, content, 2, 'E712');
    assert.ok(p, `expected a patch for ${JSON.stringify(content)}`);
    assert.equal(p.replace, want);
  }
});

test('E713: rewrites `not x in y` to `x not in y`', async () => {
  const root = makeRepo({});
  const [p] = await e7Patches(root, 'def c(x, y):\n    return not x in y\n', 2, 'E713');
  assert.ok(p);
  assert.equal(p.replace, '    return x not in y');
});

test('E714: rewrites `not x is y` to `x is not y`', async () => {
  const root = makeRepo({});
  const [p] = await e7Patches(root, 'def c(x, y):\n    return not x is y\n', 2, 'E714');
  assert.ok(p);
  assert.equal(p.replace, '    return x is not y');
});

test('E714: refuses a `not` operand rather than corrupting the line', async () => {
  const root = makeRepo({});
  const pats = await e7Patches(root, 'def c(x, y):\n    return not x is not y\n', 2, 'E714');
  assert.deepEqual(pats, []);
});

test('E7: refuses a non-unique anchor', async () => {
  const root = makeRepo({});
  const pats = await e7Patches(
    root, 'def c(x):\n    return x == None\n    return x == None\n', 2, 'E711');
  assert.deepEqual(pats, []);
});

// ------------------------------------------------------------- E721

async function e721Patches(root: string, content: string, line: number) {
  return e7Patches(root, content, line, 'E721');
}

test('E721: rewrites `type(x) == int` to isinstance', async () => {
  const root = makeRepo({});
  const [p] = await e721Patches(root, 'def c(x):\n    return type(x) == int\n', 2);
  assert.ok(p);
  assert.equal(p.replace, '    return isinstance(x, int)');
});

test('E721: rewrites `type(x) != int` to not isinstance', async () => {
  const root = makeRepo({});
  const [p] = await e721Patches(root, 'def c(x):\n    return type(x) != int\n', 2);
  assert.ok(p);
  assert.equal(p.replace, '    return not isinstance(x, int)');
});

test('E721: handles `type()` on the right of the comparison', async () => {
  const root = makeRepo({});
  const cases: Array<[string, string]> = [
    ['def c(x):\n    return int == type(x)\n', '    return isinstance(x, int)'],
    ['def c(x):\n    return int != type(x)\n', '    return not isinstance(x, int)'],
  ];
  for (const [content, want] of cases) {
    const [p] = await e721Patches(root, content, 2);
    assert.ok(p, `expected a patch for ${JSON.stringify(content)}`);
    assert.equal(p.replace, want);
  }
});

test('E721: the negated form lands directly on the final edit', async () => {
  const root = makeRepo({});
  const cases: Array<[string, string]> = [
    ['def c(x):\n    return not type(x) == int\n', '    return not isinstance(x, int)'],
    ['def c(x):\n    return not type(x) != int\n', '    return isinstance(x, int)'],
  ];
  for (const [content, want] of cases) {
    const [p] = await e721Patches(root, content, 2);
    assert.ok(p, `expected a patch for ${JSON.stringify(content)}`);
    assert.equal(p.replace, want);
  }
});

test('E721: two type() calls become the identity test', async () => {
  const root = makeRepo({});
  const cases: Array<[string, string]> = [
    ['def c(x, y):\n    return type(x) == type(y)\n', '    return type(x) is type(y)'],
    ['def c(x, y):\n    return type(x) != type(y)\n', '    return type(x) is not type(y)'],
    ['def c(x, y):\n    return not type(x) == type(y)\n', '    return type(x) is not type(y)'],
    ['def c(x, y):\n    return not type(x) != type(y)\n', '    return type(x) is type(y)'],
  ];
  for (const [content, want] of cases) {
    const [p] = await e721Patches(root, content, 2);
    assert.ok(p, `expected a patch for ${JSON.stringify(content)}`);
    assert.equal(p.replace, want);
  }
});

test('E721: handles dotted and subscript types', async () => {
  const root = makeRepo({});
  const cases: Array<[string, string]> = [
    ['def c(x):\n    return type(x) == collections.OrderedDict\n', '    return isinstance(x, collections.OrderedDict)'],
    ['def c(x):\n    return type(x) == list[int]\n', '    return isinstance(x, list[int])'],
    ['def c(x):\n    return type(x[0]) == int\n', '    return isinstance(x[0], int)'],
    ['def c(x):\n    return type(f()) == int\n', '    return isinstance(f(), int)'],
  ];
  for (const [content, want] of cases) {
    const [p] = await e721Patches(root, content, 2);
    assert.ok(p, `expected a patch for ${JSON.stringify(content)}`);
    assert.equal(p.replace, want);
  }
});

test('E721: rewrites every occurrence on the line together', async () => {
  const root = makeRepo({});
  const [p] = await e721Patches(
    root, 'def c(a, b):\n    return type(a) == int and type(b) == str\n', 2);
  assert.ok(p);
  assert.equal(p.replace, '    return isinstance(a, int) and isinstance(b, str)');
});

test('E721: refuses chained comparisons', async () => {
  const root = makeRepo({});
  const tail = await e721Patches(root, 'def c(x, y):\n    return type(x) == int == y\n', 2);
  const head = await e721Patches(root, 'def c(a, x):\n    return a == type(x) == int\n', 2);
  assert.deepEqual(tail, []);
  assert.deepEqual(head, []);
});

test('E721: refuses a keyword right-hand side', async () => {
  const root = makeRepo({});
  const pats = await e721Patches(root, 'def c(x):\n    return type(x) == None\n', 2);
  assert.deepEqual(pats, []);
});

test('E721: refuses a truncated subscript rather than corrupting the line', async () => {
  const root = makeRepo({});
  const pats = await e721Patches(
    root, 'def c(x):\n    return type(x) == dict[str, list[int]]\n', 2);
  assert.deepEqual(pats, []);
});

test('E721: leaves the identity form alone', async () => {
  const root = makeRepo({});
  const pats = await e721Patches(root, 'def c(x):\n    return type(x) is int\n', 2);
  assert.deepEqual(pats, []);
});

test('E721: refuses a mid-identifier type anchor', async () => {
  const root = makeRepo({});
  const pats = await e721Patches(root, 'def c(x):\n    return mytype(x) == int\n', 2);
  assert.deepEqual(pats, []);
});

test('E721: refuses a non-unique anchor', async () => {
  const root = makeRepo({});
  const pats = await e721Patches(
    root, 'def c(x):\n    return type(x) == int\n    return type(x) == int\n', 2);
  assert.deepEqual(pats, []);
});

// ------------------------------------------------------------- P101 (hoist re.compile)

test('P101: hoists a constant re.compile above the loop', async () => {
  const root = makeRepo({
    'app.py': 'import re\n\ndef scan(lines):\n    for line in lines:\n        _re = re.compile(r"\\d+")\n        m = _re.match(line)\n        if m: print(m.group(0))\n',
  });
  const file = join(root, 'app.py');
  const [p] = await proposePatches(finding({
    file, line: 5, code: 'P101', check: 'py:perf',
    summary: 'P101 regex compiled inside a loop — hoist it above the loop',
    evidence: { message: 'P101 regex compiled inside a loop — hoist it above the loop', code: 'P101' },
  }), root);
  assert.ok(p, 'expected a hoist patch');
  const after = apply(readFileSync(file, 'utf8'), p);
  assert.ok(after.includes('    _re = re.compile(r"\\d+")\n    for line in lines:'),
    `hoisted above the loop:\n${after}`);
  assert.ok(!/for line in lines:\n\n?    _re =/.test(after), 'compile no longer first in body');
});

test('P101: refuses a variable pattern (would change per-iteration semantics)', async () => {
  const root = makeRepo({
    'app.py': 'import re\n\ndef scan(lines):\n    for line in lines:\n        _re = re.compile(line)\n        _re.match(line)\n',
  });
  const pats = await proposePatches(finding({
    file: join(root, 'app.py'), line: 4, code: 'P101', check: 'py:perf',
    summary: 'P101 regex compiled inside a loop — hoist it above the loop',
    evidence: { message: 'P101 regex compiled inside a loop — hoist it above the loop', code: 'P101' },
  }), root);
  assert.deepEqual(pats, []);
});

test('P101: refuses when the name is used before the loop', async () => {
  const root = makeRepo({
    'app.py': 'import re\n\n_re = None\nfor line in ["1"]:\n    _re = re.compile(r"\\d+")\n    _re.match(line)\n',
  });
  const pats = await proposePatches(finding({
    file: join(root, 'app.py'), line: 4, code: 'P101', check: 'py:perf',
    summary: 'P101 regex compiled inside a loop — hoist it above the loop',
    evidence: { message: 'P101 regex compiled inside a loop — hoist it above the loop', code: 'P101' },
  }), root);
  assert.deepEqual(pats, []);
});

test('P101: refuses when the compile is the only body statement (empty loop)', async () => {
  const root = makeRepo({
    'app.py': 'import re\n\nfor _ in [1]:\n    _re = re.compile(r"\\d+")\n',
  });
  const pats = await proposePatches(finding({
    file: join(root, 'app.py'), line: 3, code: 'P101', check: 'py:perf',
    summary: 'P101 regex compiled inside a loop — hoist it above the loop',
    evidence: { message: 'P101 regex compiled inside a loop — hoist it above the loop', code: 'P101' },
  }), root);
  assert.deepEqual(pats, []);
});

// ------------------------------------------------------------- P103 (append → comprehension)

test('P103: rewrites a pure append loop as a comprehension', async () => {
  const root = makeRepo({
    'app.py': 'def collect(items):\n    result = []\n    for x in items:\n        result.append(x)\n    return result\n',
  });
  const file = join(root, 'app.py');
  const [p] = await proposePatches(finding({
    file, line: 4, code: 'P103', check: 'py:perf',
    summary: 'P103 list built with .append() inside a loop — a comprehension is faster',
    evidence: { message: 'P103 list built with .append() inside a loop — a comprehension is faster', code: 'P103' },
  }), root);
  assert.ok(p, 'expected a comprehension patch');
  const after = apply(readFileSync(file, 'utf8'), p);
  assert.ok(after.includes('result = [x for x in items]'), after);
});

test('P103: refuses a loop whose body has more than the append', async () => {
  const root = makeRepo({
    'app.py': 'def collect(items):\n    result = []\n    for x in items:\n        result.append(x)\n        total += x\n    return result\n',
  });
  const pats = await proposePatches(finding({
    file: join(root, 'app.py'), line: 4, code: 'P103', check: 'py:perf',
    summary: 'P103 list built with .append() inside a loop — a comprehension is faster',
    evidence: { message: 'P103 list built with .append() inside a loop — a comprehension is faster', code: 'P103' },
  }), root);
  assert.deepEqual(pats, []);
});

test('P103: refuses an iterable with a comma (tuple unpacking)', async () => {
  const root = makeRepo({
    'app.py': 'def collect(items):\n    result = []\n    for x in items, other:\n        result.append(x)\n    return result\n',
  });
  const pats = await proposePatches(finding({
    file: join(root, 'app.py'), line: 4, code: 'P103', check: 'py:perf',
    summary: 'P103 list built with .append() inside a loop — a comprehension is faster',
    evidence: { message: 'P103 list built with .append() inside a loop — a comprehension is faster', code: 'P103' },
  }), root);
  assert.deepEqual(pats, []);
});

test('P103: refuses when the loop variable is read after the loop', async () => {
  const root = makeRepo({
    'app.py': 'def collect(items):\n    result = []\n    for x in items:\n        result.append(x)\n    print(x)\n    return result\n',
  });
  const pats = await proposePatches(finding({
    file: join(root, 'app.py'), line: 4, code: 'P103', check: 'py:perf',
    summary: 'P103 list built with .append() inside a loop — a comprehension is faster',
    evidence: { message: 'P103 list built with .append() inside a loop — a comprehension is faster', code: 'P103' },
  }), root);
  assert.deepEqual(pats, []);
});

// ------------------------------------------------------------- F841 (unused local)

test('F841: removes a dead literal assignment', async () => {
  const root = makeRepo({
    'app.py': 'def run():\n    x = 5\n    return 0\n',
  });
  const file = join(root, 'app.py');
  const [p] = await proposePatches(finding({
    file, line: 2, code: 'F841',
    summary: "F841 [*] Local variable `x` is assigned to but never used",
    evidence: { message: "F841 [*] Local variable `x` is assigned to but never used", code: 'F841' },
  }), root);
  assert.ok(p, 'expected removal');
  assert.equal(p.replace, '\n');
});

test('F841: refuses a call RHS (side effects)', async () => {
  const root = makeRepo({
    'app.py': 'def run():\n    x = fetch()\n    return 0\n',
  });
  const pats = await proposePatches(finding({
    file: join(root, 'app.py'), line: 2, code: 'F841',
    summary: "F841 [*] Local variable `x` is assigned to but never used",
    evidence: { message: "F841 [*] Local variable `x` is assigned to but never used", code: 'F841' },
  }), root);
  assert.deepEqual(pats, []);
});
