from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .registrations import EXECUTION_REGISTRY
from .registry import ExecutionRegistration, TargetType
from .storage import SQLiteRunStore

HOST, PORT = "127.0.0.1", 8765
STATIC_DIR = Path(__file__).resolve().parents[2] / "frontend"
RUN_STORE = SQLiteRunStore(
    Path(__file__).resolve().parents[1] / "data" / "workbench.db"
)
RUN_STORE.initialize()
RUNS: dict[str, dict[str, Any]] = RUN_STORE.load_all()
LOCK = asyncio.Lock()
RUN_TASKS: dict[str, asyncio.Task[None]] = {}


class CreateRunInput(BaseModel):
    target_type: Literal["agent", "workflow"] = "workflow"
    target_id: str | None = None
    workflow_id: str | None = None
    inputs: dict[str, Any] | None = None


class StreamRunInput(BaseModel):
    after_revision: int = Field(default=0, ge=0)


class ResumeRunInput(BaseModel):
    inputs: dict[str, Any] | None = None
    decision: Literal["approve", "reject"] | None = None
    comment: str = Field(default="", max_length=1000)


def resolve_create_target(payload: CreateRunInput) -> ExecutionRegistration:
    target_id = payload.target_id or payload.workflow_id or "artifact-showcase"
    if payload.workflow_id and payload.target_type != "workflow":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="workflow_id_requires_workflow_target_type",
        )
    if payload.target_id and payload.workflow_id and payload.target_id != payload.workflow_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="target_id_and_workflow_id_conflict",
        )
    try:
        return EXECUTION_REGISTRY.get(payload.target_type, target_id)
    except KeyError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="execution_target_not_found",
        ) from error


def registration_for_run(run: dict[str, Any]) -> ExecutionRegistration:
    target_type = str(run.get("target_type") or "workflow")
    target_id = str(run.get("target_id") or run.get("workflow_id") or "")
    definition_version = run.get("definition_version")
    if definition_version == "legacy":
        definition_version = None
    try:
        return EXECUTION_REGISTRY.get(  # type: ignore[arg-type]
            target_type,
            target_id,
            definition_version,
        )
    except KeyError as error:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="execution_registration_not_available",
        ) from error


def normalize_run_inputs(
    registration: ExecutionRegistration,
    raw_inputs: dict[str, Any] | None,
) -> dict[str, Any]:
    try:
        return registration.normalize_inputs(raw_inputs or {})
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(error),
        ) from error


def now_text() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def add_log(run: dict[str, Any], node: str, level: str, message: str) -> None:
    run["logs"].append({
        "sequence": len(run["logs"]) + 1,
        "timestamp": now_text(),
        "node_id": node,
        "level": level,
        "message": message,
    })
    run["revision"] += 1


def normalize_agno_artifact(raw: dict[str, Any]) -> dict[str, Any]:
    artifact = dict(raw)
    content = artifact.get("content")
    artifact.setdefault(
        "size",
        len(json.dumps(content, ensure_ascii=False, default=str).encode("utf-8")),
    )
    if artifact.get("type") == "excel" and isinstance(content, dict):
        sheets = content.get("sheets") or []
        if sheets:
            first_sheet = sheets[0]
            rows = first_sheet.get("rows") or []
            artifact["sheet"] = first_sheet.get("name", "Sheet1")
            artifact["total_rows"] = len(rows)
            artifact["preview_rows"] = rows
    return artifact


def set_agno_node_status(run: dict[str, Any], node_id: str, node_status: str) -> bool:
    statuses = run["node_statuses"]
    if statuses.get(node_id) == node_status:
        return False
    statuses[node_id] = node_status
    return True


