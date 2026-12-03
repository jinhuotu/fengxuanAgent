"""验证工单存取、字段快照与幂等收尾。"""
import asyncio
import json
from time import monotonic
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from starlette.requests import ClientDisconnect

from app.core.agent import DRAFT_ARCHIVED, DRAFT_FAILED, DRAFT_INTERRUPTED, DRAFT_SEQUENCE, DRAFT_UNARCHIVED
from app.core.agent import AgentRole, AgentRunKind, AgentRunStatus, AgentStepStatus
from app.core.chat import MessageStatus
from app.core.plan import ARTIFACT_FALLBACK_TITLE, ARTIFACT_QUESTION_TITLE_LENGTH, ArtifactSource
from app.core.security import create_access_token
from app.llm.client import ModelChunk
from app.models.agent import AgentRun, AgentStep, AgentToolCall
from app.models.chat import ChatMessage
from app.models.plan import PlanArtifact
from app.schemas.chat import PreparedTurn, TurnResult
from app.services import agent_draft, chat_stream
from app.services.agent_pipeline import PipelineOutcome
from app.services.agent_runs import finish_run, finish_step, load_run_detail, record_tool_call, start_run, start_step
from app.services.chat_turns import prepare_turn
from app.utils.sse import ClosingStreamingResponse
from tests.chat_support import chat_sessions, file_chat_sessions, history_items
from tests.test_agent_pipeline import artifact_count, brief_model, planned_session, replay
from tests.test_chat_knowledge import (
    OTHER_USER_ID, QUESTION, rag_client, recorded_generation, search_stub, submit_question,
)
from tests.test_chat_multi_base import linked_plan
from tests.test_chat_stream import completed_model, disconnect_response

OWNER_ID = 1
SESSION_ID = 3
ASSISTANT_ID = 4
PROJECT_ID = 5
PROJECT_TITLE = "发布计划"
BASE_IDS = [41, 42]


# 做什么：保存一张正在运行的测试工单
# 入参：隔离数据库会话工厂
# 返回：工单及对应的对话请求编号
@pytest.fixture
def running_agent_run(chat_sessions):
    request_id = str(uuid4())
    run_id = start_run(chat_sessions, OWNER_ID, SESSION_ID, request_id, ASSISTANT_ID,
                       PROJECT_ID, PROJECT_TITLE, BASE_IDS)
    return run_id, request_id


# 做什么：逐项检查工单、工序和工具写入的字段
# 入参：隔离数据库会话工厂和运行中的工单
# 返回：无；状态、归属、用量或任一快照字段不符时失败
def test_agent_records_store_expected_fields(chat_sessions, running_agent_run):
    run_id, request_id = running_agent_run
    step_id = start_step(chat_sessions, run_id, OWNER_ID, 1, AgentRole.BRIEF, detail="[]")
    call_id = record_tool_call(chat_sessions, run_id, step_id, OWNER_ID, "search_documents", "库[41,42]", 5, 9,
                               AgentStepStatus.FAILED, error_code=7)
    finish_step(chat_sessions, step_id, AgentStepStatus.SUCCEEDED, "已完成", elapsed_ms=11, error_code=8,
                prompt_tokens=22, completion_tokens=10)
    finish_run(chat_sessions, run_id, AgentRunStatus.DEGRADED, "brief_invalid", 5, 13, 22, 10, 9)
    with chat_sessions() as db_session:
        run = db_session.get(AgentRun, run_id)
        step = db_session.get(AgentStep, step_id)
        call = db_session.get(AgentToolCall, call_id)
        assert (run.owner_id, run.session_id, run.request_id, run.assistant_id) == (
            OWNER_ID, SESSION_ID, request_id, ASSISTANT_ID,
        )
        assert (run.kind, run.project_id, run.project_title, json.loads(run.scope_bases)) == (
            AgentRunKind.REPORT, PROJECT_ID, PROJECT_TITLE, BASE_IDS,
        )
        assert (run.status, run.degrade_reason, run.step_count, run.evidence_count, run.elapsed_ms) == (
            AgentRunStatus.DEGRADED, "brief_invalid", 1, 5, 13,
        )
        assert (run.prompt_tokens, run.completion_tokens, run.error_code) == (22, 10, 9)
        assert (step.owner_id, step.seq, step.role, step.attempt) == (OWNER_ID, 1, AgentRole.BRIEF, 1)
        assert (step.status, step.summary, step.detail, step.elapsed_ms) == (AgentStepStatus.SUCCEEDED, "已完成", "[]", 11)
        assert (step.prompt_tokens, step.completion_tokens, step.error_code) == (22, 10, 8)
        assert (call.run_id, call.step_id, call.owner_id, call.name) == (run_id, step_id, OWNER_ID, "search_documents")
        assert (call.params, call.result_count, call.elapsed_ms, call.status, call.error_code) == (
            "库[41,42]", 5, 9, AgentStepStatus.FAILED, 7,
        )


