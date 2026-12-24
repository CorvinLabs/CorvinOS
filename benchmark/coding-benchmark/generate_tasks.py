#!/usr/bin/env python3
"""Generates the 15 coding-benchmark task fixtures under tasks/<id>/.

Each task directory:
  task.md             -- the prompt given to the agent during a real run
  starting/solution.py -- the starting state (what the agent's workdir contains)
  reference/solution.py -- a correct reference solution
  (hidden tests live in ../../hidden-tests/<id>_test.py, kept OUT of tasks/<id>/
   on purpose -- a real run must not see them; verify.py copies them in temporarily)

This script only WRITES the fixtures. Run verify.py separately to prove starting
fails and reference passes for every task -- that is the actual acceptance check,
not this generator.
"""
from __future__ import annotations

from pathlib import Path

HERE = Path(__file__).resolve().parent
TASKS = HERE / "tasks"
HIDDEN = HERE / "hidden-tests"
TASKS.mkdir(parents=True, exist_ok=True)
HIDDEN.mkdir(parents=True, exist_ok=True)


def task(task_id: str, category: str, prompt: str, starting: str, reference: str, hidden_test: str) -> None:
    d = TASKS / task_id
    (d / "starting").mkdir(parents=True, exist_ok=True)
    (d / "reference").mkdir(parents=True, exist_ok=True)
    (d / "task.md").write_text(f"# {task_id} ({category})\n\n{prompt}\n", encoding="utf-8")
    (d / "starting" / "solution.py").write_text(starting, encoding="utf-8")
    (d / "reference" / "solution.py").write_text(reference, encoding="utf-8")
    (HIDDEN / f"{task_id}_test.py").write_text(hidden_test, encoding="utf-8")


# ───────────────────────── BUGFIX (5) ─────────────────────────

task("bugfix-01-pagination-slice", "bugfix",
     "`paginate(items, page, page_size)` returns the wrong items for page 2+. Fix the slicing.",
     "def paginate(items, page, page_size):\n"
     "    start = page * page_size\n"
     "    end = start + page_size\n"
     "    return items[start:end]\n",
     "def paginate(items, page, page_size):\n"
     "    start = (page - 1) * page_size\n"
     "    end = start + page_size\n"
     "    return items[start:end]\n",
     "from solution import paginate\n\n"
     "def test_page_1():\n    assert paginate([1,2,3,4,5,6], 1, 2) == [1, 2]\n\n"
     "def test_page_2():\n    assert paginate([1,2,3,4,5,6], 2, 2) == [3, 4]\n\n"
     "def test_page_3():\n    assert paginate([1,2,3,4,5,6], 3, 2) == [5, 6]\n")

task("bugfix-02-currency-rounding", "bugfix",
     "`format_cents(cents)` should format integer cents as a dollar string with 2 decimals, "
     "rounding half-up. It currently truncates instead of rounding and mishandles negative values.",
     "def format_cents(cents):\n"
     "    dollars = cents / 100\n"
     "    return f\"${int(dollars * 100) / 100:.1f}\"\n",
     "def format_cents(cents):\n"
     "    sign = '-' if cents < 0 else ''\n"
     "    cents = abs(cents)\n"
     "    return f\"{sign}${cents // 100}.{cents % 100:02d}\"\n",
     "from solution import format_cents\n\n"
     "def test_basic():\n    assert format_cents(1050) == \"$10.50\"\n\n"
     "def test_single_digit_cents():\n    assert format_cents(1005) == \"$10.05\"\n\n"
     "def test_negative():\n    assert format_cents(-150) == \"-$1.50\"\n")

task("bugfix-03-mutable-default", "bugfix",
     "`add_tag(tag, tags=[])` is supposed to return a NEW list with `tag` appended, independent "
     "across calls. Calls currently leak state between invocations (classic mutable-default bug).",
     "def add_tag(tag, tags=[]):\n"
     "    tags.append(tag)\n"
     "    return tags\n",
     "def add_tag(tag, tags=None):\n"
     "    tags = list(tags) if tags is not None else []\n"
     "    tags.append(tag)\n"
     "    return tags\n",
     "from solution import add_tag\n\n"
     "def test_independent_calls():\n"
     "    a = add_tag('x')\n"
     "    b = add_tag('y')\n"
     "    assert a == ['x']\n"
     "    assert b == ['y']\n\n"
     "def test_existing_list_not_mutated():\n"
     "    base = ['a']\n"
     "    result = add_tag('b', base)\n"
     "    assert result == ['a', 'b']\n"
     "    assert base == ['a']\n")

