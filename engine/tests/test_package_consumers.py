"""Exercise the declared-manifest package lookup on a temporary project."""

import json
import subprocess

import pytest

from repobrain_engine.hub.package_scope import find_package_consumers


def _write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture
def shop(tmp_path):
    """Build a project whose checkout names disagree with package names."""

    def _build(*, extra_producer=False, broken=False):
        members = {
            "payments-client": {
                "name": "payments-client",
                "dependencies": {"@shop/refunds": "^1.0.0", "@shop/refund-sdk": "2.0.0"},
            },
            # A repository named after the package that never declares it.
            "refunds": {"name": "refunds", "dependencies": {"left-pad": "1.0.0"}},
            "sdk": {"name": "@shop/refunds"},
            "tooling": {"name": "tooling", "devDependencies": {"@shop/refunds": "1.0.0"}},
            "similar": {"name": "similar", "dependencies": {"@shop/refunds2": "1.0.0"}},
        }
        if extra_producer:
            members["sdk-fork"] = {"name": "@shop/refunds"}
        for repo, payload in members.items():
            _write(tmp_path / repo / "package.json", payload)
        _write(
            tmp_path / "payments-client" / "README.md",
            "Install `@shop/refunds` from the private registry.\n",
        )
        _write(
            tmp_path / "payments-client" / "package-lock.json",
            {"packages": {"node_modules/@shop/refunds": {"version": "1.0.0"}}},
        )
        if broken:
            _write(tmp_path / "broken" / "package.json", "{not json")
            members["broken"] = {"name": "broken"}
        _write(
            tmp_path / ".repobrain" / "project.json",
            {
                "project": "shop",
                "members": [{"id": repo, "root": repo} for repo in members],
            },
        )
        return tmp_path

    return _build


def test_consumer_needs_an_exact_runtime_declaration(shop):
    doc = find_package_consumers(shop(), "@shop/refunds")
    assert doc["package"] == "@shop/refunds"
    assert doc["consumers"] == [
        {"repo": "payments-client", "manifest": "package.json", "section": "dependencies"}
    ]
    assert doc["producers"] == [{"repo": "sdk", "manifest": "package.json"}]
    assert doc["ambiguous"] == []
    assert doc["unreadable"] == []
    # A checkout named after the package, a README mention, a lockfile entry and
    # a look-alike name all stay out of the runtime bucket.
    assert "refunds" not in doc["scope"] or doc["consumers"][0]["repo"] == "payments-client"
    assert {row["repo"] for row in doc["consumers"]} == {"payments-client"}


def test_development_declarations_stay_separate(shop):
    doc = find_package_consumers(shop(), "@shop/refunds")
    assert doc["dev_consumers"] == [
        {"repo": "tooling", "manifest": "package.json", "section": "devDependencies"}
    ]
    assert {row["repo"] for row in doc["consumers"]} | {
        row["repo"] for row in doc["dev_consumers"]
    } == {"payments-client", "tooling"}


def test_two_producers_are_reported_as_ambiguous(shop):
    doc = find_package_consumers(shop(extra_producer=True), "@shop/refunds")
    assert doc["ambiguous"] == ["sdk", "sdk-fork"]
    assert doc["producers"] == [
        {"repo": "sdk", "manifest": "package.json"},
        {"repo": "sdk-fork", "manifest": "package.json"},
    ]


def test_repo_selection_limits_the_lookup(shop):
    doc = find_package_consumers(shop(), "@shop/refunds", repos=["tooling"])
    assert doc["scope"] == ["tooling"]
    assert doc["consumers"] == []
    assert [row["repo"] for row in doc["dev_consumers"]] == ["tooling"]
    with pytest.raises(ValueError, match="Unknown repository id"):
        find_package_consumers(shop(), "@shop/refunds", repos=["missing"])


def test_unreadable_manifest_is_reported_without_failing(shop):
    doc = find_package_consumers(shop(broken=True), "@shop/refunds")
    assert [row["repo"] for row in doc["unreadable"]] == ["broken"]
    assert doc["unreadable"][0]["manifest"] == "package.json"
    assert [row["repo"] for row in doc["consumers"]] == ["payments-client"]


def test_lookup_never_runs_a_command(shop, monkeypatch):
    def _fail(*args, **kwargs):
        raise AssertionError("the package lookup must not execute anything")

    monkeypatch.setattr(subprocess, "run", _fail)
    monkeypatch.setattr(subprocess, "check_output", _fail)
    monkeypatch.setattr(subprocess, "Popen", _fail)
    doc = find_package_consumers(shop(), "@shop/refunds")
    assert [row["repo"] for row in doc["consumers"]] == ["payments-client"]


@pytest.mark.parametrize("name", ["", "  ", "@shop/refunds ", None, 7])
def test_invalid_package_names_are_rejected(shop, name):
    with pytest.raises(ValueError, match="Package name"):
        find_package_consumers(shop(), name)
