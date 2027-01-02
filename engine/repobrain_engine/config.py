"""Application settings and request-scoped configuration."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, EnvSettingsSource, SettingsConfigDict

# Optional user-level defaults (~/.config/repobrain/.env). Only these two
# keys are honored, so the file cannot quietly widen its scope, and they apply
# only when neither the process nor the project .env configured the runner
# and the project has no explicit OpenAI-compatible backend.
USER_ENV_RELATIVE_PATH = (".config", "repobrain", ".env")
USER_ENV_KEYS = ("RB_HOST_RUNNER", "RB_HOST_COMMAND")
API_BACKEND_KEYS = ("OPENAI_BASE_URL", "OPENAI_API_KEY")
OPENAI_URL = "https://api.openai.com/v1"
OPENAI_DEFAULT_MODEL = "gpt-6-luna"
COMPATIBLE_DEFAULT_MODEL = "gpt-4o-mini"


def is_openai_endpoint(base_url: str) -> bool:
    """Only the implicit endpoint and OpenAI's public v1 URL have OpenAI capabilities."""
    return not base_url or base_url.rstrip("/") == OPENAI_URL


def read_user_env_defaults(home: Path | None = None) -> dict[str, str]:
    """Read the optional user defaults file (~/.config/repobrain/.env).

    Only ``RB_HOST_RUNNER`` and ``RB_HOST_COMMAND`` are honored; every other
    key is ignored. Reading never creates or edits anything anywhere.
    """
    path = (home or Path.home()).joinpath(*USER_ENV_RELATIVE_PATH)
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("\"'")
        if key in USER_ENV_KEYS and value:
            values[key] = value
    return values


def _apply_user_env_defaults(settings: "Settings") -> None:
    """Fill unset runner settings from the user defaults file.

    Precedence, highest first: process environment, project ``.env``, user
    defaults. A key the process or the project already set — even to an
    empty value — is left alone, and a project with an explicitly configured
    API backend is never taken over by a user runner default.
    """
    if any(getattr(settings, key, "").strip() for key in API_BACKEND_KEYS):
        return
    user_values = read_user_env_defaults()
    for key in USER_ENV_KEYS:
        if key in settings.model_fields_set or not user_values.get(key):
            continue
        setattr(settings, key, user_values[key])


class _MCPServerEnvSource(EnvSettingsSource):
    """Environment values for a server entry, without ``headers``.

    Headers come only from the entry itself, so an unrelated ``HEADERS``
    variable cannot add request headers or stop the file from loading.
    """

    def get_field_value(self, field, field_name):
        if field_name == "headers":
            return None, field_name, False
        return super().get_field_value(field, field_name)


class MCPServerConfig(BaseSettings):
    """Configuration for a single MCP server."""

    name: str = Field(description="Unique name for the MCP server")
    transport: str = Field(
        default="stdio", description="Transport type: stdio, http, sse"
    )
    command: str | None = Field(
        default=None, description="Command to run for stdio transport"
    )
    args: list[str] = Field(
        default_factory=list, description="Arguments for the command"
    )
    url: str | None = Field(default=None, description="URL for http/sse transport")
    env: dict = Field(
        default_factory=dict, description="Environment variables for the server"
    )
    headers: dict[str, str] = Field(
        default_factory=dict,
        description="HTTP headers sent with every request to an http/sse server",
    )
    enabled: bool = Field(default=True, description="Whether this server is enabled")

    model_config = SettingsConfigDict(extra="ignore")

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        return (
            init_settings,
            _MCPServerEnvSource(settings_cls),
            dotenv_settings,
            file_secret_settings,
        )


class Settings(BaseSettings):
    """Application settings managed by Pydantic."""

    # Agent Configuration
    AGENT_NAME: str = "RepoBrainAgent"
    # Stream Configuration
    STREAM_ENABLED: bool = Field(
        default=False,
        description="Enable streaming for LLM responses. "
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
    # Input-only alias. Resolve per source before Pydantic merges .env and process values.
    OPENAI_API_BASE: str = Field(default="", exclude=True, repr=False)
    OPENAI_API_KEY: str = Field(
        default="",
        description="API key for OpenAI-compatible endpoint. Leave blank if not required.",
    )
    OPENAI_MODEL: str = Field(
        default=OPENAI_DEFAULT_MODEL,
        description="Model ID. Custom endpoints retain the previous default for compatibility.",
    )
    RB_REASONING_EFFORT: Literal["", "none", "minimal", "low", "medium", "high", "xhigh", "max"] = ""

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
    RB_MODULE_DOC_TARGET_CHARS: int = Field(
        default=0,
        ge=0,
        description="Advisory character target for concise module documents. Zero keeps the original prompt.",
    )
    RB_CONTEXT_FACTS: bool = Field(
        default=False,
        description="Generate source-linked claims and a searchable domain vocabulary during refresh.",
    )
    RB_API_CONCURRENCY: int = Field(default=5, ge=1)
    RB_REFRESH_CONCURRENCY: int = Field(default=8, ge=1)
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
        hide_input_in_errors=True,
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings,
    ):
        def resolve_endpoint(source):
            values = source()
            # AliasChoices stops at a present but empty OPENAI_BASE_URL, which
            # could send a custom provider's requests to OpenAI instead.
            if "OPENAI_API_BASE" in values:
                alias = values.pop("OPENAI_API_BASE")
                if not str(values.get("OPENAI_BASE_URL", "")).strip():
                    values["OPENAI_BASE_URL"] = alias
            return values

        return (
            lambda: resolve_endpoint(init_settings),
            lambda: resolve_endpoint(env_settings),
            lambda: resolve_endpoint(dotenv_settings),
            lambda: resolve_endpoint(file_secret_settings),
        )

    @field_validator("RB_REASONING_EFFORT", mode="before")
    @classmethod
    def normalize_reasoning_effort(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("OPENAI_BASE_URL", "OPENAI_MODEL")
    @classmethod
    def strip_provider_values(cls, value: str) -> str:
        return value.strip()

    def model_post_init(self, context: object, /) -> None:
        """Resolve endpoint-specific defaults after all settings sources have merged."""
        if "OPENAI_MODEL" not in self.model_fields_set or not self.OPENAI_MODEL:
            self.OPENAI_MODEL = (
                OPENAI_DEFAULT_MODEL if is_openai_endpoint(self.OPENAI_BASE_URL) else COMPATIBLE_DEFAULT_MODEL
            )
            # Assignment marks the field as set. Keep endpoint defaults distinct
            # from an explicit model pin when resolving fallback providers.
            self.model_fields_set.discard("OPENAI_MODEL")
        _apply_user_env_defaults(self)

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
    """Bind one operation to its workspace, including nested tool calls."""
    root = workspace.resolve()
    scoped = Settings(PROJECT_ROOT=str(root), _env_file=str(root / ".env"))
    token = _request_settings.set(scoped)
    try:
        yield
    finally:
        _request_settings.reset(token)


@contextmanager
def use_request_settings(scoped: Settings) -> Iterator[None]:
    """Bind settings for one call without touching the cached CLI instance.

    ``rb-ask --profile`` uses this so a named runner profile applies to a single
    answer: the process-wide defaults that ``rb-refresh`` reads are left
    unchanged, and a later call in the same interpreter sees them again.

    Args:
        scoped: Settings to expose through :func:`get_settings` inside the block.
    """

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


def loaded_api_key() -> str:
    """Return the in-scope credential for redaction without opening an env file."""
    current = _request_settings.get() or _settings
    return current.OPENAI_API_KEY if current is not None else ""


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
