# 给编程 Agent 的单仓与多仓上下文

`rb-context` 为正在工作的模型查找代码证据。它读取本地 Git 检出和可用索引，默认向标准输出写一份 JSON。查询本身不请求模型、不启动宿主 CLI，也不自动刷新。外层 Agent 根据证据决定改哪些文件、补查什么、跑哪些测试。需要 RepoBrain 独立生成回答时，使用 [`rb-ask`](USAGE.md)。

安装 [Engine](../../INSTALL.md) 即可使用 `rb-context` 和 `rb-refresh`。同时安装 CLI 后，`rb context` 和 `rb refresh` 分别转交相同的引擎入口。已有 Git 项目无需先执行 `rb init`。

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

`schema` 为 `context.v1`。先检查范围与省略情况，再引用源码。以下数组下标从 0 开始，源码行号从 1 开始且包含首尾行。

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

在宿主配置一次 `rb-mcp --project /absolute/path/shop.json`。此模式只注册 `get_context`，可传 `task`、`anchors`、`files`、`repos`、`expand`、`impact`、`budget`。调用方只能在启动时指定的清单中选择成员。单仓可使用 `rb-mcp --workspace /absolute/path/api`，不要同时传入两种范围参数。能执行 CLI 的 Agent 可直接用前面的命令。
