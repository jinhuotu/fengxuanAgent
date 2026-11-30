"""保持文档身份的标题编辑，并在需要时使用现有重切任务。"""
from enum import Enum, auto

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


class HeadingRewrite(Enum):
    """区分已替换、无需替换和无法安全替换。"""

    REPLACED = auto()
    NOT_REFERENCED = auto()
    NEEDS_RECHUNK = auto()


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


# 做什么：检查文档标题是否为完整的首级路径
# 入参：已有路径和旧文档标题
# 返回：等于旧标题或紧接层级分隔符时为 True
def heading_references_title(heading: str, old_title: str) -> bool:
    # 新手注意：先确认书签的书名完全相同，再换书名，避免改到相似名称的章节。
    return heading == old_title or heading.startswith(old_title + CHUNK_HEADING_SEPARATOR)


# 做什么：替换完全匹配的旧标题段，保留后续章节路径
# 入参：已有路径、旧文档标题和新标题
# 返回：合法的新路径；前缀不符或超列长时返回 None
def replace_heading_title(heading: str, old_title: str, new_title: str) -> str | None:
    if not heading_references_title(heading, old_title):
        return None
    renamed = new_title + heading[len(old_title):]
    return renamed if len(renamed) <= CHUNK_HEADING_PATH_LENGTH else None


# 做什么：全部路径都可替换时才更新切片，保留编号、正文与偏移
# 入参：短事务、文档和已经确定的新旧标题
# 返回：改写结果和有效切片数；零切片仍需重切
def rewrite_chunk_headings(
    db_session: Session, document: KnowledgeDocument, old_title: str, new_title: str,
) -> tuple[HeadingRewrite, int]:
    statement = select(KnowledgeChunk).options(load_only(KnowledgeChunk.id, KnowledgeChunk.heading_path)).where(
        KnowledgeChunk.document_id == document.id, KnowledgeChunk.owner_id == document.owner_id,
        KnowledgeChunk.knowledge_base_id == document.knowledge_base_id, KnowledgeChunk.is_deleted == IS_NOT_DELETED,
    )
    chunks = db_session.scalars(statement).all()
    chunk_count = len(chunks)
    if not chunks:
        return HeadingRewrite.NEEDS_RECHUNK, chunk_count
    referenced = [chunk.heading_path for chunk in chunks if heading_references_title(chunk.heading_path, old_title)]
    # 文件通道的内部章节可以完全独立于文档标题。
    if not referenced:
        return HeadingRewrite.NOT_REFERENCED, chunk_count
    if len(referenced) != chunk_count:
        return HeadingRewrite.NEEDS_RECHUNK, chunk_count
    replacements = [replace_heading_title(heading, old_title, new_title) for heading in referenced]
    if None in replacements:
        return HeadingRewrite.NEEDS_RECHUNK, chunk_count
    for chunk, replacement in zip(chunks, replacements, strict=True):
        chunk.heading_path = replacement
    return HeadingRewrite.REPLACED, chunk_count


# 做什么：原子编辑标题，无法就地更新就复用任务队列整篇重切
# 入参：短事务、持锁文档和通过校验的新标题
# 返回：改写结果和切片数；FAILED 只更新标题，原状态变化时抛 409/4013
def change_title(db_session: Session, document: KnowledgeDocument, title: str) -> tuple[HeadingRewrite | None, int]:
    old_title = document.title
    edit = update(KnowledgeDocument).where(snapshot_filter(document), KnowledgeDocument.title == old_title).values(
        title=title, updated_at=task_time(),
    )
    if db_session.execute(edit).rowcount != 1:
        raise KnowledgeDocumentBusyError(DOCUMENT_EDIT_BUSY_MESSAGE)
    if document.status != DocumentStatus.READY:
        return None, 0
    rewrite, chunk_count = rewrite_chunk_headings(db_session, document, old_title, title)
    if rewrite is HeadingRewrite.NEEDS_RECHUNK:
        if not queue_document(db_session, document, DocumentTaskKind.RECHUNK):
            raise KnowledgeDocumentBusyError(DOCUMENT_EDIT_BUSY_MESSAGE)
    return rewrite, chunk_count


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
        rewrite, chunk_count = change_title(db_session, document, title)
        item = KnowledgeDocumentItem.model_validate(document)
    if rewrite is HeadingRewrite.NEEDS_RECHUNK:
        logger.info("文档改名后排队重切 | document_id=%s | 原因=切片标题无法安全替换", document_id)
    elif rewrite is HeadingRewrite.NOT_REFERENCED:
        logger.info("切片标题未引用文档标题，跳过重切 | document_id=%s | chunk_count=%s", document_id, chunk_count)
    else:
        logger.info("文档标题已更新 | document_id=%s | status=%s", document_id, item.status)
    return item
