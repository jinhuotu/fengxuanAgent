"""验证删除接口和周期扫描释放持久原件。"""
from datetime import timedelta
from functools import partial
from os import utime
from time import time

from anyio import Event, create_task_group, fail_after, from_thread, run
import pytest

from app.core.knowledge import DOCUMENT_ORPHAN_FILE_SECONDS, DocumentSource, DocumentStatus
from app.models.knowledge import KnowledgeDocument
from app.services import document_tasks
from app.services.document_task_store import task_time
from app.services.document_upload_files import clean_orphan_uploads, document_source_path
from tests.test_document_tasks import BASE_ID, CHANGED_STATUS_TIMEOUT, OWNER_ID, document_task_sessions
from tests.test_knowledge import DOCUMENT_URL, document_bases, knowledge_client, knowledge_sessions, owner_headers

SOURCE_NAME = "清理.txt"
FAILED_RETENTION_TEST_DAYS = (6, 8)


# 做什么：通过真实上传登记一个有原件的待处理任务
# 入参：本人客户端和鉴权头
# 返回：文档编号及原件路径；登记失败或文件不在磁盘上时失败
def upload_pending_source(client, headers):
    uploaded = client.post(f"{DOCUMENT_URL}/file", files={"file": (SOURCE_NAME, b"File to remove")}, headers=headers)
    assert uploaded.status_code == 202
    document_id = uploaded.json()["data"]["document_id"]
    original = document_source_path(document_id, OWNER_ID, BASE_ID, SOURCE_NAME)
    assert original.is_file()
    return document_id, original


# 做什么：验证删除单文档或整个库都会显式清理对应原件
# 入参：已登记原件、本人鉴权及要删除的范围
# 返回：无；文件残留或删除失败时失败
@pytest.mark.parametrize("delete_base", [False, True])
def test_delete_removes_retained_originals(knowledge_client, knowledge_sessions, owner_headers, document_bases, delete_base):
    first_id, first_file = upload_pending_source(knowledge_client, owner_headers)
    second_id, second_file = upload_pending_source(knowledge_client, owner_headers)
    delete_url = DOCUMENT_URL.rsplit("/", 1)[0] if delete_base else f"{DOCUMENT_URL}/{first_id}"
    deleted = knowledge_client.delete(delete_url, headers=owner_headers)
    assert deleted.status_code == 200
    assert (not first_file.exists(), not second_file.exists()) == (True, delete_base)
    with knowledge_sessions() as db_session:
        assert db_session.get(KnowledgeDocument, first_id).is_deleted
        assert bool(db_session.get(KnowledgeDocument, second_id).is_deleted) is delete_base


# 做什么：登记一份文件及其明确的失败时间
# 入参：隔离会话工厂、文档编号与经过的天数
# 返回：原件路径，磁盘 mtime 保留为当前时间
def seed_failed_source(sessions, document_id, days):
    original = document_source_path(document_id, OWNER_ID, BASE_ID, SOURCE_NAME)
    original.parent.mkdir(parents=True, exist_ok=True)
    original.write_bytes(b"An original for retry")
    with sessions.begin() as db_session:
        db_session.add(KnowledgeDocument(
            id=document_id, owner_id=OWNER_ID, knowledge_base_id=BASE_ID, title="保留期测试",
            raw_content="", char_count=0, status=DocumentStatus.FAILED, source_type=DocumentSource.FILE,
            file_name=SOURCE_NAME, updated_at=task_time() - timedelta(days=days),
        ))
    return original


# 做什么：验证 FAILED 保留时间由文档更新时间决定
# 入参：一个未过期失败原件和一个已过期但磁盘 mtime 新鲜的原件
# 返回：无；保存过短或用 mtime 覆盖失败原件保留期时失败
def test_failed_originals_expire_by_document_updated_at(document_task_sessions):
    sessions = document_task_sessions
    recent_days, expired_days = FAILED_RETENTION_TEST_DAYS
    recent = seed_failed_source(sessions, 1, recent_days)
    expired = seed_failed_source(sessions, 2, expired_days)
    old_mtime = time() - DOCUMENT_ORPHAN_FILE_SECONDS - 1
    utime(recent, (old_mtime, old_mtime))
    clean_orphan_uploads(sessions)
    assert recent.is_file() and not expired.exists()


# 做什么：等到第一个周期清理真正完成
# 入参：隔离会话及调整扫描间隔的测试替换
# 返回：无；维护循环没有完成一次实际清理时失败
async def observe_periodic_cleanup(sessions, monkeypatch):
    cleaned = Event()
    monkeypatch.setattr(document_tasks, "DOCUMENT_ORPHAN_SCAN_SECONDS", 0)
    monkeypatch.setattr(document_tasks, "clean_orphan_uploads", partial(clean_and_signal, cleaned))
    async with create_task_group() as group:
        group.start_soon(document_tasks.maintain_tasks, sessions)
        with fail_after(CHANGED_STATUS_TIMEOUT):
            await cleaned.wait()
        group.cancel_scope.cancel()


# 做什么：先运行真实原件清理，再通知事件循环
# 入参：完成事件和维护循环提供的隔离会话
# 返回：无；清理异常时由维护循环报告
def clean_and_signal(cleaned, sessions):
    clean_orphan_uploads(sessions)
    from_thread.run_sync(cleaned.set)


# 做什么：确认维护循环能发现启动以后才出现的过期原件
# 入参：隔离会话工厂及可控的清理周期
# 返回：无；若只有启动时执行清理则本用例失败
def test_maintenance_continues_to_clean_uploads(document_task_sessions, monkeypatch):
    expired = seed_failed_source(document_task_sessions, 1, FAILED_RETENTION_TEST_DAYS[1])
    run(observe_periodic_cleanup, document_task_sessions, monkeypatch)
    assert not expired.exists()
