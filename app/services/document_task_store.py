"""后台任务认领、重试和短事务状态推进。"""
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.core.errors import KnowledgeDocumentNotFoundError, KnowledgeDocumentRetryError
from app.core.knowledge import (
    DOCUMENT_TASK_CLAIM_SECONDS, DOCUMENT_TASK_MAX_ATTEMPTS, DOCUMENT_TASK_SCAN_LIMIT,
    DocumentSource, DocumentStatus, DocumentTaskKind,
)
from app.models.knowledge import IS_NOT_DELETED, KnowledgeBase, KnowledgeDocument
from app.services.chat_history import current_chat_time
from app.services.document_upload_files import document_source_path

INTERRUPTED_REASON = "多次中断，请重新上传"
QUEUE_TIMEOUT_REASON = "排队超时，请稍后重新上传"
ACTIVE_STATUSES = (DocumentStatus.PARSING, DocumentStatus.CHUNKING, DocumentStatus.INDEXING)
UNFINISHED_STATUSES = (DocumentStatus.PENDING, *ACTIVE_STATUSES)


@dataclass(frozen=True)
class DocumentClaim:
    """一轮任务的编号和认领凭据，跨线程传递无需带数据库连接。"""

    document_id: int
    owner_id: int
    base_id: int
    task_kind: int
    file_kind: int
    filename: str | None
    attempt_count: int
    claimed_at: datetime
    queued_ms: float


# 做什么：生成东八区任务时间，与 MySQL 字段精度一致
# 入参：无，读取应用时钟
# 返回：无时区后缀、精确到秒的当前时间
def task_time() -> datetime:
    return current_chat_time().replace(microsecond=0)


# 做什么：构造只更新同一轮任务的条件，避免老执行者覆盖恢复后的结果
# 入参：认领时复制的任务凭据和本阶段允许的状态
# 返回：供 SELECT 或 UPDATE 使用的 SQL 条件
def claim_filter(claim: DocumentClaim, statuses: tuple[DocumentStatus, ...]):
    # 新手注意：认领时间和次数像取件码，旧执行者拿着上一次的号码也不能改这一轮的状态。
    return and_(
        KnowledgeDocument.id == claim.document_id, KnowledgeDocument.is_deleted == IS_NOT_DELETED,
        KnowledgeDocument.claimed_at == claim.claimed_at, KnowledgeDocument.attempt_count == claim.attempt_count,
        KnowledgeDocument.status.in_(statuses),
    )


# 做什么：构造候选行快照的比较条件，SQLite 下也能阻止双重认领
# 入参：短事务内读取的文档快照
# 返回：仅匹配状态和认领凭据仍未改变的有效文档
def snapshot_filter(document: KnowledgeDocument):
    return and_(
        KnowledgeDocument.id == document.id, KnowledgeDocument.status == document.status,
        KnowledgeDocument.claimed_at == document.claimed_at, KnowledgeDocument.attempt_count == document.attempt_count,
        KnowledgeDocument.is_deleted == IS_NOT_DELETED,
    )


# 做什么：确定一个任务能否认领，或应以哪条失败原因结束
# 入参：候选文档、当前时间和 PENDING 等待截止点
# 返回：失败原因；可认领时返回 None
def claim_failure(document: KnowledgeDocument, queue_cutoff: datetime) -> str | None:
    if document.attempt_count >= DOCUMENT_TASK_MAX_ATTEMPTS:
        return INTERRUPTED_REASON
    if document.status == DocumentStatus.PENDING and document.claimed_at is None and document.updated_at <= queue_cutoff:
        return QUEUE_TIMEOUT_REASON
    return None


# 做什么：原子认领一行，或提交本轮无法处理的原因
# 入参：短事务、候选行、当前时间和等待截止点
# 返回：认领成功的任务快照；失效、过期或已被其他进程领取时返回 None
def claim_one(db_session: Session, document: KnowledgeDocument, now: datetime, queue_cutoff: datetime) -> DocumentClaim | None:
    reason = claim_failure(document, queue_cutoff)
    statement = update(KnowledgeDocument).where(snapshot_filter(document)).execution_options(synchronize_session=False)
    if reason:
        db_session.execute(statement.values(
            status=DocumentStatus.FAILED, failure_reason=reason, claimed_at=None, updated_at=now,
        ))
        return None
    attempt = document.attempt_count + 1
    result = db_session.execute(statement.values(
        status=DocumentStatus.PARSING, claimed_at=now, attempt_count=attempt, failure_reason=None, updated_at=now,
    ))
    if result.rowcount != 1:
        return None
    return DocumentClaim(
        document.id, document.owner_id, document.knowledge_base_id, document.task_kind, document.file_type,
        document.file_name, attempt, now, max(0, (now - document.updated_at).total_seconds() * 1000),
    )


