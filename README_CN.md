# RepoBrain

[English](README.md) · **中文** · [Español](README_ES.md) · [架构速览](ARCHITECTURE.md)

RepoBrain 是跨 IDE 的代码库知识引擎，让 AI 回答问题时有源码可查。

用自然语言写代码（Vibe Coding）时，你可以让 AI 先查清楚功能写在哪、谁在调用、
上次改动踩过什么坑。换个编辑器，仍然能查到同一份项目记录、文件路径和行号。

**踩坑记录只作提醒，绝不硬性拦截。** 是否采纳由你决定。这个流程无需安装
Git 钩子、增加审批或设置 CI 门禁。

## 快速开始

准备好 Python 3.10+ 和 Git，激活虚拟环境，在 RepoBrain 源码根目录运行以下命令。
也可以[让 AI 帮你安装](AI_INSTALL.md)。

```bash
python -m pip install ./cli ./engine
rb context --anchor ensure_clean_worktree
```

查看 JSON 的 `evidence` 字段，找到 `generation_snapshot.py` 中的函数定义和刷新流程
里的调用位置。本地查询无需 API 密钥、初始化或预先建索引。切换到自己的 Git 仓库后，
把示例里的函数名换成项目中的函数名或路由即可。

## 六个核心命令

| 命令 | 用途 |
| --- | --- |
| `rb init` | 按需添加编辑器指令。先用 `rb init . --dry-run` 预览。 |
| `rb refresh` | 在干净的 Git 工作区里为当前提交建索引，保存到 `.repobrain/`。首次建索引可加 `--scan-only`，无需模型。 |
| `rb context` | 在本地查找源码位置和相关测试。加 `--impact` 可追踪潜在调用方。 |
| `rb ask` | 让模型结合源码回答问题，并列出引用位置。 |
| `rb pitfall` | 记下问题现象、预防建议和相关代码，供下次修改时参考。 |
| `rb doctor` | 在本地检查安装情况、模型配置和知识库状态。 |

用 `rb pitfall add` 记录经验，`rb pitfall list` 查看已有记录，
`rb pitfall extract` 从 Git 历史中提取建议并预览。参见[踩坑记录示例](docs/zh/USAGE.md#踩坑记录示例)。
从旧版 CLI 升级？参见
[3.0 命令迁移与 MCP 兼容性说明](cli/README.md#upgrading-from-cli-2x)。

## 从一次提问到一条提醒

如需模型问答，先[配置模型后端](INSTALL.md)。刷新要求 Git 仓库至少有一次提交，
且工作区干净。以下示例在 RepoBrain 源码根目录运行。

```bash
rb refresh
rb ask "为什么刷新知识库需要干净的工作区？"
```

RepoBrain 根据已提交的代码构建知识库。可以把下面这条经验关联到对应源码，方便下次核对。

> 还有未提交的改动时，先用 `rb context` 查看当前代码，提交后再刷新。

## 支持的开发环境

| 开发环境 | 接入方式 |
| --- | --- |
| Claude Code、Codex CLI | [原生插件和斜杠命令](INSTALL.md) |
| Cursor、Windsurf、Gemini CLI、VS Code + Copilot、Cline、Aider、DeepSeek Harness | 共享指令文件、CLI 或 [MCP](INSTALL.md#optional-mcp-tools) |
| 脚本及其他智能体 | [本地 JSON 查询](docs/zh/AGENT_CONTEXT.md) 或 `rb-mcp` |

[使用指南](docs/zh/USAGE.md) · [基准测试](benchmarks/agent-context/README.md) · [参与开发](CONTRIBUTING.md) · [贡献者](docs/CONTRIBUTORS.md) · [MIT 许可证](LICENSE)
