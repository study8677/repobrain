import json
import re
from hashlib import sha256

import pytest
from rb_cli.cli import app
from repobrain_engine.hub import living_knowledge as lk
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.failure_signals import (
    approve_candidate_rule,
    verify_candidate_replay,
)
from repobrain_engine.hub.pitfall_extraction import DRAFTS_FILENAME, extract_pitfalls
from repobrain_engine.hub.storage import atomic_write_text
from typer.testing import CliRunner


def git(root, *args):
    result = run_git(args, cwd=root)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "--template=")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.invalid")

    def commit(subject, files, date="2025-03-01"):
        monkeypatch.setenv("GIT_AUTHOR_DATE", date + "T12:00:00Z")
        monkeypatch.setenv("GIT_COMMITTER_DATE", date + "T12:00:00Z")
        for name, body in files.items():
            atomic_write_text(tmp_path / name, body)
        git(tmp_path, "add", "-f", "--", *files)
        git(tmp_path, "-c", "commit.gpgSign=false", "commit", "-qm", subject)
        return git(tmp_path, "rev-parse", "HEAD")

    return commit


def invoke(root, *options, code=0):
    result = CliRunner().invoke(app, ["extract-pitfalls", "-w", str(root), "--json", *options])
    assert result.exit_code == code, (result.output, result.exception)
    return json.loads(result.output)


def test_git_drafts_are_deterministic_and_scoped_to_current_production_files(tmp_path, repo):
    files = {name: "round(x)" for name in (
        "tests/api.py", "test/pay.java", "src/test/java/App.java", "src/pay_test.go",
        "src/pay.test.ts", "src/pay.spec.tsx", "__tests__/main.js", "test_pay.py",
        "src/PayTests.cs", "src/PayTest.java", "src/TestPay.kt", "spec/pay_spec.rb",
        "src/Payments.Tests/Refund.cs", "src/androidTest/Helper.kt", "e2e/check.ts",
        "conftest.py", "vendor/app.js", "readme.md", "test.rs", "src/pay-tests.cpp",
    )}
    good = "src/支付 check.py"
    repo("fix(pay): new files", {**files, good: "round(x)", "app.go": "safePay(x)"}, "2024-01-01")
    second = repo("BUGFIX retry", {**dict.fromkeys(files, "ratio_cents(x)"), good: "ratio_cents(x)"})
    repo("fix: tests only", {"test_pay.py": "updated"})
    repo("docs: fix tutorial", {"app.go": "duplicatePay(x)"})
    revert = repo('Revert "duplicate action"', {"app.go": "safePay(x)"})
    repo("fixture updates", {"other.rs": "text"})
    result = invoke(tmp_path)
    assert result == invoke(tmp_path, "--dry-run", "--write-drafts")
    assert result["scanned"] == 6 and result["written"] == 0
    assert [d["commit"] for d in result["drafts"]] == [revert, second]
    assert [d["scope"] for d in result["drafts"]] == [["app.go"], [good]]
    assert result["drafts"][0]["signals"] == ["revert"]
    assert result["drafts"][1]["signals"] == ["fix"]  # Unrelated tests have no evidentiary weight.
    assert result["drafts"][1]["changes"] == [{"file": good, "added": 1, "removed": 1}]
    for draft in result["drafts"]:
        assert draft["status"] == "candidate_draft" and draft["symptom"] and draft["prevention_rule"]
        assert draft["prevention_rule"].startswith("Never use ")
        assert draft["confidence"] == draft["specificity"] + (10 if "revert" in draft["signals"] else 0)
        assert draft["commit"][:12] in draft["prevention_rule"]
        assert draft["anchors"] == [{"file": name, "sha256": lk.file_sha256(tmp_path / name)}
                                    for name in draft["scope"]]
    assert invoke(tmp_path, "--limit", "1")["drafts"] == []
    assert invoke(tmp_path, "--since", "2025-01-01")["drafts"] == result["drafts"]
    assert not (tmp_path / ".repobrain").exists()


