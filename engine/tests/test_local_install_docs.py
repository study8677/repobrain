"""Run the documented local-only setup against real Git worktrees."""

import shutil
import subprocess
from pathlib import Path

import pytest

from repobrain_engine.hub.incremental import ensure_clean_worktree


@pytest.mark.parametrize("linked_worktree", [False, True])
def test_local_git_excludes_keep_setup_out_of_worktree(tmp_path, commit_workspace, linked_worktree):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("The installation snippet is documented for Bash")

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
    commit_workspace(repo)
    exclude_file = repo / ".git" / "info" / "exclude"
    exclude_file.write_text("/existing-local-rule", encoding="utf-8")

    workspace = repo
    if linked_worktree:
        workspace = tmp_path / "linked worktree"
        subprocess.run(["git", "worktree", "add", "--detach", str(workspace)], cwd=repo, check=True)

    guide = Path(__file__).resolve().parents[2] / "AI_INSTALL.md"
    section = guide.read_text(encoding="utf-8").split("#### Local Git excludes\n", 1)[1]
    snippet = section.split("```bash\n", 1)[1].split("\n```", 1)[0]
    for _ in range(2):
        result = subprocess.run([bash, "-c", snippet], cwd=workspace, capture_output=True,
                                encoding="utf-8", check=True)
        assert result.stdout.splitlines() == [".env", ".repobrain/"]

    (workspace / ".env").write_text("RB_HOST_RUNNER=generic\n", encoding="utf-8")
    knowledge_dir = workspace / ".repobrain"
    knowledge_dir.mkdir()
    (knowledge_dir / "map.md").write_text("# Fixture\n", encoding="utf-8")

    assert [line for line in exclude_file.read_text(encoding="utf-8").splitlines() if line] == [
        "/existing-local-rule", "/.env", "/.repobrain/",
    ]
    status = subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=all"],
                                     cwd=workspace, encoding="utf-8")
    assert status == ""
    ensure_clean_worktree(workspace)
