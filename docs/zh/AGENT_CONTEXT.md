# 给编程 Agent 的单仓与多仓上下文

`rb-context` 为正在工作的模型查找代码证据。它读取本地 Git 检出和可用索引，默认向标准输出写一份 JSON。查询本身不请求模型、不启动宿主 CLI，也不自动刷新。外层 Agent 根据证据决定改哪些文件、补查什么、跑哪些测试。需要 RepoBrain 独立生成回答时，使用 [`rb-ask`](USAGE.md)。

安装 [Engine](../../INSTALL.md) 即可使用 `rb-context` 和 `rb-refresh`。同时安装 CLI 后，`rb context` 和 `rb refresh` 分别转交相同的引擎入口。已有 Git 项目无需先执行 `rb init`。

## 从业务问题开始

在已有的 Git 项目中，首次用配置好的模型分析，之后按相同方式更新。给单仓运行以下命令。

```bash
rb-refresh --facts
rb-context "门店自提的期限有哪些例外？" --impact
```

对多个仓库，在两行命令后都加 `--project shop.json`。清单见下节。若清单位于工作区的 `.repobrain/project.json`，上下文查询可自动发现它。刷新多个仓库时要明确指定清单。

1. `--facts` 会调用各仓配置的模型，生成术语、条件、例外和代码引用。每个有业务规则的分组还会单独复核这些规则。可在该仓设置 `RB_CONTEXT_FACTS=1`，让普通刷新也使用此模式。切换模式可能触发完整重建，恢复时用相同配置。若要完全离线建索引，使用 `--scan-only`，不能与 `--facts` 同用。
2. 直接写问题会使用 `context.v2`，这一步无需模型。系统按已生成的中英文术语查找候选，结合当前源码校验并追踪关联。没有相关术语时，改用明确符号或文件定位。旧的 `--task` 和 `--anchor` 查询仍默认返回 `context.v1`，可加 `--schema context.v2`。
3. 需要模型继续分析时，使用 `rb-ask "问题" --project shop.json --repo api --repo worker --json`。此操作把选定范围内的证据交给调用工作区配置的模型。可用 `--workspace` 指定该配置所在目录。只对可信项目执行。未指定清单时保持单仓问答。基于结构化知识的宿主命令从临时空目录启动，命令须可通过 PATH 或绝对路径执行。

### 阅读新版结果

- `coverage` 给出选择与检查的仓库数、分析状态及遍历限制。`absent`、`static`、`legacy` 分别表示未建库、只有静态索引、只有旧版知识。`stale` 和 `invalid` 的受影响结论不能作为当前事实。
- `claims[].index` 指向本页源码证据。`source_located` 表示定位到了引用，`reviewed` 表示另一次模型推理也检查过规则。两者都不能保证解释正确。先看条件和例外，再对照代码及测试。
- `checks[]` 指向建议检查的代码或测试。系统也会查找同仓 Python 测试文件中对相关符号的调用。这些位置还需要核对，不能说明测试已执行或覆盖充分。没有列出某处，不能推断那里无需修改。检查 `limitations`、`partial` 和所有 `omitted*`。
- `continuations` 可提供 `repos`（完整成员详情）、`evidence`（后续证据）或 `depth`（继续追踪）。在原命令后加 `--cursor "$CURSOR"`，保持问题、范围和其他查询条件相同。每页独立编号。版本变化后重新查询。深度从两跳起，最多八跳，单次关联上限 512 条。
- MCP 用 `get_context`，例如传入 `{"task":"退款通过后谁负责入账？","schema":"context.v2","impact":true}`。清单模式仍只提供这个只读工具。项目深查遇到不可用成员时，`rb-ask --project … --json` 同样以退出码 3 返回可用结果和 `partial=true`。

## 一次定位，按需展开

单仓查询默认从当前目录定位 Git 根目录。仓库需要至少一条提交。没有已发布索引时，可直接查询符合条件的当前源码。

```bash
rb-context --workspace ./api --anchor approve_refund
```

假设退款提交、接口处理和实际入账分别在三个 Git 仓库。将以下可信清单保存为三个仓库旁的 `shop.json`，父目录无需是 Git 仓库。

