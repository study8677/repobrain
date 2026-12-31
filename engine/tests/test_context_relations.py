"""Contract extraction and cross-checkout impact without a model or external service."""

import json
import re

import pytest
from repobrain_engine.hub.context_relations import (
    extract_relations,
    impact_relations,
    link_relations,
    scoped_links,
)


def _rows(repo, path, text):
    return [dict(row, path=path, repo=repo) for row in extract_relations(path, text)]


def test_literal_http_event_chain_and_same_name_decoys():
    records = [
        *_rows(
            "web",
            "src/main.ts",
            """
export async function submitRefund() {
    return fetch(
        '/v2/refunds?debug=true',
        {method: "POST", body: JSON.stringify(data)}
    );
}""",
        ),
        *_rows(
            "api",
            "src/main.py",
            """@app.post("/v2/refunds")
def refund():
    publish("payments.refunded.v2", payload)
""",
        ),
        *_rows(
            "billing",
            "src/main.py",
            """@app.get("/v2/refunds")
def refund():
    return status()
""",
        ),
        *_rows(
            "jobs",
            "src/main.py",
            """@queue.subscribe("payments.refunded.v2")
async def credit(order):
    await gateway.credit(order)
""",
        ),
        *_rows(
            "legacy",
            "src/main.py",
            """@queue.subscribe("payments.refunded.v1")
async def credit(order):
    await gateway.credit(order)
""",
        ),
    ]
    assert [r["symbol"] for r in records] == [
        "submitRefund",
        "refund",
        "refund",
        "refund",
        "credit",
        "credit",
    ]
    assert [(r["line"], r["end"]) for r in records] == [
        (3, 6),
        (1, 2),
        (3, 3),
        (1, 2),
        (1, 2),
        (1, 2),
    ]
    links = link_relations(records)
    assert [(e["source"], e["target"], e["kind"]) for e in links] == [
        (0, 1, "http"),
        (2, 4, "event"),
    ]
    assert all(e["confidence"] == "candidate" for e in links)
    assert "broker" in links[1]["reason"]
    assert sorted(r["index"] for r in impact_relations(records, links, [1])) == [0, 4]
    assert impact_relations(records, links, [4]) == []
    assert json.loads(json.dumps(records)) == records


def test_js_named_route_uses_final_handler_for_impact():
    records = [
        *_rows("web", "orders.ts", "fetch('/orders', {method: 'POST'});"),
        *_rows(
            "api",
            "routes.ts",
            """
app.post('/orders', auth, handle);
function auth() { bus.publish('auth.check', req); }
function handle() { bus.publish('order.new', item); }
app.get('/single', handle);
""",
        ),
        *_rows(
            "jobs",
            "worker.ts",
            "queue.subscribe('auth.check', check); queue.subscribe('order.new', save);",
        ),
    ]
    route = next(
        i for i, r in enumerate(records)
        if r["key"] == "POST /orders" and r["role"] == "server"
    )
    assert records[route]["symbol"] == "handle"
    assert next(r for r in records if r["key"] == "GET /single")["symbol"] == "handle"
    impacted = impact_relations(records, link_relations(records), [route])
    assert {
        records[row["index"]]["key"]
        for row in impacted
        if records[row["index"]]["role"] == "subscriber"
    } == {"order.new"}


def test_js_route_does_not_guess_handler_from_dynamic_registration():
    records = _rows(
        "api",
        "routes.ts",
        "app.post('/orders', auth, wrap(handle));\nfunction auth() {}",
    )
    route = next(row for row in records if row["key"] == "POST /orders")
    assert "symbol" not in route


def _orders_impact(path, source):
    records = [
        *_rows("api", path, source),
        *_rows(
            "jobs",
            "worker.js",
            "queue.subscribe('order.new', save); queue.subscribe('audit', log);",
        ),
    ]
    links, _ = scoped_links(records, [0])
    effects = impact_relations(records, links, [0])
    return records, [records[e["index"]]["key"] for e in effects]


@pytest.mark.parametrize(
    ("path", "handler"),
    [
        ("routes.ts", "async (req: Request, res: Response) =>"),
        ("routes.js", "function (req, res)"),
        ("routes.mjs", "async function submit(req, res)"),
        ("routes.js", "req =>"),
    ],
)
def test_js_middleware_route_traces_only_its_inline_handler(path, handler):
    records, impacted = _orders_impact(
        path,
        f"""function mount(router) {{
  router.post('/orders', auth, validate, {handler} {{
    bus.publish('order.new', {{item: parse(req, 1)}});
  }},);
  router.get('/admin', auth, () => {{
    bus.publish('audit', data);
  }});
}}""",
    )
    assert impacted == ["order.new"]
    assert records[0]["end"] == records[0]["line"]
    assert records[0]["owner"] == records[1]["owner"] != records[2]["owner"]


@pytest.mark.parametrize(
    "handler", ["handle", "() => { bus.publish('order.new', data); }"]
)
def test_js_inline_middleware_does_not_own_the_route(handler):
    _, impacted = _orders_impact(
        "routes.js",
        f"""app.post('/orders', () => {{ bus.publish('audit', data); }}, {handler});
function handle() {{ bus.publish('order.new', data); }}""",
    )
    assert impacted == ["order.new"]


def test_js_inline_handler_preserves_nested_owners():
    route, helper, subscriber, nested, direct = extract_relations(
        "routes.js",
        """app.post('/orders', auth, () => {
  function helper() { bus.publish('other', data); }
  queue.subscribe('tick', () => {
    bus.publish('timer', data);
  });
  bus.publish('order.new', data);
});""",
    )
    assert route["owner"] == direct["owner"] != helper["owner"]
    assert subscriber["owner"] == nested["owner"] != route["owner"]


def test_js_middleware_routes_on_one_line_do_not_share_an_owner():
    records = extract_relations(
        "routes.js",
        "app.post('/a', auth, () => { bus.publish('a', data); }); "
        "app.post('/b', auth, () => { bus.publish('b', data); });",
    )
    assert all("owner" not in row for row in records)


@pytest.mark.parametrize(
    "chain",
    [
        "auth, wrap(() => { bus.publish('x', data); })",
        "auth, flag ? a : () => {}",
        "auth, {handler}",
        "wrap(auth), handle",
    ],
)
def test_js_dynamic_handler_does_not_inherit_the_registration_function(chain):
    records = extract_relations(
        "routes.ts",
        f"""function mount(router) {{
  router.get('/orders', {chain});
  bus.publish('mounted', data);
}}""",
    )
    assert "owner" not in records[0]
    assert "symbol" not in records[0]


@pytest.mark.parametrize(
    ("path", "text", "role", "key"),
    [
        ("client.ts", "fetch('/x')", "client", "GET /x"),
        ("client.ts", "axios.patch('/x', body)", "client", "PATCH /x"),
        (
            "api.py",
            "@blueprint.route('/x', methods=['POST'])\ndef save(): pass",
            "server",
            "POST /x",
        ),
        (
            "api.py",
            "requests.request('DELETE', 'https://api.local/x?q=1')",
            "client",
            "DELETE /x",
        ),
        ("server.ts", "router.put('/x', put)", "server", "PUT /x"),
        ("service.java", '@PostMapping(value="/x")', "server", "POST /x"),
        ("service.go", 'http.HandleFunc("GET /x", handle)', "server", "GET /x"),
        (
            "client.go",
            'http.NewRequest("POST", "https://api.example.org/x", b)',
            "client",
            "POST /x",
        ),
        ("worker.py", '@bus.subscribe("orders.v1")', "subscriber", "orders.v1"),
        (
            "worker.ts",
            "consumer.subscribe({topic:'foo-bar.v1'})",
            "subscriber",
            "foo-bar.v1",
        ),
        (
            "service.ts",
            "producer.send({topic:'foo-bar.v1', messages: records})",
            "publisher",
            "foo-bar.v1",
        ),
        (
            "service.go",
            'bus.Publish(ctx, "orders.v1", value)',
            "publisher",
            "orders.v1",
        ),
        (
            "worker.java",
            '@KafkaListener(topics="orders.v1",groupId="g")',
            "subscriber",
            "orders.v1",
        ),
        (
            "client.java",
            "var stub = ShopGrpc.newBlockingStub(channel); stub.getItem(req);",
            "client",
            "Shop/GetItem",
        ),
        (
            "client.go",
            "client := pb.NewShopClient(conn)\nclient.GetItem(ctx, req)",
            "client",
            "Shop/GetItem",
        ),
    ],
)
def test_adapter_examples(path, text, role, key):
    [row] = extract_relations(path, text)
    assert (row["role"], row["key"]) == (role, key)


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("README.md", "fetch('/x')"),
        ("client.js", "fetch(`/items/${id}`)"),
        ("client.ts", "fetch('/x', opts)"),
        ("client.ts", "fetch('/x', {method: verb})"),
        ("client.ts", "fetch('/x', {[k]: 'POST'})"),
        ("client.ts", "fetch('/x', {['method']: verb})"),
        ("client.ts", "fetch('/x', {['method']: 'POST', method: 'GET'})"),
        ("client.ts", "fetch('/x', {method: 'POST', [k]: 'GET'})"),
        ("client.go", 'http.Get("/orders/" + suffix)'),
        ("api.py", 'topic = "refund"\npublish(topic, payload)'),
        ("api.py", 'publish("refund." + version, payload)'),
        ("api.py", 'publish(f"refund.{version}", payload)'),
        ("app.py", '# requests.post("/x")\nsample = """publish("refund", payload)"""'),
        (
            "test.ts",
            """// axios.get('/x')
/* app.get('/x', handler) */
const example = "fetch('/example')";""",
        ),
        ("client.js", "http.get('https://foo:bar@example.org/path')"),
        ("worker.py", "def issue_refund(): pass"),
        ("service.go", "stub.Refund(req)"),
    ],
)
def test_never_guess_dynamic_or_comment_calls(path, text):
    assert extract_relations(path, text) == []


