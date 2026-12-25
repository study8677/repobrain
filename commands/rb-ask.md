---
description: Ask a question about the current project's codebase via the repobrain knowledge hub. / 通过 repobrain 知识库询问当前项目代码。
allowed-tools: ["Bash"]
---

Run the RepoBrain CLI for the current workspace:

通过 RepoBrain CLI 询问当前工作区：

The engine prefers knowledge for HEAD, otherwise a compatible ancestor on the
current history. Uncommitted edits are allowed: use knowledge as background,
inspect current source for changed behavior, and keep freshness notices. Never
use unrelated sibling knowledge or automatically start a refresh. If no usable
knowledge exists on current history, report the `rb-refresh` hint.

允许边改边问。引擎优先读当前提交的知识，没有时读当前分支祖先版本；旧知识作为背景，
修改处以当前源码为准，保留时效提示。不要借用其他分支独有的知识，也不要自动刷新。
当前历史上没有可用知识时，再提示先运行 `rb-refresh`。

> $ARGUMENTS

Use Bash:

```bash
RB_ASK_TIMEOUT_SECONDS="${RB_ASK_TIMEOUT_SECONDS:-120}" rb-ask "$ARGUMENTS" --workspace "$PWD"
```

If `.env` sets `RB_HOST_RUNNER` (`codex` or `generic`), the same command drives
the user's local logged-in CLI (Codex / Trae / Claude / …) for `rb-ask` instead
of an API key. The same host-runner backend also powers `rb-refresh` (tool-free
stages run through the CLI; conventions and git insights degrade to
deterministic output).

如果 `.env` 设置了 `RB_HOST_RUNNER`（`codex` 或 `generic`），同一个命令会通过
用户本机已登录的 CLI（Codex / Trae / Claude / …）运行 `rb-ask`，不走 API key。
同一套 host-runner 后端也支撑 `rb-refresh`（无工具阶段走 CLI，conventions 与
git insights 降级为确定性产物）。

To switch runners for a single question without changing the project `.env`,
define named profiles in `~/.config/repobrain/profiles.json` (override the path
with `RB_RUNNER_PROFILES`) and pass `--profile`:

```json
{
  "codex": {"runner": "codex", "model": "gpt-5.3-codex-spark"},
  "agy": {
    "runner": "generic",
    "command": "agy exec --prompt {prompt_file}",
    "output_mode": "stdout"
  }
}
```

```bash
rb-ask --profile codex "Where does the cart reject a duplicate request?"
rb-ask --profile agy "Where does the cart reject a duplicate request?"
rb-ask "Where does the cart reject a duplicate request?"
```

A profile accepts `runner`, `model`, `command`, `output_mode`,
`timeout_seconds` and `max_context_chars`; fields it leaves out keep their
configured values, with one exception: a profile that selects `generic` must
name its own `command`, because the workspace `RB_HOST_COMMAND` is not
inherited for it. The last call above uses the unchanged defaults, and
`rb-refresh` is never affected. The file is user-owned and holds no
credentials: it only selects a local CLI you have already installed.

只切换一次提问使用的 runner、又不想改项目 `.env` 时，可以在
`~/.config/repobrain/profiles.json`（用 `RB_RUNNER_PROFILES` 改路径）里定义命名
profile，然后加 `--profile`。profile 支持 `runner`、`model`、`command`、
`output_mode`、`timeout_seconds`、`max_context_chars`，没写的字段沿用原有配置；
例外是选了 `generic` 的 profile 必须自己写 `command`，不会沿用工作区的
`RB_HOST_COMMAND`。不带 `--profile` 的调用和 `rb-refresh` 都不受影响。

使用 Bash：

```bash
RB_ASK_TIMEOUT_SECONDS="${RB_ASK_TIMEOUT_SECONDS:-120}" rb-ask "$ARGUMENTS" --workspace "$PWD"
```

If `rb-ask` is not found, tell the user the engine CLI is not installed and suggest:

如果找不到 `rb-ask`，说明 engine CLI 尚未安装，建议用户运行：

```bash
pipx install "git+https://github.com/study8677/repobrain.git#subdirectory=engine"
```

Prefer `rb-ask` over manual file search. If the answer returns insufficient detail, follow up with targeted Read/Grep.

优先使用 `rb-ask`，不要先手动搜索文件。如果返回的信息不够，再用有目标的 Read/Grep 补充。
