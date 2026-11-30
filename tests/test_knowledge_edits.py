"""本人知识库、文档标题和重试接口的隔离回归。"""
from datetime import datetime

from anyio import run
import pytest
from sqlalchemy import func, select

from app.core.knowledge import CHUNK_HEADING_PATH_LENGTH, DOCUMENT_TITLE_LENGTH, DocumentSource, DocumentStatus, DocumentTaskKind
from app.models.knowledge import IS_NOT_DELETED, KnowledgeBase, KnowledgeChunk, KnowledgeDocument
from app.services import document_tasks
from app.services.document_upload_files import document_source_path
from tests.test_knowledge import (
    DOCUMENT_URL, KNOWLEDGE_BASE_URL, OTHER_BASE_ID, OWNER_BASE_ID, OWNER_ID,
    document_bases, knowledge_client, knowledge_sessions, owner_headers,
)

BASE_URL = f"{KNOWLEDGE_BASE_URL}/{OWNER_BASE_ID}"
OLD_TITLE = "旧标题"
NEW_TITLE = "新标题"
BODY = "第一段正文与原文偏移保持一致。"
ORIGINAL_FILENAME = "原件.txt"
ORIGINAL_BODY = "磁盘原件应优先于上一次保留的正文。"
INTERNAL_HEADINGS = ("内部章节一", "内部章节一 > 内部章节二")


# 做什么：通过既有同步接口创建包含标题前缀的文档
# 入参：隔离客户端及鉴权头
# 返回：持久文档编号；原上传路径异常时断言失败
def create_document(client, headers):
    created = client.post(DOCUMENT_URL, json={"title": OLD_TITLE, "content": BODY}, headers=headers)
    assert created.status_code == 200
    return created.json()["data"]["id"]


# 做什么：读取文档所属切片的编号、标题、正文和原文偏移
# 入参：隔离会话及文档编号
# 返回：可比较的数据快照，按切片编号排序
def read_chunks(sessions, document_id):
    with sessions() as db_session:
        statement = select(
            KnowledgeChunk.id, KnowledgeChunk.heading_path, KnowledgeChunk.content,
            KnowledgeChunk.char_start, KnowledgeChunk.char_end,
        ).where(KnowledgeChunk.document_id == document_id, KnowledgeChunk.is_deleted == IS_NOT_DELETED)
        return db_session.execute(statement.order_by(KnowledgeChunk.id)).all()


# 做什么：核查库名去空白、说明置空、更新时刻及完整返回
# 入参：含一篇文档的本人知识库
# 返回：无；文档、切片或响应字段不符合预期时失败
def test_patch_base_updates_metadata_only(knowledge_client, knowledge_sessions, owner_headers, document_bases):
    document_id = create_document(knowledge_client, owner_headers)
    chunks_before = read_chunks(knowledge_sessions, document_id)
    old_time = datetime(2020, 1, 1)
    with knowledge_sessions.begin() as db_session:
        knowledge_base = db_session.get(KnowledgeBase, OWNER_BASE_ID)
        knowledge_base.description = "原说明"
        knowledge_base.updated_at = old_time
    edited = knowledge_client.patch(BASE_URL, json={"name": "  新库名  ", "description": " \n "}, headers=owner_headers)
    assert edited.status_code == 200
    item = edited.json()["data"]
    assert set(item) == {"id", "name", "description", "created_at", "document_count"}
    assert (item["id"], item["name"], item["description"], item["document_count"]) == (OWNER_BASE_ID, "新库名", None, 1)
    with knowledge_sessions() as db_session:
        assert db_session.get(KnowledgeBase, OWNER_BASE_ID).updated_at > old_time
        assert db_session.scalar(select(func.count()).select_from(KnowledgeDocument)) == 1
    assert read_chunks(knowledge_sessions, document_id) == chunks_before


