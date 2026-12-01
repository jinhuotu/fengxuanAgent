"""在现有回答之前执行取材和查资料，独立收尾并向 SSE 转发进度。"""
import asyncio
import json
from collections.abc import AsyncIterator, Coroutine
from dataclasses import dataclass, field
from time import monotonic
from typing import TYPE_CHECKING, Any

from anyio import CancelScope

from app.core.agent import (
    AGENT_STEP_TOTAL, BRIEF_INVALID, BRIEF_SEQUENCE, BRIEF_UNAVAILABLE, EMPTY_EVIDENCE, FIRST_ATTEMPT,
    MILLISECONDS_PER_SECOND, NO_LIBRARY, PIPELINE_STEP_SHARE, PIPELINE_TIMEOUT, RETRIEVAL_FAILED, RETRIEVE_SEQUENCE,
    STEP_EVENT_STATUS,
    AgentRole, AgentRunKind, AgentRunStatus, AgentStepStatus,
)
from app.core.config import get_settings
from app.core.errors import PlanProjectNotFoundError
from app.core.logging import get_logger
from app.llm.brief import BriefInvalidError, request_brief
from app.llm.client import ModelUsage
from app.schemas.chat import PreparedTurn
from app.services.agent_brief import bound_question, build_brief_inputs, fallback_questions, load_project_title
from app.services.agent_retrieve import ToolCall, collect_evidence
from app.services.agent_runs import finish_run, finish_step, record_tool_call, start_run, start_step
from app.services.chat_history import SessionFactory

if TYPE_CHECKING:
    from app.services.agent_draft import DraftSpan

logger = get_logger(__name__)
PipelineEvent = tuple[str, dict]


@dataclass
class PipelineOutcome:
    run_id: int | None = None
    preset_hits: list[dict] | None = None
    degraded: bool = False
    reason: str | None = None
    pending_close: bool = False
    run_started_at: float = 0.0
    evidence_count: int = 0
    project_title: str = ""
    draft: "DraftSpan | None" = None
    brief_usage: ModelUsage | None = None


@dataclass(frozen=True)
class ActiveStep:
    step_id: int
    seq: int
    role: AgentRole
    started_at: float


# 新手注意：队列像按顺序出单的打印机，同一个生产者只在记录提交后放入事件。
@dataclass
class PipelineProgress:
    sessions: SessionFactory
    turn: PreparedTurn
    base_ids: list[int]
    outcome: PipelineOutcome
    events: asyncio.Queue[PipelineEvent | None] = field(default_factory=asyncio.Queue)
    started_at: float = field(default_factory=monotonic)
    active_step: ActiveStep | None = None
    usage: ModelUsage | None = None
    pending_write: asyncio.Task[None] | None = None
    finished: bool = False


# 做什么：计算从指定时间点起经过的整数毫秒
# 入参：单调时钟的起始值
# 返回：不受系统时间调整影响的耗时
def elapsed_since(started_at: float) -> int:
    return int((monotonic() - started_at) * MILLISECONDS_PER_SECOND)


# 做什么：记录可诊断的异常类别，不读取或记录原始异常内容
# 入参：编排进度与异常
# 返回：无；安全上下文保留在模块日志中
def log_failure(progress: PipelineProgress, error: Exception) -> None:
    logger.warning("编排操作失败 | session_id=%s | run_id=%s | error_type=%s",
                   progress.turn.session_id, progress.outcome.run_id, type(error).__name__)


# 做什么：开始一次需要写库的操作，并保留等待句柄供取消时收尾
# 入参：编排进度、负责提交后更新内存状态的操作
# 返回：无；写库异常向上传递，取消时由收尾等待已开始的写入
async def commit(progress: PipelineProgress, operation: Coroutine[Any, Any, None]) -> None:
    progress.pending_write = asyncio.create_task(operation)
    await asyncio.shield(progress.pending_write)
    progress.pending_write = None


# 做什么：提交工单后发送首个编排事件
# 入参：编排进度和已校验的计划标题
# 返回：无；写库失败不发送事件
async def open_run(progress: PipelineProgress, project_title: str) -> None:
    turn = progress.turn
    run_id = await asyncio.to_thread(
        start_run, progress.sessions, turn.user_id, turn.session_id, turn.request_id,
        turn.assistant_id, turn.plan_project_id, project_title, progress.base_ids,
    )
    progress.outcome.run_id = run_id
    progress.outcome.project_title = project_title
    progress.events.put_nowait(("agent_run", {
        "run_id": run_id, "kind": AgentRunKind.REPORT, "project_id": turn.plan_project_id,
        "project_title": project_title, "step_total": AGENT_STEP_TOTAL,
    }))


