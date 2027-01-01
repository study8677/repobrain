"""Pure-pathlib reader for .repobrain/ context files. No engine dependency."""
from __future__ import annotations

import warnings
from pathlib import Path


def read_repobrain_context(workspace: Path) -> dict[str, str]:
    """Read all context files from .repobrain/ directory.

    Args:
        workspace: Path to the project root.

    Returns:
        Dictionary mapping filenames to their content.
    """
    rb_dir = workspace / ".repobrain"
    if not rb_dir.is_dir():
        return {}

    context: dict[str, str] = {}
    for md_file in sorted(rb_dir.glob("*.md")):
        try:
            context[md_file.name] = md_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            warnings.warn(
                f"Skipped an unreadable RepoBrain context file ({type(exc).__name__}).",
                stacklevel=2,
            )
    return context
