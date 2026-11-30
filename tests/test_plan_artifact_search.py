"""用真实 SQLite 切片表和替身 Qdrant 验证成果检索链路。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.chat import MessageRole, MessageStatus, ReferenceSource
from app.core.config import get_settings
from app.core.security import create_access_token
from app.db import session as database_session
from app.llm import client as model_client
from app.main import app
from app.models.chat import ChatMessage, ChatSession
from app.models.knowledge import KnowledgeBase
from app.models.plan import IS_DELETED, PlanArtifact, PlanArtifactChunk
from app.rag import artifact_index, artifact_retrieval, context, retrieval, vector_index
from app.rag.vector_index import VectorHit
from app.schemas.plan import ArtifactCreate, ArtifactFromMessage, ArtifactUpdate
from app.services import chat_stream, plan_artifacts
from app.services.plan_artifact_index import index_artifact
from tests.chat_support import event_items, file_chat_sessions

OWNER_ID = 1
OTHER_ID = 2
DOCUMENT_BASE_ID = 31
QUESTION = "青铜工艺如何控制温度？"
ARTIFACT_TITLE = "青铜调温记录"
ARTIFACT_CONTENT = "青铜退火时按工艺记录逐段控制升温。"
DOCUMENT_HIT = {
    "chunk_id": 1, "document_id": 4, "heading_path": "工艺文档 > 第1段",
    "content": "按炉温记录调整。", "char_start": 0, "char_end": 8, "score": 0.9,
}


# 做什么：启用隔离配置并提供可检查调用的 Qdrant 替身
# 入参：pytest 配置替换工具
# 返回：预设集合存在的客户端，查询、向量化都在本进程模拟
@pytest.fixture
def fake_vectors(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "vector_enabled", True)
    monkeypatch.setattr(settings, "vector_retrieval_mode", "keyword")
    monkeypatch.setattr(settings, "qdrant_collection", "isolated_docs")
    client = Mock()
    client.collection_exists.return_value = True
    client.query_points.return_value = SimpleNamespace(points=[])
    monkeypatch.setattr(vector_index, "get_client", lambda: client)
    monkeypatch.setattr(vector_index, "embed_passages", lambda texts: [[1.0] for text in texts])
    monkeypatch.setattr(vector_index, "embed_query", lambda question: [1.0])
    return client


# 做什么：通过正常服务入口保存成果
# 入参：隔离会话工厂与可选正文和用户
# 返回：保存后的成果详情
def save_artifact(sessions, content=ARTIFACT_CONTENT, owner_id=OWNER_ID):
    with sessions() as db_session:
        return plan_artifacts.create_artifact(db_session, owner_id, ArtifactCreate(title=ARTIFACT_TITLE, content=content))


# 做什么：读取成果的全部切片，包括已软删切片
# 入参：隔离会话工厂与成果编号
# 返回：按段落顺序排列的切片行
def read_chunks(sessions, artifact_id):
    with sessions() as db_session:
        statement = select(PlanArtifactChunk).where(PlanArtifactChunk.artifact_id == artifact_id)
        return list(db_session.scalars(statement.order_by(PlanArtifactChunk.chunk_index)))


# 做什么：构造查询会命中的向量替身
# 入参：假 Qdrant 客户端与切片号
# 返回：无；为该切片配置高相似分
def return_artifact_hit(client, chunk_id):
    client.query_points.return_value = SimpleNamespace(points=[SimpleNamespace(id=chunk_id, score=0.95)])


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
        assert artifact_retrieval.search_artifacts(db_session, OWNER_ID, QUESTION, 5) == []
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


# 做什么：检查向量候选的归属、分数过滤、排序和上限
# 入参：隔离库、假的向量客户端和替换工具
# 返回：无；回库校验、召回倍率或分数门槛错误时失败
def test_retrieval_filters_stale_owner_and_scores(file_chat_sessions, fake_vectors, monkeypatch):
    chunks = []
    for owner_id in (OWNER_ID, OWNER_ID, OWNER_ID, OTHER_ID):
        artifact = save_artifact(file_chat_sessions, owner_id=owner_id)
        chunks.extend(read_chunks(file_chat_sessions, artifact.id))
    monkeypatch.setattr(get_settings(), "vector_min_score_ratio", 0.8)
    monkeypatch.setattr(get_settings(), "vector_answer_floor", 0.5)
    candidates = [
        VectorHit(chunks[2].id, 0.6), VectorHit(chunks[3].id, 0.99),
        VectorHit(chunks[1].id, 0.85), VectorHit(chunks[0].id, 0.95), VectorHit(99999, 1.0),
    ]
    search_vectors = Mock(return_value=candidates)
    monkeypatch.setattr(artifact_index, "search_artifact_vectors", search_vectors)
    with file_chat_sessions() as db_session:
        results = artifact_retrieval.search_artifacts(db_session, OWNER_ID, QUESTION, 5)
        assert [hit["chunk_id"] for hit in results] == [chunks[0].id, chunks[1].id]
        assert results[0]["source_kind"] == ReferenceSource.ARTIFACT
        search_vectors.assert_called_once_with(OWNER_ID, [1.0], 15)
        search_vectors.return_value = [VectorHit(chunks[0].id, 0.49)]
        assert artifact_retrieval.search_artifacts(db_session, OWNER_ID, QUESTION, 5) == []


# 做什么：模拟文档通道返回一条已过滤的命中
# 入参：pytest 替换工具
# 返回：可查询调用次数的全文检索替身
def mock_document_hit(monkeypatch):
    search = Mock(return_value=retrieval.RelevantSearchResult(hits=[DOCUMENT_HIT], candidates=1, dropped=0))
    monkeypatch.setattr(retrieval, "search_relevant_chunks", search)
    return search


# 做什么：检查合并时文档在前，编号连续且允许不同来源拥有同号切片
# 入参：隔离库、假向量服务与文档检索替换工具
# 返回：无；合并顺序、来源、Qdrant 归属过滤或独立计数不符时报错
def test_reference_bundle_merges_unique_citation_numbers(file_chat_sessions, fake_vectors, monkeypatch):
    artifact = save_artifact(file_chat_sessions)
    (chunk,) = read_chunks(file_chat_sessions, artifact.id)
    return_artifact_hit(fake_vectors, chunk.id)
    mock_document_hit(monkeypatch)
    bundle = asyncio.run(context.collect_references(file_chat_sessions, OWNER_ID, DOCUMENT_BASE_ID, QUESTION))
    assert [item["index"] for item in bundle.items] == [1, 2]
    assert [item["source_kind"] for item in bundle.items] == [1, 2]
    assert [item["chunk_id"] for item in bundle.items] == [chunk.id, chunk.id]
    assert (bundle.hit_count, bundle.artifact_hits) == (1, 1)
    assert bundle.items[0]["artifact_id"] is None and bundle.items[1]["artifact_id"] == artifact.id
    assert "[2] （成果）青铜调温记录 · 第1段" in bundle.block
    condition = fake_vectors.query_points.call_args.kwargs["query_filter"].must[0]
    assert (condition.key, condition.match.value) == ("owner_id", OWNER_ID)


# 做什么：捕获流式对话发给模型的当前消息
# 入参：pytest 替换工具
# 返回：依次记录的模型输入文本
@pytest.fixture
def recorded_questions(monkeypatch):
    questions = []

    # 做什么：观察送往模型的文本并返回模拟流
    # 入参：历史与当前消息
    # 返回：一条带 stop 的响应
    async def fake_model(history, question):
        questions.append(question)
        yield model_client.ModelChunk.model_validate({
            "choices": [{"delta": {"content": "见引用。"}, "finish_reason": "stop"}],
        })

    monkeypatch.setattr(chat_stream, "stream_model", fake_model)
    return questions


# 做什么：检查无库和有库两种 SSE 引用都能在历史中读回
# 入参：隔离库、假向量服务、捕获的模型输入、替换工具和是否选库
# 返回：无；引用来源、编号、空提示或历史快照不符时报错
@pytest.mark.parametrize("select_base", [False, True])
def test_stream_and_history_preserve_reference_sources(
    file_chat_sessions, fake_vectors, recorded_questions, monkeypatch, select_base,
):
    monkeypatch.setattr(database_session, "SessionLocal", file_chat_sessions)
    artifact = save_artifact(file_chat_sessions)
    return_artifact_hit(fake_vectors, read_chunks(file_chat_sessions, artifact.id)[0].id)
    document_search = mock_document_hit(monkeypatch)
    if select_base:
        with file_chat_sessions.begin() as db_session:
            db_session.add(KnowledgeBase(id=DOCUMENT_BASE_ID, owner_id=OWNER_ID, name="工艺资料"))
    with TestClient(app, headers={"Authorization": f"Bearer {create_access_token(OWNER_ID)}"}) as client:
        session_id = client.post("/chat/sessions").json()["data"]["id"]
        session_url = f"/chat/sessions/{session_id}"
        if select_base:
            assert client.put(f"{session_url}/knowledge-base", json={"knowledge_base_id": DOCUMENT_BASE_ID}).status_code == 200
        response = client.post(f"{session_url}/messages", json={"request_id": str(uuid4()), "content": QUESTION})
        references = dict(event_items(response.text))["references"]["items"]
        history = client.get(f"{session_url}/messages").json()["data"]["items"]
    assert [item["source_kind"] for item in references] == ([1, 2] if select_base else [2])
    assert references[-1]["artifact_id"] == artifact.id and references[-1]["document_id"] is None
    if select_base:
        assert references[0]["artifact_id"] is None
    assert document_search.call_count == int(select_base)
    assert history[-1]["references"] == references
    assert context.EMPTY_REFERENCE_NOTICE not in recorded_questions[0]


# 做什么：检查成果超预算时跳过完整条目，并给下一条重新编号
# 入参：无，使用确定的文档与成果文本
# 返回：无；截断任何切片或改变文档选择顺序时失败
def test_budget_skips_whole_artifact_and_keeps_document_selection():
    later_document = {**DOCUMENT_HIT, "chunk_id": 2, "content": "长" * 200}
    oversized = {**DOCUMENT_HIT, "artifact_id": 5, "source_kind": 2, "content": "超" * 200}
    small = {**DOCUMENT_HIT, "artifact_id": 6, "source_kind": 2, "content": "短成果"}
    exact_block, _ = context.build_reference_block([DOCUMENT_HIT, small], 8000)
    budget = len(exact_block.encode("utf-8"))
    block, items = context.build_reference_block([DOCUMENT_HIT, later_document, oversized, small], budget)
    assert block == exact_block
    assert [item["index"] for item in items] == [1, 2]
    assert [item["artifact_id"] for item in items] == [None, 6]


# 做什么：确认禁用向量时仍有成果切片，文档走原关键词通道
# 入参：隔离库和替换工具
# 返回：无；触发向量调用或文档查询发生变化时失败
def test_disabled_vectors_keep_keyword_path(file_chat_sessions, monkeypatch):
    embed = Mock(side_effect=AssertionError("向量关闭"))
    monkeypatch.setattr(get_settings(), "vector_enabled", False)
    monkeypatch.setattr(vector_index, "embed_query", embed)
    monkeypatch.setattr(vector_index, "embed_passages", embed)
    artifact = save_artifact(file_chat_sessions)
    assert len(read_chunks(file_chat_sessions, artifact.id)) == 1
    with file_chat_sessions() as db_session:
        assert artifact_retrieval.search_artifacts(db_session, OWNER_ID, QUESTION, 5) == []
    keyword_search = Mock(return_value=[DOCUMENT_HIT])
    monkeypatch.setattr(retrieval, "search_chunks", keyword_search)
    bundle = asyncio.run(context.collect_references(file_chat_sessions, OWNER_ID, DOCUMENT_BASE_ID, QUESTION))
    assert bundle.artifact_hits == 0 and bundle.hit_count == 1
    assert bundle.block == "[1] 工艺文档 > 第1段\n按炉温记录调整。"
    keyword_search.assert_called_once()
    embed.assert_not_called()


# 做什么：确认无选库时空成果或检索故障均逐字节保留原问题
# 入参：隔离库、假的向量客户端和是否模拟连接故障
# 返回：无；出现空资料提示、错误分类或改写问题时失败
@pytest.mark.parametrize("qdrant_fails", [False, True])
def test_empty_without_base_preserves_original_question(file_chat_sessions, fake_vectors, qdrant_fails):
    if qdrant_fails:
        fake_vectors.query_points.side_effect = ConnectionError("模拟 Qdrant 不可达")
    question = "  保留前后空白\r\n"
    bundle = asyncio.run(context.collect_references(file_chat_sessions, OWNER_ID, None, question))
    assert bundle.reason == "no_selection" and bundle.items == [] and bundle.artifact_hits == 0
    assert context.compose_question(bundle.block, question, reason=bundle.reason).encode() == b"  " + (
        "保留前后空白\r\n".encode()
    )
