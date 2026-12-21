# RepoBrain CLI

Lightweight CLI for injecting RepoBrain context files and offline project
memory helpers into any repository. Install `engine/` as well when you need the
`rb-refresh`, `rb-ask`, and `rb-mcp` knowledge-engine runtime.

```bash
rb init <target_dir>
rb doctor --workspace <project>
```

Doctor runs offline. Use `rb doctor --check-provider` only to probe the
configured ask backend. It never launches a generic runner for a probe.

With the engine installed, `rb refresh --facts` uses the configured model to
build source-linked knowledge. Then `rb context "How does checkout work?"`
retrieves a local `context.v2` response. Add `--project shop.json` to both
commands for a trusted project. `rb ask "..." --project shop.json` explicitly
sends selected evidence to the invoking workspace's model.