# 做什么：生成与工序行一致的实时状态字段
# 入参：工单编号、活动工序和内部状态
# 返回：可以直接序列化的工序事件载荷
def step_event(run_id: int, step: ActiveStep, status: AgentStepStatus) -> dict:
    return {"run_id": run_id, "step_id": step.step_id, "seq": step.seq, "role": step.role,
            "status": STEP_EVENT_STATUS[status], "attempt": FIRST_ATTEMPT, "artifact_id": None}


# 做什么：提交一道工序，并发出它开始运行的事件
# 入参：编排进度、工序顺序与角色
# 返回：无；数据库异常由编排层处理
async def open_step(progress: PipelineProgress, seq: int, role: AgentRole) -> None:
    started_at = monotonic()
    run_id = progress.outcome.run_id
    step_id = await asyncio.to_thread(start_step, progress.sessions, run_id, progress.turn.user_id, seq, role)
    step = ActiveStep(step_id, seq, role, started_at)
    progress.active_step = step
    progress.events.put_nowait(("agent_step", step_event(run_id, step, AgentStepStatus.RUNNING)))


# 做什么：先保存当前工序结果，再发出终态事件
# 入参：编排进度、状态、面向用户的摘要及可选产物和用量
# 返回：无；没有活动工序时无需写入
async def close_step(
    progress: PipelineProgress, status: AgentStepStatus, summary: str, detail: str | None = None,
    usage: ModelUsage | None = None,
) -> None:
    step = progress.active_step
    if step is None:
        return
    elapsed_ms = elapsed_since(step.started_at)
    await asyncio.to_thread(
        finish_step, progress.sessions, step.step_id, status, summary, detail, elapsed_ms,
        prompt_tokens=usage.prompt_tokens if usage else None, completion_tokens=usage.completion_tokens if usage else None,
    )
    progress.active_step = None
    payload = step_event(progress.outcome.run_id, step, status)
    payload.update(summary=summary, elapsed_ms=elapsed_ms)
    progress.events.put_nowait(("agent_step", payload))


# 做什么：读取计划背景并请求一次取材，遇到不可用或非法结果时给出固定问题
# 入参：编排进度
# 返回：子问题和可选降级原因；读库异常由工单统一处理
async def brief_questions(progress: PipelineProgress) -> tuple[list[dict[str, str]], str | None]:
    turn = progress.turn
    try:
        inputs = await asyncio.to_thread(build_brief_inputs, progress.sessions, turn.user_id, turn.plan_project_id)
    except PlanProjectNotFoundError:
        progress.base_ids = []
        return fallback_questions(), NO_LIBRARY
    try:
        result = await request_brief(inputs["plan_title"], inputs["plan_description"], inputs["tasks"],
                                     inputs["artifacts"], bound_question(inputs, turn.content))
    except BriefInvalidError:
        return fallback_questions(), BRIEF_INVALID
    except Exception as error:
        log_failure(progress, error)
        return fallback_questions(), BRIEF_UNAVAILABLE
    progress.usage = result.usage
    return result.questions, None


# 做什么：将一次查询的工具记录提交后发出对应事件
# 入参：编排进度和实际查询摘要
# 返回：无；工具记录写入失败时交给编排层处理
async def save_tool_call(progress: PipelineProgress, call: ToolCall) -> None:
    run_id = progress.outcome.run_id
    step_id = progress.active_step.step_id
    await asyncio.to_thread(
        record_tool_call, progress.sessions, run_id, step_id, progress.turn.user_id, call["name"],
        call["params"], call["result_count"], call["elapsed_ms"], call["status"],
    )
    count = call["result_count"]
    result = "查询失败" if call["status"] == AgentStepStatus.FAILED else f"命中 {count} 条"
    progress.events.put_nowait(("agent_tool", {
        "run_id": run_id, "step_id": step_id, "name": call["name"], "summary": f"{call['params']} · {result}",
        "count": count, "elapsed_ms": call["elapsed_ms"],
    }))


