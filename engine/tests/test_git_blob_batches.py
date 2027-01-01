"""Check exact bytes and bounded Git subprocesses for incremental change batches."""

import os
import subprocess
from unittest.mock import patch

import pytest
from repobrain_engine.hub import _git_blobs, incremental
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.storage import atomic_write_text


def _git(root, *args):
    result = run_git(args, cwd=root)
    result.check_returncode()
    return result.stdout


@pytest.mark.parametrize("count", [1, 10, 40, 200])
def test_change_batches_obey_git_framing(tmp_path, commit_workspace, count):
    names = ["[id] 文.py", "i 文.py", "binary.py", "-leading.py"]
    if os.name != "nt":
        names += ["line\nbreak.py", "tab\tfile.py", "a:b.py"]
    names = (names + [f"f{i:03}.py" for i in range(count)])[:count]
    for i, name in enumerate(names):
        atomic_write_text(tmp_path / name, f"import old\ndef old_{i}(): pass\n")
    before = commit_workspace(tmp_path)
    _git(tmp_path, "config", "core.autocrlf", "false")
    contents = {}
    for i, name in enumerate(names):
        data = f"import new\r\ndef new_{i}(): pass\r\n".encode()
        if name == "binary.py":
            data = b"\xff\x00\nblob 1\n\n"
        (tmp_path / name).write_bytes(data)
        contents[name] = data
    _git(tmp_path, "add", "-A")
    staged = _git(tmp_path, "ls-files", "-s", "-z").rstrip("\0").split("\0")
    oids = {row.split("\t", 1)[1]: row.split(" ")[1] for row in staged}
    for name in names:
        (tmp_path / name).unlink()
    for start in range(0, count, _git_blobs.BATCH_FILES):
        batch = names[start:start + _git_blobs.BATCH_FILES]
        ids = [oids[name] for name in batch]
        sizes = _git_blobs.git_blobs(tmp_path, ids, sizes=True)
        blobs = _git_blobs.git_blobs(tmp_path, ids)
        assert {name: (sizes[oids[name]], blobs[oids[name]]) for name in batch} == {
            name: (len(contents[name]), contents[name]) for name in batch
        }
    _git(tmp_path, "commit", "-qm", "second")
    after = _git(tmp_path, "rev-parse", "HEAD").strip()
    with patch.object(subprocess, "run", wraps=subprocess.run) as run:
        changes = incremental.build_change_set(tmp_path, before, after)
        assert run.call_count <= 1 + 3 * ((count + 127) // 128)
        for call in run.call_args_list:
            assert call.kwargs["timeout"] > 0
            payload = call.kwargs.get("input")
            if payload is None:
                assert call.kwargs["stdin"] == subprocess.DEVNULL
            else:
                assert all(len(oid) in (40, 64) for oid in payload.splitlines())
    assert {c.path for c in changes} == set(names)
    for change in changes:
        i = names.index(change.path)
        assert change.old_symbols == [f"function:old_{i}"]
        assert change.new_symbols == ([] if change.path == "binary.py" else [f"function:new_{i}"])
        assert change.imports_removed == ["old"]
        assert change.signature_changed
        if count <= 10:
            literal = ":(literal)" + change.path
            expected = _git(tmp_path, "diff", "--no-ext-diff", "--unified=3", "-M", before, after, "--", literal)
            assert change.patch == expected


def test_batched_renames_and_directory_replacement_match_literal_diff(tmp_path, commit_workspace):
    for path in ("old [id]", "moved.txt", "remove", "sibling"):
        atomic_write_text(tmp_path / path, path + "\n")
    base = commit_workspace(tmp_path)
    (tmp_path / "old [id]").rename(tmp_path / "new [σ]")
    (tmp_path / "remove").unlink()
    atomic_write_text(tmp_path / "remove/child", "new child\n")
    atomic_write_text(tmp_path / "sibling", "with\rdiff --git data\n", newline="")
    atomic_write_text(tmp_path / "added", "plain addition\n")
    head = commit_workspace(tmp_path)
    changes = incremental.build_change_set(tmp_path, base, head)
    assert [c.old_path for c in changes if c.change_type == "renamed"] == ["old [id]"]
    for change in changes:
        expected = _git(tmp_path, "diff", "--no-ext-diff", "--unified=3", "-M", base, head, "--",
                        f":(literal){change.old_path or change.path}", f":(literal){change.path}")
        assert change.patch == expected


def test_git_batch_is_bounded_and_propagates_errors(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    for name, data in [("small", b"ok"), ("too-large", b"x" * 20)]:
        (tmp_path / name).write_bytes(data)
    _git(tmp_path, "add", ".")
    ids = [_git(tmp_path, "rev-parse", f":{name}").strip() for name in ("small", "too-large")]
    sizes = _git_blobs.git_blobs(tmp_path, ids, sizes=True)
    assert sizes == {ids[0]: 2, ids[1]: 20}
    with patch.object(_git_blobs, "run_git", wraps=run_git) as run:
        assert _git_blobs.git_blobs(tmp_path, [ids[0]]) == {ids[0]: b"ok"}
        assert run.call_args.kwargs["input_bytes"] == (ids[0] + "\n").encode()
    oid = "a" * 40
    for output in (b"", b"a missing\n", f"{oid} blob 10\nabc\n".encode(), f"{oid} blob 0\n\nextra".encode()):
        result = subprocess.CompletedProcess([], 0, output)
        with patch.object(_git_blobs, "run_git", return_value=result), pytest.raises(ValueError, match="cat-file"):
            _git_blobs.git_blobs(tmp_path, [oid])
    timeout = subprocess.TimeoutExpired("git", 15)
    with patch.object(_git_blobs, "run_git", side_effect=timeout), pytest.raises(ValueError, match="timed out"):
        _git_blobs.git_blobs(tmp_path, [oid])
    monkeypatch.setenv("RB_SAMPLE_TOKEN", "private-value")
    error = subprocess.CompletedProcess([], 1, b"", b"private-value")
    with patch.object(_git_blobs, "run_git", return_value=error), pytest.raises(ValueError, match="failed: <redacted>"):
        _git_blobs.git_blobs(tmp_path, [oid])
