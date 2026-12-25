"""Offline smoke test for ``scripts/demo_tools.py``."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO_SCRIPT = REPO_ROOT / "scripts" / "demo_tools.py"


def test_demo_tools_runs_offline_without_credentials() -> None:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY"}
    }
    result = subprocess.run(
        [sys.executable, str(DEMO_SCRIPT)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "calculate_math('2 + 3*4') -> 14.0" in result.stdout
    assert "calculate_math('(10 - 3) ** 2') -> 49.0" in result.stdout
    assert "Partly Cloudy" in result.stdout
    assert "Email sent to alice@example.com (mock)." in result.stdout
    assert "Search results for: python testing" in result.stdout
    assert "get_stock_price('GOOGL') -> 150.0" in result.stdout
    assert "Hello, Developer!" in result.stdout
    assert "reverse_text('repobrain') -> niarboper" in result.stdout