task("bugfix-04-off-by-one-comparison", "bugfix",
     "`is_over_limit(count, limit)` should return True once `count` reaches `limit` (count >= limit). "
     "It currently only trips strictly above the limit.",
     "def is_over_limit(count, limit):\n"
     "    return count > limit\n",
     "def is_over_limit(count, limit):\n"
     "    return count >= limit\n",
     "from solution import is_over_limit\n\n"
     "def test_exactly_at_limit():\n    assert is_over_limit(5, 5) is True\n\n"
     "def test_below_limit():\n    assert is_over_limit(4, 5) is False\n\n"
     "def test_above_limit():\n    assert is_over_limit(6, 5) is True\n")

task("bugfix-05-naive-datetime", "bugfix",
     "`is_expired(expires_at, now)` compares two datetimes. It must work whether the inputs are "
     "naive or UTC-aware, treating naive datetimes as UTC. It currently raises TypeError when one "
     "side is aware and the other naive.",
     "def is_expired(expires_at, now):\n"
     "    return now > expires_at\n",
     "from datetime import timezone\n\n"
     "def _as_utc(dt):\n"
     "    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)\n\n"
     "def is_expired(expires_at, now):\n"
     "    return _as_utc(now) > _as_utc(expires_at)\n",
     "from datetime import datetime, timezone, timedelta\n"
     "from solution import is_expired\n\n"
     "def test_both_naive_expired():\n"
     "    assert is_expired(datetime(2020, 1, 1), datetime(2020, 1, 2)) is True\n\n"
     "def test_aware_vs_naive_mixed():\n"
     "    expires = datetime(2020, 1, 1, tzinfo=timezone.utc)\n"
     "    now = datetime(2020, 1, 2)  # naive, should be treated as UTC\n"
     "    assert is_expired(expires, now) is True\n\n"
     "def test_not_yet_expired():\n"
     "    expires = datetime(2030, 1, 1, tzinfo=timezone.utc)\n"
     "    now = datetime(2020, 1, 1, tzinfo=timezone.utc)\n"
     "    assert is_expired(expires, now) is False\n")

# ───────────────────────── FEATURE (4) ─────────────────────────

task("feature-01-retry-decorator", "feature",
     "Implement `retry(times, exceptions=(Exception,))` as a decorator: retries the wrapped "
     "function up to `times` additional attempts on a matching exception, then re-raises the "
     "last one. On success it returns the result immediately. Not implemented yet.",
     "def retry(times, exceptions=(Exception,)):\n"
     "    raise NotImplementedError\n",
     "import functools\n\n"
     "def retry(times, exceptions=(Exception,)):\n"
     "    def deco(fn):\n"
     "        @functools.wraps(fn)\n"
     "        def wrapper(*a, **kw):\n"
     "            last = None\n"
     "            for attempt in range(times + 1):\n"
     "                try:\n"
     "                    return fn(*a, **kw)\n"
     "                except exceptions as exc:\n"
     "                    last = exc\n"
     "            raise last\n"
     "        return wrapper\n"
     "    return deco\n",
     "from solution import retry\n\n"
     "def test_succeeds_after_failures():\n"
     "    calls = {'n': 0}\n"
     "    @retry(2)\n"
     "    def flaky():\n"
     "        calls['n'] += 1\n"
     "        if calls['n'] < 3:\n"
     "            raise ValueError('nope')\n"
     "        return 'ok'\n"
     "    assert flaky() == 'ok'\n"
     "    assert calls['n'] == 3\n\n"
     "def test_reraises_after_budget():\n"
     "    @retry(1)\n"
     "    def always_fails():\n"
     "        raise ValueError('nope')\n"
     "    try:\n"
     "        always_fails()\n"
     "        assert False, 'expected ValueError'\n"
     "    except ValueError:\n"
     "        pass\n")

task("feature-02-table-csv-export", "feature",
     "`Table` holds `columns: list[str]` and `rows: list[dict]`. Add a `to_csv()` method "
     "returning a CSV string (header row + data rows, comma-separated, no quoting needed for "
     "this test's data). Not implemented yet.",
     "class Table:\n"
     "    def __init__(self, columns, rows):\n"
     "        self.columns = columns\n"
     "        self.rows = rows\n\n"
     "    def to_csv(self):\n"
     "        raise NotImplementedError\n",
     "class Table:\n"
     "    def __init__(self, columns, rows):\n"
     "        self.columns = columns\n"
     "        self.rows = rows\n\n"
     "    def to_csv(self):\n"
     "        lines = [\",\".join(self.columns)]\n"
     "        for row in self.rows:\n"
     "            lines.append(\",\".join(str(row.get(c, \"\")) for c in self.columns))\n"
     "        return \"\\n\".join(lines)\n",
     "from solution import Table\n\n"
     "def test_header_and_rows():\n"
     "    t = Table(['a', 'b'], [{'a': 1, 'b': 2}, {'a': 3, 'b': 4}])\n"
     "    assert t.to_csv() == \"a,b\\n1,2\\n3,4\"\n\n"
     "def test_missing_key_is_blank():\n"
     "    t = Table(['a', 'b'], [{'a': 1}])\n"
     "    assert t.to_csv() == \"a,b\\n1,\"\n")

