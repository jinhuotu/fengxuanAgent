"""用独立短事务保存和读取编排记录。"""
import json
from collections.abc import Sequence

from sqlalchemy import select, update

from app.core.agent import BRIEF_DETAIL_LENGTH, AgentRole, AgentRunKind, AgentRunStatus, AgentStepStatus
from app.core.errors import AgentRunNotFoundError
from app.models.agent import AgentRun, AgentStep, AgentToolCall
from app.services.chat_history import SessionFactory


# 做什么：登记一次按计划汇报的编排工单
# 入参：会话工厂、归属、会话与消息编号、计划快照与生效库范围
# 返回：已提交的工单编号；数据库异常由编排层降级
def start_run(
    sessions: SessionFactory, owner_id: int, session_id: int, request_id: str, assistant_id: int,
    project_id: int | None, project_title: str, scope_bases: Sequence[int],
) -> int:
    with sessions.begin() as db_session:
        run = AgentRun(
            owner_id=owner_id, session_id=session_id, request_id=request_id, assistant_id=assistant_id,
            kind=AgentRunKind.REPORT, project_id=project_id, project_title=project_title,
            scope_bases=json.dumps(list(scope_bases)), status=AgentRunStatus.RUNNING,
        )
        db_session.add(run)
        db_session.flush()
        return run.id


# 做什么：校验工序产物大小，避免保存被截断的无效 JSON
# 入参：已序列化的工序产物，可为空
# 返回：无；超出上限抛 ValueError
def _check_detail(detail: str | None) -> None:
    if detail is not None and len(detail) > BRIEF_DETAIL_LENGTH:
        raise ValueError("工序产物超过长度上限")


# 做什么：在同一事务登记工序并递增所属工单的工序数
# 入参：会话工厂、工单和归属编号、顺序、角色及可选产物
# 返回：已提交的工序编号；工单已结束或写库失败时抛异常
def start_step(
    sessions: SessionFactory, run_id: int, owner_id: int, seq: int, role: AgentRole, detail: str | None = None,
) -> int:
    _check_detail(detail)
    with sessions.begin() as db_session:
        statement = update(AgentRun).where(
            AgentRun.id == run_id, AgentRun.owner_id == owner_id, AgentRun.status == AgentRunStatus.RUNNING,
        ).values(step_count=AgentRun.step_count + 1)
        if not db_session.execute(statement).rowcount:
            raise AgentRunNotFoundError()
        step = AgentStep(run_id=run_id, owner_id=owner_id, seq=seq, role=role,
                         status=AgentStepStatus.RUNNING, detail=detail)
        db_session.add(step)
        db_session.flush()
        return step.id


# 做什么：结束运行中的工序并保存其摘要、产物和用量
# 入参：会话工厂、工序编号、状态及可选结果字段
# 返回：是否成功结束工序；工序已结束时保留第一次结果
def finish_step(
    sessions: SessionFactory, step_id: int, status: AgentStepStatus, summary: str | None = None,
    detail: str | None = None, elapsed_ms: int | None = None, error_code: int | None = None, *,
    prompt_tokens: int | None = None, completion_tokens: int | None = None, artifact_id: int | None = None,
) -> bool:
    _check_detail(detail)
    values = dict(status=status, summary=summary, elapsed_ms=elapsed_ms, error_code=error_code,
                  prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, artifact_id=artifact_id)
    if detail is not None:
        values["detail"] = detail
    with sessions.begin() as db_session:
        changed = db_session.execute(update(AgentStep).where(
            AgentStep.id == step_id, AgentStep.status == AgentStepStatus.RUNNING,
        ).values(values))
        return bool(changed.rowcount)


# 做什么：在存档提交后，把成果编号和成功摘要一起写回工序
# 入参：会话工厂、已由当前调用方结束的工序、成果编号和存档摘要
# 返回：无；写入失败向上传递，由存档调用方收尾
def link_step_artifact(sessions: SessionFactory, step_id: int, artifact_id: int, summary: str) -> None:
    with sessions.begin() as db_session:
        statement = update(AgentStep).where(
            AgentStep.id == step_id, AgentStep.status == AgentStepStatus.SUCCEEDED,
            AgentStep.artifact_id.is_(None),
        ).values(artifact_id=artifact_id, summary=summary)
        if not db_session.execute(statement).rowcount:
            raise AgentRunNotFoundError()


