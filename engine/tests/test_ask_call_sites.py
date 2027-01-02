"""Offline regression tests for AST-based Python call-site retrieval (#531)."""

from __future__ import annotations

from pathlib import Path

import pytest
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

    monkeypatch.setattr(os, "walk", reversed_walk)

    capped = _find_call_sites(tmp_path, "prism_gate", limit=2)
    assert capped == [
        f"{Path('a_pkg') / 'first.py'}:2: return prism_gate(1)",
        f"{Path('a_pkg') / 'second.py'}:2: return prism_gate(2)",
    ]


def test_normalized_call_only_file_matches_both_ask_and_standalone_paths(tmp_path: Path) -> None:
    """A call-only file with an NFKC-normalized identifier feeds both retrieval paths."""
    from repobrain_engine.hub import ask_retrieval

    (tmp_path / "impl.py").write_text(
        "def orbit_flux(value):\n    return value\n", encoding="utf-8"
    )
    # Full-width compatibility characters: Python's AST parses this as orbit_flux(1).
    call_only = tmp_path / "call_only.py"
    call_only.write_text(
        "# A note without the ASCII spelling.\nimport math\nresult = ｏｒｂｉｔ＿ｆｌｕｘ(1)\n",
        encoding="utf-8",
    )
    expected = "call_only.py:3: result = ｏｒｂｉｔ＿ｆｌｕｘ(1)"

    assert _find_call_sites(tmp_path, "orbit_flux", limit=8) == [expected]

    sites = ask_retrieval._CallSites(["orbit_flux"], limit=8)
    defs = ask_retrieval._find_function_defs(
        tmp_path, ["orbit_flux"], files=[tmp_path / "impl.py", call_only], sites=sites
    )
    assert len(defs) == 1 and defs[0]["name"] == "orbit_flux"
    assert sites.calls["orbit_flux"] == [expected]

    answer = ask_retrieval._build_retrieval_semantic_answer(tmp_path, "Where is orbit_flux used?")
    assert answer is not None
    assert expected in answer

    # Unrelated explanatory comments must not change either result.
    call_only.write_text(
        "# Extra note one.\n# Extra note two.\nimport math\nresult = ｏｒｂｉｔ＿ｆｌｕｘ(1)\n",
        encoding="utf-8",
    )
    shifted = "call_only.py:4: result = ｏｒｂｉｔ＿ｆｌｕｘ(1)"
    assert _find_call_sites(tmp_path, "orbit_flux", limit=8) == [shifted]
    sites2 = ask_retrieval._CallSites(["orbit_flux"], limit=8)
    ask_retrieval._find_function_defs(
        tmp_path, ["orbit_flux"], files=[tmp_path / "impl.py", call_only], sites=sites2
    )
    assert sites2.calls["orbit_flux"] == [shifted]


@pytest.mark.parametrize(
    "mark", ["\x0c", "\x0b", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\x07"]
)
@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
@pytest.mark.parametrize("trailing", [False, True], ids=["no-final-newline", "final-newline"])
def test_python_evidence_uses_physical_lines(
    tmp_path: Path, mark: str, newline: str, trailing: bool
) -> None:
    from repobrain_engine.hub import ask_retrieval

    sample = tmp_path / "widget.py"
    source = newline.join(
        [
            f"# before{mark}definition",
            "def orbit_flux(value):",
            f"    # inside{mark}body",
            "    return value",
            f"orbit_flux(1); orbit_flux(2)  # first{mark}pair",
            "(client",
            "    .orbit_flux(3))",
        ]
    )
    if trailing:
        source += newline
    sample.write_bytes(source.encode("utf-8"))

    expected = [
        f"widget.py:5: orbit_flux(1); orbit_flux(2)  # first{mark}pair",
        "widget.py:7: .orbit_flux(3))",
    ]
    for limit in (1, 8):
        sites = ask_retrieval._CallSites(["orbit_flux"], limit=limit)
        (definition,) = ask_retrieval._find_function_defs(
            tmp_path, ["orbit_flux"], files=[sample], sites=sites
        )
        assert (definition["start"], definition["end"]) == (2, 4)
        assert definition["snippet"] == (
            f"def orbit_flux(value):\n    # inside{mark}body\n    return value"
        )
        assert sites.calls["orbit_flux"] == expected[:limit]
        assert _find_call_sites(tmp_path, "orbit_flux", limit=limit) == expected[:limit]


def test_shell_evidence_keeps_masked_comments_on_one_line(tmp_path: Path) -> None:
    from repobrain_engine.hub import ask_retrieval

    source = "orbit_flux() { true; }\r\n# note\u2028; orbit_flux hidden\r\norbit_flux now\r\n"
    (tmp_path / "run.sh").write_bytes(source.encode("utf-8"))

    sites = ask_retrieval._CallSites(["orbit_flux"], limit=8, shell=True)
    ask_retrieval._find_shell_function_defs(tmp_path, ["orbit_flux"], sites=sites)
    expected = ["run.sh:3: orbit_flux now"]
    assert sites.calls["orbit_flux"] == expected
    assert ask_retrieval._find_shell_call_sites(tmp_path, "orbit_flux") == expected


def test_ask_and_standalone_call_sites_agree_under_the_same_cap(tmp_path: Path) -> None:
    """A root file visited first by os.walk must sort behind nested callers."""
    from repobrain_engine.hub import ask_retrieval

    (tmp_path / "z_root.py").write_text(
        "def prism_gate(value):\n    return value\nprism_gate(0)\nprism_gate(1)\n",
        encoding="utf-8",
    )
    expected = []
    # Relative POSIX strings place deep.py before deep/nested.py.
    for index, name in enumerate(
        ["a_pkg/deep.py", "a_pkg/deep/nested.py", "a_pkg/first.py", "z_pkg/last.py"], 1
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        calls = [f"prism_gate({10 * index + n})" for n in (1, 2)]
        path.write_text("\n".join(calls) + "\n", encoding="utf-8")
        expected.extend(f"{Path(name)}:{n}: {call}" for n, call in enumerate(calls, 1))

    assert _find_call_sites(tmp_path, "prism_gate", limit=8) == expected
    answer = ask_retrieval._build_retrieval_semantic_answer(tmp_path, "Where is prism_gate used?")
    assert answer is not None
    assert [
        line.removeprefix("  - ") for line in answer.splitlines() if line.startswith("  - ")
    ] == expected
