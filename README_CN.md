<div align="center">

<img src="docs/assets/logo.svg" width="76" alt="RepoBrain"/>

# RepoBrain

**改动一个接口，哪些仓库会受影响？一次本地查询就能找到线索。**

让 Codex 和 Claude Code 找到调用方、接口实现和消息消费者，直接定位到源码文件和行号。

[快速开始](#快速开始) · [多仓指南](docs/zh/AGENT_CONTEXT.md) · [English](README.md) · [Español](README_ES.md)

</div>

<img src="docs/assets/impact.svg" alt="退款 API 的潜在影响范围包括发起请求的前端和订阅 v2 事件的后台服务" width="980"/>

两个后台服务都有 `credit()`，但只有一个订阅了 `refund.approved.v2`。在这个[四仓示例](docs/examples/refund_demo.py)里，Agent 可以根据事件版本排除旧服务，再打开真正相关的代码。

## 快速开始

准备好 Python 3.10+、Git 和 [pipx](https://pipx.pypa.io/)，就可以运行示例。**无需 API Key，无需先建库，也无需启动 MCP。**

```bash
git clone https://github.com/study8677/repobrain.git
cd repobrain
pipx install ./engine
python docs/examples/refund_demo.py
```

脚本在临时目录里创建四个独立 Git 仓库，实际执行 `rb-context --impact` 并精简展示返回的 JSON。不会改动你的业务仓库。

<details>
<summary>查看真实终端录屏</summary>

<img src="docs/assets/demo.gif" width="900" alt="本地运行退款影响分析的终端录屏"/>

</details>

### 换成自己的项目

把下面的路径和函数名换成项目里的实际值。单仓场景下，在仓库中运行 `rb-context --anchor myFunction` 即可。

```bash
rb-context --workspace ./web --workspace ./api --workspace ./worker \
  --anchor issue_refund --impact
```

Agent 先拿到可能的关联和源码位置，需要更多细节时可以一次展开多条引用。常用的仓库组合可以[保存成一份项目清单](docs/zh/AGENT_CONTEXT.md)，后续无需反复传路径。

## Agent 可以查什么

- **谁在调用这个接口？** 按 HTTP 方法和路径，或 gRPC 服务名和方法名，查找调用方及实现线索。
- **谁会收到这条事件？** 按主题和版本查找订阅者。要确认实际投递，还需核对消息系统配置和运行记录。
- **证据和当前分支一致吗？** 分别检查各仓的提交、知识版本和未提交改动。缺少某个仓库时，保留其余仓库的结果并标记 `partial: true`。

## 接入方式

| 环境 | 使用方式 |
|---|---|
| Claude Code、Codex CLI | [安装插件](INSTALL.md)，让模型按任务选择 [rb-context 技能](skills/rb-context/SKILL.md)。 |
| Cursor、Windsurf、Gemini CLI、VS Code + Copilot、Cline、Aider、DeepSeek Harness | 按宿主支持情况使用 CLI、可选规则文件或 MCP。 |
| 脚本和其他 Agent | 直接读取 `rb-context` 的 JSON。仅支持 MCP 时，配置一个 `rb-mcp --project shop.json` 即可调用 `get_context`。 |

## 历史评测

2026 年 9 月的[代码问答评测](benchmarks/codegraph-comparison/results/latest-v2-full-report.zh-CN.md)在 Flask、ripgrep、Vite 和 Prometheus 上为每个工具执行了 60 次查询。结果对应当时使用模型的问答流程，未评测新版 `rb-context`。

| 指标 | RepoBrain | CodeGraph + Trae |
|---|---:|---:|
| 盲评加权语义正确率 | **95.83%** | 84.17% |
| 成功查询 | **60/60** | 53/60 |
| 证据提及召回率 | 75.0% | **79.8%** |
| 首次构建耗时 | 7,420.63 秒 | **9.58 秒** |

RepoBrain 首次构建时生成了知识文档，CodeGraph 构建了静态代码图。单独的 Grafana 压力测试中，只有 CodeGraph 产出了可用结果。

## 工作原理

`rb-context` 在本地检索当前源码和可用索引，不额外调用模型。每个仓库保留自己的 Git 历史和可选的 `.repobrain/` 知识库。一次查询最多沿静态契约追踪两跳，动态路由和自定义封装仍需核对。

- **建立静态索引**　工作区干净时执行 `rb-refresh --scan-only`。查看项目各仓状态用 `rb-refresh --project shop.json --status`。
- **让 RepoBrain 生成独立回答**　[配置模型](INSTALL.md)并运行 `rb-refresh` 后，执行 `rb-ask "登录认证是怎么实现的？"`。
- **让 AI 助手安装**　把 [AI_INSTALL.md](AI_INSTALL.md) 交给助手。已有项目可以跳过 `rb init`。

[架构说明](docs/zh/SWARM_PROTOCOL.md) · [项目理念](docs/zh/PHILOSOPHY.md) · [快速上手](docs/zh/QUICK_START.md)

## 详细文档

- [安装与故障排查](INSTALL.md)
- [完整命令、JSON 和可选集成](docs/zh/USAGE.md)
- [知识生成与问答架构](docs/zh/SWARM_PROTOCOL.md)
- [外部 MCP 工具](docs/zh/MCP_INTEGRATION.md) · [沙盒配置](docs/zh/SANDBOX.md)
- [版本变更](CHANGELOG.md)
- 文档首页：[中文](docs/zh/README.md) · [English](docs/en/README.md) · [Español](docs/es/README.md)

**NLPM 审计反馈** —— 本仓库受益于 [xiaolai](https://github.com/xiaolai) 的 [NLPM](https://github.com/xiaolai/nlpm-for-claude)，它是面向 Claude Code 插件、skills 和 agent 定义的自然语言编程 linter。它的审计帮助发现了 skill frontmatter 和依赖版本卫生方面的真实改进点。

---

## 贡献

创意也是贡献！欢迎在 [issue](https://github.com/study8677/repobrain/issues) 中报告 bug、提出建议或提交架构方案。

## 贡献者

<table>
  <tr>
    <td align="center" width="20%">
      <a href="https://github.com/Lling0000">
        <img src="https://github.com/Lling0000.png" width="80" /><br/>
        <b>⭐ Lling0000</b>
      </a><br/>
      <sub><b>主要贡献者</b> · 创意建议 · 项目管理员 · 项目构想与反馈</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/h13181278389">
        <img src="https://github.com/h13181278389.png" width="80" /><br/>
        <b>h13181278389</b>
      </a><br/>
      <sub><b>核心贡献者</b> · 感谢你对 RepoBrain 的支持、反馈与贡献</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/flyw1015">
        <img src="https://github.com/flyw1015.png" width="80" /><br/>
        <b>flyw1015</b>
      </a><br/>
      <sub><b>核心贡献者</b> · 感谢你对 RepoBrain 的支持、反馈与贡献</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/devalexanderdaza">
        <img src="https://github.com/devalexanderdaza.png" width="80" /><br/>
        <b>Alexander Daza</b>
      </a><br/>
      <sub>沙盒 MVP · OpenSpec 工作流 · 技术分析文档 · PHILOSOPHY</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/chenyi">
        <img src="https://github.com/chenyi.png" width="80" /><br/>
        <b>Chen Yi</b>
      </a><br/>
      <sub>首个 CLI 原型 · 753 行重构 · DummyClient 提取 · 快速开始文档</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="20%">
      <a href="https://github.com/Subham-KRLX">
        <img src="https://github.com/Subham-KRLX.png" width="80" /><br/>
        <b>Subham Sangwan</b>
      </a><br/>
      <sub>动态工具与上下文加载 (#4) · 多 Agent Swarm 协议 (#3)</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/shuofengzhang">
        <img src="https://github.com/shuofengzhang.png" width="80" /><br/>
        <b>shuofengzhang</b>
      </a><br/>
      <sub>记忆上下文窗口修复 · MCP 关闭优雅处理 (#28)</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/goodmorning10">
        <img src="https://github.com/goodmorning10.png" width="80" /><br/>
        <b>goodmorning10</b>
      </a><br/>
      <sub>增强 <code>rb ask</code> 上下文加载 — 新增 CONTEXT.md、AGENTS.md 和 memory/*.md 作为上下文来源 (#29)</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/abhigyanpatwari">
        <img src="https://github.com/abhigyanpatwari.png" width="80" /><br/>
        <b>Abhigyan Patwari</b>
      </a><br/>
      <sub>代码知识图谱原生集成到 <code>rb ask</code>，提供符号搜索、调用图和影响分析</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/BBear0115">
        <img src="https://github.com/BBear0115.png" width="80" /><br/>
        <b>BBear0115</b>
      </a><br/>
      <sub>技能封装与知识图谱检索增强 · 多语言 README 同步更新 (#30)</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="20%">
      <a href="https://github.com/SunkenCost">
        <img src="https://github.com/SunkenCost.png" width="80" /><br/>
        <b>SunkenCost</b>
      </a><br/>
      <sub><code>rb clean</code> 清理命令 · <code>__main__</code> 入口保护 (#37)</sub>
    </td>
    <td align="center" width="20%">
      <a href="https://github.com/aravindhbalaji04">
        <img src="https://github.com/aravindhbalaji04.png" width="80" /><br/>
        <b>Aravindh Balaji</b>
      </a><br/>
      <sub>统一指令层围绕 <code>AGENTS.md</code> (#41)</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="20%">
      <a href="https://github.com/xiaolai">
        <img src="https://github.com/xiaolai.png" width="80" /><br/>
        <b>xiaolai</b>
      </a><br/>
      <sub><a href="https://github.com/xiaolai/nlpm-for-claude">NLPM</a> 审计反馈 · Skill frontmatter 修复 · 依赖版本卫生审查 (#51, #52, #53)</sub>
    </td>
  </tr>
</table>

## Star History

[![Star History Chart](https://api.star-history.com/svg?repos=study8677/repobrain&type=Date)](https://star-history.com/#study8677/repobrain&Date)

## 许可证

MIT License. 详见 [LICENSE](LICENSE)。

---

<div align="center">

**[📚 查看完整文档 →](docs/zh/)**

*为 AI 原生开发时代而构建*

友情链接：[LINUX DO](https://linux.do/)

</div>

<sub>原名 Antigravity Workspace Template。</sub>
