"""以隔离 SQLite 验证编排、对话 SSE 及回放接口。"""
import asyncio
import json
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import ClientDisconnect

from app.core.agent import (
    CITATION_OUT_OF_RANGE, DRAFT_FAILED, DRAFT_UNARCHIVED, DRAFT_UNARCHIVED_NO_EVIDENCE, EMPTY_EVIDENCE,
    VERIFY_SKIPPED_NO_EVIDENCE, AgentRole, AgentRunStatus, AgentStepStatus,
)
from app.core.chat import ReferenceSource
from app.core.config import get_settings
from app.core.security import create_access_token
from app.llm import brief
from app.llm.client import ModelChunk
from app.models.agent import AgentRun
from app.models.plan import PlanArtifact, PlanProject
from app.rag import context, retrieval
from app.services import agent_pipeline, agent_runs, agent_verify, chat_stream, plan_artifacts
from app.services.chat_turns import prepare_turn
from app.utils.sse import ClosingStreamingResponse
from tests.chat_support import file_chat_sessions, history_items
from tests.test_chat_knowledge import (
    OTHER_USER_ID, OWNER_ID, OWN_BASE_ID, QUESTION, rag_client, recorded_generation,
    new_session, search_stub, submit_question,
)
from tests.test_chat_multi_base import SECOND_BASE_ID, linked_plan, select_plan
from tests.test_chat_stream import broken_model, unused_receive
from tests.test_plan_artifact_search import artifact_hit

QUESTIONS = [{"question": "窑炉怎样升温？", "query": "分段升温"},
             {"question": "如何记录温度？", "query": "温度 记录"}]
MODEL_USAGE = {"prompt_tokens": 75, "completion_tokens": 29}


# 做什么：构造带两个正文帧、用量帧和结束标记的真实模型协议响应
# 入参：要作为取材输出的文字
# 返回：可由现有流式解析器读取的替身 HTTP 响应
def brief_response(content):
    first_frame = {"choices": [{"delta": {"content": content[:5]}}]}
    last_frame = {"choices": [{"delta": {"content": content[5:]}, "finish_reason": "stop"}]}
    frames = [first_frame, last_frame, {"usage": MODEL_USAGE}]
    sse_frames = [f"data: {json.dumps(frame)}\n\n" for frame in frames]
    return httpx.Response(200, text="".join(sse_frames) + "data: [DONE]\n\n")


# 做什么：将取材的外部 HTTP 建连换成可观察的 SSE 响应
# 入参：pytest 替换工具
# 返回：取材连接替身，默认给出两个有效子问题
@pytest.fixture
def brief_model(monkeypatch):
    upstream = AsyncMock(return_value=brief_response(json.dumps(QUESTIONS)))
    monkeypatch.setattr(brief, "open_model_stream", upstream)
    return upstream


# 做什么：为本人会话选择关联两个知识库的计划
# 入参：鉴权客户端与已准备的计划
# 返回：选好计划的会话编号
@pytest.fixture
def planned_session(rag_client, linked_plan):
    session_id = new_session(rag_client)["id"]
    assert select_plan(rag_client, session_id, linked_plan).status_code == 200
    return session_id


# 做什么：取得按实际鉴权返回的回放数据
# 入参：客户端和有序对话事件
# 返回：本人回放数据；缺工单事件或回放失败时断言失败
def replay(client, events):
    run_id = dict(events)["agent_run"]["run_id"]
    response = client.get(f"/chat/runs/{run_id}")
    assert response.status_code == 200
    return response.json()["data"]


# 做什么：统计当前隔离库中用户可见的成果
# 入参：隔离数据库会话工厂
# 返回：未软删除的成果数
def artifact_count(sessions):
    with sessions() as db_session:
        return db_session.scalar(select(func.count()).select_from(PlanArtifact).where(PlanArtifact.is_deleted == 0))


# 做什么：验证没有选择计划时连取材模型和工单写入都不触发
# 入参：客户端、隔离库和两个模型替身
# 返回：无；发现编排事件或工单时失败
def test_ordinary_turn_does_not_trigger_agent(rag_client, file_chat_sessions, brief_model, recorded_generation):
    events = submit_question(rag_client, new_session(rag_client)["id"])
    assert [name for name, _ in events] == ["started", "delta", "completed"]
    brief_model.assert_not_called()
    with file_chat_sessions() as db_session:
        assert db_session.scalar(select(func.count()).select_from(AgentRun)) == 0


