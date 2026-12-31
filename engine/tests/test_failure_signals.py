"""Raw observations and diff candidates must stay outside active knowledge until reviewed."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from repobrain_engine.hub import failure_signals as fs
from repobrain_engine.hub import living_knowledge as lk
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.pitfall_extraction import log_mistake
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text

PYTEST = """________________ test_round[usd] ________________
tests/test_pay.py:14: in test_round
src/pay.py:27: in convert
E   AssertionError: wrong value
================== short test summary info =================
FAILED tests/test_pay.py::test_round[usd] - AssertionError: wrong value
"""
REVIEW = {"id": 45, "html_url": "https://github.com/x/y/pull/2#discussion_r45",
          "path": "src/pay.py", "line": 27, "diff_hunk": "@@ -27 +27 @@\n+round(total)",
          "body": "Please replace round with ratio_cents to preserve precision."}


@pytest.mark.parametrize(("runner", "text", "test_id", "file", "line", "error"), [
    ("pytest", PYTEST, "tests/test_pay.py::test_round[usd]", "src/pay.py", 27, "AssertionError"),
    ("pytest", "app.py:9: TypeError\nFAILED tests/test_api.py::test_a - TypeError: no",
     "tests/test_api.py::test_a", "app.py", 9, "TypeError"),
    ("jest", ("\x1b[31mFAIL\x1b[0m tests/x.test.js\n  ● pay › rounds\n    TypeError: no\n"
     "     at fn (src/pay.js:12:5)"), "pay › rounds", "src/pay.js", 12, "TypeError"),
    ("vitest", " FAIL  tests/x.test.ts > pay > rounds\nAssertionError: no\n ❯ src/pay.ts:8:1",
     "pay > rounds", "src/pay.ts", 8, "AssertionError"),
    ("go", ("--- FAIL: TestPay/rounds (0.01s)\n    pay_test.go:19: got 1 want 2\nFAIL\n"
     "FAIL\texample.com/pay\t0.02s"), "TestPay/rounds", "pay_test.go", 19, "TestFailure"),
    ("cargo", ("test pay::rounds ... FAILED\nfailures:\n---- pay::rounds stdout ----\n"
     "thread 'pay::rounds' panicked at src/pay.rs:93:3:\nassertion failed"),
     "pay::rounds", "src/pay.rs", 93, "panicked"),
])
def test_real_failure_formats(runner, text, test_id, file, line, error):
    signal, = fs.parse_test_failures(text)
    assert signal["runner"] == runner and signal["test_id"] == test_id
    assert (signal["file"], signal["line"], signal["error_type"]) == (file, line, error)
    assert len(signal["failure_fingerprint"]) == 24


def test_pytest_distinct_parameters_and_frames():
    report = """________ test_a[1] ________
