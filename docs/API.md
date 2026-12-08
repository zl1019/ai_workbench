# AI 工作台 API

FastAPI 负责工作台协议，后端注册中心负责发现 Agent/Workflow 定义，Agno Workflow 负责节点执行、HumanReview 暂停和恢复。SQLite 同时保存工作台 Run、不可变事件以及 Agno Workflow 会话状态。

新建 Run 使用标准 UUID 字符串作为 `run_id`；工作台与 Agno 使用同一个 `run_id`。`session_id` 另行生成 UUID，不与 Run ID 混用。历史 Run 保留原 ID，不做迁移。

服务端位于 `backend/`，使用 FastAPI；Streamable HTTP 通过 `StreamingResponse` 输出 `text/event-stream`，上一级前端静态文件通过 `StaticFiles` 托管。启动后可在 `/docs` 查看 OpenAPI 文档。

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/agents` | 查询已注册 Agent |
| `GET` | `/api/agents/{agent_id}` | 查询 Agent 注册定义 |
| `GET` | `/api/workflows` | 查询已注册 Workflow |
| `GET` | `/api/workflows/{workflow_id}` | 查询 Workflow 注册定义 |
| `POST` | `/api/runs` | 创建 Run，提交 `target_type`、`target_id` 和输入 |
| `GET` | `/api/runs?limit=50&target_type=workflow&target_id=artifact-showcase` | 查询并筛选历史 Run 摘要列表 |
| `GET` | `/api/runs/{run_id}` | 查询 Run 元数据快照 |
| `GET` | `/api/runs/{run_id}/run-events?after_revision=0` | 查询 SQLite 中的历史 Run 事件 |
| `POST` | `/api/runs/{run_id}/run-events` | 分段查询运行事件，提交 `after_revision` |
| `POST` | `/api/runs/{run_id}/resume` | 提交输入或审批结果并恢复运行 |
| `GET` | `/api/runs/{run_id}/artifacts/{artifact_id}/content` | 按需获取单份产物内容 |
| `POST` | `/api/runs/{run_id}/cancel` | 停止 Run |
| `GET` | `/api/health` | 健康检查 |

节点阶段由注册定义决定。通用控制状态为 `waiting_input → ready → <registered node> → completed`；带 HumanReview 的流程会经过 `resume_ready`。`ready` 和 `resume_ready` 是后台任务接管前的短暂状态。拒绝时 `comment` 必填。

## Agent/Workflow 注册

`backend/app/registry.py` 定义通用注册协议，`backend/app/registrations.py` 负责装配具体定义。注册项包含：

- `target_type`、`target_id`、名称和定义版本；
- runtime、运行引擎类型和工厂函数；
- 节点定义、输入 JSON Schema 与输入转换函数；
- 可选审批节点、待审核产物来源节点和最终节点。

当前注册：

- Workflow `artifact-showcase`：多类型产物与 HumanReview 展示；
- Workflow `news-tag-statistics`：新闻搜索、标签生成和标签统计；
- Agent：当前仓库尚无可执行 Agent 注册，因此 `/api/agents` 返回空列表。

注册元数据只负责发现和选择执行目标；Run 会固化 `target_type`、`target_id`、`target_name` 和 `definition_version`，历史展示不依赖当前页面选中的目标。

## SQLite 持久化

数据库默认位于 `backend/data/workbench.db`，启用 WAL 模式。

`runs` 表保存：

- Run ID、工作流 ID 和名称；
- 当前 phase 与 revision；
- 创建、更新时间；
- 完整运行状态 JSON，包括输入、审批决定、节点定义、累计日志和 Agno Step 产物。

`run_events` 表保存不可变事件：

- 自增事件 ID、Run ID 和 revision；
- 事件类型，如 `run.created`、`run.phase_changed`、`run.waiting_user`、`run.resumed`、`run.completed`、`run.rejected`、`run.cancelled`；
- 事件发生时的 phase、时间和完整状态快照；
- 对应的原始 Agno 事件 JSON，包括事件名称、step、content、status 或 error；
- `(run_id, revision)` 唯一约束，防止同一版本重复入库。

同一个 `/run-events` 路径有两种用途：GET 查询数据库历史事件，POST 建立实时 `text/event-stream`。两者都以 SQLite `run_events` 表为数据源。POST 按 revision 轮询新记录，将数据库中的连续状态快照转换成轻量 `run.patch`；缺少客户端基线时发送一次 `run.snapshot`。

Agno Step 产物正文随 Run 状态保存；历史 Run 不需要重新执行工作流即可恢复文字、JSON、HTML 和 Excel 预览。数据库文件以及 WAL/SHM 文件已加入 `.gitignore`。

旧的 `keyword-search-demo` 与 FastAPI Mock Runtime 已移除。数据库中的旧运行记录不会被物理删除，但不会出现在运行列表中；按旧 Run ID 访问时返回 `410 legacy_mock_run_not_supported`。

创建多类型产物测试 Run：

```http
POST /api/runs
Content-Type: application/json