# 做什么：核对四类事件顺序、引用及落库同源
# 入参：已选计划、检索和模型替身
# 返回：无；事件或数据库字段不一致时失败
def test_pipeline_events_and_storage_match(rag_client, planned_session, brief_model, search_stub, recorded_generation):
    events = submit_question(rag_client, planned_session)
    assert [name for name, _ in events] == [
        "started", "agent_run", "agent_step", "agent_step", "agent_step", "agent_tool",
        "agent_tool", "agent_step", "references", "agent_step", "delta", "agent_step",
        "agent_step", "agent_step", "agent_done", "completed",
    ]
    steps = [payload for name, payload in events if name == "agent_step"]
    assert [(step["seq"], step["status"]) for step in steps] == [
        (1, "running"), (1, "ok"), (2, "running"), (2, "ok"), (3, "running"), (3, "ok"), (4, "running"), (4, "ok"),
    ]
    assert [step["artifact_id"] for step in steps if step["seq"] != 3 or step["status"] == "running"] == [None] * 7
    detail = replay(rag_client, events)
    run = detail["run"]
    assert {step["step_id"] for step in steps} == {step["id"] for step in detail["steps"]}
    assert set(dict(events)["agent_run"]) == {"run_id", "kind", "project_id", "project_title", "step_total"}
    assert dict(events)["agent_run"]["step_total"] == 4
    done = dict(events)["agent_done"]
    assert run["status"] == done["status"] == AgentRunStatus.SUCCEEDED
    assert run["step_count"] == done["step_count"] == 4
    assert run["evidence_count"] == done["evidence_count"] == len(dict(events)["references"]["items"]) == 1
    assert json.loads(run["scope_bases"]) == [SECOND_BASE_ID, OWN_BASE_ID]
    assert_tool_calls_match(detail["tool_calls"], events)
    assert json.loads(detail["steps"][0]["detail"]) == QUESTIONS
    assert {key: run[key] for key in MODEL_USAGE} == MODEL_USAGE
    assert {key: detail["steps"][0][key] for key in MODEL_USAGE} == MODEL_USAGE
    assert [call.args[3] for call in search_stub.call_args_list] == [question["query"] for question in QUESTIONS]
    assert "[1]" in recorded_generation[1][0][-1]["content"]
    assert brief_model.call_args.args[1]["messages"][0]["content"] == brief.BRIEF_PROMPT


# 做什么：比较工具事件和回放记录是否同源
# 入参：按编号排列的工具调用记录和 SSE 事件
# 返回：无；计数、编号或耗时有差异时断言失败
def assert_tool_calls_match(stored_calls, events):
    tool_frames = [payload for name, payload in events if name == "agent_tool"]
    for stored_call, event in zip(stored_calls, tool_frames, strict=True):
        assert (stored_call["step_id"], stored_call["elapsed_ms"], stored_call["result_count"]) == (
            event["step_id"], event["elapsed_ms"], event["count"],
        )


# 做什么：验证取材协议错误或模型故障时使用固定三段式
# 入参：两种故障、已选计划及检索和模型替身
# 返回：无；工单未降级或对话未完成时失败
@pytest.mark.parametrize("reason", ["brief_invalid", "brief_unavailable"])
def test_brief_failure_uses_fixed_questions(reason, rag_client, planned_session, brief_model, search_stub, recorded_generation):
    if reason == "brief_invalid":
        brief_model.return_value = brief_response('[{"question":"缺少检索词"}]')
    else:
        brief_model.side_effect = RuntimeError("模型暂时不可用")
    events = submit_question(rag_client, planned_session)
    detail = replay(rag_client, events)
    assert detail["run"]["status"] == AgentRunStatus.DEGRADED
    assert detail["run"]["degrade_reason"] == reason
    assert detail["steps"][0]["status"] == AgentStepStatus.SUCCEEDED
    assert detail["steps"][0]["summary"] == "取材降级：使用固定三段式"
    assert [call.args[3] for call in search_stub.call_args_list] == ["完成 上线", "问题 阻塞 延期", "计划 下周"]
    assert len(detail["tool_calls"]) == 3 and events[-1][0] == "completed"


