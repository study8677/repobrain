"""Declaration-scoped freshness for Python living knowledge."""

import json

import pytest
from repobrain_engine.hub import living_anchors
from repobrain_engine.hub import living_knowledge as lk
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.storage import atomic_write_text

SOURCE = """from money import cents as convert

@audit("refund")
def refund(x: int = 1):
    return convert(x) + 20
"""
ANCHOR = {"file": "pay.py", "symbol": "refund", "line": 4}


def _record(root, source=SOURCE, anchor=ANCHOR, **options):
    atomic_write_text(root / "pay.py", source)
    return lk.record_pitfall(
        root, title="Refund rounding", symptom="Partial refund", prevention_rule="Round once",
        anchors=[anchor], **options,
    )


@pytest.mark.parametrize("source, lines", [
    (SOURCE + "\ndef helper():\n    return 2\n", (3, 5)),
    ("# 付款\n\n" + SOURCE, (5, 7)),
    ("from logging import debug\n" + SOURCE, (4, 6)),
    (SOURCE.replace("    return", "    # note\n    return"), (3, 6)),
    (SOURCE.replace("convert(x) + 20", "(convert( x )+20)"), (3, 5)),
    (SOURCE.replace('"refund"', "'refund'"), (3, 5)),
])
def test_benign_changes_relocate_only_the_view(tmp_path, source, lines):
    recorded = _record(tmp_path)
    store = tmp_path / ".repobrain/pitfalls.jsonl"
    before = store.read_bytes()
    path = tmp_path / "pay.py"
    atomic_write_text(path, source)
    view, = lk.load_pitfalls(tmp_path)
    anchor, = view["anchors"]
    assert view["is_fresh"] and not view["drift"]
    assert (anchor["line"], anchor["end_line"]) == lines
    span = anchor["declaration"]
    assert span["digest"] == recorded["anchors"][0]["declaration"]["digest"]
    assert path.read_bytes()[span["start_byte"]:span["end_byte"]].startswith(b"@audit")
    assert store.read_bytes() == before
    assert recorded["anchors"][0]["line"] == 3


@pytest.mark.parametrize("source", [
    SOURCE.replace("+ 20", "- 20"),
    SOURCE.replace("20", "21"),
    SOURCE.replace("int", "float"),
    SOURCE.replace("= 1", "= 2"),
    SOURCE.replace("@audit", "@notify"),
    SOURCE.replace('"refund"', '"charge"'),
    SOURCE.replace("from money", "from legacy"),
    SOURCE.replace("def refund", "async def refund"),
    SOURCE.replace("def refund", "def refund_new") + "# def refund(x):\n",
    "# refund\n",
    SOURCE + "\ndef refund(x): return x\n",
    SOURCE + "\ndef broken(:\n",
    SOURCE.rstrip() + "  # type: ignore\n",
])
def test_changed_deleted_ambiguous_or_unparseable_requires_review(tmp_path, source):
    _record(tmp_path)
    atomic_write_text(tmp_path / "pay.py", source)
    view, = lk.load_pitfalls(tmp_path)
    assert view["status"] == "needs_review" and view["is_drifted"]
    assert view["drift"][0]["reason"] == "changed"


def test_same_method_name_is_bound_to_its_owner(tmp_path):
    source = "class A:\n    def pay(self): return 1\nclass B:\n    def pay(self): return 2\n"
    anchor = {"file": "pay.py", "symbol": "pay"}
    with pytest.raises(ValueError, match="Ambiguous"):
        _record(tmp_path, source, anchor)
    record = _record(tmp_path, source, {**anchor, "line": 4})
    assert record["anchors"][0]["declaration"]["qualified_name"] == "B.pay"
    atomic_write_text(tmp_path / "pay.py", source.replace("return 1", "return 3"))
    assert lk.load_pitfalls(tmp_path)[0]["is_fresh"]
    atomic_write_text(tmp_path / "pay.py", source.replace("class B", "class C"))
    assert lk.load_pitfalls(tmp_path)[0]["is_drifted"]
    with pytest.raises(ValueError, match="deleted or renamed"):
        lk.rebaseline_anchors(tmp_path, record["id"], kind="pitfall")


