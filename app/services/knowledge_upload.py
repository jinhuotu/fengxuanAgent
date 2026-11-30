"""限量接收 multipart 文件到持久目录并提交待处理的文档。"""
from collections.abc import AsyncIterable, AsyncIterator
from dataclasses import dataclass
from os import fsync
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO

from anyio import current_time, fail_after, to_thread
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import (
    BusinessError,
    KnowledgeUploadInvalidError,
    KnowledgeUploadParseError,
    KnowledgeUploadSizeError,
    KnowledgeUploadTimeoutError,
    KnowledgeUploadTypeError,
    KnowledgeVideoReceiveTimeoutError,
)
from app.core.knowledge import (
    DOCUMENT_FILE_MAX_BYTES,
    DOCUMENT_FILE_PARSE_TIMEOUT_SECONDS,
    DOCUMENT_TITLE_LENGTH,
    DOCUMENT_VIDEO_MAX_BYTES,
    DOCUMENT_VIDEO_SIZE_ERROR,
    FILE_EXTENSION_KINDS,
    DocumentSource,
    DocumentStatus,
    FileKind,
)
from app.core.logging import get_logger
from app.models.knowledge import KnowledgeDocument
from app.schemas.knowledge import KnowledgeFileUploadAccepted
from app.services.document_task_store import task_time
from app.services.document_upload_files import UPLOAD_PART_SUFFIX, document_source_path, remove_upload, upload_directory
from app.services.knowledge import require_owned_knowledge_base
from app.services.knowledge_document_store import require_owned_base
from app.services.knowledge_probe import TEXT_SAMPLE_BYTES, require_supported_file
from app.services.knowledge_upload_multipart import (
    MultipartFileWriter, iter_multipart_chunks, multipart_boundary, read_upload_header,
)

logger = get_logger(__name__)
FILENAME_SEPARATOR = "."
FILE_TEMP_PREFIX = "fengxuan-upload-"
VIDEO_TEMP_PREFIX = "fengxuan-video-"


@dataclass(frozen=True)
class UploadName:
    """从文件字段得到的原始名称、标题和小写后缀。"""

    basename: str
    title: str
    suffix: str


@dataclass(frozen=True)
class ReceivedUpload:
    """已完整接收并通过类型校验的原件。"""

    name: UploadName
    path: Path
    file_kind: FileKind
    file_size: int


# 做什么：在接收文件前确认库可见，并尽快释放事务与行锁
# 入参：请求的写入会话、登录用户和知识库编号
# 返回：无；库不可见时沿用 404/4001
def check_upload_owner(db_session: Session, owner_id: int, knowledge_base_id: int) -> None:
    with db_session.begin():
        require_owned_knowledge_base(db_session, owner_id, knowledge_base_id)


# 做什么：丢弃浏览器传来的路径并拆出文件标题和后缀
# 入参：multipart 文件头中的文件名
# 返回：规范化的文件名；缺少后缀或标题无效时拒绝
def parse_upload_name(filename: str) -> UploadName:
    basename = filename.replace("\\", "/").rsplit("/", 1)[-1]
    title, separator, extension = basename.rpartition(FILENAME_SEPARATOR)
    if not separator or not extension:
        raise KnowledgeUploadTypeError("文件缺少扩展名，请补上 .txt、.pdf 之类的后缀再上传")
    if not title or len(title) > DOCUMENT_TITLE_LENGTH:
        raise KnowledgeUploadInvalidError(f"文件名去掉扩展名后须为 1–{DOCUMENT_TITLE_LENGTH} 字，请重命名后上传")
    return UploadName(basename, title, FILENAME_SEPARATOR + extension.lower())


# 做什么：保留上传类型检查，视频只读文件头，其他文件保留 Office 容器检查
# 入参：规范化文件名、已完整接收的路径与视频标识
# 返回：验证后的真实类型；扩展名或内容不符时抛业务错误
def read_upload_kind(upload_name: UploadName, path: Path, is_video: bool) -> FileKind:
    with path.open("rb") as uploaded_file:
        file_bytes = uploaded_file.read(TEXT_SAMPLE_BYTES) if is_video else uploaded_file.read()
    return require_supported_file(upload_name.suffix, file_bytes)


