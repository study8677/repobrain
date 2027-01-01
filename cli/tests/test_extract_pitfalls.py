"""Exercise advisory Git extraction, review-only writes and error reporting."""

import json

import pytest
from rb_cli.cli import app
from repobrain_engine.hub import living_knowledge as lk
from repobrain_engine.hub._utils import run_git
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
    result = CliRunner().invoke(app, ["pitfall", "extract", "-w", str(root), "--json", *options])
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
        assert draft["enforcement"] == "advisory_only"
        assert not any(key.startswith("candidate_") for key in draft)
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
    lk.record_pitfall(tmp_path, title="Bug", symptom="Oops", prevention_rule="Check")
    root = tmp_path / ".repobrain"
    active = (root / "pitfalls.jsonl").read_bytes()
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
    assert (root / "pitfalls.jsonl").read_bytes() == active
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


def test_paired_regression_without_fix_subject_and_revert_trailer(tmp_path, repo):
    repo("baseline", {"a.py": "round(x)", "b.py": "yaml.load(data)"})
    paired = repo("Preserve half-cent ties", {
        "a.py": "ratio_cents(x)", "tests/a.py": "assert credit(101) == 51",
    })
    revert = repo("Restore safe parsing\n\nThis reverts commit " + paired + ".",
                  {"b.py": "yaml.safe_load(data)"})
    first, second = invoke(tmp_path)["drafts"]
    assert first["commit"] == revert and first["signals"] == ["revert"]
    assert first["symptom"] == "Used `yaml.load(...)` instead of `yaml.safe_load(data)`."
    assert second["commit"] == paired and second["signals"] == ["paired_test"]
    assert second["symptom"] == "Used `round(...)` instead of `ratio_cents(x)`."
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
    assert not (tmp_path / ".repobrain").exists()


def test_real_git_revert_uses_reverse_patch(tmp_path, repo):
    repo("initial", {"app.py": "return yaml.safe_load(data)"})
    repo("feat: enable object construction", {"app.py": "return yaml.load(data)"})
    git(tmp_path, "-c", "commit.gpgSign=false", "revert", "--no-edit", "HEAD")
    draft, = invoke(tmp_path)["drafts"]
    assert draft["signals"] == ["revert"]
    assert draft["kind"] == "call" and "`yaml.load(...)`" in draft["symptom"]
    assert draft["enforcement"] == "advisory_only"
    assert draft["commit"] == git(tmp_path, "rev-parse", "HEAD")
    assert "use `yaml.safe_load(data)` instead" in draft["prevention_rule"]


def test_secret_in_production_change_does_not_enter_draft(tmp_path, repo):
    repo("initial", {"app.py": 'return yaml.load("sk-live1234567890")'})
    repo("hotfix: parse", {"app.py": "return yaml.safe_load(data)"})
    assert not invoke(tmp_path, "--write-drafts")["drafts"]
    assert not (tmp_path / ".repobrain").exists()


def test_alias_remaining_in_fix_disqualifies_file_wide_advice(tmp_path, repo):
    repo("init", {"billing.py": "nearest = round\nnearest(y)\nround(x)\n"})
    repo("fix: only one call", {"billing.py": "nearest = round\nnearest(y)\nratio_cents(x)\n"})
    assert not invoke(tmp_path)["drafts"]
    # A later cleanup cannot retroactively make the first fix safe.
    atomic_write_text(tmp_path / "billing.py", "ratio_cents(x)\n")
    assert not invoke(tmp_path)["drafts"]


@pytest.mark.parametrize("json_output", [True, False])
def test_incomplete_duplicate_draft_is_reported_without_overwriting(tmp_path, repo, json_output):
    repo("initial", {"pay.py": "round(x)"})
    repo("fix: preserve precision", {"pay.py": "ratio_cents(x)"})
    result = invoke(tmp_path, "--write-drafts")
    path = tmp_path / result["draft_file"]
    atomic_write_text(path, json.dumps({"id": result["drafts"][0]["id"]}))
    before = path.read_bytes()
    args = ["pitfall", "extract", "-w", str(tmp_path), "--write-drafts"]
    if json_output:
        args.append("--json")
    response = CliRunner().invoke(app, args)
    assert response.exit_code == 1
    message = json.loads(response.output)["error"] if json_output else response.output
    assert "pitfall_drafts.jsonl:1" in message and "source_kind" in message
    assert path.read_bytes() == before
