"""Agno workflow used to exercise the workbench artifact renderers.

The workflow is deterministic on purpose: it does not require an LLM provider or
an API key.  A function-backed Step can later be replaced by an Agno Agent while
keeping the same StepOutput content contract.
"""

from __future__ import annotations

import asyncio
from html import escape
from pathlib import Path
from typing import Any

from agno.db.sqlite import AsyncSqliteDb, SqliteDb
from agno.workflow import OnReject
from agno.workflow.step import Step
from agno.workflow.types import HumanReview, StepInput, StepOutput
from agno.workflow.workflow import Workflow

WORKFLOW_ID = "artifact-showcase"
WORKFLOW_NAME = "Agno 多类型产物测试"
DEFAULT_DB_FILE = Path(__file__).resolve().parents[1] / "data" / "workbench.db"

WORKFLOW_NODES = [
    ("input", "配置测试主题", "human"),
    ("search", "生成文字与 JSON", "agent"),
    ("organize", "生成 HTML 报告", "agent"),
    ("review", "确认产物预览", "human"),
    ("report", "生成 Excel 与总结", "agent"),
]

DEMO_ROWS = [
    {"关键词": "AI 工作台", "热度": 92, "竞争度": 68, "建议": "优先验证"},
    {"关键词": "Agent 工作流", "热度": 86, "竞争度": 61, "建议": "持续观察"},
    {"关键词": "多模态产物", "热度": 79, "竞争度": 47, "建议": "补充样本"},
]


def _topic(step_input: StepInput) -> str:
    """Read a stable topic from either a form-shaped dict or plain text input."""

    value: Any = step_input.input
    if isinstance(value, dict):
        value = value.get("topic") or value.get("keyword") or value.get("input")
    text = str(value or "AI 工作台").strip()
    return text or "AI 工作台"


def _artifact(
        artifact_id: str,
        artifact_type: str,
        title: str,
        name: str,
        content: Any,
) -> dict[str, Any]:
    return {
        "id": artifact_id,
        "type": artifact_type,
        "title": title,
        "name": name,
        "content": content,
    }


def _generate_text_and_json(step_input: StepInput) -> StepOutput:
    topic = _topic(step_input)
    return StepOutput(
        content={
            "node_id": "search",
            "message": f"已围绕“{topic}”生成文字结论和结构化指标。",
            "artifacts": [
                _artifact(
                    "search-text-summary",
                    "text",
                    "分析摘要",
                    "summary.md",
                    f"# {topic}\n\n这是用于验证工作台文字查看器的模拟分析摘要。",
                ),
                _artifact(
                    "search-text-notes",
                    "text",
                    "执行说明",
                    "notes.txt",
                    "本节点同时返回两份 text 产物，用于验证同类型产物切换。",
                ),
                _artifact(
                    "search-json-metrics",
                    "json",
                    "指标数据",
                    "metrics.json",
                    {"topic": topic, "score": 88, "sample_count": len(DEMO_ROWS)},
                ),
                _artifact(
                    "search-json-sources",
                    "json",
                    "来源清单",
                    "sources.json",
                    {"sources": ["内部样例库", "模拟搜索源"], "is_mock": True},
                ),
            ],
        }
    )


def _generate_html_report(step_input: StepInput) -> StepOutput:
    topic = _topic(step_input)
    safe_topic = escape(topic)
    html = (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        f"<title>{safe_topic} 报告</title></head><body>"
        f"<main><h1>{safe_topic}</h1><p>这是 Agno 工作流生成的模拟 HTML 产物。</p>"
        "<ul><li>文字与 JSON 已生成</li><li>等待人工确认后导出 Excel</li></ul>"
        "</main></body></html>"
    )
    return StepOutput(
        content={
            "node_id": "organize",
            "message": "HTML 报告已生成，等待进入人工确认。",
            "artifacts": [
                _artifact(
                    "report-html-main",
                    "html",
                    "完整报告",
                    "report.html",
                    html,
                ),
                _artifact(
                    "report-html-card",
                    "html",
                    "摘要卡片",
                    "summary-card.html",
                    f"<article><h2>{safe_topic}</h2><strong>综合评分：88</strong></article>",
                ),
            ],
        }
    )


