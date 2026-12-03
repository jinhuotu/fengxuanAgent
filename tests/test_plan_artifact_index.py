"""验证成果索引的写入、重建和清理。"""
from unittest.mock import Mock
from uuid import uuid4

from sqlalchemy import select

from app.core.chat import MessageRole, MessageStatus
from app.models.chat import ChatMessage, ChatSession
from app.models.plan import IS_DELETED, PlanArtifact, PlanArtifactChunk
from app.rag import artifact_retrieval, vector_index
from app.schemas.plan import ArtifactFromMessage, ArtifactUpdate
from app.services import plan_artifacts
from app.services.plan_artifact_index import index_artifact
from tests.chat_support import file_chat_sessions
from tests.test_plan_artifact_search import (
    ARTIFACT_CONTENT, ARTIFACT_TITLE, OWNER_ID, PLAN_ID, QUESTION, fake_vectors, read_chunks, return_artifact_hit, save_artifact,
)


# 做什么：为同一成果连续重建，核对有序原文区间及点载荷
# 入参：隔离库和假的向量客户端
# 返回：无；幂等、偏移或独立集合不符时报错
def test_index_is_idempotent_with_exact_offsets(file_chat_sessions, fake_vectors):
    content = ("升温平稳，记录时间。\r\n\r\n" * 140).rstrip()
    artifact = save_artifact(file_chat_sessions, content)
    first = read_chunks(file_chat_sessions, artifact.id)
    with file_chat_sessions() as db_session:
        assert index_artifact(db_session, artifact, client=fake_vectors) == len(first) > 1
    second = read_chunks(file_chat_sessions, artifact.id)
    assert len(second) == len(first)
    assert [chunk.chunk_index for chunk in second] == list(range(len(second)))
    assert [chunk.content for chunk in second] == [chunk.content for chunk in first]
    for chunk in second:
        assert chunk.content == content[chunk.char_start:chunk.char_end]
        assert chunk.heading_path.startswith(ARTIFACT_TITLE + " · 第")
    upsert = fake_vectors.upsert.call_args
    assert upsert.args == ("isolated_docs_artifacts",)
    assert upsert.kwargs["points"][0].payload == {
        "owner_id": OWNER_ID, "artifact_id": artifact.id, "chunk_id": second[0].id, "chunk_index": 0,
    }


# 做什么：确保标题或正文变更才替换成果切片
# 入参：隔离库和假的向量客户端
# 返回：无；旧行残留、编号复用或无关改动触发重建时报错
def test_content_and_title_updates_rebuild_chunks(file_chat_sessions, fake_vectors):
    artifact = save_artifact(file_chat_sessions, "原来的长正文。" * 250)
    old_chunks = read_chunks(file_chat_sessions, artifact.id)
    assert len(old_chunks) > 1
    with file_chat_sessions() as db_session:
        plan_artifacts.update_artifact(db_session, OWNER_ID, artifact.id, ArtifactUpdate(format=2))
    assert [chunk.id for chunk in read_chunks(file_chat_sessions, artifact.id)] == [chunk.id for chunk in old_chunks]
    with file_chat_sessions() as db_session:
        plan_artifacts.update_artifact(db_session, OWNER_ID, artifact.id, ArtifactUpdate(content="短正文。"))
    (current,) = read_chunks(file_chat_sessions, artifact.id)
    assert current.content == "短正文。"
    assert current.id not in {chunk.id for chunk in old_chunks}
    assert fake_vectors.delete.call_args.kwargs["points_selector"].points == [chunk.id for chunk in old_chunks]
    with file_chat_sessions() as db_session:
        plan_artifacts.update_artifact(db_session, OWNER_ID, artifact.id, ArtifactUpdate(title="新标题"))
    (renamed,) = read_chunks(file_chat_sessions, artifact.id)
    assert renamed.heading_path == "新标题 · 第1段"
    assert renamed.id != current.id


