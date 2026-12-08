# AI Workbench FastAPI + Agno Backend

FastAPI 服务负责创建 Run、接收用户输入和审核决定，并通过 `text/event-stream` 形式的 Streamable HTTP 推送运行状态、节点、日志和产物元数据。`app/registry.py` 定义注册协议，`app/registrations.py` 注册具体 Agent/Workflow；`app/storage.py` 使用 SQLite 将工作台 Run 持久化到 `data/workbench.db`，产物正文通过独立 HTTP 接口按需加载。

当前注册了两个 Agno Workflow：`artifact-showcase` 和 `news-tag-statistics`。创建接口使用 `target_type + target_id` 查找注册项；运行过程从注册项取得工厂、节点、输入转换、审批节点和最终节点，不再在 FastAPI 中按 Workflow ID 分支。Agent 与 Workflow 使用同一注册协议，当前尚未注册可执行 Agent。

新建的 `run_id` 和 Agno `session_id` 分别使用独立 UUID；同一个 `run_id` 同时作为工作台主键和 Agno Workflow Run ID。已有历史 Run ID 保持不变。

`workflows/artifact_showcase.py` 的默认工厂使用 `AsyncSqliteDb`，四个函数 Step 均为异步 executor。现有 FastAPI Runtime 为保持阶段边界，暂时使用 `create_sync_artifact_showcase_workflow()`；下一阶段再移除线程桥接并切换到 `arun()` / `acontinue_run()`。

正常运行流使用增量 `run.patch`；只有客户端版本落后、需要恢复状态时才返回完整 `run.snapshot`。

`run-events` 在 Agno Workflow 遇到 `HumanReview` 时以 `waiting_user` 结束当前响应；客户端调用 `resume` 记录决定后，再使用新的 revision 建立下一段运行流，服务端调用 Agno `continue_run()` 从持久化状态继续。

SQLite 同时维护 `runs` 当前状态表和 `run_events` 不可变事件表。每个 Agno 流事件先写入 `run_events`，包含完整工作台状态快照和原始引擎事件 JSON。GET `/api/runs/{run_id}/run-events` 查询历史事件；POST 同一路径按 revision 轮询数据库并建立实时事件流，不再读取进程内 `RUNS` 生成实时 patch。

## TODO：持久化任务调度

当前 `run.start` 和 `run.resume` 由进程内 `asyncio.Task` 执行。后续生产化时改为“事务 Outbox + 消息队列 + 独立 Agno Worker”：消息只传 `command_id`、`run_id`、`session_id` 和期望 revision，Worker 需要实现幂等消费、ACK、租约/心跳、失败重试和同一 Run 的顺序控制。前端接口及 `run_events` 读取模型保持不变。

前端静态文件位于上一级 `ai-workbench/frontend/`，由 FastAPI 的 `StaticFiles` 统一托管。

## 启动

在 `backend` 目录执行：

```powershell
uv sync
uv run python .\main.py
```

也可以直接使用 Uvicorn：

```powershell
uv run uvicorn app.api:app --host 127.0.0.1 --port 8765
```

启动后访问：

- 工作台：`http://127.0.0.1:8765`
- OpenAPI：`http://127.0.0.1:8765/docs`
- 健康检查：`http://127.0.0.1:8765/api/health`
