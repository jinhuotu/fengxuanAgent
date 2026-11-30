"""在独立短事务间执行单条文档任务。"""
from pathlib import Path
from traceback import format_tb

from anyio import fail_after, to_thread
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.core.errors import BusinessError, KnowledgeUploadContentError, KnowledgeUploadParseError, KnowledgeUploadTimeoutError
from app.core.knowledge import (
    DOCUMENT_FAILURE_REASON_LENGTH, DOCUMENT_FILE_PARSE_TIMEOUT_SECONDS,
    DOCUMENT_IMAGE_REQUEST_GRACE_SECONDS, SOFT_DELETED, DocumentStatus, DocumentTaskKind, FileKind,
)
from app.core.logging import get_logger
from app.models.knowledge import IS_NOT_DELETED, KnowledgeChunk, KnowledgeDocument
from app.rag.chunking import ChunkDraft, split_document
from app.services import knowledge_document_store as document_store
from app.services import knowledge_channel_registry as channels
from app.services.document_task_store import ACTIVE_STATUSES, DocumentClaim, claim_filter, task_time
from app.services.document_upload_files import document_source_path, remove_upload
from app.services.knowledge_channel_common import ParsedFile
from app.services.knowledge_channel_image import OCR_TIMEOUT_MESSAGE
from app.services.knowledge_channel_video import VIDEO_PARSE_TIMEOUT_MESSAGE

logger = get_logger(__name__)
MISSING_SOURCE_REASON = "原始文件已不存在，请重新上传"


# 做什么：在解析预算内调用原有文件通道
# 入参：认领的任务快照、已校验的持久文件路径
# 返回：通道的原文和切片；超时或解析错误抛业务异常
async def parse_source(claim: DocumentClaim, path: Path) -> ParsedFile:
    settings = get_settings()
    budget = DOCUMENT_FILE_PARSE_TIMEOUT_SECONDS
    timeout_message = None
    if claim.file_kind == FileKind.VIDEO:
        budget = settings.document_video_queue_timeout_seconds + settings.document_video_parse_timeout_seconds
        timeout_message = VIDEO_PARSE_TIMEOUT_MESSAGE
    elif claim.file_kind == FileKind.IMAGE:
        budget = settings.document_image_ocr_timeout_seconds + DOCUMENT_IMAGE_REQUEST_GRACE_SECONDS
        timeout_message = OCR_TIMEOUT_MESSAGE
    try:
        with fail_after(budget):
            if claim.file_kind == FileKind.VIDEO:
                return await channels.parse_video_file(str(path), path.suffix)
            file_bytes = await to_thread.run_sync(path.read_bytes)
            return await to_thread.run_sync(
                channels.parse_file, FileKind(claim.file_kind), file_bytes, path.suffix, abandon_on_cancel=True,
            )
    except TimeoutError as error:
        raise KnowledgeUploadTimeoutError(timeout_message) from error


# 做什么：查询任务当前的有效切片并按原顺序读回
# 入参：任务事务及认领快照
# 返回：带原文偏移的切片草稿，可用于索引和幂等比较
def read_drafts(db_session: Session, claim: DocumentClaim) -> list[ChunkDraft]:
    statement = select(KnowledgeChunk).where(
        KnowledgeChunk.document_id == claim.document_id, KnowledgeChunk.is_deleted == IS_NOT_DELETED,
    ).order_by(KnowledgeChunk.chunk_index)
    chunks = db_session.scalars(statement)
    return [ChunkDraft(chunk.chunk_index, chunk.heading_path, chunk.content, chunk.char_start, chunk.char_end) for chunk in chunks]


# 做什么：对非文件任务取出已保存原文和所需草稿
# 入参：独立会话工厂与认领快照
# 返回：原文与草稿；认领失效时返回 None
def prepare_existing_document(sessions: sessionmaker[Session], claim: DocumentClaim) -> ParsedFile | None:
    with sessions() as db_session:
        document = db_session.scalar(select(KnowledgeDocument).where(claim_filter(claim, (DocumentStatus.PARSING,))))
        if document is None:
            return None
        text, title = document.raw_content, document.title
        if claim.task_kind == DocumentTaskKind.REINDEX:
            return ParsedFile(text, read_drafts(db_session, claim))
    if claim.task_kind == DocumentTaskKind.RECHUNK:
        return ParsedFile(text, split_document(title, text))
    raise KnowledgeUploadParseError()


# 做什么：解析文件或准备已入库文档的维护任务
# 入参：独立会话工厂、认领快照和可能存在的原件路径
# 返回：解析结果；丢失认领返回 None，原件不存在抛业务错误
async def prepare_task(sessions: sessionmaker[Session], claim: DocumentClaim, path: Path | None) -> ParsedFile | None:
    if claim.task_kind != DocumentTaskKind.PARSE_FILE:
        return await to_thread.run_sync(prepare_existing_document, sessions, claim)
    if path is None or not path.is_file():
        raise KnowledgeUploadParseError(MISSING_SOURCE_REASON)
    return await parse_source(claim, path)


