"""随应用启停的遗留工单恢复；不依赖 Redis 或外部调度器。"""
import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.core.agent import DRAFT_INTERRUPTED, STEP_INTERRUPTED, AgentRole, AgentRunStatus, AgentStepStatus
from app.core.config import get_settings
from app.models.agent import AgentRun, AgentStep
from app.services.chat_history import SessionFactory

logger = logging.getLogger(__name__)
RECOVERY_TASK_NAME = "agent-run-recovery"


# 做什么：在一个有界短事务里收尾已越过宽限期的工单和运行中工序
# 入参：会话工厂、陈旧宽限秒数和本轮批量上限
# 返回：实际收尾的工单数；数据库异常交给后台任务处理
def recover_stale_runs(sessions: SessionFactory, stale_seconds: int, batch_size: int) -> int:
    with sessions.begin() as db_session:
        # 创建时间由数据库写入，扫描比较和更新时间也必须用同一只钟。
        current_time = db_session.scalar(select(func.now()))
        deadline = current_time - timedelta(seconds=stale_seconds)
        # 新手注意：跳过锁定的工单，就像避开别的窗口正在办理的单子。
        candidates = select(AgentRun.id).where(
            AgentRun.status == AgentRunStatus.RUNNING, AgentRun.created_at <= deadline,
        ).order_by(AgentRun.id).limit(batch_size).with_for_update(skip_locked=True)
        run_ids = list(db_session.scalars(candidates))
        if not run_ids:
            return 0
        running_steps = update(AgentStep).where(
            AgentStep.run_id.in_(run_ids), AgentStep.status == AgentStepStatus.RUNNING,
        )
        # 起草保留自己的中断文案，两个更新都保留原有耗时和产物。
        db_session.execute(running_steps.where(AgentStep.role == AgentRole.DRAFT).values(
            status=AgentStepStatus.FAILED, summary=DRAFT_INTERRUPTED, updated_at=current_time,
        ))
        db_session.execute(running_steps.where(AgentStep.role != AgentRole.DRAFT).values(
            status=AgentStepStatus.FAILED, summary=STEP_INTERRUPTED, updated_at=current_time,
        ))
        updated_runs = db_session.execute(update(AgentRun).where(
            AgentRun.id.in_(run_ids), AgentRun.status == AgentRunStatus.RUNNING,
        ).values(status=AgentRunStatus.INTERRUPTED, updated_at=current_time))
        return updated_runs.rowcount or 0


# 做什么：在线程池执行一轮恢复，避免阻塞应用事件循环
# 入参：会话工厂、陈旧宽限秒数和本轮批量上限
# 返回：无；数据库异常记告警，下一轮重试
async def recover_once(sessions: SessionFactory, stale_seconds: int, batch_size: int) -> None:
    try:
        await run_in_threadpool(recover_stale_runs, sessions, stale_seconds, batch_size)
    except SQLAlchemyError as error:
        logger.warning("遗留工单恢复失败，将于下一轮重试 | error_type=%s", type(error).__name__)


# 做什么：启动即扫描，随后按配置间隔扫描直至收到关闭信号
# 入参：会话工厂和停止事件
# 返回：无；停止时等已开始的短事务结束
async def recovery_loop(sessions: SessionFactory, stop_event: asyncio.Event) -> None:
    settings = get_settings()
    while not stop_event.is_set():
        await recover_once(sessions, settings.agent_run_stale_seconds, settings.agent_recovery_batch_size)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=settings.agent_recovery_interval_seconds)
        except TimeoutError:
            continue


# 做什么：让遗留工单恢复任务随应用启停
# 入参：应用当前使用的同步会话工厂
# 返回：异步上下文；关闭开关时跳过，退出时等待后台任务收尾
@asynccontextmanager
async def agent_recovery_lifespan(sessions: SessionFactory) -> AsyncIterator[None]:
    if not get_settings().agent_recovery_enabled:
        yield
        return
    stop_event = asyncio.Event()
    recovery_task = asyncio.create_task(recovery_loop(sessions, stop_event), name=RECOVERY_TASK_NAME)
    try:
        yield
    finally:
        stop_event.set()
        await recovery_task
