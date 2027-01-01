# 🚀 Quick Start Guide

Get the RepoBrain repository knowledge engine running in minutes.

## 📋 Prerequisites

- Python 3.10+
- pip or conda
- Git

## 🏃 Local Development

### 1. Install Dependencies
```bash
python3 -m venv venv
source venv/bin/activate
python -m pip install -e ./cli -e './engine[dev]' ruff
```

Find the function that checks for uncommitted edits in RepoBrain. This works without a model or an index.

```bash
rb context --anchor ensure_clean_worktree
```

### 2. Build the Knowledge Base

For model-backed answers, [configure a backend](../../INSTALL.md) first. Refresh from a clean Git checkout with at least one commit.

```bash
rb-refresh --workspace .
```

`rb-refresh` builds or updates the index, resumes a matching interrupted task,
or skips work when the index is current. `--workspace` defaults to the current directory.

To force a deliberate complete rebuild from scratch, run `rb-refresh --full` separately instead.

This command scans the project, builds `.repobrain/`, and prepares the
repository knowledge base for routed project Q&A.

### 3. Ask Project Questions
```bash
rb-ask "How does authentication work in this project?" --workspace .
```

The ask pipeline reads the generated structure map, routes to the right module
agent, and returns grounded answers with file evidence.

## 🐳 Docker Deployment

### Build & Run
```bash
docker compose up --build
```

This builds the image from the current checkout and starts the knowledge-hub MCP
server against `/app` inside the container. Rebuild after source changes, or edit
`docker-compose.yml` if you want a bind-mounted development checkout.

### Customizing Docker
Edit `docker-compose.yml` to:
- Change environment variables
- Mount additional volumes
- Expose different ports

## 🔧 Configuration

### Environment Variables
Create a `.env` file:

```bash
# LLM Configuration
OPENAI_BASE_URL=https://your-endpoint/v1
OPENAI_API_KEY=your-key
OPENAI_MODEL=your-model

# MCP Configuration
MCP_ENABLED=false
RB_ALLOW_MCP=false

# Retrieval graph: off, compact, or full
RB_RETRIEVAL_MODE=compact

# Custom settings
LOG_LEVEL=INFO
ARTIFACTS_DIR=artifacts
```

`ARTIFACTS_DIR` supports absolute or relative paths. Relative values are
resolved from the repository root so outputs do not drift into IDE default paths.

This project is optimized for trusted local workspaces. `RB_RETRIEVAL_MODE`
defaults to `compact`; `full` keeps richer evidence artifacts. Common secrets are
redacted before retrieval graph files are written, but snippets can still include
repository content, so do not enable rich retrieval logging for untrusted or
shared workspaces.

The default sandbox is local developer convenience, not an untrusted-code
isolation boundary. `SANDBOX_TYPE=microsandbox` is opt-in. An unsupported
`SANDBOX_TYPE` value, including `e2b`, raises an error. If Microsandbox cannot
start a sandbox, the execution fails with exit code 1; the code is not run
locally instead.

The project keeps its index and notes in `.repobrain/`. Use `rb refresh --status` to check the active index.

See [Architecture](../../ARCHITECTURE.md) for the directory map, module ownership and test commands.

## 🧪 Running Tests

```bash
# Run all tests
pytest engine/tests/ cli/tests/

# Run a specific engine test
pytest engine/tests/test_hub_pipeline.py -v
```

## 🐛 Troubleshooting

### Knowledge commands don't start
```bash
# Check if the engine CLI is installed
rb-ask --help
rb doctor --workspace .
```

## 🔌 MCP Integration

To enable MCP servers:

1. Set `MCP_ENABLED=true` in `.env`
2. Set `RB_ALLOW_MCP=true` only when you trust the configured servers
3. Configure servers in `mcp_servers.json`
4. Restart the command

MCP stdio servers inherit the process environment plus any configured `env`
values. Treat every enabled server as code with local permissions. See
[MCP Integration Guide](MCP_INTEGRATION.md) for detailed setup.

## 📚 Next Steps

- **Learn Philosophy**: [Project Philosophy](PHILOSOPHY.md)
- **Explore MCP**: [MCP Integration](MCP_INTEGRATION.md)
- **Multi-Agent**: [Swarm Protocol](SWARM_PROTOCOL.md)
- **Advanced**: [Zero-Config Features](ZERO_CONFIG.md)
- **Roadmap**: [Development Roadmap](ROADMAP.md)

---

**Questions?** Check the [Full Index](README.md) or open an issue on GitHub.
