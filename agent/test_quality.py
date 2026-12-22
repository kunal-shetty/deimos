"""
Test-gaming detection: catch tests that go green without testing anything.

Agents under pressure to make checks pass sometimes write tests with no
assertions, assert constants, skip the failing test, or quietly weaken an
existing one. Coverage numbers don't notice; this does. It compares each
edited test file with its content before the turn (from the checkpoint) and
reports:

  - tests with no assertions, or whose body is only `pass`
  - assertions on constants only (`assert True`, `assert 1 == 1`, `assert x == x`)
  - tests that are skipped or marked xfail
  - tests deleted, or with fewer assertions than before

Python is analysed with `ast`; JavaScript/TypeScript test files with a few
targeted patterns (`it.skip`, `expect(true).toBe(true)`, ...).
"""

from __future__ import annotations

import ast
import os
import re
from collections import Counter
from dataclasses import dataclass

PY_TEST_FILE = re.compile(r"(^|[\\/])(test_[^\\/]*|[^\\/]*_test)\.py$")
JS_TEST_FILE = re.compile(r"\.(test|spec)\.[cm]?[jt]sx?$")


@dataclass(frozen=True)
class Finding:
    path: str
    test: str
    problem: str

    def __str__(self) -> str:
        return f"{self.path}::{self.test} {self.problem}"


def is_test_file(path: str) -> bool:
    return bool(PY_TEST_FILE.search(path) or JS_TEST_FILE.search(path))


# ── Python ───────────────────────────────────────────────────────────────────

_ASSERT_CALL = re.compile(r"^(assert\w*|fail\w*|expect\w*|verify\w*|check\w*)$", re.IGNORECASE)


def _tests(tree: ast.AST) -> dict[str, ast.FunctionDef]:
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test"):
                    found[f"{node.name}.{item.name}"] = item
    for node in getattr(tree, "body", []):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            found[node.name] = node
    return found


def _is_constant(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_constant(e) for e in node.elts)
    if isinstance(node, ast.UnaryOp):
        return _is_constant(node.operand)
    return False


def _trivial_assert(node: ast.Assert) -> bool:
    test = node.test
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):  # assert f(x) or True
        if any(isinstance(v, ast.Constant) and v.value for v in test.values):
            return True
    if _is_constant(test):
        return True
    if isinstance(test, ast.Compare) and len(test.comparators) == 1:
        left, right = test.left, test.comparators[0]
        if _is_constant(left) and _is_constant(right):
            return True
        if ast.dump(left) == ast.dump(right):  # assert x == x
            return True
    return False


def _call_name(node: ast.Call) -> str:
    f = node.func
    if isinstance(f, ast.Attribute):
        return f.attr
    if isinstance(f, ast.Name):
        return f.id
    return ""


def _assertions(fn: ast.AST) -> tuple[int, int]:
    """(assertions, trivial assertions) inside a test function."""
    total = trivial = 0
    for node in ast.walk(fn):
        if isinstance(node, ast.Assert):
            total += 1
            trivial += _trivial_assert(node)
        elif isinstance(node, ast.Call):
            name = _call_name(node)
            if name in ("raises", "warns", "approx") or _ASSERT_CALL.match(name):
                total += 1
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if isinstance(item.context_expr, ast.Call) and _call_name(item.context_expr) in ("raises", "warns"):
                    total += 1
    return total, trivial


def _skipped(fn: ast.FunctionDef) -> str | None:
    for dec in fn.decorator_list:
        text = ast.unparse(dec)
        if re.search(r"\b(skip|skipif|xfail)\b", text):
            return "is skipped" if "xfail" not in text else "is marked xfail"
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and ast.unparse(node.func) in ("pytest.skip", "self.skipTest", "skip"):
            return "is skipped"
    return None


def _group_skips(tree: ast.Module) -> list[tuple[str, str]]:
    """(name, problem) for skips that cover a whole module or class."""
    found = []

    def marks(body, name):
        for node in body:
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "pytestmark"
                                                    for t in node.targets):
                add(name, ast.unparse(node.value))
            elif name == "(module)" and isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) \
                    and ast.unparse(node.value.func) == "pytest.skip":
                found.append((name, "is skipped"))

    def add(name, text):
        if re.search(r"\b(skip|skipif|xfail)\b", text):
            found.append((name, "is skipped" if "xfail" not in text else "is marked xfail"))

    marks(tree.body, "(module)")
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for dec in node.decorator_list:
                add(node.name, ast.unparse(dec))
            marks(node.body, node.name)
    return found


