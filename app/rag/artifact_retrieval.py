"""按关键词或向量召回所选计划中本人可见的成果切片。"""
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from sqlalchemy import Float, Integer, Select, String, bindparam, literal_column, select, text, type_coerce
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

from app.core.chat import ReferenceSource
from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.core.plan import ARTIFACT_HEADING_SEPARATOR, ARTIFACT_REFERENCE_LIMIT
from app.models.plan import IS_NOT_DELETED, PlanArtifact, PlanArtifactChunk, PlanProject
from app.rag import artifact_index, retrieval, vector_index
from app.rag.vector_index import VectorHit

logger = get_logger(__name__)
NATURAL_LANGUAGE_MATCH = (
    "MATCH (plan_artifact_chunks.heading_path, plan_artifact_chunks.content) AGAINST (:term IN NATURAL LANGUAGE MODE)"
)


# 做什么：构造两路共用的成果计划、归属和删除过滤
# 入参：当前用户编号和计划编号
# 返回：仅选本人所选计划下未删除成果及切片的查询
def _artifact_rows(owner_id: int, plan_project_id: int) -> Select:
    return select(
        PlanArtifactChunk.id.label("chunk_id"), PlanArtifactChunk.artifact_id,
        PlanArtifactChunk.heading_path, PlanArtifactChunk.content, PlanArtifactChunk.char_start,
        PlanArtifactChunk.char_end, PlanArtifact.title,
    ).join(PlanArtifact, PlanArtifact.id == PlanArtifactChunk.artifact_id).where(
        PlanArtifactChunk.owner_id == owner_id, PlanArtifact.owner_id == owner_id,
        PlanArtifactChunk.is_deleted == IS_NOT_DELETED, PlanArtifact.is_deleted == IS_NOT_DELETED,
        PlanArtifact.project_id == plan_project_id,
    )


# 做什么：统一两路候选字段，并以成果当前标题为准
# 入参：查询结果行和通道的原始分数
# 返回：用于对话引用的成果候选映射
def _artifact_candidate(row: RowMapping, score: float) -> dict:
    candidate = dict(row)
    title = candidate.pop("title")
    indexed_title, _, paragraph = row["heading_path"].rpartition(ARTIFACT_HEADING_SEPARATOR)
    if indexed_title != title:
        candidate["heading_path"] = f"{title}{ARTIFACT_HEADING_SEPARATOR}{paragraph}"
    return {**candidate, "source_kind": ReferenceSource.ARTIFACT.value, "score": score}


# 做什么：按命中编号一次性校验切片与所属成果并组装候选
# 入参：短会话、归属用户、计划编号和按分数排序的向量命中
# 返回：保持向量排序的命中；跨计划、跨用户、已删除及陈旧编号被丢弃
def _load_artifact_hits(db_session: Session, owner_id: int, plan_project_id: int, hits: list[VectorHit]) -> list[dict]:
    chunk_ids = [hit.chunk_id for hit in hits]
    statement = _artifact_rows(owner_id, plan_project_id).where(PlanArtifactChunk.id.in_(chunk_ids))
    rows = {row["chunk_id"]: row for row in db_session.execute(statement).mappings()}
    candidates = []
    for hit in hits:
        row = rows.get(hit.chunk_id)
        if row is not None:
            candidates.append(_artifact_candidate(row, hit.score))
    return candidates


# 做什么：按标题和正文的 MySQL 全文分数召回成果切片
# 入参：数据库会话、用户编号、计划编号、原问题和候选上限
# 返回：按原始分数降序的候选；非 MySQL 返回空列表
def _keyword_candidates(db_session: Session, owner_id: int, plan_project_id: int, query: str, limit: int) -> list[dict]:
    if db_session.get_bind().dialect.name != "mysql":
        return []
    # 新手注意：全文索引像给标题和正文一起编目录；查询词通过绑定参数填入。
    term = bindparam("term", value=query, type_=String())
    match_expression = type_coerce(text(NATURAL_LANGUAGE_MATCH).bindparams(term), Float())
    statement = (
        _artifact_rows(owner_id, plan_project_id).add_columns(match_expression.label("score")).where(match_expression)
        .order_by(literal_column("score").desc(), PlanArtifactChunk.id.asc())
        .limit(bindparam("candidate_limit", value=limit, type_=Integer()))
    )
    return [_artifact_candidate(row, row["score"]) for row in db_session.execute(statement).mappings()]


