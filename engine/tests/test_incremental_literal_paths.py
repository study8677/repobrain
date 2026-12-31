import subprocess
from pathlib import Path

from repobrain_engine.hub.incremental import build_change_set


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
         "-c", "commit.gpgsign=false", *args],
        cwd=root,
        check=True,
        capture_output=True,
        encoding="utf-8",
    ).stdout.strip()


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)
    return _git(root, "rev-parse", "HEAD")


def _write(root: Path, name: str, content: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content + "\n", encoding="utf-8")


def test_change_set_treats_bracketed_paths_literally(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    dynamic = "pages/[id]/index.txt"
    sibling = "pages/i/index.txt"
    _write(tmp_path, dynamic, "dynamic before")
    _write(tmp_path, sibling, "sibling before")
    baseline = _commit(tmp_path, "initial")

    _write(tmp_path, dynamic, "dynamic after")
    _write(tmp_path, sibling, "sibling after")
    target = _commit(tmp_path, "change both")

    changes = {change.path: change for change in build_change_set(tmp_path, baseline, target)}

    assert set(changes) == {dynamic, sibling}
    assert "+dynamic after" in changes[dynamic].patch
    assert sibling not in changes[dynamic].patch
    assert "+sibling after" in changes[sibling].patch
    assert dynamic not in changes[sibling].patch


def test_change_set_preserves_bracketed_rename_and_deletion(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    old = "pages/[id]/old.txt"
    new = "pages/[slug]/new.txt"
    deleted = "pages/[ab]/deleted.txt"
    _write(tmp_path, old, "renamed content")
    _write(tmp_path, deleted, "deleted content")
    _write(tmp_path, "pages/a/deleted.txt", "other content")
    baseline = _commit(tmp_path, "initial")

    (tmp_path / old).unlink()
    _write(tmp_path, new, "renamed content")
    (tmp_path / deleted).unlink()
    _write(tmp_path, "pages/a/deleted.txt", "other content changed")
    target = _commit(tmp_path, "rename and delete")

    changes = {change.path: change for change in build_change_set(tmp_path, baseline, target)}

    assert changes[new].change_type == "renamed"
    assert changes[new].old_path == old
    assert f"rename from {old}" in changes[new].patch
    assert f"rename to {new}" in changes[new].patch
    assert changes[deleted].change_type == "deleted"
    assert "-deleted content" in changes[deleted].patch
    assert "pages/a/deleted.txt" not in changes[deleted].patch