@pytest.mark.parametrize(
    ("options", "key"),
    [
        ("{['method']: 'POST'}", "POST /x"),
        ("{['headers']: [], method: 'PUT'}", "PUT /x"),
        ("{['body']: {method: 'POST'}}", "GET /x"),
        ("{body: [{method: 'POST'}]}", "GET /x"),
    ],
)
def test_fetch_literal_computed_method_key(options, key):
    [row] = extract_relations("client.ts", f"fetch('/x', {options})")
    assert row["key"] == key


@pytest.mark.parametrize(
    ("call", "topic", "scope"),
    [
        ("publish([message], topic='order.new')", "order.new", ""),
        ("publish('order.new', [message], namespace='orders')", "order.new", "orders"),
    ],
)
def test_event_list_positional_arguments_preserve_relations(call, topic, scope):
    [row] = extract_relations("worker.py", call)
    assert (row["key"], row.get("scope", "")) == (topic, scope)


@pytest.mark.parametrize(
    ("call", "key"),
    [
        ("requests.get(url='https://api.example/orders')", "GET /orders"),
        ("httpx.post(json=data, url='https://api.example/orders')", "POST /orders"),
        ("self.client.put(url='https://api.example/orders', **opts)", "PUT /orders"),
        (
            "requests.request('PATCH', url='https://api.example/orders')",
            "PATCH /orders",
        ),
        (
            "requests.request(url='https://api.example/orders', method='DELETE')",
            "DELETE /orders",
        ),
    ],
)
def test_python_client_url_keyword(call, key):
    [row] = extract_relations("client.py", call)
    assert (row["role"], row["key"], row["scope"]) == ("client", key, "api.example")


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("client.py", "requests.get(url=endpoint)"),
        ("client.py", "requests.get(url='/orders/' + order_id)"),
        ("client.py", "requests.get(url=f'/orders/{order_id}')"),
        ("client.py", "requests.get('/orders', url='/refunds')"),
        ("client.py", "requests.get(*args, url='/orders')"),
        ("client.py", "requests.get(url='/orders', url='/refunds')"),
        ("client.py", "requests.get(params=dict(url='/orders'))"),
        ("client.py", "requests.request('GET', '/orders', url='/refunds')"),
        ("client.py", "requests.request(verb, url='/orders')"),
        ("app.py", "app.get(url='/orders')"),
        ("client.ts", "axios.get(url = '/orders')"),
    ],
)
def test_url_keyword_is_never_guessed(path, text):
    assert extract_relations(path, text) == []


@pytest.mark.parametrize("route", ["'/orders'", "path='/orders'", "rule='/orders'"])
def test_flask_literal_route_links_to_client(route):
    records = [
        *_rows("web", "orders.ts", "axios.post('/orders', data)"),
        *_rows("api", "orders.py", f"@app.route({route}, methods=['POST'])\ndef create(): pass"),
    ]
    assert (records[1]["key"], records[1]["symbol"]) == ("POST /orders", "create")
    [edge] = link_relations(records)
    assert (edge["source"], edge["target"]) == (0, 1)


@pytest.mark.parametrize(
    "route",
    [
        "rule=endpoint",
        "rule='/orders' + suffix",
        "rule=['/orders']",
        "'/orders', rule='/other'",
        "endpoint, rule='/orders'",
        "rule='/orders', path='/other'",
        "rule=endpoint, path='/other'",
        "rule='/orders', rule='/other'",
        "rule='/orders', **options",
    ],
)
def test_flask_route_rejects_dynamic_or_conflicting_rules(route):
    assert extract_relations("app.py", f"@app.route({route})\ndef create(): pass") == []


@pytest.mark.parametrize(
    ("path", "call", "method"),
    [
        ("client.go", 'http.NewRequest("", "https://example.org/orders", nil)', "GET"),
        ("client.go", 'http.NewRequestWithContext(ctx, "", "https://example.org/orders", nil)', "GET"),
        ("client.go", 'http.NewRequest("POST", "https://example.org/orders", nil)', "POST"),
        ("client.js", "axios({url:'https://example.org/orders'})", "GET"),
        ("client.js", "axios('https://example.org/orders')", "GET"),
        ("client.js", "axios.request({url:'https://example.org/orders'})", "GET"),
        ("client.ts", "axios.request({url:'https://example.org/orders', method: 'put'})", "PUT"),
        ("client.ts", "axios('https://example.org/orders', {params: {method: 'PUT'}})", "GET"),
        ("client.ts", "axios('https://example.org/orders', {method: 'patch'})", "PATCH"),
        ("client.ts", "axios({url:'https://example.org/orders', ['method']: 'DELETE'})", "DELETE"),
    ],
)
def test_http_constructor_defaults_and_explicit_verbs(path, call, method):
    [row] = extract_relations(path, call)
    assert (row["role"], row["key"], row["scope"]) == ("client", f"{method} /orders", "example.org")


@pytest.mark.parametrize(
    ("path", "call"),
    [
        ("client.go", 'http.NewRequest(method, "/orders", nil)'),
        ("client.go", 'http.NewRequestWithContext(ctx, "" + verb, "/orders", nil)'),
        ("client.go", 'http.NewRequest("", "/orders" + suffix, nil)'),
        ("client.ts", "axios(url)"),
        ("client.ts", "axios('/orders', options)"),
        ("client.ts", "axios('/orders', {url: '/other'})"),
        ("client.ts", "axios({url: '/orders', method})"),
        ("client.ts", "axios({url: '/orders', method: verb})"),
        ("client.ts", "axios({url: '/orders', method: 'POST', method: 'GET'})"),
        ("client.ts", "axios({url: '/orders', ...options})"),
        ("client.ts", "axios({url: '/orders', [key]: 'POST'})"),
        ("client.ts", "axios({url: '/orders', get method() { return 'POST' }})"),
        ("client.ts", "axios({url: '/orders'} || {})"),
        ("client.ts", "axios.request(options)"),
        ("client.ts", "axios.request({url: '/orders', method: verb})"),
        ("client.ts", "axios.request({url: '/orders', ...options})"),
        ("client.ts", "axios.request({url: '/orders'} && options || {})"),
        ("client.ts", "client.request({url: '/orders'})"),
    ],
)
def test_http_constructor_never_guesses_dynamic_options(path, call):
    assert extract_relations(path, call) == []


@pytest.mark.parametrize("field_name", ["parcel", "package"])
def test_proto_message_field_named_package_preserves_rpc_relations(field_name):
    proto = f"""syntax = "proto3";
package shipping.v1;

message TrackRequest {{
  string {field_name} = 1;
}}

message TrackResponse {{
  string status = 1;
}}

service Shipping {{
  rpc Track (TrackRequest) returns (TrackResponse);
}}
"""
    extracted = extract_relations("shipping.proto", proto)
    assert [(r["kind"], r["role"], r["key"], r["symbol"]) for r in extracted] == [
        ("rpc", "server", "shipping.v1.Shipping/Track", "shipping.v1.Shipping.Track"),
    ]
    records = [
        *_rows("cli", "main.py", "channel.unary_unary('/shipping.v1.Shipping/Track')"),
        *_rows("srv", "shipping.proto", proto),
    ]
    links = link_relations(records)
    assert [(e["source"], e["target"], e["confidence"]) for e in links] == [
        (0, 1, "matched"),
    ]
    assert [r["index"] for r in impact_relations(records, links, [1])] == [0]


def test_proto_message_field_named_package_without_file_package():
    proto = """syntax = "proto3";

message TrackRequest {
  string package = 1;
}

service Shipping {
  rpc Track (TrackRequest) returns (TrackResponse);
}
"""
    extracted = extract_relations("shipping.proto", proto)
    assert [(r["kind"], r["role"], r["key"], r["symbol"]) for r in extracted] == [
        ("rpc", "server", "Shipping/Track", "Shipping.Track"),
    ]