def store_agno_step_content(run: dict[str, Any], content: Any) -> bool:
    if not isinstance(content, dict):
        return False
    node_id = content.get("node_id")
    if node_id not in run["outputs"]:
        return False
    artifacts = [
        normalize_agno_artifact(artifact)
        for artifact in content.get("artifacts", [])
        if isinstance(artifact, dict) and artifact.get("id")
    ]
    if node_id == registration_for_run(run).review_node_id:
        existing = {artifact["id"]: artifact for artifact in run["outputs"][node_id]}
        existing.update({artifact["id"]: artifact for artifact in artifacts})
        artifacts = list(existing.values())
    changed = run["outputs"].get(node_id) != artifacts
    if changed:
        run["outputs"][node_id] = artifacts
        run["revision"] += 1
    message = str(content.get("message") or "").strip()
    if message and run["output_messages"].get(node_id) != message:
        run["output_messages"][node_id] = message
        add_log(run, node_id, "AGENT", message)
        changed = True
    return changed


def serialize_agno_event(event: Any) -> dict[str, Any]:
    fields = (
        "event",
        "event_index",
        "created_at",
        "workflow_id",
        "workflow_name",
        "run_id",
        "session_id",
        "step_id",
        "step_name",
        "step_index",
        "status",
        "content",
        "content_type",
        "error",
        "error_type",
        "confirmation_message",
        "requires_confirmation",
    )
    data = {
        field: getattr(event, field)
        for field in fields
        if getattr(event, field, None) is not None
    }
    data.setdefault("event", type(event).__name__)
    return json.loads(json.dumps(data, ensure_ascii=False, default=str))


def apply_agno_event(run: dict[str, Any], event: Any) -> str | None:
    if run["phase"] == "cancelled":
        return None
    registration = registration_for_run(run)
    event_name = str(getattr(event, "event", type(event).__name__))
    node_id = getattr(event, "step_id", None)
    content = getattr(event, "content", None)
    changed = False
    event_type = "run.updated"

    if event_name == "WorkflowStarted":
        if run["phase"] in {"ready", "resume_ready"}:
            run["phase"] = "running"
            run["revision"] += 1
            changed = True
        add_log(
            run,
            registration.input_node_id,
            "SYSTEM",
            "Agno 工作流开始执行",
        )
        changed = True
        event_type = "run.started"
    elif event_name in {"StepStarted", "StepContinued"} and node_id in run["node_statuses"]:
        run["phase"] = node_id
        changed = set_agno_node_status(run, node_id, "running") or changed
        if changed:
            action = "继续执行" if event_name == "StepContinued" else "开始执行"
            add_log(run, node_id, "AGENT", f"Agno 节点{action}：{getattr(event, 'step_name', node_id)}")
        event_type = "run.phase_changed"
    elif event_name == "StepOutput":
        step_output = getattr(event, "step_output", None)
        changed = store_agno_step_content(run, getattr(step_output, "content", None))
        event_type = "run.output"
    elif event_name == "StepCompleted" and node_id in run["node_statuses"]:
        changed = store_agno_step_content(run, content) or changed
        if set_agno_node_status(run, node_id, "completed"):
            add_log(run, node_id, "SUCCESS", "Agno 节点执行完成")
            changed = True
        event_type = "run.phase_changed"
    elif event_name in {"StepPaused", "WorkflowPaused"}:
        paused_node = (
            node_id
            if node_id in run["node_statuses"]
            else registration.review_node_id
        )
        if paused_node is None:
            raise RuntimeError(
                f"workflow paused without a registered review node: {registration.target_id}"
            )
        run["phase"] = paused_node
        changed = set_agno_node_status(run, paused_node, "waiting_user") or changed
        review_outputs = list(
            run["outputs"].get(registration.review_source_node_id or "", [])
        )
        if review_outputs and run["outputs"].get(paused_node) != review_outputs:
            run["outputs"][paused_node] = review_outputs
            run["revision"] += 1
            changed = True
        if not run.get("pause_logged"):
            message = getattr(event, "confirmation_message", None) or "运行已暂停，请确认当前产物"
            add_log(run, paused_node, "SYSTEM", str(message))
            run["pause_logged"] = True
            changed = True
        event_type = "run.waiting_user"
    elif event_name in {"StepError", "WorkflowError"}:
        run["phase"] = "failed"
        for pending_node, pending_status in list(run["node_statuses"].items()):
            if pending_status in {"pending", "running"}:
                run["node_statuses"][pending_node] = "skipped"
        error = getattr(event, "error", None) or "Agno 工作流执行失败"
        add_log(run, node_id or "input", "ERROR", str(error))
        changed = True
        event_type = "run.failed"
    elif event_name == "WorkflowCancelled":
        rejected = (run.get("decision") or {}).get("value") == "reject"
        run["phase"] = "rejected" if rejected else "cancelled"
        for pending_node, pending_status in list(run["node_statuses"].items()):
            if pending_status in {"pending", "running", "waiting_user"}:
                run["node_statuses"][pending_node] = "skipped"
        add_log(
            run,
            registration.review_node_id or run.get("active_node") or registration.input_node_id,
            "INFO",
            "Agno 工作流已按用户决定终止",
        )
        changed = True
        event_type = "run.rejected" if rejected else "run.cancelled"
    elif event_name == "WorkflowCompleted":
        if (run.get("decision") or {}).get("value") == "reject":
            run["phase"] = "rejected"
            for pending_node, pending_status in list(run["node_statuses"].items()):
                if pending_status in {"pending", "running", "waiting_user"}:
                    run["node_statuses"][pending_node] = "skipped"
            add_log(
                run,
                registration.review_node_id or registration.input_node_id,
                "INFO",
                "Agno 工作流已按用户决定终止",
            )
            changed = True
            event_type = "run.rejected"
        elif run["phase"] not in {"rejected", "cancelled", "failed"}:
            run["phase"] = "completed"
            for completed_node in run["node_statuses"]:
                run["node_statuses"][completed_node] = "completed"
            add_log(
                run,
                registration.final_node_id or run.get("active_node") or registration.input_node_id,
                "SYSTEM",
                "Agno 工作流运行完成",
            )
            changed = True
            event_type = "run.completed"

    return event_type if changed else None