# 做什么：验证库名和说明的空值、长度及至少一项限制
# 入参：不同形式的非法 PATCH 请求体
# 返回：无；非法字段未被 Pydantic 拒绝时失败
@pytest.mark.parametrize("payload", [{}, {"name": " \t "}, {"name": "库" * 51}, {"name": None}, {"description": "说" * 201}])
def test_patch_base_validates_fields(knowledge_client, owner_headers, document_bases, payload):
    edited = knowledge_client.patch(BASE_URL, json=payload, headers=owner_headers)
    assert (edited.status_code, edited.json()["code"]) == (422, 1000)


# 做什么：验证只改说明时保留库名，且他人的库不可修改
# 入参：本人和其他用户的知识库
# 返回：无；名称改变、说明未清空或归属绕过时失败
def test_patch_base_preserves_omitted_fields_and_checks_owner(knowledge_client, owner_headers, document_bases):
    named = knowledge_client.patch(BASE_URL, json={"name": "原库名"}, headers=owner_headers)
    assert named.status_code == 200
    described = knowledge_client.patch(BASE_URL, json={"description": f"  {'说' * 200}  "}, headers=owner_headers)
    assert described.status_code == 200
    assert described.json()["data"]["description"] == "说" * 200
    cleared = knowledge_client.patch(BASE_URL, json={"description": None}, headers=owner_headers)
    assert cleared.status_code == 200
    assert (cleared.json()["data"]["name"], cleared.json()["data"]["description"]) == ("原库名", None)
    denied = knowledge_client.patch(f"{KNOWLEDGE_BASE_URL}/{OTHER_BASE_ID}", json={"name": "新库名"}, headers=owner_headers)
    assert (denied.status_code, denied.json()["code"]) == (404, 4001)


# 做什么：检查安全替换标题前缀会保留切片编号、正文和偏移
# 入参：以旧标题为切片前缀的 READY 文档
# 返回：无；内容、编号或偏移改变时失败
def test_patch_ready_title_keeps_existing_chunk_ids(knowledge_client, knowledge_sessions, owner_headers, document_bases):
    document_id = create_document(knowledge_client, owner_headers)
    earlier, = read_chunks(knowledge_sessions, document_id)
    edited = knowledge_client.patch(f"{DOCUMENT_URL}/{document_id}", json={"title": f" {NEW_TITLE} "}, headers=owner_headers)
    assert edited.status_code == 200
    item = edited.json()["data"]
    assert (item["id"], item["title"], item["status"]) == (document_id, NEW_TITLE, DocumentStatus.READY)
    renamed, = read_chunks(knowledge_sessions, document_id)
    assert renamed.heading_path == f"{NEW_TITLE} > 第1段"
    assert (renamed.id, renamed.content, renamed.char_start, renamed.char_end) == (
        earlier.id, earlier.content, earlier.char_start, earlier.char_end,
    )


# 做什么：核对标题必须提交且去除空白后长度合法
# 入参：缺少标题、全空白或超长的请求体
# 返回：无；在文档存在性检查前没有拒绝非法参数时失败
@pytest.mark.parametrize("payload", [{}, {"title": "  "}, {"title": "题" * (DOCUMENT_TITLE_LENGTH + 1)}])
def test_patch_document_validates_title(knowledge_client, owner_headers, document_bases, payload):
    edited = knowledge_client.patch(f"{DOCUMENT_URL}/1", json=payload, headers=owner_headers)
    assert (edited.status_code, edited.json()["code"]) == (422, 1000)


# 做什么：给一个已就绪切片写入用于验证的路径
# 入参：隔离会话、目标文档和测试标题路径
# 返回：无；写入时的数据库错误直接抛出
def seed_heading_path(sessions, document_id, heading_path):
    with sessions.begin() as db_session:
        chunk = db_session.scalar(select(KnowledgeChunk).where(KnowledgeChunk.document_id == document_id))
        chunk.heading_path = heading_path