# 做什么：执行查资料工序并按检索结果标记终态
# 入参：编排进度、取材问题和取材的可选降级原因
# 返回：预置证据与降级原因；无库或所有查询失败时回退到原检索
async def retrieve(
    progress: PipelineProgress, questions: list[dict[str, str]], reason: str | None,
) -> tuple[list[dict] | None, str | None]:
    await commit(progress, open_step(progress, RETRIEVE_SEQUENCE, AgentRole.RETRIEVE))
    if not progress.base_ids:
        await commit(progress, close_step(progress, AgentStepStatus.SKIPPED, "计划未关联资料库"))
        return None, NO_LIBRARY

    # 做什么：每次查询返回后立即提交工具记录，以便前端实时看见
    # 入参：单个子问题对应的工具摘要
    # 返回：无；写库异常终止编排并启用原检索
    async def on_call(call: ToolCall) -> None:
        await commit(progress, save_tool_call(progress, call))

    hits, calls = await collect_evidence(
        progress.sessions, progress.turn.user_id, progress.base_ids, questions,
        get_settings().agent_evidence_limit, on_call=on_call,
    )
    if all(call["status"] == AgentStepStatus.FAILED for call in calls):
        await commit(progress, close_step(progress, AgentStepStatus.FAILED, "查资料失败，使用原检索"))
        return None, RETRIEVAL_FAILED
    if not hits:
        # 新手注意：查过库但零命中不是成功，既不交付证据也要让回放看出是空证据。
        await commit(progress, close_step(progress, AgentStepStatus.SUCCEEDED, "取证完成：未命中资料"))
        return hits, reason or EMPTY_EVIDENCE
    await commit(progress, close_step(progress, AgentStepStatus.SUCCEEDED, f"取证完成：命中 {len(hits)} 条"))
    return hits, reason


# 做什么：按固定顺序运行工单和两个工序
# 入参：编排进度
# 返回：汇总的证据与降级原因；异常由运行入口统一处理
async def execute_steps(progress: PipelineProgress) -> tuple[list[dict] | None, str | None]:
    try:
        title = await asyncio.to_thread(load_project_title, progress.sessions, progress.turn.user_id,
                                        progress.turn.plan_project_id)
    except PlanProjectNotFoundError:
        title = ""
        progress.base_ids = []
    await commit(progress, open_run(progress, title))
    await commit(progress, open_step(progress, BRIEF_SEQUENCE, AgentRole.BRIEF))
    questions, reason = await brief_questions(progress)
    summary = f"取材完成：{len(questions)} 个子问题" if reason is None else "取材降级：使用固定三段式"
    await commit(progress, close_step(progress, AgentStepStatus.SUCCEEDED, summary,
                                      json.dumps(questions, ensure_ascii=False), progress.usage))
    return await retrieve(progress, questions, reason)


# 做什么：按公开契约构造工单终态事件
# 入参：已保存的工单终态、统计及可选成果编号
# 返回：终态事件名及其载荷
def run_done_event(
    run_id: int, status: AgentRunStatus, reason: str | None, elapsed_ms: int,
    step_count: int, evidence_count: int, artifact_id: int | None = None,
) -> PipelineEvent:
    return "agent_done", {
        "run_id": run_id, "status": status, "degrade_reason": reason, "elapsed_ms": elapsed_ms,
        "step_count": step_count, "evidence_count": evidence_count, "artifact_id": artifact_id,
    }


# 做什么：编排早退时提交工单终态并发送完成事件
# 入参：编排进度、终态与降级原因
# 返回：无；写库异常交给编排清理处记录
async def close_run(progress: PipelineProgress, status: AgentRunStatus, reason: str | None) -> None:
    run_id = progress.outcome.run_id
    if run_id is None:
        progress.finished = True
        return
    elapsed_ms, usage = elapsed_since(progress.started_at), progress.usage
    step_count = await asyncio.to_thread(
        finish_run, progress.sessions, run_id, status, reason, elapsed_ms=elapsed_ms,
        prompt_tokens=usage.prompt_tokens if usage else None, completion_tokens=usage.completion_tokens if usage else None,
    )
    progress.finished = True
    if step_count is not None:
        progress.events.put_nowait(run_done_event(run_id, status, reason, elapsed_ms, step_count, 0))


