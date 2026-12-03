"""用真实 SQLite 切片表和替身 Qdrant 验证成果检索链路。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from qdrant_client import models
from qdrant_client.http.exceptions import ResponseHandlingException
from sqlalchemy import select

from app.core.chat import ReferenceSource
from app.core.config import get_settings
from app.core.security import create_access_token
from app.db import session as database_session
from app.llm import client as model_client
from app.main import app
from app.models.knowledge import KnowledgeBase
from app.models.plan import IS_DELETED, PlanArtifactChunk, PlanProject, PlanProjectBase
from app.rag import artifact_index, artifact_retrieval, context, retrieval, vector_index
from app.rag.vector_index import VectorHit
from app.schemas.plan import ArtifactCreate
from app.services import chat_stream, plan_artifacts
from tests.chat_support import event_items, file_chat_sessions

OWNER_ID = 1
OTHER_ID = 2
PLAN_ID = 41
OTHER_PLAN_ID = 42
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
    monkeypatch.setattr(settings, "vector_retrieval_mode", "vector")
    monkeypatch.setattr(settings, "qdrant_collection", "isolated_docs")
    client = Mock()
    client.collection_exists.return_value = True
    client.query_points.return_value = SimpleNamespace(points=[])
    monkeypatch.setattr(vector_index, "get_client", lambda: client)
    monkeypatch.setattr(vector_index, "embed_passages", lambda texts: [[1.0] for text in texts])
    monkeypatch.setattr(vector_index, "embed_query", lambda question: [1.0])
    return client


# 做什么：替换 SQLite 无法执行的成果全文查询
# 入参：pytest 替换工具
# 返回：默认无命中、可由各用例指定命中的查询替身
@pytest.fixture(autouse=True)
def keyword_candidates(monkeypatch):
    candidates = Mock(return_value=[])
    monkeypatch.setattr(artifact_retrieval, "_keyword_candidates", candidates)
    return candidates


# 做什么：确保隔离库中存在可以挂成果的计划
# 入参：隔离会话工厂、计划编号和所属用户
# 返回：无；计划已存在时跳过
def save_project(sessions, project_id=PLAN_ID, owner_id=OWNER_ID):
    with sessions.begin() as db_session:
        if db_session.get(PlanProject, project_id) is None:
            db_session.add(PlanProject(id=project_id, owner_id=owner_id, title="成果检索计划"))


# 做什么：通过正常服务入口保存计划下的成果
# 入参：隔离会话工厂与可选正文、用户和计划编号
# 返回：保存后的成果详情
def save_artifact(sessions, content=ARTIFACT_CONTENT, owner_id=OWNER_ID, project_id=PLAN_ID):
    if owner_id == OTHER_ID and project_id == PLAN_ID:
        project_id = OTHER_PLAN_ID
    save_project(sessions, project_id, owner_id)
    with sessions() as db_session:
        return plan_artifacts.create_artifact(
            db_session, owner_id, ArtifactCreate(title=ARTIFACT_TITLE, content=content, project_id=project_id),
        )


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
        results = artifact_retrieval.search_artifacts(db_session, OWNER_ID, PLAN_ID, QUESTION, 5)
        assert [hit["chunk_id"] for hit in results] == [chunks[0].id, chunks[1].id]
        assert results[0]["source_kind"] == ReferenceSource.ARTIFACT
        artifact_ids = [chunk.artifact_id for chunk in chunks[:3]]
        search_vectors.assert_called_once_with(OWNER_ID, [1.0], 15, artifact_ids=artifact_ids)
        search_vectors.return_value = [VectorHit(chunks[0].id, 0.49)]
        assert artifact_retrieval.search_artifacts(db_session, OWNER_ID, PLAN_ID, QUESTION, 5) == []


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
    bundle = asyncio.run(context.collect_references(
        file_chat_sessions, OWNER_ID, [DOCUMENT_BASE_ID], QUESTION, plan_project_id=PLAN_ID,
    ))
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


# 做什么：检查计划有关联库和无关联库时的 SSE 引用都能在历史中读回
# 入参：隔离库、假向量服务、捕获的模型输入、替换工具和是否关联库
# 返回：无；引用来源、编号、空提示或历史快照不符时报错
@pytest.mark.parametrize("select_base", [False, True])
def test_stream_and_history_preserve_reference_sources(
    file_chat_sessions, fake_vectors, recorded_questions, monkeypatch, select_base,
):
    monkeypatch.setattr(database_session, "SessionLocal", file_chat_sessions)
    monkeypatch.setattr(get_settings(), "agent_pipeline_enabled", False)
    artifact = save_artifact(file_chat_sessions)
    return_artifact_hit(fake_vectors, read_chunks(file_chat_sessions, artifact.id)[0].id)
    document_search = mock_document_hit(monkeypatch)
    if select_base:
        with file_chat_sessions.begin() as db_session:
            db_session.add(KnowledgeBase(id=DOCUMENT_BASE_ID, owner_id=OWNER_ID, name="工艺资料"))
            db_session.add(PlanProjectBase(project_id=PLAN_ID, owner_id=OWNER_ID, knowledge_base_id=DOCUMENT_BASE_ID))
    with TestClient(app, headers={"Authorization": f"Bearer {create_access_token(OWNER_ID)}"}) as client:
        session_id = client.post("/chat/sessions").json()["data"]["id"]
        session_url = f"/chat/sessions/{session_id}"
        assert client.put(f"{session_url}/plan-project", json={"project_id": PLAN_ID}).status_code == 200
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
        assert artifact_retrieval.search_artifacts(db_session, OWNER_ID, PLAN_ID, QUESTION, 5) == []
    keyword_search = Mock(return_value=[DOCUMENT_HIT])
    monkeypatch.setattr(retrieval, "search_chunks", keyword_search)
    bundle = asyncio.run(context.collect_references(
        file_chat_sessions, OWNER_ID, [DOCUMENT_BASE_ID], QUESTION, plan_project_id=PLAN_ID,
    ))
    assert bundle.artifact_hits == 0 and bundle.hit_count == 1
    assert bundle.block == "[1] 工艺文档 > 第1段\n按炉温记录调整。" + "\n\n" + (
        context.REFERENCE_COUNT_NOTICE.format(count=1))
    keyword_search.assert_called_once()
    embed.assert_not_called()


# 做什么：确认无选库时空成果或检索故障均逐字节保留原问题
# 入参：隔离库、假的向量客户端和是否模拟连接故障
# 返回：无；出现空资料提示、错误分类或改写问题时失败
@pytest.mark.parametrize("qdrant_fails", [False, True])
def test_empty_without_base_preserves_original_question(file_chat_sessions, fake_vectors, qdrant_fails):
    save_artifact(file_chat_sessions)
    if qdrant_fails:
        fake_vectors.query_points.side_effect = ConnectionError("模拟 Qdrant 不可达")
    question = "  保留前后空白\r\n"
    bundle = asyncio.run(context.collect_references(file_chat_sessions, OWNER_ID, None, question, plan_project_id=PLAN_ID))
    assert bundle.reason == "no_selection" and bundle.items == [] and bundle.artifact_hits == 0
    assert context.compose_question(bundle.block, question, reason=bundle.reason).encode() == b"  " + (
        "保留前后空白\r\n".encode()
    )
    fake_vectors.query_points.assert_called_once()


# 做什么：生成检索通道的完整成果候选
# 入参：切片编号、通道分数和可选切片正文
# 返回：与真实查询相同字段的候选
def artifact_hit(chunk_id, score, content="接口清单包含健康检查。"):
    return {
        "chunk_id": chunk_id, "artifact_id": chunk_id, "source_kind": ReferenceSource.ARTIFACT.value,
        "heading_path": "接口清单 · 第1段", "content": content,
        "char_start": 0, "char_end": len(content), "score": score,
    }


# 做什么：确认关闭向量后成果关键词仍能进入对话
# 入参：隔离会话工厂、成果查询替身和配置替换工具
# 返回：无；遗漏成果或误调向量时报错
def test_artifact_keyword_search_with_vectors_disabled(file_chat_sessions, keyword_candidates, monkeypatch):
    save_project(file_chat_sessions)
    monkeypatch.setattr(get_settings(), "vector_enabled", False)
    embed_query = Mock()
    monkeypatch.setattr(vector_index, "embed_query", embed_query)
    keyword_candidates.return_value = [artifact_hit(7, 0.9)]
    with file_chat_sessions() as db_session:
        assert artifact_retrieval.search_artifacts(db_session, OWNER_ID, PLAN_ID, "接口清单", 5) == keyword_candidates.return_value
    bundle = asyncio.run(context.collect_references(
        file_chat_sessions, OWNER_ID, None, "接口清单", plan_project_id=PLAN_ID,
    ))
    assert bundle.reason == "no_selection" and bundle.artifact_hits == 1
    assert bundle.items[0]["artifact_id"] == 7
    embed_query.assert_not_called()


# 做什么：确认混合模式对相同切片去重并相加归一化分
# 入参：隔离库、两路查询替身和向量配置
# 返回：无；重复引用或分数不符时报错
def test_artifact_hybrid_fuses_duplicate_chunk(file_chat_sessions, fake_vectors, keyword_candidates, monkeypatch):
    save_project(file_chat_sessions)
    monkeypatch.setattr(get_settings(), "vector_retrieval_mode", "hybrid")
    keyword_candidates.return_value = [artifact_hit(1, 8.0), artifact_hit(2, 2.0)]
    vectors = Mock(return_value=[artifact_hit(1, 0.8), artifact_hit(3, 0.4)])
    monkeypatch.setattr(artifact_retrieval, "_vector_candidates", vectors)
    with file_chat_sessions() as db_session:
        hits = artifact_retrieval.search_artifacts(db_session, OWNER_ID, PLAN_ID, "接口清单", 5)
        keyword_candidates.assert_called_once_with(db_session, OWNER_ID, PLAN_ID, "接口清单", 15)
        vectors.assert_called_once_with(db_session, OWNER_ID, PLAN_ID, "接口清单", 15)
    assert hits == [artifact_hit(1, 2.0)]


# 做什么：确认混合模式合并六个不同候选后仍最多取两条
# 入参：隔离库、两路查询替身和向量配置
# 返回：无；超出上限或并列顺序不符时报错
def test_artifact_hybrid_limits_combined_results(file_chat_sessions, fake_vectors, keyword_candidates, monkeypatch):
    save_project(file_chat_sessions)
    monkeypatch.setattr(get_settings(), "vector_retrieval_mode", "hybrid")
    keyword_candidates.return_value = [artifact_hit(chunk_id, 3.0) for chunk_id in (2, 4, 6)]
    vectors = [artifact_hit(chunk_id, 0.8) for chunk_id in (1, 3, 5)]
    monkeypatch.setattr(artifact_retrieval, "_vector_candidates", Mock(return_value=vectors))
    with file_chat_sessions() as db_session:
        hits = artifact_retrieval.search_artifacts(db_session, OWNER_ID, PLAN_ID, "接口清单", 5)
    assert hits == [artifact_hit(1, 1.0), artifact_hit(2, 1.0)]


# 做什么：确认纯向量的余弦门槛不会挡住关键词或混合结果
# 入参：隔离库、两路查询替身和向量配置
# 返回：无；三种模式的门槛语义不符时报错
def test_artifact_vector_floor_only_applies_in_vector_mode(file_chat_sessions, fake_vectors, keyword_candidates, monkeypatch):
    save_project(file_chat_sessions)
    settings = get_settings()
    monkeypatch.setattr(settings, "vector_answer_floor", 0.5)
    keyword_row = artifact_hit(1, 0.2)
    keyword_candidates.return_value = [keyword_row]
    monkeypatch.setattr(artifact_retrieval, "_vector_candidates", Mock(return_value=[artifact_hit(1, 0.2)]))
    with file_chat_sessions() as db_session:
        assert artifact_retrieval.search_artifacts(db_session, OWNER_ID, PLAN_ID, "接口清单", 5) == []
        keyword_candidates.assert_not_called()
        monkeypatch.setattr(settings, "vector_retrieval_mode", "keyword")
        assert artifact_retrieval.search_artifacts(db_session, OWNER_ID, PLAN_ID, "接口清单", 5) == [keyword_row]
        monkeypatch.setattr(settings, "vector_retrieval_mode", "hybrid")
        assert artifact_retrieval.search_artifacts(db_session, OWNER_ID, PLAN_ID, "接口清单", 5) == [artifact_hit(1, 2.0)]


# 做什么：区分 Qdrant 连接故障与普通程序错误
# 入参：隔离库、两路查询替身、日志替身与错误类型
# 返回：无；降级结果、关键词调用或日志分类不符时报错
@pytest.mark.parametrize("service_unavailable", [True, False])
def test_artifact_vector_only_falls_back_on_service_error(
    file_chat_sessions, fake_vectors, keyword_candidates, monkeypatch, service_unavailable,
):
    save_artifact(file_chat_sessions)
    keyword_candidates.return_value = [artifact_hit(1, 0.9)]
    failure = ValueError("模拟无效值")
    if service_unavailable:
        failure = ResponseHandlingException(httpx.ConnectError("模拟无法连接"))
    fake_vectors.query_points.side_effect = failure
    logger = Mock()
    monkeypatch.setattr(artifact_retrieval, "logger", logger)
    with file_chat_sessions() as db_session:
        hits = artifact_retrieval.search_artifacts(db_session, OWNER_ID, PLAN_ID, "接口清单", 5)
        if service_unavailable:
            keyword_candidates.assert_called_once_with(db_session, OWNER_ID, PLAN_ID, "接口清单", 15)
    fake_vectors.query_points.assert_called_once()
    assert hits == (keyword_candidates.return_value if service_unavailable else [])
    assert keyword_candidates.call_count == int(service_unavailable)
    warning = "成果向量降级" if service_unavailable else "成果检索失败"
    logger.warning.assert_called_once_with(
        warning + " | owner_id=%s | error_type=%s", OWNER_ID, type(failure).__name__,
    )


# 做什么：确认关键词通道把探针交给共享过滤器，并优先保留含探针的切片
# 入参：隔离库、全文查询替身和过滤工具替身
# 返回：无；探针选错或高分噪声挤掉精确命中时报错
def test_artifact_keyword_prefers_probe_match(file_chat_sessions, keyword_candidates, monkeypatch):
    save_project(file_chat_sessions)
    noise = artifact_hit(1, 1.0, "仓库部署流程。")
    exact = artifact_hit(2, 0.8, "查看接口清单里的健康检查。")
    keyword_candidates.return_value = [noise, exact]
    filter_hits = Mock(wraps=retrieval.select_relevant_hits)
    monkeypatch.setattr(retrieval, "select_relevant_hits", filter_hits)
    with file_chat_sessions() as db_session:
        hits = artifact_retrieval.search_artifacts(db_session, OWNER_ID, PLAN_ID, "接口清单有哪些", 1)
    assert hits == [exact]
    settings = get_settings()
    filter_hits.assert_called_once_with(
        [noise, exact], 1, settings.search_min_score_ratio, settings.search_min_score_absolute, probe="接口清单",
    )


# 做什么：确认成果查询故障不改写文档命中或降级原因
# 入参：隔离库、成果查询替身和文档查询替身
# 返回：无；成果异常影响文档侧结果时报错
def test_artifact_keyword_failure_keeps_document_bundle(file_chat_sessions, keyword_candidates, monkeypatch):
    save_project(file_chat_sessions)
    keyword_candidates.side_effect = RuntimeError("成果全文索引不可用")
    mock_document_hit(monkeypatch)
    bundle = asyncio.run(context.collect_references(
        file_chat_sessions, OWNER_ID, [DOCUMENT_BASE_ID], QUESTION, plan_project_id=PLAN_ID,
    ))
    keyword_candidates.assert_called_once()
    assert bundle.reason is None and bundle.artifact_hits == 0
    assert bundle.hit_count == 1 and len(bundle.items) == 1 and bundle.items[0]["artifact_id"] is None


# 做什么：检查向量过滤和回库校验只保留当前计划下的成果
# 入参：隔离库、同一用户的两个计划和假的向量客户端
# 返回：无；跨计划切片可见、过滤条件错误或无效计划仍召回时失败
def test_search_scopes_artifacts_to_current_project(file_chat_sessions, fake_vectors, monkeypatch):
    artifact = save_artifact(file_chat_sessions)
    other_artifact = save_artifact(file_chat_sessions, project_id=OTHER_PLAN_ID)
    (chunk,) = read_chunks(file_chat_sessions, artifact.id)
    (other_chunk,) = read_chunks(file_chat_sessions, other_artifact.id)
    monkeypatch.setattr(get_settings(), "vector_min_score_ratio", 0.5)
    fake_vectors.query_points.return_value = SimpleNamespace(points=[
        SimpleNamespace(id=chunk.id, score=0.95), SimpleNamespace(id=other_chunk.id, score=0.90),
    ])
    with file_chat_sessions() as db_session:
        hits = artifact_retrieval.search_artifacts(db_session, OWNER_ID, PLAN_ID, QUESTION, 5)
        assert artifact_retrieval.search_artifacts(db_session, OTHER_ID, PLAN_ID, QUESTION, 5) == []
    assert [hit["chunk_id"] for hit in hits] == [chunk.id]
    conditions = fake_vectors.query_points.call_args.kwargs["query_filter"].must
    assert conditions == [
        models.FieldCondition(key="owner_id", match=models.MatchValue(value=OWNER_ID)),
        models.FieldCondition(key="artifact_id", match=models.MatchAny(any=[artifact.id])),
    ]
    with file_chat_sessions.begin() as db_session:
        db_session.get(PlanProject, PLAN_ID).is_deleted = IS_DELETED
    with file_chat_sessions() as db_session:
        assert artifact_retrieval.search_artifacts(db_session, OWNER_ID, PLAN_ID, QUESTION, 5) == []
    fake_vectors.query_points.assert_called_once()


# 做什么：检查未选计划时直接结束成果召回
# 入参：数据库、关键词通道与成果向量查询的替身
# 返回：无；返回候选或访问任一依赖时失败
def test_search_without_plan_returns_nothing(keyword_candidates, monkeypatch):
    db_session = Mock()
    search_vectors = Mock()
    monkeypatch.setattr(artifact_index, "search_artifact_vectors", search_vectors)
    assert artifact_retrieval.search_artifacts(db_session, OWNER_ID, None, QUESTION, 5) == []
    assert db_session.mock_calls == []
    search_vectors.assert_not_called()
    keyword_candidates.assert_not_called()


# 做什么：确认关闭向量后关键词通道仍收到计划范围
# 入参：隔离库、关键词查询替身和配置替换工具
# 返回：无；候选或任一位置参数不符时失败
def test_keyword_candidates_receive_project_scope(file_chat_sessions, keyword_candidates, monkeypatch):
    save_project(file_chat_sessions)
    monkeypatch.setattr(get_settings(), "vector_enabled", False)
    keyword_candidates.return_value = [artifact_hit(7, 0.9)]
    with file_chat_sessions() as db_session:
        hits = artifact_retrieval.search_artifacts(db_session, OWNER_ID, PLAN_ID, "接口清单", 5)
        assert keyword_candidates.call_args.args == (db_session, OWNER_ID, PLAN_ID, "接口清单", 15)
    assert hits == keyword_candidates.return_value


# 做什么：确认有文档命中时仍按会话计划决定是否召回成果
# 入参：隔离库、文档命中和成果向量替身
# 返回：无；未选计划却召回成果或选了计划仍漏掉成果时失败
def test_collect_references_skips_artifacts_without_plan(file_chat_sessions, fake_vectors, monkeypatch):
    artifact = save_artifact(file_chat_sessions)
    (chunk,) = read_chunks(file_chat_sessions, artifact.id)
    return_artifact_hit(fake_vectors, chunk.id)
    mock_document_hit(monkeypatch)
    without_plan = asyncio.run(context.collect_references(
        file_chat_sessions, OWNER_ID, [DOCUMENT_BASE_ID], QUESTION, plan_project_id=None,
    ))
    assert [item["source_kind"] for item in without_plan.items] == [ReferenceSource.DOCUMENT]
    fake_vectors.query_points.assert_not_called()
    with_plan = asyncio.run(context.collect_references(
        file_chat_sessions, OWNER_ID, [DOCUMENT_BASE_ID], QUESTION, plan_project_id=PLAN_ID,
    ))
    assert any(item["source_kind"] == ReferenceSource.ARTIFACT for item in with_plan.items)
