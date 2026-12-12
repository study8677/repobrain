import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator, List, Optional
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


USER_RUNNER_KEYS = ("RB_HOST_RUNNER", "RB_HOST_COMMAND")


def user_config_path() -> Path:
    """Return the optional per-user RepoBrain config file."""
    config_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(config_home).expanduser() if config_home else Path.home() / ".config"
    return base / "repobrain" / ".env"


def read_user_runner_defaults() -> dict[str, str]:
    """Read only the host-runner defaults from the optional user config file.

    API keys, endpoints, and every other setting are deliberately out of scope
    for this file. A missing file simply means no user defaults.
    """
    path = user_config_path()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return {}
    values: dict[str, str] = {}
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key not in USER_RUNNER_KEYS:
            continue
        values[key] = value.strip().strip("\"'")
    return values


class MCPServerConfig(BaseSettings):
    """Configuration for a single MCP server."""

    name: str = Field(description="Unique name for the MCP server")
    transport: str = Field(
        default="stdio", description="Transport type: stdio, http, sse"
    )
    command: Optional[str] = Field(
        default=None, description="Command to run for stdio transport"
    )
    args: List[str] = Field(
        default_factory=list, description="Arguments for the command"
    )
    url: Optional[str] = Field(default=None, description="URL for http/sse transport")
    env: dict = Field(
        default_factory=dict, description="Environment variables for the server"
    )
    enabled: bool = Field(default=True, description="Whether this server is enabled")

    model_config = SettingsConfigDict(extra="ignore")