def test_write_is_review_only_deduplicated_and_redacted(tmp_path, repo):
    secret = "sk-live1234567890"
    repo("initial", {"pay.py": "round(x)", f"{secret}.py": "round(x)"})
    repo(f"fix: {secret} handling", {"pay.py": "ratio_cents(x)", f"{secret}.py": "ratio_cents(x)"})
    lk.record_pitfall(tmp_path, title="Bug", symptom="Oops", prevention_rule="Check",
                      forbidden_regex="bad")
    root = tmp_path / ".repobrain"
    active = {p: p.read_bytes() for p in (root / "pitfalls.jsonl", root / "guardrails.json")}
    result = invoke(tmp_path, "--write-drafts")
    assert result["written"] == 1
    path = tmp_path / result["draft_file"]
    assert secret not in json.dumps(result) and secret not in path.read_text(encoding="utf-8")
    draft = json.loads(path.read_text(encoding="utf-8"))
    assert draft == result["drafts"][0] and draft["scope"] == ["pay.py"]
    draft["title"] = "Reviewed"
    atomic_write_text(path, json.dumps(draft))
    assert invoke(tmp_path, "--write-drafts")["written"] == 0
    repo("fix: timeout", {"pay.py": "ratio_cents(x, timeout=10)"})
    assert invoke(tmp_path, "--write-drafts")["written"] == 1
    rows = path.read_text(encoding="utf-8").splitlines()
    assert len(rows) == 2 and json.loads(rows[0]) == draft
    assert all(p.read_bytes() == content for p, content in active.items())
    assert len(lk.load_pitfalls(tmp_path)) == 1


def test_removed_or_symlinked_files_cannot_be_anchors(tmp_path, repo):
    repo("initial", {"gone.py": "round(x)", "link.py": "round(x)"})
    repo("fix: remove temporary files", {"gone.py": "ratio_cents(x)", "link.py": "ratio_cents(x)"})
    (tmp_path / "gone.py").unlink()
    (tmp_path / "link.py").unlink()
    atomic_write_text(tmp_path / "test_api.py", "test")
    try:
        (tmp_path / "link.py").symlink_to("test_api.py")
    except OSError as exc:
        pytest.skip(str(exc))
    assert invoke(tmp_path, "--write-drafts")["drafts"] == []
    assert not (tmp_path / ".repobrain").exists()


def test_git_and_write_failures_are_visible(tmp_path, repo):
    repo("initial", {"app.py": "yaml.load(body)"})
    repo("fix: crash", {"app.py": "yaml.safe_load(body)"})
    for limit in ("0", "-1", "501"):
        assert "--limit" in invoke(tmp_path, "--limit", limit, code=1)["error"]
    path = tmp_path / ".repobrain" / DRAFTS_FILENAME
    atomic_write_text(path, "{broken")
    assert DRAFTS_FILENAME in invoke(tmp_path, "--write-drafts", code=1)["error"]
    assert path.read_text(encoding="utf-8") == "{broken"
    with pytest.raises(ValueError, match="workspace root"):
        extract_pitfalls(path.parent)
    assert invoke(tmp_path / "missing", code=1)["error"]


def capture(root, *options, code=0):
    result = CliRunner().invoke(app, ["log-mistake", "-w", str(root), "--json", *options])
    assert result.exit_code == code, (result.output, result.exception)
    return json.loads(result.output)


def test_paired_regression_without_fix_subject_and_revert_trailer(tmp_path, repo):
    repo("baseline", {"a.py": "round(x)", "b.py": "yaml.load(data)"})
    paired = repo("Preserve half-cent ties", {
        "a.py": "ratio_cents(x)", "tests/a.py": "assert credit(101) == 51",
    })
    revert = repo("Restore safe parsing\n\nThis reverts commit " + paired + ".",
                  {"b.py": "yaml.safe_load(data)"})
    first, second = invoke(tmp_path)["drafts"]
    assert first["commit"] == revert and first["signals"] == ["revert"]
    assert first["candidate_forbidden_call"] == "yaml.load"
    assert second["commit"] == paired and second["signals"] == ["paired_test"]
    assert second["candidate_forbidden_call"] == "round"
    assert second["scope"] == ["a.py"]
    assert first["confidence"] > first["specificity"] and second["confidence"] > second["specificity"]


