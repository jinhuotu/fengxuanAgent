"""上传原件位置及过期文件清理。"""
from pathlib import Path
from time import time
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.core.knowledge import DOCUMENT_FILE_EXTENSIONS, DOCUMENT_ORPHAN_FILE_SECONDS, DocumentStatus
from app.core.logging import get_logger
from app.core.media_tools import project_path
from app.models.knowledge import IS_NOT_DELETED, KnowledgeDocument

logger = get_logger(__name__)
UPLOAD_PART_SUFFIX = ".part"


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


# 做什么：自文件路径反查是否还有未结束或可重试的文档引用
# 入参：独立会话工厂和持久目录中的候选文件
# 返回：仍然被引用时为 True；未提交的收件临时文件没有引用
def upload_has_document(sessions: sessionmaker[Session], path: Path) -> bool:
    try:
        document_id = UUID(path.stem).int
        owner_id, base_id = int(path.parent.parent.name), int(path.parent.name)
    except ValueError:
        return False
    if not 0 < document_id < 1 << 63:
        return False
    with sessions() as db_session:
        file_name = db_session.scalar(select(KnowledgeDocument.file_name).where(
            KnowledgeDocument.id == document_id, KnowledgeDocument.owner_id == owner_id,
            KnowledgeDocument.knowledge_base_id == base_id, KnowledgeDocument.is_deleted == IS_NOT_DELETED,
            KnowledgeDocument.status != DocumentStatus.READY,
        ))
    return file_name is not None and path == document_source_path(document_id, owner_id, base_id, file_name)


# 做什么：启动时清理已过保留期且无人引用的上传文件
# 入参：独立数据库会话工厂
# 返回：无；文件在检查前已被另一进程清理时继续处理
def clean_orphan_uploads(sessions: sessionmaker[Session]) -> None:
    oldest = time() - DOCUMENT_ORPHAN_FILE_SECONDS
    for path in upload_root().glob("*/*/*"):
        if path.is_symlink() or path.parent.is_symlink() or path.parent.parent.is_symlink() or not path.is_file():
            continue
        if path.suffix not in DOCUMENT_FILE_EXTENSIONS and path.suffix != UPLOAD_PART_SUFFIX:
            continue
        try:
            if path.stat().st_mtime < oldest and not upload_has_document(sessions, path):
                remove_upload(path)
        except FileNotFoundError:
            continue
