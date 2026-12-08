# AI 工作台界面原型

这是一个不依赖构建工具的静态原型，用于验证以运行结果为核心的 AI 工作台布局。

## 项目结构

```text
ai-workbench/
├─ frontend/                    # HTML、JavaScript、样式
├─ docs/
│  └─ API.md                    # HTTP 与事件协议
└─ backend/
   ├─ app/
   │  ├─ api.py                 # FastAPI 路由与 Run 编排
   │  ├─ registry.py            # Agent/Workflow 注册模型
   │  ├─ registrations.py       # 具体注册项
   │  └─ storage.py             # SQLite Run/Event 存储
   ├─ workflows/
   │  ├─ artifact_showcase.py
   │  └─ news_tag_statistics.py
   ├─ data/                     # SQLite 数据文件
   ├─ main.py                   # 启动入口
   └─ pyproject.toml
```

## 页面分区

- 顶部：当前 Run 的状态、耗时、Token 和费用；
- 上部紧凑流程：提供节点上下文、执行状态与耗时；
- 主区域左侧：通过“运行结果 / 运行日志”Tabs 在同一面板切换，结果支持工作簿、文字、JSON 和 HTML 查看器；
- 运行日志：只展示当前选中节点自己的累计日志，切换节点时切换对应日志记录；
- 输出标签：同一节点可在文字、JSON、HTML 和 Excel 制品间切换；
- 主区域右侧：承接当前节点所需的关键词输入、用户确认或节点状态说明；
- 左侧：工作台能力导航和最近运行记录。

## FastAPI + Agno Runtime

`backend/app/api.py` 使用 FastAPI 提供工作台接口，`backend/app/registry.py` 与 `backend/app/registrations.py` 提供 Agent/Workflow 注册中心，具体 Agno 定义统一放在 `backend/workflows/`。`backend/app/storage.py` 使用 SQLite 持久化工作台 Run 和原始 Agno 事件；`backend/main.py` 是统一启动入口。页面文件位于 `frontend/`。前端通过 POST + `fetch()` 分段读取 `text/event-stream`：服务端按 revision 从数据库 `run_events` 读取记录并转换为 `run.patch`，遇到 Agno `HumanReview` 后结束当前流，用户提交 `resume` 后再打开下一段。断线缺少基线时才接收全量 `run.snapshot`；具体产物在用户选中时通过 HTTP 按需加载。接口说明见 `docs/API.md`。

当前注册了 `artifact-showcase` 与 `news-tag-statistics` 两个 Workflow。页面运行按钮暂时仍选择 `artifact-showcase`；后端已经可以通过 `target_type + target_id` 创建任一已注册目标。旧的 `keyword-search-demo` 与 FastAPI Mock Runtime 已移除。

新增后端目标时，在 `backend/app/registrations.py` 注册定义即可；FastAPI 运行入口不再直接 import 或判断具体 Workflow ID。注册项负责提供工厂函数、节点、输入 Schema、输入转换和可选审批配置。当前没有可执行的 Agno Agent 模块，因此 Agent 注册列表为空。

## Agno 工作流定义

`backend/workflows/artifact_showcase.py` 定义了 `artifact-showcase` 工作流。它由四个 Agno Step 组成：

1. 生成两份文字和两份 JSON 产物；
2. 生成两份 HTML 产物；
3. 使用 Agno `HumanReview` 暂停并等待用户确认；
4. 确认后生成两份 Excel 预览和一份 JSON 运行摘要。

默认 Workflow 工厂已经使用 `AsyncSqliteDb` 和异步 Step executor，为后续 FastAPI Runtime 切换到 `arun()` / `acontinue_run()` 做准备。当前 Runtime 暂时调用单独的同步兼容工厂，异步运行时迁移尚未开始。

这些 Step 暂时使用确定性的 Python 函数，因此不需要配置模型或 API Key。所有节点都通过 `StepOutput.content` 返回统一的工作台产物协议：

```json
{
  "node_id": "prepare",
  "message": "节点说明",
  "artifacts": [
    {
      "id": "search-json-metrics",
      "type": "json",
      "title": "指标数据",
      "name": "metrics.json",
      "content": {}
    }
  ]
}
```

工作流使用 `data/workbench.db` 保存 Agno 的暂停与恢复状态。FastAPI 将 Agno 的 `WorkflowStarted`、`StepStarted`、`StepOutput`、`StepPaused`、`WorkflowPaused` 和完成/失败事件转换为工作台 `run.patch`，前端协议无需改变。

页面加载时不会创建 Run。用户先填写测试主题，点击“运行”后调用创建接口；Run 落库后服务端立即启动 Agno 后台任务，前端随后建立第一段 `run-events` 订阅执行事件。

> TODO：生产化时将进程内 Agno 后台任务替换为事务 Outbox、消息队列和独立 Worker；保留当前 FastAPI 与前端的 Run/事件协议。

左侧“最近运行”通过 `GET /api/runs` 从 SQLite 读取。点击历史 Run 后查询完整快照并恢复节点、日志与产物；运行中的 Run 会继续连接事件流，等待审批的 Run 会恢复审批操作区。

## 启动

```powershell
cd .\backend
uv sync
uv run python .\main.py
```

服务会从 `frontend/` 加载 `index.html`、`app.js` 和 `styles.css`。

## 产品边界

工作台是一套独立的流程执行与结果查看产品。任何 Agent、脚本、任务系统或工作流引擎都可以通过 API 接入；工作台不引用其内部任务模型，也不要求它们使用某个特定 SDK。

本次只实现了代码，没有启动本地服务。