def snapshot_agno(run: dict[str, Any]) -> dict[str, Any]:
    statuses = run["node_statuses"]
    full_outputs = run["outputs"]
    node_outputs = {
        node_id: [artifact_metadata(run["run_id"], output) for output in outputs]
        for node_id, outputs in full_outputs.items()
    }
    nodes = [
        {"id": node, "name": name, "type": kind, "status": statuses[node]}
        for node, name, kind in run["nodes"]
    ]
    current = next(
        (node["id"] for node in nodes if node["status"] in {"running", "waiting_user"}),
        None,
    )
    terminal_statuses = {
        "completed": "completed",
        "rejected": "completed",
        "failed": "failed",
        "cancelled": "cancelled",
    }
    if run["phase"] == "waiting_input" or "waiting_user" in statuses.values():
        run_status = "waiting_user"
    else:
        run_status = terminal_statuses.get(run["phase"], "running")
    input_node_id = registration_for_run(run).input_node_id
    unique_outputs = {
        output["id"]: output
        for node_id, outputs in full_outputs.items()
        if node_id != input_node_id
        for output in outputs
    }
    result = None
    if unique_outputs:
        result = {
            "type": "artifact_collection",
            "title": f"{run['workflow_name']}结果",
            "artifact_types": sorted({output["type"] for output in unique_outputs.values()}),
            "artifact_count": len(unique_outputs),
        }
    return {
        "run_id": run["run_id"],
        "target_type": run.get("target_type", "workflow"),
        "target_id": run.get("target_id", run["workflow_id"]),
        "target_name": run.get("target_name", run["workflow_name"]),
        "definition_version": run.get("definition_version", "legacy"),
        "workflow_id": run["workflow_id"],
        "workflow_name": run["workflow_name"],
        "runtime": "agno",
        "revision": run["revision"],
        "status": run_status,
        "phase": run["phase"],
        "current_node_id": current,
        "created_at": run["created_at"],
        "elapsed_seconds": round(time.time() - run["created_at_epoch"]),
        "input": dict(run.get("inputs") or {"keyword": run.get("keyword")}),
        "decision": run.get("decision"),
        "nodes": nodes,
        "logs": list(run["logs"]),
        "result": result,
        "node_outputs": node_outputs,
    }


