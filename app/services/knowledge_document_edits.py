"""保持文档身份的标题编辑，并在需要时使用现有重切任务。"""
from sqlalchemy import select, update
from sqlalchemy.orm import Session, load_only

from app.core.errors import KnowledgeDocumentBusyError, KnowledgeDocumentNotFoundError
from app.core.knowledge import CHUNK_HEADING_PATH_LENGTH, CHUNK_HEADING_SEPARATOR, DocumentStatus, DocumentTaskKind
from app.core.logging import get_logger
from app.models.knowledge import IS_NOT_DELETED, KnowledgeChunk, KnowledgeDocument
from app.schemas.knowledge import KnowledgeDocumentItem
from app.services.document_task_store import queue_document, snapshot_filter, task_time
from app.services.knowledge_document_store import require_owned_base

logger = get_logger(__name__)
DOCUMENT_EDIT_BUSY_MESSAGE = "文档正在处理中，请稍后再改"
EDITABLE_STATUSES = (DocumentStatus.READY, DocumentStatus.FAILED)


# 做什么：锁定本人知识库下尚未删除且允许修改标题的文档
# 入参：短事务、用户编号、知识库和文档编号
# 返回：文档行；归属、存在性或状态不符时抛业务错误
def lock_editable_document(db_session: Session, owner_id: int, base_id: int, document_id: int) -> KnowledgeDocument:
    require_owned_base(db_session, owner_id, base_id, lock=True)
    statement = select(KnowledgeDocument).where(
        KnowledgeDocument.id == document_id, KnowledgeDocument.owner_id == owner_id,
        KnowledgeDocument.knowledge_base_id == base_id, KnowledgeDocument.is_deleted == IS_NOT_DELETED,
    ).with_for_update()
    document = db_session.scalar(statement)
    if document is None:
        raise KnowledgeDocumentNotFoundError()
    if document.status not in EDITABLE_STATUSES:
        raise KnowledgeDocumentBusyError(DOCUMENT_EDIT_BUSY_MESSAGE)
    return document


# 做什么：替换完全匹配的旧标题段，保留后续章节路径
# 入参：已有路径、旧文档标题和新标题
# 返回：合法的新路径；前缀不符或超列长时返回 None
def replace_heading_title(heading: str, old_title: str, new_title: str) -> str | None:
    # 新手注意：先确认书签的书名完全相同，再换书名，避免改到相似名称的章节。
    if heading != old_title and not heading.startswith(old_title + CHUNK_HEADING_SEPARATOR):
        return None
    renamed = new_title + heading[len(old_title):]
    return renamed if len(renamed) <= CHUNK_HEADING_PATH_LENGTH else None


# 做什么：全部路径都可替换时才更新切片，保留编号、正文与偏移
# 入参：短事务、文档和已经确定的新旧标题
# 返回：完成替换为 True，没有切片或有任一路径不安全时为 False
def rewrite_chunk_headings(db_session: Session, document: KnowledgeDocument, old_title: str, new_title: str) -> bool:
    statement = select(KnowledgeChunk).options(load_only(KnowledgeChunk.id, KnowledgeChunk.heading_path)).where(
        KnowledgeChunk.document_id == document.id, KnowledgeChunk.owner_id == document.owner_id,
        KnowledgeChunk.knowledge_base_id == document.knowledge_base_id, KnowledgeChunk.is_deleted == IS_NOT_DELETED,
    )
    chunks = db_session.scalars(statement).all()
    replacements = [replace_heading_title(chunk.heading_path, old_title, new_title) for chunk in chunks]
    if not replacements or None in replacements:
        return False
    for chunk, replacement in zip(chunks, replacements, strict=True):
        chunk.heading_path = replacement
    return True


# 做什么：原子编辑标题，无法就地更新就复用任务队列整篇重切
# 入参：短事务、持锁文档和通过校验的新标题
# 返回：是否已安排重切；原状态发生变化时抛 409/4013
def change_title(db_session: Session, document: KnowledgeDocument, title: str) -> bool:
    old_title = document.title
    edit = update(KnowledgeDocument).where(snapshot_filter(document), KnowledgeDocument.title == old_title).values(
        title=title, updated_at=task_time(),
    )
    if db_session.execute(edit).rowcount != 1:
        raise KnowledgeDocumentBusyError(DOCUMENT_EDIT_BUSY_MESSAGE)
    if document.status != DocumentStatus.READY or rewrite_chunk_headings(db_session, document, old_title, title):
        return False
    if not queue_document(db_session, document, DocumentTaskKind.RECHUNK):
        raise KnowledgeDocumentBusyError(DOCUMENT_EDIT_BUSY_MESSAGE)
    return True


# 做什么：修改本人文档标题并提交，同一事务更新路径或登记重切
# 入参：独立写入会话、归属用户、库编号、文档编号和无首尾空白的标题
# 返回：更新后的文档，返回 PENDING 表示已排队重切
def update_document_title(
    db_session: Session, owner_id: int, base_id: int, document_id: int, title: str,
) -> KnowledgeDocumentItem:
    with db_session.begin():
        document = lock_editable_document(db_session, owner_id, base_id, document_id)
        if document.title == title:
            return KnowledgeDocumentItem.model_validate(document)
        queued = change_title(db_session, document, title)
        item = KnowledgeDocumentItem.model_validate(document)
    if queued:
        logger.info("文档改名后排队重切 | document_id=%s | 原因=切片标题无法安全替换", document_id)
    else:
        logger.info("文档标题已更新 | document_id=%s | status=%s", document_id, item.status)
    return item