# 做什么：验证重放排序依据各自契约，并拒绝越权
# 入参：隔离会话工厂和运行中的工单
# 返回：无；使用插入顺序代替工序号或越权时失败
def test_load_run_detail_sorts_and_checks_owner(chat_sessions, running_agent_run):
    run_id, _request_id = running_agent_run
    retrieve_id = start_step(chat_sessions, run_id, OWNER_ID, 2, AgentRole.RETRIEVE)
    brief_id = start_step(chat_sessions, run_id, OWNER_ID, 1, AgentRole.BRIEF)
    first_id = record_tool_call(chat_sessions, run_id, retrieve_id, OWNER_ID, "search_documents", "首次", 1, 2)
    second_id = record_tool_call(chat_sessions, run_id, retrieve_id, OWNER_ID, "search_documents", "第二次", 3, 4)
    detail = load_run_detail(chat_sessions, OWNER_ID, run_id)
    assert [step["id"] for step in detail["steps"]] == [brief_id, retrieve_id]
    assert [call["id"] for call in detail["tool_calls"]] == [first_id, second_id]
    assert load_run_detail(chat_sessions, OWNER_ID + 1, run_id) is None
    assert load_run_detail(chat_sessions, OWNER_ID, run_id + 1) is None


# 做什么：验证同一工单重复终结时第一次的状态和证据数不被覆盖
# 入参：隔离会话工厂和运行中的工单
# 返回：无；后续终态覆盖成功工单时失败
def test_finish_run_is_idempotent(chat_sessions, running_agent_run):
    run_id, _request_id = running_agent_run
    finish_run(chat_sessions, run_id, AgentRunStatus.SUCCEEDED, evidence_count=1, elapsed_ms=30)
    finish_run(chat_sessions, run_id, AgentRunStatus.INTERRUPTED, elapsed_ms=31)
    run = load_run_detail(chat_sessions, OWNER_ID, run_id)["run"]
    assert (run["status"], run["evidence_count"], run["elapsed_ms"]) == (AgentRunStatus.SUCCEEDED, 1, 30)


# 做什么：验证同一顺序不能重复登记，而且失败的事务不增加工序数
# 入参：隔离会话工厂和运行中的工单
# 返回：无；唯一约束或工序数不正确时失败
def test_duplicate_step_rolls_back_step_count(chat_sessions, running_agent_run):
    run_id, _request_id = running_agent_run
    start_step(chat_sessions, run_id, OWNER_ID, 1, AgentRole.BRIEF)
    with pytest.raises(IntegrityError):
        start_step(chat_sessions, run_id, OWNER_ID, 1, AgentRole.BRIEF)
    detail = load_run_detail(chat_sessions, OWNER_ID, run_id)
    assert detail["run"]["step_count"] == len(detail["steps"]) == 1


# 做什么：模拟主模型完成并报告有别于取材的令牌数
# 入参：模型消息与问题，替身不读取
# 返回：一个完整回答片段和用量
async def model_with_usage(history, question):
    yield ModelChunk.model_validate({
        "choices": [{"finish_reason": "stop", "delta": {"content": "完成发布检查。"}}],
        "usage": {"prompt_tokens": 140, "completion_tokens": 41},
    })


# 做什么：核对工序、回放、成果、回答及两种模型用量的落库结果
# 入参：已选计划的会话、隔离库与两阶段模型和检索替身
# 返回：无；来源、正文、成果编号或单位用量串用时断言失败
def test_archived_draft_matches_saved_answer(
    rag_client, planned_session, file_chat_sessions, brief_model, search_stub, monkeypatch,
):
    monkeypatch.setattr(chat_stream, "stream_model", model_with_usage)
    events = submit_question(rag_client, planned_session)
    step = next(payload for name, payload in events if name == "agent_step" and payload["seq"] == 3 and payload["status"] == "ok")
    done = dict(events)["agent_done"]
    artifact_id = step["artifact_id"]
    assert artifact_id is not None and artifact_id == done["artifact_id"]
    detail = replay(rag_client, events)
    draft = detail["steps"][2]
    assert [row["artifact_id"] for row in detail["steps"]] == [None, None, artifact_id, None]
    assert (draft["prompt_tokens"], draft["completion_tokens"]) == (140, 41)
    assert (detail["run"]["prompt_tokens"], detail["run"]["completion_tokens"]) == (75, 29)
    with file_chat_sessions() as db_session:
        row = db_session.get(PlanArtifact, artifact_id)
        answer = db_session.get(ChatMessage, detail["run"]["assistant_id"])
        assert row.project_id == detail["run"]["project_id"] and row.source_message_id == answer.id
        assert row.source_session_id == planned_session and row.source_kind == ArtifactSource.CHAT
        assert row.content == answer.content and answer.status == MessageStatus.COMPLETED
        assert step["summary"] == DRAFT_ARCHIVED.format(characters=len(answer.content))


