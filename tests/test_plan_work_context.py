"""隔离验证工作背景：空态裁剪、按计划收窄、不可见计划与预算降级。"""
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from unittest.mock import Mock

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.core.plan import WORK_CONTEXT_LIMIT, PlanStatus
from app.llm.tokens import estimate_request_tokens
from app.models.plan import IS_DELETED, PlanArtifact, PlanDailyLog, PlanProject, PlanTask
from app.rag.context import ReferenceBundle, compose_question
from app.schemas.chat import ContextCandidates
from app.services import plan_work_context
from app.services.chat_budget import plan_context
from app.services.plan_common import plan_today


# 做什么：统计概览调用发出的查询
# 入参：已绑定隔离引擎的会话
# 返回：已观察的语句类型；离开时移除监听器
@contextmanager
def count_overview_queries(plan_session: Session) -> Iterator[list[str]]:
    statements = []

    # 做什么：记录实际发出的语句类型
    # 入参：SQLAlchemy 执行事件携带的连接、游标、SQL、参数、上下文及多笔标记
    # 返回：无；将 SQL 动词追加到观测列表
    def record_statement(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.split()[0])

    event.listen(plan_session.bind, "before_cursor_execute", record_statement)
    try:
        yield statements
    finally:
        event.remove(plan_session.bind, "before_cursor_execute", record_statement)