def artifact_metadata(run_id: str, output: dict[str, Any]) -> dict[str, Any]:
    metadata = {
        key: value
        for key, value in output.items()
        if key not in {"content", "preview_rows", "url"}
    }
    metadata["content_url"] = f"/api/runs/{run_id}/artifacts/{output['id']}/content"
    return metadata


def snapshot(run: dict[str, Any]) -> dict[str, Any]:
    return snapshot_agno(run)


def build_run_patch(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    patch: dict[str, Any] = {"revision": current["revision"]}
    for field in ("status", "phase", "current_node_id", "input", "decision", "result"):
        if previous.get(field) != current.get(field):
            patch[field] = current.get(field)

    previous_nodes = {node["id"]: node for node in previous["nodes"]}
    changed_statuses = {
        node["id"]: node["status"]
        for node in current["nodes"]
        if previous_nodes.get(node["id"], {}).get("status") != node["status"]
    }
    if changed_statuses:
        patch["node_statuses"] = changed_statuses

    previous_logs = previous["logs"]
    current_logs = current["logs"]
    if len(current_logs) > len(previous_logs):
        patch["logs_append"] = current_logs[len(previous_logs):]

    changed_outputs = {
        node_id: outputs
        for node_id, outputs in current["node_outputs"].items()
        if previous["node_outputs"].get(node_id) != outputs
    }
    if changed_outputs:
        patch["node_outputs"] = changed_outputs
    return patch


def require_run(run_id: str) -> dict[str, Any]:
    run = RUNS.get(run_id)
    if run is None:
        run = RUN_STORE.get(run_id)
        if run is not None:
            RUNS[run_id] = run
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="run_not_found")
    if run.get("runtime") != "agno":
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="legacy_mock_run_not_supported",
        )
    return run


def produce_agno_events(
    config: dict[str, Any],
    loop: asyncio.AbstractEventLoop,
    queue: asyncio.Queue[tuple[str, Any]],
) -> None:
    try:
        registration = EXECUTION_REGISTRY.get(
            config["target_type"],
            config["target_id"],
            config["definition_version"],
        )
        if registration.engine_kind != "agno_workflow":
            raise RuntimeError(
                f"unsupported execution engine: {registration.engine_kind}"
            )
        workflow = registration.factory()
        if config["mode"] == "start":
            events = workflow.run(
                input=config["engine_input"],
                run_id=config["run_id"],
                session_id=config["session_id"],
                stream=True,
                stream_events=True,
            )
        else:
            run_output = workflow.get_run_output(
                run_id=config["run_id"],
                session_id=config["session_id"],
            )
            if run_output is None or not run_output.is_paused:
                raise RuntimeError("agno_paused_run_not_found")
            requirements = list(run_output.steps_requiring_confirmation)
            if not requirements:
                raise RuntimeError("agno_confirmation_requirement_not_found")
            for requirement in requirements:
                if config["decision"] == "approve":
                    requirement.confirm()
                elif config["comment"]:
                    requirement.reject(feedback=config["comment"])
                else:
                    requirement.reject()
            events = workflow.continue_run(
                run_response=run_output,
                stream=True,
                stream_events=True,
            )
        for event in events:  # 迭代
            loop.call_soon_threadsafe(queue.put_nowait, ("event", event))
    except Exception as error:
        loop.call_soon_threadsafe(queue.put_nowait, ("error", error))
    finally:
        loop.call_soon_threadsafe(queue.put_nowait, ("done", None))


