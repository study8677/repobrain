"""Offline regression tests for docs/examples/pr_review_impact_summary.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


def _load_module():
    script = Path(__file__).resolve().parents[2] / "docs/examples/pr_review_impact_summary.py"
    spec = importlib.util.spec_from_file_location("pr_review_impact_summary", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _base_doc(repos: list[dict]) -> dict:
    return {
        "schema": "context.v1",
        "evidence": [],
        "impact": [],
        "partial": False,
        "omitted": 0,
        "omitted_links": 0,
        "omitted_impact": 0,
        "link_limit_reached": False,
        "repos": repos,
    }


@pytest.mark.parametrize("repo_id", ["api", "unknown", "  unknown  "])
@pytest.mark.parametrize("state", ["indexed", "ancestor", "source_only"])
def test_valid_repo_id_including_literal_unknown_is_reported_as_checked(repo_id, state):
    mod = _load_module()
    md = mod.render_impact_summary(_base_doc([{"id": repo_id, "state": state}]))
    assert "**Coverage: No omissions reported**" in md
    assert f"- Repositories reported as checked: {repo_id.strip()}." in md
    assert "without a recognised `id` and `state`" not in md


@pytest.mark.parametrize(
    "entry",
    [
        {"state": "indexed"},
        {"id": "", "state": "indexed"},
        {"id": "   ", "state": "indexed"},
        {"id": None, "state": "indexed"},
        {"id": 123, "state": "indexed"},
    ],
)
def test_missing_blank_or_non_string_repo_id_remains_unknown(entry):
    mod = _load_module()
    md = mod.render_impact_summary(_base_doc([entry]))
    assert "**Coverage: Unknown**" in md
    assert "- Repositories without a recognised `id` and `state`: unknown." in md


@pytest.mark.parametrize("repo_id", ["api", "unknown"])
@pytest.mark.parametrize("state", [None, "", "pending"])
def test_unrecognized_state_remains_unknown(repo_id, state):
    mod = _load_module()
    entry = {"id": repo_id} if state is None else {"id": repo_id, "state": state}
    md = mod.render_impact_summary(_base_doc([entry]))
    assert "**Coverage: Unknown**" in md
    assert f"- Repositories without a recognised `id` and `state`: {repo_id}." in md


@pytest.mark.parametrize(
    "entry",
    [
        {"id": "api", "state": "unavailable"},
        {"id": "unknown", "state": "unavailable"},
        {"id": "unknown", "state": "missing"},
        {"id": "unknown", "state": "error"},
        {"id": "unknown", "state": "indexed", "error": "timeout"},
    ],
)
def test_unavailable_repo_remains_limited(entry):
    mod = _load_module()
    md = mod.render_impact_summary(_base_doc([entry]))
    assert "**Coverage: Limited**" in md
    assert f"- Unavailable repositories: {entry['id']}." in md
