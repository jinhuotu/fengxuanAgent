"""验证遗留工单恢复的范围、幂等和生命周期。"""
import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.core.agent import DRAFT_INTERRUPTED, STEP_INTERRUPTED, AgentRole, AgentRunStatus, AgentStepStatus
from app.models.agent import AgentRun
from app.services import agent_recovery
from app.services.agent_runs import finish_step, load_run_detail, start_run, start_step
from tests.chat_support import chat_sessions
from tests.test_agent_runs import ASSISTANT_ID, BASE_IDS, OWNER_ID, PROJECT_ID, PROJECT_TITLE, SESSION_ID

STALE_SECONDS = 300
OLD_SECONDS = 600
BATCH_SIZE = 50


# 做什么：创建运行中工单，需要回拨时与数据库创建时间使用同一时钟
# 入参：隔离会话工厂和工单年龄秒数
# 返回：已提交的工单编号；数据库失败时抛异常
def make_running_run(sessions, age_seconds=0):
    run_id = start_run(sessions, OWNER_ID, SESSION_ID, str(uuid4()), ASSISTANT_ID, PROJECT_ID, PROJECT_TITLE, BASE_IDS)
    if not age_seconds:
        return run_id
    with sessions.begin() as db_session:
        db_now = db_session.scalar(select(func.now()))
        db_session.execute(update(AgentRun).where(AgentRun.id == run_id).values(
            created_at=db_now - timedelta(seconds=age_seconds),
        ))
    return run_id


# 做什么：确认数据库按自身时钟生成的新工单不会被提前回收
# 入参：独立 SQLite 会话工厂
# 返回：无；回收了刚创建的工单时断言失败
def test_recovery_uses_database_clock(chat_sessions):
    run_id = make_running_run(chat_sessions)
    assert agent_recovery.recover_stale_runs(chat_sessions, STALE_SECONDS, BATCH_SIZE) == 0
    assert load_run_detail(chat_sessions, OWNER_ID, run_id)["run"]["status"] == AgentRunStatus.RUNNING


# 做什么：只恢复陈旧工单及其运行中工序
# 入参：独立 SQLite 会话工厂
# 返回：无；近期工单或已结束工序被改写时断言失败
def test_recovery_updates_only_stale_running_work(chat_sessions):
    old_run_id = make_running_run(chat_sessions, OLD_SECONDS)
    new_run_id = make_running_run(chat_sessions)
    brief_id = start_step(chat_sessions, old_run_id, OWNER_ID, 1, AgentRole.BRIEF)
    finish_step(chat_sessions, brief_id, AgentStepStatus.SUCCEEDED, "取材已完成", elapsed_ms=13)
    start_step(chat_sessions, old_run_id, OWNER_ID, 2, AgentRole.RETRIEVE)
    start_step(chat_sessions, old_run_id, OWNER_ID, 3, AgentRole.DRAFT)
    start_step(chat_sessions, new_run_id, OWNER_ID, 1, AgentRole.BRIEF)
    assert agent_recovery.recover_stale_runs(chat_sessions, STALE_SECONDS, BATCH_SIZE) == 1
    recovered = load_run_detail(chat_sessions, OWNER_ID, old_run_id)
    run = recovered["run"]
    assert (run["status"], run["elapsed_ms"], run["degrade_reason"]) == (AgentRunStatus.INTERRUPTED, None, None)
    assert [(step["status"], step["summary"], step["elapsed_ms"]) for step in recovered["steps"]] == [
        (AgentStepStatus.SUCCEEDED, "取材已完成", 13),
        (AgentStepStatus.FAILED, STEP_INTERRUPTED, None),
        (AgentStepStatus.FAILED, DRAFT_INTERRUPTED, None),
    ]
    fresh = load_run_detail(chat_sessions, OWNER_ID, new_run_id)
    assert fresh["run"]["status"] == AgentRunStatus.RUNNING
    assert fresh["steps"][0]["status"] == AgentStepStatus.RUNNING


