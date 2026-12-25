from repobrain_engine.hub.context_knowledge import _score, _tokens
from repobrain_engine.hub.contracts import ModuleClaim


def score(symbol, task, statement="", anchors=()):
    claim = ModuleClaim(claim_id="example", claim_type="public_api", symbol=symbol, statement=statement)
    return _score(claim, task, _tokens(task), set(anchors))


def test_incidental_substring_does_not_outrank_the_matching_statement():
    task = "generate report"
    assert score("write_summary", task, "creates a report") > score("port", task, "binds sockets")
    assert score("port", "portable") == 0
    assert score("port", "report port: 8080") == score("port", "port: 8080") == 7


def test_literal_matching_preserves_symbols_anchors_and_chinese_phrases():
    assert score("write_summary", "call write_summary()") == 15
    assert score("port", "report", anchors={"port"}) == 100
    assert score("\u62a5\u544a", "\u751f\u6210\u62a5\u544a\u6587\u4ef6") == 5