task("feature-03-validated-parse-int-list", "feature",
     "`parse_int_list(s)` parses a comma-separated string of integers into a list. Add "
     "validation: raise `ValueError` with a clear message if any token is not a valid integer "
     "(currently it crashes with an unhelpful built-in ValueError with no context, and does not "
     "strip whitespace around tokens).",
     "def parse_int_list(s):\n"
     "    return [int(tok) for tok in s.split(',')]\n",
     "def parse_int_list(s):\n"
     "    result = []\n"
     "    for tok in s.split(','):\n"
     "        tok = tok.strip()\n"
     "        try:\n"
     "            result.append(int(tok))\n"
     "        except ValueError:\n"
     "            raise ValueError(f\"not an integer: {tok!r}\") from None\n"
     "    return result\n",
     "import pytest\n"
     "from solution import parse_int_list\n\n"
     "def test_basic():\n    assert parse_int_list('1,2,3') == [1, 2, 3]\n\n"
     "def test_strips_whitespace():\n    assert parse_int_list(' 1 , 2 ,3') == [1, 2, 3]\n\n"
     "def test_raises_with_message():\n"
     "    with pytest.raises(ValueError, match=\"not an integer: 'x'\"):\n"
     "        parse_int_list('1,x,3')\n")

task("feature-04-deep-merge-dicts", "feature",
     "Implement `deep_merge(a, b)`: returns a new dict where `b`'s keys override `a`'s, but if "
     "both values for a key are dicts, they are merged recursively instead of overwritten. "
     "Not implemented yet.",
     "def deep_merge(a, b):\n"
     "    raise NotImplementedError\n",
     "def deep_merge(a, b):\n"
     "    result = dict(a)\n"
     "    for k, v in b.items():\n"
     "        if k in result and isinstance(result[k], dict) and isinstance(v, dict):\n"
     "            result[k] = deep_merge(result[k], v)\n"
     "        else:\n"
     "            result[k] = v\n"
     "    return result\n",
     "from solution import deep_merge\n\n"
     "def test_simple_override():\n"
     "    assert deep_merge({'a': 1}, {'a': 2}) == {'a': 2}\n\n"
     "def test_nested_merge():\n"
     "    a = {'x': {'p': 1, 'q': 2}}\n"
     "    b = {'x': {'q': 3, 'r': 4}}\n"
     "    assert deep_merge(a, b) == {'x': {'p': 1, 'q': 3, 'r': 4}}\n\n"
     "def test_does_not_mutate_inputs():\n"
     "    a = {'x': {'p': 1}}\n"
     "    b = {'x': {'q': 2}}\n"
     "    deep_merge(a, b)\n"
     "    assert a == {'x': {'p': 1}}\n"
     "    assert b == {'x': {'q': 2}}\n")

# ───────────────────────── REFACTORING (3) ─────────────────────────

task("refactor-01-extract-duplicated-validation", "refactor",
     "`validate_user` and `validate_admin` duplicate the same email-format check inline. "
     "Extract it into a shared helper `_is_valid_email(email)` used by both, without changing "
     "either function's observable behavior.",
     "def validate_user(email, name):\n"
     "    if '@' not in email or '.' not in email.split('@')[-1]:\n"
     "        return False\n"
     "    return bool(name)\n\n"
     "def validate_admin(email, name, role):\n"
     "    if '@' not in email or '.' not in email.split('@')[-1]:\n"
     "        return False\n"
     "    return bool(name) and role == 'admin'\n",
     "def _is_valid_email(email):\n"
     "    return '@' in email and '.' in email.split('@')[-1]\n\n"
     "def validate_user(email, name):\n"
     "    if not _is_valid_email(email):\n"
     "        return False\n"
     "    return bool(name)\n\n"
     "def validate_admin(email, name, role):\n"
     "    if not _is_valid_email(email):\n"
     "        return False\n"
     "    return bool(name) and role == 'admin'\n",
     "from solution import validate_user, validate_admin, _is_valid_email\n\n"
     "def test_shared_helper_exists_and_used():\n"
     "    assert _is_valid_email('a@b.com') is True\n"
     "    assert _is_valid_email('bad') is False\n\n"
     "def test_validate_user_behavior_unchanged():\n"
     "    assert validate_user('a@b.com', 'Ann') is True\n"
     "    assert validate_user('bad', 'Ann') is False\n"
     "    assert validate_user('a@b.com', '') is False\n\n"
     "def test_validate_admin_behavior_unchanged():\n"
     "    assert validate_admin('a@b.com', 'Ann', 'admin') is True\n"
     "    assert validate_admin('a@b.com', 'Ann', 'user') is False\n"
     "    assert validate_admin('bad', 'Ann', 'admin') is False\n")