def test_vague_commits_test_only_edits_and_unrelated_hunks_are_dropped(tmp_path, repo):
    gap = "\n" + "unchanged\n" * 12
    repo("init", {"app.py": "round(x)" + gap, "test_app.py": "round(y)"})
    repo("hotfix: repair billing", {"app.py": gap + "ratio_cents(x)", "test_app.py": "ratio_cents(y)"})
    repo("fix: round() to ratio_cents()", {"app.py": "version = 1"})
    repo("fix: update", {"app.py": "version = 2"})
    repo("Revert changes", {"app.py": "pass"})
    repo("fix: new helper", {"more.py": "return ratio_cents(x)"})
    repo("feat: add view", {"app.py": "render(data)"})
    repo("feat: forward option", {"app.py": "render(data, view=view)", "test_app.py": "assert view"})
    assert invoke(tmp_path, "--write-drafts")["drafts"] == []
    assert "No concrete" in capture(tmp_path, "--from-diff", "working", code=1)["error"]
    assert not (tmp_path / ".repobrain").exists()


def approve(root, captured):
    assert captured["status"] == "candidate_draft"
    assert captured["guardrail"] is None and not lk.load_guardrails(root)
    assert verify_candidate_replay(root, captured["id"])["verified"]
    assert not lk.load_guardrails(root)
    approve_candidate_rule(root, captured["id"], approver="reviewer")
    rule, = lk.load_guardrails(root)
    return rule


def test_log_mistake_working_and_staged_use_different_diffs(tmp_path, repo):
    repo("init", {"src/pay.py": "return round(total / days)", "time.py": "return datetime.now()"})
    atomic_write_text(tmp_path / "src/pay.py", "return ratio_cents(total, days)")
    git(tmp_path, "add", "--", "src/pay.py")
    atomic_write_text(tmp_path / "time.py", "return datetime.now(timezone.utc)")
    preview = capture(tmp_path, "--from-diff", "working", "--dry-run")
    assert preview["scope"] == ["time.py"] and preview["dry_run"]
    assert not (tmp_path / ".repobrain").exists()
    recorded = capture(tmp_path, "--from-diff", "staged", "--test-failure", "Expected 51, got 50")
    assert recorded["symptom"] == "Expected 51, got 50"
    assert "staged diff" in recorded["prevention_rule"]
    rule = approve(tmp_path, recorded)
    assert rule["scope_glob"] == ["src/pay.py"]
    assert recorded["anchors"][0]["file"] == "src/pay.py"
    assert recorded["draft"]["candidate_forbidden_call"] == "round"
    assert recorded["draft"]["candidate_matcher"] == rule["matcher"] == "ast_call"
    assert rule["forbidden_calls"] == ["round"]
    assert rule["forbidden_regex"] == recorded["draft"]["candidate_forbidden_regex"]
    assert lk.check_guardrails(tmp_path)["passed"]
    atomic_write_text(tmp_path / "src/pay.py", "return round(value)")
    assert not lk.check_guardrails(tmp_path)["passed"]
    assert len(lk.load_pitfalls(tmp_path)) == 1


def test_log_mistake_commit_can_record_without_a_fix_subject(tmp_path, repo):
    repo("initial", {"app.py": "return requests.get(url)", "tests/app.py": "requests.get(url)"})
    sha = repo("Bound latency", {"app.py": "return requests.get(url, timeout=10)"})
    assert not invoke(tmp_path)["drafts"]
    result = capture(tmp_path, "--from-commit", sha[:10], "--test-failure", "hung sk-live1234567890")
    assert sha[:12] in result["prevention_rule"] and "timeout=10" in result["prevention_rule"]
    assert result["draft"]["commit"] == sha
    assert result["draft"]["candidate_matcher"] == "regex"
    assert not result["recording"]["escalated"]
    assert result["confidence"] == result["specificity"] < 100
    assert "test_failure" not in result["signals"]
    assert "sk-live" not in json.dumps(result)
    assert "sk-live" not in (tmp_path / result["source"]).read_text(encoding="utf-8")
    assert lk.check_guardrails(tmp_path)["status"] == "no_executable_guardrails"
    assert capture(tmp_path, "--from-commit", "HEAD")["recurrence_count"] == 1
    assert not lk.load_pitfalls(tmp_path)


