# 🔥 多 Agent 协作模型

## 🪐 架构概述

RepoBrain 使用两个专门的 Agent Swarm 来支持其核心功能：

1. **Refresh Swarm** — 扫描项目并生成知识工件
2. **Ask Swarm** — 基于生成的知识库回答代码库问题

这些 Swarm 定义在 `engine/repobrain_engine/hub/agents.py` 中，由 `refresh_pipeline.py` 和 `ask_pipeline.py` 驱动。

## 🔄 Refresh Swarm：三阶段分析链

当你运行 `rb-refresh` 时，Refresh Swarm 会分析你的代码库并生成项目约定文档。

### 架构：三阶段 Handoff 链

```mermaid
graph LR
    Scan[扫描报告] --> SA[ScanAnalyst]
    SA --> AR[ArchitectureReviewer]
    AR --> CW[ConventionWriter]
    CW --> Doc[conventions.md]
```

### 三个 Agent 角色

#### 🔍 ScanAnalyst
**职责：** 代码分析专家，专注于语言和框架检测

**分析内容：**
- 编程语言及其分布（主要 vs 次要）
- 检测到的框架和库（web、数据、ML 等）
- 代码模式和风格观察（命名、结构、习惯用法）
- 依赖管理方式

完成后移交给 ArchitectureReviewer。

#### 🏗️ ArchitectureReviewer
**职责：** 软件架构审查员

**分析内容：**
- 项目目录结构和组织模式
- 测试方法、框架和覆盖率指标
- CI/CD 管道设置和自动化
- Docker/容器配置
- 构建系统和打包方式
- 配置管理模式

在前一个 Agent 分析的基础上添加结构性发现，然后移交给 ConventionWriter。

#### ✍️ ConventionWriter
**职责：** 技术文档撰写专家

**输出内容：**
使用前两个 Agent 的所有分析结果，生成简洁的约定文档（Markdown 格式），涵盖：
- 主要语言和框架
- 项目结构概述
- 代码风格观察
- 测试方法
- CI/CD 设置

输出保持在 300 字以内，直接输出 Markdown 内容。

### 实现位置

- **代码：** `engine/repobrain_engine/hub/agents.py` 中的 `build_refresh_swarm()`
- **管道：** `engine/repobrain_engine/hub/refresh_pipeline.py`
- **存储：** 生成的知识保存在 `.repobrain/` 目录（在目标项目中，非本仓库）

### Host-Runner 模式

当没有配置 API key 时（`RB_HOST_RUNNER` 设置为 `codex` 或 `generic`），Refresh 会使用单轮、无工具的 Convention Agent (`build_single_turn_convention_agent()`)，该 Agent 将三阶段链压缩为一次生成。

**重要：** Host-runner 模式的 refresh 仅为单轮。不使用完整的三 Agent handoff 链。

## 旧版单仓问答

当你运行 `rb-ask "问题"` 时，Ask Swarm 会将问题路由到相关模块的 Agent 并返回带有文件路径和行号的答案。

### 架构：Router-Worker 模式

```mermaid
graph TD
    User[用户问题] --> Router[Router Agent]
    Router --> MA1[ModuleAgent: auth]
    Router --> MA2[ModuleAgent: api]
    Router --> MA3[ModuleAgent: database]
    Router --> Git[GitAgent: git 历史]
    MA1 --> Router
    MA2 --> Router
    MA3 --> Router
    Git --> Router
    Router --> Answer[最终答案 + 引用]
```

### Agent 角色

#### 🧭 Router Agent
**职责：** 问题路由和答案综合

**功能：**
1. 读取用户问题
2. 基于项目结构图识别相关模块
3. 将问题移交给适当的 ModuleAgent
4. 对于 git 相关问题（最近更改、提交历史），移交给 GitAgent
5. 对于跨模块问题，先移交给一个模块，该模块可根据需要移交给其他模块
6. 综合 Agent 返回的发现，生成最终答案

**答案要求：**
- 直接回答问题
- **引用具体的文件路径、行号和函数名**
- 包含提交历史（解释"为什么"）
- 简洁明了（除非问题需要更多细节，否则保持 200 字以内）

#### 📦 ModuleAgent（动态生成）
**职责：** 负责特定模块的深度知识

每个模块都有自己的 Agent，具有：
- 模块的 agent 知识（`agents/*.md` — 分组模块摘要或旧版 `modules/*.md`）
- 探索代码的工具（read_file、search_code 等）
- 可以移交给其他 ModuleAgent 以获取跨模块信息

旧版工作区分析按模块动态创建 ModuleAgent。旧版文档路径通过 `map.md` 选择已有知识。

#### 📜 GitAgent
**职责：** Git 历史和变更分析

处理关于：
- 最近的提交和更改
- 谁修改了什么
- 变更历史和原因
- Blame 信息

### 实现位置

- **代码：** `engine/repobrain_engine/hub/agents.py` 中的 Router 和 ModuleAgent 构建逻辑
- **管道：** `engine/repobrain_engine/hub/ask_pipeline.py`
- **知识库：** 从 `.repobrain/current.json` 指向的生成目录读取

### 证据与文档路由

已发布结构化知识时，宿主和 API 问答都使用同一份 `context.v2` 证据。缺失和过期的分析会明确标出，空结果不会触发读取旧 Markdown 再回答。显式项目问答仅提交选定仓库的证据，使用调用工作区的模型。

旧知识库仍可使用文档目录。宿主可以选文档，API 可按模块地图路由，两者都会标出选中文档的读取失败和截断。没有匹配文档时可直接分析工作区，模型调用失败时明确报错。

