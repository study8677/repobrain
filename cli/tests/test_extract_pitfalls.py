import json

import pytest
from typer.testing import CliRunner

from rb_cli.cli import app
from repobrain_engine.hub import living_knowledge as lk
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.pitfall_extraction import DRAFTS_FILENAME, extract_pitfalls
from repobrain_engine.hub.storage import atomic_write_text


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
    files = {name: "pass" for name in (
        "tests/api.py", "test/pay.java", "src/test/java/App.java", "src/pay_test.go",
        "src/pay.test.ts", "src/pay.spec.tsx", "__tests__/main.js", "test_pay.py",
        "src/PayTests.cs", "src/PayTest.java", "src/TestPay.kt", "spec/pay_spec.rb",
        "src/Payments.Tests/Refund.cs", "src/androidTest/Helper.kt", "e2e/check.ts",
        "conftest.py", "vendor/app.js", "readme.md", "test.rs", "src/pay-tests.cpp",
    )}
    good = "src/支付 check.py"
    first = repo("fix(pay): avoid double charge", {**files, good: "old", "app.go": "v1"}, "2024-01-01")
    second = repo("BUGFIX retry", {good: "new", "src/pay_test.go": "updated"})
    repo("fix: tests only", {"test_pay.py": "updated"})
    repo("docs: fix tutorial", {"app.go": "v2"})
    revert = repo('Revert "duplicate action"', {"app.go": "v1"})
    repo("fixture updates", {"other.rs": "text"})
    result = invoke(tmp_path)
    assert result == invoke(tmp_path, "--dry-run", "--write-drafts")
    assert result["scanned"] == 6 and result["written"] == 0
    assert [d["commit"] for d in result["drafts"]] == [revert, second, first]
    assert [d["scope"] for d in result["drafts"]] == [["app.go"], [good], ["app.go", good]]
    assert result["drafts"][1]["changes"] == [{"file": good, "added": 1, "removed": 1}]
    for draft in result["drafts"]:
        assert draft["status"] == "draft" and draft["symptom"] and draft["prevention_rule"]
        assert draft["anchors"] == [{"file": name, "sha256": lk.file_sha256(tmp_path / name)}
                                    for name in draft["scope"]]
    assert invoke(tmp_path, "--limit", "1")["drafts"] == []
    assert invoke(tmp_path, "--since", "2025-01-01")["drafts"] == result["drafts"][:2]
    assert not (tmp_path / ".repobrain").exists()


def test_write_is_review_only_deduplicated_and_redacted(tmp_path, repo):
    secret = "sk-live1234567890"
    repo(f"fix: {secret} handling", {"pay.py": "pass", f"{secret}.py": "skip"})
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
    repo("fix: timeout", {"pay.py": "retry"})
    assert invoke(tmp_path, "--write-drafts")["written"] == 1
    rows = path.read_text(encoding="utf-8").splitlines()
    assert len(rows) == 2 and json.loads(rows[0]) == draft
    assert all(p.read_bytes() == content for p, content in active.items())
    assert len(lk.load_pitfalls(tmp_path)) == 1


def test_removed_or_symlinked_files_cannot_be_anchors(tmp_path, repo):
    repo("fix: remove temporary files", {"gone.py": "gone", "link.py": "link"})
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
    repo("fix: crash", {"app.py": "pass"})
    for limit in ("0", "-1", "501"):
        assert "--limit" in invoke(tmp_path, "--limit", limit, code=1)["error"]
    path = tmp_path / ".repobrain" / DRAFTS_FILENAME
    atomic_write_text(path, "{broken")
    assert DRAFTS_FILENAME in invoke(tmp_path, "--write-drafts", code=1)["error"]
    assert path.read_text(encoding="utf-8") == "{broken"
    with pytest.raises(ValueError, match="workspace root"):
        extract_pitfalls(path.parent)
    assert invoke(tmp_path / "missing", code=1)["error"]