```json
{
  "project": "shop",
  "members": [
    {"id": "web", "root": "./web"},
    {"id": "api", "root": "./api"},
    {"id": "worker", "root": "./worker"}
  ]
}
```

从清单所在目录执行以下命令。第一条从前端函数出发，第二条检查修改后端处理函数可能影响的调用者与订阅者。两条分别展示不同任务，用不着每次都执行。

```bash
rb-context --project shop.json --task "退款提交后由谁负责入账" \
  --anchor submitRefund --file web:src/cart.ts

rb context --project shop.json --file api:routes.py \
  --anchor approve_refund --impact
```

- **中文任务**　有 `--anchor` 时使用给定的代码线索。没有时才从 `--task` 提取字面搜索词。中文描述可能无法命中英文标识符。Agent 可从当前编辑位置、报错或日志中提取函数名、路径、事件名，一次传入多个 `--anchor`，例如 `--anchor /v2/refunds --anchor payments.refund.approved.v2`。
- **起点与范围**　`--file` 指定检索起点，仍可沿关联查找其他成员。多仓文件写为 `仓库ID:仓内相对路径`。要限定整个查询范围，使用可重复的 `--repo`，如 `--repo api --repo worker`。范围外的调用者不会出现在结果里。
- **补查**　若缺重试条件等细节，将返回的 `evidence[].ref` 原样传给 `--expand`。可一次展开多处，保留原来的项目和仓库范围。不要与 `--task`、`--anchor`、`--file` 或 `--impact` 混用。文件内容或提交变化导致引用失效时，先重新查询。

```bash
# REF_A 和 REF_B 是第一次返回的两个完整 ref 值
rb-context --project shop.json --expand "$REF_A" --expand "$REF_B" --budget 10000
```

## 模型如何解读结果

以下为 `context.v1` 的基础字段。先检查范围与省略情况，再引用源码。数组下标从 0 开始，源码行号从 1 开始且包含首尾行。

| 字段 | 解释 |
| --- | --- |
| `repos[]` | `id` 标明仓库。`head` 是当前提交，`knowledge_head` 是所用知识版本。`state` 为 `indexed`、`ancestor`、`source_only` 或 `unavailable`。查看 `dirty`、`scan_only`、`skipped` 或失败时的 `error` |
| `evidence[]` | 按 `repo`、`path`、`lines` 定位，`text` 给出片段，`kind` 标注角色。契约线索可包含 `contract`、`symbol`。后续读取使用 `ref` |
| `links[]` | `source` 和 `target` 引用本次返回的证据下标。`kind`、`key` 给出契约，`confidence`、`reason` 解释匹配依据 |
| `impact[]` | `--impact` 下，`via` 指向传播起点，`index` 指向可能受影响的证据，`hops` 表示经过的契约边数。HTTP、RPC 从服务端追调用方，消息从发布方追订阅方 |
| `partial` | 有仓库不可用。保留可用仓库结果，明确报告未检查的部分 |
| `matches`、`omitted`、`omitted_links`、`omitted_impact` | 匹配的证据总数，以及因预算省略的证据、关联、影响项数量。即使 `partial=false` 也要检查省略数 |

`--budget` 限制整份 JSON 的字符数，默认 6,000，可设为 512 至 100,000。仓库状态本身也占用预算。若预算不足，减少仓库范围或调大预算。需要精确行号时以当前源码核对，勿把不同仓库的同名文件合并。

`link_limit_reached=true` 表示可达关联超过内部的 512 条上限。单条证据出现 `gap` 表示在已查范围内未核实另一端。检索排除隐藏文件、符号链接、未跟踪且已忽略的文件、二进制和超过 2 MiB 的文件等。只查询受支持的源码、文档和配置格式。

## 关联能证明什么

检索可从一个处理函数沿静态契约追踪最多两跳。例如前端发送 `POST /v2/refunds`，API 同方法同路径的处理函数发布 `payments.refund.approved.v2`，再找到声明订阅这个主题的 worker。

- HTTP 匹配方法和路径，能识别部分 `fetch`、Axios、Python 路由装饰器、Spring 映射和 Go HTTP 写法。
- RPC 匹配服务和方法，可用完整 gRPC 方法路径、常见生成客户端和 `.proto` 声明。声明只能证明接口存在。
- 消息按主题匹配，识别部分 `publish`、`subscribe`、Kafka 等写法。检查消息系统、命名空间、版本和载荷字段。