# 做什么：只允许原问题的检索成功，验证编排检索失败后的真实回退
# 入参：正常检索的字段样本与 pytest 替换工具
# 返回：无；子问题检索失败，原问题检索仍能返回一条证据
def install_failing_retrieval(hit, monkeypatch):
    # 做什么：按查询词区分原检索和编排检索
    # 入参：既有检索函数参数
    # 返回：原问题的命中；查询子问题时抛数据库异常
    def fail_subquestions(db_session, owner_id, base_ids, query, limit):
        if query != QUESTION:
            raise SQLAlchemyError("内部错误详情")
        return retrieval.RelevantSearchResult(hits=[hit], candidates=1, dropped=0)

    monkeypatch.setattr(retrieval, "search_relevant_chunks", fail_subquestions)


# 做什么：核对每条检索失败都留痕，全部失败时走旧检索
# 入参：已选计划和模型替身，以及失败的检索替身
# 返回：无；状态、引用、日志或最终事件有误时失败
def test_retrieval_failure_falls_back(rag_client, planned_session, brief_model, search_stub, recorded_generation,
                                      monkeypatch, caplog):
    install_failing_retrieval(search_stub.return_value[0], monkeypatch)
    events = submit_question(rag_client, planned_session)
    detail = replay(rag_client, events)
    assert detail["run"]["status"] == AgentRunStatus.DEGRADED
    assert detail["run"]["degrade_reason"] == "retrieval_failed"
    assert detail["steps"][1]["status"] == AgentStepStatus.FAILED
    assert [call["status"] for call in detail["tool_calls"]] == [AgentStepStatus.FAILED] * len(QUESTIONS)
    assert dict(events)["references"]["items"][0]["chunk_id"] == search_stub.return_value[0]["chunk_id"]
    assert "内部错误详情" not in caplog.text and events[-1][0] == "completed"


# 做什么：区分计划无库以及会话选择后计划被删的情形
# 入参：计划状态、客户端、模型与检索替身及隔离库
# 返回：无；仍查询文档、未标记跳过或对话失败时断言失败
@pytest.mark.parametrize("deleted", [False, True])
def test_no_library_skips_retrieval(deleted, rag_client, file_chat_sessions, brief_model, search_stub, recorded_generation):
    with file_chat_sessions.begin() as db_session:
        project = PlanProject(owner_id=OWNER_ID, title="无库计划")
        db_session.add(project)
        db_session.flush()
        project_id = project.id
    session_id = new_session(rag_client)["id"]
    assert select_plan(rag_client, session_id, project_id).status_code == 200
    if deleted:
        with file_chat_sessions.begin() as db_session:
            db_session.get(PlanProject, project_id).is_deleted = 1
    events = submit_question(rag_client, session_id)
    detail = replay(rag_client, events)
    assert detail["run"]["degrade_reason"] == "no_library"
    assert json.loads(detail["run"]["scope_bases"]) == []
    assert detail["steps"][1]["status"] == AgentStepStatus.SKIPPED
    assert detail["tool_calls"] == [] and events[-1][0] == "completed"
    search_stub.assert_not_called()
    assert brief_model.call_count == int(not deleted)


# 做什么：验证重复证据取最高分，且预置证据限量后引用依然连续
# 入参：两个子问题、样本证据和 pytest 替换工具
# 返回：无；重复项、顺序、证据上限或引用编号不符时失败
def test_document_evidence_is_deduplicated_and_capped(rag_client, planned_session, brief_model, search_stub,
                                                     recorded_generation, monkeypatch):
    hit = search_stub.return_value[0]
    search = Mock(side_effect=[
        retrieval.RelevantSearchResult(hits=[{**hit, "score": 0.8}, {**hit, "chunk_id": 32, "score": 0.5}],
                                       candidates=2, dropped=0),
        retrieval.RelevantSearchResult(hits=[{**hit, "score": 0.9}, {**hit, "chunk_id": 33, "score": 0.7}],
                                       candidates=2, dropped=0),
    ])
    monkeypatch.setattr(retrieval, "search_relevant_chunks", search)
    monkeypatch.setattr(get_settings(), "agent_evidence_limit", 2)
    events = submit_question(rag_client, planned_session)
    items = dict(events)["references"]["items"]
    assert [(item["index"], item["chunk_id"], item["score"]) for item in items] == [(1, hit["chunk_id"], 0.9), (2, 33, 0.7)]
    assert dict(events)["agent_done"]["evidence_count"] == 2 and search.call_count == 2