# 做什么：模拟文件通道写入两个按章节划分的切片，保留正文和偏移
# 入参：隔离会话、已有文档及两段章节路径
# 返回：初始任务类型；写入失败时由数据库报错
def seed_file_headings(sessions, document_id, first_heading, second_heading):
    with sessions.begin() as db_session:
        document = db_session.get(KnowledgeDocument, document_id)
        document.source_type = DocumentSource.FILE
        document.file_name = "fx_origin.md"
        initial_kind = document.task_kind
        first = db_session.scalar(select(KnowledgeChunk).where(KnowledgeChunk.document_id == document_id))
        split_at = len(document.raw_content) // 2
        first.heading_path = first_heading
        first.content = document.raw_content[:split_at]
        first.char_end = split_at
        db_session.add(KnowledgeChunk(
            document_id=document_id, owner_id=document.owner_id, knowledge_base_id=document.knowledge_base_id,
            chunk_index=first.chunk_index + 1, heading_path=second_heading, content=document.raw_content[split_at:],
            char_start=split_at, char_end=len(document.raw_content),
        ))
    return initial_kind


# 做什么：验证改名保留文件通道产生的两个内部章节和原切片
# 入参：模拟 Markdown 章节结构的 READY 文档
# 返回：无；发生重切、切片变更或缺少保留日志时失败
def test_patch_file_title_keeps_internal_headings_without_rechunk(
    knowledge_client, knowledge_sessions, owner_headers, document_bases, caplog,
):
    document_id = create_document(knowledge_client, owner_headers)
    initial_kind = seed_file_headings(knowledge_sessions, document_id, INTERNAL_HEADINGS[0], INTERNAL_HEADINGS[1])
    earlier = read_chunks(knowledge_sessions, document_id)
    assert tuple(chunk.heading_path for chunk in earlier) == INTERNAL_HEADINGS
    with caplog.at_level("INFO", logger="app.services.knowledge_document_edits"):
        edited = knowledge_client.patch(f"{DOCUMENT_URL}/{document_id}", json={"title": NEW_TITLE}, headers=owner_headers)
    assert edited.status_code == 200
    item = edited.json()["data"]
    assert (item["id"], item["title"], item["status"]) == (document_id, NEW_TITLE, DocumentStatus.READY)
    with knowledge_sessions() as db_session:
        assert db_session.get(KnowledgeDocument, document_id).task_kind == initial_kind
    assert f"切片标题未引用文档标题，跳过重切 | document_id={document_id} | chunk_count=2" in caplog.text
    assert run(document_tasks.drain, knowledge_sessions) == 0
    assert read_chunks(knowledge_sessions, document_id) == earlier


# 做什么：确认部分章节引用旧标题时不发生部分写入，继续整篇重切
# 入参：包含一段旧标题路径和一段独立章节路径的 READY 文档
# 返回：无；没有正确入队或重切产物不一致时失败
def test_patch_title_rechunks_when_only_some_headings_reference_old_title(
    knowledge_client, knowledge_sessions, owner_headers, document_bases,
):
    document_id = create_document(knowledge_client, owner_headers)
    seed_file_headings(knowledge_sessions, document_id, f"{OLD_TITLE} > 甲", "章节乙")
    earlier = read_chunks(knowledge_sessions, document_id)
    edited = knowledge_client.patch(f"{DOCUMENT_URL}/{document_id}", json={"title": NEW_TITLE}, headers=owner_headers)
    assert edited.status_code == 200
    assert edited.json()["data"]["status"] == DocumentStatus.PENDING
    with knowledge_sessions() as db_session:
        assert db_session.get(KnowledgeDocument, document_id).task_kind == DocumentTaskKind.RECHUNK
    assert read_chunks(knowledge_sessions, document_id) == earlier
    assert run(document_tasks.drain, knowledge_sessions) == 1
    with knowledge_sessions() as db_session:
        assert db_session.get(KnowledgeDocument, document_id).status == DocumentStatus.READY
    chunk, = read_chunks(knowledge_sessions, document_id)
    assert (chunk.heading_path, chunk.content) == (f"{NEW_TITLE} > 第1段", BODY)