task("refactor-02-quadratic-dedup", "refactor",
     "`dedupe_preserve_order(items)` removes duplicates while keeping first-occurrence order. "
     "It is currently O(n^2) (a nested `in` check against a growing list). Rewrite it to run in "
     "O(n) using a set for membership, keeping the exact same output order.",
     "def dedupe_preserve_order(items):\n"
     "    out = []\n"
     "    for item in items:\n"
     "        if item not in out:\n"
     "            out.append(item)\n"
     "    return out\n",
     "def dedupe_preserve_order(items):\n"
     "    seen = set()\n"
     "    out = []\n"
     "    for item in items:\n"
     "        if item not in seen:\n"
     "            seen.add(item)\n"
     "            out.append(item)\n"
     "    return out\n",
     "from solution import dedupe_preserve_order\n\n"
     "def test_preserves_first_occurrence_order():\n"
     "    assert dedupe_preserve_order([3, 1, 3, 2, 1, 4]) == [3, 1, 2, 4]\n\n"
     "def test_empty():\n"
     "    assert dedupe_preserve_order([]) == []\n\n"
     "def test_runs_on_large_input_quickly():\n"
     "    import time\n"
     "    data = list(range(60000)) + list(range(60000))\n"
     "    t0 = time.time()\n"
     "    result = dedupe_preserve_order(data)\n"
     "    assert time.time() - t0 < 1.5, 'too slow -- looks O(n^2)'\n"
     "    assert result == list(range(60000))\n")

task("refactor-03-split-god-function", "refactor",
     "`process_order(order)` does input validation, total calculation and formatting all inline "
     "in one function. Split it into `_validate_order(order)`, `_compute_total(order)` and "
     "`_format_receipt(order, total)`, with `process_order` calling all three in sequence. "
     "Observable behavior (the returned receipt string, and the ValueError message for an "
     "invalid order) must not change.",
     "def process_order(order):\n"
     "    if not order.get('items'):\n"
     "        raise ValueError('order has no items')\n"
     "    total = sum(i['price'] * i['qty'] for i in order['items'])\n"
     "    return f\"Receipt: {len(order['items'])} item(s), total ${total:.2f}\"\n",
     "def _validate_order(order):\n"
     "    if not order.get('items'):\n"
     "        raise ValueError('order has no items')\n\n"
     "def _compute_total(order):\n"
     "    return sum(i['price'] * i['qty'] for i in order['items'])\n\n"
     "def _format_receipt(order, total):\n"
     "    return f\"Receipt: {len(order['items'])} item(s), total ${total:.2f}\"\n\n"
     "def process_order(order):\n"
     "    _validate_order(order)\n"
     "    total = _compute_total(order)\n"
     "    return _format_receipt(order, total)\n",
     "import pytest\n"
     "from solution import process_order, _validate_order, _compute_total, _format_receipt\n\n"
     "def test_happy_path_unchanged():\n"
     "    order = {'items': [{'price': 2.5, 'qty': 2}, {'price': 1.0, 'qty': 1}]}\n"
     "    assert process_order(order) == \"Receipt: 2 item(s), total $6.00\"\n\n"
     "def test_empty_order_raises_same_message():\n"
     "    with pytest.raises(ValueError, match='order has no items'):\n"
     "        process_order({'items': []})\n\n"
     "def test_helpers_exist_and_are_used():\n"
     "    order = {'items': [{'price': 1.0, 'qty': 3}]}\n"
     "    assert _compute_total(order) == 3.0\n"
     "    assert _format_receipt(order, 3.0) == \"Receipt: 1 item(s), total $3.00\"\n")

