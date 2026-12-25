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


def test_context_index_rebuilds_inline_route_owners_from_v3(tmp_path, commit_workspace):
    api, jobs = tmp_path / "api", tmp_path / "jobs"
    atomic_write_text(
        api / "routes.ts",
        "app.post('/orders', auth, () => {\n  bus.publish('order.new', data);\n});\n",
    )
    atomic_write_text(jobs / "worker.ts", "queue.subscribe('order.new', save);\n")
    commit_workspace(api)
    commit_workspace(jobs)
    assert not refresh_project([api, jobs], scan_only=True)["partial"]
    path = knowledge_root(api) / "snapshot.json"
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    cache = snapshot["context_index"]
    cache["version"] = 3
    # v3 found both contracts but did not associate the callback with its route.
    for row in cache["records"]["routes.ts"]:
        row.pop("owner", None)
    atomic_write_json(path, snapshot)
    before = path.read_bytes()

    result = query_context([api, jobs], anchors=["/orders"], impact=True)
    assert not result["partial"]
    assert [result["evidence"][e["index"]]["contract"] for e in result["impact"]] == ["order.new"]
    assert path.read_bytes() == before
    rebuilt = context_index.build_context_index(api, snapshot["file_hashes"], snapshot)
    assert rebuilt["version"] > 3
    route, event = rebuilt["records"]["routes.ts"]
    assert route["owner"] == event["owner"]


def test_context_index_reextracts_python_path_kwarg_from_v6(tmp_path, commit_workspace):
    ui, api = tmp_path / "ui", tmp_path / "api"
    atomic_write_text(ui / "shop.ts", "export function buy() { return fetch('/v1/shop', {method: 'POST'}) }\n")
    atomic_write_text(
        api / "routes.py",
        "router = APIRouter(prefix='/v1')\n@router.post(path='/shop')\ndef create_shop(): pass\n",
    )
    commit_workspace(ui)
    commit_workspace(api)

    assert not refresh_project([ui, api], scan_only=True)["partial"]
    path = knowledge_root(api) / "snapshot.json"
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    cache = snapshot["context_index"]
    cache["version"] = 6
    # v6 did not extract literal path= keyword arguments in Python route decorators.
    cache["records"]["routes.py"] = []
    atomic_write_json(path, snapshot)
    before = path.read_bytes()

    result = query_context([ui, api], anchors=["/v1/shop"], impact=True)
    assert not result["partial"]
    assert [item["key"] for item in result["links"]] == ["POST /v1/shop"]
    assert path.read_bytes() == before
    rebuilt = context_index.build_context_index(api, snapshot["file_hashes"], snapshot)
    assert rebuilt["version"] > 6
    assert [r["key"] for r in rebuilt["records"]["routes.py"]] == ["POST /v1/shop"]


def test_context_index_reextracts_combined_event_scope_from_v9(tmp_path, commit_workspace):
    shop, blue, green = roots = [tmp_path / name for name in ("shop", "blue", "green")]
    scope = "namespace='orders', broker='{}'"
    atomic_write_text(
        shop / "events.py", f"bus.publish('orders.new', order, {scope.format('blue')})\n"
    )
    for root in (blue, green):
        atomic_write_text(
            root / "events.py",
            f"@bus.subscribe('orders.new', {scope.format(root.name)})\ndef handle(event): pass\n",
        )
    for root in roots:
        commit_workspace(root)

    assert not refresh_project(roots, scan_only=True)["partial"]
    before = {}
    for root in roots:
        path = knowledge_root(root) / "snapshot.json"
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        cache = snapshot["context_index"]
        cache["version"] = 9
        # v9 dropped every scope field when a call named more than one.
        for row in cache["records"]["events.py"]:
            row.pop("namespace", None)
            row.pop("broker", None)
        atomic_write_json(path, snapshot)
        before[path] = path.read_bytes()

    result = query_context(roots, anchors=["orders.new"], impact=True, schema="context.v2")
    assert not result["partial"]
    [link] = result["links"]
    assert link["confidence"] == "matched"
    ends = [result["evidence"][link[side]] for side in ("source", "target")]
    assert [(row["repo"], row["scope"]) for row in ends] == [
        ("shop", "orders blue"),
        ("blue", "orders blue"),
    ]
    assert all(path.read_bytes() == content for path, content in before.items())