@pytest.mark.parametrize("package_first", [True, False])
def test_rpc_file_package_applies_to_services_in_either_order(package_first):
    package = "package shipping.v1;"
    body = """message Request { string package = 1; }
service Shipping { rpc Track(Request) returns (Response); }
message Response {}"""
    proto = f"{package}\n{body}" if package_first else f"{body}\n{package}"
    records = [
        *_rows("api", "shipping.proto", proto),
        *_rows("v1", "client.py", "channel.unary_unary('/shipping.v1.Shipping/Track')"),
        *_rows("v2", "client.py", "channel.unary_unary('/shipping.v2.Shipping/Track')"),
    ]
    assert records[0]["key"] == "shipping.v1.Shipping/Track"
    assert records[0]["symbol"] == "shipping.v1.Shipping.Track"
    [link], limited = scoped_links(records, [0])
    assert not limited
    assert (link["source"], link["target"], link["confidence"]) == (1, 0, "matched")


@pytest.mark.parametrize(
    "annotation",
    [
        "",
        ": pb.ShippingStub",
        ': "pb.ShippingStub"',
        ": Optional[pb.ShippingStub]",
        ": pb.ShippingStub | None",
        ': Annotated[\n        pb.ShippingStub,\n        "tracked",\n    ]',
        ': (\n        Annotated[pb.ShippingStub, tag(name="ship")]\n        | None\n    )',
    ],
)
def test_python_stub_binding_uses_constructor_and_respects_scope(annotation):
    source = f"""def ship():
    client{annotation} = pb.ShippingStub(channel)
    client.Track(request)
    client{annotation} = other
    client.AfterReassignment(request)

def unrelated(client):
    client.Track(request)
"""
    records = [
        *_rows("cli", "client.py", source),
        *_rows("api", "shipping.proto", "service Shipping { rpc Track(A) returns (B); }"),
    ]
    client, _ = records
    assert (client["role"], client["key"], client["line"]) == (
        "client", "Shipping/Track", 3 + annotation.count("\n")
    )
    assert (client["symbol"], client["owner"]) == ("ship", 1)
    [link] = link_relations(records)
    assert (link["source"], link["target"], link["confidence"]) == (0, 1, "candidate")


def test_bom_preserves_function_ownership_and_isolates_python_stubs():
    source = """def ship():
    client = pb.ShippingStub(channel)
    client.Track(req)
    requests.get('/orders')

def unrelated(client):
    client.Local(req)
"""
    rows = extract_relations("client.py", "\ufeff" + source)
    assert rows == extract_relations("client.py", source)
    assert [(row["key"], row["symbol"], row["owner"]) for row in rows] == [
        ("Shipping/Track", "ship", 1), ("GET /orders", "ship", 1)
    ]


def test_multiline_annotation_invalidates_only_the_reassigned_stub():
    source = """client = pb.ShippingStub(channel)
other = pb.ShopStub(channel)
client: Annotated[
    pb.ShippingStub,
    "tracked",
] = replacement
client.Local(req)
other.GetItem(req)
client: Optional[
    pb.ShippingStub
] = pb.ReturnsStub(channel)
client.Refund(req)
"""
    assert [row["key"] for row in extract_relations("client.py", source)] == [
        "Shop/GetItem", "Returns/Refund"
    ]


def test_python_stub_annotation_alone_never_binds_a_client():
    source = """client: pb.ShippingStub = other
client.Track(request)
client = pb.ShippingStub(channel)
client: "Other" = other
client.Track(request)
"""
    assert extract_relations("client.py", source) == []


def test_python_stub_bindings_ignore_keywords_defaults_and_comparisons():
    source = """def ship():
    client: Annotated[
        pb.ShippingStub, tag(client=True)
    ] = pb.ShippingStub(channel)
    log(client=other)
    other: Annotated[
        Local, tag(client=True)
    ] = replacement
    if client == expected:
        client.Track(req)
    log(client=pb.ShopStub(channel))
    client.Status(req)

def local(client=pb.ShopStub(channel)):
    client.Local(req)
"""
    rows = extract_relations("client.py", "\ufeff" + source.replace("\n", "\r\n"))
    assert [(r["key"], r["symbol"]) for r in rows] == [
        ("Shipping/Track", "ship"), ("Shipping/Status", "ship"),
    ]


def test_annotated_stub_attributes_do_not_alias_bare_names():
    source = """def ship(self, client):
    self.client: Optional[
        pb.ShippingStub
    ] = pb.ShippingStub(channel)
    client.Local(req)
    self.client.Track(req)
    self.client = other
    self.client.Local(req)
"""
    assert [r["key"] for r in extract_relations("client.py", source)] == ["Shipping/Track"]


def test_rpc_qualified_paths_prevent_collisions_and_disclose_declarations():
    records = [
        *_rows(
            "cli",
            "main.py",
            """channel.unary_unary('/shop.v2.Pay/Refund')
client = pb.PayStub(channel)
client.Refund(req)
""",
        ),
        *_rows(
            "v1",
            "pay.proto",
            """package shop.v1;
service Pay {
  rpc Refund (Request) returns (Response);
}""",
        ),
        *_rows(
            "v2",
            "pay.proto",
            """package shop.v2;
service Pay { rpc Refund (Request) returns (Response); }""",
        ),
        *_rows(
            "other",
            "other.proto",
            "service Exchange { rpc Refund (Request) returns (Response); }",
        ),
    ]
    links = link_relations(records)
    assert [(edge["source"], edge["target"], edge["confidence"]) for edge in links] == [
        (0, 3, "matched"),
        (1, 2, "ambiguous"),
        (1, 3, "ambiguous"),
    ]
    assert all("declaration" in link["reason"] for link in links)
    assert sorted(r["index"] for r in impact_relations(records, links, [3])) == [0, 1]


@pytest.fixture
def refund_services():
    return [
        row
        for version in ("v1", "v2")
        for row in _rows(
            version,
            "pay.proto",
            f"package billing.{version};\n"
            "service Pay { rpc Refund (Request) returns (Response); }",
        )
    ]


def test_scoped_rpc_impact_isolates_qualified_callers_by_package(refund_services):
    records = [
        *refund_services,
        *_rows("old", "use.py", "channel.unary_unary('/billing.v1.Pay/Refund')"),
        *_rows("new", "use.py", "channel.unary_unary('/billing.v2.Pay/Refund')"),
    ]
    assert [row["key"] for row in records] == [
        "billing.v1.Pay/Refund",
        "billing.v2.Pay/Refund",
        "billing.v1.Pay/Refund",
        "billing.v2.Pay/Refund",
    ]
    # Start at the v2 declaration, not at either caller.
    [edge], limited = scoped_links(records, [1])
    assert not limited
    assert (edge["source"], edge["target"], edge["confidence"]) == (3, 1, "matched")
    [impact] = impact_relations(records, [edge], [1])
    assert impact["index"] == 3
    assert "declaration only" in impact["reason"]
    assert "runtime" not in impact["reason"]


def test_scoped_rpc_impact_preserves_unqualified_ambiguity(refund_services):
    records = [
        *refund_services,
        *_rows("client", "use.py", "channel.unary_unary('/Pay/Refund')"),
    ]
    edges, limited = scoped_links(records, [1])
    assert not limited
    assert {(e["source"], e["target"], e["confidence"]) for e in edges} == {
        (2, 0, "ambiguous"),
        (2, 1, "ambiguous"),
    }
    assert all("declaration only" in edge["reason"] for edge in edges)
    [impact] = impact_relations(records, edges, [1])
    assert (impact["index"], impact["confidence"]) == (2, "ambiguous")


def test_http_and_event_scopes_and_no_secret_or_query_in_cached_keys(monkeypatch):
    monkeypatch.setenv("MY_PRIVATE_TOKEN", "sensitive-literal")
    assert extract_relations("file.ts", "fetch('/sensitive-literal')") == []
    records = [
        *_rows(
            "client", "main.py", 'httpx.get("https://a.example/x?access_token=discard")'
        ),
        *_rows("client", "routes.py", '@api.get("/x")\ndef get_x(): pass'),
        *_rows(
            "other", "main.py", '@api.get("https://b.example/x")\ndef get_x(): pass'
        ),
        *_rows("orders", "events.py", 'publish("paid", payload, namespace="orders")'),
        *_rows("other", "events.py", '@bus.subscribe("paid", namespace="reporting")'),
        *_rows("jobs", "events.py", '@bus.subscribe("paid", namespace="orders")'),
    ]
    assert "discard" not in json.dumps(records)
    assert records[0]["scope"] == "a.example"
    assert [
        (edge["source"], edge["target"], edge["confidence"])
        for edge in link_relations(records)
    ] == [(0, 1, "candidate"), (3, 5, "matched")]


