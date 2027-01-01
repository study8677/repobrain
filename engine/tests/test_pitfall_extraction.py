"""Check how local Git corrections become deduplicated advisory drafts."""

import json
from hashlib import sha256

import pytest
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.living_knowledge import LivingKnowledgeError, load_pitfalls
from repobrain_engine.hub.pitfall_extraction import (
    DRAFTS_FILENAME,
    extract_pitfalls,
    log_mistake,
)
from repobrain_engine.hub.storage import atomic_write_text


@pytest.fixture
def correction(tmp_path, commit_workspace):
    paths = ["pay.py", "tests/test_pay.py"]
    for path in paths:
        atomic_write_text(tmp_path / path, "total = round(value)\n")
    commit_workspace(tmp_path)
    for path in paths:
        atomic_write_text(tmp_path / path, "total = exact(value)\n")
    staged = run_git(["add", "--", *paths], cwd=tmp_path)
    assert staged.returncode == 0, staged.stderr
    return tmp_path


def test_history_is_previewed_then_saved_once_without_promoting_drafts(correction):
    secret = "sk-live1234567890"
    commit = run_git(["commit", "-qm", f"fix: precision for {secret}"], cwd=correction)
    assert commit.returncode == 0, commit.stderr
    preview = extract_pitfalls(correction)
    assert preview["scanned"] == 2 and preview["written"] == 0
    assert not (correction / ".repobrain").exists()
    (draft,) = preview["drafts"]
    assert draft["scope"] == ["pay.py"]
    assert draft["signals"] == ["fix", "paired_test"]
    assert draft["status"] == "candidate_draft" and draft["enforcement"] == "advisory_only"
    assert not any(k.startswith("candidate_") for k in draft)
    assert secret not in json.dumps(draft)
    saved = extract_pitfalls(correction, write_drafts=True)
    assert saved["written"] == 1
    assert json.loads((correction / saved["draft_file"]).read_text(encoding="utf-8")) == draft
    assert extract_pitfalls(correction, write_drafts=True)["written"] == 0
    assert log_mistake(correction, from_commit="HEAD")["recording"]["action"] == "duplicate"
    assert load_pitfalls(correction) == []


def test_staged_and_working_drafts_anchor_the_selected_snapshot(correction):
    source = correction / "pay.py"
    # Git may normalize CRLF on add, so the index and working tree can differ.
    blob = run_git(["cat-file", "blob", ":pay.py"], cwd=correction, binary=True)
    assert blob.returncode == 0, blob.stderr
    indexed = sha256(blob.stdout).hexdigest()
    atomic_write_text(source, "total = ratio_cents(value)\n", newline="\r\n")
    staged = log_mistake(correction, from_diff="staged", dry_run=True)
    working = log_mistake(correction, from_diff="working", dry_run=True)
    assert staged["anchors"] == [{"file": "pay.py", "sha256": indexed}]
    assert working["anchors"] == [{"file": "pay.py", "sha256": sha256(source.read_bytes()).hexdigest()}]
    assert staged["id"] != working["id"]
    assert not (correction / ".repobrain").exists()


@pytest.mark.parametrize("prefix", ["nearest = round", "nearest: Callable = round"])
def test_only_live_aliases_disqualify_a_partial_correction(tmp_path, commit_workspace, prefix):
    source = tmp_path / "pay.py"
    atomic_write_text(source, "total = round(value)\n")
    commit_workspace(tmp_path)
    atomic_write_text(source, f"total = exact(value)\n{prefix}\nnearest(value)\n")
    with pytest.raises(ValueError, match="No concrete production correction"):
        log_mistake(tmp_path, from_diff="working", dry_run=True)
    atomic_write_text(source, f"total = exact(value)\n# {prefix}\n")
    assert log_mistake(tmp_path, from_diff="working", dry_run=True)["draft"]["kind"] == "call"


def test_reimport_returns_advice_without_rewriting_legacy_review_data(correction):
    path = correction / ".repobrain" / DRAFTS_FILENAME
    draft = log_mistake(correction, from_diff="staged")["draft"]
    legacy = {**draft, "enforcement": "blocking", "candidate_matcher": "regex", "replay": {}}
    atomic_write_text(path, json.dumps(legacy))
    assert log_mistake(correction, from_diff="staged")["draft"] == draft
    assert json.loads(path.read_text(encoding="utf-8")) == legacy


def test_invalid_drafts_are_reported_without_overwriting_them(correction):
    path = correction / ".repobrain" / DRAFTS_FILENAME
    atomic_write_text(path, "broken")
    with pytest.raises(LivingKnowledgeError, match="pitfall_drafts.jsonl:1"):
        log_mistake(correction, from_diff="staged")
    assert path.read_text(encoding="utf-8") == "broken"