{"target_type":"workflow","target_id":"artifact-showcase","inputs":{"keyword":"AI 工作台多类型产物"}}
```

创建新闻标签统计 Run：

```json
{"target_type":"workflow","target_id":"news-tag-statistics","inputs":{"keyword":"人工智能","max_results":10}}
```

旧客户端仍可暂时提交 `workflow_id`，后端会按 `target_type=workflow` 解析；新代码应使用 `target_type + target_id`。

创建时提供 `inputs`，Run 落库后后端立即启动 Agno 后台任务；`POST /run-events` 只订阅执行事件，不负责触发执行。未提供输入时进入 `waiting_input`，之后可通过 `resume` 补交并立即启动后台任务。

## Streamable HTTP

浏览器创建 Run 后，通过 `POST` 建立可流式读取的 HTTP 响应：

```javascript
const response = await fetch(`/api/runs/${runId}/run-events`, {
  method: "POST",
  headers: {
    "Content-Type": "application/json",
    "Accept": "text/event-stream"
  },
  body: JSON.stringify({ after_revision: run.revision })
});
const reader = response.body.getReader();
```

响应体使用标准事件流帧：

```text
id: 8
event: run.patch
data: {"revision":8,"phase":"organize","current_node_id":"organize","node_statuses":{"search":"completed","organize":"running"},"logs_append":[...]}
```

`id` 与 Run 的单调递增 `revision` 一致。首次连接和断线重连都提交客户端已经收到的版本，避免重复快照：

```json
{"after_revision":7}
```

创建 Run 的普通 HTTP 响应已经包含完整状态，因此首次建立运行流且版本一致时不会重复发送首帧。正常运行只发送 `run.patch`：

- `node_statuses`：只包含状态发生变化的节点；
- `logs_append`：只包含新增日志；
- `node_outputs`：只包含产物目录发生变化的节点；
- `status`、`phase`、`result` 等字段：仅在自身变化时出现。

客户端断线期间如果版本已经落后，服务端从数据库中查询 `revision > after_revision` 的事件继续发送；缺少对应历史基线时先发送一次完整 `run.snapshot` 进行状态校准。服务端不再因为耗时变化每秒发送数据；空闲期间每 15 秒发送一次 `: ping` 注释心跳，运行耗时由前端根据 `created_at` 本地计算。

事件流在以下状态主动结束：

- `waiting_user`：遇到输入或审批节点；
- `completed`：运行完成；
- `cancelled`：运行取消。

## 分段运行时序

```text
POST /api/runs
        │ 创建 Run
        ▼
POST /api/runs/{id}/run-events
        │ 持续接收 run.patch
        ▼
waiting_user ── 服务端结束本段响应流
        │
        ▼
POST /api/runs/{id}/resume
        │ 提交输入或审批决定
        ▼
POST /api/runs/{id}/run-events
        │ 从新的 revision 继续
        ▼
completed ── 服务端结束响应流
```

初始输入恢复：

```json
{"inputs":{"keyword":"AI 工作台多类型产物"}}
```

审批恢复：

```json
{"decision":"approve","comment":""}
```

拒绝时 `comment` 必填。`resume` 成功后会返回最新 Run 快照，前端使用其中的 `revision` 打开下一段 `run-events`。

这里没有使用浏览器 `EventSource`，因为 `EventSource` 只能发 GET。前端通过 `fetch()` 发 POST，并自行解析 `text/event-stream` 响应帧。

## 节点输出

完整 Run 快照通过 `node_outputs` 返回节点产物元数据；增量事件只返回发生变化的节点产物。两者都不包含文字正文、JSON 正文或 Excel 预览行。测试工作流 `artifact-showcase` 覆盖 `text`、`json`、`html` 和 `excel`，人工确认节点复用上游待审核制品。Agno 的原始生命周期事件在服务端转换为现有 `run.patch`，不会直接暴露给前端。

| 节点 | 产物 |
|---|---|
| 配置测试主题 | 1 份 JSON 配置 |
| 生成文字与 JSON | 2 份文字、2 份 JSON |
| 生成 HTML 报告 | 2 份沙箱 HTML |
| 确认产物预览 | 暂停时复用 2 份 HTML；通过后增加审批记录 |
| 生成 Excel 与总结 | 2 份 Excel、1 份 JSON |

前端不以 `type` 作为产物唯一标识，而是使用每份产物的 `id`。因此一个节点返回多个相同 `type` 时，会显示为多个可独立切换的产物标签。

```json
{
  "node_outputs": {
    "organize": [
      {
        "id": "report-html-main",
        "type": "html",
        "title": "HTML 概览报告",
        "name": "report.html",
        "size": 296,
        "content_url": "/api/runs/550e8400-e29b-41d4-a716-446655440000/artifacts/report-html-main/content"
      }
    ]
  }
}
```

用户选中产物后，前端请求其 `content_url`：文字返回 `text/plain`，JSON 返回 JSON 正文，HTML 返回安全预览页面，Excel 返回工作表名称、总行数和预览行。历史 Run 也使用同一套“先元数据、后内容”的加载方式。
