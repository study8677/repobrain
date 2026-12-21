"""Supply locally validated evidence to an explicitly requested model answer."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from .context_pipeline import query_context
from .ask_result import AnswerResult
from .refresh_lifecycle import read_json_object
from .storage import knowledge_root
from .working_context import WorkingContext, use_working_context


def answer_context(workspace: Path, question: str) -> str:
    """Use the generation pinned by ask. Legacy answers retain their own reader."""
    root = knowledge_root(workspace)
    status = read_json_object(root / "status.json") or {}
    if not (root / "facts.json").exists() and status.get("stages", {}).get("facts") != "success":
        return ""
    result = query_context(
        workspace,
        task=question,
        impact=True,
        discover=False,
        schema="context.v2",
        budget=24000,
        _pinned=root,
    )
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def project_answer(
    workspace: Path,
    question: str,
    project: str,
    repos: list[str] | None,
) -> tuple[AnswerResult, bool]:
    """An explicit project ask uses the caller's model and only selected evidence."""
    from .ask_evidence import answer_from_context

    def read():
        return query_context(
            workspace,
            project=project,
            repos=repos,
            task=question,
            impact=True,
            schema="context.v2",
            budget=24000,
            discover=False,
        )

    original = read()
    packet = json.dumps(original, ensure_ascii=False, separators=(",", ":"))
    with use_working_context(WorkingContext()):
        answer = asyncio.run(answer_from_context(workspace, question, packet))
    if read() != original:
        raise ValueError("Project evidence changed during the answer. Repeat the query.")
    return answer, original["partial"]
