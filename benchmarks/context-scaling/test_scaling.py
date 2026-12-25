"""Only a three-member smoke test and deterministic coverage checks run here."""

import sys
from pathlib import Path
from runpy import run_path

import pytest


MODULE = run_path(str(Path(__file__).with_name("benchmark.py")))


@pytest.mark.parametrize("flags", [[], ["--schema", "context.v2"]])
def test_small_real_query_preserves_old_command_and_supports_v2(monkeypatch, capsys, flags):
    monkeypatch.setattr(sys, "argv", ["benchmark.py", "--sizes", "3", *flags])
    MODULE["main"]()
    out = capsys.readouterr().out
    assert out.count(" / 0,0,0") == 4 and "n/a" not in out
    if flags:
        assert "context.v2" in out and "partial coverage" in out


def test_v2_pages_cover_all_members_and_cannot_loop(monkeypatch, tmp_path):
    names = ["api", "worker", "web", "other"]
    rows = [dict(id=name, state="source_only", dirty=False) for name in names]
    first = dict(repos=rows[:3], continuations={"repos": "start"})
    request = dict(schema="context.v2", budget=6000, repos=None, anchors=["x"])
    pages = {
        "start": dict(repos=rows[:2], continuations={"repos": "next"}),
        "next": dict(repos=rows[2:]),
    }

    def fetch(path, *, cursor, **kwargs):
        assert path == tmp_path and kwargs == request
        remaining = len(names) - len(pages[cursor]["repos"])
        return dict(
            schema="context.v2",
            page="repos",
            **pages[cursor],
            partial=False,
            coverage=dict(selected=4, inspected=4, omitted_repos=remaining),
        )

    verify = MODULE["verify_pages"]
    monkeypatch.setitem(verify.__globals__, "query_context", fetch)
    assert verify(tmp_path, request, first, names) == 2

    def fetch_override(**overrides):
        def _fetch(path, *, cursor, **kwargs):
            row = fetch(path, cursor=cursor, **kwargs)
            for key, value in overrides.items():
                if value is None:
                    row.pop(key, None)
                else:
                    row[key] = value
            return row
        return _fetch

    monkeypatch.setitem(verify.__globals__, "query_context", fetch_override(schema="context.v1"))
    with pytest.raises(RuntimeError, match="schema"):
        verify(tmp_path, request, first, names)
    monkeypatch.setitem(verify.__globals__, "query_context", fetch_override(page="evidence"))
    with pytest.raises(RuntimeError, match="page='repos'"):
        verify(tmp_path, request, first, names)
    monkeypatch.setitem(verify.__globals__, "query_context", fetch_override(schema=None, page=None))
    with pytest.raises(RuntimeError, match="schema"):
        verify(tmp_path, request, first, names)

    monkeypatch.setitem(verify.__globals__, "query_context", fetch)
    pages["next"]["continuations"] = {"repos": "next"}
    with pytest.raises(RuntimeError, match="cursor"):
        verify(tmp_path, request, first, names)
    pages["next"] = dict(repos=rows[2:3])
    with pytest.raises(RuntimeError, match="incomplete"):
        verify(tmp_path, request, first, names)
    pages["next"] = dict(repos=rows[2:], extra="x" * request["budget"])
    with pytest.raises(RuntimeError, match="budget"):
        verify(tmp_path, request, first, names)


def test_v2_rejects_missing_exceptions_and_incorrect_counts():
    names = ["api", "worker", "other"]
    doc = dict(
        schema="context.v2",
        partial=True,
        repos=[dict(id="api", state="source_only", dirty=False)],
        evidence=[],
        coverage=dict(selected=3, inspected=2, omitted_repos=2),
    )
    with pytest.raises(RuntimeError, match="exceptional"):
        MODULE["summarize"](doc, names, 6000, schema="context.v2", missing="worker", dirty="other")
    doc["coverage"]["inspected"] = 3
    with pytest.raises(RuntimeError, match="coverage counts"):
        MODULE["summarize"](doc, names, 6000, schema="context.v2", missing="worker", dirty="other")
