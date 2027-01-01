"""Persist group analysis next to its Markdown and assemble the versioned search index."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING

from ._utils import redact_secrets
from .contracts import GroupFactsDocument, ImpactDecision, ImpactPlan, RefreshStatus
from .storage import atomic_write_json, atomic_write_text

if TYPE_CHECKING:
    from repobrain_engine.config import Settings

    from .fact_extraction import Analysis

FACTS_VERSION = 2


def facts_enabled(settings: Settings | None = None) -> bool:
    from repobrain_engine.config import get_settings

    if settings is None:
        settings = get_settings()
    return bool(getattr(settings, "RB_CONTEXT_FACTS", False)) and not getattr(
        settings, "RB_REFRESH_SCAN_ONLY", False
    )


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def include_changed_inputs(
    plan: ImpactPlan,
    baseline: dict,
    target: dict,
    baseline_root: Path,
) -> None:
    """A semantic no-op can still change the source ranges used by a claim."""
    if plan.unresolved_group_ids:
        return
    previous = baseline["group_hashes"]
    changed = set()
    for key, digest in target["group_hashes"].items():
        if key in plan.affected_group_ids:
            continue
        document = baseline_root / target["groups"][key]["artifact_path"]
        if previous.get(key) != digest or not validate_group_document(document):
            changed.add(key)
    if not changed:
        return
    plan.decisions = [d for d in plan.decisions if d.group_id not in changed]
    plan.decisions.extend(
        ImpactDecision(
            group_id=key, decision="affected", reason="Source spans or saved facts require reanalysis."
        )
        for key in sorted(changed)
    )
    plan.affected_group_ids = sorted(changed.union(plan.affected_group_ids))
    plan.unaffected_group_ids = sorted(set(plan.unaffected_group_ids) - changed)
    plan.artifacts = sorted({"agent_docs", "map"}.union(plan.artifacts))


def write_group_document(path: Path, content: str | Analysis) -> str:
    """Validate before replacing either file. The completion marker is written by the caller."""
    if isinstance(content, str):
        if not content.strip() or facts_enabled():
            raise ValueError("Expected validated module knowledge.")
        text = redact_secrets(content)
        atomic_write_text(path, text, newline="")
        return text

    from .fact_extraction import render_document

    content.check_coverage()
    if any(not rule.reviewed for rule in content.rules()):
        raise ValueError("Rule review has not completed.")
    document = content.document
    text = render_document(document)
    record = {
        "version": FACTS_VERSION,
        "inputs": content.inputs,
        "rejected": content.rejected,
        "document": document.model_dump(mode="json"),
        "markdown_digest": _digest(text),
    }
    record["record_digest"] = _digest(json.dumps(record, sort_keys=True))
    atomic_write_text(path, text, newline="")
    atomic_write_json(path.with_suffix(".facts.json"), record)
    return text


def _read_group(path: Path) -> dict:
    source = path.with_suffix(".facts.json")
    if path.is_symlink() or source.is_symlink():
        raise ValueError("Linked knowledge documents are not supported.")
    record = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(record, dict) or record.get("version") != FACTS_VERSION:
        raise ValueError("Incompatible group facts.")
    if record.pop("record_digest", None) != _digest(json.dumps(record, sort_keys=True)):
        raise ValueError("Group facts changed after analysis.")
    if record.get("markdown_digest") != hashlib.sha256(path.read_bytes()).hexdigest():
        raise ValueError("Group document does not match its facts.")
    try:
        doc = GroupFactsDocument.model_validate(record.get("document"))
    except ValueError:
        raise ValueError("Invalid facts document.") from None
    from .fact_extraction import render_document

    if (
        not doc.claims
        or any(not c.evidence for c in doc.claims)
        or not isinstance(record.get("inputs"), dict)
        or not isinstance(record.get("rejected"), int)
        or _digest(render_document(doc)) != record["markdown_digest"]
    ):
        raise ValueError("Incomplete group facts.")
    return record


def validate_group_document(path: Path) -> bool:
    """A broken checkpoint must be regenerated on resume."""
    try:
        if facts_enabled():
            _read_group(path)
            return True
        return bool(path.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        return False


def finalize_facts(workspace: Path, root: Path, snapshot: dict, status: RefreshStatus) -> None:
    """Only index groups in this generation. Never inherit a removed group's claims."""
    if not facts_enabled():
        return
    from .context_index import read_source

    groups = {}
    used = set()
    for key, entry in sorted(snapshot["groups"].items()):
        path = root / entry["artifact_path"]
        if not path.resolve().is_relative_to((root / "agents").resolve()):
            raise ValueError("Group document outside the candidate generation.")
        record = _read_group(path)
        doc = record["document"]
        sources = {name.removeprefix("[summary] ") for name in entry["files"]}
        if (doc["module"], doc["group_name"]) != (entry["module"], entry["group_name"]) or set(
            record["inputs"]
        ) != sources:
            raise ValueError(f"Group membership changed during refresh: {key}")
        for name, digest in record["inputs"].items():
            text = read_source(workspace, name)
            if text is None or name not in snapshot["file_hashes"] or _digest(text) != digest:
                raise ValueError(f"Group inputs changed during refresh: {name}")
        if record["rejected"]:
            status.warnings.append(f"{key}: {record['rejected']} unsupported claims omitted.")
        groups[key] = record
        used.add(path.with_suffix(".facts.json"))
    for stale in (root / "agents").rglob("*.facts.json"):
        if stale not in used:
            stale.unlink()
    index = root / "facts.json"
    atomic_write_json(
        index,
        {
            "version": FACTS_VERSION,
            "head": snapshot["head_sha"],
            "groups": groups,
        },
    )
    snapshot["facts_digest"] = _digest(index.read_text(encoding="utf-8"))


def read_facts_index(root: Path, snapshot: dict) -> dict:
    """Read only an intact index with the same identity as the selected snapshot."""
    path = root / "facts.json"
    if path.is_symlink():
        raise ValueError("Linked facts index.")
    raw = path.read_text(encoding="utf-8")
    if _digest(raw) != snapshot.get("facts_digest"):
        raise ValueError("Facts index does not match snapshot.")
    index = json.loads(raw)
    if (
        not isinstance(index, dict)
        or index.get("version") != FACTS_VERSION
        or index.get("head") != snapshot.get("head_sha")
        or not isinstance(index.get("groups"), dict)
        or index["groups"].keys() != snapshot["groups"].keys()
    ):
        raise ValueError("Facts index incomplete or incompatible.")
    return index["groups"]


def validate_facts_index(root: Path, snapshot: dict) -> bool:
    try:
        read_facts_index(root, snapshot)
    except (OSError, ValueError):
        return False
    return True
