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


@pytest.mark.parametrize("version", [7, 10])
def test_context_index_reextracts_computed_fetch_methods(tmp_path, version):
    atomic_write_text(tmp_path / "client.ts", "fetch('/orders', {['method']: 'POST'})")
    hashes = {"client.ts": "unchanged"}
    fresh = context_index.build_context_index(tmp_path, hashes, None)
    [row] = fresh["records"]["client.ts"]
    assert row["key"] == "POST /orders"
    previous = {
        "file_hashes": hashes,
        "context_index": {
            "version": version,
            "records": {"client.ts": [dict(row, key="GET /orders")]},
        },
    }
    assert context_index.build_context_index(tmp_path, hashes, previous) == fresh


def test_context_index_reextracts_rpc_clients_and_packages_from_v11(tmp_path):
    atomic_write_text(tmp_path / "client.py", "client: pb.ShippingStub = pb.ShippingStub(ch)\nclient.Track(req)")
    atomic_write_text(tmp_path / "api.proto", "service Shipping { rpc Track(A) returns (B); }\npackage shipping.v1;")
    hashes = {"client.py": "same-client", "api.proto": "same-service"}
    previous = {
        "file_hashes": hashes,
        "context_index": {
            "version": 11,
            "records": {"api.proto": [{"kind": "rpc", "role": "server", "key": "Shipping/Track", "line": 1}]},
        },
    }
    rebuilt = context_index.build_context_index(tmp_path, hashes, previous)
    assert rebuilt["version"] > 11
    assert rebuilt == context_index.build_context_index(tmp_path, hashes, None)


def test_context_index_reextracts_missing_http_contracts_from_v12(tmp_path):
    sources = {
        "app.py": "@app.route(rule='/orders')\ndef orders(): pass",
        "client.go": 'http.NewRequest("", "/orders", nil)',
        "web.js": "axios('/orders')\naxios({url:'/orders'})",
    }
    for path, source in sources.items():
        atomic_write_text(tmp_path / path, source)
    hashes = dict.fromkeys(sources, "unchanged")
    previous = {"file_hashes": hashes, "context_index": {"version": 12, "records": {}}}
    rebuilt = context_index.build_context_index(tmp_path, hashes, previous)
    assert rebuilt["records"].keys() == sources.keys()
    assert [r["key"] for r in rebuilt["records"]["web.js"]] == ["GET /orders", "GET /orders"]
    assert rebuilt == context_index.build_context_index(tmp_path, hashes, None)


def test_context_index_reextracts_combined_event_scope_from_v13(tmp_path):
    atomic_write_text(tmp_path / "send.py", "publish('orders.new', item, namespace='orders', broker='blue')")
    hashes = {"send.py": "unchanged"}
    old = {"kind": "event", "role": "publisher", "key": "orders.new", "line": 1, "end": 1}
    previous = {
        "file_hashes": hashes,
        "context_index": {"version": 13, "records": {"send.py": [old]}},
    }
    rebuilt = context_index.build_context_index(tmp_path, hashes, previous)
    assert rebuilt != previous["context_index"]
    assert rebuilt == context_index.build_context_index(tmp_path, hashes, None)


def test_context_index_reextracts_axios_request_default_method_from_v16(tmp_path):
    atomic_write_text(tmp_path / "client.ts", "axios.request({url: '/orders'})")
    hashes = {"client.ts": "unchanged"}
    previous = {"file_hashes": hashes, "context_index": {"version": 16, "records": {}}}
    rebuilt = context_index.build_context_index(tmp_path, hashes, previous)
    assert [row["key"] for row in rebuilt["records"]["client.ts"]] == ["GET /orders"]
    assert rebuilt == context_index.build_context_index(tmp_path, hashes, None)


def test_context_index_reextracts_bom_prefixed_python_owner_from_v17(tmp_path):
    body = "def load_orders():\n    return requests.get('/orders')\n"
    (tmp_path / "main.py").write_bytes(b"\xef\xbb\xbf" + body.encode("utf-8"))
    hashes = {"main.py": "unchanged"}
    old = context_index.extract_relations("main.py", "\ufeff" + body)
    assert old and old[0].get("owner") is None
    previous = {
        "file_hashes": hashes,
        "context_index": {"version": 17, "records": {"main.py": old}},
    }
    rebuilt = context_index.build_context_index(tmp_path, hashes, previous)
    assert rebuilt["version"] > 17
    assert rebuilt["records"]["main.py"][0].get("owner") == 1
    assert rebuilt == context_index.build_context_index(tmp_path, hashes, None)
