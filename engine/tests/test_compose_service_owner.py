"""Compose service names map to checkouts only through an exact build context."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.context_relations import extract_relations
from repobrain_engine.hub.project_scope import resolve_scope
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text


def _example():
    script = (
        Path(__file__).resolve().parents[2] / "docs/examples/compose_service_owner.py"
    )
    spec = importlib.util.spec_from_file_location("compose_service_owner", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CLIENT = '''import requests


def refund(order_id):
    return requests.post("http://payments:8080/refund", json={"id": order_id})
'''

SERVER = '''from app import app


@app.post("/refund")
def refund():
    return {"ok": True}
'''

COMPOSE = {
    "services": {
        "payments": {
            "build": {"context": "../services/billing-api"},
            "networks": {"default": {"aliases": ["accounts"]}},
        },
        "ledger": {
            "build": "../services/ledger",
            "networks": {"default": {"aliases": ["accounts"]}},
        },
        "cache": {"image": "redis:7"},
        "fraud": {"build": {"context": "../vendor/fraud"}},
        "worker": {"build": {"context": "../services/billing-api/worker"}},
    }
}


@pytest.fixture
def shop(tmp_path, commit_workspace):
    files = {
        "web": {"src/refund.py": CLIENT},
        "services/billing-api": {"src/server.py": SERVER, "worker/run.py": "x = 1\n"},
        "services/ledger": {"src/ledger.py": "BALANCE = 0\n"},
        "vendor/fraud": {"src/score.py": "SCORE = 0\n"},
    }
    for root, contents in files.items():
        for name, text in contents.items():
            atomic_write_text(tmp_path / root / name, text)
        commit_workspace(tmp_path / root)
    atomic_write_json(
        tmp_path / "project.json",
        {
            "project": "shop",
            "members": [
                {"id": "web", "root": "web"},
                {"id": "billing-api", "root": "services/billing-api"},
                {"id": "ledger", "root": "services/ledger"},
            ],
        },
    )
    atomic_write_json(tmp_path / "deploy" / "compose.json", COMPOSE)
    return tmp_path


def test_exact_build_context_resolves_payments_to_billing_api(shop):
    mod = _example()
    members = resolve_scope(shop, project=str(shop / "project.json"))
    rows = mod.map_services(COMPOSE, shop / "deploy", members)

    assert {name: row["repo"] for name, row in rows.items()} == {
        "cache": None,
        "fraud": None,
        "ledger": "ledger",
        "payments": "billing-api",
        "worker": None,
    }
    assert "image only" in rows["cache"]["reason"]
    assert "outside the project manifest" in rows["fraud"]["reason"]
    assert "inside a member" in rows["worker"]["reason"]
    # The fraud checkout exists on disk, but the manifest is the boundary.
    assert (shop / "vendor" / "fraud" / ".git").is_dir()
    assert "fraud" not in members

    client = extract_relations("src/refund.py", CLIENT)
    assert [(r["role"], r["key"], r.get("scope")) for r in client] == [
        ("client", "POST /refund", "payments:8080")
    ]
    owner = mod.owners_for_host(client[0]["scope"], COMPOSE, rows)
    assert owner == {
        "host": "payments",
        "repo": "billing-api",
        "services": ["payments"],
        "reason": "build context is the member root",
    }

    server_text = (members["billing-api"] / "src" / "server.py").read_text()
    server = extract_relations("src/server.py", server_text)
    assert [(r["role"], r["key"], r["line"]) for r in server] == [
        ("server", "POST /refund", 4)
    ]


def test_ambiguous_alias_and_unknown_host_stay_unresolved(shop):
    mod = _example()
    members = resolve_scope(shop, project=str(shop / "project.json"))
    rows = mod.map_services(COMPOSE, shop / "deploy", members)

    shared = mod.owners_for_host("accounts:9000", COMPOSE, rows)
    assert shared["repo"] is None
    assert shared["services"] == ["ledger", "payments"]
    assert "ambiguous" in shared["reason"]

    missing = mod.owners_for_host("billing-api", COMPOSE, rows)
    assert missing["repo"] is None and missing["services"] == []


def test_mapping_is_read_only(shop):
    mod = _example()
    members = resolve_scope(shop, project=str(shop / "project.json"))
    before = {
        key: run_git(["status", "--porcelain"], cwd=path).stdout
        for key, path in members.items()
    }
    mod.map_services(COMPOSE, shop / "deploy", members)
    after = {
        key: run_git(["status", "--porcelain"], cwd=path).stdout
        for key, path in members.items()
    }
    assert before == after == {"web": "", "billing-api": "", "ledger": ""}
    assert not any((path / ".repobrain").exists() for path in members.values())


def test_cli_prints_service_table(shop, capsys):
    mod = _example()
    assert (
        mod.main(
            [
                "--project",
                str(shop / "project.json"),
                "--compose",
                str(shop / "deploy" / "compose.json"),
                "--host",
                "payments:8080",
                "--host",
                "accounts:9000",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert (
        "| payments | billing-api | ../services/billing-api | "
        "build context is the member root |"
    ) in out
    assert "| fraud | unresolved | ../vendor/fraud |" in out
    assert '"host": "accounts", "repo": null' in out
    assert str(shop) not in out

def test_cli_escapes_table_delimiters_and_line_breaks(tmp_path, commit_workspace, capsys):
    mod = _example()
    for name in ("billing|api", "api\nv2"):
        atomic_write_text(tmp_path / name / "src" / "app.py", "x = 1\n")
        commit_workspace(tmp_path / name)
    atomic_write_json(
        tmp_path / "project.json",
        {
            "project": "shop",
            "members": [
                {"id": "billing", "root": "billing|api"},
                {"id": "api2", "root": "api\nv2"},
            ],
        },
    )
    compose = {
        "services": {
            "payments": {"build": {"context": "../billing|api"}},
            "api": {"build": {"context": "../api\nv2"}},
        }
    }
    atomic_write_json(tmp_path / "deploy" / "compose.json", compose)
    assert mod.main(
        [
            "--project",
            str(tmp_path / "project.json"),
            "--compose",
            str(tmp_path / "deploy" / "compose.json"),
        ]
    ) == 0
    lines = capsys.readouterr().out.splitlines()
    table = lines[:4]
    assert len(table) == 4
    assert table[0] == "| Service | Repository | Build context | Reason |"
    assert table[2] == "| api | api2 | ../api v2 | build context is the member root |"
    assert table[3] == (
        "| payments | billing | ../billing\\|api | build context is the member root |"
    )