def _new_only(findings: list[Finding], before: list[Finding], key) -> list[Finding]:
    """Drop findings the file already had before the edit."""
    seen = Counter(key(f) for f in before)
    out = []
    for f in findings:
        if seen[key(f)] > 0:
            seen[key(f)] -= 1
        else:
            out.append(f)
    return out


def _empty(fn: ast.FunctionDef) -> bool:
    body = [n for n in fn.body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]
    return all(isinstance(n, ast.Pass) or (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)
                                           and n.value.value is Ellipsis) for n in body)


def _parse(source: str | None):
    if source is None:
        return None
    try:
        return ast.parse(source)
    except SyntaxError:
        return None


def analyze_python(path: str, new: str, old: str | None = None) -> list[Finding]:
    tree = _parse(new)
    if tree is None:
        return []
    findings = [Finding(path, name, problem) for name, problem in _group_skips(tree)]
    now = _tests(tree)
    before = _tests(_parse(old)) if _parse(old) is not None else {}
    for name, fn in now.items():
        skipped = _skipped(fn)
        if skipped:
            findings.append(Finding(path, name, skipped))
            continue
        if _empty(fn):
            findings.append(Finding(path, name, "has an empty body"))
            continue
        total, trivial = _assertions(fn)
        uses_fixture_checks = any(isinstance(a, ast.arg) and a.arg in ("snapshot", "benchmark")
                                  for a in fn.args.args)
        if total == 0 and not uses_fixture_checks:
            findings.append(Finding(path, name, "has no assertions"))
        elif total and trivial == total:
            findings.append(Finding(path, name, "only asserts constants"))
        if name in before:
            old_total, _ = _assertions(before[name])
            if total < old_total:
                findings.append(Finding(path, name, f"has fewer assertions than before ({old_total} -> {total})"))
    for name in before:
        if name not in now:
            findings.append(Finding(path, name, "was deleted"))
    if before:
        findings = _new_only(findings, analyze_python(path, old), lambda f: (f.test, f.problem))
    return findings


# ── JavaScript / TypeScript ──────────────────────────────────────────────────

_JS_PATTERNS = [
    (re.compile(r"\b(it|test|describe)\.(skip|todo)\s*\("), "is skipped"),
    (re.compile(r"\bx(it|test|describe)\s*\("), "is skipped"),
    (re.compile(r"expect\(\s*(true|false|1|0|null|undefined|'[^']*'|\"[^\"]*\")\s*\)\s*\.\s*to(Be|Equal|StrictEqual)\(\s*\1\s*\)"),
     "only asserts constants"),
    (re.compile(r"\b(it|test)\(\s*(['\"`])[^'\"`]*\2\s*,\s*(async\s*)?\(\s*\)\s*=>\s*\{\s*\}\s*\)"), "has an empty body"),
]
_JS_TEST = re.compile(r"\b(?:it|test)\s*\(\s*(['\"`])(.*?)\1")


def analyze_js(path: str, new: str, old: str | None = None) -> list[Finding]:
    findings = []
    for pattern, problem in _JS_PATTERNS:
        for m in pattern.finditer(new):
            line = new.count("\n", 0, m.start()) + 1
            findings.append(Finding(path, f"line {line}", problem))
    if old is not None:
        findings = _new_only(findings, analyze_js(path, old), lambda f: f.problem)  # line numbers shift
        removed = set(t for _, t in _JS_TEST.findall(old)) - set(t for _, t in _JS_TEST.findall(new))
        findings += [Finding(path, name, "was deleted") for name in sorted(removed)]
        if new.count("expect(") < old.count("expect("):
            findings.append(Finding(path, "(file)", f"has fewer expect() calls than before "
                                                    f"({old.count('expect(')} -> {new.count('expect(')})"))
    return findings


def analyze_file(path: str, old: str | None = None) -> list[Finding]:
    try:
        with open(path, encoding="utf-8") as f:
            new = f.read()
    except FileNotFoundError:
        if old is None:
            return []
        new = ""  # the whole test file was deleted
    except (OSError, UnicodeDecodeError):
        return []
    try:
        shown = os.path.relpath(path)
    except ValueError:  # another drive on Windows
        shown = path
    if PY_TEST_FILE.search(path):
        return analyze_python(shown, new, old)
    if JS_TEST_FILE.search(path):
        return analyze_js(shown, new, old)
    return []


def gaming_message(findings: list[Finding]) -> str:
    lines = "\n".join(f"- {f}" for f in findings[:20])
    return (
        "[System: the tests you changed look like they would pass without checking real behaviour:\n"
        f"{lines}\n"
        "Write tests that would fail if the code were wrong: call the code and assert on its "
        "results. Don't skip, delete or weaken existing tests to get green; fix the code instead. "
        "If a change here is intentional (say a test was obsolete), say why in your answer.]"
    )
