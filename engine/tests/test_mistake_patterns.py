"""Each executable proposal must distinguish a real removal from its correction."""
import re

import pytest
from repobrain_engine.hub._mistake_patterns import analyze_replacement


@pytest.mark.parametrize(("before", "after", "kind"), [
    ("return round(total / days)", "return ratio_cents(total, days)", "call"),
    ("doc = yaml.load(body)", "doc = yaml.safe_load(body)", "call"),
    ("doc = yaml.load(", "doc = yaml.safe_load(", "call"),
    ("now = datetime.now()", "now = datetime.now(timezone.utc)", "timezone"),
    ("if path.startswith(root):", "if within_boundary(path, root):", "call"),
    ("if path.startswith(root):", 'if path == root or path.startswith(root + "/"):', "boundary"),
    ("if key in task:", "if matches_token(key, task):", "membership"),
    ('if "test" in path.lower():', "if is_test_path(path):", "membership"),
    ("score = max(len(k) for k in keys if k in task)",
     "score = max(len(k) for k in keys if matches_token(k, task))", "membership"),
    ("items = [build(x) for x in values]", "items = build_all(values)", "comprehension"),
    ("return load(data)", "return load(data, strict=True)", "keyword"),
    ("requests.get(url, verify=False)", "requests.get(url, verify=True)", "keyword"),
    ("run(cmd, shell=True)", "run(cmd)", "keyword"),
    ("shell=True,", "shell=False,", "flag"),
    ("if size > limit:", "if size >= limit:", "operator"),
    ("return count / block", "return count // block", "operator"),
    ("if (value == null) {", "if (value === null) {", "operator"),
    ("const amount = Math.round(n);", "const amount = ratioCents(n);", "call"),
    ("tree = ast.parse(source)", 'tree = ast.parse(source.removeprefix("BOM"))', "argument"),
])
def test_patterns_discriminate_removed_expression(before, after, kind):
    match = analyze_replacement(before, after)
    assert match and match.kind == kind
    assert re.search(match.regex, before)
    assert not re.search(match.regex, after)
    assert match.bad != match.good and match.specificity >= 80


@pytest.mark.parametrize(("before", "after"), [
    ("pass", "ok"), ("# round(x)", "# ratio_cents(x)"),
    ('msg = "yaml.load()"', 'msg = "yaml.safe_load()"'),
    ("return foo(a)", "return bar(b)"),
    ("return round(total)", "return save(user)"),
    ("return cls(value)", "return cls(value, new_feature=True)"),
    ("logger.info(x)", "logger.debug(x)"),
    ("price = round(value)", "audit = record(value)"),
    ("def old(x):", "def new(x):"),
    ("v = round(x)", "v = round( x )"),
    ("v = round(x)", "v = clamp(round(x))"),
    ("return round(x)", "return ratio_cents(x)  # sk-live1234567890"),
    ('yaml.load("sk-live1234567890")', 'yaml.safe_load("ok")'),
    ("requests.get(url, timeout=2)", "requests.get(url, timeout=10)"),
])
def test_no_concrete_replacement(before, after):
    assert analyze_replacement(before, after) is None
