"""登记主回答工序，在回答提交后复用成果服务存档。"""
import asyncio
import re
from dataclasses import dataclass
from time import monotonic

from anyio import CancelScope

from app.core.agent import (
    DRAFT_ARCHIVED, DRAFT_FAILED, DRAFT_INTERRUPTED, DRAFT_SEQUENCE, DRAFT_SUCCEEDED, DRAFT_UNARCHIVED,
    DRAFT_UNARCHIVED_NO_EVIDENCE, AgentRole, AgentRunStatus, AgentStepStatus,
)
from app.core.chat import MessageStatus
from app.core.logging import get_logger
from app.core.plan import ARTIFACT_CHAT_TITLE_LENGTH, ARTIFACT_FALLBACK_TITLE, ARTIFACT_QUESTION_TITLE_LENGTH
from app.schemas.chat import PreparedTurn, TurnResult
from app.schemas.plan import ArtifactFromMessage
from app.services.agent_pipeline import ActiveStep, PipelineEvent, PipelineOutcome, elapsed_since, run_done_event, step_event
from app.services.agent_runs import finish_run, finish_step, link_step_artifact, load_run_detail, start_step, step_links_artifact
from app.services.chat_history import SessionFactory
from app.services.agent_verify import run_verification
from app.services.plan_artifacts import create_artifact_from_message, delete_artifact

logger = get_logger(__name__)

DRAFT_LEADING_MARKS = re.compile(r"^[#>*\-+\s]+")
DRAFT_REFERENCE_MARKS = re.compile(r"\[\d+\]")


# 做什么：把用户提问压成一行成果标题
# 入参：本轮提问原文
# 返回：去掉首尾空白与尾部标点的单行文本；超过上限截断加省略号；提问全为空或全是标点时返回空串
def question_title(question: str) -> str:
    single = " ".join(question.split()).strip()
    trimmed = single.rstrip("？?。.！!：:；;，,、")
    if len(trimmed) <= ARTIFACT_QUESTION_TITLE_LENGTH:
        return trimmed
    return f"{trimmed[:ARTIFACT_QUESTION_TITLE_LENGTH]}…"


# 做什么：从用户提问或回答正文猜一个成果标题
# 入参：回答正文、计划标题（可为空）、本轮提问（可为空）
# 返回：提问优先；没有提问时取正文首行；都取不到时用计划标题兜底
def draft_title(content: str, project_title: str = "", question: str = "") -> str:
    from_question = question_title(question)
    if from_question:
        return from_question
    for line in content.splitlines():
        # 新手注意：自动存档不能把 Markdown 井号和 [1] 编号带进列表标题。
        cleaned = DRAFT_REFERENCE_MARKS.sub("", DRAFT_LEADING_MARKS.sub("", line)).strip()
        # 以冒号结尾或过长说明这是引导句而不是标题，交给计划标题兜底。
        if cleaned and not cleaned.endswith(("：", ":")) and len(cleaned) <= ARTIFACT_CHAT_TITLE_LENGTH:
            return cleaned
        if cleaned:
            break
    fallback = f"{project_title} · 汇报草稿" if project_title else ARTIFACT_FALLBACK_TITLE
    return fallback[:ARTIFACT_CHAT_TITLE_LENGTH].strip() or ARTIFACT_FALLBACK_TITLE


@dataclass(frozen=True)
class DraftSpan:
    step_id: int
    started_at: float


# 做什么：登记起草并保留对应的数据库工序号
# 入参：会话工厂、对话轮次与已交接的工单
# 返回：提交后的开始事件；登记失败只记告警
async def register_draft(sessions: SessionFactory, turn: PreparedTurn, outcome: PipelineOutcome) -> PipelineEvent | None:
    started_at = monotonic()
    try:
        step_id = await asyncio.to_thread(start_step, sessions, outcome.run_id, turn.user_id, DRAFT_SEQUENCE, AgentRole.DRAFT)
    except Exception as error:
        log_draft_failure(outcome.run_id, turn.user_id, error)
        return None
    outcome.draft = DraftSpan(step_id, started_at)
    step = ActiveStep(step_id, DRAFT_SEQUENCE, AgentRole.DRAFT, started_at)
    return "agent_step", step_event(outcome.run_id, step, AgentStepStatus.RUNNING)


