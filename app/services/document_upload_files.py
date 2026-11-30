"""上传原件位置及过期文件清理。"""
from collections.abc import Iterator
from itertools import batched
from pathlib import Path
from time import time
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.core.knowledge import DOCUMENT_FILE_EXTENSIONS, DOCUMENT_ORPHAN_FILE_SECONDS, DOCUMENT_TASK_SCAN_LIMIT, DocumentStatus
from app.core.logging import get_logger
from app.core.media_tools import project_path
from app.models.knowledge import IS_NOT_DELETED, KnowledgeDocument

logger = get_logger(__name__)
UPLOAD_PART_SUFFIX = ".part"
DOCUMENT_ID_MAX = (1 << 63) - 1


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


# 做什么：尝试从正式文件名反推出文档编号
# 入参：候选文件路径
# 返回：合法主键或 None，未登记的收件文件没有编号
def upload_document_id(path: Path) -> int | None:
    try:
        document_id = UUID(path.stem).int
    except ValueError:
        return None
    return document_id if 0 < document_id <= DOCUMENT_ID_MAX else None


# 做什么：批量反查仍有未结束或可重试文档引用的原件
# 入参：独立会话工厂和一批待确认的过期文件
# 返回：仍在使用的完整路径集合
def retained_upload_paths(sessions: sessionmaker[Session], paths: tuple[Path, ...]) -> set[Path | None]:
    document_ids = {document_id for path in paths if (document_id := upload_document_id(path)) is not None}
    if not document_ids:
        return set()
    with sessions() as db_session:
        documents = db_session.execute(select(
            KnowledgeDocument.id, KnowledgeDocument.owner_id, KnowledgeDocument.knowledge_base_id,
            KnowledgeDocument.file_name,
        ).where(
            KnowledgeDocument.id.in_(document_ids), KnowledgeDocument.is_deleted == IS_NOT_DELETED,
            KnowledgeDocument.status != DocumentStatus.READY,
        ))
        return {document_source_path(document_id, owner_id, base_id, file_name)
                for document_id, owner_id, base_id, file_name in documents}


# 做什么：遍历超过保留时间的正式原件和未登记收件文件
# 入参：无，使用配置目录及保留时限
# 返回：候选路径迭代器；跳过链接和已被其他进程清理的文件
def aged_uploads() -> Iterator[Path]:
    oldest = time() - DOCUMENT_ORPHAN_FILE_SECONDS
    for path in upload_root().glob("*/*/*"):
        if path.is_symlink() or path.parent.is_symlink() or path.parent.parent.is_symlink() or not path.is_file():
            continue
        if path.suffix not in DOCUMENT_FILE_EXTENSIONS and path.suffix != UPLOAD_PART_SUFFIX:
            continue
        try:
            if path.stat().st_mtime < oldest:
                yield path
        except FileNotFoundError:
            continue


# 做什么：启动时分批检查并清理无人引用的过期上传文件
# 入参：独立数据库会话工厂
# 返回：无；同一批候选共用一次数据库查询
def clean_orphan_uploads(sessions: sessionmaker[Session]) -> None:
    for paths in batched(aged_uploads(), DOCUMENT_TASK_SCAN_LIMIT):
        orphans = set(paths) - retained_upload_paths(sessions, paths)
        for path in orphans:
            remove_upload(path)
