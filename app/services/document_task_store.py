"""后台任务认领、重试和短事务状态推进。"""
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.core.errors import (
    KnowledgeBaseNotFoundError, KnowledgeDocumentBusyError, KnowledgeDocumentNotFoundError, KnowledgeSourceGoneError,
)
from app.core.knowledge import (
    DOCUMENT_TASK_CLAIM_SECONDS, DOCUMENT_TASK_MAX_ATTEMPTS, DOCUMENT_TASK_POLL_SECONDS, DOCUMENT_TASK_SCAN_LIMIT,
    DocumentSource, DocumentStatus, DocumentTaskKind, FileKind,
)
from app.models.knowledge import IS_NOT_DELETED, KnowledgeDocument
from app.schemas.knowledge import KnowledgeDocumentTaskStatus
from app.services.chat_history import current_chat_time
from app.services.document_upload_files import document_source_path
from app.services.knowledge_document_store import require_owned_base

INTERRUPTED_REASON = "多次中断，请重新上传"
QUEUE_TIMEOUT_REASON = "排队超时，请稍后重新上传"
ACTIVE_STATUSES = (DocumentStatus.PARSING, DocumentStatus.CHUNKING, DocumentStatus.INDEXING)
UNFINISHED_STATUSES = (DocumentStatus.PENDING, *ACTIVE_STATUSES)
VIDEO_PARSE_TASK = and_(KnowledgeDocument.task_kind == DocumentTaskKind.PARSE_FILE, KnowledgeDocument.file_type == FileKind.VIDEO)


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