在 `map.md` / `agents/*.md` 路径中，跨模块问题由多个 Reader Agent 并行回答，
再由 Synthesizer 汇总。如果某个 Reader 重试后仍失败或返回空白，系统会保留
其他 Reader 的有效结果，并在答案开头通过 **Partial answer** 提示列出缺失模块。
明确回答 `(not relevant)` 的 Reader 不计为失败。
如果汇总失败或返回空白，系统会按路由和文档顺序返回全部有效回答，保留模块标识
和原始代码引用，并提示这些结果尚未经统一汇总，可能存在未解决的矛盾。
如果所有选中的模块都读取失败，系统会明确报错。所有模块明确不相关时，可以进入源码审查。

## 🔧 配置与扩展

### 使用不同的 LLM 后端

1. **API-based（标准方式）：**
   ```bash
   rb-setup  # 选择 OpenAI、DeepSeek、Groq 等
   ```

2. **Host-runner（无 API key）：**
   ```bash
   # Codex 预设（内置配置）
   export RB_HOST_RUNNER=codex
   
   # Generic runner（需要 RB_HOST_COMMAND 模板）
   export RB_HOST_RUNNER=generic
   export RB_HOST_COMMAND='trae-cli exec --cd {workspace} --sandbox read-only --skip-git-repo-check --ephemeral -o {output_file}'
   export RB_HOST_OUTPUT_MODE=file
   # 使用登录的 IDE CLI，无需 API key
   ```

3. **自定义 OpenAI-compatible endpoint：**
   ```bash
   export OPENAI_BASE_URL=https://your-endpoint.com/v1
   export OPENAI_API_KEY=your-key
   export OPENAI_MODEL=your-model
   ```

### 自动刷新

对于已提交的干净工作树：

```bash
rb-refresh
```

首次构建、提交改动后、上次更新中断后，都运行同一个命令。RepoBrain 自动选择
构建、匹配任务续跑、受影响分组增量更新或已是最新。只有明确要重新生成全部知识时
才运行 `rb-refresh --full`。`--workspace` 默认当前目录；刷新要求 Git 工作区干净。

进入增量更新时：
- **ImpactPlanner** 分析 git diff 确定受影响的模块
- **ImpactVerifier** 验证影响分析
- 只刷新受影响的 agent-group
- 显著加快大型代码库的迭代速度

实现位置：`engine/repobrain_engine/hub/incremental.py`

## 📊 工作流程示例

### 示例 1：初始化新项目

```bash
# 1. 设置后端
rb-setup

# 2. 扫描项目并构建知识库
rb-refresh

# 3. 验证知识库
rb refresh --status

# 4. 开始提问
rb-ask "认证是如何工作的？"
```

### 示例 2：增量更新

```bash
# 修改一些文件并提交
git add .
git commit -m "Update auth logic"

# 快速增量刷新（仅受影响的模块）
rb-refresh

# 验证更新
rb-ask "auth 模块有什么变化？"
```

### 示例 3：调试使用

```bash
# 带详细输出的问答（流式进度）
rb-ask "数据库连接在哪里？"

# 检查刷新状态
rb refresh --status

# 强制完全刷新（非增量）
rb-refresh --full
```

## 🐛 故障排查

### Agent 初始化失败

```bash
# 检查是否安装了 Agent SDK
pip show openai-agents

# 验证 LLM 配置
cat .env | grep OPENAI
```

### 知识库不完整

```bash
# 检查刷新状态
rb refresh --status

# 强制完全刷新（非增量）
rb-refresh --full

# 检查生成日志
ls -la .repobrain/
cat .repobrain/current.json
```

### Ask 返回"未找到"

可能原因：
1. 知识库未生成或过时 → 运行 `rb-refresh`
2. 模块未被扫描器检测 → 检查 `rb context --file <path>` 输出
3. 问题路由到错误的模块 → 尝试更具体的问题

## 🔗 MCP 集成

RepoBrain 通过 `rb-mcp` 暴露其核心功能为 MCP 工具：

- **`ask_project`** — 回答代码库问题
- **`refresh_project`** — 刷新知识库

MCP server 实现：`engine/repobrain_engine/hub/mcp_server.py`

## 🚀 性能建议

### 加快刷新速度
- 提交后运行 `rb-refresh`，系统自动选择增量更新
- 扫描排除项已内置（venv、node_modules、.git 等 — 参见 `engine/repobrain_engine/hub/_constants.py` 中的 `SKIP_DIRS`）
- 使用 OpenAI 时，可尝试为 `gpt-6-luna` 设置 `RB_REASONING_EFFORT=low` 以加快刷新。

### 提高回答质量
- 保持知识库最新（定期运行 `rb-refresh`）
- 提出具体问题（提及文件名、功能或模块）
- 使用更高能力的模型进行复杂查询

## 📚 参考

### 核心文件
- `engine/repobrain_engine/hub/agents.py` — Agent 定义
- `engine/repobrain_engine/hub/refresh_pipeline.py` — 刷新流程
- `engine/repobrain_engine/hub/ask_pipeline.py` — 问答流程
- `engine/repobrain_engine/hub/incremental.py` — 增量刷新
- `engine/repobrain_engine/hub/host_runner.py` — 本地 CLI 后端
- `engine/repobrain_engine/hub/storage.py` — 知识库存储

### 相关文档
- [项目理念](PHILOSOPHY.md) — 产品边界和支持范围
- [零配置特性](ZERO_CONFIG.md) — 工具和上下文发现
- [快速开始](QUICK_START.md) — 安装和首次使用

---

**下一步：** [零配置特性](ZERO_CONFIG.md) | [文档索引](README.md)
