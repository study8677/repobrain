"""Offline regression tests for AST-based Python call-site retrieval (#531)."""

from __future__ import annotations

from pathlib import Path

from repobrain_engine.hub.ask_retrieval import _find_call_sites


def test_excludes_comments_docstrings_and_strings_before_applying_limit(tmp_path: Path) -> None:
    sample = tmp_path / "pkg" / "widget.py"
    sample.parent.mkdir(parents=True)
    sample.write_text(
        '''"""Example usage:
    orbit_flux(1)
    client.orbit_flux(2)
    """

# Example comment: orbit_flux(3)
# Another comment: svc.orbit_flux(4)
DOC_A = "orbit_flux(5)"
DOC_B = 'svc.orbit_flux(6)'
DOC_C = f"hint: orbit_flux(7)"
DOC_D = """
orbit_flux(8)
"""


def orbit_flux(val: int) -> int:
    return val + 1


async def async_wrapper(val: int) -> int:
    return orbit_flux(val)


def run_all(svc):
    first = orbit_flux(10)
    second = svc.orbit_flux(
        20,
    )
    return first, second
''',
        encoding="utf-8",
    )

    # Eight example lines precede the real calls; a limit of 3 must return only real calls.
    calls = _find_call_sites(tmp_path, "orbit_flux", limit=3)
    rel = Path("pkg") / "widget.py"
    assert calls == [
        f"{rel}:21: return orbit_flux(val)",
        f"{rel}:25: first = orbit_flux(10)",
        f"{rel}:26: second = svc.orbit_flux(",
    ]


def test_recognizes_multiline_direct_and_attribute_calls_in_stable_order(tmp_path: Path) -> None:
    mod_a = tmp_path / "a_mod.py"
    mod_b = tmp_path / "b_mod.py"
    mod_a.write_text(
        """def alpha(hub):
    val = (
        hub
        .spark_relay(
            1,
            2,
        )
    )
    return (
        spark_relay
        (val)
    )
""",
        encoding="utf-8",
    )
    mod_b.write_text(
        """def beta():
    return spark_relay(0)
""",
        encoding="utf-8",
    )

    calls = _find_call_sites(tmp_path, "spark_relay", limit=10)
    assert calls == [
        "a_mod.py:4: .spark_relay(",
        "a_mod.py:10: spark_relay",
        "b_mod.py:2: return spark_relay(0)",
    ]

    capped = _find_call_sites(tmp_path, "spark_relay", limit=2)
    assert capped == [
        "a_mod.py:4: .spark_relay(",
        "a_mod.py:10: spark_relay",
    ]


def test_malformed_python_source_is_skipped_without_text_fallback(tmp_path: Path) -> None:
    broken = tmp_path / "broken.py"
    valid = tmp_path / "valid.py"
    broken.write_text(
        """def bad(
    # quartz_pulse(1)
    quartz_pulse(2)
""",
        encoding="utf-8",
    )
    valid.write_text(
        """# quartz_pulse(99)
def ok():
    return quartz_pulse(3)
""",
        encoding="utf-8",
    )

    calls = _find_call_sites(tmp_path, "quartz_pulse", limit=5)
    assert calls == ["valid.py:3: return quartz_pulse(3)"]


def test_reversed_filesystem_enumeration_stays_deterministic_under_tight_cap(
    tmp_path: Path, monkeypatch
) -> None:
    import os

    from repobrain_engine.hub import ask_retrieval

    pkg_a = tmp_path / "a_pkg"
    pkg_z = tmp_path / "z_pkg"
    pkg_a.mkdir()
    pkg_z.mkdir()
    (pkg_a / "first.py").write_text("def run():\n    return prism_gate(1)\n", encoding="utf-8")
    (pkg_a / "second.py").write_text("def run():\n    return prism_gate(2)\n", encoding="utf-8")
    (pkg_z / "last.py").write_text("def run():\n    return prism_gate(3)\n", encoding="utf-8")

    real_walk = os.walk

    def reversed_walk(root, *args, **kwargs):
        entries = list(real_walk(root, *args, **kwargs))
        for dirpath, dirnames, filenames in reversed(entries):
            yield dirpath, list(reversed(dirnames)), list(reversed(filenames))

    monkeypatch.setattr(ask_retrieval.os, "walk", reversed_walk)

    capped = _find_call_sites(tmp_path, "prism_gate", limit=2)
    assert capped == [
        f"{Path('a_pkg') / 'first.py'}:2: return prism_gate(1)",
        f"{Path('a_pkg') / 'second.py'}:2: return prism_gate(2)",
    ]


def test_ask_and_standalone_call_sites_agree_under_the_same_cap(tmp_path: Path, monkeypatch) -> None:
    """Ask's capped call sites match the standalone query across root and nested files."""
    import os

    from repobrain_engine.hub import ask_retrieval

    (tmp_path / "z_root.py").write_text(
        """def prism_gate(value):
    return value

def caller():
    return prism_gate(0)
    return prism_gate(1)
""",
        encoding="utf-8",
    )
    (tmp_path / "a_pkg" / "deep").mkdir(parents=True)
    (tmp_path / "a_pkg" / "first.py").write_text(
        """def caller():
    return prism_gate(11)
    return prism_gate(12)
""",
        encoding="utf-8",
    )
    (tmp_path / "a_pkg" / "deep" / "nested.py").write_text(
        """def caller():
    return prism_gate(21)
    return prism_gate(22)
""",
        encoding="utf-8",
    )
    (tmp_path / "m_pkg").mkdir()
    (tmp_path / "m_pkg" / "second.py").write_text(
        """def caller():
    return prism_gate(31)
    return prism_gate(32)
""",
        encoding="utf-8",
    )
    (tmp_path / "z_pkg").mkdir()
    (tmp_path / "z_pkg" / "last.py").write_text(
        """def caller():
    return prism_gate(41)
    return prism_gate(42)
""",
        encoding="utf-8",
    )

    real_walk = os.walk

    def reversed_walk(root, *args, **kwargs):
        for dirpath, dirnames, filenames in reversed(list(real_walk(root, *args, **kwargs))):
            yield dirpath, list(reversed(dirnames)), list(reversed(filenames))

    monkeypatch.setattr(ask_retrieval.os, "walk", reversed_walk)

    # Ask uses limit=8; enough genuine calls exist to reach that cap.
    cap = 8
    standalone = _find_call_sites(tmp_path, "prism_gate", limit=cap)
    assert standalone == [
        f"{Path('a_pkg') / 'deep' / 'nested.py'}:2: return prism_gate(21)",
        f"{Path('a_pkg') / 'deep' / 'nested.py'}:3: return prism_gate(22)",
        f"{Path('a_pkg') / 'first.py'}:2: return prism_gate(11)",
        f"{Path('a_pkg') / 'first.py'}:3: return prism_gate(12)",
        f"{Path('m_pkg') / 'second.py'}:2: return prism_gate(31)",
        f"{Path('m_pkg') / 'second.py'}:3: return prism_gate(32)",
        f"{Path('z_pkg') / 'last.py'}:2: return prism_gate(41)",
        f"{Path('z_pkg') / 'last.py'}:3: return prism_gate(42)",
    ]

    answer = ask_retrieval._build_retrieval_semantic_answer(tmp_path, "Where is prism_gate used?")
    assert answer is not None
    ask_calls = [
        line.removeprefix("  - ")
        for line in answer.splitlines()
        if line.startswith("  - ")
    ]
    assert ask_calls == standalone
