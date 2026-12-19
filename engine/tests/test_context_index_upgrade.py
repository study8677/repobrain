"""A changed extractor must invalidate both positive and negative cache hits."""

import json

import pytest

from repobrain_engine.hub import context_index
from repobrain_engine.hub.context_pipeline import query_context
from repobrain_engine.hub.project_pipeline import refresh_project
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text, knowledge_root


@pytest.mark.parametrize("mixed", [False, True])
def test_prior_index_reextracts_unchanged_wrapper_without_writing(tmp_path, commit_workspace, mixed):
    ui, api = tmp_path / "ui", tmp_path / "api"
    source = (
        "const send = (url, init) => fetch(url, init)\n"
        "export function save() { return send('/v1/books', {method: 'POST'}) }\n"
    )
    if mixed:
        source += "export function direct() { return fetch('/v1/others') }\n"
    atomic_write_text(ui / "books.ts", source)
    atomic_write_text(api / "main.py", "@app.post('/v1/books')\ndef add_book(): pass\n")
    commit_workspace(ui)
    commit_workspace(api)

    def read():
        result = query_context([ui, api], anchors=["/v1/books", "direct"], impact=True)
        assert not result["partial"]
        assert [item["key"] for item in result["links"]] == ["POST /v1/books"]
        assert len(result["impact"]) == 1
        return {k: v for k, v in result.items() if k != "repos"}

    clean = read()
    assert not refresh_project([ui, api], scan_only=True)["partial"]
    assert read() == clean
    path = knowledge_root(ui) / "snapshot.json"
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    cache = snapshot["context_index"]
    cache["version"] = 2
    rows = cache["records"].pop("books.ts")
    if mixed:
        cache["records"]["books.ts"] = [r for r in rows if "others" in r["key"]]
    atomic_write_json(path, snapshot)
    before = path.read_bytes()
    assert read() == clean
    assert path.read_bytes() == before
    rebuilt = context_index.build_context_index(ui, snapshot["file_hashes"], snapshot)
    assert rebuilt["version"] > 2
    assert rebuilt["records"]["books.ts"] == rows
