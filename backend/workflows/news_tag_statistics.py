"""Keyword news search, tagging, and tag statistics workflow.

The default implementation uses Google News RSS for search and a deterministic
tagger so the workflow does not require an LLM provider.  Both components are
injectable when a production search API or model-backed tagger is available.
"""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from datetime import timezone
from email.utils import parsedate_to_datetime
from functools import partial
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import quote_plus, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

from agno.db.sqlite import AsyncSqliteDb, SqliteDb
from agno.workflow.step import Step
from agno.workflow.types import StepInput, StepOutput
from agno.workflow.workflow import Workflow

WORKFLOW_ID = "news-tag-statistics"
WORKFLOW_NAME = "新闻搜索与标签统计"
DEFAULT_DB_FILE = Path(__file__).resolve().parents[1] / "data" / "workbench.db"

WORKFLOW_NODES = [
    ("input", "输入新闻关键词", "human"),
    ("search", "搜索新闻", "agent"),
    ("tag", "生成新闻标签", "agent"),
    ("statistics", "统计标签信息", "agent"),
]

NewsItem = dict[str, Any]
SearchProvider = Callable[[str, int, float], list[NewsItem]]
Tagger = Callable[[Mapping[str, Any], str], Sequence[str]]

_SPACE_RE = re.compile(r"\s+")
_ENGLISH_ENTITY_RE = re.compile(r"\b[A-Z][A-Za-z0-9.+-]{1,24}\b")
_TAG_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("人工智能", ("人工智能", "大模型", "生成式", "chatgpt", "openai", "agent", "ai ", "ai模型")),
    ("芯片与算力", ("芯片", "半导体", "gpu", "英伟达", "nvidia", "算力", "数据中心")),
    ("产品发布", ("发布", "推出", "上线", "新品", "新版本", "更新", "功能")),
    ("商业动态", ("公司", "企业", "市场", "营收", "利润", "融资", "投资", "收购", "合作")),
    ("政策监管", ("政策", "监管", "法规", "法案", "合规", "政府", "禁令", "审查")),
    ("研究进展", ("研究", "论文", "实验", "科学家", "大学", "发现", "技术突破")),
    ("安全风险", ("安全", "风险", "攻击", "漏洞", "隐私", "诈骗", "版权", "失业")),
    ("国际动态", ("美国", "中国", "欧洲", "欧盟", "日本", "韩国", "英国", "全球")),
    ("机器人", ("机器人", "人形", "自动驾驶", "无人机", "具身智能")),
    ("医疗健康", ("医疗", "健康", "医院", "药物", "疾病", "患者", "诊断")),
    ("教育", ("教育", "学校", "教师", "学生", "课程", "学习")),
    ("能源环境", ("能源", "气候", "环境", "碳排放", "电力", "电池", "新能源")),
)
_ENTITY_STOPWORDS = {
    "The", "And", "For", "With", "From", "News", "Google", "China", "Daily",
}


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        value = data.strip()
        if value:
            self.parts.append(value)


def _clean_text(value: Any) -> str:
    return _SPACE_RE.sub(" ", unescape(str(value or ""))).strip()


def _html_to_text(value: Any) -> str:
    parser = _HTMLTextExtractor()
    parser.feed(str(value or ""))
    parser.close()
    return _clean_text(" ".join(parser.parts))


def _normalize_url(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    parts = urlsplit(value)
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, parts.query, ""))


def _input_config(step_input: StepInput) -> tuple[str, int, float]:
    raw: Any = step_input.input
    if isinstance(raw, Mapping):
        keyword = _clean_text(raw.get("keyword") or raw.get("topic") or raw.get("input"))
        max_results = raw.get("max_results", 10)
        timeout = raw.get("timeout_seconds", 12)
    else:
        keyword = _clean_text(raw)
        max_results = 10
        timeout = 12

    if not keyword:
        raise ValueError("keyword 不能为空")
    try:
        max_results = min(max(int(max_results), 1), 30)
        timeout = min(max(float(timeout), 1.0), 30.0)
    except (TypeError, ValueError) as error:
        raise ValueError("max_results 和 timeout_seconds 必须是有效数字") from error
    return keyword, max_results, timeout


