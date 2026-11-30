"""独立数据库验证后台文档状态、认领和启动清理。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from functools import partial
from os import utime
from threading import Barrier
from time import time

from anyio import Event, fail_after, run
import pytest
from sqlalchemy import URL, create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.core.errors import KnowledgeDocumentRetryError, KnowledgeUploadContentError
from app.core.knowledge import (
    DOCUMENT_FAILURE_REASON_LENGTH, DOCUMENT_ORPHAN_FILE_SECONDS, DOCUMENT_TASK_CLAIM_SECONDS,
    DOCUMENT_TASK_MAX_ATTEMPTS, DocumentSource, DocumentStatus,
)
from app.db.base import Base
from app.models.knowledge import KnowledgeBase, KnowledgeChunk, KnowledgeDocument
from app.services import document_task_runner, document_task_store, document_tasks
from app.services.document_task_store import INTERRUPTED_REASON, QUEUE_TIMEOUT_REASON, task_time
from app.services.document_upload_files import document_source_path
from app.services.knowledge_channel_common import ParsedFile

OWNER_ID = 1
BASE_ID = 1
DOCUMENT_ID = 1
ORIGINAL_NAME = "资料.txt"
ORIGINAL_TEXT = "这里是可检索的后台任务正文。"
CHANGED_STATUS_TIMEOUT = 5


# 做什么：为例子准备可并发访问的独立 SQLite 文件和独立原件目录
# 入参：pytest 临时目录与设置替换工具
# 返回：隔离会话工厂；测试结束释放数据库连接
@pytest.fixture
def document_task_sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "document_upload_dir", str(tmp_path / "uploads"))
    engine = create_engine(URL.create("sqlite", database=str(tmp_path / "tasks.sqlite3")))
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions.begin() as db_session:
        db_session.add(KnowledgeBase(id=BASE_ID, owner_id=OWNER_ID, name="后台任务"))
    try:
        yield sessions
    finally:
        engine.dispose()


# 做什么：写入已拥有的文件任务，模拟上传事务已经提交
# 入参：会话工厂、状态、认领时间和已认领次数
# 返回：已存在的持久原件路径
def seed_task(sessions, status=DocumentStatus.PENDING, claimed_at=None, attempt_count=0):
    original = document_source_path(DOCUMENT_ID, OWNER_ID, BASE_ID, ORIGINAL_NAME)
    original.parent.mkdir(parents=True, exist_ok=True)
    original.write_text(ORIGINAL_TEXT, encoding="utf-8")
    with sessions.begin() as db_session:
        db_session.add(KnowledgeDocument(
            id=DOCUMENT_ID, owner_id=OWNER_ID, knowledge_base_id=BASE_ID, title="资料",
            raw_content="", char_count=0, status=status, source_type=DocumentSource.FILE,
            file_name=ORIGINAL_NAME, file_size=original.stat().st_size,
            claimed_at=claimed_at, attempt_count=attempt_count, updated_at=task_time(),
        ))
    return original


# 做什么：从另一个会话观察已经提交的实况
# 入参：独立会话工厂
# 返回：测试文档行的脱离会话快照
def read_task(sessions):
    with sessions() as db_session:
        return db_session.get(KnowledgeDocument, DOCUMENT_ID)


# 做什么：逐阶段从独立会话读取状态
# 入参：文件任务和生产阶段函数的观察包装
# 返回：无；未独立提交某一状态、切片有误或原件残留时失败
def test_drain_exposes_each_committed_status(document_task_sessions, monkeypatch):
    sessions = document_task_sessions
    original = seed_task(sessions)
    observed = [read_task(sessions).status]
    for function in (document_task_runner.begin_chunking, document_task_runner.save_chunks, document_task_runner.run_index_checks):
        monkeypatch.setattr(document_task_runner, function.__name__, partial(observe_stage, observed, function))
    assert run(document_tasks.drain, sessions) == 1
    observed.append(read_task(sessions).status)
    assert observed == [
        DocumentStatus.PENDING, DocumentStatus.PARSING, DocumentStatus.CHUNKING,
        DocumentStatus.INDEXING, DocumentStatus.READY,
    ]
    with sessions() as db_session:
        assert db_session.scalar(select(KnowledgeChunk.content)) == ORIGINAL_TEXT
    assert not original.exists()


# 做什么：用独立读取观察进入阶段前已提交的文档状态
# 入参：收集列表、原调用、会话工厂、认领快照和阶段输入
# 返回：原阶段执行结果；观察失败直接抛错
def observe_stage(observed, callback, sessions, claim, phase_input):
    observed.append(read_task(sessions).status)
    return callback(sessions, claim, phase_input)


# 做什么：确认业务失败持久化，且重试完成后拒绝再次排队
# 入参：待处理任务、模拟会失败一次的解析器
# 返回：无；丢失原件、原因超长或状态不符时失败
def test_failed_task_persists_and_can_retry(document_task_sessions, monkeypatch):
    sessions = document_task_sessions
    original = seed_task(sessions)
    failure_message = "无法读取文件正文" * DOCUMENT_FAILURE_REASON_LENGTH
    with monkeypatch.context() as patch:
        patch.setattr(document_task_runner, "parse_source", partial(fail_parse, failure_message))
        assert run(document_tasks.drain, sessions) == 1
    failed = read_task(sessions)
    assert failed.status == DocumentStatus.FAILED
    assert failed.failure_reason == failure_message[:DOCUMENT_FAILURE_REASON_LENGTH]
    assert original.is_file()
    document_tasks.enqueue(DOCUMENT_ID, sessions=sessions)
    pending = read_task(sessions)
    assert (pending.status, pending.failure_reason, pending.attempt_count) == (DocumentStatus.PENDING, None, 0)
    assert run(document_tasks.drain, sessions) == 1
    assert read_task(sessions).status == DocumentStatus.READY
    with pytest.raises(KnowledgeDocumentRetryError):
        document_tasks.enqueue(DOCUMENT_ID, sessions=sessions)


# 做什么：在解析阶段触发受控业务失败
# 入参：可公开的错误说明、认领和原件
# 返回：始终抛出解析业务异常
async def fail_parse(message, claim, path):
    raise KnowledgeUploadContentError(message)


# 做什么：让两个会话都看到同一条旧快照，再验证只有一个能认领
# 入参：独立 SQLite 会话工厂与会合点
# 返回：无；SQLite 以条件 UPDATE 代替 MySQL SKIP LOCKED，双重认领时失败
def test_sqlite_claim_cas_allows_only_one_session(document_task_sessions, monkeypatch):
    sessions = document_task_sessions
    seed_task(sessions)
    rendezvous = Barrier(2, timeout=CHANGED_STATUS_TIMEOUT)
    original_claim = document_task_store.claim_one
    monkeypatch.setattr(document_task_store, "claim_one", partial(claim_together, rendezvous, original_claim))
    with ThreadPoolExecutor(max_workers=2) as pool:
        candidates = [pool.submit(document_task_store.claim_batch, sessions, 1) for _worker in range(2)]
        assert sorted(len(candidate.result()) for candidate in candidates) == [0, 1]
    claimed = read_task(sessions)
    assert (claimed.status, claimed.attempt_count) == (DocumentStatus.PARSING, 1)


# 做什么：对齐两个会话的选中时机，让它们都拿着同样的候选快照
# 入参：会合点、真实 CAS 写入函数、短事务和候选条件
# 返回：真实认领结果；另一会话没有读到同一文档时失败
def claim_together(rendezvous, callback, db_session, document, now, queue_cutoff):
    rendezvous.wait()
    return callback(db_session, document, now, queue_cutoff)


# 做什么：恢复各个中断阶段，并阻止已达到次数上限的任务继续消耗资源
# 入参：四种未完成状态中认领过期的任务
# 返回：无；重置或失败原因不符时失败
@pytest.mark.parametrize("status", document_task_store.UNFINISHED_STATUSES)
def test_startup_recovers_every_expired_incomplete_status(document_task_sessions, status):
    sessions = document_task_sessions
    expired = task_time() - timedelta(seconds=DOCUMENT_TASK_CLAIM_SECONDS + 1)
    seed_task(sessions, status, expired, DOCUMENT_TASK_MAX_ATTEMPTS - 1)
    assert document_tasks.recover_tasks(sessions) == 1
    recovered = read_task(sessions)
    assert (recovered.status, recovered.claimed_at, recovered.failure_reason) == (DocumentStatus.PENDING, None, None)
    assert recovered.attempt_count == DOCUMENT_TASK_MAX_ATTEMPTS - 1
    with sessions.begin() as db_session:
        exhausted = db_session.get(KnowledgeDocument, DOCUMENT_ID)
        exhausted.claimed_at, exhausted.attempt_count = expired, DOCUMENT_TASK_MAX_ATTEMPTS
    assert document_tasks.recover_tasks(sessions) == 1
    failed = read_task(sessions)
    assert (failed.status, failed.claimed_at, failed.failure_reason) == (DocumentStatus.FAILED, None, INTERRUPTED_REASON)


# 做什么：验证已过期执行者不能覆盖新执行者提交的状态
# 入参：两轮相同文档的不同认领凭据
# 返回：无；旧执行者写入成功或覆盖新认领时失败
def test_recovered_claim_rejects_writes_from_old_worker(document_task_sessions, monkeypatch):
    sessions = document_task_sessions
    seed_task(sessions)
    old_claim, = document_task_store.claim_batch(sessions, 1)
    after_expiry = old_claim.claimed_at + timedelta(seconds=DOCUMENT_TASK_CLAIM_SECONDS + 1)
    monkeypatch.setattr(document_task_store, "task_time", lambda: after_expiry)
    assert document_tasks.recover_tasks(sessions) == 1
    new_claim, = document_task_store.claim_batch(sessions, 1)
    assert new_claim.attempt_count == old_claim.attempt_count + 1
    assert not document_task_runner.begin_chunking(sessions, old_claim, ParsedFile("旧进程结果", []))
    assert not document_task_runner.finish_task(sessions, old_claim, "旧进程失败")
    pending = read_task(sessions)
    assert (pending.status, pending.attempt_count, pending.raw_content) == (DocumentStatus.PARSING, 2, "")


# 做什么：验证等待时间超预算的任务留在数据库并明确显示失败
# 入参：一个超过后台排队预算的待认领文档
# 返回：无；解析被运行或原件被删除时失败
def test_expired_pending_task_fails_without_claim(document_task_sessions):
    sessions = document_task_sessions
    original = seed_task(sessions)
    wait = get_settings().document_video_queue_timeout_seconds
    with sessions.begin() as db_session:
        db_session.get(KnowledgeDocument, DOCUMENT_ID).updated_at = task_time() - timedelta(seconds=wait + 1)
    assert run(document_tasks.drain, sessions) == 0
    failed = read_task(sessions)
    assert (failed.status, failed.attempt_count, failed.failure_reason) == (DocumentStatus.FAILED, 0, QUEUE_TIMEOUT_REASON)
    assert original.is_file()


# 做什么：从真实 lifespan 启动清理，并保留仍能重试的原件
# 入参：两个过期文件，其中一个数据库没有引用
# 返回：无；孤儿残留或失败文档的合法原件丢失时失败
def test_worker_startup_cleans_old_orphan_only(document_task_sessions, monkeypatch):
    sessions = document_task_sessions
    original = seed_task(sessions, DocumentStatus.FAILED)
    orphan = document_source_path(DOCUMENT_ID + 1, OWNER_ID, BASE_ID, ORIGINAL_NAME)
    orphan.write_bytes(b"orphan")
    old = time() - DOCUMENT_ORPHAN_FILE_SECONDS - 1
    for path in (original, orphan):
        utime(path, (old, old))
    run(observe_worker_startup, sessions, monkeypatch)
    assert original.is_file() and not orphan.exists()


# 做什么：用消费者启动事件等待真实恢复和孤儿清理完成
# 入参：隔离会话工厂和消费者替换工具
# 返回：无；超过测试截止时间未完成启动时失败
async def observe_worker_startup(sessions, monkeypatch):
    started = Event()
    monkeypatch.setattr(document_tasks, "consume_tasks", partial(signal_startup, started))
    async with document_tasks.worker_lifespan(sessions):
        with fail_after(CHANGED_STATUS_TIMEOUT):
            await started.wait()


# 做什么：在扫描后的消费入口发出已启动信号
# 入参：启动事件、会话工厂和限流信号量
# 返回：无，交由 lifespan 结束测试
async def signal_startup(started, sessions, capacity):
    started.set()
