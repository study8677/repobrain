<div align="center">

<img src="docs/assets/logo.svg" width="76" alt="RepoBrain"/>

# RepoBrain

**Trace a change across Git repos in one local query.**

Give Codex and Claude Code the callers, handlers, and event consumers behind a change, with source files and line numbers.

[Quick start](#quick-start) · [Multi-repo guide](docs/en/AGENT_CONTEXT.md) · [中文](README_CN.md) · [Español](README_ES.md)

</div>

<img src="docs/assets/impact.svg" alt="Changing issue_refund could affect the web caller and the worker that subscribes to refund.approved.v2." width="980"/>

Two workers define `credit()`. Only one subscribes to `refund.approved.v2`. The [four-repo example](docs/examples/refund_demo.py) shows how your agent can pick the right file to inspect before changing the API.

## Quick start

With Python 3.10+, Git and [pipx](https://pipx.pypa.io/), run the example from this checkout. **No API key, initial indexing or MCP server required.**

```bash
git clone https://github.com/study8677/repobrain.git
cd repobrain
pipx install ./engine
python docs/examples/refund_demo.py
```

The demo creates four temporary Git repositories, runs `rb-context --impact` and summarizes its JSON output. It leaves your projects untouched.

<details>
<summary>Watch the command run</summary>

<img src="docs/assets/demo.gif" width="900" alt="Terminal recording of the local refund impact query"/>

</details>

### Try it on your code

Replace the paths and symbol with your own. For a single repository, run `rb-context --anchor myFunction` inside it.

```bash
rb-context --workspace ./web --workspace ./api --workspace ./worker \
  --anchor issue_refund --impact
```

Your agent gets candidate relationships and source references. It can expand multiple references in one follow-up. For regular use, [save a project manifest](docs/en/AGENT_CONTEXT.md) instead of repeating paths.

## What your agent can check

- **Who calls this endpoint?** Find HTTP callers by method and path or gRPC callers by service and method.
- **Who consumes this event?** Match literal topics across repositories. Check routing and broker configuration before assuming delivery.
- **Does this still match my branch?** Compare each repo’s Git HEAD, knowledge version and working tree. If one checkout is missing, the others still return evidence with `partial: true`.

## Support Matrix

| Host | How to use RepoBrain |
|---|---|
| Claude Code, Codex CLI | [Install the plugin](INSTALL.md) to let your agent discover the [context skill](skills/rb-context/SKILL.md). |
| Cursor, Windsurf, Gemini CLI, VS Code + Copilot, Cline, Aider, DeepSeek Harness | Use the CLI, optional IDE instructions or MCP where supported. |
| Scripts and other agents | Read JSON from `rb-context`. MCP-only hosts can use `get_context` on one `rb-mcp --project shop.json` server. |

## Benchmark

The September 2026 [Q&A evaluation](benchmarks/codegraph-comparison/results/latest-v2-full-report.md) compared 60 runs per tool across Flask, ripgrep, Vite and Prometheus. It measured the earlier model-backed workflow. The new local `rb-context` query was outside that test.

| Metric | RepoBrain | CodeGraph + Trae |
|---|---:|---:|
| Blind-judge weighted semantic accuracy | **95.83%** | 84.17% |
| Successful queries | **60/60** | 53/60 |
| Evidence-mention recall | 75.0% | **79.8%** |
| Cold build time | 7,420.63 s | **9.58 s** |

RepoBrain generated knowledge documents during the cold build. CodeGraph built a static graph and was the only tool to produce usable results on the separate Grafana stress test.

## How it works

`rb-context` checks live files and available indexes locally, without another model call. Each checkout keeps its own Git history and optional `.repobrain/` knowledge store. A query can follow up to two static contract hops. Dynamic routes and custom wrappers may need manual inspection.

- **Index a clean checkout** with `rb-refresh --scan-only` or check a project's versions with `rb-refresh --project shop.json --status`.
- **Get a generated answer** by [configuring a backend](INSTALL.md), running `rb-refresh`, then asking `rb-ask "How does authentication work?"`.
- **Use an installation assistant** with [AI_INSTALL.md](AI_INSTALL.md). Existing projects can skip `rb init`.

[Architecture](docs/en/SWARM_PROTOCOL.md) · [Project philosophy](docs/en/PHILOSOPHY.md) · [Quick-start guide](docs/en/QUICK_START.md)

## Documentation

- [Installation and troubleshooting](INSTALL.md)
- [Commands, JSON, and optional integrations](docs/en/USAGE.md)
- [Knowledge generation and Q&A architecture](docs/en/SWARM_PROTOCOL.md)
- [External MCP tools](docs/en/MCP_INTEGRATION.md) · [Sandbox configuration](docs/en/SANDBOX.md)
- [Release changes](CHANGELOG.md)
- Full documentation: [English](docs/en/README.md) · [中文](docs/zh/README.md) · [Español](docs/es/README.md)

**NLPM Audit Feedback** — Improved by [NLPM](https://github.com/xiaolai/nlpm-for-claude), a natural-language programming linter by [xiaolai](https://github.com/xiaolai).

---

## Contributing

Ideas are contributions too! Open an [issue](https://github.com/study8677/repobrain/issues) to report bugs, suggest features, or propose architecture.

## Contributors

<table>
  <tr>
    <td align="center" width="20%">
      <a href="https://github.com/Lling0000">
        <img src="https://github.com/Lling0000.png" width="80" /><br/>
        <b>⭐ Lling0000</b>
      </a><br/>
      <sub><b>Major Contributor</b> · Creative suggestions · Project administrator · Project ideation & feedback</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/h13181278389">
        <img src="https://github.com/h13181278389.png" width="80" /><br/>
        <b>h13181278389</b>
      </a><br/>
      <sub><b>Core Contributor</b> · Thank you for your support, feedback, and contributions to RepoBrain</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/flyw1015">
        <img src="https://github.com/flyw1015.png" width="80" /><br/>
        <b>flyw1015</b>
      </a><br/>
      <sub><b>Core Contributor</b> · Thank you for your support, feedback, and contributions to RepoBrain</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/devalexanderdaza">
        <img src="https://github.com/devalexanderdaza.png" width="80" /><br/>
        <b>Alexander Daza</b>
      </a><br/>
      <sub>Sandbox MVP · OpenSpec workflows · Technical analysis docs · PHILOSOPHY</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/chenyi">
        <img src="https://github.com/chenyi.png" width="80" /><br/>
        <b>Chen Yi</b>
      </a><br/>
      <sub>First CLI prototype · 753-line refactor · DummyClient extraction · Quick-start docs</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="20%">
      <a href="https://github.com/Subham-KRLX">
        <img src="https://github.com/Subham-KRLX.png" width="80" /><br/>
        <b>Subham Sangwan</b>
      </a><br/>
      <sub>Dynamic tool & context loading (#4) · Multi-agent swarm protocol (#3)</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/shuofengzhang">
        <img src="https://github.com/shuofengzhang.png" width="80" /><br/>
        <b>shuofengzhang</b>
      </a><br/>
      <sub>Memory context window fix · MCP shutdown graceful handling (#28)</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/goodmorning10">
        <img src="https://github.com/goodmorning10.png" width="80" /><br/>
        <b>goodmorning10</b>
      </a><br/>
      <sub>Enhanced <code>rb ask</code> context loading — added CONTEXT.md, AGENTS.md, and memory/*.md as context sources (#29)</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/abhigyanpatwari">
        <img src="https://github.com/abhigyanpatwari.png" width="80" /><br/>
        <b>Abhigyan Patwari</b>
      </a><br/>
      <sub>Code knowledge graph integration for <code>rb ask</code> — symbol search, call graphs, and impact analysis</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/BBear0115">
        <img src="https://github.com/BBear0115.png" width="80" /><br/>
        <b>BBear0115</b>
      </a><br/>
      <sub>Skill packaging & KG retrieval enhancements · Multi-language README sync (#30)</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="20%">
      <a href="https://github.com/SunkenCost">
        <img src="https://github.com/SunkenCost.png" width="80" /><br/>
        <b>SunkenCost</b>
      </a><br/>
      <sub><code>rb clean</code> command · <code>__main__</code> entry-point guard (#37)</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/aravindhbalaji04">
        <img src="https://github.com/aravindhbalaji04.png" width="80" /><br/>
        <b>Aravindh Balaji</b>
      </a><br/>
      <sub>Unified instruction surface around <code>AGENTS.md</code> (#41)</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="20%">
      <a href="https://github.com/xiaolai">
        <img src="https://github.com/xiaolai.png" width="80" /><br/>
        <b>xiaolai</b>
      </a><br/>
      <sub><a href="https://github.com/xiaolai/nlpm-for-claude">NLPM</a> audit feedback · Skill frontmatter fixes · Dependency hygiene review (#51, #52, #53)</sub>
    </td>
  </tr>
</table>

## Community links

The maintainer uses [TeamoRouter](https://teamorouter.com/?i=e188641773) for model-backed workflows. [Setup notes](https://github.com/xixiaoyao/openrouter-api-key). This optional service is independent of local context queries.

## Star History

[![Star History Chart](https://api.star-history.com/svg?repos=study8677/repobrain&type=Date)](https://star-history.com/#study8677/repobrain&Date)

## License

MIT License. See [LICENSE](LICENSE) for details.

---

<div align="center">

**[📚 Full Documentation →](docs/en/)**

Friendly Link: [LINUX DO](https://linux.do/)

</div>

<sub>Formerly Antigravity Workspace Template.</sub>
