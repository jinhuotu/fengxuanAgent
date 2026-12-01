"""验证会话按计划检索多库和单库行为兼容。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from qdrant_client import models
from sqlalchemy.dialects import mysql

from app.core.chat import MessageStatus
from app.core.config import get_settings
from app.core.plan import RETRIEVAL_BASE_LIMIT
from app.models.knowledge import KnowledgeBase
from app.models.plan import PlanProject, PlanProjectBase
from app.rag import context, retrieval, vector_index
from app.schemas.chat import TurnResult
from app.services import retrieval_scope
from app.services.chat_turns import finish_turn, prepare_turn
from tests.chat_support import file_chat_sessions
from tests.test_chat_knowledge import (
    DELETED_BASE_ID, OTHER_BASE_ID, OTHER_USER_ID, OWNER_ID, OWN_BASE_ID, QUESTION, SESSIONS_URL,
    new_session, rag_client, recorded_generation, search_stub, select_base, submit_question,
)

PROJECT_ID = 1
SECOND_BASE_ID = 34
OLD_SINGLE_BASE_EVENT = (
    'event: references\n'
    'data: {"items": [{"index": 1, "chunk_id": 8, "document_id": 3, "heading_path": "窑炉工艺手册 > 第3段", '
    '"char_start": 12, "char_end": 31, "score": 2.17, "source_kind": 1, "artifact_id": null}]}'
)


# 做什么：创建一个计划与两条按顺序排列的真实关联
# 入参：已准备本人库的隔离客户端和数据库会话工厂
# 返回：计划编号；关联库按第二个库、原有库排列
@pytest.fixture
def linked_plan(rag_client, file_chat_sessions):
    with file_chat_sessions.begin() as db_session:
        db_session.add(PlanProject(id=PROJECT_ID, owner_id=OWNER_ID, title="窑炉资料"))
        db_session.add(KnowledgeBase(id=SECOND_BASE_ID, owner_id=OWNER_ID, name="设备参考"))
        db_session.add_all([
            PlanProjectBase(owner_id=OWNER_ID, project_id=PROJECT_ID, knowledge_base_id=OWN_BASE_ID, sort_order=1),
            PlanProjectBase(owner_id=OWNER_ID, project_id=PROJECT_ID, knowledge_base_id=SECOND_BASE_ID, sort_order=0),
        ])
    return PROJECT_ID


# 做什么：通过正常 HTTP 入口选择或解除计划
# 入参：鉴权客户端、会话编号和可空计划编号
# 返回：接口响应，由调用者核对状态码和字段
def select_plan(client, session_id, project_id):
    return client.put(f"{SESSIONS_URL}/{session_id}/plan-project", json={"project_id": project_id})


# 做什么：核对对话只查一次计划下的两个库，并连续编号引用
# 入参：鉴权客户端、关联计划、全文查询替身和模型替身
# 返回：无；范围、统计、引用编号或顺序错误时失败
def test_plan_turn_queries_both_libraries_once(rag_client, linked_plan, search_stub, recorded_generation, monkeypatch):
    monkeypatch.setattr(get_settings(), "agent_pipeline_enabled", False)
    session_id = new_session(rag_client)["id"]
    assert select_plan(rag_client, session_id, linked_plan).status_code == 200
    first = search_stub.return_value[0]
    second = {**first, "chunk_id": 19, "document_id": 10, "heading_path": "设备参考 > 第1段"}
    hits_by_base = {OWN_BASE_ID: first, SECOND_BASE_ID: second}

    # 做什么：模拟一次按库列表检索，并为各库提供独立切片
    # 入参：标准全文检索参数
    # 返回：命中范围内的候选
    def search_by_scope(db_session, owner_id, base_ids, question, top_k, *, candidate_limit=None):
        return [hits_by_base[base_id] for base_id in base_ids]

    search_stub.side_effect = search_by_scope
    events = dict(submit_question(rag_client, session_id))
    search_stub.assert_called_once()
    assert search_stub.call_args.args[1:4] == (OWNER_ID, [SECOND_BASE_ID, OWN_BASE_ID], QUESTION)
    assert [(item["index"], item["chunk_id"], item["source_kind"]) for item in events["references"]["items"]] == [
        (1, 19, 1), (2, 8, 1),
    ]


# 做什么：核对计划和单库互斥，清除选择只清除对应字段
# 入参：鉴权客户端与本人计划
# 返回：无；任一步骤的选择字段或更新时间不符时失败
def test_plan_and_single_library_are_mutually_exclusive(rag_client, linked_plan):
    original = new_session(rag_client)
    session_id = original["id"]
    with_base = select_base(rag_client, session_id, OWN_BASE_ID)
    assert with_base.status_code == 200
    assert with_base.json()["data"] == {**original, "knowledge_base_id": OWN_BASE_ID}
    with_plan = select_plan(rag_client, session_id, linked_plan)
    assert with_plan.status_code == 200
    assert with_plan.json()["data"] == {**original, "plan_project_id": linked_plan}
    assert select_base(rag_client, session_id, None).json()["data"] == with_plan.json()["data"]
    assert rag_client.get(SESSIONS_URL).json()["data"]["items"] == [with_plan.json()["data"]]
    assert select_base(rag_client, session_id, OWN_BASE_ID).json()["data"] == with_base.json()["data"]
    assert select_plan(rag_client, session_id, None).json()["data"] == with_base.json()["data"]
    select_plan(rag_client, session_id, linked_plan)
    assert select_plan(rag_client, session_id, None).json()["data"] == original


# 做什么：确认选中的计划进入轮次快照且生成期间不能切换
# 入参：鉴权客户端、关联计划与隔离数据库会话工厂
# 返回：无；快照或忙碌规则不符时失败
def test_turn_snapshots_selected_plan_and_prevents_change(rag_client, linked_plan, file_chat_sessions):
    session_id = new_session(rag_client)["id"]
    assert select_plan(rag_client, session_id, linked_plan).status_code == 200
    turn = prepare_turn(file_chat_sessions, OWNER_ID, session_id, str(uuid4()), QUESTION)
    assert turn.plan_project_id == linked_plan and turn.knowledge_base_id is None
    response = select_plan(rag_client, session_id, None)
    assert (response.status_code, response.json()["code"]) == (409, 3002)
    assert finish_turn(file_chat_sessions, turn, TurnResult(status=MessageStatus.COMPLETED, content="完成"))
    assert select_plan(rag_client, session_id, None).status_code == 200


# 做什么：确认自己的会话不能选择他人计划，原有单库选择仍在
# 入参：鉴权客户端与隔离数据库会话工厂
# 返回：无；错误码或原选择不符时失败
def test_foreign_plan_cannot_replace_existing_selection(rag_client, file_chat_sessions):
    with file_chat_sessions.begin() as db_session:
        db_session.add(PlanProject(id=PROJECT_ID, owner_id=OTHER_USER_ID, title="他人计划"))
    session_id = new_session(rag_client)["id"]
    original = select_base(rag_client, session_id, OWN_BASE_ID).json()["data"]
    response = select_plan(rag_client, session_id, PROJECT_ID)
    assert (response.status_code, response.json()["code"]) == (404, 6003)
    assert rag_client.get(SESSIONS_URL).json()["data"]["items"] == [original]


# 做什么：确认有单库选择时不会读取计划路径，即使编号重复
# 入参：pytest 替换工具
# 返回：无；访问计划或返回重复库时失败
def test_explicit_library_takes_priority_without_reading_plan(monkeypatch):
    project_lookup = Mock(return_value=[OWN_BASE_ID, OWN_BASE_ID])
    monkeypatch.setattr(retrieval_scope, "list_project_bases", project_lookup)
    db_session = Mock()
    base_ids = retrieval_scope.resolve_knowledge_base_ids(db_session, OWNER_ID, OWN_BASE_ID, PROJECT_ID)
    assert base_ids == [OWN_BASE_ID]
    assert retrieval.build_search_statement(OWNER_ID, base_ids, QUESTION, 5).compile().params["knowledge_base_id_1"] == base_ids
    project_lookup.assert_not_called()
    assert db_session.mock_calls == []


# 做什么：核对计划范围去重、保序和截断，且 SQL 中每个库只绑定一次
# 入参：pytest 替换工具
# 返回：无；范围或展开后的绑定参数不符时失败
def test_plan_ids_are_deduplicated_before_mysql_in_clause(monkeypatch):
    ordered = list(range(1, RETRIEVAL_BASE_LIMIT + 2))
    project_lookup = Mock(return_value=[ordered[0], *ordered, ordered[-1]])
    monkeypatch.setattr(retrieval_scope, "list_project_bases", project_lookup)
    base_ids = retrieval_scope.resolve_knowledge_base_ids(Mock(), OWNER_ID, None, PROJECT_ID)
    assert base_ids == ordered[:RETRIEVAL_BASE_LIMIT]
    statement = retrieval.build_search_statement(OWNER_ID, [base_ids[0], *base_ids], QUESTION, 5)
    compiled = statement.compile(dialect=mysql.dialect(), compile_kwargs={"render_postcompile": True})
    bound_bases = [compiled.params[name] for name in compiled.positiontup if name.startswith("knowledge_base_id_")]
    assert bound_bases == base_ids


# 做什么：确认计划为空、已删或只关联不可见库时不触发空命中提示
# 入参：隔离库、鉴权客户端、检索替身与计划状态
# 返回：无；向文档库发查询或改写原问句时失败
@pytest.mark.parametrize("state", ["empty", "deleted", "inaccessible"])
def test_plan_without_visible_libraries_is_no_selection(rag_client, file_chat_sessions, search_stub, state):
    with file_chat_sessions.begin() as db_session:
        db_session.add(PlanProject(id=PROJECT_ID, owner_id=OWNER_ID, title="空范围", is_deleted=int(state == "deleted")))
        if state == "inaccessible":
            links = [
                PlanProjectBase(owner_id=OWNER_ID, project_id=PROJECT_ID, knowledge_base_id=base_id)
                for base_id in (OTHER_BASE_ID, DELETED_BASE_ID)
            ]
            db_session.add_all(links)
    with file_chat_sessions() as db_session:
        base_ids = retrieval_scope.resolve_knowledge_base_ids(db_session, OWNER_ID, None, PROJECT_ID)
    assert base_ids == []
    bundle = asyncio.run(context.collect_references(file_chat_sessions, OWNER_ID, base_ids, QUESTION))
    assert bundle.reason == "no_selection" and bundle.items == []
    search_stub.assert_not_called()
    assert context.compose_question(bundle.block, QUESTION, reason=bundle.reason).encode() == QUESTION.encode()


# 做什么：所选计划有库但全文无命中时，继续使用既有空提示
# 入参：鉴权客户端、关联计划、全文替身和模型消息记录
# 返回：无；漏掉空提示或产生错误引用时失败
def test_plan_with_no_hits_keeps_empty_notice(rag_client, linked_plan, search_stub, recorded_generation, monkeypatch):
    monkeypatch.setattr(get_settings(), "agent_pipeline_enabled", False)
    search_stub.return_value = []
    session_id = new_session(rag_client)["id"]
    assert select_plan(rag_client, session_id, linked_plan).status_code == 200
    events = dict(submit_question(rag_client, session_id))
    _, model_messages = recorded_generation
    assert "references" not in events
    assert model_messages[0][-1]["content"] == f"本次在所选知识库中没有检索到相关资料。\n\n我的问题：\n{QUESTION}"
    search_stub.assert_called_once()


# 做什么：确认空范围完全不会请求向量集合
# 入参：无，使用可观察的向量客户端替身
# 返回：无；空范围发出任何向量调用时失败
def test_empty_vector_scope_never_contacts_qdrant():
    qdrant = Mock()
    assert vector_index.search_vectors(OWNER_ID, [], [1.0], 5, client=qdrant) == []
    assert qdrant.mock_calls == []


# 做什么：在单库与多库下核对 Qdrant 始终进行用户与库列表过滤
# 入参：待检索的库编号
# 返回：无；没有使用 MatchAny 或丢失归属过滤时失败
@pytest.mark.parametrize("base_ids", [[OWN_BASE_ID], [OWN_BASE_ID, SECOND_BASE_ID]])
def test_vector_scope_uses_match_any_even_for_one_library(base_ids):
    qdrant = Mock()
    qdrant.collection_exists.return_value = True
    qdrant.query_points.return_value = SimpleNamespace(points=[])
    vector_index.search_vectors(OWNER_ID, base_ids, [1.0], 5, client=qdrant)
    qdrant.query_points.assert_called_once()
    conditions = qdrant.query_points.call_args.kwargs["query_filter"].must
    assert conditions == [
        models.FieldCondition(key="owner_id", match=models.MatchValue(value=OWNER_ID)),
        models.FieldCondition(key="knowledge_base_id", match=models.MatchAny(any=base_ids)),
    ]


# 做什么：按固定原始 JSON 检查单库 SSE 字节格式
# 入参：选库客户端、全文检索替身和模型替身
# 返回：无；引用事件序列化发生改变时失败
def test_single_library_reference_event_matches_previous_bytes(rag_client, search_stub, recorded_generation):
    session = new_session(rag_client)
    assert session["plan_project_id"] is None
    session_id = session["id"]
    assert select_base(rag_client, session_id, OWN_BASE_ID).status_code == 200
    response = rag_client.post(f"{SESSIONS_URL}/{session_id}/messages",
                               json={"request_id": str(uuid4()), "content": QUESTION})
    assert response.status_code == 200
    (frame,) = [frame for frame in response.text.split("\n\n") if frame.startswith("event: references\n")]
    assert frame.encode() == OLD_SINGLE_BASE_EVENT.encode()
