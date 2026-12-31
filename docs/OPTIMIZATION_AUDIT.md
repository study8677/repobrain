# RepoBrain 重构与验收记录

**单仓补足业务规则和例外，多仓追踪需求的上下游。** 模型在刷新时分析代码，外层编程 Agent 在查询时直接复用这些知识，仍可核对当前源码。所有数据来自本地开发分支和独立测试仓库，尚无远端发布结果。

## 从一个任务开始

```bash
rb-refresh --project shop.json --facts
rb-context "退款通过后谁负责入账？" --project shop.json --impact
```

单仓可以去掉两个 `--project shop.json`。第一步使用已配置的模型，需要干净的 Git 工作区。第二步不调用模型。需要独立模型回答时，显式执行 `rb-ask "问题" --project shop.json --json`。详见[中文指南](zh/AGENT_CONTEXT.md)和[分阶段任务](../openspec/changes/refactor-agent-context/tasks.md)。

## 当前实现

| 以前的痛点 | 现在的行为 | 如何核对 |
| --- | --- | --- |
| 预生成的分析留在 Markdown，按业务问题很难找到入口 | [分组分析](../engine/repobrain_engine/hub/fact_extraction.py)提取术语、规则、适用范围与例外。引用必须落在本组源码，业务规则交给独立模型复核。从同一份结果生成文档和查询索引 | [事实检查](../engine/tests/test_group_facts.py)覆盖越界、假引文、缺文件、篡改。[刷新检查](../engine/tests/test_refresh_integrity.py)覆盖解释反向和不完整复核 |
| 先搜到同名函数就容易混淆版本，仓库多时返回不了证据 | [查询](../engine/repobrain_engine/hub/context_pipeline.py)按当前契约追踪，优先展示有关联的收发双方。按版本和仓库范围分页，区分来源缺失、过期、遍历上限和展示省略 | [单仓与跨仓回归](../engine/tests/test_task_context.py)覆盖同名旧版、测试调用、第三跳、工作区修改和过期续查 |
| 全量与增量各自处理失败和发布，空值可能成为知识 | 共用[组执行](../engine/repobrain_engine/hub/refresh_execution.py)、[状态记录](../engine/repobrain_engine/hub/refresh_state.py)和[发布检查](../engine/repobrain_engine/hub/refresh_lifecycle.py)。失败保留旧指针，删除会被覆盖的模型地图调用 | [恢复与完整性](../engine/tests/test_refresh_integrity.py)覆盖写失败、重复中断、行号变化、无效输出和静态刷新保护 |
| 问答读取不完整、配置串用、错误信息泄露 | 后端按请求绑定。普通问答共用文档目录，结构化问答使用同一份本地证据。来源按证据编号重建，缺失限制由程序保留。Doctor 默认离线 | [请求隔离](../engine/tests/test_request_boundaries.py) · [回答证据](../engine/tests/test_ask_evidence.py) · [入口](../engine/tests/test_context_interfaces.py) · [诊断](../cli/tests/test_cli_doctor.py) |

三个主要文件的职责更集中。相对 `95afd9a`，`agents.py` 从 1,069 行缩至 568 行，`refresh_pipeline.py` 从 855 行缩至 523 行，`ask_pipeline.py` 从 834 行缩至 317 行。部分代码迁到了专门模块。验收依据是下面的实际行为。

## 端到端验证

- **中文任务**　采用已有退款样例的四个独立 Git 仓和 Gemini Neon。原版直接给中文任务返回 0 条。新版不给函数名或文件提示也能找到 `web → api → worker` 两条候选关系，旧版 `legacy` 未列为 v2 的检查目标。代码证据不证明实际消息投递或资金入账。
- **源码先于旧知识**　在样例中把 worker 的订阅从 v2 改到 v3，工作区编辑阶段和提交后均不再返回旧事件关系。只对 worker 执行增量更新成功。重复刷新未修改的四个仓库都为 `noop`，无模型尝试。
- **真实代码片段**　从本项目复制 `project_pipeline.py`、`refresh_lifecycle.py` 到临时 Git 仓。宿主复核超时没有发布，调整实验宿主的超时后恢复成功。查询「仅做静态扫描会覆盖已发布的完整知识库吗？」首先返回 `_protect_full_knowledge`，并提示有 3 条未通过的分析。这个检查只覆盖这两个文件。
- **规模与费用**　[离线基准](../benchmarks/context-scaling/README.md)验证最多 100 个可用仓库时的 6,000 字符首屏和状态续查。该基准带正确锚点。另有[两道独立改码题的五组对照](../benchmarks/agent-context/README.md)，原生模型已经全对，结构化知识增加了输入和建库消耗。当前样本不能证明改码成功率、速度或成本优势。

