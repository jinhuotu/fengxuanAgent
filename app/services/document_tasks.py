"""随应用启停的文档后台执行器，待办以数据库为准。"""
import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from time import monotonic

from anyio import to_thread
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.core.knowledge import DOCUMENT_ORPHAN_SCAN_SECONDS, DOCUMENT_TASK_POLL_SECONDS, DOCUMENT_TASK_SCAN_LIMIT
from app.core.logging import get_logger
from app.db import session as database_session
from app.schemas.knowledge import KnowledgeDocumentTaskStatus
from app.services import knowledge_channel_video
from app.services.document_task_runner import execute_task
from app.services.document_task_store import claim_batch, recover_batch, retry_document
from app.services.document_upload_files import clean_orphan_uploads

logger = get_logger(__name__)
DOCUMENT_WORKER_NAME = "knowledge-document-worker"


# 做什么：将已有失败文档重新放回持久队列
# 入参：文档编号；可选的 HTTP 归属条件与隔离会话工厂
# 返回：是否新入队及当前待处理状态；不存在或不能重试时抛业务错误
def enqueue(
    document_id: int, *, owner_id: int | None = None, base_id: int | None = None,
    sessions: sessionmaker[Session] | None = None,
) -> tuple[bool, KnowledgeDocumentTaskStatus]:
    return retry_document(sessions or database_session.SessionLocal, document_id, owner_id, base_id)


# 做什么：在空闲名额内领取并执行一条任务
# 入参：独立会话工厂及是否仅处理视频解析
# 返回：领取到并启动处理时为 True；无任务时为 False
async def run_one(sessions: sessionmaker[Session], video_only: bool) -> bool:
    # ASR 的名额属于当前事件循环，先在这里检查，再把可认领条件传到数据库线程。
    asr_available = video_only and knowledge_channel_video.asr_limiter.available_tokens > 0
    claim_next = partial(claim_batch, sessions, 1, video_only=video_only, asr_available=asr_available)
    claims = await to_thread.run_sync(claim_next)
    if not claims:
        return False
    await execute_task(sessions, claims[0])
    return True


# 做什么：为视频解析保留一个消费者，其余处理其他任务
# 入参：无，读取每进程文档并发配置
# 返回：每个消费者是否只处理视频
def video_slots() -> tuple[bool, ...]:
    # 新手注意：就像给长视频单设一个窗口，其它文件不会排在视频窗口后面。
    return (True,) + (False,) * (get_settings().document_parse_concurrency - 1)


# 做什么：逐批完成本轮到期恢复与过期排队检查
# 入参：独立会话工厂
# 返回：恢复和标记超时的数量；数据库错误由调用者处理
def recover_tasks(sessions: sessionmaker[Session]) -> int:
    changed = recover_batch(sessions)
    total = changed
    while changed == DOCUMENT_TASK_SCAN_LIMIT:
        changed = recover_batch(sessions)
        total += changed
    return total


# 做什么：连续执行任务直到没有当前可领的工作，供受控验证和维护使用
# 入参：可选的隔离会话工厂，默认进程数据库
# 返回：本轮处理的任务数量；认领数据库错误原样抛出
async def drain(sessions: sessionmaker[Session] | None = None) -> int:
    sessions = sessions or database_session.SessionLocal
    await to_thread.run_sync(recover_tasks, sessions)
    async with asyncio.TaskGroup() as group:
        workers = [group.create_task(drain_tasks(sessions, video_only)) for video_only in video_slots()]
    return sum(worker.result() for worker in workers)


# 做什么：执行同一类别中当前可认领的所有任务
# 入参：独立会话工厂及是否仅处理视频解析
# 返回：已处理的任务数
async def drain_tasks(sessions: sessionmaker[Session], video_only: bool) -> int:
    handled = 0
    while await run_one(sessions, video_only):
        handled += 1
    return handled


# 做什么：每发现空闲名额就继续处理，自然等待时才暂停轮询
# 入参：独立会话工厂及是否仅处理视频解析
# 返回：持续到应用关闭，数据库故障记录后重试
async def consume_tasks(sessions: sessionmaker[Session], video_only: bool) -> None:
    while True:
        try:
            if await run_one(sessions, video_only):
                continue
        except SQLAlchemyError:
            logger.exception("文档后台任务数据库操作失败，下一轮重试")
        await asyncio.sleep(DOCUMENT_TASK_POLL_SECONDS)


# 做什么：定期恢复过期任务，并按独立周期释放失效原件
# 入参：独立会话工厂
# 返回：持续到应用关闭，数据库暂时不可用时记录并重试
async def maintain_tasks(sessions: sessionmaker[Session]) -> None:
    next_upload_scan = monotonic() + DOCUMENT_ORPHAN_SCAN_SECONDS
    while True:
        await asyncio.sleep(DOCUMENT_TASK_POLL_SECONDS)
        try:
            await to_thread.run_sync(recover_tasks, sessions)
        except SQLAlchemyError:
            logger.exception("文档后台任务恢复扫描失败，下一轮重试")
        if monotonic() >= next_upload_scan:
            await scan_uploads(sessions)
            next_upload_scan = monotonic() + DOCUMENT_ORPHAN_SCAN_SECONDS


# 做什么：执行一次原件扫描，隔离可预期的磁盘和数据库故障
# 入参：独立会话工厂
# 返回：无；清理失败记日志，后续周期继续
async def scan_uploads(sessions: sessionmaker[Session]) -> None:
    try:
        await to_thread.run_sync(clean_orphan_uploads, sessions)
    except (OSError, SQLAlchemyError):
        logger.exception("文档上传原件扫描失败")


# 做什么：先恢复和清理，再启动进程内的消费者及状态维护
# 入参：应用进程的独立会话工厂
# 返回：持续到被 lifespan 取消；初次扫描失败不中断应用启动
async def run_worker(sessions: sessionmaker[Session]) -> None:
    try:
        recovered = await to_thread.run_sync(recover_tasks, sessions)
        logger.info("文档任务启动扫描完成 | updated_documents=%s", recovered)
    except SQLAlchemyError:
        logger.exception("文档任务启动扫描失败")
    await scan_uploads(sessions)
    async with asyncio.TaskGroup() as group:
        group.create_task(maintain_tasks(sessions))
        for video_only in video_slots():
            group.create_task(consume_tasks(sessions, video_only))


# 做什么：将后台执行器绑定在应用进程内，关闭时取消本轮工作
# 入参：应用当前的同步会话工厂
# 返回：异步上下文管理器；中断任务由其他进程或重启后恢复
@asynccontextmanager
async def worker_lifespan(sessions: sessionmaker[Session] | None = None) -> AsyncIterator[None]:
    worker = asyncio.create_task(run_worker(sessions or database_session.SessionLocal), name=DOCUMENT_WORKER_NAME)
    try:
        yield
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