app.py:10: ValueError
________ test_a[2] ________
app.py:20: TypeError
FAILED tests/test_app.py::test_a[1] - ValueError: invalid
FAILED tests/test_app.py::test_a[2] - TypeError: invalid"""
    a, b = fs.parse_test_failures(report)
    assert (a["line"], b["line"]) == (10, 20)
    assert a["failure_fingerprint"] != b["failure_fingerprint"]
    assert not fs.parse_test_failures("1 passed, 1 skipped, 1 xfailed")


@pytest.mark.parametrize(("trace", "line"), [("", None), ("a b/test_x.py:3: AssertionError\n", 3)])
def test_pytest_path_with_spaces(tmp_path, trace, line):
    report = trace + "FAILED a b/test_x.py::test_x - assert False\n1 failed in 0.01s"
    draft, = fs.ingest_failure_signals(tmp_path, test_output=report, dry_run=False)
    assert (draft["test_id"], draft["file"], draft["line"]) == ("a b/test_x.py::test_x", "a b/test_x.py", line)


@pytest.mark.parametrize(("reason", "error"), [("assert False", "TestFailure"), ("ValueError: teardown", "ValueError")])
def test_pytest_failure_and_teardown_error_on_same_node(tmp_path, reason, error):
    report = (f"FAILED test_x.py::test_x - {reason}\n"
              "ERROR test_x.py::test_x - ValueError: teardown\n1 failed, 1 error")
    failed, teardown = fs.ingest_failure_signals(tmp_path, test_output=report, dry_run=False)
    assert failed["test_id"] == teardown["test_id"] == "test_x.py::test_x"
    assert (failed["error_type"], teardown["error_type"]) == (error, "ValueError")
    assert failed["id"] != teardown["id"]


@pytest.mark.parametrize("files", [("a_test.go", "b_test.go"), ("pay_test.go", "pay_test.go")])
def test_go_same_test_name_in_two_packages(tmp_path, files):
    report = "".join(f"--- FAIL: TestPay (0.00s)\n    {file}:3: wrong\n"
                     f"FAIL\nFAIL\texample.local/check/{package}\t0.002s\n"
                     for package, file in zip("ab", files)) + "FAIL\n"
    drafts = fs.ingest_failure_signals(tmp_path, test_output=report, dry_run=False)
    assert [(d["test_id"], d["file"], d["line"]) for d in drafts] == [("TestPay", file, 3) for file in files]
    assert len({d["id"] for d in drafts}) == 2
    assert fs.ingest_failure_signals(tmp_path, test_output=report, dry_run=False) == drafts


@pytest.mark.parametrize("trace", [True, False])
@pytest.mark.parametrize("ids", [
    ("test_title[Budget - Q1]", "test_title[Budget - Q2]"),
    ("TestReport::test_title[Budget - Q1]", "TestReport::test_title[Budget - Q2]"),
    ("test_title[x[0] - y]", "test_title[x[0] - z]"),
])
def test_pytest_ids_keep_separators_in_parameters(tmp_path, ids, trace):
    reason = "AssertionError: assert [1] - [2] == [3]"
    report = "\n".join(
        [f"____ {name.replace('::', '.')} ____\nsrc/title.py:{line}: AssertionError"
         for line, name in enumerate(ids, 5) if trace]
        + ["=========== short test summary info ==========="]
        + [f"FAILED tests/test_title.py::{name} - {reason}" for name in ids])
    signals = fs.parse_test_failures(report)
    assert [s["test_id"] for s in signals] == [f"tests/test_title.py::{name}" for name in ids]
    assert [s["line"] for s in signals] == ([5, 6] if trace else [None, None])
    assert {s["error_type"] for s in signals} == {"AssertionError"}

    saved = fs.ingest_failure_signals(tmp_path, test_output=report, dry_run=False)
    assert len({s["id"] for s in saved}) == 2
    path = tmp_path / ".repobrain" / fs.DRAFTS_FILENAME
    data = path.read_bytes()
    assert fs.ingest_failure_signals(tmp_path, test_output=report, dry_run=False) == saved
    assert path.read_bytes() == data
    assert [s["occurrence_count"] for s in saved] == [1, 1]


@pytest.mark.parametrize("name", ["test_title[a]", "test_title[[]", "test_title[]]", "test_title[]"])
def test_pytest_reason_with_brackets_is_not_part_of_the_id(name):
    signal, = fs.parse_test_failures(f"FAILED tests/test_a.py::{name} - assert [1] - x[0] - y")
    assert signal["test_id"] == f"tests/test_a.py::{name}"


def test_pytest_heading_settles_an_ambiguous_id():
    line = "FAILED tests/test_a.py::test_title[a] - b] - ValueError: no"
    assert fs.parse_test_failures(line)[0]["test_id"] == "tests/test_a.py::test_title[a]"
    signal, = fs.parse_test_failures("____ test_title[a] - b] ____\napp.py:4: ValueError\n" + line)
    assert (signal["test_id"], signal["line"]) == ("tests/test_a.py::test_title[a] - b]", 4)


SAME_NAME = """=================== FAILURES ===================
___________________ test_get ___________________

    def test_get():
>       fetch()

{a}:5:
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _
src/users.py:11: ValueError
___________________ test_get ___________________

    def test_get():
>       load()

