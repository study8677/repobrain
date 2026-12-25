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

def test_context_index_reextracts_python_rule_kwarg_from_v9(tmp_path, commit_workspace):
    ui, api = tmp_path / "ui", tmp_path / "api"
    atomic_write_text(ui / "orders.ts", "export function create() { return fetch('/orders', {method: 'POST'}) }\n")
    atomic_write_text(
        api / "routes.py",
        "@app.route(rule='/orders', methods=['POST'])\ndef create_order(): pass\n",
    )
    commit_workspace(ui)
    commit_workspace(api)

    assert not refresh_project([ui, api], scan_only=True)["partial"]
    path = knowledge_root(api) / "snapshot.json"
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    cache = snapshot["context_index"]
    cache["version"] = 9
    cache["records"]["routes.py"] = []
    atomic_write_json(path, snapshot)
    before = path.read_bytes()

    result = query_context([ui, api], anchors=["/orders"], impact=True)
    assert not result["partial"]
    assert [item["key"] for item in result["links"]] == ["POST /orders"]
    assert path.read_bytes() == before
    rebuilt = context_index.build_context_index(api, snapshot["file_hashes"], snapshot)
    assert rebuilt["version"] > 9
    assert [r["key"] for r in rebuilt["records"]["routes.py"]] == ["POST /orders"]

def test_typescript_commonjs_context_and_v9_upgrade(tmp_path, commit_workspace):
    paths = ["orders.ts", "orders.mts", "orders.cjs", "orders.cts"]
    source = "function loadOrders() {\n return fetch('/orders');\n}\n"
    for path in paths:
        atomic_write_text(tmp_path / path, source)
    commit_workspace(tmp_path)

    result = query_context(tmp_path, anchors=["/orders"])
    assert not result["partial"]
    assert {item["path"] for item in result["evidence"]} == set(paths)
    for item in result["evidence"]:
        assert item["contract"] == "GET /orders"
        assert item["symbol"] == "loadOrders"
        assert item["lines"] == [1, 3]

    # v9 skipped .cts even when its blob was present in the snapshot.
    hashes = {path: "unchanged" for path in paths}
    fresh = context_index.build_context_index(tmp_path, hashes, None)
    expected = fresh["records"]["orders.ts"]
    assert len(expected) == 1
    assert (expected[0]["line"], expected[0]["owner"]) == (2, 1)
    assert fresh["records"] == {path: expected for path in paths}
    old_records = dict(fresh["records"])
    del old_records["orders.cts"]
    previous = {
        "file_hashes": hashes,
        "context_index": {"version": 9, "records": old_records},
    }
    assert context_index.build_context_index(tmp_path, hashes, previous) == fresh