# 做什么：核对一次存档关联是否已经提交
# 入参：会话工厂、工序编号和本次创建的成果编号
# 返回：工序已关联该成果时为真；数据库错误向上传递
def step_links_artifact(sessions: SessionFactory, step_id: int, artifact_id: int) -> bool:
    with sessions() as db_session:
        return db_session.scalar(select(AgentStep.artifact_id).where(AgentStep.id == step_id)) == artifact_id


# 做什么：记录一次工具调用的实际结果
# 入参：会话工厂、工单及工序编号、调用摘要、耗时和可选失败信息
# 返回：已提交的工具调用编号；数据库异常向上传递
def record_tool_call(
    sessions: SessionFactory, run_id: int, step_id: int, owner_id: int, name: str,
    params: str, result_count: int, elapsed_ms: int, status: AgentStepStatus = AgentStepStatus.SUCCEEDED,
    error_code: int | None = None,
) -> int:
    with sessions.begin() as db_session:
        call = AgentToolCall(
            run_id=run_id, step_id=step_id, owner_id=owner_id, name=name, params=params,
            result_count=result_count, elapsed_ms=elapsed_ms, status=status, error_code=error_code,
        )
        db_session.add(call)
        db_session.flush()
        return call.id


# 新手注意：给更新加上运行中条件，像给工单盖终止章，第二次盖章不会覆盖第一次的结论。
# 做什么：只有工单仍在运行时才保存终态与统计
# 入参：会话工厂、工单编号、终态、降级原因与可选统计
# 返回：实际工序数；工单已结束或不存在时返回 None，数据库异常向上传递
def finish_run(
    sessions: SessionFactory, run_id: int, status: AgentRunStatus, degrade_reason: str | None = None,
    evidence_count: int = 0, elapsed_ms: int | None = None, prompt_tokens: int | None = None,
    completion_tokens: int | None = None, error_code: int | None = None,
) -> int | None:
    with sessions.begin() as db_session:
        changed = db_session.execute(update(AgentRun).where(
            AgentRun.id == run_id, AgentRun.status == AgentRunStatus.RUNNING,
        ).values(status=status, degrade_reason=degrade_reason, evidence_count=evidence_count, elapsed_ms=elapsed_ms,
                 prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, error_code=error_code))
        if not changed.rowcount:
            return None
        return db_session.scalar(select(AgentRun.step_count).where(AgentRun.id == run_id))


# 做什么：将记录复制为公开字段，不暴露内部错误编号
# 入参：在当前数据库会话内加载的编排记录
# 返回：可由 FastAPI 序列化的普通字典
def _public_record(record: AgentRun | AgentStep | AgentToolCall) -> dict:
    return {column.name: getattr(record, column.name) for column in record.__table__.columns
            if column.name != "error_code"}


# 做什么：按本人归属读取工单及其有序工序、工具记录
# 入参：会话工厂、当前用户编号和工单编号
# 返回：不含 ORM 对象的公开详情；不存在或越权返回 None
def load_run_detail(sessions: SessionFactory, owner_id: int, run_id: int) -> dict | None:
    with sessions() as db_session:
        run = db_session.scalar(select(AgentRun).where(AgentRun.id == run_id, AgentRun.owner_id == owner_id))
        if run is None:
            return None
        steps = db_session.scalars(select(AgentStep).where(
            AgentStep.run_id == run_id, AgentStep.owner_id == owner_id,
        ).order_by(AgentStep.seq)).all()
        calls = db_session.scalars(select(AgentToolCall).where(
            AgentToolCall.run_id == run_id, AgentToolCall.owner_id == owner_id,
        ).order_by(AgentToolCall.id)).all()
        return {"run": _public_record(run), "steps": [_public_record(step) for step in steps],
                "tool_calls": [_public_record(call) for call in calls]}


# 做什么：为回放入口统一处理缺失与越权
# 入参：会话工厂、当前用户编号和工单编号
# 返回：详情；不存在或越权均抛 404/7001
def require_run_detail(sessions: SessionFactory, owner_id: int, run_id: int) -> dict:
    detail = load_run_detail(sessions, owner_id, run_id)
    if detail is None:
        raise AgentRunNotFoundError()
    return detail
