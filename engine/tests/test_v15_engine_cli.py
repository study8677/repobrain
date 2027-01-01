"""Engine command validation, literal arguments and JSON output contracts."""

import json
import sys
from unittest.mock import Mock

import pytest
from repobrain_engine import _cli_entry as entry


@pytest.mark.parametrize("blank", ["", " \t"])
@pytest.mark.parametrize("flag", ["question", "--workspace", "--profile", "--project", "--repo"])
def test_blank_ask_arguments_do_not_dispatch(tmp_path, monkeypatch, capsys, blank, flag):
    monkeypatch.chdir(tmp_path)
    backend = Mock()
    monkeypatch.setattr(entry, "_run_ask_pipeline", backend)
    args = [blank] if flag == "question" else ["find", flag, blank]
    with pytest.raises(SystemExit) as failure:
        entry.ask_main([*args, "--json"])
    assert failure.value.code and "empty" in json.loads(capsys.readouterr().err)["error"]
    backend.assert_not_called()


def test_ask_json_real_failure_and_noisy_success(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RB_HOST_RUNNER", "nonesuch")
    monkeypatch.setenv("RB_ASK_AUTO_REFRESH", "stale")
    with pytest.raises(SystemExit) as failure:
        entry.ask_main(["Where?", "--json"])
    captured = capsys.readouterr()
    assert failure.value.code == 1 and not captured.out
    error = json.loads(captured.err)
    assert "Unsupported RB_HOST_RUNNER" in error["error"]
    assert "refresh-needed" in error["diagnostics"]

    def answer(workspace, question):
        print("progress")
        print("warning", file=sys.stderr)
        return "answer"

    monkeypatch.setattr(entry, "_run_ask_pipeline", answer)
    entry.ask_main(["Where?", "--json"])
    captured = capsys.readouterr()
    assert json.loads(captured.out)["answer"] == "answer"
    assert "warning" in captured.err and "progress" in captured.err


@pytest.mark.parametrize("main", [entry.engine_main, entry.hub_main])
def test_module_dispatch_preserves_child_help_and_literals(main, monkeypatch, capsys):
    with pytest.raises(SystemExit) as help_exit:
        main(["context", "--help"])
    assert help_exit.value.code == 0 and "--anchor" in capsys.readouterr().out
    monkeypatch.setattr(entry, "_run_ask_pipeline", lambda root, question: question)
    for literal in ("--help", "-h", "--json", "--"):
        main(["ask", "--", literal])
        assert capsys.readouterr().out.strip() == literal


@pytest.mark.parametrize("existing", [True, False])
def test_single_workspace_must_be_a_directory(tmp_path, monkeypatch, capsys, existing):
    path = tmp_path / "invalid"
    if existing:
        path.touch()
    backend = Mock()
    monkeypatch.setattr(entry, "_run_ask_pipeline", backend)
    monkeypatch.setattr(entry, "_run_refresh_pipeline", backend)
    with pytest.raises(SystemExit):
        entry.ask_main(["find", "--workspace", str(path), "--json"])
    assert "directory" in json.loads(capsys.readouterr().err)["error"]
    with pytest.raises(SystemExit):
        entry.refresh_main(["--workspace", str(path)])
    assert "directory" in capsys.readouterr().err
    backend.assert_not_called()
    assert path.exists() is existing


@pytest.mark.parametrize("command,args", [
    (entry.ask_main, ["hello", "--json"]), (entry.refresh_main, ["--status"]),
    (entry.context_main, ["--task", "hello"]),
])
@pytest.mark.parametrize("invalid", ["~rb-v15-unknown-user/home", "", "   "])
def test_engine_path_errors_are_json(command, args, invalid, capsys):
    with pytest.raises(SystemExit) as failure:
        command([*args, "--workspace", invalid])
    captured = capsys.readouterr()
    assert failure.value.code and not captured.out and "Traceback" not in captured.err
    assert json.loads(captured.err)["error"]