# 做什么：在视频或其他任务的独立名额内，按编号领取待解析任务
# 入参：会话工厂、上限、是否仅领取视频解析任务和 ASR 名额可用性
# 返回：已提交认领的任务；事务失败时无任务出队
def claim_batch(
    sessions: sessionmaker[Session], limit: int, *, video_only: bool = False, asr_available: bool = False,
) -> list[DocumentClaim]:
    if video_only and not asr_available:
        return []
    now = task_time()
    queue_cutoff = now - timedelta(seconds=get_settings().document_video_queue_timeout_seconds)
    statement = select(KnowledgeDocument).where(
        KnowledgeDocument.is_deleted == IS_NOT_DELETED,
        VIDEO_PARSE_TASK if video_only else ~VIDEO_PARSE_TASK,
        KnowledgeDocument.status.in_((DocumentStatus.PENDING, DocumentStatus.PARSING)),
        or_(expired_claim_filter(now), and_(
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


# 做什么：计算可回收认领的条件，给视频留足两段预算
# 入参：当前任务时间
# 返回：普通任务维持原过期时限，视频时限覆盖总预算及一个轮询周期
def expired_claim_filter(now: datetime):
    settings = get_settings()
    claimed = KnowledgeDocument.claimed_at
    video_budget = settings.document_video_queue_timeout_seconds + settings.document_video_parse_timeout_seconds
    video_lease = max(DOCUMENT_TASK_CLAIM_SECONDS, video_budget + DOCUMENT_TASK_POLL_SECONDS)
    return or_(
        and_(~VIDEO_PARSE_TASK, claimed <= now - timedelta(seconds=DOCUMENT_TASK_CLAIM_SECONDS)),
        and_(VIDEO_PARSE_TASK, claimed <= now - timedelta(seconds=video_lease)),
    )


# 做什么：恢复中断的任务，并及时结束无人领取的过期排队
# 入参：独立会话工厂
# 返回：本批成功改变状态的数量；数据库错误由执行器重试
def recover_batch(sessions: sessionmaker[Session]) -> int:
    now = task_time()
    queue_cutoff = now - timedelta(seconds=get_settings().document_video_queue_timeout_seconds)
    statement = select(KnowledgeDocument).where(
        KnowledgeDocument.is_deleted == IS_NOT_DELETED,
        KnowledgeDocument.status.in_(UNFINISHED_STATUSES),
        or_(expired_claim_filter(now), and_(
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


# 做什么：使用原状态快照原子入队，重开等待与认领次数预算
# 入参：短事务、已校验的文档与任务类型
# 返回：本次成功入队为 True，状态快照已变化为 False
def queue_document(db_session: Session, document: KnowledgeDocument, task_kind: DocumentTaskKind) -> bool:
    changed = db_session.execute(update(KnowledgeDocument).where(snapshot_filter(document)).values(
        task_kind=task_kind, status=DocumentStatus.PENDING, failure_reason=None, claimed_at=None,
        attempt_count=0, updated_at=task_time(),
    ))
    return changed.rowcount == 1


# 做什么：选择失败文档重试时可以使用的来源
# 入参：已校验可重试的文档
# 返回：优先全量解析，或从已有原文切分；两者都缺失时抛 409/4014
def retry_task_kind(document: KnowledgeDocument) -> DocumentTaskKind:
    path = document_source_path(document.id, document.owner_id, document.knowledge_base_id, document.file_name)
    if document.source_type == DocumentSource.FILE and path is not None and path.is_file():
        return DocumentTaskKind.PARSE_FILE
    if document.raw_content.strip():
        return DocumentTaskKind.RECHUNK
    raise KnowledgeSourceGoneError()


# 做什么：把持久状态转成接口返回的任务快照
# 入参：尚未离开事务的文档
# 返回：可序列化的状态、失败原因和更新时间
def retry_status(document: KnowledgeDocument) -> KnowledgeDocumentTaskStatus:
    return KnowledgeDocumentTaskStatus(
        document_id=document.id, status=document.status, failure_reason=document.failure_reason,
        updated_at=document.updated_at,
    )


# 做什么：按先库后文档的顺序锁定可见行，和编辑及删除使用相同锁顺序
# 入参：短事务、文档编号和可选的请求归属
# 返回：待判断是否重试的文档；不可见时统一为 404/4002
def lock_retry_document(db_session: Session, document_id: int, owner_id: int | None, base_id: int | None) -> KnowledgeDocument:
    visible = (KnowledgeDocument.id == document_id, KnowledgeDocument.is_deleted == IS_NOT_DELETED)
    if owner_id is None or base_id is None:
        scope = db_session.execute(select(KnowledgeDocument.owner_id, KnowledgeDocument.knowledge_base_id).where(*visible))
        identity = scope.one_or_none()
        if identity is None:
            raise KnowledgeDocumentNotFoundError()
        owner_id, base_id = identity
    try:
        require_owned_base(db_session, owner_id, base_id, lock=True)
    except KnowledgeBaseNotFoundError as error:
        raise KnowledgeDocumentNotFoundError() from error
    statement = select(KnowledgeDocument).where(
        *visible, KnowledgeDocument.owner_id == owner_id, KnowledgeDocument.knowledge_base_id == base_id,
    )
    document = db_session.scalar(statement.with_for_update())
    if document is None:
        raise KnowledgeDocumentNotFoundError()
    return document


# 做什么：重排本人失败文档，或返回已排队任务的当前状态
# 入参：会话工厂、文档编号及可选的 HTTP 归属条件
# 返回：是否本次入队及已提交状态；不可见或不可重试时抛业务错误
def retry_document(
    sessions: sessionmaker[Session], document_id: int, owner_id: int | None, base_id: int | None,
) -> tuple[bool, KnowledgeDocumentTaskStatus]:
    with sessions.begin() as db_session:
        document = lock_retry_document(db_session, document_id, owner_id, base_id)
        if document.status == DocumentStatus.PENDING:
            return False, retry_status(document)
        if document.status != DocumentStatus.FAILED:
            raise KnowledgeDocumentBusyError()
        task_kind = retry_task_kind(document)
        accepted = queue_document(db_session, document, task_kind)
        db_session.refresh(document)
        if document.is_deleted != IS_NOT_DELETED:
            raise KnowledgeDocumentNotFoundError()
        if document.status != DocumentStatus.PENDING:
            raise KnowledgeDocumentBusyError()
        return accepted, retry_status(document)