# 做什么：重复扫描时保留已恢复工单的结果及原有字段
# 入参：独立 SQLite 会话工厂
# 返回：无；重复更新或统计字段遭到覆盖时断言失败
def test_recovery_is_idempotent_and_preserves_existing_metadata(chat_sessions):
    run_id = make_running_run(chat_sessions, OLD_SECONDS)
    start_step(chat_sessions, run_id, OWNER_ID, 1, AgentRole.BRIEF)
    with chat_sessions.begin() as db_session:
        db_session.execute(update(AgentRun).where(AgentRun.id == run_id).values(
            degrade_reason="brief_invalid", evidence_count=8, error_code=5000,
        ))
    assert agent_recovery.recover_stale_runs(chat_sessions, STALE_SECONDS, BATCH_SIZE) == 1
    recovered = load_run_detail(chat_sessions, OWNER_ID, run_id)
    assert (recovered["run"]["degrade_reason"], recovered["run"]["evidence_count"]) == ("brief_invalid", 8)
    with chat_sessions() as db_session:
        assert db_session.get(AgentRun, run_id).error_code == 5000
    assert agent_recovery.recover_stale_runs(chat_sessions, STALE_SECONDS, BATCH_SIZE) == 0
    assert load_run_detail(chat_sessions, OWNER_ID, run_id) == recovered


# 做什么：验证批量上限与按工单编号处理的顺序
# 入参：独立 SQLite 会话工厂
# 返回：无；单次超量处理或漏掉剩余工单时断言失败
def test_recovery_respects_batch_limit(chat_sessions):
    run_ids = [make_running_run(chat_sessions, OLD_SECONDS) for _ in range(3)]
    assert agent_recovery.recover_stale_runs(chat_sessions, STALE_SECONDS, 2) == 2
    assert load_run_detail(chat_sessions, OWNER_ID, run_ids[-1])["run"]["status"] == AgentRunStatus.RUNNING
    assert agent_recovery.recover_stale_runs(chat_sessions, STALE_SECONDS, 2) == 1
    assert agent_recovery.recover_stale_runs(chat_sessions, STALE_SECONDS, 2) == 0


# 做什么：等待启动扫描后的下一轮扫描，从线程池安全通知测试
# 入参：会话工厂、测试替换器和两轮扫描设置
# 返回：扫描替身；数据库异常阻断下一轮时由超时报错
async def observe_retry_after_failure(sessions, monkeypatch, settings):
    event_loop = asyncio.get_running_loop()
    retried = asyncio.Event()
    # 做什么：让启动扫描遇到数据库错误，下一轮成功后通知事件循环
    # 入参：同恢复扫描的会话工厂、宽限秒数和批量上限
    # 返回：重试时返回零；第一轮模拟数据库异常
    def scan(sessions, stale_seconds, batch_size):
        if recover.call_count == 1:
            raise SQLAlchemyError("boom")
        event_loop.call_soon_threadsafe(retried.set)
        return 0

    recover = Mock(side_effect=scan)
    monkeypatch.setattr(agent_recovery, "get_settings", lambda: settings)
    monkeypatch.setattr(agent_recovery, "recover_stale_runs", recover)
    async with agent_recovery.agent_recovery_lifespan(sessions):
        await asyncio.wait_for(retried.wait(), timeout=2)
    return recover


# 做什么：验证数据库故障只记录异常类型，后续周期继续扫描
# 入参：独立会话工厂、测试替换器和日志捕获
# 返回：无；未重试、日志泄露原异常或生命周期抛错时断言失败
def test_recovery_lifespan_isolates_sql_error_and_retries(chat_sessions, monkeypatch, caplog):
    settings = SimpleNamespace(agent_recovery_enabled=True, agent_recovery_interval_seconds=0.01,
                               agent_run_stale_seconds=STALE_SECONDS, agent_recovery_batch_size=BATCH_SIZE)
    recover = asyncio.run(observe_retry_after_failure(chat_sessions, monkeypatch, settings))
    assert recover.call_count >= 2
    recover.assert_called_with(chat_sessions, STALE_SECONDS, BATCH_SIZE)
    assert "遗留工单恢复失败，将于下一轮重试 | error_type=SQLAlchemyError" in caplog.text
    assert "boom" not in caplog.text


# 做什么：进入关闭扫描的生命周期并给可能的后台任务一次运行机会
# 入参：应用当前的隔离会话工厂
# 返回：无；正常退出生命周期
async def enter_disabled_lifespan(sessions):
    async with agent_recovery.agent_recovery_lifespan(sessions):
        await asyncio.sleep(0)


# 做什么：验证关闭恢复开关后不会调用扫描
# 入参：独立会话工厂和测试替换器
# 返回：无；扫描替身被调用时断言失败
def test_recovery_lifespan_respects_switch(chat_sessions, monkeypatch):
    disabled = SimpleNamespace(agent_recovery_enabled=False)
    recover = Mock(return_value=0)
    monkeypatch.setattr(agent_recovery, "get_settings", lambda: disabled)
    monkeypatch.setattr(agent_recovery, "recover_stale_runs", recover)
    asyncio.run(enter_disabled_lifespan(chat_sessions))
    recover.assert_not_called()