同一台机器上的附加检查中，10 个文件产生 2 万个去重后的字面匹配。按页生成摘要与引用后，v2 首屏从 1.23 秒降至 0.16 秒，两次都返回 19 条。该数字来自特定样例的单次对比，持续回归检查限制的是每页实际生成引用的数量。

## 本地验收

引擎与插件版本为 `0.6.0`，CLI 为 `2.3.0`。当前实现和评测分别可追溯到本地提交 `b358f3f`、`c5317b0`、`df544fd`。

| 环境 | 引擎和 CLI | 离线评测 |
| --- | ---: | ---: |
| macOS arm64，Python 3.10.19、3.11.14、3.12.11、3.14.3 | 各 883 通过 | 各 17 通过 |
| Linux arm64 隔离容器，Python 3.12.13 | 883 通过 | 17 通过 |

全新安装、重复安装和从 `v0.3.0` 升级均通过。四仓中文问题在引擎命令、CLI 包装命令和真实 MCP stdio 会话中得到相同的结构化结果。项目模式的 MCP 服务仍只暴露 `get_context`。测试用的模型和命令只配置在临时环境里。

在已安装开发依赖的项目根目录可重复以下检查。后两项分别需要 OpenSpec 与 pipx，安装检查会在临时环境下载依赖。

```bash
pytest engine/tests/ cli/tests/
pytest benchmarks/agent-context/test_benchmark.py benchmarks/context-scaling/test_scaling.py benchmarks/codegraph-comparison/tests/
python scripts/check_repo_contract.py
openspec validate refactor-agent-context --strict
python scripts/check_clean_install.py --mode all --from-tag v0.3.0
```

## 尚需持续验证

- 跨仓同名、动态注入、代理重写和实际部署绑定都可能造成错误推断。只把当前能定位的代码与明确依据交给 Agent，未知部分保留为候选或缺口。
- 大型真实任务需要独立评测。追加陌生业务变更、跨版本消费者与回滚任务，分别看漏改、误改、验证成本和返工。现有两题不能用于选择全局默认值。
- 本地验证无法替代 Linux / Windows 的远端 CI、实际发布和使用中的反馈。

## 初始调查与方案

<details>
<summary>展开基线 95afd9a 的问题、方案与重构示例</summary>

## 初始目标

**单仓补足模型容易漏掉的项目知识，多仓让模型看清一个改动会牵动哪些系统。** 先用 AI 读业务规则、例外和依赖，问到具体任务时，把相关结论、源码、改动位置、验证方法和未知项一起交给 Agent。

| Agent 的任务 | 第一次返回就应该说明 | 不能推断的部分 |
| --- | --- | --- |
| 在一个仓库里改刷新逻辑 | 哪些入口会走同一把锁，哪条路径禁止覆盖已有知识，哪个测试覆盖它 | 一个入口有保护，不代表所有入口都有 |
| 修改退款通过后的入账事件 | 谁发请求、谁发布事件、哪个版本的消费者会受影响、哪些测试该跑 | 同名函数不一定相关，事件名匹配也不能证明实际入账 |

建议日常只记两个动作。**刷新**由 `rb-refresh` 生成可复用的知识，按提交增量更新。**取上下文**由 `rb-context` 或 MCP `get_context` 接收任务，能用已有分析就直接返回。显式深查时，`rb-ask` 在相同证据上继续推理。现有纯源码查询保持离线可用。旧接口、刷新恢复和安装方式保留，外层 Agent 无需选择内部流水线。

## 先做这条跨仓链路