def test_ambiguous_routes_are_all_retained():
    records = [
        *_rows("web", "client.ts", "fetch('/health')"),
        *_rows("api", "routes.py", "@router.get('/health')\ndef health(): pass"),
        *_rows("admin", "routes.py", "@router.get('/health')\ndef health(): pass"),
    ]
    links = link_relations(records)
    assert len(links) == 2
    assert all(link["confidence"] == "ambiguous" for link in links)


def test_impact_follows_reverse_callers_but_forward_events_with_cycle_cutoff():
    records = [
        *_rows("web", "main.ts", "axios.get('/pay')"),
        *_rows(
            "api",
            "main.py",
            """@app.get('/pay')
def pay():
    return requests.get('/tax')
""",
        ),
        *_rows(
            "tax",
            "main.py",
            """@app.get('/tax')
def calc():
    publish('tax.done', data)
""",
        ),
        *_rows(
            "jobs",
            "main.py",
            """@queue.subscribe('tax.done')
def job():
    publish('tax.done', data)
""",
        ),
    ]
    links = link_relations(records)
    assert impact_relations(records, links, [3], max_hops=0) == []
    assert {x["index"]: x["hops"] for x in impact_relations(records, links, [3])} == {
        2: 1,
        5: 1,
        0: 2,
    }
    assert {x["index"] for x in impact_relations(records, links, [3], max_hops=1)} == {
        2,
        5,
    }
    with pytest.raises(ValueError):
        impact_relations(records, links, [-1])


def test_owner_identity_handles_inline_js_and_distinct_same_named_handlers():
    records = [
        *_rows(
            "api",
            "routes.ts",
            """
router.post('/submit', async (req, res) => {
  bus.publish('orders.ready', req.body);
});
router.post('/confirm', confirm);
function confirm() {
  bus.publish('orders.confirmed', item);
}
""",
        ),
        *_rows(
            "jobs",
            "main.py",
            """
class New:
    @bus.subscribe('orders.ready')
    def run(self): pass
class Confirmed:
    @bus.subscribe('orders.confirmed')
    def run(self): pass
""",
        ),
    ]
    links = link_relations(records)
    assert records[0]["owner"] == records[1]["owner"]
    assert records[2]["owner"] == records[3]["owner"]
    assert records[4]["owner"] != records[5]["owner"]
    assert [r["index"] for r in impact_relations(records, links, [0])] == [4]
    assert [r["index"] for r in impact_relations(records, links, [2])] == [5]


@pytest.mark.parametrize(
    ("path", "text", "expected"),
    [
        (
            "api.py",
            """router = APIRouter(prefix='/v1')
@router.post('/shop')
def handler(): pass
""",
            ["POST /v1/shop"],
        ),
        (
            "api.py",
            """router = APIRouter(prefix='/v1')
@router.post(path='/shop')
def handler(): pass
""",
            ["POST /v1/shop"],
        ),
        (
            "api.py",
            """@app.route(path='/health', methods=['GET'])
def health(): pass
""",
            ["GET /health"],
        ),
        (
            "api.py",
            """router = APIRouter(prefix='/v1')
@router.post(path=dynamic_path)
def handler(): pass
""",
            [],
        ),
        (
            "api.py",
            """router = APIRouter(prefix=service_prefix)
@router.post('/shop')
def handler(): pass
""",
            [],
        ),
        (
            "api.py",
            """router = APIRouter()
@router.get('/shop')
def handler(): pass
""",
            ["GET /shop"],
        ),
        (
            "api.py",
            """router = APIRouter(prefix='')
@router.get('/shop')
def handler(): pass
""",
            ["GET /shop"],
        ),
        (
            "api.py",
            """router = APIRouter(prefix="", tags=['shop'])
@router.get('/shop')
def handler(): pass
""",
            ["GET /shop"],
        ),
        (
            "api.py",
            """router = APIRouter(prefix='/v1')
@router.get('/shop')
def handler(): pass
""",
            ["GET /v1/shop"],
        ),
        (
            "api.py",
            """router = APIRouter(prefix='', **options)
@router.get('/shop')
def handler(): pass
""",
            [],
        ),
        (
            "api.py",
            """router = APIRouter(prefix='' or service_prefix)
@router.get('/shop')
def handler(): pass
""",
            [],
        ),
        (
            "api.py",
            """router = APIRouter(prefix=None)
@router.get('/shop')
def handler(): pass
""",
            [],
        ),
        (
            "api.py",
            """router = APIRouter(prefix='/v1', meta=dict(prefix=''))
@router.get('/shop')
def handler(): pass
""",
            ["GET /v1/shop"],
        ),
        (
            "api.py",
            """router = APIRouter(prefix='', prefix='/v1')
@router.get('/shop')
def handler(): pass
""",
            [],
        ),
        (
            "api.py",
            """bp = Blueprint('shop', __name__, url_prefix='/v1')
@bp.route('/shop', methods=['POST'])
def handler(): pass
""",
            ["POST /v1/shop"],
        ),
        (
            "api.py",
            """bp = flask.Blueprint('shop', __name__, url_prefix='/v1/')
@bp.get('/shop')
def handler(): pass
""",
            ["GET /v1/shop"],
        ),
        (
            "api.py",
            """bp = Blueprint('shop', __name__)
@bp.route('/shop')
def handler(): pass
""",
            ["GET /shop"],
        ),
        (
            "api.py",
            """bp = Blueprint('shop', __name__, url_prefix=service_prefix)
@bp.route('/shop')
def handler(): pass
""",
            [],
        ),
        (
            "api.py",
            """bp = Blueprint('shop', __name__, url_prefix='')
@bp.route('/shop')
def handler(): pass
""",
            ["GET /shop"],
        ),
        (
            "api.py",
            """bp = Blueprint('shop', __name__, url_prefix="", template_folder='t')
@bp.route('/shop')
def handler(): pass
""",
            ["GET /shop"],
        ),
        (
            "api.py",
            """bp = Blueprint('shop', __name__, url_prefix=None)
@bp.route('/shop')
def handler(): pass
""",
            ["GET /shop"],
        ),
        (
            "api.py",
            """bp = Blueprint('shop', __name__, url_prefix=None or service_prefix)
@bp.route('/shop')
def handler(): pass
""",
            [],
        ),
        (
            "api.py",
            """bp = Blueprint('shop', __name__, url_prefix='', **options)
@bp.route('/shop')
def handler(): pass
""",
            [],
        ),
        (
            "api.java",
            """@RequestMapping("/v2")
class ShopController {
    @GetMapping("/shop")
    public Shop getShop() { }
}
""",
            ["GET /v2/shop"],
        ),
        (
            "api.java",
            """@RestController
@RequestMapping("/v2")
@RequiredArgsConstructor
@Tag(name = "Shops", description = "Shop API")
public class ShopController extends BaseController implements ShopApi {
    @GetMapping("/shop")
    public Shop getShop() { }
}
""",
            ["GET /v2/shop"],
        ),
        (
            "api.kt",
            """@RequestMapping("/v2")
class ShopController(private val service: ShopService) {
    @GetMapping("/shop")
    fun getShop() = service.get()
}
class HealthController {
    @GetMapping("/health")
    fun health() = "ok"
}
""",
            ["GET /v2/shop", "GET /health"],
        ),
        (
            "api.kt",
            """@RequestMapping("/v2")
class ShopController @Autowired constructor(
    private val service: ShopService,
    private val audit: AuditService,
) : BaseController(), ShopApi {
    @GetMapping("/shop")
    fun getShop() = service.get()
}
""",
            ["GET /v2/shop"],
        ),
        (
            # A dynamic class path hides its routes, whatever the header length.
            "api.kt",
            """@RequestMapping(Paths.SHOP)
class ShopController(private val service: ShopService) {
    @GetMapping("/shop")
    fun getShop() = service.get()
}
""",
            [],
        ),
        (
            # A handler mapping is not a class prefix for the class that follows.
            "api.kt",
            """class ShopController {
    @RequestMapping("/shop", method = [RequestMethod.GET])
    fun getShop() = service.get()
}
class HealthController {
    @GetMapping("/health")
    fun health() = "ok"
}
""",
            ["GET /health"],
        ),
        (
            "api.java",
            '@RequestMapping(path="/shop", method=RequestMethod.POST)',
            ["POST /shop"],
        ),
        (
            "api.java",
            """@RequestMapping("/orders")
class ShopController {
    @GetMapping(produces = "application/json")
    public List<Order> orders() { }
}
""",
            ["GET /orders"],
        ),
        (
            "api.java",
            """@RequestMapping("/orders/")
class ShopController {
    @GetMapping(produces = "application/json")
    public List<Order> orders() { }
}
""",
            ["GET /orders/"],
        ),
        (
            "api.java",
            """@RequestMapping("/")
class ShopController {
    @GetMapping(produces = "application/json")
    public List<Order> orders() { }
}
""",
            ["GET /"],
        ),
        (
            "api.java",
            """@RequestMapping("/orders")
class ShopController {
    @RequestMapping(method = RequestMethod.GET)
    public List<Order> orders() { }
}
""",
            ["GET /orders"],
        ),
        (
            "api.java",
            """@RequestMapping("/orders")
class ShopController {
    @GetMapping("/summary")
    public Order summary() { }
}
""",
            ["GET /orders/summary"],
        ),
        (
            "api.java",
            """@RequestMapping("/orders")
class ShopController {
    @GetMapping("/" + orderId)
    public Order order() { }
}
""",
            [],
        ),
        (
            "api.java",
            """@RequestMapping("/orders")
class ShopController {
    @RequestMapping(produces = "application/json")
    public List<Order> orders() { }
}
""",
            [],
        ),
        (
            "a.ts",
            """fetch('/x', {body: JSON.stringify({method: 'PUT'})});""",
            ["GET /x"],
        ),
        ("a.ts", "fetch('/x', {credentials:'include', ...opts})", []),
        ("a.ts", "@GrpcMethod('Store', 'GetItem')", ["Store/GetItem"]),
        (
            "a.go",
            'cc.Invoke(ctx, "/shop.Store/GetItem", in, out)',
            ["shop.Store/GetItem"],
        ),
        (
            "client.py",
            """def send():
    stub = pb.PayStub(channel)
    stub.Refund(request)
def unrelated(stub):
    stub.Refund(request)
""",
            ["Pay/Refund"],
        ),
    ],
)
def test_preserve_explicit_namespaces_and_scope(path, text, expected):
    assert [r["key"] for r in extract_relations(path, text)] == expected