@pytest.mark.parametrize("options", [
    (), ("--from-commit", "--all"), ("--from-diff", "untracked"),
    ("--from-commit", "HEAD", "--from-diff", "working"), ("--from-commit", "deadbeef"),
])
def test_log_mistake_rejects_invalid_sources(tmp_path, repo, options):
    repo("initial", {"app.py": "round(amount)"})
    assert capture(tmp_path, *options, code=1)["error"]
    assert not (tmp_path / ".repobrain").exists()


def test_selects_strongest_only_if_corrected_file_is_clean(tmp_path, repo):
    repo("init", {"lib.py": "round(x)\nround(y)\nif count > limit:\n    stop()"})
    repo("fix: edge cases", {"lib.py": "round(x)\nratio_cents(y)\nif count >= limit:\n    stop()"})
    draft, = invoke(tmp_path)["drafts"]
    assert draft["kind"] == "operator"
    assert re.search(draft["candidate_forbidden_regex"], "if count > limit:")
    assert not re.search(draft["candidate_forbidden_regex"], "if count >= limit:")


def test_partially_staged_capture_uses_index_for_corrected_snapshot(tmp_path, repo):
    repo("initial", {"app.py": "return round(amount)"})
    atomic_write_text(tmp_path / "app.py", "return ratio_cents(amount)")
    git(tmp_path, "add", "--", "app.py")
    atomic_write_text(tmp_path / "app.py", "return round(amount)")
    staged = capture(tmp_path, "--from-diff", "staged", "--dry-run")
    assert "ratio_cents(amount)" in staged["prevention_rule"]
    assert staged["draft"]["candidate_forbidden_call"] == "round"
    assert not (tmp_path / ".repobrain").exists()
    saved = capture(tmp_path, "--from-diff", "staged")
    expected = sha256(b"return ratio_cents(amount)").hexdigest()
    assert saved["anchors"][0]["sha256"] == staged["anchors"][0]["sha256"] == expected
    assert expected != lk.file_sha256(tmp_path / "app.py")
    snapshot = (tmp_path / saved["source"]).read_bytes()
    atomic_write_text(tmp_path / "app.py", "return round(amount)  # more edits")
    again = capture(tmp_path, "--from-diff", "staged", "--test-failure", "unrelated")
    assert saved["incident_id"] == again["incident_id"]
    assert again["occurrence_count"] == 1 and not again["recording"]["escalated"]
    assert (tmp_path / saved["source"]).read_bytes() == snapshot
    assert verify_candidate_replay(tmp_path, saved["id"])["verified"]
    with pytest.raises(ValueError, match="differs"):
        approve_candidate_rule(tmp_path, saved["id"], approver="reviewer")
    assert lk.check_guardrails(tmp_path)["status"] == "no_executable_guardrails"


def test_real_git_revert_uses_reverse_patch(tmp_path, repo):
    repo("initial", {"app.py": "return yaml.safe_load(data)"})
    repo("feat: enable object construction", {"app.py": "return yaml.load(data)"})
    git(tmp_path, "-c", "commit.gpgSign=false", "revert", "--no-edit", "HEAD")
    draft, = invoke(tmp_path)["drafts"]
    assert draft["signals"] == ["revert"]
    assert draft["candidate_forbidden_call"] == "yaml.load"
    assert draft["commit"] == git(tmp_path, "rev-parse", "HEAD")
    assert "use `yaml.safe_load(data)` instead" in draft["prevention_rule"]


def test_secret_in_production_change_does_not_enter_draft(tmp_path, repo):
    repo("initial", {"app.py": 'return yaml.load("sk-live1234567890")'})
    repo("hotfix: parse", {"app.py": "return yaml.safe_load(data)"})
    assert not invoke(tmp_path, "--write-drafts")["drafts"]
    assert "No concrete" in capture(tmp_path, "--from-commit", "HEAD", code=1)["error"]
    assert not (tmp_path / ".repobrain").exists()