# 做什么：检查与旧标题相似但缺少层级分隔符的章节路径不受改名影响
# 入参：一个以旧标题开头的独立章节路径
# 返回：无；路径被替换或进入重切队列时失败
def test_patch_title_keeps_similar_heading_without_separator(
    knowledge_client, knowledge_sessions, owner_headers, document_bases,
):
    document_id = create_document(knowledge_client, owner_headers)
    heading = f"{OLD_TITLE}的另一个章节"
    seed_heading_path(knowledge_sessions, document_id, heading)
    edited = knowledge_client.patch(f"{DOCUMENT_URL}/{document_id}", json={"title": NEW_TITLE}, headers=owner_headers)
    assert edited.status_code == 200
    assert edited.json()["data"]["status"] == DocumentStatus.READY
    assert run(document_tasks.drain, knowledge_sessions) == 0
    chunk, = read_chunks(knowledge_sessions, document_id)
    assert chunk.heading_path == heading


# 做什么：核对无法直接替换的标题会重新切分并沿用文档编号
# 入参：替换后路径超长的 READY 文档
# 返回：无；入队状态、任务类型或切分结果不合法时失败
@pytest.mark.parametrize(("heading_path", "title"), [
    (f"{OLD_TITLE} > ".ljust(CHUNK_HEADING_PATH_LENGTH, "节"), "新" * DOCUMENT_TITLE_LENGTH),
])
def test_patch_title_rechunks_when_heading_replacement_is_unsafe(
    knowledge_client, knowledge_sessions, owner_headers, document_bases, caplog, heading_path, title,
):
    document_id = create_document(knowledge_client, owner_headers)
    seed_heading_path(knowledge_sessions, document_id, heading_path)
    with caplog.at_level("INFO", logger="app.services.knowledge_document_edits"):
        edited = knowledge_client.patch(f"{DOCUMENT_URL}/{document_id}", json={"title": title}, headers=owner_headers)
    assert edited.status_code == 200
    assert (edited.json()["data"]["id"], edited.json()["data"]["status"]) == (document_id, DocumentStatus.PENDING)
    assert f"document_id={document_id} | 原因=切片标题无法安全替换" in caplog.text
    with knowledge_sessions() as db_session:
        assert db_session.get(KnowledgeDocument, document_id).task_kind == DocumentTaskKind.RECHUNK
    assert run(document_tasks.drain, knowledge_sessions) == 1
    with knowledge_sessions() as db_session:
        assert db_session.get(KnowledgeDocument, document_id).status == DocumentStatus.READY
    chunk, = read_chunks(knowledge_sessions, document_id)
    assert (chunk.heading_path, chunk.content) == (f"{title} > 第1段", BODY)


# 做什么：设置当前处理状态，用于接口状态守卫测试
# 入参：隔离会话、文档编号和测试状态
# 返回：无；初始化失败直接抛出
def set_document_state(sessions, document_id, status, body=BODY):
    with sessions.begin() as db_session:
        document = db_session.get(KnowledgeDocument, document_id)
        document.status = status
        document.failure_reason = "原失败原因" if status == DocumentStatus.FAILED else None
        document.attempt_count = 2
        document.raw_content = body


# 做什么：验证处理中状态均不能改标题
# 入参：四种处理中状态之一
# 返回：无；允许写入或冲突契约不符时失败
@pytest.mark.parametrize("status", [
    DocumentStatus.PENDING, DocumentStatus.PARSING, DocumentStatus.CHUNKING, DocumentStatus.INDEXING,
])
def test_patch_document_title_rejects_busy_states(knowledge_client, knowledge_sessions, owner_headers, document_bases, status):
    document_id = create_document(knowledge_client, owner_headers)
    set_document_state(knowledge_sessions, document_id, status)
    edited = knowledge_client.patch(f"{DOCUMENT_URL}/{document_id}", json={"title": NEW_TITLE}, headers=owner_headers)
    assert (edited.status_code, edited.json()["code"], edited.json()["message"]) == (409, 4013, "文档正在处理中，请稍后再改")
    with knowledge_sessions() as db_session:
        assert db_session.get(KnowledgeDocument, document_id).title == OLD_TITLE


