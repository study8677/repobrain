import os
from .base import CodeSandbox
from .local import LocalSandbox


def get_sandbox() -> CodeSandbox:
    """Factory method to obtain the configured executor.

    Supported types: ``local`` (default) and ``microsandbox`` (opt-in).
    Unsupported or unavailable runtimes raise explicitly rather than silently
    falling back to unsandboxed host execution.
    """
    raw_mode = os.getenv("SANDBOX_TYPE")
    mode = "local" if raw_mode is None else raw_mode.strip().lower()

    if mode == "local":
        return LocalSandbox()

    if mode == "microsandbox":
        from .microsandbox_exec import MicrosandboxSandbox

        return MicrosandboxSandbox()

    raise ValueError(
        f"Unsupported SANDBOX_TYPE={mode!r}. Supported values: local, microsandbox."
    )