# 做什么：确认删除成果后软删切片并按成果号清理向量
# 入参：隔离库和假的向量客户端
# 返回：无；切片、Qdrant 过滤器或陈旧命中不符时失败
def test_delete_soft_deletes_chunks_and_clears_vectors(file_chat_sessions, fake_vectors):
    artifact = save_artifact(file_chat_sessions)
    (chunk,) = read_chunks(file_chat_sessions, artifact.id)
    return_artifact_hit(fake_vectors, chunk.id)
    with file_chat_sessions() as db_session:
        plan_artifacts.delete_artifact(db_session, OWNER_ID, artifact.id)
        assert artifact_retrieval.search_artifacts(db_session, OWNER_ID, PLAN_ID, QUESTION, 5) == []
    assert read_chunks(file_chat_sessions, artifact.id)[0].is_deleted == IS_DELETED
    deletion = fake_vectors.delete.call_args
    assert deletion.args == ("isolated_docs_artifacts",)
    condition = deletion.kwargs["points_selector"].filter.must[0]
    assert (condition.key, condition.match.value) == ("artifact_id", artifact.id)


# 做什么：模拟成果删除发生在向量写入进行时
# 入参：隔离库和假的向量客户端
# 返回：无；迟到的写入没有被按切片编号清理时失败
def test_index_cleans_vectors_written_after_artifact_deletion(file_chat_sessions, fake_vectors):
    # 做什么：在向量写入结束前用另一个事务删除成果
    # 入参：集合名、即将写入的点和等待选项
    # 返回：无；按照正常删除入口退役成果
    def delete_before_upsert_finishes(collection_name, *, points, wait):
        artifact_id = points[0].payload["artifact_id"]
        with file_chat_sessions() as db_session:
            plan_artifacts.delete_artifact(db_session, OWNER_ID, artifact_id)

    fake_vectors.upsert.side_effect = delete_before_upsert_finishes
    artifact = save_artifact(file_chat_sessions)
    (chunk,) = read_chunks(file_chat_sessions, artifact.id)
    assert chunk.is_deleted == IS_DELETED
    assert fake_vectors.delete.call_count == 2
    assert fake_vectors.delete.call_args.kwargs["points_selector"].points == [chunk.id]


# 做什么：确认向量化时成果和切片事务已提交，向量故障保留成果
# 入参：隔离库、假的向量客户端和模拟故障工具
# 返回：无；向量调用时数据不可见或保存请求失败时断言失败
def test_vector_failure_keeps_committed_artifact(file_chat_sessions, fake_vectors, monkeypatch):
    committed = []

    # 做什么：从另一连接检查提交状态后模拟嵌入故障
    # 入参：传给模型的切片正文
    # 返回：总是抛出模拟故障
    def fail_after_commit(contents):
        assert contents
        with file_chat_sessions() as reader:
            title = reader.scalar(select(PlanArtifact.title))
            content = reader.scalar(select(PlanArtifactChunk.content))
            committed.append((title, content))
        raise RuntimeError("嵌入故障")

    failure = Mock(side_effect=fail_after_commit)
    monkeypatch.setattr(vector_index, "embed_passages", failure)
    artifact = save_artifact(file_chat_sessions)
    failure.assert_called_once_with([ARTIFACT_CONTENT])
    assert committed == [(ARTIFACT_TITLE, ARTIFACT_CONTENT)]
    assert read_chunks(file_chat_sessions, artifact.id)[0].content == ARTIFACT_CONTENT
    fake_vectors.upsert.assert_not_called()


# 做什么：从已完成的回答保存成果并检查切片可回到原文
# 入参：隔离库和假的向量客户端
# 返回：无；来源映射或检索切片缺失时失败
def test_artifact_from_message_indexes_answer(file_chat_sessions, fake_vectors):
    with file_chat_sessions.begin() as db_session:
        db_session.add(ChatSession(id=1, user_id=OWNER_ID))
        db_session.add(ChatMessage(
            id=1, session_id=1, request_id=str(uuid4()), role=MessageRole.ASSISTANT,
            status=MessageStatus.COMPLETED, content=ARTIFACT_CONTENT,
        ))
    with file_chat_sessions() as db_session:
        artifact = plan_artifacts.create_artifact_from_message(db_session, OWNER_ID, ArtifactFromMessage(
            session_id=1, message_id=1,
        ))
    (chunk,) = read_chunks(file_chat_sessions, artifact.id)
    assert chunk.content == ARTIFACT_CONTENT
    fake_vectors.upsert.assert_called_once()
