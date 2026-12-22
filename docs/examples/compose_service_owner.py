"""Map Compose service names to project checkouts without guessing.

A client may call ``http://payments:8080/refund`` while the code lives in a
repository called ``billing-api``. The host in that URL is a Compose service
name or network alias, not a repository id. This example resolves it only
through an exact ``build.context`` that equals a member root from a trusted
project manifest. Everything else is reported as unresolved with a reason.

The example is read-only. It does not run Docker, contact a network or walk
sibling directories. It reads the Compose model as JSON, which is valid
Compose syntax and is what ``docker compose config --format json`` prints::

    python docs/examples/compose_service_owner.py \\
        --project project.json --compose deploy/compose.json \\
        [--host payments ...]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys


def _context(build: object) -> str | None:
    if isinstance(build, str):
        return build
    if isinstance(build, dict) and isinstance(build.get("context"), str):
        return build["context"]
    return None


def _escape_cell(value: object) -> str:
    text = str(value).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return text.replace("|", "\\|").strip()


def _aliases(service: dict) -> set[str]:
    names = set()
    networks = service.get("networks")
    if isinstance(networks, dict):
        for options in networks.values():
            if isinstance(options, dict) and isinstance(options.get("aliases"), list):
                names.update(a for a in options["aliases"] if isinstance(a, str))
    return names


def map_services(
    compose: dict, compose_dir: Path, members: dict[str, Path]
) -> dict[str, dict]:
    """Return one row per Compose service.

    ``members`` is the result of ``resolve_scope``. A service is resolved only
    when its build context is exactly one member root. A context inside a
    member, outside every member, remote, or missing is left unresolved.
    """
    roots = {path.resolve(): key for key, path in members.items()}
    rows: dict[str, dict] = {}
    services = compose.get("services") if isinstance(compose, dict) else None
    if not isinstance(services, dict):
        raise ValueError("Compose model requires a 'services' object.")
    for name, service in sorted(services.items()):
        row = {"service": name, "repo": None, "context": None, "reason": ""}
        rows[name] = row
        if not isinstance(service, dict):
            row["reason"] = "service definition is not an object"
            continue
        context = _context(service.get("build")) if "build" in service else None
        if "build" not in service:
            row["reason"] = "image only; no build context in this project"
        elif context is None:
            row["reason"] = "build context is missing or not a literal path"
        elif "://" in context or context.startswith("git@"):
            row["context"] = context
            row["reason"] = "remote build context; not a local checkout"
        else:
            path = (compose_dir / context).resolve()
            row["context"] = context
            owner = roots.get(path)
            if owner is not None and not path.is_dir():
                row["reason"] = f"member {owner} is listed but its checkout is missing"
            elif owner is not None:
                row["repo"] = owner
                row["reason"] = "build context is the member root"
            elif any(path.is_relative_to(root) for root in roots):
                row["reason"] = "build context is inside a member, not its root"
            else:
                row["reason"] = "build context is outside the project manifest"
    return rows


def owners_for_host(host: str, compose: dict, rows: dict[str, dict]) -> dict:
    """Resolve a URL host (``payments`` or ``payments:8080``) to one repository."""
    name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    services = compose["services"]
    matches = sorted(
        key
        for key, service in services.items()
        if key == name or isinstance(service, dict) and name in _aliases(service)
    )
    if not matches:
        return {
            "host": name,
            "repo": None,
            "services": [],
            "reason": "no Compose service or alias",
        }
    if len(matches) > 1:
        return {
            "host": name,
            "repo": None,
            "services": matches,
            "reason": "ambiguous alias; several services answer to this name",
        }
    row = rows[matches[0]]
    return {
        "host": name,
        "repo": row["repo"],
        "services": matches,
        "reason": row["reason"],
    }


def main(argv: list[str] | None = None) -> int:
    summary = __doc__.splitlines()[0]
    parser = argparse.ArgumentParser(description=summary)
    parser.add_argument("--project", required=True, help="trusted project manifest")
    parser.add_argument("--compose", required=True, help="Compose model as JSON")
    parser.add_argument("--host", action="append", default=[])
    args = parser.parse_args(argv)

    from repobrain_engine.hub.project_scope import resolve_scope

    manifest = Path(args.project)
    compose_path = Path(args.compose)
    members = resolve_scope(manifest.parent, project=str(manifest))
    compose = json.loads(compose_path.read_text(encoding="utf-8"))
    rows = map_services(compose, compose_path.resolve().parent, members)
    print("| Service | Repository | Build context | Reason |")
    print("| --- | --- | --- | --- |")
    for row in rows.values():
        print(
            f"| {_escape_cell(row['service'])} | {_escape_cell(row['repo'] or 'unresolved')} | "
            f"{_escape_cell(row['context'] or '-')} | {_escape_cell(row['reason'])} |"
        )
    for host in args.host:
        print(json.dumps(owners_for_host(host, compose, rows)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