# 做什么：按文档编号领取有空闲执行名额的一批任务
# 入参：独立会话工厂和本批上限
# 返回：已提交认领的任务；事务失败时无任务出队
def claim_batch(sessions: sessionmaker[Session], limit: int) -> list[DocumentClaim]:
    now = task_time()
    expired = now - timedelta(seconds=DOCUMENT_TASK_CLAIM_SECONDS)
    queue_cutoff = now - timedelta(seconds=get_settings().document_video_queue_timeout_seconds)
    statement = select(KnowledgeDocument).where(
        KnowledgeDocument.is_deleted == IS_NOT_DELETED,
        KnowledgeDocument.status.in_((DocumentStatus.PENDING, DocumentStatus.PARSING)),
        or_(KnowledgeDocument.claimed_at <= expired, and_(
            KnowledgeDocument.status == DocumentStatus.PENDING, KnowledgeDocument.claimed_at.is_(None),
        )),
    ).order_by(KnowledgeDocument.id).limit(limit).with_for_update(skip_locked=True)
    with sessions.begin() as db_session:
        claims = []
        # MySQL 跳过其他事务已锁定的行，SQLite 忽略该子句，依靠 UPDATE 的快照条件留下唯一赢家。
        for document in db_session.scalars(statement):
            claimed = claim_one(db_session, document, now, queue_cutoff)
            if claimed is not None:
                claims.append(claimed)
    return claims


# 做什么：恢复中断的任务，并及时结束无人领取的过期排队
# 入参：独立会话工厂
# 返回：本批成功改变状态的数量；数据库错误由执行器重试
def recover_batch(sessions: sessionmaker[Session]) -> int:
    now = task_time()
    expired = now - timedelta(seconds=DOCUMENT_TASK_CLAIM_SECONDS)
    queue_cutoff = now - timedelta(seconds=get_settings().document_video_queue_timeout_seconds)
    statement = select(KnowledgeDocument).where(
        KnowledgeDocument.is_deleted == IS_NOT_DELETED,
        KnowledgeDocument.status.in_(UNFINISHED_STATUSES),
        or_(KnowledgeDocument.claimed_at <= expired, and_(
            KnowledgeDocument.status == DocumentStatus.PENDING, KnowledgeDocument.claimed_at.is_(None),
            KnowledgeDocument.updated_at <= queue_cutoff,
        )),
    ).order_by(KnowledgeDocument.id).limit(DOCUMENT_TASK_SCAN_LIMIT).with_for_update(skip_locked=True)
    with sessions.begin() as db_session:
        changed = 0
        for document in db_session.scalars(statement):
            reason = claim_failure(document, queue_cutoff)
            change = update(KnowledgeDocument).where(snapshot_filter(document)).values(
                status=DocumentStatus.FAILED if reason else DocumentStatus.PENDING,
                failure_reason=reason, claimed_at=None, updated_at=now,
            ).execution_options(synchronize_session=False)
            changed += db_session.execute(change).rowcount
    return changed


# 做什么：重新排队一条可重试的失败文档，并重开等待与中断次数预算
# 入参：会话工厂、文档编号，以及 HTTP 调用时的本人和库编号
# 返回：已提交的排队时间；文档不可见或不可重试时抛业务错误
def retry_document(sessions: sessionmaker[Session], document_id: int, owner_id: int | None, base_id: int | None) -> datetime:
    statement = select(KnowledgeDocument).join(KnowledgeBase, KnowledgeBase.id == KnowledgeDocument.knowledge_base_id).where(
        KnowledgeDocument.id == document_id, KnowledgeDocument.is_deleted == IS_NOT_DELETED,
        KnowledgeBase.is_deleted == IS_NOT_DELETED, KnowledgeBase.owner_id == KnowledgeDocument.owner_id,
    )
    if owner_id is not None and base_id is not None:
        statement = statement.where(KnowledgeDocument.owner_id == owner_id, KnowledgeDocument.knowledge_base_id == base_id)
    now = task_time()
    with sessions.begin() as db_session:
        document = db_session.scalar(statement.with_for_update())
        if document is None:
            raise KnowledgeDocumentNotFoundError()
        if document.status != DocumentStatus.FAILED:
            raise KnowledgeDocumentRetryError()
        if document.task_kind == DocumentTaskKind.PARSE_FILE:
            path = document_source_path(document.id, document.owner_id, document.knowledge_base_id, document.file_name)
            if document.source_type != DocumentSource.FILE or path is None or not path.is_file():
                raise KnowledgeDocumentRetryError("原始文件已不存在，请重新上传")
        updated = db_session.execute(update(KnowledgeDocument).where(snapshot_filter(document)).values(
            status=DocumentStatus.PENDING, failure_reason=None, claimed_at=None, attempt_count=0, updated_at=now,
        ))
        if updated.rowcount != 1:
            raise KnowledgeDocumentRetryError()
    return now