def test_literal_contract_selecting_both_endpoints_still_reports_consumers():
    records = [
        *_rows("web", "web.ts", "axios.get('/items')"),
        *_rows("api", "main.py", "@app.get('/items')\ndef show(): pass"),
        *_rows("api", "events.py", "publish('event.v1', item)"),
        *_rows("worker", "main.py", "@bus.subscribe('event.v1')\ndef handle(): pass"),
    ]
    links = link_relations(records)
    assert [
        (r["via"], r["index"]) for r in impact_relations(records, links, [0, 1, 2, 3])
    ] == [(1, 0), (2, 3)]


@pytest.mark.parametrize(
    ("publisher", "compatible", "conflict"),
    [
        ("broker='blue'", "broker='blue'", "broker='green'"),
        ("namespace='orders'", "namespace='orders'", "namespace='other'"),
        (
            "broker='blue', namespace='orders'",
            "namespace='orders', broker='blue'",
            "namespace='orders', broker='green'",
        ),
        (
            "namespace='orders', broker='blue'",
            "broker='blue', namespace='orders'",
            "namespace='other', broker='blue'",
        ),
        (
            "cluster='prod', broker='blue'",
            "broker='blue', cluster='prod'",
            "cluster='demo', broker='blue'",
        ),
    ],
)
def test_event_scope_excludes_conflicts_in_both_directions(publisher, compatible, conflict):
    records = [
        *_rows("api", "send.py", f"publish('orders.new', item, {publisher})"),
        *_rows("jobs", "save.py", f"@bus.subscribe('orders.new', {compatible})"),
        *_rows("other", "save.py", f"@bus.subscribe('orders.new', {conflict})"),
    ]
    for seed in (0, 1):
        [edge], limited = scoped_links(records, [seed], max_hops=1)
        assert not limited
        assert (edge["source"], edge["target"], edge["confidence"]) == (0, 1, "matched")
    assert scoped_links(records, [2], max_hops=1) == ([], False)


@pytest.mark.parametrize(
    ("publisher", "consumer"),
    [
        ("broker='blue', namespace='orders'", "broker='blue'"),
        ("namespace='orders'", "namespace='orders', broker='blue'"),
        ("namespace='orders', broker=host", "namespace='orders', broker=host"),
        ("broker='blue'", "namespace='blue'"),
    ],
)
def test_partial_or_unknown_event_scope_is_only_a_candidate(publisher, consumer):
    records = [
        *_rows("api", "send.py", f"publish('orders.new', item, {publisher})"),
        *_rows("jobs", "save.py", f"@bus.subscribe('orders.new', {consumer})"),
    ]
    for seed in (0, 1):
        [edge], _ = scoped_links(records, [seed], max_hops=1)
        assert edge["confidence"] == "candidate"


def test_event_ambiguity_counts_distinguish_equal_values_in_different_fields():
    records = [
        *_rows("one", "send.py", "publish('orders.new', item, broker='blue')"),
        *_rows("two", "send.py", "publish('orders.new', item, namespace='blue')"),
        *_rows("jobs", "save.py", "subscribe('orders.new', broker='blue')"),
        *_rows("other", "save.py", "subscribe('orders.new', broker='green')"),
    ]
    edges, _ = scoped_links(records, [2], max_hops=1)
    assert [(e["source"], e["confidence"]) for e in edges] == [(0, "matched"), (1, "ambiguous")]


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("send.py", """bus.publish("orders.new", item, namespace="orders",
            cluster="prod", broker="blue", **{"retry": 3})"""),
        ("send.py", """bus.publish(topic="orders.new", **{"retry": 3},
            **{"namespace": "orders", "cluster": "prod", "broker": "blue"})"""),
        ("send.ts", """producer.send({topic: "orders.new", ...{retry: 3},
            namespace: "orders", cluster: "prod", broker: "blue", messages: records})"""),
        ("send.js", """bus.publish({...{topic: "orders.new", namespace: "orders"},
            cluster: "prod", ...{"broker": "blue"}, ...{}},)"""),
    ],
)
def test_static_event_options_retain_scope_and_exclude_other_brokers(path, source):
    records = [
        *_rows("api", path, source),
        *_rows("jobs", "save.py", "subscribe('orders.new', namespace='orders', cluster='prod', broker='blue')"),
        *_rows("other", "save.py", "subscribe('orders.new', namespace='orders', cluster='prod', broker='green')"),
    ]
    assert records[0]["scope"] == "namespace=orders, cluster=prod, broker=blue"
    [edge] = link_relations(records)
    assert (edge["source"], edge["target"], edge["confidence"]) == (0, 1, "matched")


@pytest.mark.parametrize("options", [
    "**opts", "**{key: 3}", "**{'retry': 3, **opts}", "**{'retry': 3} | opts",
    r"**{'br\x6fker': 'green'}",
])
def test_unknown_python_unpack_cannot_confirm_event_scope(options):
    source = f"publish('orders.new', item, broker='blue', {options})"
    [row] = extract_relations("send.py", source)
    assert row["broker"] == "" and "scope" not in row


@pytest.mark.parametrize("spread", [
    "...opts", "...{[key]: 3}", "...{retry: 3, ...opts}", "...{retry: 3} || opts",
    r"...{'br\u006fker': 'green'}", "...{get broker() { return value }}",
    "...{retry: 3}, get broker() { return value }", "...{retry: 3}, [key]: value",
])
def test_unknown_js_spread_cannot_confirm_event_topic(spread):
    source = f"producer.send({{topic: 'orders.new', broker: 'blue', {spread}}})"
    assert extract_relations("send.js", source) == []


@pytest.mark.parametrize(("path", "source"), [
    ("send.py", "publish('orders.new', broker='blue', **{'broker': 'green'})"),
    ("send.ts", "producer.send({topic: 'orders.new', ...{broker: 'blue'}, broker: 'green'})"),
])
def test_duplicate_unpacked_event_field_is_unknown(path, source):
    [row] = extract_relations(path, source)
    assert row["broker"] == "" and "scope" not in row


def test_unpacked_event_values_preserve_unknowns_and_broker_hygiene():
    source = "publish('orders.new', namespace='orders', **{'broker': host})"
    [row] = extract_relations("send.py", source)
    assert row["namespace"] == "orders" and row["broker"] == ""
    assert row["scope"] == "namespace=orders"
    unsafe = "producer.send({topic: 'orders.new', ...{broker: 'amqp://user:pass@broker'}})"
    assert extract_relations("send.js", unsafe) == []


def test_event_options_require_literal_fields_and_keep_subscription_owner():
    assert extract_relations("send.py", "publish({'topic': 'payload'})") == []
    assert extract_relations("send.js", "producer.send({topic:'a'} || {topic:'b'})") == []
    [row] = extract_relations("send.ts", "producer.send({topic:'orders', messages: data.items},)")
    assert row["key"] == "orders"
    [row] = extract_relations("send.py", "publish('orders', **{'broker': ['blue']})")
    assert row["broker"] == "" and "scope" not in row
    [row] = extract_relations("worker.py", """@bus.subscribe('orders',
    **{'broker': 'blue'})
def consume(event): pass
""")
    assert (row["symbol"], row["owner"], row["broker"]) == ("consume", 3, "blue")