# 做什么：开始起草，并保证取消到达时也拿到已提交的工序编号
# 入参：会话工厂、对话轮次与待收尾工单
# 返回：开始事件或 None；已开始的写入完成后再传播取消
async def open_draft(sessions: SessionFactory, turn: PreparedTurn, outcome: PipelineOutcome) -> PipelineEvent | None:
    # 新手注意：先等写库回执再处理断线，就像确认拿到单号后才能撤单。
    writer = asyncio.create_task(register_draft(sessions, turn, outcome))
    try:
        return await asyncio.shield(writer)
    except asyncio.CancelledError:
        with CancelScope(shield=True):
            await writer
        raise


# 做什么：记录起草工序或工单写入异常的安全信息
# 入参：工单编号、用户编号和异常
# 返回：无；日志只包含编号和异常类名
def log_draft_failure(run_id: int | None, owner_id: int, error: Exception) -> None:
    logger.warning("起草收尾写入失败 | run_id=%s | owner_id=%s | error_type=%s",
                   run_id, owner_id, type(error).__name__)


# 做什么：按已提交的回答状态决定起草和工单终态
# 入参：轮次、回答及原有对话持久化的结果
# 返回：工序状态、默认摘要和未应用取材降级原因的工单状态
def draft_status(turn: PreparedTurn, result: TurnResult, saved: bool | None) -> tuple[AgentStepStatus, str, AgentRunStatus]:
    if saved is False or result.status == MessageStatus.INTERRUPTED:
        return AgentStepStatus.FAILED, DRAFT_INTERRUPTED, AgentRunStatus.INTERRUPTED
    if saved is True and result.status == MessageStatus.COMPLETED and result.content.strip():
        summary = DRAFT_UNARCHIVED if turn.plan_project_id is not None else DRAFT_SUCCEEDED
        return AgentStepStatus.SUCCEEDED, summary.format(characters=len(result.content)), AgentRunStatus.SUCCEEDED
    return AgentStepStatus.FAILED, DRAFT_FAILED, AgentRunStatus.FAILED


# 做什么：关联写入报错后核实提交结果，未关联时撤销本次自动创建的成果
# 入参：会话工厂、成果归属和本次新建的工序与成果编号
# 返回：已关联时返回成果编号；确认未关联时撤销该成果并返回 None
def recover_archive_link(sessions: SessionFactory, owner_id: int, step_id: int, artifact_id: int) -> int | None:
    if step_links_artifact(sessions, step_id, artifact_id):
        return artifact_id
    with sessions() as db_session:
        delete_artifact(db_session, owner_id, artifact_id)
    return None


# 做什么：从已提交的回答创建成果，并把编号和存档摘要写回工序
# 入参：会话工厂、对话轮次、工单和起草工序编号、存档摘要、回答正文及计划标题快照
# 返回：已关联的成果编号；业务或数据库异常记告警后返回 None
def archive_draft(
    sessions: SessionFactory, turn: PreparedTurn, run_id: int, step_id: int, summary: str, content: str,
    project_title: str = "",
) -> int | None:
    artifact_id = None
    try:
        payload = ArtifactFromMessage(
            session_id=turn.session_id, message_id=turn.assistant_id, project_id=turn.plan_project_id,
            title=draft_title(content, project_title, turn.content),
        )
        with sessions() as db_session:
            artifact_id = create_artifact_from_message(db_session, turn.user_id, payload).id
        link_step_artifact(sessions, step_id, artifact_id, summary)
        return artifact_id
    except Exception as error:
        logger.warning("起草成果存档失败 | run_id=%s | owner_id=%s | error_type=%s",
                       run_id, turn.user_id, type(error).__name__)
    if artifact_id is None:
        return None
    try:
        return recover_archive_link(sessions, turn.user_id, step_id, artifact_id)
    except Exception as error:
        log_draft_failure(run_id, turn.user_id, error)
        return None


# 做什么：在重复收尾时沿用工序已保存的终态和成果编号
# 入参：会话工厂、对话轮次和带工序句柄的工单
# 返回：已有工序决定的工单终态与成果编号
def existing_draft(sessions: SessionFactory, turn: PreparedTurn, outcome: PipelineOutcome) -> tuple[AgentRunStatus, int | None]:
    detail = load_run_detail(sessions, turn.user_id, outcome.run_id)
    if detail is None:
        return AgentRunStatus.FAILED, None
    step = next((step for step in detail["steps"] if step["id"] == outcome.draft.step_id), None)
    if step is not None and step["status"] == AgentStepStatus.SUCCEEDED:
        return AgentRunStatus.SUCCEEDED, step["artifact_id"]
    if step is not None and step["summary"] == DRAFT_INTERRUPTED:
        return AgentRunStatus.INTERRUPTED, None
    return AgentRunStatus.FAILED, None