def _record_human_review(step_input: StepInput) -> StepOutput:
    return StepOutput(
        content={
            "node_id": "review",
            "message": "用户已确认报告内容，可以继续生成最终产物。",
            "artifacts": [
                _artifact(
                    "review-text-decision",
                    "text",
                    "审批记录",
                    "approval.txt",
                    "审批结果：通过",
                )
            ],
        }
    )


def _generate_excel_and_summary(step_input: StepInput) -> StepOutput:
    topic = _topic(step_input)
    return StepOutput(
        content={
            "node_id": "report",
            "message": "已生成两份 Excel 产物和最终运行摘要。",
            "artifacts": [
                _artifact(
                    "export-excel-detail",
                    "excel",
                    "关键词明细",
                    "keyword-detail.xlsx",
                    {
                        "sheets": [
                            {"name": "关键词明细", "columns": list(DEMO_ROWS[0]), "rows": DEMO_ROWS}
                        ]
                    },
                ),
                _artifact(
                    "export-excel-summary",
                    "excel",
                    "汇总工作簿",
                    "keyword-summary.xlsx",
                    {
                        "sheets": [
                            {
                                "name": "汇总",
                                "columns": ["主题", "样本数", "平均热度"],
                                "rows": [
                                    {
                                        "主题": topic,
                                        "样本数": len(DEMO_ROWS),
                                        "平均热度": round(
                                            sum(row["热度"] for row in DEMO_ROWS) / len(DEMO_ROWS),
                                            1,
                                        ),
                                    }
                                ],
                            }
                        ]
                    },
                ),
                _artifact(
                    "export-json-run-summary",
                    "json",
                    "运行摘要",
                    "run-summary.json",
                    {
                        "workflow_id": WORKFLOW_ID,
                        "topic": topic,
                        "status": "completed",
                        "artifact_types": ["text", "json", "html", "excel"],
                    },
                ),
            ],
        }
    )


async def generate_text_and_json(step_input: StepInput) -> StepOutput:
    await asyncio.sleep(1)
    return _generate_text_and_json(step_input)


async def generate_html_report(step_input: StepInput) -> StepOutput:
    await asyncio.sleep(1)
    return _generate_html_report(step_input)


async def record_human_review(step_input: StepInput) -> StepOutput:
    await asyncio.sleep(1)
    return _record_human_review(step_input)


async def generate_excel_and_summary(step_input: StepInput) -> StepOutput:
    await asyncio.sleep(1)
    return _generate_excel_and_summary(step_input)


def _workflow_steps(
        text_executor: Any,
        html_executor: Any,
        review_executor: Any,
        excel_executor: Any,
) -> list[Step]:
    return [
        Step(
            step_id="search",
            name="generate_text_and_json",
            executor=text_executor,
        ),
        Step(
            step_id="organize",
            name="generate_html_report",
            executor=html_executor,
        ),
        Step(
            step_id="review",
            name="review_artifacts",
            executor=review_executor,
            human_review=HumanReview(
                requires_confirmation=True,
                confirmation_message="请确认文字、JSON 和 HTML 产物，确认后生成 Excel。",
                on_reject=OnReject.cancel,
            ),
        ),
        Step(
            step_id="report",
            name="generate_excel_and_summary",
            executor=excel_executor,
        ),
    ]


def create_artifact_showcase_workflow(
        db_file: str | Path = DEFAULT_DB_FILE,
) -> Workflow:
    """Build the async Agno workflow used by the FastAPI runtime."""

    return Workflow(
        id=WORKFLOW_ID,
        name=WORKFLOW_NAME,
        db=AsyncSqliteDb(db_file=str(db_file)),
        steps=_workflow_steps(
            generate_text_and_json,
            generate_html_report,
            record_human_review,
            generate_excel_and_summary,
        ),
    )


def create_sync_artifact_showcase_workflow(
        db_file: str | Path = DEFAULT_DB_FILE,
) -> Workflow:
    """Temporary compatibility factory until the runtime switches to arun()."""

    return Workflow(
        id=WORKFLOW_ID,
        name=WORKFLOW_NAME,
        db=SqliteDb(db_file=str(db_file)),
        steps=_workflow_steps(
            _generate_text_and_json,
            _generate_html_report,
            _record_human_review,
            _generate_excel_and_summary,
        ),
    )