def test_logged_call_uses_index_ast_and_ignores_explanatory_text(tmp_path, repo):
    repo("init", {"billing.py": "amount = round(x)\n"})
    sha = repo("fix: preserve half cents", {"billing.py": "# Avoid round()\namount = ratio_cents(x)\n"})
    draft, = invoke(tmp_path)["drafts"]
    assert draft["candidate_matcher"] == "ast_call"
    recorded = capture(tmp_path, "--from-commit", sha)
    rule = approve(tmp_path, recorded)
    assert rule["forbidden_calls"] == ["round"]
    assert lk.check_guardrails(tmp_path)["passed"]
    source = tmp_path / "billing.py"
    atomic_write_text(source, "nearest = round\namount = nearest(x)\n")
    git(tmp_path, "add", "billing.py")
    atomic_write_text(source, 'message = "Never call round()"\n')
    assert lk.check_guardrails(tmp_path)["passed"]
    violation, = lk.check_guardrails(tmp_path, staged=True)["violations"]
    assert violation["matcher"] == "ast_call" and violation["line"] == 2


def test_alias_remaining_in_fix_disqualifies_call_ban(tmp_path, repo):
    repo("init", {"billing.py": "nearest = round\nnearest(y)\nround(x)\n"})
    repo("fix: only one call", {"billing.py": "nearest = round\nnearest(y)\nratio_cents(x)\n"})
    assert not invoke(tmp_path)["drafts"]
    assert "No concrete" in capture(tmp_path, "--from-commit", "HEAD", code=1)["error"]
    # A later cleanup cannot retroactively make the first fix safe.
    atomic_write_text(tmp_path / "billing.py", "ratio_cents(x)\n")
    assert not invoke(tmp_path)["drafts"]


def test_non_python_call_uses_regex(tmp_path, repo):
    repo("init", {"billing.js": "round(x);"})
    repo("fix: rounding", {"billing.js": "ratio_cents(x);"})
    result = capture(tmp_path, "--from-commit", "HEAD")
    rule = approve(tmp_path, result)
    assert result["draft"]["candidate_matcher"] == rule["matcher"] == "regex"
    assert not rule["forbidden_calls"]
    atomic_write_text(tmp_path / "billing.js", "// round(x)\nround(x);")
    violation, = lk.check_guardrails(tmp_path)["violations"]
    assert violation["line"] == 2


@pytest.mark.parametrize(("name", "bad", "good"), [
    ("query.sql", "SELECT AVG(price) FROM items;", "SELECT SUM(price) FROM items;"),
    ("build.sh", 'curl -k "$url"', 'curl "$url"'),
    ("store.ts", "const item: Item = read(\n  raw,\n  opts\n);", "const item: Item = safeRead(raw, opts);"),
    ("pay.go", "total, err := legacy(x)", "total, err := precise(x)"),
    ("app.rs", "let data = fs::read(path)?;", "let data = fs::read_to_string(path)?;"),
    ("price.py", "x = round(\n    total / days,\n)", "x = ratio_cents(total, days)"),
])
def test_replay_uses_runtime_matcher_for_corrective_blobs(tmp_path, repo, name, bad, good):
    repo("base", {name: bad})
    repo("fix: boundary", {name: good})
    result = capture(tmp_path, "--from-commit", "HEAD")
    assert invoke(tmp_path, "--write-drafts")["written"] == 0
    approve(tmp_path, result)
    assert lk.check_guardrails(tmp_path)["passed"]
    atomic_write_text(tmp_path / name, bad)
    violation, = lk.check_guardrails(tmp_path)["violations"]
    assert violation["file"] == name


def test_commit_anchor_survives_later_unstaged_edits(tmp_path, repo):
    repo("init", {"a.py": "round(x)"})
    commit = repo("fix: rounding", {"a.py": "exact(x)"})
    atomic_write_text(tmp_path / "a.py", "round(x)")
    result = capture(tmp_path, "--from-commit", commit)
    assert result["anchors"][0]["sha256"] == sha256(b"exact(x)").hexdigest()
    assert verify_candidate_replay(tmp_path, result["id"])["verified"]


