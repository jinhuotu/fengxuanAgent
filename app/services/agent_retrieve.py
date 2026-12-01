"""对每个子问题独立查库，保留调用摘要并汇总证据。"""
import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from time import monotonic
from typing import TypedDict

from app.core.agent import DOCUMENT_SEARCH_TOOL, MILLISECONDS_PER_SECOND, TOOL_QUERY_SUMMARY_LENGTH, AgentStepStatus
from app.core.knowledge import RAG_TOP_K
from app.core.logging import get_logger
from app.rag import retrieval
from app.services.chat_history import SessionFactory

logger = get_logger(__name__)
DOCUMENT_EVIDENCE_FIELDS = ("chunk_id", "document_id", "heading_path", "content", "char_start", "char_end", "score")


class ToolCall(TypedDict):
    name: str
    params: str
    result_count: int
    elapsed_ms: int
    status: AgentStepStatus


# 做什么：在专属短会话里检索一次，并整理成现有引用代码需要的字段
# 入参：会话工厂、归属用户、生效库和检索词
# 返回：证据列表；检索异常交给调用处处理
def _search_documents(sessions: SessionFactory, owner_id: int, base_ids: Sequence[int], query: str) -> list[dict]:
    with sessions() as db_session:
        result = retrieval.search_relevant_chunks(db_session, owner_id, base_ids, query, RAG_TOP_K)
        if result.vector_unavailable and not result.hits:
            raise RuntimeError("向量检索不可用且关键词检索未命中")
        hits = []
        for hit in result.hits:
            hits.append({field: hit[field] for field in DOCUMENT_EVIDENCE_FIELDS})
        return hits


# 做什么：执行单次检索，失败时保留调用记录以便继续处理其他子问题
# 入参：会话工厂、归属用户、生效库和检索词
# 返回：此次证据和工具摘要；取消信号继续向外传递
async def _query(
    sessions: SessionFactory, owner_id: int, base_ids: Sequence[int], query: str,
) -> tuple[list[dict], ToolCall]:
    started_at = monotonic()
    status = AgentStepStatus.SUCCEEDED
    try:
        hits = await asyncio.to_thread(_search_documents, sessions, owner_id, base_ids, query)
    except Exception as error:
        hits, status = [], AgentStepStatus.FAILED
        logger.warning("编排子问题检索失败 | owner_id=%s | error_type=%s", owner_id, type(error).__name__)
    scope = json.dumps(list(base_ids), separators=(",", ":"))
    summary_query = " ".join(query.split())[:TOOL_QUERY_SUMMARY_LENGTH]
    return hits, ToolCall(
        name=DOCUMENT_SEARCH_TOOL, params=f"库{scope} · 检索词 {summary_query}", result_count=len(hits),
        elapsed_ms=int((monotonic() - started_at) * MILLISECONDS_PER_SECOND), status=status,
    )


# 做什么：跨子问题合并证据，同一切片只保留得分最高的一次
# 入参：所有候选证据、全局条数上限
# 返回：按分数降序排列的唯一切片
def _merge_evidence(hits: list[dict], limit: int) -> list[dict]:
    unique_hits = {}
    for hit in sorted(hits, key=lambda candidate: candidate["score"], reverse=True):
        unique_hits.setdefault(hit["chunk_id"], hit)
    return list(unique_hits.values())[:limit]


# 做什么：逐个执行查询，每次完成后先通知调用方落库，再开始下一次
# 入参：会话工厂、归属用户、库范围、已校验子问题、证据上限和可选通知
# 返回：去重后的证据与有序工具调用摘要；持久化异常交给编排层降级
async def collect_evidence(
    sessions: SessionFactory, owner_id: int, base_ids: Sequence[int], questions: list[dict[str, str]], limit: int, *,
    on_call: Callable[[ToolCall], Awaitable[None]] | None = None,
) -> tuple[list[dict], list[ToolCall]]:
    all_hits = []
    calls = []
    for question in questions:
        hits, call = await _query(sessions, owner_id, base_ids, question["query"])
        all_hits.extend(hits)
        calls.append(call)
        if on_call is not None:
            await on_call(call)
    return _merge_evidence(all_hits, limit), calls