async def execute_agno_segment(run_id: str) -> None:
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
    loop = asyncio.get_running_loop()
    async with LOCK:
        run = require_run(run_id)
        registration = registration_for_run(run)
        decision = run.get("decision") or {}
        config = {
            "mode": "continue" if run["phase"] == "resume_ready" else "start",
            "run_id": run_id,
            "session_id": run["session_id"],
            "target_type": registration.target_type,
            "target_id": registration.target_id,
            "definition_version": registration.version,
            "engine_input": registration.build_engine_input(
                run.get("inputs") or {"keyword": run.get("keyword")}
            ),
            "decision": decision.get("value"),
            "comment": decision.get("comment", ""),
        }
    producer = asyncio.create_task(
        asyncio.to_thread(produce_agno_events, config, loop, queue)
    )
    try:
        while True:
            kind, payload = await queue.get()
            if kind == "done":
                break
            async with LOCK:
                run = require_run(run_id)
                if kind == "error":
                    if run["phase"] != "cancelled":
                        run["phase"] = "failed"
                        for node_id, node_status in list(run["node_statuses"].items()):
                            if node_status in {"pending", "running", "waiting_user"}:
                                run["node_statuses"][node_id] = "skipped"
                        add_log(run, run.get("active_node") or "input", "ERROR", str(payload))
                        RUN_STORE.save(
                            run,
                            "run.failed",
                            engine_event={"event": "RuntimeError", "error": str(payload)},
                        )
                    continue
                node_id = getattr(payload, "step_id", None)
                if node_id in run["node_statuses"]:
                    run["active_node"] = node_id
                event_type = apply_agno_event(run, payload)
                engine_event = serialize_agno_event(payload)
                if event_type is None:
                    run["revision"] += 1
                    event_type = f"agno.{engine_event['event']}"
                RUN_STORE.save(run, event_type, engine_event=engine_event)
            await asyncio.sleep(0.25)
    finally:
        await producer
        current = asyncio.current_task()
        if RUN_TASKS.get(run_id) is current:
            RUN_TASKS.pop(run_id, None)


def schedule_agno_segment_locked(run_id: str) -> None:
    # TODO(queue): replace the in-process asyncio.Task with a durable command
    # queue + worker. Publish run.start/run.resume through a transactional
    # outbox, consume idempotently by command_id/run revision, and keep
    # run_events as the frontend's streaming/read model.
    task = RUN_TASKS.get(run_id)
    if task is None or task.done():  # 创建后台任务
        RUN_TASKS[run_id] = asyncio.create_task(execute_agno_segment(run_id))


async def ensure_agno_segment(run_id: str) -> None:
    async with LOCK:
        run = require_run(run_id)
        if run.get("runtime") != "agno" or run["phase"] not in {"ready", "resume_ready"}:
            return
        schedule_agno_segment_locked(run_id)


app = FastAPI(title="AI Workbench API", version="2.0.0")


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "ai-workbench",
        "framework": "fastapi",
        "workflow_runtime": "agno",
        "registered_agents": len(EXECUTION_REGISTRY.list("agent")),
        "registered_workflows": len(EXECUTION_REGISTRY.list("workflow")),
    }


def registration_response(
    target_type: TargetType,
    target_id: str,
) -> dict[str, Any]:
    try:
        return EXECUTION_REGISTRY.get(target_type, target_id).public_metadata()
    except KeyError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="execution_target_not_found",
        ) from error


@app.get("/api/agents")
async def list_agents() -> dict[str, Any]:
    return {
        "items": [
            registration.public_metadata()
            for registration in EXECUTION_REGISTRY.list("agent")
        ]
    }


@app.get("/api/agents/{agent_id}")
async def get_agent(agent_id: str) -> dict[str, Any]:
    return registration_response("agent", agent_id)


@app.get("/api/workflows")
async def list_workflows() -> dict[str, Any]:
    return {
        "items": [
            registration.public_metadata()
            for registration in EXECUTION_REGISTRY.list("workflow")
        ]
    }


@app.get("/api/workflows/{workflow_id}")
async def get_workflow(workflow_id: str) -> dict[str, Any]:
    return registration_response("workflow", workflow_id)