# 做什么：把正常完成取材和检索的工单交给对话流收尾
# 入参：编排进度、预置证据及可能存在的降级原因
# 返回：无；工单继续运行，保存起草收尾所需的统计
def hand_off_run(progress: PipelineProgress, hits: list[dict] | None, reason: str | None) -> None:
    outcome = progress.outcome
    outcome.preset_hits = hits
    outcome.reason = reason
    outcome.degraded = reason is not None
    outcome.pending_close = True
    outcome.run_started_at = progress.started_at
    outcome.evidence_count = len(hits or [])
    outcome.brief_usage = progress.usage
    # 这里完成的是取材与检索的执行任务，工单终态由对话流保存。
    progress.finished = True


# 做什么：在超时、异常或断开后等待已经提交中的写入，再收尾已打开的工序和工单
# 入参：编排进度、终态和安全降级原因
# 返回：无；数据库持续不可用时只记录告警并回退
async def cleanup(progress: PipelineProgress, status: AgentRunStatus, reason: str | None) -> None:
    with CancelScope(shield=True):
        if progress.pending_write is not None:
            try:
                await progress.pending_write
            except Exception as error:
                log_failure(progress, error)
        if progress.finished:
            return
        progress.outcome.degraded = True
        progress.outcome.reason = reason
        summary = "编排已中断" if status == AgentRunStatus.INTERRUPTED else "编排未完成"
        try:
            await close_step(progress, AgentStepStatus.FAILED, summary)
        except Exception as error:
            log_failure(progress, error)
        try:
            await close_run(progress, status, reason)
        except Exception as error:
            log_failure(progress, error)


# 做什么：即使断线与超时收尾重叠，也等待已经开始的收尾写入
# 入参：编排进度、已选定的终态和安全降级原因
# 返回：无；收尾写完后向外传播取消
async def wait_for_cleanup(progress: PipelineProgress, status: AgentRunStatus, reason: str | None) -> None:
    finalizer = asyncio.create_task(cleanup(progress, status, reason))
    try:
        await asyncio.shield(finalizer)
    except asyncio.CancelledError:
        with CancelScope(shield=True):
            await finalizer
        raise


# 做什么：设置比主回答总时限短的编排预算，过短的主时限保留一半给后续流程
# 入参：无，读取应用配置
# 返回：编排允许执行的秒数
def pipeline_timeout_seconds() -> float:
    settings = get_settings()
    requested = settings.agent_pipeline_timeout_ms / MILLISECONDS_PER_SECOND
    if requested < settings.llm_timeout_seconds:
        return requested
    # 编排段仍是两道工序，起草沿用主回答时限。
    return settings.llm_timeout_seconds / PIPELINE_STEP_SHARE


# 做什么：执行有限时的编排，将错误转换为原检索可以接管的结果
# 入参：独立编排任务使用的共享进度记录
# 返回：无；所有退出路径都会通知事件转发器结束
async def run_pipeline(progress: PipelineProgress) -> None:
    status, reason = AgentRunStatus.INTERRUPTED, None
    try:
        async with asyncio.timeout(pipeline_timeout_seconds()):
            hits, reason = await execute_steps(progress)
        hand_off_run(progress, hits, reason)
    except TimeoutError:
        status, reason = AgentRunStatus.DEGRADED, PIPELINE_TIMEOUT
    except asyncio.CancelledError:
        status, reason = AgentRunStatus.INTERRUPTED, None
        raise
    except Exception as error:
        status, reason = AgentRunStatus.FAILED, None
        log_failure(progress, error)
    finally:
        try:
            if not progress.finished:
                await wait_for_cleanup(progress, status, reason)
        finally:
            progress.events.put_nowait(None)


# 做什么：把独立任务产生的有序事件转发给对话流
# 入参：会话工厂、当轮快照、生效库和填充最终证据的结果对象
# 返回：逐个提交过的事件；提前关闭时取消任务并等待工单收尾
async def run_pipeline_events(
    sessions: SessionFactory, turn: PreparedTurn, base_ids: list[int], outcome: PipelineOutcome,
) -> AsyncIterator[PipelineEvent]:
    progress = PipelineProgress(sessions, turn, base_ids, outcome)
    task = asyncio.create_task(run_pipeline(progress))
    try:
        while (event := await progress.events.get()) is not None:
            yield event
    finally:
        with CancelScope(shield=True):
            if not progress.finished and not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise
