"""在成果提交后重建切片和向量，删除时退役两处索引。"""
from qdrant_client import QdrantClient
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.core.knowledge import CHUNK_HEADING_SEPARATOR
from app.core.plan import ARTIFACT_HEADING_SEPARATOR
from app.models.plan import IS_DELETED, IS_NOT_DELETED, PlanArtifact, PlanArtifactChunk
from app.rag import artifact_index, vector_index
from app.rag.chunking import split_document
from app.schemas.plan import ArtifactItem


# 做什么：锁住成果当前版本并在一个事务里替换全部切片
# 入参：独立索引事务、有效成果行
# 返回：旧切片编号及已写入的新切片；写入失败时由事务回滚
def _replace_chunks(db_session: Session, artifact: PlanArtifact) -> tuple[list[int], list[PlanArtifactChunk]]:
    artifact_id = artifact.id
    old_ids = list(db_session.scalars(select(PlanArtifactChunk.id).where(
        PlanArtifactChunk.artifact_id == artifact_id,
    )))
    db_session.execute(delete(PlanArtifactChunk).where(PlanArtifactChunk.artifact_id == artifact_id))
    chunks = []
    for draft in split_document(artifact.title, artifact.content):
        paragraph = draft.heading_path.rpartition(CHUNK_HEADING_SEPARATOR)[2]
        chunks.append(PlanArtifactChunk(
            artifact_id=artifact_id, owner_id=artifact.owner_id, chunk_index=draft.chunk_index,
            heading_path=f"{artifact.title}{ARTIFACT_HEADING_SEPARATOR}{paragraph}",
            content=draft.content, char_start=draft.char_start, char_end=draft.char_end,
        ))
    db_session.add_all(chunks)
    db_session.flush()
    # 新手注意：脱离会话像复印本，事务结束后读取切片不会重新连库。
    for chunk in chunks:
        db_session.expunge(chunk)
    return old_ids, chunks


# 做什么：移除重建期间被更新或删除的切片所留下的向量
# 入参：会话、这次写入的切片和可选向量客户端
# 返回：无；存储故障交给调用方记录
def _remove_superseded_vectors(
    db_session: Session, chunks: list[PlanArtifactChunk], client: QdrantClient | None,
) -> None:
    if not chunks:
        return
    chunk_ids = [chunk.id for chunk in chunks]
    with db_session.begin():
        live_ids = set(db_session.scalars(select(PlanArtifactChunk.id).where(
            PlanArtifactChunk.id.in_(chunk_ids), PlanArtifactChunk.is_deleted == IS_NOT_DELETED,
        )))
    stale_ids = [chunk_id for chunk_id in chunk_ids if chunk_id not in live_ids]
    artifact_index.delete_artifact_chunk_vectors(stale_ids, client)


# 做什么：用成果最新的正文重建切片，提交后同步向量
# 入参：独立读写会话、已保存成果及可选向量客户端
# 返回：写入的切片数；成果已删除返回 0，索引失败交给调用方记录
def index_artifact(
    db_session: Session, artifact: PlanArtifact | ArtifactItem, client: QdrantClient | None = None,
) -> int:
    with db_session.begin():
        artifact_id = artifact.id
        # 重新读取锁内版本，较早请求迟到时也只能为最新正文建索引。
        current = db_session.scalar(select(PlanArtifact).where(
            PlanArtifact.id == artifact_id, PlanArtifact.is_deleted == IS_NOT_DELETED,
        ).with_for_update().execution_options(populate_existing=True))
        if current is None:
            return 0
        owner_id = current.owner_id
        old_ids, chunks = _replace_chunks(db_session, current)
    if vector_index.is_enabled():
        artifact_index.delete_artifact_chunk_vectors(old_ids, client)
        try:
            artifact_index.upsert_artifact_chunks(owner_id, artifact_id, chunks, client)
        finally:
            _remove_superseded_vectors(db_session, chunks, client)
    return len(chunks)


# 做什么：随成果删除软删切片，提交后按成果编号清理向量
# 入参：独立读写会话、已删除成果编号和可选向量客户端
# 返回：无；索引失败交给调用方记录
def drop_artifact_index(db_session: Session, artifact_id: int, client: QdrantClient | None = None) -> None:
    with db_session.begin():
        db_session.execute(update(PlanArtifactChunk).where(
            PlanArtifactChunk.artifact_id == artifact_id, PlanArtifactChunk.is_deleted == IS_NOT_DELETED,
        ).values(is_deleted=IS_DELETED))
    if vector_index.is_enabled():
        artifact_index.delete_artifact_vectors(artifact_id, client)