# 做什么：在主回答首个正文片段发送时断开真实 ASGI 响应
# 入参：已选计划的会话、隔离库与生成替身
# 返回：无；仍留运行状态或提交成果时断言失败
def test_disconnect_during_draft_marks_run_interrupted(
    planned_session, file_chat_sessions, brief_model, search_stub, monkeypatch,
):
    monkeypatch.setattr(chat_stream, "stream_model", completed_model)
    turn = prepare_turn(file_chat_sessions, OWNER_ID, planned_session, str(uuid4()), QUESTION)
    response = ClosingStreamingResponse(chat_stream.stream_turn(file_chat_sessions, turn))
    with pytest.raises(ClientDisconnect):
        asyncio.run(disconnect_response(response))
    with file_chat_sessions() as db_session:
        run_id = db_session.scalar(select(AgentRun.id).where(AgentRun.request_id == turn.request_id))
    detail = load_run_detail(file_chat_sessions, OWNER_ID, run_id)
    draft = detail["steps"][2]
    assert (draft["status"], draft["summary"], draft["artifact_id"]) == (AgentStepStatus.FAILED, DRAFT_INTERRUPTED, None)
    assert detail["run"]["status"] == AgentRunStatus.INTERRUPTED and artifact_count(file_chat_sessions) == 0
    assert history_items(file_chat_sessions, planned_session)[-1]["status"] == "interrupted"


# 做什么：刷新对话历史并核对工单编号、分页以及归属
# 入参：已选计划的会话、登录客户端和外部依赖替身
# 返回：无；角色混淆、越权或历史与结果接口不一致时断言失败
def test_chat_history_carries_assistant_run_id(
    rag_client, planned_session, brief_model, search_stub, recorded_generation,
):
    events = submit_question(rag_client, planned_session)
    run_id = dict(events)["agent_run"]["run_id"]
    url = f"/chat/sessions/{planned_session}/messages"
    items = rag_client.get(url).json()["data"]["items"]
    assert [(item["role"], item["agent_run_id"]) for item in items] == [("user", None), ("assistant", run_id)]
    assistant_page = rag_client.get(url, params={"page_size": 1}).json()["data"]
    assert assistant_page["items"] == [items[1]] and assistant_page["total"] == 2
    request_id = dict(events)["started"]["request_id"]
    lookup = rag_client.get(f"/chat/sessions/{planned_session}/requests/{request_id}").json()["data"]
    assert lookup["answer"]["agent_run_id"] == run_id and lookup["question"]["agent_run_id"] is None
    foreign_headers = {"Authorization": f"Bearer {create_access_token(OTHER_USER_ID)}"}
    assert rag_client.get(url, headers=foreign_headers).status_code == 404


# 做什么：确认已结束的工序不能被重新收尾或写入成果
# 入参：隔离库、已登记工单及 pytest 替换工具
# 返回：无；重复修改或调用成果服务时断言失败
def test_already_finished_draft_is_not_archived(chat_sessions, running_agent_run, monkeypatch):
    run_id, request_id = running_agent_run
    step_id = start_step(chat_sessions, run_id, OWNER_ID, DRAFT_SEQUENCE, AgentRole.DRAFT)
    assert finish_step(chat_sessions, step_id, AgentStepStatus.FAILED, DRAFT_FAILED)
    archive = Mock()
    monkeypatch.setattr(agent_draft, "create_artifact_from_message", archive)
    now = monotonic()
    outcome = PipelineOutcome(run_id=run_id, pending_close=True, run_started_at=now,
                              draft=agent_draft.DraftSpan(step_id, now))
    turn = PreparedTurn(user_id=OWNER_ID, session_id=SESSION_ID, request_id=request_id, assistant_id=ASSISTANT_ID,
                        history_version=0, content=QUESTION, plan_project_id=PROJECT_ID)
    result = TurnResult(status=MessageStatus.COMPLETED, content="已经生成。")
    events = agent_draft.finalize_draft(chat_sessions, turn, result, True, outcome)
    assert [name for name, _ in events] == ["agent_done"]
    assert events[0][1]["status"] == AgentRunStatus.FAILED
    archive.assert_not_called()
    assert load_run_detail(chat_sessions, OWNER_ID, run_id)["steps"][0]["summary"] == DRAFT_FAILED


