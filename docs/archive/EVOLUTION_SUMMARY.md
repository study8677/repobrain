# RepoBrain 演进落地总结：活规则与防复发踩坑知识层 (`feat/living-rules-pitfalls-v1`)

> 历史记录。本文描述早期的拦截机制，当前设计以[架构说明](../../ARCHITECTURE.md)为准。

## v1.1 集成结果

**测试文件零 token 开销**。生成模块文档、事实和变更影响提示前，`rb-refresh` 在本地排除测试文件。测试代码仍可通过 `rb context` 检索。扫描、排序、踩坑提取和锚点维护共用 [`_source_paths.py`](../../engine/repobrain_engine/hub/_source_paths.py) 的路径边界判断，避免误判 `latest.py` 和 `Contest.java`。

**活知识维护**。三个[命令](../../cli/README.md#living-rules-and-pitfalls)在单仓模式下也提供 MCP 工具。

| CLI | MCP | 用途 |
| --- | --- | --- |
| `rb extract-pitfalls` | `extract_pitfalls` | 从本地 Git 修复记录生成仅含生产代码锚点的草稿。默认预览，草稿不计入复发次数。 |
| `rb diagnose` | `diagnose_living_knowledge` | 只读检查锚点漂移、过期、置信度和护栏同步状态。CLI 的 `--strict` 可用于 CI。 |
| `rb rebaseline` | `rebaseline_anchors` | 按 ID 或批量更新已复核的漂移锚点。写入前校验文件、行号、引文和符号。 |

旧记录混用测试与生产锚点时，诊断和重新校准只检查生产锚点。仅含测试锚点的记录会报错，防止丢失全部依据后仍被标为有效。

**修复 10 个公开问题**。上下文索引从 v11 升至 **v14**，旧索引中的匹配结果和空结果都会重新提取。

| 问题 | 修复内容 |
| --- | --- |
| #467、#432 | 识别带 UTF-8 BOM 的 Python 测试文件和通过明确导入别名发起的调用。 |
| #460、#456 | 解析带类型注解的 Python gRPC 客户端绑定，并在整个 Protobuf 文件内应用包声明。 |
| #450、#444 | 识别 Flask 的 `rule=` 路径以及 Go 和 Axios 的默认 GET 请求。 |
| #448 | 按目录和文件名边界判断测试路径，保留生产代码的正常排序。 |
| #443 | 双向匹配事件时分别核对消息代理、命名空间和集群，排除同名跨环境误匹配。 |
| #348、#298 | 补充 `rb context` 的证据选择参数说明，并验证预算裁剪后关联和影响索引仍指向正确证据。 |

**[离线基准](../../benchmarks/living-rules/README.md)通过率 100%**。运行 `python benchmarks/living-rules/run_benchmark.py`，共 **6/6 套、29/29 项**达标，未调用模型。新增两套评测覆盖多语言 Git 草稿、干扰项下的文件级提醒、锚点漂移、90 天置信度衰减与二次复发升级。原有评测中，召回精度与召回率均为 22/22，违规拦截为 9/9，合规样本误报为 0/3。

**集成验证**。引擎与 CLI 合计 1,683 项测试通过，另有 5 项子测试通过。唯一的预期失败是 Axios `baseURL` 路由解析问题（#195）。仓库契约检查通过。

---

## 一、背景与演进目标

基于 `/workspace/multi-triage/repobrain_audit/report.md` 对 `study8677/repobrain`（基线 `origin/main` = `ba30af83`）的全量源码与 PR 演进审计：
1. **收口能力边界，止住静态解析边缘内卷**：近期社区 PR 大量集中于多语言正则/词法契约抽取边缘 case，而历史遗留的 `memory.py`、`sandbox/` 等孤岛文件在运行时已无任何引用；同时 `.repobrain/rules.md` 与 `decisions/log.md` 在 `rb-context` 及 `rb-ask` 主链路中事实断联，`rb clean` 还会误删 `.repobrain/memory/`。
2. **回归核心壁垒——构建源码锚定的活规则与防复发踩坑知识层（Living Rules & Anti-Recurrence Pitfalls）**：聚焦原生模型单靠读当前代码快照无法获知的**隐性工程约束与历史踩坑教训**，通过 SHA-256 源码锚定、读时漂移/过期新鲜度校验、2 次复发自动升级硬护栏（Guardrail），并在 `rb-context`、`rb-ask`、CLI 与 MCP 全链路以**最高优先级**贯通读写与确定性拦截。

---

## 二、三阶段落地清单

### 阶段 1：主链路止血、死代码清理与边界收口（Commit `a005d0c2`）
- **修复版本化模式下 `rules.md` 读取路径**：`engine/repobrain_engine/hub/ask_context.py` 改为从 `control_root(workspace) / "rules.md"` 读取项目规则，避免激活 `.repobrain/generations/<gen>/` 后丢失根控制目录规则；新增 `engine/tests/test_ask_context_rules.py` 覆盖版本化生成目录模式（`knowledge_root != control_root`）。
- **收窄 `rb clean` 清理范围以保护用户记忆资产**：`cli/src/rb_cli/cli.py` 中 `clean_cmd` 仅清理 `artifacts/logs`，完整保留 `.repobrain/memory/`；同步更新 `docs/{en,zh,es}/USAGE.md`、`cli/tests/test_cli_clean.py` 与 `cli/tests/test_home_relative_workspace.py`，并修复无头 `TERM=dumb` 与 Python 3.13 下 `cli/tests/test_cli_force.py` 的平台兼容测试缺陷。
- **清理 0 运行时引用历史死代码**：移除 `engine/repobrain_engine/memory.py`、`engine/repobrain_engine/sandbox/*`、未引用的 `tools/{demo_tool,example_tool,execution_tool,memory_tools,ollama_local,openai_proxy}.py`、`scripts/demo_tools.py` 及其专属废弃单测（32 个文件变更，**净删 1,875 行**，同时完整保留 `engine/tests/test_path_resolution.py` 中存活的 `MCPClientManager` 测试）。
- **明确项目边界策略**：在 `CONTRIBUTING.md` 中新增 `Scope Policy`，明确优先接纳源码锚定规则、决策、踩坑护栏与评测改进，不再无上限扩张手写多语言词法边缘规则。

### 阶段 2：源码锚定活知识引擎与全链路最高优先级贯通

1. **核心引擎 `living_knowledge.py`（Commit `2448b1bb`）**
   - 新增 `engine/repobrain_engine/hub/living_knowledge.py`（及 25 项单测 `engine/tests/test_living_knowledge.py`），在 `control_root(workspace)`（`.repobrain/`）下统一管理 `pitfalls.jsonl`、`decisions.jsonl`、`guardrails.json`，并向后兼容 `rules.md` 与 `decisions/log.md`。
   - **安全与并发守卫**：全部写入经 `redact_secrets` 脱敏、OS 级阻塞文件锁（`living_knowledge.lock`）与 `atomic_write_text` / `atomic_write_json` 原子落盘；严格拒绝路径穿越、软链逃逸、越界行号与非法 `expires_at`；存储损坏显式抛出 `LivingKnowledgeError`（零静默吞错）。
   - **读时新鲜度契约（Freshness Contract）**：每个源码锚点记录 CRLF 归一化后的全文件 SHA-256、行号区间（兼容 `EvidenceSpan`）、引文与符号。每次校验读取动态计算有效状态，严格遵循优先级：`expired` > `needs_review`（文件变更/删除/引文符号丢失） > `graduated_to_guardrail` / `active`，并保留 `base_status`、`was_graduated`、`drift_reasons` 与显式告警，杜绝陈旧规则伪装成现行规则。
   - **中英双语 2 次复发自动升级硬护栏**：`record_pitfall` 支持精确 `pitfall_id` 匹配（显式 ID 严格隔离不回退）或同作用域中英双语相似度归并（加权字段 + 全文 Dice `>= 0.6`，防止仅共享标题前缀的不同 Bug 误合并；若第 2 次命中补充反引号反模式则自动采纳）。当 `recurrence_count >= 2`（或显式指定护栏）时自动升级为 `graduated_to_guardrail`，派生确定性 `forbidden_regex` 与 `scope_glob` 同步至 `.repobrain/guardrails.json`，由 `check_guardrails` 提供精准到 `file:line` 的门禁扫描（过期护栏自动停用并告警）。

2. **最高优先级接入 `rb-context`（Commit `ece66960`）**
   - 修改 `context_knowledge.py`、`context_packing.py`、`context_response.py`、`context_pipeline.py`，新增 `engine/tests/test_context_living_knowledge.py`（13 项单测）。
   - 在 `context.v1` 与 `context.v2`（含单仓与 `--project` 多仓 `--repo` 隔离）中，将 `living_knowledge` 紧随 `"schema"` 置于顶层 JSON 首字段（`priority="highest"`），先于代码证据与抽取声明打包；对泛化 `src/` 路径前缀做安全过滤防止跨子模块误召回。
   - 在紧凑字符预算下优先保护新鲜度告警与已毕业硬护栏（`[GUARDRAIL]`），`context.v2` 分页游标指纹自动纳入活知识文件哈希；无活知识文件的工作区保持 **0 字段变更、0 预算偏移** 的完全向后兼容。

3. **低摩擦 CLI 与 MCP 写入/门禁入口（Commit `051997e3`）**
   - **CLI（`cli/src/rb_cli/cli.py` + `cli/tests/test_living_knowledge_cli.py`）**：
     - 新增 `rb log-pitfall`：结构化记录踩坑并在第 2 次复发时展示自动升级硬护栏详情；空必填项返回退出码 `2`，引擎缺失显式报错返回退出码 `1`（无静默降级）。
     - 新增 `rb check-guardrails`：确定性护栏扫描门禁，`PASS` 退出码 `0`、`FAIL` 退出码 `1` 并输出违规 `file:line`、代码片段与预防规则，可直接接入 CI / pre-commit。
     - 升级 `rb log-decision`：在 100% 兼容原有参数与 `.repobrain/decisions/log.md` 双写镜像的基础上，结构化写入 `.repobrain/decisions.jsonl`（支持 `--title`、`--invariant`、`--scope`、`--anchor`、`--expires-at`、`--id`、`--json`）。
   - **MCP（`engine/repobrain_engine/hub/mcp_server.py` + `engine/tests/test_mcp_living_knowledge.py`）**：在单仓模式下暴露 `record_pitfall`、`record_decision`、`check_guardrails` 三个工具（`--project` 多仓模式保持只读 `get_context`），全程采用 `use_workspace_settings`（`ContextVar`）隔离配置，零 `os.environ` 全局污染。

4. **最高优先级接入 `rb-ask` 全路径（Commit `0346b533`）**
   - 修改 `ask_context.py`、`ask_readers.py`、`ask_pipeline.py`，新增 `engine/tests/test_ask_living_knowledge.py`（15 项单测）。
   - 在 `rb-ask` 全部执行分支（`answer_from_documents` 单模块/多模块 Readers 与 Synthesizer、`_ask_with_structured_facts` 有/无代码证据路径、`_ask_with_host_runner`、`_ask_with_legacy_swarm`、`_load_project_context` 及 `_build_ask_context`）中，均将 `## RepoBrain Living Knowledge` 注入上下文最顶部，并在小预算裁剪与 `AnswerResult.limitations` 中强制保留 `[NEEDS_REVIEW - SOURCE DRIFTED]` 与 `[EXPIRED]` 新鲜度告警。

### 阶段 3：离线高信噪比基准评测（Commit `5e9db9ea`）
- 新增 `benchmarks/living-rules/{cases.json, run_benchmark.py, README.md}`：100% 离线、确定性、零 LLM API 调用（基于 `tempfile.TemporaryDirectory()` 合成 Git 工作区，运行后零残留文件，自动将本仓 `engine` 与 `cli/src` 置于 `sys.path` 首位，支持 `--json`，任何指标退化即返回非零退出码）。
- 覆盖中英双语隐性工程约束四套评测（4 Suites / 18 项指标）：
  - **Suite A**：规则/踩坑/决策（含旧版 `decisions/log.md`）按路径前缀、符号、英文关键词、中文关键词召回精度与召回率、4 级状态优先级排序、无关干扰项零污染，以及端到端 `rb-context`（`context.v1`/`v2` + 紧凑预算洪水代码命中挤压）最高优先级注入验证。
  - **Suite B**：未修改与 Windows CRLF 换行转换 0 误报、锚点文件修改/符号删除/文件删除 100% 触发 `needs_review`、`rebaseline_anchors` 合法重构恢复与损坏锚点拒绝。
  - **Suite C**：过去日期、UTC 精确时间戳、`+08:00` 时区偏移临界点、UTC 日末 `23:59:59Z` -> 次日 `00:00:00Z` 跨日边界、永久规则（`expires_at=None`）及 `expired > needs_review > graduated_to_guardrail` 优先级与零静默泄露验证。
  - **Suite D**：首次命中与同模块不同 Bug 不误升级（7/7）、第 2 次命中（精确 ID + 英文语义相似 + 中文语义相似 + 双语相似 + 第 2 次补充反引号模式）自动升级硬护栏（5/5）、违规代码编辑精确到 `file:line` 100% 拦截（9/9）及合规/作用域外代码 0% 误报（0/3）。

---

## 三、初版全量验证结果（历史记录）

### 1. 全量单元测试（Engine + CLI）
> 注：本仓库引擎包直接位于 `engine/repobrain_engine`（无 `engine/src` 层级），运行测试时通过 `PYTHONPATH=cli/src:engine` 确保加载当前工作区源码而非虚拟环境 `site-packages` 中的旧安装副本。

```bash
PYTHONPATH=cli/src:engine /workspace/repobrain-triage/venv/bin/pytest -q engine/tests cli/tests
```
- **实测结果**：**`1441 passed, 1 xfailed, 5 subtests passed in 54.82s`**（**0 失败**，退出码 `0`）。

### 2. 仓库发布与文档契约门禁
```bash
python3 scripts/check_repo_contract.py
```
- **实测结果**：**`Repository contract check passed.`**（退出码 `0`）。

### 3. `benchmarks/living-rules` 离线基准评测实测结果
```bash
/workspace/repobrain-triage/venv/bin/python3 benchmarks/living-rules/run_benchmark.py
```
- **实测结果**：**Verdict: PASS**（`4/4` suites，`18/18` metrics PASS，总耗时 `~455-486 ms`，退出码 `0`，运行前后 `git status --short` 零脏文件/零临时文件残留）。

| Suite | Metric | Measured | Target | Status |
| --- | --- | ---: | ---: | :---: |
| Suite A | Recall Precision | 100.0% (22/22) | == 100.0% | PASS |
| Suite A | Recall Rate | 100.0% (22/22) | == 100.0% | PASS |
| Suite A | Top-Priority Hit & Tier Order Rate | 100.0% (13/13) | == 100.0% | PASS |
| Suite A | Distractor Pollution Rate | 0.0% (0/13) | == 0.0% | PASS |
| Suite A | Project Rules (rules.md) Injection Rate | 100.0% (13/13) | == 100.0% | PASS |
| Suite A | End-to-End rb-context Top-Priority Injection Rate | 100.0% (6/6) | == 100.0% | PASS |
| Suite B | Unchanged & CRLF False-Drift Rate | 0.0% (0/9) | == 0.0% | PASS |
| Suite B | Modified-Anchor Drift Recall | 100.0% (3/3) | == 100.0% | PASS |
| Suite B | Deleted-Anchor Drift Recall | 100.0% (2/2) | == 100.0% | PASS |
| Suite B | Re-baseline Recovery & Guard Accuracy | 100.0% (4/4) | == 100.0% | PASS |
| Suite B | Overall Drift Classification Accuracy | 100.0% (18/18) | == 100.0% | PASS |
| Suite C | Expired Record Detection Recall | 100.0% (6/6) | == 100.0% | PASS |
| Suite C | Active & Boundary Retention Specificity | 100.0% (6/6) | == 100.0% | PASS |
| Suite C | Silent Fresh-Rule Leak Rate | 0.0% (0/4) | == 0.0% | PASS |
| Suite D | 1st-Hit & Distinct-Bug Non-Escalation Specificity | 100.0% (7/7) | == 100.0% | PASS |
| Suite D | 2nd-Hit Auto-Graduation Accuracy (ID + EN/ZH Similarity) | 100.0% (5/5) | == 100.0% | PASS |
| Suite D | Violation Interception Rate (Exact File & Line) | 100.0% (9/9) | == 100.0% | PASS |
| Suite D | Clean-Code False Positive Rate | 0.0% (0/3) | == 0.0% | PASS |

---

## 四、初版本地提交记录

所有变更均以原子提交保存在本地分支 `feat/living-rules-pitfalls-v1`（**未执行 `git push`**）：

1. `a005d0c2` — `chore: fix rules.md path and clean_cmd, remove dead code, add scope policy`
2. `2448b1bb` — `feat(hub): add source-anchored living_knowledge engine with drift, expiry, and 2-hit guardrails`
3. `ece66960` — `feat(context): inject living knowledge at highest priority in rb-context`
4. `051997e3` — `feat(cli,mcp): add log-pitfall, check-guardrails, structured log-decision, and MCP tools`
5. `0346b533` — `feat(ask): inject living knowledge at highest priority across all rb-ask paths`
6. `5e9db9ea` — `feat(benchmark): add offline living-rules benchmark suite and measured results`
7. 本文件提交 — `docs: add EVOLUTION_SUMMARY.md for living rules and pitfalls evolution`
