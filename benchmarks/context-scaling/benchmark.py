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


def summarize(doc: dict, expected_repos: list[str], budget: int) -> str:
    repos = doc["repos"]
    if doc["partial"] or {r["id"] for r in repos} != set(expected_repos):
        raise RuntimeError("Query did not cover the requested repositories.")
    if any(r["state"] != "source_only" or r["dirty"] for r in repos):
        raise RuntimeError("Expected clean source-only checkouts.")

    evidence = doc["evidence"]
    allowed_files = {(repo, filename) for repo, (filename, _) in REFUND_FILES.items()}
    if any((row["repo"], row["path"]) not in allowed_files for row in evidence):
        raise RuntimeError("Query returned unrelated evidence.")

    links = set()
    for link in doc["links"]:
        source = evidence[link["source"]]
        target = evidence[link["target"]]
        links.add((
            link["kind"],
            link["key"],
            (source["repo"], source["path"], source["kind"]),
            (target["repo"], target["path"], target["kind"]),
        ))
    omitted = tuple(doc[field] for field in OMITTED_FIELDS)
    if links - EXPECTED_LINKS or len(links) + doc["omitted_links"] != len(EXPECTED_LINKS):
        raise RuntimeError("Query returned incorrect refund links or omission counts.")
    if budget == 32_000 and any(omitted):
        raise RuntimeError("The 32,000-character query did not return the complete refund trace.")

    size = len(json.dumps(doc, ensure_ascii=False, separators=(",", ":")))
    if size > budget:
        raise RuntimeError(f"Response has {size} characters and exceeds budget {budget}.")
    return f"{size} / {','.join(map(str, omitted))}"


def measure(
    workspace: Path, members: list[str], repos: list[str] | None, budget: int, repeats: int
) -> str:
    files = [f"{repo}:{filename}" for repo, (filename, _) in REFUND_FILES.items()]
    elapsed_ms = []
    summaries = set()
    for _ in range(repeats):
        start = perf_counter()
        try:
            doc = query_context(
                workspace, anchors=[ANCHOR], files=files, repos=repos, budget=budget
            )
        except ValueError as exc:
            elapsed_ms.append((perf_counter() - start) * 1_000)
            if budget != 6_000 or not str(exc).startswith("Budget too small for repository status"):
                raise
            summaries.add(f"n/a / n/a ({exc})")
        else:
            elapsed_ms.append((perf_counter() - start) * 1_000)
            summaries.add(summarize(doc, repos or members, budget))
    if len(summaries) != 1:
        raise RuntimeError("Repeated queries produced different results.")
    return f"{median(elapsed_ms):.1f} / {summaries.pop()}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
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
    print("Cells: median ms / compact JSON characters / omitted evidence, links, impact")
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
                measure(workspace, members, repos, budget, args.repeats)
                for budget in BUDGETS
                for repos in (None, list(REFUND_FILES))
            ]
            print(f"| {size} | " + " | ".join(cells) + " |", flush=True)


if __name__ == "__main__":
    main()