def test_event_unpack_does_not_relax_http_extraction():
    assert extract_relations("client.ts", "fetch('/orders', {method: 'POST', ...{retry: 3}})") == []
    assert extract_relations("api.py", "@app.route('/orders', methods=['POST'], **{'retry': 3})") == []


def test_combined_event_scope_preserves_broker_url_hygiene():
    call = "publish('orders.new', item, namespace='orders', broker='amqp://{host}/v1?debug=true')"
    assert extract_relations("send.py", call.format(host="user:password@broker")) == []
    [row] = extract_relations("send.py", call.format(host="BLUE"))
    assert "amqp://blue/v1" in row["scope"]
    assert "debug" not in json.dumps(row)


def test_conflicting_brokers_never_create_a_cross_domain_link():
    records = [
        *_rows(
            "billing",
            "main.py",
            "bus.publish('settlement', x, broker='amqp://private/orders')",
        ),
        *_rows(
            "demo",
            "worker.py",
            "@queue.subscribe('settlement', broker='amqp://demo/orders')",
        ),
    ]
    assert link_relations(records) == []


@pytest.fixture
def refund_fanout_records():
    return [
        *_rows(
            "payments",
            "publish.py",
            "bus.publish('refund.approved', payload, broker='amqp://prod-broker/refunds')",
        ),
        *_rows(
            "ledger",
            "worker.py",
            "@queue.subscribe('refund.approved', broker='amqp://prod-broker/refunds')\n"
            "def record_refund(event): pass",
        ),
        *_rows(
            "notifier",
            "worker.py",
            "@queue.subscribe('refund.approved', broker='amqp://prod-broker/refunds')\n"
            "def notify_customer(event): pass",
        ),
        *_rows(
            "demo",
            "worker.py",
            "@queue.subscribe('refund.approved', broker='amqp://demo-broker/refunds')\n"
            "def preview_refund(event): pass",
        ),
        *_rows(
            "analytics",
            "worker.py",
            "@queue.subscribe('refund.approved.v2', broker='amqp://prod-broker/refunds')\n"
            "def track_v2_refund(event): pass",
        ),
    ]


def test_event_fanout_matches_same_broker_consumers_and_excludes_decoys(
    refund_fanout_records,
):
    edges, limited = scoped_links(refund_fanout_records, [0], max_hops=1)
    assert not limited
    assert [(e["source"], e["target"], e["kind"], e["confidence"]) for e in edges] == [
        (0, 1, "event", "ambiguous"),
        (0, 2, "event", "ambiguous"),
    ]
    assert all("2 possible targets" in e["reason"] for e in edges)
    impacted = impact_relations(refund_fanout_records, edges, [0])
    assert [refund_fanout_records[row["index"]]["repo"] for row in impacted] == [
        "ledger",
        "notifier",
    ]
    assert all(row["confidence"] == "ambiguous" for row in impacted)


def test_event_fanout_query_from_single_subscriber_retains_multi_target_ambiguity(
    refund_fanout_records,
):
    [edge], limited = scoped_links(refund_fanout_records, [1], max_hops=1)
    assert not limited
    assert (edge["source"], edge["target"], edge["confidence"]) == (0, 1, "ambiguous")
    assert "2 possible targets" in edge["reason"]
    assert impact_relations(refund_fanout_records, [edge], [1]) == []


@pytest.mark.parametrize(
    ("pub_code", "sub_code"),
    [
        (
            "bus.publish('refund.approved', payload, broker='amqp://prod-broker/refunds')",
            "@queue.subscribe('refund.approved')\ndef handle(event): pass",
        ),
        (
            "bus.publish('refund.approved', payload)",
            "@queue.subscribe('refund.approved')\ndef handle(event): pass",
        ),
    ],
)
def test_event_absent_broker_remains_candidate_and_rejects_credentials(
    pub_code, sub_code
):
    records = [
        *_rows("payments", "publish.py", pub_code),
        *_rows("ledger", "worker.py", sub_code),
    ]
    [edge], limited = scoped_links(records, [0], max_hops=1)
    assert not limited
    assert (edge["source"], edge["target"], edge["confidence"]) == (0, 1, "candidate")
    assert "broker" in edge["reason"]
    assert "unverified" in edge["reason"]
    assert "delivered" not in edge["reason"].lower()
    [impact] = impact_relations(records, [edge], [0])
    assert (impact["index"], impact["confidence"]) == (1, "candidate")

    credentialed = _rows(
        "payments",
        "secret.py",
        "bus.publish('refund.approved', payload, broker='amqp://user:secret-pass@prod-broker/refunds')",
    )
    assert credentialed == []
    assert "secret-pass" not in json.dumps(records + credentialed)


def test_request_object_options_and_explicit_stub_reassignment():
    [request] = extract_relations("a.js", "axios({ method: 'POST', url: '/v1/users' })")
    assert request["key"] == "POST /v1/users"
    assert not extract_relations(
        "a.py",
        """client = pb.ShopStub(channel)
client = user_object
client.DoNotLink(msg)
""",
    )


def test_identical_rpc_method_names_in_one_idl_do_not_merge_service_owners():
    records = [
        *_rows("source", "client.py", "channel.unary_unary('/v1.Shop/Get')"),
        *_rows("other", "client.py", "channel.unary_unary('/v1.Wallet/Get')"),
        *_rows(
            "api",
            "shop.proto",
            """
package v1;
service Shop { rpc Get(Request) returns (Response); }
service Wallet { rpc Get(Request) returns (Response); }
""",
        ),
    ]
    links = link_relations(records)
    assert [(edge["source"], edge["target"]) for edge in links] == [(0, 2), (1, 3)]
    assert [row["index"] for row in impact_relations(records, links, [2])] == [0]


def test_subscription_without_handler_is_not_bound_to_next_function():
    rows = _rows(
        "consumer",
        "app.py",
        """consumer.subscribe("item")
def unrelated():
    bus.publish("other")
""",
    )
    assert "owner" not in rows[0]
    assert rows[1]["symbol"] == "unrelated"


def test_scoped_links_expand_only_matching_owners_up_to_two_hops():
    records = [
        *_rows("web", "send.ts", "fetch('/x')"),
        *_rows(
            "api",
            "api.py",
            """@app.get('/x')
def start():
    publish('order', x)
def other():
    publish('unrelated', x)
""",
        ),
        *_rows(
            "jobs",
            "a.py",
            """@bus.subscribe('order')
def handle(x):
    publish('done', x)
""",
        ),
        *_rows("other", "b.py", "bus.subscribe('unrelated')"),
        *_rows("third", "c.py", "bus.subscribe('done')"),
    ]
    assert scoped_links(records, [], limit=1) == ([], False)
    assert scoped_links(records, [0], max_hops=0) == ([], False)
    assert scoped_links(records, [0], limit=0) == ([], True)
    first, limited = scoped_links(records, [0], max_hops=1, limit=1)
    assert not limited
    assert [(edge["source"], edge["target"]) for edge in first] == [(0, 1)]
    edges, limited = scoped_links(records, [0, 0], limit=2)
    assert not limited
    assert [(edge["source"], edge["target"]) for edge in edges] == [(0, 1), (2, 4)]
    assert scoped_links(records, [0], limit=1) == (first, True)
    assert len(scoped_links(records, [0], max_hops=3)[0]) == 3


def test_scoped_reverse_lookup_counts_unseen_candidates_and_excludes_same_file():
    records = [
        *_rows(
            "a",
            "api.py",
            """publish('ok', obj, namespace="x")
bus.subscribe('ok', namespace="x")
""",
        ),
        *_rows("b", "worker.py", 'bus.subscribe("ok", namespace="x")'),
        *_rows("c", "events.py", 'bus.subscribe("ok", namespace="x")'),
        *_rows("d", "service.py", 'bus.subscribe("ok", namespace="z")'),
    ]
    [edge], limited = scoped_links(records, [3], max_hops=1, limit=1)
    assert not limited
    assert (edge["source"], edge["target"]) == (0, 3)
    assert edge["confidence"] == "ambiguous"
    assert "2 possible targets" in edge["reason"]
    assert scoped_links(records, [3], limit=1) == ([edge], True)


def test_scoped_lookup_does_not_build_a_full_join(monkeypatch):
    from repobrain_engine.hub import context_relations as relations

    records = [
        {"repo": "noise", "path": f"{role}-{i}.py", "kind": "event", "key": "global", "role": role}
        for role in ("publisher", "subscriber")
        for i in range(1000)
    ]
    records += _rows("web", "client.ts", "fetch('/items')")
    records += _rows("api", "items.py", "@app.get('/items')\ndef items(): pass")
    calls = []
    original = relations._link

    def track(records, i, j, count):
        calls.append((i, j))
        return original(records, i, j, count)

    monkeypatch.setattr(relations, "_link", track)
    edges, limited = scoped_links(records, [2000])
    assert not limited
    assert calls == [(2000, 2001)]
    assert edges[0]["key"] == "GET /items"
    calls.clear()
    edges, limited = scoped_links(records, [2], limit=5)
    assert limited and len(calls) == len(edges) == 5
    assert all("1000 possible targets" in edge["reason"] for edge in edges)