# 做什么：让已开始的取材阻塞到外层编排超时
# 入参：取材模型参数
# 返回：无；只允许取消结束等待
async def stalled_brief(plan_title, plan_description, tasks, artifacts, question):
    await asyncio.Future()


# 做什么：核对超时只保留已开启的工序，之后继续原对话
# 入参：已选计划和替身生成、检索
# 返回：无；超时后仍在运行或创建了第二个工序时失败
def test_pipeline_timeout_leaves_no_running_steps(
    rag_client, planned_session, file_chat_sessions, search_stub, recorded_generation, monkeypatch,
):
    monkeypatch.setattr(agent_pipeline, "request_brief", stalled_brief)
    monkeypatch.setattr(get_settings(), "agent_pipeline_timeout_ms", 750)
    events = submit_question(rag_client, planned_session)
    detail = replay(rag_client, events)
    assert (detail["run"]["status"], detail["run"]["degrade_reason"]) == (AgentRunStatus.DEGRADED, "timeout")
    assert [step["status"] for step in detail["steps"]] == [AgentStepStatus.FAILED]
    names = [name for name, _ in events]
    assert names.count("agent_step") == 2 and names.index("agent_done") < names.index("delta")
    assert dict(events)["agent_done"]["artifact_id"] is None and artifact_count(file_chat_sessions) == 0
    assert events[-1][0] == "completed"
    assert search_stub.call_args.args[3] == QUESTION


# 做什么：模拟工具记录写入失败并检查工单收尾和原对话回退
# 入参：已选计划和模型、检索替身
# 返回：无；写入失败让对话报错或留下未完成工序时失败
def test_tool_storage_error_is_contained(rag_client, planned_session, brief_model, search_stub, recorded_generation,
                                         monkeypatch):
    monkeypatch.setattr(agent_pipeline, "record_tool_call", Mock(side_effect=SQLAlchemyError("写入失败")))
    events = submit_question(rag_client, planned_session)
    detail = replay(rag_client, events)
    assert detail["run"]["status"] == AgentRunStatus.FAILED
    assert detail["steps"][-1]["status"] == AgentStepStatus.FAILED and detail["tool_calls"] == []
    assert search_stub.call_args.args[3] == QUESTION
    assert events[-1][0] == "completed"


# 做什么：在 SSE 开始取材时模拟浏览器断开套接字
# 入参：包装真实对话生成器的 ASGI 响应对象
# 返回：无；发送失败时由流式响应抛断开异常
async def disconnect_during_brief(response):
    # 做什么：在第一个工序帧发送时返回传输失败
    # 入参：响应体或响应头的 ASGI 消息
    # 返回：无；第一个编排工序帧触发 OSError
    async def disconnect_on_step(message):
        if b"event: agent_step\n" in message.get("body", b""):
            raise OSError("客户端断开")

    return await response({"type": "http", "asgi": {"spec_version": "2.4"}}, unused_receive, disconnect_on_step)


# 做什么：确认浏览器断开让工单和助手消息都进入终态
# 入参：选计划的会话、隔离库和阻塞式取材模型
# 返回：无；工单或消息仍运行时失败
def test_disconnect_marks_run_interrupted(planned_session, file_chat_sessions, monkeypatch):
    monkeypatch.setattr(agent_pipeline, "request_brief", stalled_brief)
    turn = prepare_turn(file_chat_sessions, OWNER_ID, planned_session, str(uuid4()), QUESTION)
    response = ClosingStreamingResponse(chat_stream.stream_turn(file_chat_sessions, turn))
    with pytest.raises(ClientDisconnect):
        asyncio.run(disconnect_during_brief(response))
    with file_chat_sessions() as db_session:
        run_id = db_session.scalar(select(AgentRun.id).where(AgentRun.request_id == turn.request_id))
    detail = agent_runs.load_run_detail(file_chat_sessions, OWNER_ID, run_id)
    assert detail["run"]["status"] == AgentRunStatus.INTERRUPTED
    assert [step["status"] for step in detail["steps"]] == [AgentStepStatus.FAILED]
    assert history_items(file_chat_sessions, planned_session)[-1]["status"] == "interrupted"


