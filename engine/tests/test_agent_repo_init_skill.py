"""Tests for the agent-repo-init skill."""

import json
import os
import shlex
import subprocess
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType

import pytest
from repobrain_engine.skills import agent_repo_init_core
from repobrain_engine.skills.agent_repo_init_core import (
    RepoInitOptions,
    initialize_agent_repo,
)


def _load_skill_module() -> ModuleType:
    """Load the skill tools module from its filesystem path.

    Returns:
        The loaded module object.

    Raises:
        RuntimeError: If the module spec or loader is missing.
    """

    skill_tools_path = (
        Path(__file__).resolve().parents[1]
        / "repobrain_engine"
        / "skills"
        / "agent-repo-init"
        / "tools.py"
    )
    spec = spec_from_file_location("repobrain_engine.skills.agent-repo-init.tools", skill_tools_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Failed to load skill module spec.")

    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_init_agent_repo_creates_clean_project(tmp_path: Path) -> None:
    """Initialize a new project and verify expected files are present.

    Args:
        tmp_path: Temporary directory managed by pytest.
    """

    module = _load_skill_module()

    result = module.init_agent_repo("demo-agent", str(tmp_path))

    target_path = tmp_path / "demo-agent"
    assert target_path.exists()
    assert result["project_name"] == "demo-agent"
    assert result["project_path"] == str(target_path.resolve())
    assert (target_path / "artifacts" / "logs").exists()

    # Runtime/cache data should not be copied from the template source.
    assert not (target_path / ".git").exists()
    assert not (target_path / "agent_memory.json").exists()
    assert "pip install -e ./cli -e './engine[dev]'" in result["next_steps"]
    assert "rb-refresh --workspace ." in result["next_steps"]
    assert "run /rb-setup (or configure OPENAI_* in .env)" in result["next_steps"]


def test_init_agent_repo_full_mode_writes_profile(tmp_path: Path) -> None:
    """Initialize with full mode and verify profile-related outputs.

    Args:
        tmp_path: Temporary directory managed by pytest.
    """

    module = _load_skill_module()

    result = module.init_agent_repo(
        "full-agent",
        str(tmp_path),
        mode="full",
        enable_mcp=True,
        enable_swarm=False,
        sandbox_runtime="microsandbox",
        init_git=False,
    )

    target_path = tmp_path / "full-agent"
    assert target_path.exists()
    assert result["mode"] == "full"

    env_text = (target_path / ".env").read_text(encoding="utf-8")
    assert "MCP_ENABLED=true" in env_text
    assert "SANDBOX_TYPE=microsandbox" in env_text
    assert "OPENAI_BASE_URL=https://api.openai.com/v1" not in env_text
    assert "GEMINI_MODEL_NAME" not in env_text

    runtime_profile = (target_path / ".context" / "agent_runtime_profile.md")
    report_file = (target_path / "artifacts" / "logs" / "agent_repo_init_report.md")
    assert runtime_profile.exists()
    assert report_file.exists()
    assert "Swarm workflow preference: `False`" in runtime_profile.read_text(
        encoding="utf-8"
    )
    assert "rb-setup" in runtime_profile.read_text(encoding="utf-8")


def test_init_agent_repo_rejects_invalid_project_name(tmp_path: Path) -> None:
    """Reject project names that contain unsupported characters.

    Args:
        tmp_path: Temporary directory managed by pytest.
    """

    module = _load_skill_module()

    with pytest.raises(ValueError):
        module.init_agent_repo("invalid project name", str(tmp_path))


def test_init_agent_repo_rejects_destination_inside_template_repo() -> None:
    """Reject destination roots that point inside the template repository."""

    module = _load_skill_module()

    template_root = Path(__file__).resolve().parents[1]
    with pytest.raises(ValueError):
        module.init_agent_repo("nested-project", str(template_root))


def test_init_agent_repo_rejected_destination_creates_no_directories(
    tmp_path: Path,
) -> None:
    """Leave the template untouched when a nested destination is rejected.

    Args:
        tmp_path: Temporary directory managed by pytest.
    """

    template_root = tmp_path / "template"
    template_root.mkdir()

    options = RepoInitOptions(
        project_name="demo",
        destination_root=str(template_root / "unused" / "out"),
    )
    with pytest.raises(ValueError, match="outside the current template repository"):
        initialize_agent_repo(options, template_root=template_root)

    assert list(template_root.iterdir()) == []


def test_portable_script_runs_with_template_override(tmp_path: Path) -> None:
    """Run portable init script against a synthetic template root.

    Args:
        tmp_path: Temporary directory managed by pytest.
    """

    template_root = tmp_path / "template"
    destination_root = tmp_path / "out"
    template_root.mkdir(parents=True, exist_ok=True)
    destination_root.mkdir(parents=True, exist_ok=True)

    (template_root / "pyproject.toml").write_text("[project]\nname='test'", encoding="utf-8")
    (template_root / ".env.example").write_text("# sample env\n", encoding="utf-8")
    (template_root / "repobrain_engine").mkdir(parents=True, exist_ok=True)
    (template_root / "repobrain_engine" / "agent.py").write_text("print('ok')\n", encoding="utf-8")

    script_path = (
        Path(__file__).resolve().parents[2]
        / "skills"
        / "agent-repo-init"
        / "scripts"
        / "init_project.py"
    )
    completed = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--project-name",
            "portable-demo",
            "--destination-root",
            str(destination_root),
            "--mode",
            "full",
            "--template-root",
            str(template_root),
            "--enable-mcp",
            "--disable-swarm",
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    payload = json.loads(completed.stdout)
    project_path = Path(payload["project_path"])
    assert payload["mode"] == "full"
    assert project_path.exists()
    assert (project_path / "mission.md").exists()
    assert (project_path / ".context" / "agent_runtime_profile.md").exists()
    assert "pip install -e ./cli -e './engine[dev]'" in payload["next_steps"]
    assert "run /rb-setup (or configure OPENAI_* in .env)" in payload["next_steps"]
    assert "rb-refresh --workspace ." in payload["next_steps"]
    assert "run /rb-setup (or configure OPENAI_* in .env)" in payload["next_steps"]


def test_portable_script_rejected_destination_creates_no_directories(
    tmp_path: Path,
) -> None:
    """Reject a nested destination without creating its missing parents.

    Args:
        tmp_path: Temporary directory managed by pytest.
    """

    template_root = tmp_path / "template"
    template_root.mkdir()

    script_path = (
        Path(__file__).resolve().parents[2]
        / "skills"
        / "agent-repo-init"
        / "scripts"
        / "init_project.py"
    )
    completed = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--project-name",
            "demo",
            "--destination-root",
            str(template_root / "unused" / "out"),
            "--template-root",
            str(template_root),
        ],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )

    assert completed.returncode != 0
    assert "outside the current template repository" in completed.stderr
    assert list(template_root.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell quoting")
def test_next_steps_quote_destinations_with_spaces(tmp_path: Path) -> None:
    """Both initializers print a cd command with exactly one argument."""
    template_root = tmp_path / "template"
    template_root.mkdir()
    (template_root / "pyproject.toml").write_text("[project]\nname='test'", encoding="utf-8")
    script_path = (
        Path(__file__).resolve().parents[2]
        / "skills"
        / "agent-repo-init"
        / "scripts"
        / "init_project.py"
    )
    destination_root = tmp_path / "My Projects"

    completed = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--project-name",
            "portable",
            "--destination-root",
            str(destination_root),
            "--template-root",
            str(template_root),
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    portable = json.loads(completed.stdout)
    engine = _load_skill_module().init_agent_repo("engine", str(destination_root))

    for result in (portable, engine):
        assert shlex.split(result["next_steps"][0]) == ["cd", result["project_path"]]


@pytest.mark.parametrize("source", ["engine", "portable script"])
def test_shell_quote_covers_windows_metacharacters(monkeypatch, source: str) -> None:
    """Both copies leave plain paths alone and quote what cmd.exe would split on."""
    if source == "engine":
        module = agent_repo_init_core
    else:
        script_path = (
            Path(__file__).resolve().parents[2]
            / "skills"
            / "agent-repo-init"
            / "scripts"
            / "init_project.py"
        )
        spec = spec_from_file_location("portable_init_project", script_path)
        assert spec is not None and spec.loader is not None
        module = module_from_spec(spec)
        spec.loader.exec_module(module)

    monkeypatch.setattr(module.os, "name", "nt")
    assert module._shell_quote(r"C:\work\demo-1.0") == r"C:\work\demo-1.0"
    assert module._shell_quote(r"C:\Users\R&D\demo") == r'"C:\Users\R&D\demo"'
    assert module._shell_quote(r"C:\My Projects\demo") == r'"C:\My Projects\demo"'