@pytest.mark.parametrize(
    "seeds,hops,limit", [([-1], 1, 1), ([0], -1, 1), ([0], 1, -1), ([1], 1, 1)]
)
def test_scoped_bounds_are_validated(seeds, hops, limit):
    with pytest.raises(ValueError):
        scoped_links(
            _rows("a", "a.ts", "fetch('/a')"), seeds, max_hops=hops, limit=limit
        )


# Synthetic gateway rules. Line numbers matter: they are the routing evidence.
_GATEWAY_RULES = """\
# synthetic gateway rules: METHOD public-path -> service METHOD internal-path
POST /gateway/refund -> payments POST /internal/payment/refund
POST /gateway/dispute -> payments POST /internal/payment/dispute
POST /gateway/void -> payments POST /internal/payment/void
POST /gateway/void -> ledger POST /internal/payment/void
"""
_CLIENT = "export const refund = () => fetch('/gateway/refund', {method: 'POST'});"
_SERVER = '@app.post("/internal/payment/refund")\ndef refund(): pass\n'


def _rule_matches(key):
    """Return (line, service, internal key) for rules whose public side equals key."""
    found = []
    for number, line in enumerate(_GATEWAY_RULES.splitlines(), 1):
        public, arrow, internal = line.partition(" -> ")
        if arrow and public == key:
            service, target = internal.split(" ", 1)
            found.append((number, service, target))
    return found


def _routed_links(records):
    """Rewrite clients whose own key equals a rule's public side, then link in-service.

    Returns (links, rule_lines). Method and path come from each client's key, so a
    GET, suffix-only or unmapped client is skipped, as is one with conflicting rules.
    """
    links, rule_lines = [], []
    for i, row in enumerate(records):
        matches = _rule_matches(row["key"]) if row["role"] == "client" else []
        if len({(service, target) for _, service, target in matches}) != 1:
            continue
        number, service, target = matches[0]
        # Linking works on a subset, so map indexes back to the original records.
        kept = [i] + [
            j
            for j, other in enumerate(records)
            if other["role"] != "client" and other["repo"] == service
        ]
        scoped = [dict(row, key=target)] + [records[j] for j in kept[1:]]
        links += [
            dict(link, source=kept[link["source"]], target=kept[link["target"]])
            for link in link_relations(scoped)
        ]
        rule_lines.append(number)
    return links, rule_lines


@pytest.fixture
def gateway_records():
    return [
        *_rows("web", "src/refund.ts", _CLIENT),
        *_rows("payments", "src/api.py", _SERVER),
        *_rows("ledger", "src/api.py", _SERVER),
    ]


def test_raw_gateway_and_internal_paths_do_not_link(gateway_records):
    assert gateway_records[0]["key"] == "POST /gateway/refund"
    assert gateway_records[1]["key"] == "POST /internal/payment/refund"
    assert link_relations(gateway_records) == []


def test_unscoped_internal_path_is_ambiguous_across_services(gateway_records):
    rewritten = [dict(gateway_records[0], key="POST /internal/payment/refund")]
    links = link_relations([*rewritten, *gateway_records[1:]])
    assert {link["target"] for link in links} == {1, 2}
    assert {link["confidence"] for link in links} == {"ambiguous"}


def test_explicit_rule_selects_only_payments_and_keeps_both_locations(
    gateway_records,
):
    links, rule_lines = _routed_links(gateway_records)
    assert rule_lines == [2]  # POST /gateway/refund -> payments (line 2)
    assert len(links) == 1
    link = links[0]
    assert (link["source"], link["key"]) == (0, "POST /internal/payment/refund")
    # link_relations only sees the rewritten key; the routing proof is the rule line.
    assert (link["confidence"], link["reason"]) == (
        "candidate",
        "Same method and path; service routing unverified",
    )
    client, server = gateway_records[link["source"]], gateway_records[link["target"]]
    assert (client["repo"], client["path"], client["line"]) == (
        "web",
        "src/refund.ts",
        1,
    )
    assert (server["repo"], server["path"], server["line"]) == (
        "payments",
        "src/api.py",
        1,
    )


@pytest.mark.parametrize(
    "snippet",
    [
        "fetch('/gateway/refund')",  # GET: rule exists only for POST
        "fetch('/other/gateway/refund', {method: 'POST'})",  # suffix-only match
        "fetch('/gateway/unmapped', {method: 'POST'})",  # no rule
        "fetch('/gateway/void', {method: 'POST'})",  # conflicting rules
    ],
)
def test_unmatched_or_conflicting_client_produces_no_verified_route(
    gateway_records, snippet
):
    records = [*_rows("web", "src/c.ts", snippet), *gateway_records[1:]]
    assert records[0]["role"] == "client"
    assert _routed_links(records) == ([], [])


def test_conflicting_rules_are_the_reason_void_stays_unresolved():
    matches = _rule_matches("POST /gateway/void")
    assert [(line, service) for line, service, _ in matches] == [
        (4, "payments"),
        (5, "ledger"),
    ]


_WRAPPER = "const send = (url, init) => fetch(url, init);\n"
_SAVE = 'function save() { return send("/books", {method: "POST"}); }\n'


def test_fetch_wrapper_is_traced_when_fetch_is_not_overwritten():
    rows = extract_relations("a.ts", _WRAPPER + _SAVE)
    assert [r["key"] for r in rows if r["role"] == "client"] == ["POST /books"]


@pytest.mark.parametrize(
    "prelude",
    [
        "globalThis.fetch = mock;\n",
        "function* fetch(a, b) { yield a; }\n",
        "globalThis.fetch &&= mock;\n",
        "globalThis.fetch ||= mock;\n",
        "window.fetch ??= mock;\n",
        "globalThis[`fetch`] = mock;\n",
        "globalThis [ \"fetch\" ] ??= mock;\n",
        "self['fetch'] ||= mock;\n",
    ],
)
def test_fetch_wrapper_is_skipped_when_fetch_is_overwritten(prelude):
    assert extract_relations("a.ts", prelude + _WRAPPER + _SAVE) == []


@pytest.mark.parametrize(
    "prelude",
    [
        "if (globalThis.fetch === mock) {}\n",
        "const same = globalThis.fetch == mock;\n",
        "const same = globalThis[`fetch`] === mock;\n",
        "const ok = globalThis.fetch && mock;\n",
    ],
)
def test_fetch_comparisons_do_not_skip_the_wrapper(prelude):
    rows = extract_relations("a.ts", prelude + _WRAPPER + _SAVE)
    assert [r["key"] for r in rows if r["role"] == "client"] == ["POST /books"]


def _edge_pairs(edges):
    return {(edge["source"], edge["target"]) for edge in edges}


def _handler(row):
    return row["repo"], row["path"], row.get("owner") or row.get("symbol")


def _continuations(records, seeds, *, limit=512):
    """Return reached handlers with new third-hop edges, or None if capped."""
    prefix, prefix_limited = scoped_links(records, seeds, max_hops=2, limit=limit)
    extended, extended_limited = scoped_links(records, seeds, max_hops=3, limit=limit)
    if prefix_limited or extended_limited:
        return None
    prefix_pairs = _edge_pairs(prefix)
    reached = {_handler(records[i]) for pair in prefix_pairs for i in pair}
    return {
        _handler(records[i])
        for pair in _edge_pairs(extended) - prefix_pairs
        for i in pair
        if _handler(records[i]) in reached and _handler(records[i])[2]
    }


def _refund_chain(*, notification=True, cycle=False):
    def row(repo, owner, kind, role, key):
        return {"repo": repo, "path": "main.py", "owner": owner, "kind": kind, "role": role, "key": key}

    # The normalized relations model the existing web -> API -> worker fixture.
    records = [
        row("web", "submitRefund", "http", "client", "POST /refund"),
        row("api", "refund", "http", "server", "POST /refund"),
        row("api", "refund", "event", "publisher", "refund.approved"),
        row("worker", "credit", "event", "subscriber", "refund.approved"),
        row("worker", "credit", "event", "publisher", "credit.done"),
        row("worker", "unrelated", "event", "publisher", "other"),
        row("decoy", "other", "event", "subscriber", "other"),
    ]
    if cycle:
        # A second contract joins the already reached web and API handlers.
        records += [
            row("api", "refund", "event", "publisher", "refund.ack"),
            row("web", "submitRefund", "event", "subscriber", "refund.ack"),
        ]
    if notification:
        records.append(row("notifications", "notify", "event", "subscriber", "credit.done"))
    return records


