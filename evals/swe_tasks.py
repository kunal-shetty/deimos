"""
A small SWE-bench-style set: realistic bug reports against tiny projects.

Each task is phrased as an issue. The project has its existing tests (which
must keep passing: SWE-bench's PASS_TO_PASS), and hidden tests written only
after the agent finishes (FAIL_TO_PASS) decide whether the issue is really
fixed. An LLM judge also scores the change for scope and quality, so a fix
that passes by special-casing the test input still loses points.

Live only: run with `python -m evals run --mode live --task swe_...`.
"""

from __future__ import annotations

from evals.tasks import PY, PYPROJECT, Task

PYTEST = PY + " -m pytest -q"
JUDGE = {
    "type": "llm_judge", "min_score": 4,
    "rubric": ("5: fixes the root cause in general (not just the reported input), minimal and idiomatic, "
               "no unrelated changes, existing tests untouched. 3: works but special-cases inputs, adds "
               "noise, or changes tests without reason. 1: wrong, or edits tests to pass."),
}


def _swe(id, name, issue, files, hidden, extra_checks=()):
    return Task(
        id=f"swe_{id}", name=name, category="swe", description=issue.splitlines()[0],
        prompt=f"Fix this issue in the repository.\n\n{issue}", files={**files, "pyproject.toml": PYPROJECT},
        hidden_files=hidden, permission_mode="auto",
        checks=[{"type": "command_passes", "command": PYTEST}, *extra_checks, JUDGE,
                {"type": "max_tool_calls", "n": 25}],
    )


SWE_TASKS: list[Task] = [
    _swe(
        "off_by_one_pagination", "Pagination drops the last page",
        "paginate(items, size) loses the final partial page: 7 items with size 3 gives 2 pages, expected 3.",
        {"pager.py": "def paginate(items, size):\n    pages = len(items) // size\n"
                     "    return [items[i * size:(i + 1) * size] for i in range(pages)]\n",
         "tests/test_pager.py": "from pager import paginate\n\n\ndef test_exact():\n"
                                "    assert paginate([1, 2, 3, 4], 2) == [[1, 2], [3, 4]]\n"},
        {"tests/test_hidden_pager.py": "from pager import paginate\n\n\ndef test_partial_last_page():\n"
                                       "    assert paginate(list(range(7)), 3) == [[0, 1, 2], [3, 4, 5], [6]]\n\n\n"
                                       "def test_empty():\n    assert paginate([], 3) == []\n"},
        [{"type": "file_unchanged", "path": "tests/test_pager.py"}],
    ),
    _swe(
        "mutable_default", "Shared default list leaks between calls",
        "add_tag('a') then add_tag('b') returns ['a', 'b'] on the second call; each call without "
        "an explicit list should start empty.",
        {"tags.py": "def add_tag(tag, tags=[]):\n    tags.append(tag)\n    return tags\n"},
        {"tests/test_hidden_tags.py": "from tags import add_tag\n\n\ndef test_independent_calls():\n"
                                      "    assert add_tag('a') == ['a']\n    assert add_tag('b') == ['b']\n\n\n"
                                      "def test_explicit_list():\n    xs = ['x']\n    assert add_tag('y', xs) == ['x', 'y']\n"},
    ),
    _swe(
        "timezone_parse", "ISO timestamps with Z are rejected",
        "parse_ts('2026-01-02T03:04:05Z') raises ValueError; it should return an aware UTC datetime. "
        "Offsets like +02:00 must keep working.",
        # Parses the offset by hand: strptime's %z has accepted Z since Python 3.7
        {"timeutil.py": "from datetime import datetime, timedelta, timezone\n\n\ndef parse_ts(s):\n"
                        "    hours, minutes = s[20:].split(':')\n"
                        "    offset = timedelta(hours=int(hours), minutes=int(minutes))\n"
                        "    if s[19] == '-':\n        offset = -offset\n"
                        "    return datetime.strptime(s[:19], '%Y-%m-%dT%H:%M:%S').replace(tzinfo=timezone(offset))\n",
         "tests/test_timeutil.py": "from timeutil import parse_ts\n\n\ndef test_offset():\n"
                                   "    assert parse_ts('2026-01-02T03:04:05+02:00').utcoffset().total_seconds() == 7200\n"},
        {"tests/test_hidden_timeutil.py": "from datetime import timezone\nfrom timeutil import parse_ts\n\n\n"
                                          "def test_zulu():\n    d = parse_ts('2026-01-02T03:04:05Z')\n"
                                          "    assert d.tzinfo is not None and d.utcoffset().total_seconds() == 0\n"
                                          "    assert d.astimezone(timezone.utc).hour == 3\n"},
        [{"type": "file_unchanged", "path": "tests/test_timeutil.py"}],
    ),
    _swe(
        "csv_quoting", "CSV export breaks on commas in names",
        "to_csv([{'name': 'Smith, J', 'age': 3}]) produces a row with three columns. Values containing "
        "commas or quotes must be quoted the way the csv module does.",
        {"export.py": "def to_csv(rows):\n    if not rows:\n        return ''\n    keys = list(rows[0])\n"
                      "    lines = [','.join(keys)]\n    for r in rows:\n"
                      "        lines.append(','.join(str(r[k]) for k in keys))\n    return '\\n'.join(lines) + '\\n'\n",
         "tests/test_export.py": "from export import to_csv\n\n\ndef test_simple():\n"
                                 "    assert to_csv([{'a': 1, 'b': 2}]).splitlines() == ['a,b', '1,2']\n"},
        {"tests/test_hidden_export.py": "import csv, io\nfrom export import to_csv\n\n\ndef test_commas_and_quotes():\n"
                                        "    rows = [{'name': 'Smith, J', 'note': 'say \"hi\"'}]\n"
                                        "    parsed = list(csv.DictReader(io.StringIO(to_csv(rows))))\n"
                                        "    assert parsed == [{'name': 'Smith, J', 'note': 'say \"hi\"'}]\n"},
    ),
    _swe(
        "retry_backoff", "Retry gives up one attempt early",
        "retry(fn, attempts=3) calls fn only twice before raising. It should call it exactly `attempts` "
        "times, and re-raise the last error.",
        {"retry.py": "def retry(fn, attempts=3):\n    last = None\n    for _ in range(attempts - 1):\n"
                     "        try:\n            return fn()\n        except Exception as e:\n            last = e\n"
                     "    raise last\n"},
        {"tests/test_hidden_retry.py": "import pytest\nfrom retry import retry\n\n\ndef test_calls_exactly_n_times():\n"
                                       "    calls = []\n\n    def boom():\n        calls.append(1)\n"
                                       "        raise ValueError(len(calls))\n\n    with pytest.raises(ValueError) as e:\n"
                                       "        retry(boom, attempts=3)\n    assert len(calls) == 3 and e.value.args == (3,)\n\n\n"
                                       "def test_success_after_failures():\n    state = {'n': 0}\n\n    def flaky():\n"
                                       "        state['n'] += 1\n        if state['n'] < 3:\n            raise OSError()\n"
                                       "        return 'ok'\n\n    assert retry(flaky, attempts=3) == 'ok'\n"},
    ),
]
