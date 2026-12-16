"""Find current callers of HTTP contracts recovered from a committed Git diff."""

from pathlib import Path

from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.context_pipeline import query_context
from repobrain_engine.hub.context_relations import extract_relations
from repobrain_engine.hub.incremental import build_change_set, get_head_sha
from repobrain_engine.hub.storage import atomic_write_text


def _server_routes(path: str, source: str) -> set[str]:
    return {
        row["key"]
        for row in extract_relations(path, source)
        if row["kind"] == "http" and row["role"] == "server"
    }


def test_find_callers_for_routes_removed_since_base(tmp_path: Path, commit_workspace):
    api = tmp_path / "api"
    web = tmp_path / "web"
    atomic_write_text(api / "refund.py", "@app.post('/v2/refund')\ndef refund(): pass\n")
    atomic_write_text(api / "credit.py", "@app.post('/v2/credit')\ndef credit(): pass\n")
    atomic_write_text(api / "health.py", "@app.get('/health')\ndef health(): pass\n")
    base = commit_workspace(api)

    (api / "refund.py").unlink()
    atomic_write_text(api / "credit.py", "@app.post('/v3/credit')\ndef credit(): pass\n")
    (api / "health.py").rename(api / "status.py")
    run_git(["add", "--all"], cwd=api).check_returncode()
    run_git(
        ["commit", "-qm", "delete refund, move credit and rename health"], cwd=api
    ).check_returncode()
    head = get_head_sha(api)

    atomic_write_text(web / "refund.ts", "\nfetch('/v2/refund', {method: 'POST'});\n")
    atomic_write_text(web / "credit.ts", "\nfetch('/v2/credit', {method: 'POST'});\n")
    atomic_write_text(
        web / "refund_preview.ts", "\nfetch('/v2/refund', {method: 'GET'});\n"
    )
    commit_workspace(web)

    changes = build_change_set(api, base, head)
    assert {(c.change_type, c.old_path, c.path) for c in changes} == {
        ("deleted", None, "refund.py"),
        ("modified", None, "credit.py"),
        ("renamed", "health.py", "status.py"),
    }
    removed = set()
    routes_at_head = {}
    for change in changes:
        old_path = change.old_path or change.path
        historical = run_git(["show", f"{base}:{old_path}"], cwd=api)
        historical.check_returncode()
        before = _server_routes(old_path, historical.stdout)
        current = api / change.path
        if change.change_type == "deleted":
            assert not current.exists()
            after = set()
        else:
            after = _server_routes(change.path, current.read_text(encoding="utf-8"))
        if change.change_type == "renamed":
            assert before == after
        routes_at_head[change.path] = after
        removed.update(before - after)
    assert routes_at_head == {
        "refund.py": set(),
        "credit.py": {"POST /v3/credit"},
        "status.py": {"GET /health"},
    }
    assert removed == {"POST /v2/refund", "POST /v2/credit"}

    callers = {
        "POST /v2/refund": ("refund.ts", "fetch('/v2/refund', {method: 'POST'});"),
        "POST /v2/credit": ("credit.ts", "fetch('/v2/credit', {method: 'POST'});"),
    }
    for key in sorted(removed):
        doc = query_context([api, web], anchors=[key], impact=True)
        assert not doc["partial"]
        (row,) = doc["evidence"]
        path, text = callers[key]
        assert (row["repo"], row["path"], row["lines"], row["text"]) == (
            "web",
            path,
            [2, 2],
            text,
        )
        assert (row["kind"], row["contract"]) == ("client", key)
        assert row["gap"]
        assert doc["links"] == doc["impact"] == []

    # The same-path GET is present in the current source and independently searchable.
    control = query_context([api, web], anchors=["GET /v2/refund"])
    (row,) = control["evidence"]
    assert (row["repo"], row["path"], row["lines"], row["contract"]) == (
        "web",
        "refund_preview.ts",
        [2, 2],
        "GET /v2/refund",
    )

    assert get_head_sha(api) == head
    status = run_git(["status", "--porcelain"], cwd=api)
    status.check_returncode()
    assert not status.stdout
