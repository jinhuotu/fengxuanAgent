"""查询成果向量，再从数据库校验归属、删除标记及原文位置。"""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.chat import ReferenceSource
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.plan import ARTIFACT_HEADING_SEPARATOR, ARTIFACT_REFERENCE_LIMIT, ARTIFACT_VECTOR_CANDIDATE_MULTIPLIER
from app.models.plan import IS_NOT_DELETED, PlanArtifact, PlanArtifactChunk
from app.rag import artifact_index, retrieval, vector_index
from app.rag.vector_index import VectorHit

logger = get_logger(__name__)


# 做什么：按命中编号一次性校验切片与所属成果并组装候选
# 入参：短会话、归属用户和按分数排序的向量命中
# 返回：保持向量排序的命中；跨用户、已删除及陈旧编号被丢弃
def _load_artifact_hits(db_session: Session, owner_id: int, hits: list[VectorHit]) -> list[dict]:
    chunk_ids = [hit.chunk_id for hit in hits]
    statement = select(
        PlanArtifactChunk.id.label("chunk_id"), PlanArtifactChunk.artifact_id,
        PlanArtifactChunk.heading_path, PlanArtifactChunk.content, PlanArtifactChunk.char_start,
        PlanArtifactChunk.char_end, PlanArtifact.title,
    ).join(PlanArtifact, PlanArtifact.id == PlanArtifactChunk.artifact_id).where(
        PlanArtifactChunk.id.in_(chunk_ids),
        PlanArtifactChunk.owner_id == owner_id, PlanArtifact.owner_id == owner_id,
        PlanArtifactChunk.is_deleted == IS_NOT_DELETED, PlanArtifact.is_deleted == IS_NOT_DELETED,
    )
    rows = {row["chunk_id"]: row for row in db_session.execute(statement).mappings()}
    candidates = []
    for hit in hits:
        row = rows.get(hit.chunk_id)
        if row is None:
            continue
        candidate = dict(row)
        title = candidate.pop("title")
        indexed_title, _, paragraph = row["heading_path"].rpartition(ARTIFACT_HEADING_SEPARATOR)
        if indexed_title != title:
            candidate["heading_path"] = f"{title}{ARTIFACT_HEADING_SEPARATOR}{paragraph}"
        candidates.append({**candidate, "source_kind": ReferenceSource.ARTIFACT.value, "score": hit.score})
    return candidates


# 做什么：按与文档一致的向量分数门槛查找本人相关成果
# 入参：数据库会话、用户编号、当前问题和请求的候选条数
# 返回：至多两条有效切片；关闭向量、无命中或异常时为空
def search_artifacts(db_session: Session, owner_id: int, question: str, top_k: int) -> list[dict]:
    settings = get_settings()
    if not settings.vector_enabled:
        return []
    try:
        query_vector = vector_index.embed_query(question)
        hits = artifact_index.search_artifact_vectors(owner_id, query_vector, top_k * ARTIFACT_VECTOR_CANDIDATE_MULTIPLIER)
        if not hits:
            return []
        ordered_hits = sorted(hits, key=lambda hit: hit.score, reverse=True)
        candidates = _load_artifact_hits(db_session, owner_id, ordered_hits)
        if not candidates or candidates[0]["score"] < settings.vector_answer_floor:
            return []
        return retrieval._filter_vector(candidates, min(top_k, ARTIFACT_REFERENCE_LIMIT), settings.vector_min_score_ratio)
    except Exception as error:
        logger.warning("成果检索降级 | owner_id=%s | error_type=%s", owner_id, type(error).__name__)
        return []