def test_rebaseline_shifted_declaration_and_reject_duplicate(tmp_path):
    record = _record(tmp_path)
    path = tmp_path / "pay.py"
    changed = "\n\n" + SOURCE.replace("20", "21")
    atomic_write_text(path, changed)
    reviewed = lk.rebaseline_anchors(tmp_path, record["id"], kind="pitfall")
    assert reviewed["is_fresh"] and reviewed["anchors"][0]["line"] == 5
    assert reviewed["anchors"][0]["sha256"] == lk.file_sha256(path)
    atomic_write_text(path, changed + SOURCE)
    with pytest.raises(ValueError, match="Ambiguous"):
        lk.rebaseline_anchors(tmp_path, record["id"], kind="pitfall")


def test_hash_fast_path_and_one_parse_per_snapshot(tmp_path, monkeypatch):
    _record(tmp_path)
    lk.record_decision(tmp_path, decision="Round", rationale="Precision", anchors=[ANCHOR, "pay.py"])
    parse = living_anchors.ast.parse
    calls = []

    def counted(data, **kwargs):
        calls.append(data)
        return parse(data, **kwargs)

    monkeypatch.setattr(living_anchors.ast, "parse", counted)
    path = tmp_path / "pay.py"
    path.write_bytes(SOURCE.replace("\n", "\r\n").encode())
    pitfall = lk.query_living_knowledge(tmp_path)["pitfalls"][0]
    assert pitfall["is_fresh"]
    span = pitfall["anchors"][0]["declaration"]
    expected = SOURCE[SOURCE.index("@audit"):].rstrip().replace("\n", "\r\n").encode()
    assert path.read_bytes()[span["start_byte"]:span["end_byte"]] == expected
    assert not calls
    atomic_write_text(path, "# moved\n" + SOURCE)
    result = lk.query_living_knowledge(tmp_path)
    assert result["pitfalls"][0]["is_fresh"]
    assert len(result["decisions"][0]["drift"]) == 1  # file anchor only
    assert calls == [path.read_bytes()]


@pytest.mark.parametrize(("prefix", "declaration"), [
    (b"\xef\xbb\xbf", "def refund(): return '金额'".encode()),
    (b"\xef\xbb\xbf", b"@(\n    audit\n)\ndef refund(): return 1"),
    (b"# coding: latin-1\n", b"def refund(): return '\xe9'"),
])
def test_symbol_spans_slice_original_source_bytes(tmp_path, prefix, declaration):
    path = tmp_path / "pay.py"
    original = prefix + declaration + b"\n"
    path.write_bytes(original.replace(b"\n", b"\r\n"))
    lk.record_decision(tmp_path, decision="Round", rationale="Precision",
                       anchors=[{"file": "pay.py", "symbol": "refund"}])
    path.write_bytes(original)
    view, = lk.load_decisions(tmp_path)
    anchor, = view["anchors"]
    span = anchor["declaration"]
    assert view["is_fresh"]
    assert original[span["start_byte"]:span["end_byte"]] == declaration


def test_rechecking_relocated_view_returns_to_original_lines(tmp_path):
    recorded = _record(tmp_path)
    atomic_write_text(tmp_path / "pay.py", "# moved\n" + SOURCE)
    moved = lk.verify_record_freshness(tmp_path, recorded)
    atomic_write_text(tmp_path / "pay.py", SOURCE)
    restored = lk.verify_record_freshness(tmp_path, moved)
    assert restored["is_fresh"] and restored["anchors"] == recorded["anchors"]


def test_explicit_quote_outside_definition_keeps_full_file_validation(tmp_path):
    source = "class Request: pass\nctx = register(Request)\n"
    record = _record(tmp_path, source, {
        "file": "pay.py", "line": 1, "end_line": 2, "symbol": "Request", "quote": "register(Request)",
    })
    anchor, = record["anchors"]
    assert "declaration" not in anchor and anchor["end_line"] == 2
    atomic_write_text(tmp_path / "pay.py", source.replace("register", "reset"))
    assert lk.load_pitfalls(tmp_path)[0]["is_drifted"]