# 做什么：抢先写入起草终态，只给有取证资料的成功计划回答存档
# 入参：会话工厂、对话轮次、已提交结果、保存标记及工单
# 返回：工单候选终态、可选的工序事件和成果编号
def finish_draft(
    sessions: SessionFactory, turn: PreparedTurn, result: TurnResult, saved: bool | None, outcome: PipelineOutcome,
) -> tuple[AgentRunStatus, PipelineEvent | None, int | None]:
    status, summary, run_status = draft_status(turn, result, saved)
    draft = outcome.draft
    if draft is None:
        return AgentRunStatus.INTERRUPTED if run_status == AgentRunStatus.INTERRUPTED else AgentRunStatus.FAILED, None, None
    is_successful_plan_draft = status == AgentStepStatus.SUCCEEDED and turn.plan_project_id is not None
    if is_successful_plan_draft and outcome.evidence_count == 0:
        summary = DRAFT_UNARCHIVED_NO_EVIDENCE.format(characters=len(result.content))
    elapsed_ms = elapsed_since(draft.started_at)
    # 只有从运行中改为终态的调用方才创建成果，避免重复收尾产生两篇存档。
    if not finish_step(sessions, draft.step_id, status, summary, elapsed_ms=elapsed_ms,
                       prompt_tokens=result.prompt_tokens, completion_tokens=result.completion_tokens):
        previous_status, previous_artifact_id = existing_draft(sessions, turn, outcome)
        return previous_status, None, previous_artifact_id
    artifact_id = None
    if is_successful_plan_draft and outcome.evidence_count > 0:
        archived_summary = DRAFT_ARCHIVED.format(characters=len(result.content))
        artifact_id = archive_draft(sessions, turn, outcome.run_id, draft.step_id, archived_summary, result.content,
                                    outcome.project_title)
        if artifact_id is not None:
            summary = archived_summary
    step = ActiveStep(draft.step_id, DRAFT_SEQUENCE, AgentRole.DRAFT, draft.started_at)
    payload = step_event(outcome.run_id, step, status)
    payload.update(summary=summary, elapsed_ms=elapsed_ms, artifact_id=artifact_id)
    return run_status, ("agent_step", payload), artifact_id


# 做什么：在起草后保存工单终态，沿用取材用量与证据数
# 入参：会话工厂、工单交接信息、起草决定的终态及成果编号
# 返回：实际提交后才能推送的工单事件，已经结束时返回 None
def finish_draft_run(
    sessions: SessionFactory, outcome: PipelineOutcome, status: AgentRunStatus, artifact_id: int | None,
) -> PipelineEvent | None:
    # 失败和中断同样保留降级原因，只有成功才把终态改为降级。
    reason = outcome.reason
    if reason is not None and status == AgentRunStatus.SUCCEEDED:
        status = AgentRunStatus.DEGRADED
    elapsed_ms = elapsed_since(outcome.run_started_at)
    usage = outcome.brief_usage
    step_count = finish_run(
        sessions, outcome.run_id, status, reason, outcome.evidence_count, elapsed_ms,
        prompt_tokens=usage.prompt_tokens if usage else None, completion_tokens=usage.completion_tokens if usage else None,
    )
    if step_count is None:
        return None
    return run_done_event(outcome.run_id, status, reason, elapsed_ms, step_count, outcome.evidence_count, artifact_id)


# 做什么：独立尝试结束工序和工单，准备按提交顺序推送事件
# 入参：会话工厂、对话轮次、回答和保存标记及待收尾工单
# 返回：工序与工单事件；单点失败只影响对应记录
def finalize_draft(
    sessions: SessionFactory, turn: PreparedTurn, result: TurnResult, saved: bool | None, outcome: PipelineOutcome,
) -> list[PipelineEvent]:
    if not outcome.pending_close:
        return []
    outcome.pending_close = False
    status, step_frame, artifact_id = AgentRunStatus.FAILED, None, None
    try:
        status, step_frame, artifact_id = finish_draft(sessions, turn, result, saved, outcome)
    except Exception as error:
        log_draft_failure(outcome.run_id, turn.user_id, error)
    events = [step_frame] if step_frame is not None else []
    if status == AgentRunStatus.SUCCEEDED:
        events.extend(run_verification(sessions, turn, outcome, result.content, result.references))
    try:
        done_frame = finish_draft_run(sessions, outcome, status, artifact_id)
        if done_frame is not None:
            events.append(done_frame)
    except Exception as error:
        log_draft_failure(outcome.run_id, turn.user_id, error)
    return events