# 做什么：核对回放端点的顺序与本人隔离
# 入参：已触发编排的本人会话、鉴权客户端及外部替身
# 返回：无；非本人、空编号或工序顺序有误时失败
def test_replay_endpoint_only_exposes_owner(rag_client, planned_session, brief_model, search_stub, recorded_generation):
    events = submit_question(rag_client, planned_session)
    detail = replay(rag_client, events)
    run_id = detail["run"]["id"]
    assert [step["seq"] for step in detail["steps"]] == [1, 2, 3, 4]
    assert "error_code" not in detail["run"]
    foreign_headers = {"Authorization": f"Bearer {create_access_token(OTHER_USER_ID)}"}
    foreign = rag_client.get(f"/chat/runs/{run_id}", headers=foreign_headers)
    missing = rag_client.get(f"/chat/runs/{run_id + 1}")
    assert [(response.status_code, response.json()["code"]) for response in (foreign, missing)] == [(404, 7001)] * 2


# 做什么：确认零命中仍生成回答，工单降级，起草不存档且核对跳过
# 入参：已选计划、隔离库、空检索结果、取材与生成替身
# 返回：无；空提示、引用、存档或工单工序状态不符时失败
def test_zero_hits_keeps_empty_notice_and_degrades(
    rag_client, planned_session, file_chat_sessions, brief_model, search_stub, recorded_generation,
):
    search_stub.return_value = []
    events = submit_question(rag_client, planned_session)
    assert "references" not in [name for name, _ in events] and events[-1][0] == "completed"
    assert "本次在所选知识库中没有检索到相关资料。" in recorded_generation[1][0][-1]["content"]
    detail = replay(rag_client, events)
    done_event = dict(events)["agent_done"]
    assert (detail["run"]["status"], detail["run"]["degrade_reason"]) == (AgentRunStatus.DEGRADED, EMPTY_EVIDENCE)
    assert detail["run"]["evidence_count"] == done_event["evidence_count"] == 0
    assert detail["steps"][1]["status"] == AgentStepStatus.SUCCEEDED
    assert detail["steps"][1]["summary"] == "取证完成：未命中资料"
    assert (done_event["status"], done_event["degrade_reason"], done_event["step_count"]) == (
        AgentRunStatus.DEGRADED, EMPTY_EVIDENCE, 4,
    )
    draft = detail["steps"][2]
    content = dict(events)["delta"]["content"]
    assert draft["artifact_id"] is None and done_event["artifact_id"] is None
    assert draft["summary"] == DRAFT_UNARCHIVED_NO_EVIDENCE.format(characters=len(content))
    assert artifact_count(file_chat_sessions) == 0
    verification = detail["steps"][3]
    assert (verification["role"], verification["status"]) == (AgentRole.VERIFY, AgentStepStatus.SKIPPED)
    assert verification["summary"] == "核对跳过：本轮没有可核对资料"


# 做什么：确认回答写了超出资料条数的编号时，工单按越界降级而不是记成功
# 入参：已选计划、单条命中、取材替身与只会写 [5] 的生成替身
# 返回：无；工单仍成功、原因丢失或核对摘要不报越界时失败
def test_out_of_range_citation_degrades_run(rag_client, planned_session, brief_model, search_stub, monkeypatch):
    # 只给一条资料却写 [5]，复现实跑里 cite-04/cite-06 的越界形态。
    async def answer_with_missing_mark(history, question):
        yield ModelChunk.model_validate({
            "choices": [{"delta": {"content": "按段记录温度[5]。"}, "finish_reason": "stop"}],
        })

    monkeypatch.setattr(chat_stream, "stream_model", answer_with_missing_mark)
    events = submit_question(rag_client, planned_session)
    detail = replay(rag_client, events)
    assert (detail["run"]["status"], detail["run"]["degrade_reason"]) == (
        AgentRunStatus.DEGRADED, CITATION_OUT_OF_RANGE)
    # 一条资料都没被引用，所以摘要同时报"未引用"。
    assert detail["steps"][3]["summary"] == "核对完成：1 处引用无对应资料，1 条资料未引用"
    assert dict(events)["agent_done"]["degrade_reason"] == CITATION_OUT_OF_RANGE