@app.post("/api/runs", status_code=status.HTTP_201_CREATED)
async def create_run(payload: CreateRunInput) -> dict[str, Any]:
    async with LOCK:
        registration = resolve_create_target(payload)
        run_id = str(uuid.uuid4())
        clock = time.time()
        run = {
            "run_id": run_id,
            "target_type": registration.target_type,
            "target_id": registration.target_id,
            "target_name": registration.name,
            "definition_version": registration.version,
            # Retained for existing clients and the current SQLite schema.
            "workflow_id": registration.target_id,
            "workflow_name": registration.name,
            "nodes": list(registration.nodes),
            "created_at": now_text(),
            "created_at_epoch": clock,
            "phase": "waiting_input",
            "phase_started_at": clock,
            "keyword": None,
            "inputs": {},
            "decision": None,
            "logs": [],
            "revision": 0,
            "runtime": registration.runtime,
            "engine_kind": registration.engine_kind,
        }
        run.update({
            "session_id": str(uuid.uuid4()),
            "node_statuses": {
                node_id: "pending" for node_id, _name, _kind in registration.nodes
            },
            "outputs": {
                node_id: [] for node_id, _name, _kind in registration.nodes
            },
            "output_messages": {},
            "pause_logged": False,
        })
        add_log(
            run,
            registration.input_node_id,
            "SYSTEM",
            f"{registration.name}已创建",
        )
        if payload.inputs:
            inputs = normalize_run_inputs(registration, payload.inputs)
            run["inputs"] = inputs
            run["keyword"] = inputs.get("keyword")
            run["phase"] = "ready"
            run["node_statuses"][registration.input_node_id] = "completed"
            run["outputs"][registration.input_node_id] = [
                normalize_agno_artifact(registration.build_input_artifact(inputs))
            ]
            add_log(run, registration.input_node_id, "SUCCESS", "已接收运行输入")
        else:
            run["node_statuses"][registration.input_node_id] = "waiting_user"
            add_log(run, registration.input_node_id, "SYSTEM", "等待用户输入")
        RUNS[run_id] = run
        RUN_STORE.save(run, "run.created")
        if payload.inputs:
            schedule_agno_segment_locked(run_id)
        return snapshot(run)


@app.get("/api/runs")
async def list_runs(
    limit: int = 50,
    target_type: Literal["agent", "workflow"] | None = None,
    target_id: str | None = None,
) -> dict[str, Any]:
    safe_limit = min(max(limit, 1), 200)
    return {
        "items": RUN_STORE.list_summaries(
            safe_limit,
            runtime="agno",
            target_type=target_type,
            target_id=target_id,
        )
    }


@app.get("/api/runs/{run_id}")
async def get_run(run_id: str) -> dict[str, Any]:
    async with LOCK:
        return snapshot(require_run(run_id))


@app.get("/api/runs/{run_id}/artifacts/{artifact_id}/content")
async def get_artifact_content(run_id: str, artifact_id: str) -> Any:
    async with LOCK:
        run = require_run(run_id)
        outputs = run["outputs"]
        artifact = next(
            (
                output
                for node_outputs in outputs.values()
                for output in node_outputs
                if output["id"] == artifact_id
            ),
            None,
        )
    if artifact is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="artifact_not_found")
    if artifact["type"] == "text":
        return PlainTextResponse(artifact["content"], media_type="text/plain; charset=utf-8")
    if artifact["type"] == "html":
        return HTMLResponse(
            artifact["content"],
            headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"},
        )
    if artifact["type"] == "excel":
        return {
            "sheet": artifact["sheet"],
            "total_rows": artifact["total_rows"],
            "preview_rows": artifact["preview_rows"],
        }
    return artifact["content"]


@app.get("/api/runs/{run_id}/run-events")
async def list_run_events(
    run_id: str,
    after_revision: int = 0,
    limit: int = 200,
) -> dict[str, Any]:
    require_run(run_id)
    safe_revision = max(after_revision, 0)
    safe_limit = min(max(limit, 1), 1000)
    return {"items": RUN_STORE.list_events(run_id, safe_revision, safe_limit)}


