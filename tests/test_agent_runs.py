"""验证工单存取、字段快照与幂等收尾。"""
import json
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.core.agent import AgentRole, AgentRunKind, AgentRunStatus, AgentStepStatus
from app.models.agent import AgentRun, AgentStep, AgentToolCall
from app.services.agent_runs import finish_run, finish_step, load_run_detail, record_tool_call, start_run, start_step
from tests.chat_support import chat_sessions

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
