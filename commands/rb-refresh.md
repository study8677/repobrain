---
description: Automatically build, update, or resume the project knowledge base. / 自动构建、更新或续跑项目知识库。
allowed-tools: ["Bash"]
---

Run the RepoBrain CLI in the current project directory:

```bash
rb-refresh
```

`--workspace` defaults to the current directory. The engine automatically selects
first construction, a matching interrupted task, an incremental update, or an
already-current result. It requires a clean Git worktree and uses committed code.
Choose the mode from the complete argument list:

- With neither `--full` nor `--status`, run `rb-refresh` for automatic selection.
- With `--full` and without `--status`, run `rb-refresh --full` to force a new
  complete rebuild.
- With `--status` and without `--full`, run `rb-refresh --status` to report Git
  and knowledge versions without refreshing.
- For `--status --full` or `--full --status`, do not remove either flag and do not
  start a rebuild. Run the command with both flags and report the CLI rejection:
  `--status cannot be combined with --full`.

Forward unsupported arguments to the CLI so removed or misspelled options are
rejected; do not translate them to a different refresh mode.

在当前项目目录运行 `rb-refresh` 即可；`--workspace` 默认当前目录。引擎自动选择
首次构建、匹配的中断续跑、增量更新或已是最新。要求 Git 工作区干净，只处理已提交
代码。请根据完整参数判断模式：

- 不含 `--full` 和 `--status` 时，运行 `rb-refresh` 自动选择刷新方式。
- 只有 `--full`、没有 `--status` 时，运行 `rb-refresh --full`，强制新建完整重建任务。
- 只有 `--status`、没有 `--full` 时，运行 `rb-refresh --status`，只报告 Git 和知识库版本。
- 遇到 `--status --full` 或 `--full --status` 时，不要删除任一参数，也不要开始重建；
  应保留两个参数运行，并报告 CLI 拒绝信息：`--status cannot be combined with --full`。

其他参数交给 CLI 检查，禁止将不支持的参数悄悄转换成其他刷新方式。

If `rb-refresh` is not found, explain that the engine CLI is missing and suggest:

如果找不到命令，提示安装 engine CLI：

```bash
pipx install "git+https://github.com/study8677/repobrain.git#subdirectory=engine"
```

Report whether this run builds, resumes, updates, skips, or fails. Full builds
can take several minutes. Never treat a failed result as a successful refresh.

Completed local generations are selected by Git commit. Switching back to a
previously indexed commit reuses its compatible knowledge without model calls;
new commits update from a usable ancestor rather than another branch's tip.

简洁说明此次是构建、续跑、更新、跳过还是失败。完整构建可能需要几分钟，失败时
不能声称知识库已经更新。