@app.post("/api/runs/{run_id}/run-events")
async def stream_run(run_id: str, request: Request, payload: StreamRunInput) -> StreamingResponse:
    require_run(run_id)
    await ensure_agno_segment(run_id)

    async def event_generator():
        last_revision = payload.after_revision
        heartbeat_at = time.monotonic()
        baseline = RUN_STORE.get_event_at_or_before(run_id, last_revision)
        previous_state = (
            snapshot(baseline["payload"])
            if baseline is not None
            else None
        )
        while not await request.is_disconnected():
            stored_events = RUN_STORE.list_events(run_id, last_revision, limit=200)
            if stored_events:
                for stored_event in stored_events:
                    state = snapshot(stored_event["payload"])
                    if previous_state is None:
                        event_name = "run.snapshot"
                        event_data = state
                    else:
                        event_name = "run.patch"
                        event_data = build_run_patch(previous_state, state)
                    data = json.dumps(event_data, ensure_ascii=False, separators=(",", ":"))
                    yield f"id: {state['revision']}\nevent: {event_name}\ndata: {data}\n\n"
                    last_revision = state["revision"]
                    previous_state = state
                    heartbeat_at = time.monotonic()
                    if state["status"] in {"waiting_user", "completed", "cancelled", "failed"}:
                        return
                continue

            latest_run = RUN_STORE.get(run_id)
            if latest_run is None:
                return
            state = snapshot(latest_run)
            if state["revision"] > last_revision:
                data = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
                yield f"id: {state['revision']}\nevent: run.snapshot\ndata: {data}\n\n"
                last_revision = state["revision"]
                previous_state = state
                heartbeat_at = time.monotonic()
            elif time.monotonic() - heartbeat_at >= 15:
                yield f": ping {now_text()}\n\n"
                heartbeat_at = time.monotonic()
            if state["status"] in {"waiting_user", "completed", "cancelled", "failed"}:
                return
            await asyncio.sleep(0.2)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"},
    )


@app.post("/api/runs/{run_id}/resume")
async def resume_run(run_id: str, payload: ResumeRunInput) -> dict[str, Any]:
    async with LOCK:
        run = require_run(run_id)
        registration = registration_for_run(run)
        if run["phase"] == "waiting_input":
            inputs = normalize_run_inputs(registration, payload.inputs)
            run["inputs"] = inputs
            run["keyword"] = inputs.get("keyword")
            run["phase"] = "ready"
            run["node_statuses"][registration.input_node_id] = "completed"
            run["outputs"][registration.input_node_id] = [
                normalize_agno_artifact(registration.build_input_artifact(inputs))
            ]
            add_log(run, registration.input_node_id, "SUCCESS", "已接收运行输入")
            RUN_STORE.save(run, "run.resumed")
            schedule_agno_segment_locked(run_id)
            return snapshot(run)
        waiting_node = next(
            (
                node_id
                for node_id, node_status in run["node_statuses"].items()
                if node_status == "waiting_user"
                and node_id != registration.input_node_id
            ),
            None,
        )
        if waiting_node is not None:
            if payload.decision is None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="decision_required",
                )
            if payload.decision == "reject" and not payload.comment.strip():
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="reject_comment_required",
                )
            run["decision"] = {
                "value": payload.decision,
                "comment": payload.comment.strip(),
            }
            run["phase"] = "resume_ready"
            run["node_statuses"][waiting_node] = "running"
            action = "确认" if payload.decision == "approve" else "拒绝"
            message = f"用户已{action}当前产物"
            if payload.comment.strip():
                message += f"：{payload.comment.strip()}"
            add_log(
                run,
                waiting_node,
                "SUCCESS" if payload.decision == "approve" else "INFO",
                message,
            )
            RUN_STORE.save(run, "run.resumed")
            schedule_agno_segment_locked(run_id)
            return snapshot(run)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="run_not_waiting_user",
        )


@app.post("/api/runs/{run_id}/cancel")
async def cancel_run(run_id: str) -> dict[str, Any]:
    async with LOCK:
        run = require_run(run_id)
        previous = run["phase"]
        run["phase"] = "cancelled"
        for node_id, node_status in list(run["node_statuses"].items()):
            if node_status in {"pending", "running", "waiting_user"}:
                run["node_statuses"][node_id] = "skipped"
        registration = registration_for_run(run)
        node = (
            previous
            if previous in run["node_statuses"]
            else registration.input_node_id
        )
        add_log(run, node, "SYSTEM", "运行已由用户停止")
        RUN_STORE.save(run, "run.cancelled")
        return snapshot(run)


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