`matched` 表示静态契约和可识别的范围相符，`candidate` 还缺路由或服务域等证据，`ambiguous` 代表多个可能目标。动态拼接、运行时注入、代理重写或自定义封装可能漏检。静态命中无法确认线上投递、消费或到账，空结果也不能排除调用关系。

静态契约关系提取目前覆盖 `.py`、`.js`、`.jsx`、`.ts`、`.tsx`、`.mjs`、`.cjs`、`.mts`、`.go`、`.java`、`.kt`、`.kts` 和 `.proto`。其他纳入索引的源码格式（包括 `.vue`）可参与字面文本检索并作为纯文本证据返回，但在关系提取的词法分析前会被跳过，不会生成契约关联或影响边。这属于静态覆盖边界，不代表运行时是否执行。

## 项目范围与刷新

仅向 `--project` 传入自己信任的清单。成员路径相对清单目录解析，清单位于 `.repobrain/` 时相对其上一层目录解析。每个 `root` 必须指向独立的 Git 检出根目录。成员 ID 和检出路径不能重复。多个 worktree 可以分开登记。

CLI 在未指定清单时可从 `--workspace` 下自动发现 `.repobrain/project.json`。自动发现只允许该工作区内的成员。跨目录项目应显式传入可信的 `--project`。临时查询或批量刷新也可以在同一条命令中重复指定 Git 根目录，使用各目录名称作为仓库 ID。目录名重复或包含空格时，改用清单指定别名。多路径模式不能同时传 `--project`。原有 `rb-ask` 仍是单仓问答。

```bash
rb-context --workspace ./web --workspace ./api --workspace ./worker --anchor submitRefund
rb-refresh --workspace ./web --workspace ./api --workspace ./worker --status
```

```bash
rb-refresh --project shop.json --status
rb-refresh --project shop.json --scan-only --jobs 2
rb refresh --project shop.json --repo api --repo worker --jobs 2
```

1. `--status` 只检查当前发布指针和 Git 状态，不建库。查看每仓的 `head`、`knowledge_head`、`dirty` 和 `state`。指针可能落后（`stale`）、属于其他历史（`diverged`）或不存在（`unindexed`）。查询时会另行选择当前历史中的可用版本。
2. `--scan-only` 建立静态索引，无需模型。项目刷新会拒绝用静态扫描覆盖已发布的完整知识，即使加了 `--full`。可用 `--repo` 只选尚未建库的成员。
3. 不带参数的 `rb-refresh` 仍只刷新当前单仓，完整项目刷新请明确传入 `--project`。第三条按两个仓库各自的设置刷新，完整知识生成会调用已配置的模型。每仓独立进程、锁和发布版本，默认并发 2。刷新要求工作区干净，一个成员失败时其他成员仍可完成。检查每仓的 `status`、`mode`、`resumed` 和 `error`，只重试失败仓库。

查询和项目刷新时，退出码 **0** 表示操作完成，包含没有匹配的查询。退出码 **3** 表示存在不可用或失败成员，仍要解析标准输出中的 JSON。整体执行错误返回 **1** 并在标准错误输出 JSON，参数解析错误返回 **2**。这些规则不改变旧版单仓 `rb-refresh` 的文本输出及退出码。

## 仅支持 MCP 的宿主

在宿主配置一次 `rb-mcp --project /absolute/path/shop.json`。此模式只注册 `get_context`，可传 `task`、`anchors`、`files`、`repos`、`expand`、`impact`、`budget`、`schema`、`cursor`。`budget` 取 512–100000，默认 6000；`schema` 默认 `context.v1`，传 `context.v2` 可复用已发布的模型知识；`cursor` 用于继续上一次查询。调用方只能在启动时指定的清单中选择成员。单仓可使用 `rb-mcp --workspace /absolute/path/api`，不要同时传入两种范围参数。单仓模式注册 10 个工具，参数和严格校验规则见 [MCP 客户端兼容性](../../cli/README.md#mcp-compatibility)。能执行 CLI 的 Agent 可直接用前面的命令。
