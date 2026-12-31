"""Which project source the Ask context keeps when the budget fits only one (#499)."""
from pathlib import Path

import pytest
from repobrain_engine.hub.ask_context import _build_ask_context

SIZE = 300


@pytest.fixture
def two_sources(tmp_path: Path, monkeypatch) -> Path:
    """structure.md and media_manifest.md render to SIZE characters each; the budget fits one."""
    rb_dir = tmp_path / ".repobrain"
    rb_dir.mkdir()
    for name, marker in (("structure.md", "STRUCTURE"), ("media_manifest.md", "MEDIA")):
        header = f"--- .repobrain/{name} ---\n"
        (rb_dir / name).write_text(marker + "x" * (SIZE - len(header) - len(marker)), encoding="utf-8")
    monkeypatch.setenv("RB_ASK_CONTEXT_MAX_CHARS", str(SIZE))
    return tmp_path


def _kept(workspace: Path, question: str) -> str:
    context = _build_ask_context(workspace, question)
    kept = [marker for marker in ("STRUCTURE", "MEDIA") if marker + "xxx" in context]
    assert len(kept) == 1, context
    return kept[0]


@pytest.mark.parametrize("question", [
    "Which module runs immediately after startup?",
    "What does the intermediate layer do?",
    "Where is the Mediator class?",
    "How does request mediation work?",
    "WHICH MODULE RUNS IMMEDIATELY AFTER STARTUP?",
    "What does the INTERMEDIATE layer do?",
    "Where is the MEDIATOR class?",
    "How does request MEDIATION work?",
    "What does the InterMediate layer do?",
    "Where does startup happen?",
])
def test_words_that_only_contain_media_keep_normal_priority(two_sources, question):
    assert _kept(two_sources, question) == "STRUCTURE"


@pytest.mark.parametrize("question", [
    "Where are the media files?",
    "Which image formats are supported?",
    "Show the VIDEO assets",
    "List the images and videos",
    "Is there any multimedia content?",
    "Where is ImageLoader defined?",
    "What calls image_loader?",
    "项目里的image资源在哪",
])
def test_media_questions_still_boost_the_media_manifest(two_sources, question):
    assert _kept(two_sources, question) == "MEDIA"
