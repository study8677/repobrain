"""Measure the same refund context query across growing local projects."""

from __future__ import annotations

import argparse
import json
import platform
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from repobrain_engine.hub._utils import redact_secrets, run_git
from repobrain_engine.hub.context_pipeline import query_context
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text

SIZES = (3, 20, 40, 100)
BUDGETS = (32_000, 6_000)
ANCHOR = "submitRefund"
REFUND_FILES = {
    "web": (
        "entry.ts",
        "export function submitRefund() {\n"
        " return fetch('/v2/refund', {method:'POST'});\n}\n",
    ),
    "api": (
        "main.py",
        "@app.post('/v2/refund')\ndef issue_refund():\n"
        "    publish('refund.approved.v2', order)\n",
    ),
    "worker": (
        "main.py",
        "@bus.subscribe('refund.approved.v2')\ndef credit():\n"
        "    gateway.credit(order)\n",
    ),
}
EXPECTED_LINKS = {
    ("http", "POST /v2/refund", ("web", "entry.ts", "client"), ("api", "main.py", "server")),
    (
        "event",
        "refund.approved.v2",
        ("api", "main.py", "publisher"),
        ("worker", "main.py", "subscriber"),
    ),
}
OMITTED_FIELDS = ("omitted", "omitted_links", "omitted_impact")


def checkout(root: Path, filename: str, source: str) -> None:
    atomic_write_text(root / filename, source)
    for args in (
        ["init", "-q", "--template="],
        ["add", "-f", "--", filename],
        [
            "-c", "user.name=Benchmark", "-c", "user.email=benchmark@example.invalid",
            "-c", "commit.gpgSign=false", "-c", "core.hooksPath=.git/hooks",
            "commit", "-qm", "fixture baseline",
        ],
    ):
        result = run_git(args, cwd=root)
        if result.returncode:
            detail = redact_secrets(result.stderr.strip())
            raise RuntimeError(f"Git fixture setup failed for {root.name}: {detail}")


def _size(doc: dict, budget: int) -> int:
    size = len(json.dumps(doc, ensure_ascii=False, separators=(",", ":")))
    if size > budget:
        raise RuntimeError(f"Response has {size} characters and exceeds budget {budget}.")
    return size


def _states(doc: dict, *, dirty: str | None, missing: str | None) -> dict[str, dict]:
    states = {}
    for row in doc["repos"]:
        name = row["id"]
        if name in states:
            raise RuntimeError("Duplicate repository on a single page.")
        if name == missing:
            if row["state"] != "unavailable" or not row.get("error"):
                raise RuntimeError("Missing checkout did not retain an explicit error.")
        elif row["state"] != "source_only" or row["dirty"] != (name == dirty):
            raise RuntimeError("Unexpected source-only checkout state.")
        states[name] = row
    return states


def _check_counts(doc: dict, selected: int, missing: str | None) -> None:
    coverage = doc["coverage"]
    if (
        coverage["selected"] != selected
        or coverage["inspected"] != selected - int(missing is not None)
        or coverage["omitted_repos"] != selected - len(doc["repos"])
        or doc["partial"] != bool(missing)
    ):
        raise RuntimeError("Repository coverage counts are incorrect.")


def verify_pages(
    workspace: Path, request: dict, first: dict, names: list[str], *,
    dirty: str | None = None, missing: str | None = None,
) -> int:
    """Follow the complete repository inventory outside the timed query."""
    initial = _states(first, dirty=dirty, missing=missing)
    cursor = first.get("continuations", {}).get("repos")
    states = {} if cursor else initial
    visited = set()
    while cursor:
        if cursor in visited or len(visited) >= len(names):
            raise RuntimeError("Invalid or repeated repository cursor.")
        visited.add(cursor)
        page = query_context(workspace, **request, cursor=cursor)
        if page.get("schema") != request["schema"] or page.get("page") != "repos":
            raise RuntimeError(
                f"Continuation page must declare schema={request['schema']!r} and page='repos' "
                f"(got schema={page.get('schema')!r}, page={page.get('page')!r})."
            )
        _size(page, request["budget"])
        _check_counts(page, len(names), missing)
        rows = _states(page, dirty=dirty, missing=missing)
        if not rows or rows.keys() & states.keys():
            raise RuntimeError("Empty or overlapping repository pages.")
        states.update(rows)
        cursor = page.get("continuations", {}).get("repos")
    if states.keys() != set(names) or any(states.get(k) != v for k, v in initial.items()):
        raise RuntimeError("Repository pages are incomplete or disagree with the first response.")
    return len(visited)


