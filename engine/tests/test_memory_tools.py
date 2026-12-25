from repobrain_engine.tools.memory_tools import read_memory_md, search_memory_md


def test_read_memory_md(tmp_path):
    memory_file = tmp_path / "agent_memory.md"
    memory_file.write_text(
        "# Agent Memory Log\n\nMicrosandbox enabled.\n",
        encoding="utf-8",
    )

    result = read_memory_md(max_chars=1000, memory_file=str(memory_file))
    assert "Microsandbox enabled." in result


def test_search_memory_md(tmp_path):
    memory_file = tmp_path / "agent_memory.md"
    memory_file.write_text(
        "# Agent Memory Log\n\nMicrosandbox enabled.\nDocker removed.\n",
        encoding="utf-8",
    )

    result = search_memory_md(
        query="microsandbox",
        max_results=5,
        memory_file=str(memory_file),
    )
    assert "microsandbox" in result.lower()


def test_search_memory_md_falls_back_when_rg_cannot_run(tmp_path, monkeypatch):
    memory_file = tmp_path / "agent_memory.md"
    memory_file.write_text(
        "# Agent Memory Log\n\nMicrosandbox enabled.\nDocker removed.\n",
        encoding="utf-8",
    )

    def raise_permission_error(*args, **kwargs):
        raise PermissionError("rg is not executable")

    monkeypatch.setattr(
        "repobrain_engine.tools.memory_tools.subprocess.run",
        raise_permission_error,
    )

    result = search_memory_md(
        query="docker",
        max_results=5,
        memory_file=str(memory_file),
    )

    assert "Docker removed." in result


def test_search_memory_md_empty_query(tmp_path):
    memory_file = tmp_path / "agent_memory.md"
    memory_file.write_text("any", encoding="utf-8")

    result = search_memory_md(
        query="",
        max_results=5,
        memory_file=str(memory_file),
    )
    assert "cannot be empty" in result.lower()


def test_search_memory_md_passes_query_and_path_safely_to_rg(tmp_path, monkeypatch):
    memory_file = tmp_path / "-agent_memory.md"
    memory_file.write_text("note --version here\n", encoding="utf-8")
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return type("Completed", (), {"returncode": 0, "stdout": "1:note --version here\n"})()

    monkeypatch.setattr(
        "repobrain_engine.tools.memory_tools.subprocess.run",
        fake_run,
    )

    result = search_memory_md(
        query="--version",
        max_results=5,
        case_insensitive=True,
        memory_file=str(memory_file),
    )

    assert result == "1:note --version here"
    cmd = captured["cmd"]
    e_idx = cmd.index("-e")
    sep_idx = cmd.index("--")
    assert cmd[e_idx + 1] == "--version"
    assert sep_idx == e_idx + 2
    assert cmd[sep_idx + 1] == str(memory_file)


def test_search_memory_md_passes_query_safely_when_case_sensitive(tmp_path, monkeypatch):
    memory_file = tmp_path / "agent_memory.md"
    memory_file.write_text("flag -n matched\n", encoding="utf-8")
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return type("Completed", (), {"returncode": 1, "stdout": ""})()

    monkeypatch.setattr(
        "repobrain_engine.tools.memory_tools.subprocess.run",
        fake_run,
    )

    result = search_memory_md(
        query="-n",
        max_results=3,
        case_insensitive=False,
        memory_file=str(memory_file),
    )

    assert result == "No matching memory lines found."
    assert captured["cmd"] == [
        "rg",
        "--no-heading",
        "--line-number",
        "--max-count",
        "3",
        "-e",
        "-n",
        "--",
        str(memory_file),
    ]
