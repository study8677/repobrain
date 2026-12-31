"""Call-site retrieval must use Python syntax, not text matches (#531)."""

from repobrain_engine.hub import ask_retrieval
from repobrain_engine.hub.storage import atomic_write_text


def test_call_sites_ignore_examples_and_respect_limit(tmp_path):
    atomic_write_text(
        tmp_path / "demo.py",
        (
            "# Example: do_something(1)\n"
            '"""Usage: do_something(2) and module.do_something(3)"""\n'
            'NOTE = "do_something(4)"\n'
            "# do_something(5)\n"
            "'''do_something(6)'''\n"
            '"do_something(7)"\n'
            "'do_something(8)'\n"
            "x = 0\n"
            "def do_something(value):\n"
            "    return value\n"
            "do_something(10)\n"
            "module.do_something(\n"
            "    20,\n"
            ")\n"
        ),
    )
    calls = ask_retrieval._find_call_sites(tmp_path, "do_something", limit=2)
    assert calls == [
        "demo.py:11: do_something(10)",
        "demo.py:12: module.do_something(",
    ]
    assert all("Example" not in c and "NOTE" not in c for c in calls)


def test_call_sites_keep_stable_path_and_line_order(tmp_path):
    atomic_write_text(tmp_path / "b.py", "def helper(x): return x\nhelper(2)\n")
    atomic_write_text(
        tmp_path / "a.py",
        "class Api:\n    def helper(self, x): return x\n\napi = Api()\napi.helper(1)\n",
    )
    calls = ask_retrieval._find_call_sites(tmp_path, "helper", limit=10)
    assert calls == [
        "a.py:5: api.helper(1)",
        "b.py:2: helper(2)",
    ]
    assert ask_retrieval._find_call_sites(tmp_path, "helper", limit=1) == ["a.py:5: api.helper(1)"]
    assert ask_retrieval._find_call_sites(tmp_path, "helper", limit=0) == []


def test_call_sites_skip_malformed_source_without_text_matches(tmp_path):
    atomic_write_text(tmp_path / "broken.py", "def helper(:\n# helper(1)\nhelper(2)\n")
    atomic_write_text(tmp_path / "good.py", "def helper(x): return x\nhelper(3)\n")
    calls = ask_retrieval._find_call_sites(tmp_path, "helper", limit=12)
    assert calls == ["good.py:2: helper(3)"]