以[仓库已有的四仓样例](https://github.com/study8677/repobrain/blob/95afd9ad65b34cf1b5169b6746a80ba2b92db688/engine/tests/test_context_pipeline.py#L27)为起点。Agent 只问「退款通过后谁负责入账？」无需预先告诉它仓库名、文件或英文函数名。目标返回如下。

1. `web/entry.ts:1-3` 的 `submitRefund` 请求 `POST /v2/refund`。
2. `api/main.py:1-3` 的 `issue_refund` 处理该路由，发布 `refund.approved.v2`。
3. `worker/main.py:1-3` 的 `credit` 订阅 v2 并调用 `gateway.credit(order)`。`legacy/main.py` 只订阅 v1，不能因为也叫 `credit` 就列为 v2 消费者。
4. 若要改事件，先核查 API 的发布点与 worker 的订阅点。仅凭事件版本变化无法推断前端必改。该样例缺少消息总线绑定、网关实现和业务测试，应明示这些缺口，不能虚构测试路径。

### 现有产品实测

在临时目录按样例创建四个独立 Git 仓库。仅在本次实验中用 `generic` 适配器接入 `agy` 的 Gemini Neon，限制它只读传入文本，模块目标长度为 700 字符，并行刷新 2 仓。首次模型建库返回四个 `full`，逐仓读回当前版本，四份模块文档均存在。相同输入再次刷新全部为 `noop`。

| 在相同样例上做什么 | 实际观察 |
| --- | --- |
| 只给上述中文问题，分别在无索引、静态索引、AI 建库后查 `rb-context` | 三次都返回 0 条证据。AI 生成的 worker 文档已经写明事件版本与网关调用 |
| 事先选对 worker，用 `rb-ask` 问同一个问题 | 回答找到 `credit()` 和 `gateway.credit(order)`，明确说明看不到发布方。此次只向宿主提供项目上下文，未让它直接读源码 |
| 显式给 `rb-context --anchor issue_refund --impact` | 4 条证据、2 条候选关系。若 worker 改订 v3，剩 1 条关系，旧引用被拒绝。若缺失 worker，剩 1 条关系并标 `partial=true`，退出码为 3 |

**验证下一步的独立实验**　先让 Neon 分别读四个源码片段，事先不给问题，再让它读分析结果选入口。它选出 `credit`。把这个锚点交给当前查询引擎，四仓返回 5 条证据和 2 条候选关系，旧版处理器也会被搜到，但没有错误连到 v2。这次人工串接有查询时模型参与。另测纯本地关键词匹配，AI 预生成的中文别名让新旧处理器同时命中「退款」「入账」，仍需用事件版本消歧。以上均为小型样例，尚未证明真实改码成功率提升。

**单仓反例**　只读[项目刷新入口](https://github.com/study8677/repobrain/blob/95afd9ad65b34cf1b5169b6746a80ba2b92db688/engine/repobrain_engine/hub/project_pipeline.py#L116)能得出「静态扫描不能替换完整知识」。这个结论只适用于已核对的路径。用临时 Git 仓和模拟模型生成完整知识，项目刷新拒绝覆盖，但设定 `RB_REFRESH_SCAN_ONLY=1` 后，从 [MCP](https://github.com/study8677/repobrain/blob/95afd9ad65b34cf1b5169b6746a80ba2b92db688/engine/repobrain_engine/hub/mcp_server.py#L284) 调用 `refresh_project(full=True)` 会切换当前指针，旧版本仍在。AI 分析要记录适用范围，验证要主动找相反路径。

## 为什么改这里

当前 [刷新](https://github.com/study8677/repobrain/blob/95afd9ad65b34cf1b5169b6746a80ba2b92db688/engine/repobrain_engine/hub/refresh_pipeline.py#L439)将 AI 分析写成模块 Markdown，[问答](https://github.com/study8677/repobrain/blob/95afd9ad65b34cf1b5169b6746a80ba2b92db688/engine/repobrain_engine/hub/ask_pipeline.py#L545)会读它。[上下文查询](https://github.com/study8677/repobrain/blob/95afd9ad65b34cf1b5169b6746a80ba2b92db688/engine/repobrain_engine/hub/context_pipeline.py#L290)主要查源码与结构索引。[结构化结论和证据类型](https://github.com/study8677/repobrain/blob/95afd9ad65b34cf1b5169b6746a80ba2b92db688/engine/repobrain_engine/hub/contracts.py#L36)已经定义，当前主流程没有用它们完成[文档所说](https://github.com/study8677/repobrain/blob/95afd9ad65b34cf1b5169b6746a80ba2b92db688/docs/zh/README.md#L139)的生成和验证。最有价值的改动是让这两条读取路径共用一份可核对的知识。

过去 100 个非合并提交中，`refresh_pipeline.py` 被修改 14 次，`ask_pipeline.py` 被修改 11 次。前者的 `_refresh_pipeline_into_generation` 跨 386 行并内嵌 9 个函数，后者的 `_ask_with_agent_md` 跨 290 行。更麻烦的是，增量更新从全量入口反向导入重试和统计，两个入口对失败的记录还不一样。下表按实际影响安排修复。

| 顺序 | 本地复现或测量 | 首个可验收结果 |
| --- | --- | --- |
| 1 · 配置隔离和脱敏 | [模型工厂](https://github.com/study8677/repobrain/blob/95afd9ad65b34cf1b5169b6746a80ba2b92db688/engine/repobrain_engine/hub/agents.py#L73)写进程环境。按 B → A → B 顺序构造模型，A 的自定义端点配置改变了 B 的后端选择。模拟诊断标记也出现在模块问答日志、`status.json`、`execution.json` 和刷新摘要里 | 分别提交隔离与脱敏。串行、并发、异常退出后环境不变，所有输出保留错误类型和阶段，去掉敏感值 |
| 2 · 索引升级 | 用 `fe51493` 建索引，再用 `95afd9a` 查相同源码。直接查源码能识别 1 条 fetch 包装调用，复用旧索引为 0 条，`partial=false`，普通刷新为 `noop`。两版[索引版本](https://github.com/study8677/repobrain/blob/95afd9ad65b34cf1b5169b6746a80ba2b92db688/engine/repobrain_engine/hub/context_index.py#L17)均为 2 | 旧索引、无索引、新索引返回相同关系和影响。查询不改文件，不强制重跑模型。兼容性与性能分开测 |
| 3 · 可靠发布 | [全量](https://github.com/study8677/repobrain/blob/95afd9ad65b34cf1b5169b6746a80ba2b92db688/engine/repobrain_engine/hub/refresh_pipeline.py#L467)和[增量](https://github.com/study8677/repobrain/blob/95afd9ad65b34cf1b5169b6746a80ba2b92db688/engine/repobrain_engine/hub/incremental_artifacts.py#L65)会把模型的空值 `None` 转成正文。全量实验发布成功。增量模型抛错时，候选状态仍写成功，执行日志写失败，当前指针正确保留 | 空值、空白、写入失败、取消均不发布。候选状态与执行记录一致，重试只补缺失或损坏的组。所有刷新入口执行同一保护 |
| 4 · 问答可信度 | [多文档路径](https://github.com/study8677/repobrain/blob/95afd9ad65b34cf1b5169b6746a80ba2b92db688/engine/repobrain_engine/hub/ask_pipeline.py#L617)在 `RB_API_CONCURRENCY=0` 时只完成路由，模块任务等不到执行许可。两份文件中一份读取失败，另一份返回时缺少覆盖提示。开启流式时本机两个环境均在导入 `agents.item_helpers` 处失败 | 模型调用前拒绝非法并发。部分缺失明确列出，全失败报错，区分无关和失败。真实安装的 SDK 跑流事件和取消测试 |
| 5 · 无效模型工作 | 默认单模块全量刷新里，模拟 Runner 收到 4 次调用，统计只记了 3 次。[模型地图](https://github.com/study8677/repobrain/blob/95afd9ad65b34cf1b5169b6746a80ba2b92db688/engine/repobrain_engine/hub/refresh_pipeline.py#L568)随后被[最终生成流程](https://github.com/study8677/repobrain/blob/95afd9ad65b34cf1b5169b6746a80ba2b92db688/engine/repobrain_engine/hub/incremental.py#L722)覆盖。紧凑模式对照为 3 次调用 | 地图只有一个生成来源。每项保留的 AI 输出都能追到读取方，计数含重试、规划和复核，未知成本单列 |
| 6 · 大项目返回 | [现有基准](../benchmarks/context-scaling/README.md)在 40 和 100 仓时，仅状态分别需 6,513 和 16,053 字符。测试里的[紧凑结构](https://github.com/study8677/repobrain/blob/95afd9ad65b34cf1b5169b6746a80ba2b92db688/engine/tests/test_context_pipeline.py#L911)尚未上线 | 旧版保留明确预算错误。新版在同组样例的 6,000 字符内先给关键路径和覆盖摘要，能继续获取逐仓详情。异常、歧义和省略均可见 |

本地基线为 macOS 下 Python 3.12.11 和 3.14.3，各 738 项测试通过，仓库契约通过。故障注入用合成标记和模拟 Runner，与四仓真实模型实验分开。流式导入分别检查了本地 `openai-agents` 0.26.2 和 0.13.4。四仓建库共记录 8 次请求，宿主没有返回可用 token 用量，不能把记录中的 0 当作零成本。

## 具体怎么重构

**第一版只验收一条完整路径**。给 Agent 一句业务问题，系统能从已有 AI 分析找到入口、跨仓核对源码、标明失效和缺口。先固定上面的单仓和四仓样例，修好依赖的安全与正确性问题，再沿这条路径逐步替换。下面各项可独立交付，外围目录整理不阻塞第一版。

| 阶段 | 代码怎么动 | Agent 能观察到的验收结果 |
| --- | --- | --- |
| 一 · 先修错误结果 | 按上表修复隔离、缓存、发布和问答故障。每个缺陷先补失败测试，再做最小修复 | 不串配置，不把失败写成成功，旧索引不漏掉新规则 |
| 二 · 让相同规则只有一个实现 | 全量和增量各自决定要做哪些组，共用执行、校验、原子写和发布。问答拆开选文档、读文档、汇总和输出。关系提取与跨仓遍历分开 | 同一输入在 CLI 与 MCP 上得到相同证据和失败原因。纯代码移动前后，已有成功结果、调用次数和退出码不变 |
| 三 · 让 AI 的分析可复用 | 每组产出业务术语、规则、适用条件、反例、依赖与测试位置。把结论绑定到版本和源码，Markdown 由同一份数据生成。先让单仓与四仓样例共用这个读取流程 | 单仓能说出规则在哪些入口成立。中文任务不提供文件和符号也能找到相关证据。源码一改，旧结论不能继续当成现状 |
| 四 · 做深多仓 | 按任务串起接口、事件、RPC 和已证实的映射。让 AI 解释跨仓业务含义、复核歧义。按涉及的版本和契约复用结果。新增消费者也要让相关结论重新验证 | 先看项目分工，再沿任务追到发布者、消费者和测试。多跳链能续查，同名服务、不同版本、缺仓和预算不足都有明确结果 |
| 五 · 简化交付 | 查询与问答读相同的证据。保留现有 `context.v1`，先让支持新版的调用方试用。对齐 `rb doctor`、配置、安装、插件示例和各语言文档 | Agent 给任务和范围即可取上下文。旧客户端照常工作，功能不需要靠记多套命令才能用 |

### 第一笔改动怎么做

用[现有 MCP 隔离测试](https://github.com/study8677/repobrain/blob/95afd9ad65b34cf1b5169b6746a80ba2b92db688/engine/tests/test_mcp_workspace_scope.py#L116)练习。它替换了整个问答函数，能测工作区选择，测不到后面的模型工厂。

1. **复现**　在临时仓 B 只配置本机 runner，仓 A 配置模拟自定义端点。按 B → A → B 读取配置并实际构造模型，只替换外部请求。要求 B 两次都走原后端，进程环境前后一致。当前版本应先出现失败。
2. **最小修改**　让自定义端点像现有的请求级模型配置一样，直接把端点和凭据绑定在本次调用。不要先写全局环境再在退出时还原，并发请求仍可能读到中间值。
3. **验证**　再测并发、异常退出、无密钥端点和故障切换。校验实际选中的模型和目标端点。保留原先测试覆盖的后端优先级，有意改变优先级时单独提出。
4. **收口**　这一笔只解决模型配置隔离。通过后再单独提取共用逻辑，保留 `rb` 独立安装，按 [VERSIONING.md](../VERSIONING.md) 校对版本。后续拆分都遵循同样的节奏。

### 怎么判断真的帮到了模型

固定相同的 Agent、模型、提交、可读范围、预算和隐藏验收测试。先建库再揭题。每次从干净会话开始，原生读文件、搜索和跑测试的权限一致。分别比较原生工具、加静态索引、加预生成 AI 知识、再加查询时深查。另测只有静态索引加深查，分清两类模型调用的贡献。

- **单仓**看隐藏测试通过率、规则例外遗漏数、查找次数与耗时。**多仓**优先看任务能否一次改对、必改仓库漏了几个、无关仓库多改了几个。失败和超时计入分母。
- **准确性**单列虚构引用、过期规则、错误连线、未报告的覆盖缺口。固定反例中任何一项被当作确定事实都要拦住。业务规则是否成立还要核查条件与例外，单有路径和行号不够。
- **成本**分别报告首次分析、增量更新、每次查询、下游 Agent 阅读及返工的耗时和 token。先看单仓是否退步、多仓是否更少漏改，再决定是否切换默认。样本不足就保留试用状态。
- **性能**按 3、20、40、100 仓分别报告。有正确锚点的规模基准只测开销，不能代替无提示的业务题。新题必须包含缺仓、版本错位、第三跳、同名服务与无解场景。

在项目开发环境运行以下检查。首行只覆盖第一笔改动，后两项是全仓门槛。涉及检索再跑[离线规模基准](../benchmarks/context-scaling/README.md)。

```bash
pytest engine/tests/test_create_model.py engine/tests/test_hub_providers.py engine/tests/test_mcp_workspace_scope.py engine/tests/test_host_runner.py
pytest engine/tests/ cli/tests/
python scripts/check_repo_contract.py
```

</details>

## 历史记录

以下是旧版本的完成情况，保留供追溯。当前优先级以上述复测和任务清单为准。

<details>
<summary>展开 c42c599 的优化清单</summary>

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

</details>