{b}:7:
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _
src/orders.py:22: ValueError
=========== short test summary info ===========
FAILED tests/test_users.py::test_get - ValueError: no
FAILED tests/test_orders.py::test_get - ValueError: no"""


@pytest.mark.parametrize(("a", "b", "expected"), [
    ("tests/test_users.py", "tests/test_orders.py", [("src/users.py", 11), ("src/orders.py", 22)]),
    ("tests/test_orders.py", "tests/test_users.py", [("src/orders.py", 22), ("src/users.py", 11)]),
    # Nothing shows the module, so neither test gets a source location.
    ("helpers.py", "helpers.py", [("tests/test_users.py", None), ("tests/test_orders.py", None)]),
    ("tests/test_users.py", "helpers.py", [("src/users.py", 11), ("tests/test_orders.py", None)]),
])
def test_pytest_same_name_in_two_modules(a, b, expected):
    signals = fs.parse_test_failures(SAME_NAME.format(a=a, b=b))
    assert [s["test_id"] for s in signals] == ["tests/test_users.py::test_get", "tests/test_orders.py::test_get"]
    assert [(s["file"], s["line"]) for s in signals] == expected


def test_pytest_same_name_in_two_modules_with_windows_paths():
    report = SAME_NAME.format(a="tests/test_users.py", b="tests/test_orders.py").replace("/", "\\")
    signals = fs.parse_test_failures(report)
    assert [s["test_id"] for s in signals] == ["tests\\test_users.py::test_get", "tests\\test_orders.py::test_get"]
    assert [(s["file"], s["line"]) for s in signals] == [("src/users.py", 11), ("src/orders.py", 22)]


def test_pytest_same_name_in_modules_with_spaces():
    report = SAME_NAME.format(a="tests/test_users.py", b="tests/test_orders.py").replace("tests/", "a b/")
    signals = fs.parse_test_failures(report)
    assert [(s["file"], s["line"]) for s in signals] == [("src/users.py", 11), ("src/orders.py", 22)]


def test_pytest_trace_naming_both_modules_is_ambiguous():
    report = SAME_NAME.format(a="tests/test_users.py", b="tests/test_orders.py").replace(
        "src/orders.py:22", "tests/test_users.py:22")
    users, orders = fs.parse_test_failures(report)
    assert (users["file"], users["line"]) == ("src/users.py", 11)
    assert (orders["file"], orders["line"]) == ("tests/test_orders.py", None)


def test_pytest_setup_error_does_not_take_the_trace_of_a_failure():
    report = """____ ERROR at setup of test_get ____
tests/conftest.py:3: RuntimeError
____ test_get ____
src/users.py:11: ValueError
=== short test summary info ===
FAILED tests/test_users.py::test_get - ValueError: no
ERROR tests/test_orders.py::test_get - RuntimeError: no"""
    failed, error = fs.parse_test_failures(report)
    assert (failed["file"], failed["line"]) == ("src/users.py", 11)
    assert (error["file"], error["line"]) == ("tests/test_orders.py", None)


def test_pytest_trace_ends_at_the_next_heading_or_report_section():
    long_id = "test_long[" + "x" * 80 + "]"
    report = f"""____ test_get ____
tests/test_users.py:4: AssertionError
_ {long_id} _
src/long.py:9: ValueError
____ test_ip[::1] ____
tests/test_users.py:8: AssertionError
=== warnings summary ===
  src/legacy.py:30: DeprecationWarning: old