# 做什么：提交已解析原文与可观测的切分中状态
# 入参：独立会话工厂、认领快照及解析结果
# 返回：本轮仍持有认领且成功推进时为 True
def begin_chunking(sessions: sessionmaker[Session], claim: DocumentClaim, parsed: ParsedFile) -> bool:
    statement = update(KnowledgeDocument).where(claim_filter(claim, (DocumentStatus.PARSING,))).values(
        status=DocumentStatus.CHUNKING, raw_content=parsed.text, char_count=len(parsed.text), updated_at=task_time(),
    )
    with sessions.begin() as db_session:
        return db_session.execute(statement).rowcount == 1


# 做什么：原子保存切片与索引中状态，重跑成功时复用原有切片编号
# 入参：独立会话工厂、认领快照、解析或复查所得草稿
# 返回：成功推进时为 True；无切片抛业务错误，认领已失效返回 False
def save_chunks(sessions: sessionmaker[Session], claim: DocumentClaim, drafts: list[ChunkDraft]) -> bool:
    if not drafts:
        raise KnowledgeUploadContentError("文档切分未生成切片")
    statement = update(KnowledgeDocument).where(claim_filter(claim, (DocumentStatus.CHUNKING,))).values(
        status=DocumentStatus.INDEXING, updated_at=task_time(),
    )
    with sessions.begin() as db_session:
        if db_session.execute(statement).rowcount != 1:
            return False
        existing = read_drafts(db_session, claim)
        if existing != drafts:
            db_session.execute(update(KnowledgeChunk).where(
                KnowledgeChunk.document_id == claim.document_id, KnowledgeChunk.is_deleted == IS_NOT_DELETED,
            ).values(is_deleted=SOFT_DELETED))
            document = db_session.get(KnowledgeDocument, claim.document_id)
            document_store.save_document_chunks(db_session, document, drafts)
    return True


# 做什么：以尽力而为的方式同步向量并验证全文索引
# 入参：独立会话工厂、认领快照及刚提交的草稿
# 返回：无；索引维护异常以告警报告
def run_index_checks(sessions: sessionmaker[Session], claim: DocumentClaim, drafts: list[ChunkDraft]) -> None:
    with sessions() as db_session:
        document_store.sync_vector_index_after_upload(db_session, claim.owner_id, claim.base_id, claim.document_id)
        document_store.verify_search_index_after_upload(db_session, claim.owner_id, claim.base_id, drafts, claim.document_id)


# 做什么：提交可检索或失败状态，并解除本轮认领
# 入参：独立会话工厂、认领快照及供用户查看的可选失败原因
# 返回：本轮成功提交时为 True；旧执行者不得改写新状态
def finish_task(sessions: sessionmaker[Session], claim: DocumentClaim, reason: str | None = None) -> bool:
    status = DocumentStatus.FAILED if reason else DocumentStatus.READY
    allowed = ACTIVE_STATUSES if reason else (DocumentStatus.INDEXING,)
    statement = update(KnowledgeDocument).where(claim_filter(claim, allowed)).values(
        status=status, failure_reason=reason, claimed_at=None, updated_at=task_time(),
    )
    with sessions.begin() as db_session:
        return db_session.execute(statement).rowcount == 1


# 做什么：执行一轮认领并留下持久的成功或失败状态
# 入参：独立会话工厂与认领快照
# 返回：无；失败保留原件，进程取消后交给恢复扫描
async def execute_task(sessions: sessionmaker[Session], claim: DocumentClaim) -> None:
    logger.info("文档任务认领 | document_id=%s | queued_ms=%.1f", claim.document_id, claim.queued_ms)
    try:
        path = None
        if claim.task_kind == DocumentTaskKind.PARSE_FILE:
            path = document_source_path(claim.document_id, claim.owner_id, claim.base_id, claim.filename)
        parsed = await prepare_task(sessions, claim, path)
        if parsed is None or not await to_thread.run_sync(begin_chunking, sessions, claim, parsed):
            return
        if not await to_thread.run_sync(save_chunks, sessions, claim, parsed.drafts):
            return
        await to_thread.run_sync(run_index_checks, sessions, claim, parsed.drafts)
        ready = await to_thread.run_sync(finish_task, sessions, claim)
        if ready and path is not None:
            await to_thread.run_sync(remove_upload, path, claim.document_id)
    except Exception as error:
        # 记录调用栈，避免数据库异常展开 SQL 参数里的原文和切片。
        logger.error("文档后台任务执行失败 | document_id=%s | attempt_count=%s | error_type=%s\n%s",
                     claim.document_id, claim.attempt_count, type(error).__name__, "".join(format_tb(error.__traceback__)))
        reason = error.message if isinstance(error, BusinessError) else KnowledgeUploadParseError.message
        await to_thread.run_sync(finish_task, sessions, claim, reason[:DOCUMENT_FAILURE_REASON_LENGTH])
