from __future__ import annotations

from typing import Any, Mapping

from workflows.artifact_showcase import (
    WORKFLOW_ID as SHOWCASE_ID,
    WORKFLOW_NAME as SHOWCASE_NAME,
    WORKFLOW_NODES as SHOWCASE_NODES,
    create_sync_artifact_showcase_workflow,
)
from workflows.news_tag_statistics import (
    WORKFLOW_ID as NEWS_ID,
    WORKFLOW_NAME as NEWS_NAME,
    WORKFLOW_NODES as NEWS_NODES,
    create_sync_news_tag_statistics_workflow,
)

from .registry import ExecutionRegistry


def _normalize_keyword_inputs(raw: Mapping[str, Any]) -> dict[str, Any]:
    keyword = str(raw.get("keyword") or raw.get("topic") or "").strip()
    if not keyword:
        raise ValueError("keyword_required")
    return {**dict(raw), "keyword": keyword}


def _showcase_engine_input(inputs: Mapping[str, Any]) -> dict[str, Any]:
    return {"topic": inputs["keyword"]}


def _news_engine_input(inputs: Mapping[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {"keyword": inputs["keyword"]}
    for field in ("max_results", "timeout_seconds"):
        if field in inputs and inputs[field] not in (None, ""):
            result[field] = inputs[field]
    return result


def _input_artifact(inputs: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": "run-input",
        "type": "json",
        "title": "运行输入",
        "name": "run-input.json",
        "content": dict(inputs),
    }


EXECUTION_REGISTRY = ExecutionRegistry()

EXECUTION_REGISTRY.register_workflow(
    target_id=SHOWCASE_ID,
    name=SHOWCASE_NAME,
    version="1",
    runtime="agno",
    engine_kind="agno_workflow",
    nodes=tuple(SHOWCASE_NODES),
    factory=create_sync_artifact_showcase_workflow,
    input_schema={
        "type": "object",
        "required": ["keyword"],
        "properties": {
            "keyword": {"type": "string", "title": "测试主题", "minLength": 1},
        },
    },
    normalize_inputs=_normalize_keyword_inputs,
    build_engine_input=_showcase_engine_input,
    build_input_artifact=_input_artifact,
    review_node_id="review",
    review_source_node_id="organize",
    final_node_id="report",
)

EXECUTION_REGISTRY.register_workflow(
    target_id=NEWS_ID,
    name=NEWS_NAME,
    version="1",
    runtime="agno",
    engine_kind="agno_workflow",
    nodes=tuple(NEWS_NODES),
    factory=create_sync_news_tag_statistics_workflow,
    input_schema={
        "type": "object",
        "required": ["keyword"],
        "properties": {
            "keyword": {"type": "string", "title": "新闻关键词", "minLength": 1},
            "max_results": {
                "type": "integer",
                "title": "最大结果数",
                "minimum": 1,
                "maximum": 30,
                "default": 10,
            },
            "timeout_seconds": {
                "type": "number",
                "title": "搜索超时（秒）",
                "minimum": 1,
                "maximum": 30,
                "default": 12,
            },
        },
    },
    normalize_inputs=_normalize_keyword_inputs,
    build_engine_input=_news_engine_input,
    build_input_artifact=_input_artifact,
    final_node_id="statistics",
)