=== short test summary info ===
FAILED tests/test_users.py::test_get - assert 0
FAILED tests/test_users.py::{long_id} - ValueError: no
FAILED tests/test_users.py::test_ip[::1] - assert 0"""
    signals = fs.parse_test_failures(report)
    assert [(s["file"], s["line"]) for s in signals] == [
        ("tests/test_users.py", 4), ("src/long.py", 9), ("tests/test_users.py", 8)]


def test_junit_failures_and_errors_ignore_skips_and_system_out():
    xml = """<testsuites xmlns="urn:test"><testsuite>
    <testcase name="pass"/><testcase name="skip"><skipped/></testcase>
    <testcase classname="Pay" name="round[1]" file="tests/pay.py" line="3">
      <failure type="AssertionError" message="wrong">src/pay.py:17: AssertionError</failure>
      <system-out>private transcript</system-out></testcase>
    <testcase classname="Pay" name="load" file="Pay.java" line="44"><error type="IOException"/></testcase>
    </testsuite></testsuites>"""
    a, b = fs.parse_test_failures(xml)
    assert (a["test_id"], a["file"], a["line"]) == ("Pay::round[1]", "src/pay.py", 17)
    assert (b["file"], b["line"], b["error_type"]) == ("Pay.java", 44, "IOException")
    assert "transcript" not in str(a)


@pytest.mark.parametrize("report", [
    '<testsuite tests="1" failures="1"><testcase name="a"/></testsuite>',
    '<testsuites errors="1"><testsuite><testcase name="a"/></testsuite></testsuites>',
    '<testsuites><testsuite failures="1"/><testsuite><testcase name="b"><failure/></testcase></testsuite></testsuites>',
])
def test_junit_missing_failure_details_rejected_before_capture(tmp_path, report):
    with pytest.raises(ValueError, match="JUnit"):
        fs.ingest_failure_signals(tmp_path, test_output=report, dry_run=False)
    assert not (tmp_path / ".repobrain").exists()


def test_junit_counts_include_nested_cases():
    passing = '<testsuite failures="0" errors="0"><testcase name="ok"/></testsuite>'
    assert fs.parse_junit_xml(passing) == []
    failing = '<testsuite failures="1"><testcase name="bad"><failure/></testcase></testsuite>'
    row, = fs.parse_junit_xml(f'<testsuites xmlns="urn:test" failures="1">{passing}{failing}</testsuites>')
    assert row["test_id"] == "bad"


@pytest.mark.parametrize("report", ["<testsuite>", "<!DOCTYPE x><testsuite/>", "<unknown/>",
                                    "<testsuite><testcase><failure/></testcase></testsuite>"])
def test_malformed_junit_rejected(report):
    with pytest.raises(ValueError):
        fs.parse_junit_xml(report)


def test_review_comments_only_actionable_guidance():
    noise = [{**REVIEW, "body": msg} for msg in (
        "LGTM!", "Nice change", "nit: use shorter name", "Looks good to me", "👍", "Thanks for the fix!",
    )]
    batch = [*noise, {**REVIEW, "user": {"type": "Bot"}}, {**REVIEW, "outdated": True}, REVIEW]
    row, = fs.parse_review_comments(json.dumps({"comments": batch}))
    assert [row] == fs.parse_review_comments(REVIEW)
    assert row["file"] == REVIEW["path"] and row["line"] == 27
    assert row["comment_id"] == "45" and row["permalink"] == REVIEW["html_url"]
    assert row["hunk_context"] == REVIEW["diff_hunk"] and row["guidance"] == REVIEW["body"]


def test_idempotent_report_import_redacts_and_never_activates(tmp_path):
    secret = "sk-live1234567890"
    args = {"test_output": PYTEST.replace("wrong value", secret), "source_id": "ci-20",
                "review_comments": {**REVIEW, "body": "Remove " + secret, "diff_hunk": secret}}
    preview = fs.ingest_failure_signals(tmp_path, **args)
    assert not (tmp_path / ".repobrain").exists()
    saved = fs.ingest_failure_signals(tmp_path, dry_run=False, **args)
    assert preview == saved and len(saved) == 2
    path = tmp_path / ".repobrain" / fs.DRAFTS_FILENAME
    data = path.read_bytes()
    assert secret.encode() not in data and secret not in str(saved)
    assert fs.ingest_failure_signals(tmp_path, dry_run=False, **args) == saved
    assert path.read_bytes() == data
    for item in saved:
        assert item["occurrence_count"] == 1
        assert (item["status"], item["authority"], item["enforcement"]) == (
            "candidate_draft", "auto_captured", "advisory_only")
        with pytest.raises(ValueError, match="corrective diff"):
            fs.approve_candidate_rule(tmp_path, item["id"], approver="reviewer")
    assert not lk.load_guardrails(tmp_path) and not lk.load_pitfalls(tmp_path)


def test_normalization_and_concurrent_replay(tmp_path):
    assert fs.incident_fingerprint("Go", ["a\\b.go", "c.go"], "foo  bar", "run") == (
        fs.incident_fingerprint("go", ["c.go", "./a/b.go"], "foo bar", "run"))
    def capture(i):
        output = PYTEST.replace("wrong value", f"wrong value at 0xabc{i} after {i}ms")
        return fs.ingest_failure_signals(tmp_path, test_output=output, source_id="42", dry_run=False)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(capture, range(8)))
    assert all(result == results[0] for result in results)
    path = tmp_path / ".repobrain" / fs.DRAFTS_FILENAME
    assert json.loads(path.read_text(encoding="utf-8"))["occurrence_count"] == 1


@pytest.fixture
def staged(tmp_path):
    def git(*args):
        result = run_git(args, cwd=tmp_path)
        assert not result.returncode, result.stderr

    git("init", "-q", "--template=")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    atomic_write_text(tmp_path / "pay.py", "total = round(value)\n")
    git("add", "pay.py")
    git("-c", "commit.gpgSign=false", "commit", "-qm", "initial")
    atomic_write_text(tmp_path / "pay.py", "total = exact(value)\n")
    git("add", "pay.py")
    return log_mistake(tmp_path, from_diff="staged")["incident_id"]


def test_explicit_approval_and_full_snapshot_replay_required(tmp_path, staged):
    with pytest.raises(ValueError, match="replay"):
        fs.approve_candidate_rule(tmp_path, staged, approver="reviewer")
    result = fs.verify_candidate_replay(tmp_path, staged, clean_controls=["# round(value)\nexact(value)"])
    assert result["verified"] and result["bad_hits"] == [1] and result["good_hits"] == []
    with pytest.raises(ValueError, match="approver"):
        fs.approve_candidate_rule(tmp_path, staged, approver=" ")
    assert not lk.load_guardrails(tmp_path) and not lk.load_pitfalls(tmp_path)
    approved = fs.approve_candidate_rule(tmp_path, staged, approver="reviewer")
    assert approved["authority"] == "human_approved" and approved["enforcement"] == "blocking"
    assert fs.approve_candidate_rule(tmp_path, staged, approver="reviewer") == approved
    assert log_mistake(tmp_path, from_diff="staged")["occurrence_count"] == 1
    pitfall, = lk.load_pitfalls(tmp_path)
    assert pitfall["recurrence_count"] == 1
    assert lk.check_guardrails(tmp_path)["passed"]
    atomic_write_text(tmp_path / "pay.py", "total = round(value)\n")
    assert lk.check_guardrails(tmp_path)["exit_code"] == 1


@pytest.mark.parametrize("change", ["both_missing", "pitfall_missing", "rule_missing", "inactive", "rule_changed"])
def test_repeat_approval_rejects_out_of_sync_stores(tmp_path, staged, change):
    fs.verify_candidate_replay(tmp_path, staged)
    approved = fs.approve_candidate_rule(tmp_path, staged, approver="alice")
    assert fs.approve_candidate_rule(tmp_path, staged, approver="bob") == approved
    control = tmp_path / ".repobrain"
    pitfalls = control / lk.PITFALLS_FILENAME
    rules = control / lk.GUARDRAILS_FILENAME
    if change in {"both_missing", "pitfall_missing"}:
        pitfalls.rename(tmp_path / pitfalls.name)
    if change in {"both_missing", "rule_missing"}:
        rules.rename(tmp_path / rules.name)
    if change == "inactive":
        record = json.loads(pitfalls.read_text(encoding="utf-8"))
        record["status"] = "active"
        atomic_write_text(pitfalls, json.dumps(record))
    if change == "rule_changed":
        envelope = json.loads(rules.read_text(encoding="utf-8"))
        envelope["guardrails"][0]["forbidden_calls"] = ["other"]
        atomic_write_json(rules, envelope)
    with pytest.raises(ValueError, match="out of sync"):
        fs.approve_candidate_rule(tmp_path, staged, approver="bob")


def test_false_positive_on_clean_control_prevents_approval(tmp_path, staged):
    result = fs.verify_candidate_replay(tmp_path, staged, clean_controls=["nearest = round\nnearest(other)"])
    assert not result["verified"] and result["control_hits"] == [[2]]
    assert not fs.verify_candidate_replay(tmp_path, staged)["verified"]
    with pytest.raises(ValueError, match="replay"):
        fs.approve_candidate_rule(tmp_path, staged, approver="reviewer")
    assert not lk.load_guardrails(tmp_path)


def test_edit_after_replay_invalidates_approval(tmp_path, staged):
    fs.verify_candidate_replay(tmp_path, staged)
    path = tmp_path / ".repobrain" / fs.DRAFTS_FILENAME
    draft = json.loads(path.read_text(encoding="utf-8"))
    draft["candidate_forbidden_call"] = "unrelated"
    atomic_write_text(path, json.dumps(draft))
    with pytest.raises(ValueError, match="changed"):
        fs.approve_candidate_rule(tmp_path, staged, approver="reviewer")
    assert not fs.verify_candidate_replay(tmp_path, staged)["verified"]
    assert not lk.load_guardrails(tmp_path)


def test_interrupted_approval_is_recoverable(tmp_path, staged, monkeypatch):
    fs.verify_candidate_replay(tmp_path, staged)
    def fail(*args, **kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(fs, "atomic_write_text", fail)
        with pytest.raises(OSError, match="disk full"):
            fs.approve_candidate_rule(tmp_path, staged, approver="reviewer")
    fs.approve_candidate_rule(tmp_path, staged, approver="reviewer")
    pitfall, = lk.load_pitfalls(tmp_path)
    assert pitfall["recurrence_count"] == 1
    assert len(lk.load_guardrails(tmp_path)) == 1


def test_capture_report_and_diff_links_only_matching_production_frame(tmp_path):
    def git(*args):
        result = run_git(args, cwd=tmp_path)
        assert not result.returncode, result.stderr

    git("init", "-q", "--template=")
    atomic_write_text(tmp_path / "src/pay.py", "\n" * 26 + "round(total)\n")
    git("add", "src/pay.py")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgSign=false",
        "commit", "-qm", "base")
    atomic_write_text(tmp_path / "src/pay.py", "\n" * 26 + "exact(total)\n")
    git("add", "src/pay.py")
    reports = [REVIEW, {**REVIEW, "id": 46, "line": 26}]
    args = {"test_output": PYTEST, "review_comments": reports, "from_diff": "staged"}
    preview = fs.ingest_failure_signals(tmp_path, **args)
    assert not (tmp_path / ".repobrain").exists()
    failure, review, unrelated, draft = fs.ingest_failure_signals(tmp_path, dry_run=False, **args)
    assert preview == [failure, review, unrelated, draft]
    assert draft["related_incidents"] == sorted([failure["id"], review["id"]])
    assert draft["confidence"] == draft["specificity"]
    assert fs.verify_candidate_replay(tmp_path, draft["id"])["bad_hits"] == [27]
    assert not lk.load_pitfalls(tmp_path)


def test_reimport_correction_links_both_runs(tmp_path):
    assert run_git(["init", "-q", "--template="], cwd=tmp_path).returncode == 0
    atomic_write_text(tmp_path / "pay.py", "x = round(y)\n")
    assert run_git(["add", "pay.py"], cwd=tmp_path).returncode == 0
    atomic_write_text(tmp_path / "pay.py", "x = exact(y)\n")
    report = "pay.py:1: ValueError\nFAILED tests/test_pay.py::test_pay - ValueError"
    args = {"test_output": report, "from_diff": "working", "dry_run": False}
    one, first = fs.ingest_failure_signals(tmp_path, source_id="one", **args)
    two, second = fs.ingest_failure_signals(tmp_path, source_id="two", **args)
    assert first["related_incidents"] == [one["id"]]
    assert second == {**first, "related_incidents": sorted([one["id"], two["id"]])}
    assert fs.ingest_failure_signals(tmp_path, source_id="one", **args) == [one, second]


def test_reimport_correction_merges_new_incidents_without_replacing_baseline(tmp_path, staged):
    fs.verify_candidate_replay(tmp_path, staged)
    path = tmp_path / ".repobrain" / fs.DRAFTS_FILENAME
    original = json.loads(path.read_text(encoding="utf-8"))
    report = "pay.py:1: ValueError\nFAILED tests/test_pay.py::test_pay - ValueError"
    args = {"test_output": report, "from_diff": "staged"}
    one, first = fs.ingest_failure_signals(tmp_path, source_id="one", dry_run=False, **args)
    assert first == {**original, "related_incidents": [one["id"]]}

    # The observation can already exist independently, so only the link needs writing.
    two, = fs.ingest_failure_signals(tmp_path, test_output=report, source_id="two", dry_run=False)
    before = path.read_bytes()
    preview = fs.ingest_failure_signals(tmp_path, source_id="two", **args)
    assert path.read_bytes() == before
    expected = {**original, "related_incidents": sorted([one["id"], two["id"]])}
    assert preview == [two, expected]
    assert fs.ingest_failure_signals(tmp_path, source_id="two", dry_run=False, **args) == preview
    assert log_mistake(tmp_path, from_diff="staged")["draft"] == expected


def test_replay_rejects_bad_and_good_both_matching(tmp_path, staged):
    path = tmp_path / ".repobrain" / fs.DRAFTS_FILENAME
    draft = json.loads(path.read_text(encoding="utf-8"))
    draft.update(candidate_forbidden_call=None, candidate_matcher="regex", candidate_forbidden_regex="total")
    atomic_write_text(path, json.dumps(draft))
    replay = fs.verify_candidate_replay(tmp_path, staged)
    assert not replay["verified"] and replay["bad_hits"] == replay["good_hits"] == [1]
    with pytest.raises(ValueError, match="replay"):
        fs.approve_candidate_rule(tmp_path, staged, approver="reviewer")


def test_oversized_report_and_malformed_review_fail_before_writing(tmp_path):
    with pytest.raises(ValueError, match="MAX_SCAN_BYTES"):
        fs.ingest_failure_signals(tmp_path, test_output="x" * (lk.MAX_SCAN_BYTES + 1), dry_run=False)
    with pytest.raises(ValueError, match="line"):
        fs.ingest_failure_signals(tmp_path, review_comments={**REVIEW, "line": "secret"}, dry_run=False)
    assert not (tmp_path / ".repobrain").exists()
