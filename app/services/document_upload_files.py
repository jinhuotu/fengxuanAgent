"""上传原件位置及过期文件清理。"""
from collections.abc import Iterable, Iterator
from datetime import datetime, timedelta
from itertools import batched
from pathlib import Path
from time import time
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.core.knowledge import (
    DOCUMENT_FAILED_UPLOAD_RETENTION_SECONDS, DOCUMENT_FILE_EXTENSIONS, DOCUMENT_ORPHAN_FILE_SECONDS,
    DOCUMENT_TASK_SCAN_LIMIT, DocumentStatus,
)
from app.core.logging import get_logger
from app.core.media_tools import project_path
from app.models.knowledge import IS_NOT_DELETED, KnowledgeDocument
from app.services.chat_history import current_chat_time

logger = get_logger(__name__)
UPLOAD_PART_SUFFIX = ".part"
DOCUMENT_ID_MAX = (1 << 63) - 1


class UploadCandidate(NamedTuple):
    path: Path
    old_enough: bool


# 做什么：定位持久上传目录，配置的相对路径以项目根为基准
# 入参：无，使用进程配置
# 返回：已规范化的绝对路径
def upload_root() -> Path:
    return project_path(get_settings().document_upload_dir)


# 做什么：计算一条文档所属的上传目录
# 入参：归属用户及知识库编号
# 返回：私有的原件目录路径，不创建目录
def upload_directory(owner_id: int, knowledge_base_id: int) -> Path:
    return upload_root() / str(owner_id) / str(knowledge_base_id)


# 做什么：从数据库文档字段重建原件路径
# 入参：文档、用户、库编号和原始文件名
# 返回：文件路径；后缀不合法或无原件时返回 None
def document_source_path(document_id: int, owner_id: int, knowledge_base_id: int, file_name: str | None) -> Path | None:
    suffix = Path(file_name or "").suffix.lower()
    if suffix not in DOCUMENT_FILE_EXTENSIONS:
        return None
    # 新手注意：把文档编号写成 UUID 文件名，像给寄存件贴可反查的编号，重启后不用另存路径。
    return upload_directory(owner_id, knowledge_base_id) / f"{UUID(int=document_id)}{suffix}"


# 做什么：尽力移除一个明确归属的原件或收件临时文件
# 入参：文件路径、关联文档编号（若已分配）
# 返回：无；缺失视为已清理，其他文件系统错误记日志
def remove_upload(path: Path, document_id: int | None = None) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.exception("上传原件清理失败 | document_id=%s", document_id)


# 做什么：从已提交软删的文档清单重建原件路径并尽力清理
# 入参：归属用户、库编号及文档编号和文件名
# 返回：无；原件定位或删除失败只记日志
def remove_document_uploads(owner_id: int, base_id: int, documents: Iterable[tuple[int, str | None]]) -> None:
    for document_id, file_name in documents:
        try:
            path = document_source_path(document_id, owner_id, base_id, file_name)
        except OSError:
            logger.exception("上传原件定位失败 | document_id=%s", document_id)
            continue
        if path is not None:
            remove_upload(path, document_id)


# 做什么：尝试从正式文件名反推出文档编号
# 入参：候选文件路径
# 返回：合法主键或 None，未登记的收件文件没有编号
def upload_document_id(path: Path) -> int | None:
    try:
        document_id = UUID(path.stem).int
    except ValueError:
        return None
    return document_id if 0 < document_id <= DOCUMENT_ID_MAX else None


# 做什么：检查候选文件引用，区分失败原件过期与普通孤儿过期
# 入参：短事务、一批候选文件和失败原件保留期的截止时刻
# 返回：仍被文档使用或磁盘时间尚新的路径集合
def retained_upload_paths(
    db_session: Session, candidates: tuple[UploadCandidate, ...], failed_cutoff: datetime,
) -> set[Path]:
    retained = {candidate.path for candidate in candidates if not candidate.old_enough}
    document_ids = {identifier for candidate in candidates if (identifier := upload_document_id(candidate.path)) is not None}
    if not document_ids:
        return retained
    # 新手注意：给原件关联的文档加行锁，像锁住借阅记录，核对到删除期间不能重新借出。
    statement = select(
        KnowledgeDocument.id, KnowledgeDocument.owner_id, KnowledgeDocument.knowledge_base_id,
        KnowledgeDocument.file_name, KnowledgeDocument.status, KnowledgeDocument.updated_at,
    ).where(
        KnowledgeDocument.id.in_(document_ids), KnowledgeDocument.is_deleted == IS_NOT_DELETED,
        KnowledgeDocument.status != DocumentStatus.READY,
    ).order_by(KnowledgeDocument.id).with_for_update()
    for document in db_session.execute(statement):
        path = document_source_path(document.id, document.owner_id, document.knowledge_base_id, document.file_name)
        if path is None:
            continue
        if document.status == DocumentStatus.FAILED and document.updated_at <= failed_cutoff:
            retained.discard(path)
        else:
            retained.add(path)
    return retained


# 做什么：遍历正式原件和未登记收件文件并记下磁盘保留期
# 入参：无，使用配置目录及保留时限
# 返回：候选路径迭代器；跳过链接和已被其他进程清理的文件
def upload_candidates() -> Iterator[UploadCandidate]:
    oldest = time() - DOCUMENT_ORPHAN_FILE_SECONDS
    for path in upload_root().glob("*/*/*"):
        if path.is_symlink() or path.parent.is_symlink() or path.parent.parent.is_symlink() or not path.is_file():
            continue
        if path.suffix not in DOCUMENT_FILE_EXTENSIONS and path.suffix != UPLOAD_PART_SUFFIX:
            continue
        try:
            yield UploadCandidate(path, path.stat().st_mtime < oldest)
        except FileNotFoundError:
            continue


# 做什么：分批检查并清理过期的失败原件与无人引用文件
# 入参：独立数据库会话工厂
# 返回：无；同一批候选共用一次数据库查询
def clean_orphan_uploads(sessions: sessionmaker[Session]) -> None:
    failed_cutoff = current_chat_time() - timedelta(seconds=DOCUMENT_FAILED_UPLOAD_RETENTION_SECONDS)
    for candidates in batched(upload_candidates(), DOCUMENT_TASK_SCAN_LIMIT):
        clean_upload_batch(sessions, candidates, failed_cutoff)


# 做什么：在释放候选文档锁之前删除已确认过期的原件
# 入参：独立会话工厂、候选批次及失败保留期截止时刻
# 返回：无；批处理中某个文件无法删除时由 remove_upload 记录
def clean_upload_batch(
    sessions: sessionmaker[Session], candidates: tuple[UploadCandidate, ...], failed_cutoff: datetime,
) -> None:
    with sessions.begin() as db_session:
        paths = {candidate.path for candidate in candidates}
        orphans = paths - retained_upload_paths(db_session, candidates, failed_cutoff)
        for path in orphans:
            remove_upload(path, upload_document_id(path))
