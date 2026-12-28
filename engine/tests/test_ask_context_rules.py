"""Versioned mode must read rules.md from control_root (.repobrain/rules.md)."""
import json

from repobrain_engine.hub import ask_context
from repobrain_engine.hub.storage import control_root, knowledge_root


def test_ask_context_reads_rules_from_control_root_in_versioned_mode(tmp_path):
    ctrl = control_root(tmp_path)
    gen_dir = ctrl / "generations" / "gen-1"
    gen_dir.mkdir(parents=True, exist_ok=True)
    (gen_dir / "structure.md").write_text("# Structure\n", encoding="utf-8")
    (ctrl / "current.json").write_text(
        json.dumps({"schema_version": 1, "generation": "gen-1"}),
        encoding="utf-8",
    )

    assert knowledge_root(tmp_path) != ctrl

    rules = ctrl / "rules.md"
    rules.write_text("RULE-SENTINEL-42", encoding="utf-8")
    assert not (knowledge_root(tmp_path) / "rules.md").exists()

    ctx = ask_context._build_ask_context(tmp_path)
    assert "RULE-SENTINEL-42" in ctx
