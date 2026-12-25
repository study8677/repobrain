"""Tests for Python __main__ guard recognition in PythonLanguageAdapter."""
from __future__ import annotations

from pathlib import Path

import pytest

from repobrain_engine.hub.language_adapters.python_adapter import PythonLanguageAdapter


@pytest.mark.parametrize(
    ("guard", "expected"),
    [
        ('__name__ == "__main__"', True),
        ('"__main__" == __name__', True),
        ('__name__ != "__main__"', False),
        ('"__main__" != __name__', False),
        ('__name__ < "__main__"', False),
        ('"__main__" > __name__', False),
        ('__name__ == "__main__" == "__main__"', False),
    ],
)
def test_main_guard_requires_equality_in_either_order(
    tmp_path: Path,
    guard: str,
    expected: bool,
) -> None:
    content = f"def main():\n    pass\n\nif {guard}:\n    main()\n"
    result = PythonLanguageAdapter().analyze(
        tmp_path,
        tmp_path / "app.py",
        "app.py",
        content,
    )

    main_symbols = [sym for sym in result.symbols if sym.name == "main"]
    assert len(main_symbols) == 1
    assert main_symbols[0].is_entrypoint is expected
    assert result.entrypoints == (["main"] if expected else [])