# 做什么：验证回答落库失败时禁止启动自动存档
# 入参：已选计划的会话、隔离库、模型与失败的落库替身
# 返回：无；调用成果服务或输出 completed 时断言失败
def test_failed_answer_persistence_never_archives(
    rag_client, planned_session, brief_model, search_stub, recorded_generation, monkeypatch,
):
    monkeypatch.setattr(chat_stream, "finish_turn", Mock(side_effect=SQLAlchemyError("写入失败")))
    archive = Mock()
    monkeypatch.setattr(agent_draft, "create_artifact_from_message", archive)
    events = submit_question(rag_client, planned_session)
    assert [name for name, _ in events[-3:]] == ["agent_step", "agent_done", "error"]
    assert events[-3][1]["summary"] == DRAFT_FAILED and events[-2][1]["status"] == AgentRunStatus.FAILED
    archive.assert_not_called()


# 做什么：验证关联写入失败时撤销本次成果，仍正常完成回答
# 入参：已选计划的会话、隔离库、替身及注入的关联失败
# 返回：无；出现孤立的有效成果或错误完成状态时断言失败
def test_draft_link_failure_retires_unlinked_archive(
    rag_client, planned_session, file_chat_sessions, brief_model, search_stub, recorded_generation, monkeypatch,
):
    monkeypatch.setattr(agent_draft, "link_step_artifact", Mock(side_effect=SQLAlchemyError("写入失败")))
    events = submit_question(rag_client, planned_session)
    step = next(payload for name, payload in events if name == "agent_step" and payload["seq"] == 3 and payload["status"] == "ok")
    done = dict(events)["agent_done"]
    content = dict(events)["delta"]["content"]
    assert step["status"] == "ok" and step["summary"] == DRAFT_UNARCHIVED.format(characters=len(content))
    assert done["artifact_id"] is None and events[-1][0] == "completed"
    assert artifact_count(file_chat_sessions) == 0


# 做什么：核对自动存档标题去掉标题符号和引用标注
# 入参：无，直接调用纯函数
# 返回：无；标题残留噪声、超出上限或空内容未兜底时断言失败
def test_draft_title_strips_marks():
    assert agent_draft.draft_title("## 本周工作汇报 [1][2]\n正文") == "本周工作汇报"
    assert agent_draft.draft_title("\n\n* 发布检查完成。") == "发布检查完成。"
    assert agent_draft.draft_title("   " + "很长" * 40) == ARTIFACT_FALLBACK_TITLE
    assert agent_draft.draft_title("  \n ") == ARTIFACT_FALLBACK_TITLE
    assert agent_draft.draft_title("根据资料，可以这样写：\n正文", "起草验证计划") == "起草验证计划 · 汇报草稿"
    assert agent_draft.draft_title("根据资料，可以这样写：\n正文") == ARTIFACT_FALLBACK_TITLE


# 做什么：确认成果标题优先取用户提问，同一个回答配不同提问得到不同标题
# 入参：无，直接调用纯函数
# 返回：标题仍取正文首行、或不同提问撞成同一标题时失败
def test_draft_title_prefers_question():
    content = "## 结论\n这个项目的代码按职责分为六个包。"
    assert agent_draft.draft_title(content, "", "这个项目分成哪几层，每层负责什么？") == "这个项目分成哪几层，每层负责什么"
    assert agent_draft.draft_title(content, "", "我最近有哪些成果？") == "我最近有哪些成果"
    # 没有提问时仍取正文首行，老行为不许变
    assert agent_draft.draft_title(content, "", "") == "结论"


# 做什么：确认超长提问被截到上限并加省略号
# 入参：无，直接调用纯函数
# 返回：长度不是上限加一、或结尾没有省略号时失败
def test_draft_title_truncates_long_question():
    title = agent_draft.draft_title("## 结论", "", "请帮我详细讲一下" * 10)
    assert len(title) == ARTIFACT_QUESTION_TITLE_LENGTH + 1
    assert title.endswith("…")