class Settings(BaseSettings):
    """Application settings managed by Pydantic."""

    # Agent Configuration
    AGENT_NAME: str = "RepoBrainAgent"
    # Stream Configuration
    STREAM_ENABLED: bool = Field(
        default=False,
        description="Enable streaming for LLM responses via litellm. "
        "Set to true for real-time token streaming.",
    )
    DEBUG_MODE: bool = False
    PROJECT_ROOT: str = Field(
        default_factory=lambda: os.environ.get(
            "WORKSPACE_PATH", str(Path.cwd())
        ),
        description="Absolute path to the user workspace. "
        "Set via --workspace CLI arg or WORKSPACE_PATH env var. "
        "Defaults to current working directory.",
    )

    # External LLM (OpenAI-compatible) Configuration
    OPENAI_BASE_URL: str = Field(
        default="",
        description="Base URL for OpenAI-compatible API (e.g., https://api.openai.com/v1 or http://localhost:11434/v1)",
    )
    OPENAI_API_KEY: str = Field(
        default="",
        description="API key for OpenAI-compatible endpoint. Leave blank if not required.",
    )
    OPENAI_MODEL: str = Field(
        default="gpt-4o-mini",
        description="Default model name for OpenAI-compatible chat completions.",
    )

    # Local host runner (experimental, no API key) Configuration
    RB_HOST_RUNNER: str = Field(
        default="",
        description="Experimental local host runner for rb-ask, e.g. 'codex' or 'generic'.",
    )
    RB_HOST_MODEL: str = Field(
        default="",
        description="Optional model for the 'codex' host runner's --model flag. "
        "Leave empty to let the CLI use its own default model. Ignored by the "
        "'generic' runner (put any model flag directly in RB_HOST_COMMAND).",
    )
    RB_HOST_COMMAND: str = Field(
        default="",
        description="Command template for RB_HOST_RUNNER=generic. Supports placeholders "
        "{prompt_file}, {schema_file}, {output_file}, {workspace}. Example: "
        "'trae exec --prompt {prompt_file}'. When {prompt_file} is omitted, the prompt "
        "is sent on stdin.",
    )
    RB_HOST_OUTPUT_MODE: str = Field(
        default="file",
        description="Where the generic host runner reads its JSON answer from: "
        "'file' (the {output_file}) or 'stdout'.",
    )
    RB_HOST_TIMEOUT_SECONDS: float = Field(
        default=600.0,
        description="Timeout in seconds for local host runner calls.",
    )
    RB_HOST_MAX_CONTEXT_CHARS: int = Field(
        default=60000,
        description="Maximum prompt size passed to the local host runner.",
    )
    RB_REFRESH_SCAN_ONLY: bool = Field(
        default=False,
        description="Run refresh without LLM analysis and write scan artifacts only.",
    )

    # Backward-compatible reminder toggle for rb-ask. Ask is read-only and
    # never invokes refresh; committed drift is handled manually via rb-refresh.
    RB_ASK_AUTO_REFRESH: str = Field(
        default="stale",
        description="Deprecated auto-refresh setting, now used only as a "
        "manual-refresh reminder toggle. 'off' disables reminders.",
    )
    RB_ASK_AUTO_REFRESH_LAG: int = Field(
        default=20,
        description="Deprecated compatibility field. Any positive committed "
        "lag is now reported; ask never executes refresh.",
    )
    RB_IMPACT_MAX_ROUNDS: int = Field(
        default=3,
        ge=1,
        description="Maximum independent Planner/Verifier rounds for incremental refresh.",
    )

    # Memory Configuration
    MEMORY_FILE: str = "memory/agent_memory.md"
    MEMORY_SUMMARY_FILE: str = "memory/agent_summary.md"
    ARTIFACTS_DIR: str = Field(
        default="artifacts",
        description="Directory for artifacts and logs. Relative paths are resolved from PROJECT_ROOT.",
    )

    # RepoBrain Context Directory
    REPOBRAIN_DIR: str = Field(
        default=".repobrain",
        description="Directory for project context files. Relative to PROJECT_ROOT.",
    )

    # MCP Configuration
    MCP_ENABLED: bool = Field(default=False, description="Enable MCP integration")
    MCP_SERVERS_CONFIG: str = Field(
        default="mcp_servers.json", description="Path to MCP servers configuration file"
    )
    MCP_CONNECTION_TIMEOUT: int = Field(
        default=30, description="Timeout in seconds for MCP server connections"
    )
    MCP_TOOL_PREFIX: str = Field(
        default="mcp_", description="Prefix for MCP tool names to avoid conflicts"
    )

    model_config = SettingsConfigDict(
        env_file=str(
            Path(
                os.environ.get("WORKSPACE_PATH", str(Path.cwd()))
            ) / ".env"
        ),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @model_validator(mode="after")
    def _apply_user_runner_defaults(self) -> "Settings":
        """Apply personal runner defaults below process env and project .env.

        Only empty fields are filled, so an explicitly configured runner in the
        process environment or project .env always wins. A project with an API
        backend configured keeps that backend instead of inheriting a personal
        host-runner default.
        """
        if self.OPENAI_BASE_URL or self.OPENAI_API_KEY:
            return self
        defaults = read_user_runner_defaults()
        if not self.RB_HOST_RUNNER and defaults.get("RB_HOST_RUNNER"):
            self.RB_HOST_RUNNER = defaults["RB_HOST_RUNNER"]
        if not self.RB_HOST_COMMAND and defaults.get("RB_HOST_COMMAND"):
            self.RB_HOST_COMMAND = defaults["RB_HOST_COMMAND"]
        return self

    @property
    def project_root_path(self) -> Path:
        """Return project root as an absolute path."""
        return Path(self.PROJECT_ROOT).expanduser().resolve()

    def resolve_path(self, path_value: str) -> Path:
        """
        Resolve a path value against project root when it is not absolute.

        Args:
            path_value: Relative or absolute file system path.

        Returns:
            Absolute resolved path.
        """
        path = Path(path_value).expanduser()
        if path.is_absolute():
            return path
        return self.project_root_path / path

    @property
    def memory_file_path(self) -> Path:
        """Return the resolved memory file path."""
        return self.resolve_path(self.MEMORY_FILE)

    @property
    def memory_summary_file_path(self) -> Path:
        """Return the resolved memory summary file path."""
        return self.resolve_path(self.MEMORY_SUMMARY_FILE)

    @property
    def repobrain_dir_path(self) -> Path:
        """Return the resolved repobrain context directory path."""
        return self.resolve_path(self.REPOBRAIN_DIR)

    @property
    def artifacts_path(self) -> Path:
        """Return the resolved artifacts directory path."""
        return self.resolve_path(self.ARTIFACTS_DIR)


# Lazy global settings — instantiated on first access so that env-var
# overrides in tests take effect.
_settings: Settings | None = None
_request_settings: ContextVar[Settings | None] = ContextVar("rb_request_settings", default=None)


def active_workspace_root() -> Path:
    """Resolve tool boundaries without loading a workspace's model configuration."""
    scoped = _request_settings.get()
    if scoped is not None:
        return scoped.project_root_path
    return Path(os.environ.get("WORKSPACE_PATH", "").strip() or ".").resolve()


@contextmanager
def use_workspace_settings(workspace: Path) -> Iterator[None]:
    """Bind a single MCP request to its workspace, including nested tool calls."""
    root = workspace.resolve()
    scoped = Settings(PROJECT_ROOT=str(root), _env_file=str(root / ".env"))
    token = _request_settings.set(scoped)
    try:
        yield
    finally:
        _request_settings.reset(token)


def get_settings() -> Settings:
    """Prefer request-local settings, otherwise use the lazy CLI instance."""
    scoped = _request_settings.get()
    if scoped is not None:
        return scoped
    global _settings
    if _settings is None:
        env_path = Path(os.environ.get("WORKSPACE_PATH", str(Path.cwd()))) / ".env"
        _settings = Settings(_env_file=str(env_path))
    return _settings


def reset_settings() -> None:
    """Reset the cached settings (useful in tests after changing env vars)."""
    global _settings
    _settings = None


class _SettingsProxy:
    """Transparent proxy so ``from config import settings`` keeps working."""

    def __getattr__(self, name: str):
        return getattr(get_settings(), name)

    def __setattr__(self, name: str, value):
        setattr(get_settings(), name, value)

    def __delattr__(self, name: str):
        # pytest >= 9.2 monkeypatch.setattr(settings, ...) checks getattr_static,
        # gets NOTSET on this proxy, and invokes delattr during teardown. Reset
        # the cached Settings instance so defaults are restored cleanly.
        if not hasattr(Settings, name) and name not in Settings.model_fields:
            raise AttributeError(name)
        reset_settings()

    def __repr__(self) -> str:
        return repr(get_settings())


settings = _SettingsProxy()
