"""Offline demo script for the bundled ``repobrain_engine`` example tools.

Prerequisite:
    Install the engine package first (no API keys or network access required):

        python3 -m pip install ./engine

Run with:
    python3 scripts/demo_tools.py
"""

from __future__ import annotations

import sys

from repobrain_engine.tools.demo_tool import greet_user, reverse_text
from repobrain_engine.tools.example_tool import (
    calculate_math,
    get_stock_price,
    get_weather,
    send_email,
    web_search,
)


def demo_bundled_tools() -> None:
    """Exercise the deterministic bundled tools offline."""
    print("--- Bundled example tools (offline) ---")
    print("calculate_math('2 + 3*4') ->", calculate_math("2 + 3*4"))
    print("calculate_math('(10 - 3) ** 2') ->", calculate_math("(10 - 3) ** 2"))
    print("get_weather('Bogota, Colombia') ->", get_weather("Bogota, Colombia"))
    print(
        "send_email('alice@example.com', 'Hello from RepoBrain') ->",
        send_email("alice@example.com", "Hello from RepoBrain"),
    )
    print("web_search('python testing') ->", web_search("python testing"))
    print("get_stock_price('GOOGL') ->", get_stock_price("GOOGL"))

    print("\n--- Bundled demo tools (offline) ---")
    print("greet_user('Developer') ->", greet_user("Developer"))
    print("reverse_text('repobrain') ->", reverse_text("repobrain"))


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    demo_bundled_tools()


if __name__ == "__main__":
    main()
