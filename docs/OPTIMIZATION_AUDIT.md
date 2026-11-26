# RepoBrain 优化清单（精简大白话版）

> 基于 `main` 分支 `c42c599` 梳理，只保留真正影响体验和稳定性的问题，按重要程度排好顺序。

---

## 已完成：不再“出错就偷偷糊弄过去”

- [x] **删掉 1,500+ 行历史兜底代码和假文档回退**：
  - 刷新失败时不再生成“只有文件名”的假知识文档；
  - 问答超时或模型出错时直接报错，不再拼凑旧片段装作回答成功；
  - 请求沙箱（`microsandbox`）不可用或填错类型时直接报错，不再偷偷降级到宿主机直接执行；
  - 收紧了大量吞掉真实 Bug 的 `except Exception`。

---

## 接下来按顺序做这 4 件事

### 1. 先修容易出 Bug 的隐患（已完成 ✅）

- [x] **补齐 Windows 中文乱码坑（全部 18 处）**：新增统一 `run_git()` UTF-8 封装并全量替换，其余 3 处子进程调用补齐 UTF-8 编码，并在 `.github/workflows/test.yml` 增加 `windows-test` CI 任务。
- [x] **修刷新锁的并发漏洞 & 统一原子写**：`storage.py` 改用 OS 级非阻塞文件锁（POSIX `flock` / Windows `msvcrt.locking`），`promote_generation` 与 `write_run_record` 统一走 `atomic_write_json` / `atomic_write_text`。
- [x] **给生成 `map.md` 加上并发限流**：`_generate_map_md` 多批次并发受 `RB_API_CONCURRENCY` 信号量控制。
- [x] **把重复写的工具收口 & 消除全局环境污染**：`redact_secrets` 统一收口到 `_utils.py`；刷新重试复用 `_providers.is_retryable_provider_error`；`_providers.py` 故障切换改为协程隔离的 `ContextVar`，不再修改全局 `os.environ`。

---

### 2. 解决“用久了越跑越慢、越占硬盘”（已完成 ✅）

- [x] **历史版本硬链接复用 + 自动清理旧版本（GC）**：`storage.py` 克隆旧版本时对 `agents/*.md` 优先硬链接省空间，并在 `promote_generation` 后自动执行 `prune_generations`（默认保留最近 `RB_KEEP_GENERATIONS=10` 个已发布版本 + 活跃版本 + 有效恢复任务）。
- [x] **提问前选版本提速**：`versions.py` 合并单次遍历，用单次 `git rev-list` 批量计算祖先距离并按距离由近及远校验首个健康版本；`refresh_lifecycle.valid_artifact` 改为分块轻量判空。
- [x] **本地 CLI 单文档直通 + 工作区 diff 提速**：`ask_pipeline.py` 单文档项目免去额外一次 Host CLI 路由冷启动（并支持 `RB_HOST_INLINE_MAX_CHARS` 内联阈值）；`working_context.py` 排除常见 lockfile 且先截断窗口再脱敏。

---

### 3. 攻克“大仓库跑太慢、黑盒消耗”（核心项已完成 ✅）

- [x] **互不依赖的刷新阶段并行跑**：`refresh_pipeline.py` 将 `conventions`（LLM）与本地 `structure`/`knowledge_graph`/`indexes` 并行执行，将 `module_docs` 与 `git_insights` 并行执行。
- [x] **补上刷新耗时与 Token 消耗统计**：`RefreshStatus` 新增 `duration_seconds`、`stage_durations_seconds`、`token_usage`、`stage_token_usage`，在 `status.json` 与 `format_refresh_result` 中自动展示。
- [x] **优化小文件分组上限**：`module_grouping.py` 将 `MAX_FILES_PER_GROUP` 从写死 20 提升为默认 50（支持 `RB_MAX_FILES_PER_GROUP` 配置，仍受 30K token 预算约束），大幅减少大仓库小文件目录的分组碎片。
- [ ] *可选后续*：超大仓库显式开关控制 `degraded` 局部发布（默认保持严格全成功发布）。

---

### 4. 中长期升级：搜得更快、语言更全、代码更清爽（核心项已完成 ✅）

- [x] **代码搜索接入 `rg` / `git grep` + 流式 `read_file`**：`ask_tools.py` 的 `search_code` 优先调用 `rg`，其次 `git grep`，最后优化的 Python 遍历（跳过二进制与 >2MB 大文件）；`read_file` 改为流式按行读取。
- [x] **支持更多编程语言（Rust / Java / C / C++ / C# / Ruby / Kotlin / PHP / Swift）**：新增 `language_adapters/treesitter_adapter.py` 基于 `tree-sitter-language-pack` 统一解析 9 种主流语言的类型、函数、导入与入口符号，并在 `language_adapters/__init__.py` 自动注册。
- [x] **给两个超大文件瘦身**：将 `ask_pipeline.py` 拆分为 `ask_pipeline.py` + `ask_context.py` + `ask_retrieval.py`；将 `refresh_pipeline.py` 拆分为 `refresh_pipeline.py` + `refresh_state.py` + `refresh_artifacts.py`，保持所有公开与内部符号向后兼容。
- [ ] *可选后续*：归档仓库中未跟踪的旧实验评测数据目录。