# 做什么：取出本计划下未删除成果的编号，供向量检索按成果过滤
# 入参：数据库会话、归属用户和计划编号
# 返回：按编号升序的成果编号列表；计划下没有成果时为空列表
def _project_artifact_ids(db_session: Session, owner_id: int, plan_project_id: int) -> list[int]:
    statement = select(PlanArtifact.id).where(
        PlanArtifact.owner_id == owner_id, PlanArtifact.project_id == plan_project_id,
        PlanArtifact.is_deleted == IS_NOT_DELETED,
    ).order_by(PlanArtifact.id.asc())
    return list(db_session.scalars(statement))


# 做什么：按计划收窄向量召回，再回库校验成果和切片
# 入参：数据库会话、用户编号、计划编号、原问题和候选上限
# 返回：按原始余弦分数降序的候选；计划无成果时为空，查询异常交给调用者
def _vector_candidates(db_session: Session, owner_id: int, plan_project_id: int, query: str, limit: int) -> list[dict]:
    artifact_ids = _project_artifact_ids(db_session, owner_id, plan_project_id)
    if not artifact_ids:
        return []
    query_vector = vector_index.embed_query(query)
    hits = artifact_index.search_artifact_vectors(owner_id, query_vector, limit, artifact_ids=artifact_ids)
    if not hits:
        return []
    ordered_hits = sorted(hits, key=lambda hit: hit.score, reverse=True)
    return _load_artifact_hits(db_session, owner_id, plan_project_id, ordered_hits)


# 做什么：使用文档的探针优先级和关键词门槛过滤成果
# 入参：关键词候选、原问题、结果上限和共享配置
# 返回：通过绝对和相对门槛、按探针优先的候选
def _filter_keywords(candidates: list[dict], query: str, top_k: int, settings: Settings) -> list[dict]:
    probe = retrieval.choose_probe(query, [candidate["content"] for candidate in candidates])
    return retrieval.select_relevant_hits(
        candidates, top_k, settings.search_min_score_ratio, settings.search_min_score_absolute, probe=probe,
    )


# 做什么：按配置选择成果检索模式，并对向量服务故障降级
# 入参：数据库会话、用户编号、计划编号、原问题、请求条数和共享配置
# 返回：有界成果候选；非服务故障交给外层记录
def _search_by_mode(
    db_session: Session, owner_id: int, plan_project_id: int, question: str, top_k: int, settings: Settings,
) -> list[dict]:
    mode = settings.vector_retrieval_mode if settings.vector_enabled else "keyword"
    limit = retrieval._candidate_limit(top_k)
    result_limit = min(top_k, ARTIFACT_REFERENCE_LIMIT)
    if mode == "keyword":
        keyword_rows = _keyword_candidates(db_session, owner_id, plan_project_id, question, limit)
        return _filter_keywords(keyword_rows, question, result_limit, settings)
    try:
        vector_rows = _vector_candidates(db_session, owner_id, plan_project_id, question, limit)
    except (ResponseHandlingException, UnexpectedResponse) as error:
        if not retrieval._vector_service_unavailable(error):
            raise
        logger.warning("成果向量降级 | owner_id=%s | error_type=%s", owner_id, type(error).__name__)
        keyword_rows = _keyword_candidates(db_session, owner_id, plan_project_id, question, limit)
        return _filter_keywords(keyword_rows, question, result_limit, settings)
    if mode == "vector":
        if not vector_rows or vector_rows[0]["score"] < settings.vector_answer_floor:
            return []
        return retrieval._filter_vector(vector_rows, result_limit, settings.vector_min_score_ratio)
    keyword_rows = _keyword_candidates(db_session, owner_id, plan_project_id, question, limit)
    return retrieval._fuse_candidates(keyword_rows, vector_rows, result_limit, settings.search_min_score_ratio)


# 做什么：召回当前用户所选计划下可引用的成果
# 入参：数据库会话、用户编号、可选的计划编号、当前问题和候选条数
# 返回：所属计划的至多两条有效切片；未选计划或无命中时为空
def search_artifacts(
    db_session: Session, owner_id: int, plan_project_id: int | None, question: str, top_k: int,
) -> list[dict]:
    if top_k <= 0 or plan_project_id is None:
        return []
    try:
        # 会话可能还保留已删除的计划编号，即使残留成果存在也不能召回。
        project_query = select(PlanProject.id).where(
            PlanProject.id == plan_project_id, PlanProject.owner_id == owner_id,
            PlanProject.is_deleted == IS_NOT_DELETED,
        ).limit(1)
        if db_session.scalar(project_query) is None:
            return []
        return _search_by_mode(db_session, owner_id, plan_project_id, question, top_k, get_settings())
    except Exception as error:
        logger.warning("成果检索失败 | owner_id=%s | error_type=%s", owner_id, type(error).__name__)
        return []
