"""Extract a mistake only when the removed expression differs from its correction."""
import re

import pytest
from repobrain_engine.hub._mistake_patterns import analyze_replacement


@pytest.mark.parametrize(("before", "after", "kind"), [
    ("return round(total / days)", "return ratio_cents(total, days)", "call"),
    ("doc = yaml.load(body)", "doc = yaml.safe_load(body)", "call"),
    ("doc = yaml.load(", "doc = yaml.safe_load(", "call"),
    ("now = datetime.now()", "now = datetime.now(timezone.utc)", "timezone"),
    ("if path.startswith(base_dir):", "if within_boundary(path, base_dir):", "call"),
    ("if path.startswith(base_dir):", 'if path == base_dir or path.startswith(base_dir + "/"):', "boundary"),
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


def test_boundary_examples_are_skipped_when_identifier_matches_a_secret(monkeypatch):
    # GitHub's Windows image sets this machine-wide PostgreSQL default.
    monkeypatch.setenv("PGPASSWORD", "root")
    before = "if path.startswith(root):"
    assert analyze_replacement(before, "if within_boundary(path, root):") is None
    assert analyze_replacement(before, 'if path == root or path.startswith(root + "/"):') is None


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


@pytest.mark.parametrize(("before", "after", "kind"), [
    ("const n: number = parseInt(raw);", "const n: number = Number(raw);", "call"),
    ("await db?.query(sql);", "await db?.querySafe(sql);", "call"),
    ("buf, err := ioutil.ReadAll(r)", "buf, err := io.ReadAll(r)", "call"),
    ("let v = unsafe_read!(bytes)?;", "let v = checked_read!(bytes)?;", "call"),
    ("let data = fs::read(path)?;", "let data = fs::read_to_string(path)?;", "call"),
    ("String body = req.getBody();", "String body = req.safeBody();", "call"),
    ("auto n = ptr->count(x);", "auto n = ptr->safeCount(x);", "call"),
    ("SELECT AVG(price) FROM items", "SELECT SUM(price) FROM items", "call"),
    ("SELECT * FROM a WHERE id <> 0;", "SELECT * FROM a WHERE id > 0;", "operator"),
    ('if [ "$n" -gt 5 ]; then', 'if [ "$n" -ge 5 ]; then', "operator"),
    ("if (i < n) return a[i];", "if (i <= n) return a[i];", "operator"),
    ("const cfg = {strict: false};", "const cfg = {strict: true};", "flag"),
    ('curl --insecure "$url"', 'curl --fail "$url"', "flag"),
    ('curl -k "$url"', 'curl "$url"', "flag"),
    ("const x = parse(\n   raw,\n   opts\n);", "const x = parseSafe(raw, opts);", "call"),
    ("value = fetch(" + "x" * 350 + ")", "value = fetch_safe(" + "x" * 350 + ")", "call"),
])
def test_generic_replacements(before, after, kind):
    candidate = analyze_replacement(before, after)
    assert candidate and candidate.kind == kind
    assert re.search(candidate.regex, before)
    assert not re.search(candidate.regex, after)


@pytest.mark.parametrize(("before", "after"), [
    ("// x = unsafe(x);", "// x = safe(x);"),
    ("-- SELECT AVG(x)", "-- SELECT SUM(x)"),
    ('const label = "a == b";', 'const label = "a === b";'),
    ("let x = read(a)?;", "let x = write(b)?;"),
    ("run(\n  token='sk-live1234567890'\n)", "safe_run(x)"),
    ("foo(\n\tdata\n)", "foo(data)"),
])
def test_generic_abstentions(before, after):
    assert analyze_replacement(before, after) is None