# 做什么：验证编排按计划多库检索时引用编号连续，不只依赖关闭编排后的路径
# 入参：关联两个库的计划、按库返回不同切片的检索替身
# 返回：无；引用编号断档或库范围丢失时失败
def test_pipeline_multi_base_reference_numbering(rag_client, planned_session, brief_model, search_stub,
                                                 recorded_generation):
    first = search_stub.return_value[0]
    second = {**first, "chunk_id": 19, "document_id": 10, "heading_path": "设备参考 > 第1段"}
    hits_by_base = {OWN_BASE_ID: first, SECOND_BASE_ID: second}
    scopes = []

    # 做什么：按库列表返回各自切片，并记录每次查询范围
    # 入参：标准全文检索参数
    # 返回：范围内的候选切片
    def search_by_scope(db_session, owner_id, base_ids, question, top_k, *, candidate_limit=None):
        scopes.append(tuple(base_ids))
        return [hits_by_base[base_id] for base_id in base_ids]

    search_stub.side_effect = search_by_scope
    events = submit_question(rag_client, planned_session)
    items = dict(events)["references"]["items"]
    assert [item["index"] for item in items] == [1, 2]
    assert {item["chunk_id"] for item in items} == {first["chunk_id"], 19}
    assert set(scopes) == {(SECOND_BASE_ID, OWN_BASE_ID)}
    assert all(mark in recorded_generation[1][0][-1]["content"] for mark in ("[1]", "[2]"))


# 做什么：验证主模型失败后先结束起草和工单，再沿用对话错误事件
# 入参：已选计划的会话、隔离库、检索替身和故障模型
# 返回：无；出现存档或错误终态时断言失败
def test_draft_model_failure_keeps_error_event(
    rag_client, planned_session, file_chat_sessions, brief_model, search_stub, monkeypatch,
):
    monkeypatch.setattr(chat_stream, "stream_model", broken_model)
    events = submit_question(rag_client, planned_session)
    assert [name for name, _ in events[-3:]] == ["agent_step", "agent_done", "error"]
    step, done = events[-3][1], events[-2][1]
    assert (step["seq"], step["status"], step["summary"]) == (3, "failed", DRAFT_FAILED)
    assert done["status"] == AgentRunStatus.FAILED and done["step_count"] == 3
    assert step["artifact_id"] is None and done["artifact_id"] is None
    assert artifact_count(file_chat_sessions) == 0 and "completed" not in dict(events)


# 做什么：核对成果超长只跳过存档，回答和起草仍完成
# 入参：已选计划的会话、隔离库、替身及长度限制
# 返回：无；回答被改为失败、生成了超长成果或摘要错误时断言失败
def test_long_draft_completes_without_archive(
    rag_client, planned_session, file_chat_sessions, brief_model, search_stub, recorded_generation, monkeypatch,
):
    monkeypatch.setattr(plan_artifacts, "ARTIFACT_CONTENT_LENGTH", 1)
    events = submit_question(rag_client, planned_session)
    step = next(payload for name, payload in events if name == "agent_step" and payload["seq"] == 3 and payload["status"] == "ok")
    done = dict(events)["agent_done"]
    content = dict(events)["delta"]["content"]
    assert step["summary"] == DRAFT_UNARCHIVED.format(characters=len(content)) and step["status"] == "ok"
    assert step["artifact_id"] is None and done["artifact_id"] is None
    assert done["status"] == AgentRunStatus.SUCCEEDED and events[-1][0] == "completed"
    assert artifact_count(file_chat_sessions) == 0


# 做什么：核对零命中后起草失败时工单仍保留降级原因
# 入参：已选计划的会话、空检索结果与故障模型
# 返回：SSE、回放或起草工序与失败契约不符时断言失败
def test_failed_draft_preserves_empty_evidence_reason(
    rag_client, planned_session, brief_model, search_stub, monkeypatch,
):
    search_stub.return_value = []
    monkeypatch.setattr(chat_stream, "stream_model", broken_model)
    events = submit_question(rag_client, planned_session)
    step, done = events[-3][1], dict(events)["agent_done"]
    assert (step["seq"], step["status"], step["summary"]) == (3, "failed", DRAFT_FAILED)
    assert (done["status"], done["degrade_reason"]) == (AgentRunStatus.FAILED, EMPTY_EVIDENCE)
    assert replay(rag_client, events)["run"]["degrade_reason"] == EMPTY_EVIDENCE