def summarize(
    doc: dict, expected_repos: list[str], budget: int, *, schema: str = "context.v1",
    dirty: str | None = None, missing: str | None = None,
) -> str:
    states = _states(doc, dirty=dirty, missing=missing)
    if doc["schema"] != schema or doc["partial"] != bool(missing):
        raise RuntimeError("Unexpected evidence schema or partial coverage.")
    if schema == "context.v2":
        _check_counts(doc, len(expected_repos), missing)
        required = {r["repo"] for r in doc["evidence"]} | {x for x in (dirty, missing) if x}
        if not required <= states.keys() <= set(expected_repos):
            raise RuntimeError("Missing cited or exceptional repository in the first response.")
    elif states.keys() != set(expected_repos):
        raise RuntimeError("Query did not cover the requested repositories.")

    evidence = doc["evidence"]
    allowed_files = {(repo, filename) for repo, (filename, _) in REFUND_FILES.items()}
    if any((row["repo"], row["path"]) not in allowed_files for row in evidence):
        raise RuntimeError("Query returned unrelated evidence.")

    links = set()
    for link in doc["links"]:
        if any(type(i) is not int or not 0 <= i < len(evidence) for i in (link["source"], link["target"])):
            raise RuntimeError("Link refers to missing evidence.")
        source = evidence[link["source"]]
        target = evidence[link["target"]]
        links.add((
            link["kind"],
            link["key"],
            (source["repo"], source["path"], source["kind"]),
            (target["repo"], target["path"], target["kind"]),
        ))
    omitted = tuple(doc[field] for field in OMITTED_FIELDS)
    if (links - EXPECTED_LINKS or len(links) != len(doc["links"])
            or len(links) + doc["omitted_links"] != len(EXPECTED_LINKS)):
        raise RuntimeError("Query returned incorrect refund links or omission counts.")
    if (budget == 32_000 or schema == "context.v2") and (
        any(omitted) or doc["link_limit_reached"] or doc["matches"] != len(evidence)
        or links != EXPECTED_LINKS
    ):
        raise RuntimeError(f"The {budget:,}-character query did not return the complete refund trace.")

    size = _size(doc, budget)
    return f"{size} / {','.join(map(str, omitted))}"


def _request(repos: list[str] | None, budget: int, schema: str) -> dict:
    files = [f"{repo}:{filename}" for repo, (filename, _) in REFUND_FILES.items()]
    request = dict(anchors=[ANCHOR], files=files, repos=repos, budget=budget)
    if schema == "context.v2":
        request["schema"] = schema
    return request


def measure(
    workspace: Path, members: list[str], repos: list[str] | None, budget: int, repeats: int,
    schema: str = "context.v1",
) -> str:
    request = _request(repos, budget, schema)
    elapsed_ms = []
    summaries = set()
    for _ in range(repeats):
        start = perf_counter()
        try:
            doc = query_context(workspace, **request)
        except ValueError as exc:
            elapsed_ms.append((perf_counter() - start) * 1_000)
            if (schema != "context.v1" or budget != 6_000
                    or not str(exc).startswith("Budget too small for repository status")):
                raise
            summaries.add(f"n/a / n/a ({exc})")
        else:
            elapsed_ms.append((perf_counter() - start) * 1_000)
            summaries.add(summarize(doc, repos or members, budget, schema=schema))
    if len(summaries) != 1:
        raise RuntimeError("Repeated queries produced different results.")
    result = f"{median(elapsed_ms):.1f} / {summaries.pop()}"
    if schema == "context.v2":
        result += f" / {verify_pages(workspace, request, doc, repos or members)}"
    return result


def verify_partial(workspace: Path, members: list[str]) -> None:
    """After timing, require an uncommitted member and an unavailable one to remain visible."""
    dirty, missing = members[-1], "missing"
    atomic_write_text(workspace / dirty / "pending.py", "pending = True\n")
    names = [*members, missing]
    manifest = workspace / ".repobrain" / "partial.json"
    atomic_write_json(
        manifest, {"project": "shop", "members": [{"id": n, "root": n} for n in names]},
    )
    for budget in BUDGETS:
        request = _request(None, budget, "context.v2")
        request["project"] = str(manifest)
        doc = query_context(workspace, **request)
        summarize(doc, names, budget, schema="context.v2", dirty=dirty, missing=missing)
        verify_pages(workspace, request, doc, names, dirty=dirty, missing=missing)
    print("\nChecked partial coverage with dirty and unavailable members at both budgets.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schema", choices=("context.v1", "context.v2"), default="context.v1")
    parser.add_argument(
        "--sizes", nargs="+", type=int, choices=SIZES, default=SIZES,
        help="Project sizes to measure (default: all four sizes).",
    )
    parser.add_argument(
        "--repeats", type=int, default=3,
        help="Timed queries per size, budget and selection (default: 3, minimum: 3).",
    )
    args = parser.parse_args()
    if args.repeats < 3:
        parser.error("--repeats must be at least 3")

    print(f"OS: {platform.system()} {platform.release()} ({platform.machine()})")
    print(f"Python: {platform.python_version()} | Repeats per case: {args.repeats}")
    extra = " / repository detail pages" if args.schema == "context.v2" else ""
    print(f"Cells: median ms / compact JSON characters / omitted evidence, links, impact{extra}")
    print(f"Schema: {args.schema}")
    print()
    print("| Repos | All, 32,000 | Scoped, 32,000 | All, 6,000 | Scoped, 6,000 |")
    print("| ---: | --- | --- | --- | --- |")
    with TemporaryDirectory(prefix="repobrain-context-benchmark-") as temp:
        workspace = Path(temp)
        members = list(REFUND_FILES)
        for name, (filename, source) in REFUND_FILES.items():
            checkout(workspace / name, filename, source)
        for size in sorted(set(args.sizes)):
            for i in range(len(members) + 1, size + 1):
                name = f"catalog-{i:03d}"
                checkout(
                    workspace / name,
                    "main.py",
                    f"@app.get('/catalog/{i}')\ndef list_items():\n"
                    f"    publish('catalog.listed.{i}', items)\n",
                )
                members.append(name)
            atomic_write_json(
                workspace / ".repobrain" / "project.json",
                {"project": "shop", "members": [{"id": n, "root": n} for n in members]},
            )
            cells = [
                measure(workspace, members, repos, budget, args.repeats, args.schema)
                for budget in BUDGETS
                for repos in (None, list(REFUND_FILES))
            ]
            print(f"| {size} | " + " | ".join(cells) + " |", flush=True)
        if args.schema == "context.v2":
            verify_partial(workspace, members)


if __name__ == "__main__":
    main()
