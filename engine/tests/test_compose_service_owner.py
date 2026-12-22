"""Compose service names map to checkouts only through an exact build context."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re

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


def test_cli_table_escapes_pipes_and_newlines(shop, capsys):
    mod = _example()
    funky = {
        "services": {
            "pay|ments": {"build": {"context": "./billing|api\nsecond line"}},
            "remote": {"build": {"context": "https://example.com/a|b\r\nc"}},
            "payments": {"build": {"context": "../services/billing-api"}},
        }
    }
    atomic_write_json(shop / "deploy" / "compose.json", funky)
    assert (
        mod.main(
            [
                "--project",
                str(shop / "project.json"),
                "--compose",
                str(shop / "deploy" / "compose.json"),
                "--host",
                "payments:8080",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    lines = out.splitlines()
    # Header + separator + exactly one physical line per service, then JSON.
    assert lines[0].startswith("| Service |")
    assert lines[1].startswith("| --- |")
    table = lines[2:5]
    assert len(table) == 3
    assert lines[5].startswith('{"host": "payments"')
    # Each data row keeps four cells when split on unescaped pipes.
    for line in table:
        cells = [c.strip() for c in re.split(r"(?<!\\)\|", line)]
        assert cells[0] == "" and cells[-1] == "" and len(cells) == 6
    # Sorted service order: payments, pay|ments, remote.
    assert "../services/billing-api" in table[0]
    assert "./billing\\|api second line" in table[1]
    assert "https://example.com/a\\|b c" in table[2]
    assert "pay\\|ments" in table[1]
    # Ownership and host JSON are unaffected by display escaping.
    rows = mod.map_services(
        funky, shop / "deploy", resolve_scope(shop, project=str(shop / "project.json"))
    )
    assert rows["pay|ments"]["context"] == "./billing|api\nsecond line"
    assert rows["payments"]["repo"] == "billing-api"
    owner = json.loads(lines[5])
    assert owner["repo"] == "billing-api" and owner["services"] == ["payments"]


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