# 做什么：根据文件后缀选用磁盘暂存参数
# 入参：规范化的小写后缀
# 返回：是否视频、最大字节数、临时文件名前缀及超限异常
def upload_file_limits(suffix: str) -> tuple[bool, int, str, KnowledgeUploadSizeError]:
    if FILE_EXTENSION_KINDS.get(suffix) == FileKind.VIDEO:
        return True, DOCUMENT_VIDEO_MAX_BYTES, VIDEO_TEMP_PREFIX, KnowledgeUploadSizeError(DOCUMENT_VIDEO_SIZE_ERROR)
    return False, DOCUMENT_FILE_MAX_BYTES, FILE_TEMP_PREFIX, KnowledgeUploadSizeError()


# 做什么：接收文件正文，遇到合法的结束边界就停止读请求
# 入参：写入器、文件头后已读的正文和后续请求块
# 返回：文件正文的实际字节数；超限或封装无效时拒绝
async def write_multipart_file(
    writer: MultipartFileWriter, first_chunk: bytes, chunks: AsyncIterator[bytes],
) -> int:
    await to_thread.run_sync(writer.feed, first_chunk)
    if writer.closed:
        return writer.finish()
    async for chunk in chunks:
        await to_thread.run_sync(writer.feed, chunk)
        if writer.closed:
            break
    return writer.finish()


# 做什么：等待原件写入磁盘，再允许创建待处理任务
# 入参：已写完正文的文件对象
# 返回：无；磁盘写入失败时直接抛错
def flush_upload(file_handle: BinaryIO) -> None:
    file_handle.flush()
    fsync(file_handle.fileno())


# 做什么：在接收预算内写完文件，视频接收超时单独提示
# 入参：已建立的写入器、剩余请求体及接收截止时间
# 返回：写入字节数；请求接收超时抛业务错误
async def receive_file_bytes(
    writer: MultipartFileWriter, first_chunk: bytes, chunks: AsyncIterator[bytes],
    deadline: float, is_video: bool,
) -> int:
    try:
        with fail_after(deadline - current_time()):
            return await write_multipart_file(writer, first_chunk, chunks)
    except TimeoutError as error:
        if is_video:
            raise KnowledgeVideoReceiveTimeoutError() from error
        raise


# 做什么：把唯一的文件字段逐段写入持久目录并校验真实类型
# 入参：分隔标记、文件名、请求块、接收截止时间和存放目录
# 返回：待正式登记的文件；接收或校验失败时删除收件文件
async def receive_and_validate(
    boundary: bytes, upload_name: UploadName, first_chunk: bytes, chunks: AsyncIterator[bytes], deadline: float,
    directory: Path,
) -> ReceivedUpload:
    is_video, byte_limit, prefix, size_error = upload_file_limits(upload_name.suffix)
    directory.mkdir(parents=True, exist_ok=True)
    # 新手注意：收件文件先贴临时标签，归属行提交前才换成可反查的正式编号。
    received_file = NamedTemporaryFile(prefix=prefix, suffix=UPLOAD_PART_SUFFIX, dir=directory, delete=False)
    received_path = Path(received_file.name)
    complete = False
    try:
        with received_file:
            writer = MultipartFileWriter(received_file, boundary, byte_limit, size_error)
            file_size = await receive_file_bytes(writer, first_chunk, chunks, deadline, is_video)
            await to_thread.run_sync(flush_upload, received_file)
        file_kind = await to_thread.run_sync(read_upload_kind, upload_name, received_path, is_video)
        complete = True
        return ReceivedUpload(upload_name, received_path, file_kind, file_size)
    finally:
        if not complete:
            remove_upload(received_path)