@pytest.mark.parametrize("notification", [True, False])
def test_third_hop_boundary_vs_true_endpoint(notification):
    records = _refund_chain(notification=notification)
    first, first_limited = scoped_links(records, [0], max_hops=1)
    prefix, prefix_limited = scoped_links(records, [0], max_hops=2)
    extended, extended_limited = scoped_links(records, [0], max_hops=3)
    assert not (first_limited or prefix_limited or extended_limited)
    assert _edge_pairs(first) == {(0, 1)}
    assert _edge_pairs(prefix) == {(0, 1), (2, 3)}
    expected = {(0, 1), (2, 3), (4, 7)} if notification else {(0, 1), (2, 3)}
    assert _edge_pairs(extended) == expected
    assert _continuations(records, [0]) == (
        {("worker", "main.py", "credit")} if notification else set()
    )


def test_visited_cycle_and_unrelated_handler_are_not_continuations():
    records = _refund_chain(notification=False, cycle=True)
    prefix, limited = scoped_links(records, [0], max_hops=2)
    assert not limited
    assert _edge_pairs(prefix) == {(0, 1), (2, 3), (7, 8)}
    assert scoped_links(records, [0], max_hops=3) == (prefix, False)
    assert _continuations(records, [0]) == set()


@pytest.mark.parametrize("limit", [1, 2])
def test_edge_cap_leaves_continuation_unknown(limit):
    records = _refund_chain()
    prefix, prefix_limited = scoped_links(records, [0], max_hops=2, limit=limit)
    extended, extended_limited = scoped_links(records, [0], max_hops=3, limit=limit)
    assert len(prefix) == len(extended) == limit
    assert prefix_limited == (limit == 1)
    assert extended_limited
    assert _continuations(records, [0], limit=limit) is None


# A client created with a literal Axios baseURL. The call site only names "/refund".
_AXIOS_CLIENT = """\
import axios from "axios";

const api = axios.create({ baseURL: "%s" });

export function refund(body) {
    return api.post("/refund", body);
}
"""
_AXIOS_CREATE = re.compile(
    r"""\bconst\s+(\w+)\s*=\s*axios\.create\(\s*\{\s*baseURL\s*:\s*(["'])(/[^"'`$\\]*)\2\s*\}\s*\)"""
)
_AXIOS_CALL = re.compile(r"(?<![\w.$])(\w+)\.(?:get|post|put|patch|delete|head|options)\(")


def _axios_prefixes(text):
    """Map instance name to literal baseURL for `const NAME = axios.create({baseURL: "/..."})`.

    Only a path literal counts, and only when NAME is bound once in the file and
    never reassigned. A computed URL, a template string or a reassigned or
    shadowed client leaves the instance unresolved.
    """
    prefixes = {}
    for name, _, base in _AXIOS_CREATE.findall(text):
        if len(re.findall(rf"(?<![\w.$]){name}\s*=(?![=>])", text)) == 1:
            prefixes[name] = base
    return prefixes


def _with_axios_prefix(records, text):
    """Prefix client keys called on a resolved instance. Other rows are unchanged."""
    prefixes = _axios_prefixes(text)
    lines = text.splitlines()
    rows = []
    for row in records:
        call = _AXIOS_CALL.search(lines[row["line"] - 1])
        base = prefixes.get(call[1]) if call and row["role"] == "client" else None
        if base is not None and not row.get("scope"):
            method, path = row["key"].split(" ", 1)
            row = dict(row, key=f"{method} {base.rstrip('/')}/{path.lstrip('/')}")
        rows.append(row)
    return rows


def _axios_records(client_text):
    """The client, a decoy `/refund` service and the real `/v2/refund` service."""
    return [
        *_rows("web", "src/sdk.ts", client_text),
        *_rows("legacy", "src/api.py", '@app.post("/refund")\ndef refund(): pass\n'),
        *_rows("payments", "src/api.py", '@app.post("/v2/refund")\ndef refund(): pass\n'),
    ]


def test_raw_axios_call_keeps_only_its_literal_path():
    records = _axios_records(_AXIOS_CLIENT % "/v2")
    assert [(r["repo"], r["role"], r["key"]) for r in records] == [
        ("web", "client", "POST /refund"),
        ("legacy", "server", "POST /refund"),
        ("payments", "server", "POST /v2/refund"),
    ]


@pytest.mark.xfail(
    strict=True,
    reason="#195: the extractor ignores the Axios baseURL and links the /refund decoy",
)
def test_raw_axios_call_should_reach_the_prefixed_route():
    records = _axios_records(_AXIOS_CLIENT % "/v2")
    assert [records[link["target"]]["repo"] for link in link_relations(records)] == [
        "payments"
    ]


@pytest.mark.parametrize("base", ["/v2", "/v2/"])
def test_literal_base_url_maps_to_the_prefixed_route_and_keeps_call_site(base):
    text = _AXIOS_CLIENT % base
    records = _with_axios_prefix(_axios_records(text), text)
    [link] = link_relations(records)
    client, server = records[link["source"]], records[link["target"]]
    assert link["key"] == "POST /v2/refund"
    assert (client["repo"], client["path"], client["line"]) == ("web", "src/sdk.ts", 6)
    assert (server["repo"], server["key"]) == ("payments", "POST /v2/refund")


@pytest.mark.parametrize(
    "client_text",
    [
        # An unrelated instance does not inherit another instance's prefix.
        (
            'const api = axios.create({ baseURL: "/v2" });\n'
            "const client = axios.create();\n"
            'export const refund = () => client.post("/refund");\n'
        ),
        # Computed base URL.
        (
            "const api = axios.create({ baseURL: BASE });\n"
            'export const refund = () => api.post("/refund");\n'
        ),
        # Template literal.
        (
            "const api = axios.create({ baseURL: `/${version}` });\n"
            'export const refund = () => api.post("/refund");\n'
        ),
        # Reassigned client.
        (
            'let api = axios.create({ baseURL: "/v2" });\n'
            "api = axios.create();\n"
            'export const refund = () => api.post("/refund");\n'
        ),
        # Shadowed client.
        (
            'const api = axios.create({ baseURL: "/v2" });\n'
            "export function refund() {\n"
            "    const api = axios.create();\n"
            '    return api.post("/refund");\n'
            "}\n"
        ),
    ],
)
def test_unresolved_or_unrelated_instance_keeps_the_unprefixed_key(client_text):
    records = _with_axios_prefix(_axios_records(client_text), client_text)
    assert records[0]["role"] == "client"
    assert records[0]["key"] == "POST /refund"
    assert all(link["key"] != "POST /v2/refund" for link in link_relations(records))


def test_vue_script_is_excluded_before_lexing_unlike_equivalent_typescript(monkeypatch):
    from repobrain_engine.hub import context_extraction

    lex_calls = []
    real_lex = context_extraction._lex

    def tracked_lex(text, is_python):
        lex_calls.append(text)
        return real_lex(text, is_python)

    monkeypatch.setattr(context_extraction, "_lex", tracked_lex)

    vue_source = "<script setup>\nfetch('/items')\n</script>\n"
    ts_source = "fetch('/items')\n"

    assert extract_relations("src/Items.vue", vue_source) == []
    assert lex_calls == []

    ts_records = extract_relations("src/items.ts", ts_source)
    assert len(lex_calls) == 1
    assert [(r["kind"], r["role"], r["key"], r["line"]) for r in ts_records] == [
        ("http", "client", "GET /items", 1)
    ]


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("src/Items.vue", "<template><p>fetch('/items')</p></template>\n"),
        ("src/Items.vue", "<!-- fetch('/items') -->\n"),
        (
            "src/Items.vue",
            "<script setup>\n// fetch('/items')\n/* fetch('/items') */\n</script>\n",
        ),
        ("src/items.ts", "// fetch('/items')\n/* fetch('/items') */\n"),
        ("src/items.ts", 'const label = "fetch(\'/items\')";\n'),
    ],
)
def test_vue_and_typescript_template_text_and_comments_produce_no_relations(path, source):
    assert extract_relations(path, source) == []


@pytest.mark.parametrize("quote", ["'", '"'])
def test_context_index_reextracts_empty_apirouter_prefix_from_v15(tmp_path, quote):
    from repobrain_engine.hub import context_index

    source = (
        f"router = APIRouter(prefix={quote}{quote})\n"
        "@router.get('/shop')\n"
        "def handler(): pass\n"
    )
    (tmp_path / "api.py").write_text(source, encoding="utf-8")
    hashes = {"api.py": "unchanged"}
    previous = {
        "file_hashes": hashes,
        "context_index": {"version": 15, "records": {"api.py": []}},
    }
    rebuilt = context_index.build_context_index(tmp_path, hashes, previous)
    assert rebuilt["version"] > 15
    assert [r["key"] for r in rebuilt["records"]["api.py"]] == ["GET /shop"]
    assert rebuilt == context_index.build_context_index(tmp_path, hashes, None)