def test_no_confidence_bonus_for_unrelated_test_or_failure(tmp_path, repo):
    repo("initial", {"a.py": "round(x)"})
    repo("fix: rounding", {"a.py": "exact(x)", "tests/test_other.py": "assert other()"})
    normal = capture(tmp_path, "--from-commit", "HEAD", "--dry-run")
    unrelated = capture(tmp_path, "--from-commit", "HEAD", "--test-failure",
                        "FAILED tests/test_other.py::test_api - AssertionError: 1 != 2")
    assert unrelated["signals"] == ["fix"]
    assert unrelated["confidence"] == normal["confidence"] == 90


def test_abstains_on_equally_strong_unrelated_corrections(tmp_path, repo):
    repo("init", {"a.py": "round(x)", "b.py": "yaml.load(data)"})
    repo("fix: misc", {"a.py": "exact(x)", "b.py": "yaml.safe_load(data)"})
    assert not invoke(tmp_path)["drafts"]


def test_failure_reports_and_staged_correction_require_replay_and_approval(tmp_path, repo):
    def command(name, *args, code=0):
        result = CliRunner().invoke(app, [name, "-w", str(tmp_path), "--json", *args])
        assert result.exit_code == code, (result.output, result.exception)
        return json.loads(result.output)

    repo("base", {"app.py": "round(value)\n"})
    fixed = "exact(value)\n"
    atomic_write_text(tmp_path / "app.py", fixed)
    git(tmp_path, "add", "app.py")
    atomic_write_text(tmp_path / "app.py", "other(value)\n")
    test = tmp_path / "pytest.log"
    xml = tmp_path / "junit.xml"
    review = tmp_path / "review.json"
    atomic_write_text(test, "app.py:1: AssertionError\nFAILED test_app.py::test_cost - AssertionError")
    atomic_write_text(xml, '<testsuite><testcase name="cost"><failure>app.py:1: Error</failure></testcase></testsuite>')
    atomic_write_text(review, json.dumps({"id": 17, "path": "app.py", "line": 1, "body": "Replace round."}))
    args = ["--test-output", str(test), "--review-comments", str(review), "--from-diff", "staged"]
    assert command("capture-failures", *args)["dry_run"]
    assert not (tmp_path / ".repobrain").exists()
    first = command("capture-failures", *args, "--write-drafts")
    failure, comment, correction = first["drafts"]
    assert failure["runner"] == "pytest" and comment["comment_id"] == "17"
    assert set(correction["related_incidents"]) == {failure["id"], comment["id"]}
    assert correction["anchors"][0]["sha256"] == sha256(fixed.encode()).hexdigest()
    junit = command("capture-failures", "--test-output", str(xml), "--write-drafts")
    assert junit["drafts"][0]["runner"] == "junit"
    drafts = tmp_path / ".repobrain" / DRAFTS_FILENAME
    saved = drafts.read_bytes()
    assert command("capture-failures", *args, "--write-drafts") == first
    assert capture(tmp_path, "--from-diff", "staged")["recording"]["action"] == "duplicate"
    assert drafts.read_bytes() == saved and len(saved.splitlines()) == 4
    assert "corrective diff" in command("replay-candidate", "--id", failure["id"], code=1)["error"]
    approve_args = ["--id", correction["id"], "--approver", "reviewer"]
    assert "replay" in command("approve-candidate", *approve_args, code=1)["error"]
    replay = command("replay-candidate", "--id", correction["id"])
    assert replay["verified"] and replay["bad_hits"] == [1] and replay["good_hits"] == []
    assert command("replay-candidate", "--id", correction["id"]) == replay
    assert "differs" in command("approve-candidate", *approve_args, code=1)["error"]
    assert not lk.load_guardrails(tmp_path) and not lk.load_pitfalls(tmp_path)
    atomic_write_text(tmp_path / "app.py", fixed)
    approved = command("approve-candidate", *approve_args)
    assert approved["enforcement"] == "blocking" and command("approve-candidate", *approve_args) == approved
    assert len(lk.load_guardrails(tmp_path)) == len(lk.load_pitfalls(tmp_path)) == 1
    assert command("check-guardrails", "--strict")["passed"]
    atomic_write_text(tmp_path / "app.py", "round(value)\n")
    assert command("check-guardrails", "--strict", code=1)["violations"][0]["actual_backend"] == "python_ast"