# 做什么：替主模型输出带一条有效引用的完整回答
# 入参：模型历史和问题，替身无需读取
# 返回：带结束原因的回答片段
async def cited_model(history, question):
    yield ModelChunk.model_validate({
        "choices": [{"delta": {"content": "按段记录温度[1]。"}, "finish_reason": "stop"}],
    })


# 做什么：验证核对第四步读取实际引用编号并保存逐条判定
# 入参：已选计划的会话、有效命中和引用正文替身
# 返回：无；核对状态、回放报告、SSE 顺序或实际工序数不符时失败
def test_verification_checks_numbered_references(rag_client, planned_session, brief_model, search_stub, monkeypatch):
    monkeypatch.setattr(chat_stream, "stream_model", cited_model)
    events = submit_question(rag_client, planned_session)
    verification = replay(rag_client, events)["steps"][3]
    assert (verification["role"], verification["status"]) == (AgentRole.VERIFY, AgentStepStatus.SUCCEEDED)
    assert verification["summary"] == "核对完成：1 条引用均有据"
    assert verification["artifact_id"] is None
    report = json.loads(verification["detail"])
    assert (report["kind"], report["total"], report["supported"]) == ("citation", 1, 1)
    assert report["verdicts"] == [{"index": 1, "verdict": "supported", "at": "按段记录温度"}]
    assert [(name, payload.get("seq")) for name, payload in events[-4:]] == [
        ("agent_step", 4), ("agent_step", 4), ("agent_done", None), ("completed", None),
    ]
    assert dict(events)["agent_done"]["step_count"] == 4


# 做什么：确认本轮取证零命中时，成果回流引用不参与核对或触发存档
# 入参：选好计划的会话、隔离库、空检索结果和历史成果候选替身
# 返回：无；成果引用、回放、终态事件或存档状态不符时失败
def test_no_evidence_skips_verification_despite_artifact_reference(
    rag_client, planned_session, file_chat_sessions, brief_model, search_stub, monkeypatch,
):
    search_stub.return_value = []
    prior_hit = artifact_hit(7, 0.9, "历史回答：按段记录温度。")
    monkeypatch.setattr(context, "_fetch_artifact_hits", Mock(return_value=[prior_hit]))
    monkeypatch.setattr(chat_stream, "stream_model", cited_model)
    collect_verdicts = Mock(wraps=agent_verify.collect_verdicts)
    monkeypatch.setattr(agent_verify, "collect_verdicts", collect_verdicts)
    events = submit_question(rag_client, planned_session)
    frames = dict(events)
    reference, = frames["references"]["items"]
    assert (reference["index"], reference["source_kind"], reference["artifact_id"]) == (
        1, ReferenceSource.ARTIFACT, prior_hit["artifact_id"],
    )
    content = frames["delta"]["content"]
    assert "[1]" in content
    detail = replay(rag_client, events)
    run = detail["run"]
    assert (run["status"], run["degrade_reason"], run["evidence_count"]) == (AgentRunStatus.DEGRADED, EMPTY_EVIDENCE, 0)
    draft, verification = detail["steps"][2:4]
    assert verification["status"] == AgentStepStatus.SKIPPED
    assert verification["summary"] == VERIFY_SKIPPED_NO_EVIDENCE and verification["detail"] is None
    collect_verdicts.assert_not_called()
    assert draft["artifact_id"] is None and frames["agent_done"]["artifact_id"] is None
    assert draft["summary"] == DRAFT_UNARCHIVED_NO_EVIDENCE.format(characters=len(content))
    assert artifact_count(file_chat_sessions) == 0
    assert frames["agent_done"]["step_count"] == 4 and events[-1][0] == "completed"
    expected_tail = [(3, "ok"), (4, "running"), (4, "skipped")]
    assert [(step["seq"], step["status"]) for _, step in events[-5:-2]] == expected_tail