# 做什么：验证工作背景空态、失败降级和按完整行裁剪
# 入参：隔离会话和替换工具
# 返回：无；产生半行、超限或泄漏异常时失败
def test_work_context_uses_bounded_lines(plan_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions = sessionmaker(bind=plan_session.bind)
    today = plan_today()
    assert plan_work_context.load_work_context(sessions, 1, today) == ""
    plan_session.add_all(PlanTask(owner_id=1, title="字" * 120, due_date=today) for _ in range(5))
    plan_session.add_all(PlanProject(owner_id=1, title="项" * 80, status=2) for _ in range(5))
    plan_session.commit()
    monkeypatch.setattr(plan_work_context, "WORK_CONTEXT_LIMIT", 700)
    background = plan_work_context.load_work_context(sessions, 1, today)
    assert len(background) <= min(700, WORK_CONTEXT_LIMIT)
    assert background.splitlines()[-1].endswith("（今天到期）")
    assert "进行中计划" not in background
    plan_session.close()
    monkeypatch.setattr(plan_work_context, "_read_work_context", Mock(side_effect=RuntimeError("模拟失败")))
    assert plan_work_context.load_work_context(sessions, 1, today) == ""


# 做什么：准备两个计划各自的任务和成果，以及独立任务和本人今日记录
# 入参：隔离会话和东八区日期
# 返回：计划甲编号，供测试选择计划和未选计划两种口径
def seed_work_context_plans(plan_session: Session, today: date) -> int:
    plan_a = PlanProject(owner_id=1, title="计划甲", status=PlanStatus.ACTIVE)
    plan_b = PlanProject(owner_id=1, title="计划乙", status=PlanStatus.ACTIVE)
    plan_session.add_all([plan_a, plan_b])
    plan_session.flush()
    plan_a_id = plan_a.id
    plan_session.add_all([
        PlanTask(owner_id=1, project_id=plan_a.id, title="甲的今日任务", due_date=today),
        PlanTask(owner_id=1, project_id=plan_b.id, title="乙的今日任务", due_date=today),
        PlanTask(owner_id=1, title="独立待办", due_date=today),
        PlanArtifact(owner_id=1, project_id=plan_a.id, title="甲成果", content="甲"),
        PlanArtifact(owner_id=1, project_id=plan_b.id, title="乙成果", content="乙"),
        PlanDailyLog(owner_id=1, log_date=today, note="日报只显示状态"),
    ])
    plan_session.commit()
    return plan_a_id


# 做什么：确认选中计划后按该计划显示任务、进度和成果
# 入参：隔离会话和用于触发任务计数的替换工具
# 返回：无；串入其他计划、漏掉今日记录或任务总数不符时失败
def test_work_context_scopes_to_current_plan(plan_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions = sessionmaker(bind=plan_session.bind)
    today = plan_today()
    plan_a_id = seed_work_context_plans(plan_session, today)
    monkeypatch.setattr(plan_work_context, "WORK_CONTEXT_TASK_LIMIT", 1)
    background = plan_work_context.load_work_context(sessions, 1, today, plan_a_id)
    assert "甲的今日任务" in background
    assert "乙的今日任务" not in background
    assert "独立待办" not in background
    assert "今日与逾期未完成任务（1）" in background
    assert "进行中计划（1）：计划甲 0%（0/1）" in background
    assert "计划乙" not in background
    assert "甲成果" in background
    assert "乙成果" not in background
    assert "今日记录：已填写" in background
    assert "日报只显示状态" not in background


# 做什么：确认计划没有任务时进度文案是"暂无任务"，而不是 0%（0/0）
# 入参：隔离会话
# 返回：出现 0%（0/0）或没有计划行时失败
def test_work_context_reports_no_tasks(plan_session: Session) -> None:
    sessions = sessionmaker(bind=plan_session.bind)
    today = plan_today()
    empty_plan = PlanProject(owner_id=1, title="空计划", status=PlanStatus.ACTIVE)
    plan_session.add(empty_plan)
    plan_session.commit()
    background = plan_work_context.load_work_context(sessions, 1, today, empty_plan.id)
    assert "进行中计划（1）：空计划 暂无任务" in background
    assert "0%（0/0）" not in background


# 做什么：确认未选计划时只查询本人的任务和今日记录
# 入参：含两个计划及独立待办的隔离会话
# 返回：无；出现计划或成果、缺少待办或多查表时失败
def test_work_context_without_plan_hides_plans_and_artifacts(plan_session: Session) -> None:
    sessions = sessionmaker(bind=plan_session.bind)
    today = plan_today()
    seed_work_context_plans(plan_session, today)
    with count_overview_queries(plan_session) as statements:
        background = plan_work_context.load_work_context(sessions, 1, today)
    assert "进行中计划" not in background
    assert "最近成果" not in background
    assert "甲成果" not in background
    assert "乙成果" not in background
    assert "甲的今日任务" in background
    assert "乙的今日任务" in background
    assert "独立待办" in background
    assert "今日记录：已填写" in background
    assert statements == ["SELECT", "SELECT"]


# 做什么：确认不可见计划静默返回空背景
# 入参：隔离会话和日志替换工具
# 返回：无；不存在、已删除或他人的计划有背景或产生告警时失败
def test_work_context_skips_invisible_plan(plan_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions = sessionmaker(bind=plan_session.bind)
    today = plan_today()
    logger = Mock()
    monkeypatch.setattr(plan_work_context, "logger", logger)
    assert plan_work_context.load_work_context(sessions, 1, today, 999999) == ""
    deleted = PlanProject(owner_id=1, title="已删计划", status=PlanStatus.ACTIVE, is_deleted=IS_DELETED)
    foreign = PlanProject(owner_id=2, title="他人计划", status=PlanStatus.ACTIVE)
    plan_session.add_all([deleted, foreign])
    plan_session.commit()
    assert plan_work_context.load_work_context(sessions, 1, today, deleted.id) == ""
    assert plan_work_context.load_work_context(sessions, 1, today, foreign.id) == ""
    logger.warning.assert_not_called()


# 做什么：确认暂停计划仍显示该计划的任务
# 入参：用于准备暂停计划和今日任务的隔离会话
# 返回：无；任务缺失或错误显示进行中计划进度时失败
def test_work_context_lists_paused_plan_without_progress(plan_session: Session) -> None:
    sessions = sessionmaker(bind=plan_session.bind)
    today = plan_today()
    paused = PlanProject(owner_id=1, title="暂停计划", status=PlanStatus.PAUSED)
    plan_session.add(paused)
    plan_session.flush()
    plan_session.add(PlanTask(owner_id=1, project_id=paused.id, title="暂停计划的任务", due_date=today))
    plan_session.commit()
    background = plan_work_context.load_work_context(sessions, 1, today, paused.id)
    assert "暂停计划的任务" in background
    assert "进行中计划" not in background


# 做什么：验证空背景保持原文，背景超限时退回相同的引用和原问题
# 入参：pytest 的替换工具
# 返回：无；预算降级后保留背景或改变引用时失败
def test_chat_budget_discards_only_oversized_work_context(monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = ReferenceBundle(block="[1] 来源\n正文")
    system_prompt, question = "系统", "原问题"
    original_prompt = compose_question(bundle.block, question)
    assert compose_question(bundle.block, question, work_context="") == original_prompt
    base_budget = estimate_request_tokens(system_prompt, [], original_prompt)
    monkeypatch.setattr(get_settings(), "chat_input_token_budget", base_budget)
    candidates = ContextCandidates(messages=[], history_truncated=False, latest_round_omitted=False)
    plan = plan_context(candidates, system_prompt, question, bundle, work_context="背景" * WORK_CONTEXT_LIMIT)
    assert plan.work_context == ""
    assert plan.estimated_input_tokens == base_budget