def google_news_rss_search(keyword: str, limit: int, timeout: float) -> list[NewsItem]:
    """Search Google News RSS and return traceable news summaries."""

    url = (
        "https://news.google.com/rss/search?q="
        f"{quote_plus(keyword)}&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    )
    request = Request(
        url,
        headers={
            "Accept": "application/rss+xml, application/xml;q=0.9, text/xml;q=0.8",
            "User-Agent": "AI-Workbench-News-Workflow/1.0",
        },
    )
    with urlopen(request, timeout=timeout) as response:
        payload = response.read()

    root = ElementTree.fromstring(payload)
    items: list[NewsItem] = []
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    for element in root.findall("./channel/item"):
        title = _clean_text(element.findtext("title"))
        link = _clean_text(element.findtext("link"))
        content = _html_to_text(element.findtext("description"))
        source = _clean_text(element.findtext("source"))
        published_raw = _clean_text(element.findtext("pubDate"))
        if not title or not link:
            continue

        normalized_url = _normalize_url(link)
        normalized_title = title.casefold()
        if normalized_url in seen_urls or normalized_title in seen_titles:
            continue
        seen_urls.add(normalized_url)
        seen_titles.add(normalized_title)

        published_at = published_raw
        if published_raw:
            try:
                published_at = parsedate_to_datetime(published_raw).astimezone(timezone.utc).isoformat()
            except (TypeError, ValueError, OverflowError):
                pass
        items.append(
            {
                "title": title,
                "content": content or title,
                "source": source,
                "url": link,
                "published_at": published_at,
            }
        )
        if len(items) >= limit:
            break

    if not items:
        raise RuntimeError(f"未找到与“{keyword}”相关的新闻")
    return items


def _keyword_tag(keyword: str) -> str:
    tag = _clean_text(keyword).strip("#，,。.!！？?；;：:")
    return tag[:20] if tag else ""


def _dedupe_tags(tags: Iterable[Any], maximum: int = 5) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw_tag in tags:
        tag = _clean_text(raw_tag).strip("#，,。.!！？?；;：:")[:20]
        key = tag.casefold()
        if not tag or key in seen:
            continue
        seen.add(key)
        result.append(tag)
        if len(result) >= maximum:
            break
    return result


def rule_based_tagger(item: Mapping[str, Any], keyword: str) -> list[str]:
    """Return three to five stable tags without requiring an LLM."""

    text = f"{item.get('title', '')} {item.get('content', '')}".casefold()
    tags: list[str] = []
    keyword_tag = _keyword_tag(keyword)
    if keyword_tag:
        tags.append(keyword_tag)
    for label, phrases in _TAG_RULES:
        if any(phrase.casefold() in text for phrase in phrases):
            tags.append(label)

    original_text = f"{item.get('title', '')} {item.get('content', '')}"
    for entity in _ENGLISH_ENTITY_RE.findall(original_text):
        if entity not in _ENTITY_STOPWORDS and len(entity) > 2:
            tags.append(entity)

    tags.extend(("行业动态", "新闻资讯", "热点追踪"))
    return _dedupe_tags(tags)[:5]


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


def _previous_payload(step_input: StepInput, expected_node: str) -> dict[str, Any]:
    candidates: list[Any] = [step_input.previous_step_content]
    if step_input.previous_step_outputs:
        candidates.extend(output.content for output in step_input.previous_step_outputs.values())
    for candidate in reversed(candidates):
        if isinstance(candidate, dict) and candidate.get("node_id") == expected_node:
            data = candidate.get("data")
            if isinstance(data, dict):
                return data
    raise RuntimeError(f"缺少上游节点 {expected_node} 的结构化输出")


def _news_markdown(keyword: str, items: Sequence[Mapping[str, Any]]) -> str:
    sections = [f"# {keyword} 新闻搜索结果"]
    for index, item in enumerate(items, start=1):
        title = _clean_text(item.get("title"))
        content = _clean_text(item.get("content"))
        source = _clean_text(item.get("source")) or "未知来源"
        url = _clean_text(item.get("url"))
        sections.append(f"## {index} {title}\n\n{content}\n\n来源：{source}\n\n链接：{url}")
    return "\n\n".join(sections)


def search_news(
    step_input: StepInput,
    provider: SearchProvider = google_news_rss_search,
) -> StepOutput:
    keyword, max_results, timeout = _input_config(step_input)
    items = provider(keyword, max_results, timeout)
    data = {"keyword": keyword, "items": items, "count": len(items)}
    return StepOutput(
        content={
            "node_id": "search",
            "message": f"已搜索“{keyword}”，获得 {len(items)} 条新闻。",
            "data": data,
            "artifacts": [
                _artifact("news-search-json", "json", "新闻搜索结果", "news-search.json", data),
                _artifact(
                    "news-search-text",
                    "text",
                    "新闻标题与内容",
                    "news-search.md",
                    _news_markdown(keyword, items),
                ),
            ],
        }
    )


def tag_news(
    step_input: StepInput,
    tagger: Tagger = rule_based_tagger,
) -> StepOutput:
    upstream = _previous_payload(step_input, "search")
    keyword = _clean_text(upstream.get("keyword"))
    tagged_items: list[NewsItem] = []
    for raw_item in upstream.get("items", []):
        if not isinstance(raw_item, Mapping):
            continue
        item = dict(raw_item)
        suggested = list(tagger(item, keyword))
        fallback = rule_based_tagger(item, keyword)
        tags = _dedupe_tags([*suggested, *fallback])
        if len(tags) < 3:
            raise RuntimeError("标签器未能为新闻生成至少 3 个标签")
        item["tags"] = tags[:5]
        tagged_items.append(item)

    if not tagged_items:
        raise RuntimeError("搜索结果为空，无法生成标签")
    data = {"keyword": keyword, "items": tagged_items, "count": len(tagged_items)}
    rows = [
        {
            "序号": index,
            "标题": item.get("title", ""),
            "内容": item.get("content", ""),
            "来源": item.get("source", ""),
            "发布时间": item.get("published_at", ""),
            "链接": item.get("url", ""),
            "标签": "、".join(item["tags"]),
        }
        for index, item in enumerate(tagged_items, start=1)
    ]
    return StepOutput(
        content={
            "node_id": "tag",
            "message": f"已为 {len(tagged_items)} 条新闻分别生成 3–5 个标签。",
            "data": data,
            "artifacts": [
                _artifact("tagged-news-json", "json", "带标签的新闻", "tagged-news.json", data),
                _artifact(
                    "tagged-news-excel",
                    "excel",
                    "新闻标签明细",
                    "tagged-news.xlsx",
                    {
                        "sheets": [
                            {
                                "name": "新闻明细",
                                "columns": ["序号", "标题", "内容", "来源", "发布时间", "链接", "标签"],
                                "rows": rows,
                            }
                        ]
                    },
                ),
            ],
        }
    )


def calculate_tag_statistics(step_input: StepInput) -> StepOutput:
    upstream = _previous_payload(step_input, "tag")
    items = [item for item in upstream.get("items", []) if isinstance(item, Mapping)]
    counts = Counter(
        tag
        for item in items
        for tag in item.get("tags", [])
        if isinstance(tag, str) and tag.strip()
    )
    total_items = len(items)
    statistics = [
        {
            "tag": tag,
            "news_count": count,
            "coverage_rate": round(count / total_items, 4) if total_items else 0,
        }
        for tag, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    ]
    data = {
        "keyword": upstream.get("keyword", ""),
        "total_news": total_items,
        "unique_tags": len(counts),
        "tag_counts": dict(counts.most_common()),
        "statistics": statistics,
    }
    rows = [
        {
            "标签": row["tag"],
            "新闻数": row["news_count"],
            "覆盖率": row["coverage_rate"],
        }
        for row in statistics
    ]
    top_tags = "、".join(f"{tag}（{count}）" for tag, count in counts.most_common(5)) or "无"
    summary = (
        f"关键词：{upstream.get('keyword', '')}\n"
        f"新闻总数：{total_items}\n"
        f"标签总数：{len(counts)}\n"
        f"高频标签：{top_tags}"
    )
    return StepOutput(
        content={
            "node_id": "statistics",
            "message": f"标签统计完成，共 {total_items} 条新闻、{len(counts)} 个不同标签。",
            "data": data,
            "artifacts": [
                _artifact("tag-statistics-json", "json", "标签统计", "tag-statistics.json", data),
                _artifact("tag-statistics-text", "text", "标签统计摘要", "tag-statistics.txt", summary),
                _artifact(
                    "tag-statistics-excel",
                    "excel",
                    "标签统计表",
                    "tag-statistics.xlsx",
                    {
                        "sheets": [
                            {
                                "name": "标签统计",
                                "columns": ["标签", "新闻数", "覆盖率"],
                                "rows": rows,
                            }
                        ]
                    },
                ),
            ],
        }
    )


async def async_search_news(
    step_input: StepInput,
    provider: SearchProvider = google_news_rss_search,
) -> StepOutput:
    return await asyncio.to_thread(search_news, step_input, provider)


async def async_tag_news(
    step_input: StepInput,
    tagger: Tagger = rule_based_tagger,
) -> StepOutput:
    return await asyncio.to_thread(tag_news, step_input, tagger)


async def async_calculate_tag_statistics(step_input: StepInput) -> StepOutput:
    return calculate_tag_statistics(step_input)


def _workflow_steps(
    search_executor: Any,
    tag_executor: Any,
    statistics_executor: Any,
) -> list[Step]:
    return [
        Step(step_id="search", name="search_news", executor=search_executor),
        Step(step_id="tag", name="tag_news", executor=tag_executor),
        Step(
            step_id="statistics",
            name="calculate_tag_statistics",
            executor=statistics_executor,
        ),
    ]


def create_news_tag_statistics_workflow(
    db_file: str | Path = DEFAULT_DB_FILE,
    search_provider: SearchProvider = google_news_rss_search,
    tagger: Tagger = rule_based_tagger,
) -> Workflow:
    """Build the asynchronous Agno news workflow."""

    return Workflow(
        id=WORKFLOW_ID,
        name=WORKFLOW_NAME,
        db=AsyncSqliteDb(db_file=str(db_file)),
        steps=_workflow_steps(
            partial(async_search_news, provider=search_provider),
            partial(async_tag_news, tagger=tagger),
            async_calculate_tag_statistics,
        ),
    )


def create_sync_news_tag_statistics_workflow(
    db_file: str | Path = DEFAULT_DB_FILE,
    search_provider: SearchProvider = google_news_rss_search,
    tagger: Tagger = rule_based_tagger,
) -> Workflow:
    """Build the synchronous workflow used by the current FastAPI thread bridge."""

    return Workflow(
        id=WORKFLOW_ID,
        name=WORKFLOW_NAME,
        db=SqliteDb(db_file=str(db_file)),
        steps=_workflow_steps(
            partial(search_news, provider=search_provider),
            partial(tag_news, tagger=tagger),
            calculate_tag_statistics,
        ),
    )
