"""Run a real rb-context query in four disposable Git repos. Requires Python 3.10+, Git and rb-context on PATH."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

FILES = {
    "web": (
        "entry.ts",
        "export function submitRefund() {\n return fetch('/v2/refund', {method:'POST'});\n}",
    ),
    "api": (
        "main.py",
        "@app.post('/v2/refund')\ndef issue_refund():\n    publish('refund.approved.v2', order)\n",
    ),
    "worker": (
        "main.py",
        "@bus.subscribe('refund.approved.v2')\ndef credit():\n    gateway.credit(order)\n",
    ),
    "legacy": (
        "main.py",
        "@bus.subscribe('refund.approved.v1')\ndef credit():\n    pass\n",
    ),
}
COMMAND = [
    "rb-context",
    "--project",
    "shop.json",
    "--anchor",
    "issue_refund",
    "--impact",
]


def prepare(shop: Path) -> None:
    """Write only fresh fixtures under the temporary directory."""
    for name, (filename, source) in FILES.items():
        root = shop / name
        root.mkdir()
        (root / filename).write_text(source, encoding="utf-8")
        for args in (
            ["init", "-q"],
            ["add", "-f", filename],
            [
                "-c",
                "user.name=Demo",
                "-c",
                "user.email=demo@example.org",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qm",
                "Fixture",
            ],
        ):
            subprocess.run(
                ["git", *args], cwd=root, encoding="utf-8", errors="replace", check=True
            )
    members = [{"id": name, "root": name} for name in FILES]
    (shop / "shop.json").write_text(
        json.dumps({"project": "shop", "members": members}), encoding="utf-8"
    )


def style(text: str, color: int) -> str:
    if sys.stdout.isatty() and "NO_COLOR" not in os.environ:
        return f"\033[1;{color}m{text}\033[0m"
    return text


def location(item: dict) -> str:
    start, end = item["lines"]
    return f"{item['repo']}/{item['path']}:{start}-{end}"


def summarize(data: dict) -> None:
    """Display locations and contract names from the engine's evidence references."""
    if any(
        data[key]
        for key in (
            "partial",
            "omitted",
            "omitted_links",
            "omitted_impact",
            "link_limit_reached",
        )
    ):
        raise RuntimeError("Incomplete result. Run with --json for diagnostics.")
    rows = data["evidence"]
    changes = data["impact"]
    if not changes:
        raise RuntimeError(
            "No impact candidates found. Use --json to inspect the evidence."
        )
    seed = rows[changes[0]["via"]]
    print(f"\n  {style('CHANGE', 95)}   {seed['symbol']}()   {location(seed)}")
    for effect in changes:
        hit = rows[effect["index"]]
        role = {"client": "CALLER", "subscriber": "SUBSCRIBER"}[hit["kind"]]
        print(
            f"\n  {style(role.ljust(12), 96)} {style((hit['symbol'] + '()').ljust(16), 97)}  {location(hit)}"
        )
        print(f"               {hit['contract']}   ({effect['confidence']})")
    print(
        f"\n  {style(str(len(changes)) + ' potential impacts', 92)}   /   {len(data['repos'])} repos checked   /   static analysis\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--json", action="store_true", help="Print the full rb-context response"
    )
    args = parser.parse_args()
    with TemporaryDirectory(prefix="repobrain-demo-") as tmp:
        shop = Path(tmp)
        prepare(shop)
        if not args.json:
            print(f"\n  {style('>', 92)} {' '.join(COMMAND)}", flush=True)
        result = subprocess.run(
            COMMAND,
            cwd=shop,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
        )
        if args.json or result.returncode:
            print(result.stdout, end="")
            result.check_returncode()
        else:
            summarize(json.loads(result.stdout))


if __name__ == "__main__":
    main()