# 做什么：限量读取文件头，然后为文件正文确定接收截止时间
# 入参：Content-Type、请求流及持久存放目录
# 返回：完整且类型已校验的原件；格式、大小或时限无效时拒绝
async def receive_multipart(content_type: str, body: AsyncIterable[bytes], directory: Path) -> ReceivedUpload:
    started_at = current_time()
    boundary = multipart_boundary(content_type)
    chunks = iter_multipart_chunks(body)
    # 尚未知道文件类型，先沿用短时限保护文件头接收。
    with fail_after(DOCUMENT_FILE_PARSE_TIMEOUT_SECONDS):
        filename, first_chunk = await read_upload_header(chunks, boundary)
    upload_name = parse_upload_name(filename)
    receive_seconds = DOCUMENT_FILE_PARSE_TIMEOUT_SECONDS
    if FILE_EXTENSION_KINDS.get(upload_name.suffix) == FileKind.VIDEO:
        receive_seconds = get_settings().document_video_receive_timeout_seconds
    return await receive_and_validate(boundary, upload_name, first_chunk, chunks, started_at + receive_seconds, directory)


# 做什么：限时接收原件并统一接收错误
# 入参：请求类型和字节流，关联用户及知识库编号
# 返回：已接收文件；超时、封装错误和格式错误返回业务异常
async def prepare_file_upload(
    content_type: str, body: AsyncIterable[bytes], owner_id: int, knowledge_base_id: int,
) -> ReceivedUpload:
    try:
        return await receive_multipart(content_type, body, upload_directory(owner_id, knowledge_base_id))
    except TimeoutError as error:
        raise KnowledgeUploadTimeoutError() from error
    except BusinessError:
        raise
    except Exception as error:
        logger.exception("接收上传文件失败 | knowledge_base_id=%s | owner_id=%s", knowledge_base_id, owner_id)
        raise KnowledgeUploadParseError() from error


# 做什么：完成持久文件登记，让独立后台执行器认领
# 入参：写入会话、用户与库编号及已经接收的原件
# 返回：提交的待处理文档快照；事务失败时不会有可认领记录
def persist_pending_upload(
    db_session: Session, owner_id: int, knowledge_base_id: int, payload: ReceivedUpload,
) -> KnowledgeFileUploadAccepted:
    with db_session.begin():
        require_owned_base(db_session, owner_id, knowledge_base_id, lock=True)
        now = task_time()
        document = KnowledgeDocument(
            owner_id=owner_id, knowledge_base_id=knowledge_base_id, title=payload.name.title,
            raw_content="", char_count=0, status=DocumentStatus.PENDING,
            source_type=DocumentSource.FILE, file_type=payload.file_kind,
            file_name=payload.name.basename, file_size=payload.file_size, created_at=now, updated_at=now,
        )
        db_session.add(document)
        db_session.flush()
        final_path = document_source_path(document.id, owner_id, knowledge_base_id, document.file_name)
        if final_path is None:
            raise KnowledgeUploadTypeError()
        response = KnowledgeFileUploadAccepted.model_validate(document)
        # 正式文件与收件文件同目录，改名完成后数据库才能让认领者看到这一行。
        payload.path.replace(final_path)
    return response


# 做什么：按归属、接收、写入待办的顺序完成文件上传
# 入参：数据库会话、用户与库编号、请求类型及文件流
# 返回：待处理文档的公开字段；接收或校验失败时不创建文档
async def upload_knowledge_document(
    db_session: Session, owner_id: int, knowledge_base_id: int, content_type: str, body: AsyncIterable[bytes],
) -> KnowledgeFileUploadAccepted:
    await to_thread.run_sync(check_upload_owner, db_session, owner_id, knowledge_base_id)
    payload = await prepare_file_upload(content_type, body, owner_id, knowledge_base_id)
    try:
        return await to_thread.run_sync(persist_pending_upload, db_session, owner_id, knowledge_base_id, payload)
    finally:
        # 改名后旧路径已不存在。提交结果不明确时由启动扫描确认正式文件是否有引用。
        remove_upload(payload.path)