def test_relocated_symbol_must_still_contain_explicit_quote(tmp_path):
    source = "def refund():\n    # round once\n    return 1\n"
    _record(tmp_path, source, {"file": "pay.py", "symbol": "refund", "quote": "round once"})
    atomic_write_text(tmp_path / "pay.py", "# moved\n" + source)
    assert lk.load_pitfalls(tmp_path)[0]["is_fresh"]
    atomic_write_text(tmp_path / "pay.py", source.replace("round once", "round twice"))
    assert lk.load_pitfalls(tmp_path)[0]["is_drifted"]


def test_index_snapshot_independent_of_dirty_tree(tmp_path, commit_workspace):
    record = _record(tmp_path)
    commit_workspace(tmp_path)
    path = tmp_path / "pay.py"
    atomic_write_text(path, "# staged\n" + SOURCE)
    assert run_git(["add", "pay.py"], cwd=tmp_path).returncode == 0
    atomic_write_text(path, SOURCE.replace("20", "0"))
    snapshot = run_git(["show", ":pay.py"], cwd=tmp_path, binary=True)
    assert snapshot.returncode == 0
    staged = lk.verify_record_freshness(
        tmp_path, record, _sources={"pay.py": living_anchors.AnchorSource(snapshot.stdout)}
    )
    assert staged["is_fresh"] and staged["anchors"][0]["line"] == 4
    assert lk.verify_record_freshness(tmp_path, record)["is_drifted"]


def test_legacy_parser_mismatch_and_manual_review_stay_conservative(tmp_path):
    record = _record(tmp_path)
    atomic_write_text(tmp_path / "pay.py", "# moved\n" + SOURCE)
    assert lk.verify_record_freshness(tmp_path, {**record, "base_status": "needs_review"})["is_drifted"]
    assert lk.verify_record_freshness(tmp_path, {**record, "expires_at": "2000-01-01"})["status"] == "expired"
    anchor = record["anchors"][0]
    anchor["declaration"]["parser"] = "older"
    assert lk.verify_record_freshness(tmp_path, record)["is_drifted"]
    del anchor["declaration"]
    assert lk.verify_record_freshness(tmp_path, record)["is_drifted"]


def test_invalid_declaration_metadata_is_rejected(tmp_path):
    _record(tmp_path)
    store = tmp_path / ".repobrain/pitfalls.jsonl"
    raw = json.loads(store.read_text(encoding="utf-8"))
    raw["anchors"][0]["declaration"]["digest"] = "invalid"
    atomic_write_text(store, json.dumps(raw) + "\n")
    with pytest.raises(lk.LivingKnowledgeError, match="digest"):
        lk.load_pitfalls(tmp_path)


@pytest.mark.parametrize("anchor", [
    "pay.py", {"file": "pay.py", "quote": "return convert(x)"},
    {"file": "pay.ts", "symbol": "refund"},
])
def test_ordinary_and_non_python_anchors_remain_file_scoped(tmp_path, anchor):
    atomic_write_text(tmp_path / "pay.ts", "function refund() {}\n")
    _record(tmp_path, anchor=anchor)
    atomic_write_text(tmp_path / "pay.py", SOURCE + "# extra\n")
    atomic_write_text(tmp_path / "pay.ts", "function refund() {}\n// extra\n")
    view, = lk.load_pitfalls(tmp_path)
    assert "declaration" not in view["anchors"][0]
    assert view["is_drifted"]


@pytest.mark.parametrize("symbol", ["Billing", "Billing.pay"])
def test_class_and_qualified_async_method_anchors(tmp_path, symbol):
    source = "class Billing:\n    async def pay(self):\n        return 3\n"
    _record(tmp_path, source, {"file": "pay.py", "symbol": symbol})
    path = tmp_path / "pay.py"
    atomic_write_text(path, "class Other:\n    def pay(self): pass\n" + source)
    assert lk.load_pitfalls(tmp_path)[0]["is_fresh"]
    atomic_write_text(path, source + "\nclass Billing: pass\n")
    assert lk.load_pitfalls(tmp_path)[0]["is_drifted"]
    atomic_write_text(path, source.replace("return 3", "return 0"))
    assert lk.load_pitfalls(tmp_path)[0]["is_drifted"]


def test_comment_or_longer_name_cannot_establish_a_symbol_anchor(tmp_path):
    with pytest.raises(ValueError, match="symbol"):
        _record(tmp_path, "# refund\ndef refund_all(): pass\n", {"file": "pay.py", "symbol": "refund"})
