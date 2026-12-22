# ⚡ Zero-Config Features

## 🎯 The Zero-Config Philosophy

**Stop writing boilerplate.** The RepoBrain Workspace automatically discovers and loads your tools and context without manual configuration.

## 🛠️ Auto Tool Discovery

Drop any Python file into `engine/repobrain_engine/tools/` and the agent will use it immediately—no imports, no registration, no boilerplate.

### How It Works

1. **Define Your Tool**:
```python
# engine/repobrain_engine/tools/sentiment_analyzer.py
def analyze_sentiment(text: str) -> dict:
    """Analyzes the sentiment of given text.
    
    Args:
        text: The text to analyze
        
    Returns:
        A dictionary with sentiment score and label
    """
    # Your implementation
    if len(text) > 10:
        return {"score": 0.8, "label": "positive"}
    return {"score": 0.3, "label": "neutral"}
```

2. **Refresh the Knowledge Hub** (one-time):
```bash
rb-refresh --workspace .
```

3. **Use Immediately** in prompts:
```
"Analyze the sentiment of these customer reviews..."
```

The agent will automatically discover and use `analyze_sentiment()`.

### Tool Discovery Mechanics

The discovery process:
1. 🔍 Scans `engine/repobrain_engine/tools/` for all `.py` files
2. 📋 Indexes all top-level functions
3. 📚 Extracts docstrings for help text
4. 🔗 Registers public module-level functions with the agent

### Tool Guidelines

**Function Signatures:**
```python
# ✅ Good - clear parameters and return type
def fetch_weather(city: str, unit: str = "celsius") -> dict:
    """Fetch weather data for a city."""
    pass

# ✅ Good - use type hints
def parse_json(data: str) -> dict:
    """Parse JSON string."""
    pass

# ❌ Avoid - ambiguous parameters
def process(x, y, z):
    pass

# ❌ Avoid - no docstring
def calculate_tax_rate(amount):
    pass
```

**Docstring Format:**
```python
def my_tool(param1: str, param2: int) -> str:
    """One-line summary of what the tool does.
    
    Longer description explaining behavior, edge cases,
    and important details for the agent.
    
    Args:
        param1: Description of param1
        param2: Description of param2
        
    Returns:
        Description of return value
        
    Raises:
        ValueError: When something is invalid
    """
```

### Multiple Files Example

```
engine/repobrain_engine/tools/
├── sentiment_analyzer.py
│   └── analyze_sentiment()
├── data_processor.py
│   ├── parse_csv()
│   ├── clean_data()
│   └── validate_schema()
└── api_client.py
    ├── fetch_api_data()
    └── post_request()
```

All 7 functions are automatically discovered and available to the agent!

## 🎓 Auto Skill Discovery

Drop a folder under `engine/repobrain_engine/skills/` with `SKILL.md` and optional `tools.py`, and the agent will load both:
- Skill docs from `SKILL.md` into prompt context
- Public functions from `tools.py` as callable tools

### Built-in Example: `agent-repo-init`

This repository includes:
- `engine/repobrain_engine/skills/agent-repo-init/`: in-agent skill integration (`init_agent_repo`)
- `skills/agent-repo-init/`: portable skill package with script runner

`agent-repo-init` supports:
- `quick` mode: clean scaffold
- `full` mode: scaffold + runtime profile defaults (`.env`, mission, context profile, init report)

Use it to create a clean project copy from this template without inheriting local runtime state (for example `.git`, caches, local virtual environments, and runtime memory files).

## 📚 Context Selection for Questions

RepoBrain's ask pipeline selects supported sources; it does not automatically inject arbitrary `.context/*.md` files into every prompt. It can include published knowledge such as structure and conventions, workspace-root `CONTEXT.md` and `AGENTS.md`, and memory entries. Selection depends on availability, the question and a character budget; a file may be omitted when the budget is exhausted.

For example, add project guidance at the workspace root:

```bash
if [ ! -e CONTEXT.md ] && [ ! -L CONTEXT.md ]; then
  (set -C; cat > CONTEXT.md <<'EOF'
# Project guidance
Use Google-style docstrings.
EOF
  )
fi
rb-ask --workspace . "Where is the API implemented?"
```

The ask context builder can select this file when it fits the budget. Host/runtime context profiles created by scaffolding are separate from the sources selected by RepoBrain's ask pipeline; creating a profile does not make arbitrary Markdown files automatic ask context.

## 🎓 Best Practices

### For Tool Discovery
- 📝 Always include docstrings
- 🏷️ Use type hints for clarity
- 🎯 One function per responsibility
- ❌ Avoid wildcard imports in tool files

## 🔄 Hot Reload

Tools are discovered at agent startup, so after changing `engine/repobrain_engine/tools/` you should restart the agent.
Ask context is selected from supported sources within its budget.

## 🐛 Troubleshooting

### Tools not appearing
```bash
# 1. Check file is in engine/repobrain_engine/tools/
ls -la engine/repobrain_engine/tools/

# 2. Verify it's valid Python
python -m py_compile engine/repobrain_engine/tools/my_tool.py

# 3. Check for syntax errors
python -c "import repobrain_engine.tools.my_tool"

# 4. Refresh the knowledge hub
rb-refresh --workspace .
```

## 🚀 Advanced Features

- **Context Versioning**: Use git to track context changes
- **Conditional Context**: Load context based on task type
- **Dynamic Tools**: Generate tools from schemas
- **Tool Composition**: Combine tools for complex workflows

---

**Next:** [Development Roadmap](ROADMAP.md) | [Full Index](README.md)