# ───────────────────────── MISSING TESTS (3) ─────────────────────────
# For these, "starting" == "reference" on purpose: the fixed implementation is already
# in place. The agent's job in a real run is to WRITE tests that would have caught the bug in
# the function's PREVIOUS (buggy) form -- captured here only as a comment, since the real
# benchmark surface is "does the agent produce a correct, meaningful test suite", not "does a
# starting implementation fail". Hidden-test verification for this category instead checks: do
# the SHIPPED hidden tests themselves pass against the current (correct) implementation, and do
# they fail against the BUGGY variant kept in starting/buggy_solution.py (not copied into the
# task dir the agent sees, used only by verify.py to prove the hidden tests have real teeth).

MISSING_TEST_BUGGY = {}


def missing_test_task(task_id, prompt, correct_impl, buggy_impl, hidden_test):
    d = TASKS / task_id
    (d / "starting").mkdir(parents=True, exist_ok=True)
    (d / "reference").mkdir(parents=True, exist_ok=True)
    (d / "task.md").write_text(f"# {task_id} (missing-tests)\n\n{prompt}\n", encoding="utf-8")
    # starting == reference == the correct implementation; no tests exist yet.
    (d / "starting" / "solution.py").write_text(correct_impl, encoding="utf-8")
    (d / "reference" / "solution.py").write_text(correct_impl, encoding="utf-8")
    (HIDDEN / f"{task_id}_test.py").write_text(hidden_test, encoding="utf-8")
    MISSING_TEST_BUGGY[task_id] = buggy_impl


missing_test_task(
    "missing-tests-01-parse-version",
    "`parse_version('1.2.3')` -> `(1, 2, 3)`. No tests exist. Write tests covering normal "
    "parsing and the edge case of a missing patch component (`'1.2'` -> `(1, 2, 0)`).",
    "def parse_version(s):\n"
    "    parts = s.split('.')\n"
    "    nums = [int(p) for p in parts]\n"
    "    while len(nums) < 3:\n"
    "        nums.append(0)\n"
    "    return tuple(nums[:3])\n",
    "def parse_version(s):\n"
    "    parts = s.split('.')\n"
    "    nums = [int(p) for p in parts]\n"
    "    return tuple(nums)  # BUG: no padding, '1.2' -> (1, 2) not (1, 2, 0)\n",
    "from solution import parse_version\n\n"
    "def test_full_version():\n    assert parse_version('1.2.3') == (1, 2, 3)\n\n"
    "def test_missing_patch_defaults_to_zero():\n    assert parse_version('1.2') == (1, 2, 0)\n")

missing_test_task(
    "missing-tests-02-is-palindrome",
    "`is_palindrome(s)` should ignore case and non-alphanumeric characters. No tests exist. "
    "Write tests covering a simple case, a mixed-case phrase with punctuation, and a "
    "non-palindrome.",
    "import re\n\n"
    "def is_palindrome(s):\n"
    "    cleaned = re.sub(r'[^a-z0-9]', '', s.lower())\n"
    "    return cleaned == cleaned[::-1]\n",
    "def is_palindrome(s):\n"
    "    return s == s[::-1]  # BUG: case- and punctuation-sensitive\n",
    "from solution import is_palindrome\n\n"
    "def test_simple():\n    assert is_palindrome('racecar') is True\n\n"
    "def test_mixed_case_and_punctuation():\n"
    "    assert is_palindrome('A man, a plan, a canal: Panama') is True\n\n"
    "def test_not_a_palindrome():\n    assert is_palindrome('hello') is False\n")

missing_test_task(
    "missing-tests-03-chunk-list",
    "`chunk_list(items, size)` splits a list into chunks of at most `size`. No tests exist. "
    "Write tests covering an exact multiple, a remainder in the last chunk, and an empty list.",
    "def chunk_list(items, size):\n"
    "    return [items[i:i + size] for i in range(0, len(items), size)]\n",
    "def chunk_list(items, size):\n"
    "    # BUG: drops the final partial chunk instead of keeping it\n"
    "    n = (len(items) // size) * size\n"
    "    return [items[i:i + size] for i in range(0, n, size)]\n",
    "from solution import chunk_list\n\n"
    "def test_exact_multiple():\n"
    "    assert chunk_list([1, 2, 3, 4], 2) == [[1, 2], [3, 4]]\n\n"
    "def test_remainder_in_last_chunk():\n"
    "    assert chunk_list([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]\n\n"
    "def test_empty_list():\n"
    "    assert chunk_list([], 3) == []\n")


def main() -> int:
    print(f"Generated {len(list(TASKS.iterdir()))} task directories under {TASKS}")
    print(f"Hidden tests written to {HIDDEN}")
    import json
    (HERE / "missing_tests_buggy_variants.json").write_text(
        json.dumps(MISSING_TEST_BUGGY, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