# 做什么：确认失败文档可先改标题，原件缺失时用原文重切并去重重试
# 入参：只保留原文的 FAILED 文档
# 返回：无；重复入队或无法进入 READY 时失败
def test_retry_uses_raw_content_and_is_idempotent(knowledge_client, knowledge_sessions, owner_headers, document_bases):
    document_id = create_document(knowledge_client, owner_headers)
    set_document_state(knowledge_sessions, document_id, DocumentStatus.FAILED)
    document_url = f"{DOCUMENT_URL}/{document_id}"
    edited = knowledge_client.patch(document_url, json={"title": NEW_TITLE}, headers=owner_headers)
    assert edited.status_code == 200 and edited.json()["data"]["status"] == DocumentStatus.FAILED
    retry_url = f"{document_url}/retry"
    queued = knowledge_client.post(retry_url, headers=owner_headers)
    assert queued.status_code == 202
    repeated = knowledge_client.post(retry_url, headers=owner_headers)
    assert repeated.status_code == 200 and repeated.json() == queued.json()
    with knowledge_sessions() as db_session:
        document = db_session.get(KnowledgeDocument, document_id)
        assert (document.task_kind, document.attempt_count, document.failure_reason) == (DocumentTaskKind.RECHUNK, 0, None)
    assert run(document_tasks.drain, knowledge_sessions) == 1
    polled = knowledge_client.get(f"{document_url}/status", headers=owner_headers)
    assert (polled.json()["data"]["status"], polled.json()["data"]["failure_reason"]) == (DocumentStatus.READY, None)
    assert read_chunks(knowledge_sessions, document_id)[0].heading_path == f"{NEW_TITLE} > 第1段"


# 做什么：验证无可用来源不能重试，就绪文档返回统一冲突
# 入参：已就绪文档及移除其可用正文后的测试状态
# 返回：无；重试影响原状态或冲突返回错误时失败
def test_retry_rejects_ready_or_missing_source(knowledge_client, knowledge_sessions, owner_headers, document_bases):
    document_id = create_document(knowledge_client, owner_headers)
    retry_url = f"{DOCUMENT_URL}/{document_id}/retry"
    conflict = knowledge_client.post(retry_url, headers=owner_headers)
    assert (conflict.status_code, conflict.json()["code"], conflict.json()["message"]) == (
        409, 4013, "文档正在处理中，请稍后再试",
    )
    set_document_state(knowledge_sessions, document_id, DocumentStatus.FAILED, " \n ")
    unavailable = knowledge_client.post(retry_url, headers=owner_headers)
    assert (unavailable.status_code, unavailable.json()["code"], unavailable.json()["message"]) == (
        409, 4014, "原文件已清理，请重新上传",
    )


# 做什么：确认并存原件与原文时忽略上次任务种类，优先全量解析原件
# 入参：已有原文的 FAILED 文档和可读取的磁盘原件
# 返回：无；未选原件、丢失文档编号或原件清理失败时断言失败
def test_retry_prefers_retained_file_over_raw_content(knowledge_client, knowledge_sessions, owner_headers, document_bases):
    document_id = create_document(knowledge_client, owner_headers)
    set_document_state(knowledge_sessions, document_id, DocumentStatus.FAILED)
    original = document_source_path(document_id, OWNER_ID, OWNER_BASE_ID, ORIGINAL_FILENAME)
    original.parent.mkdir(parents=True, exist_ok=True)
    original.write_text(ORIGINAL_BODY, encoding="utf-8")
    with knowledge_sessions.begin() as db_session:
        document = db_session.get(KnowledgeDocument, document_id)
        document.source_type = DocumentSource.FILE
        document.file_name = ORIGINAL_FILENAME
        document.task_kind = DocumentTaskKind.RECHUNK
    retry = knowledge_client.post(f"{DOCUMENT_URL}/{document_id}/retry", headers=owner_headers)
    assert retry.status_code == 202
    with knowledge_sessions() as db_session:
        assert db_session.get(KnowledgeDocument, document_id).task_kind == DocumentTaskKind.PARSE_FILE
    assert run(document_tasks.drain, knowledge_sessions) == 1
    with knowledge_sessions() as db_session:
        document = db_session.get(KnowledgeDocument, document_id)
        assert (document.status, document.raw_content, document.failure_reason) == (DocumentStatus.READY, ORIGINAL_BODY, None)
    assert not original.exists()
