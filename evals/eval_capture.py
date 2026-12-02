"""把 SSE 和只读数据库快照压缩成不含正文的跑批数据。"""
import asyncio
import json
from dataclasses import dataclass, field

import httpx
from sqlalchemy import URL, create_engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.core.agent import VERIFY_SEQUENCE
from app.core.chat import MessageRole, ReferenceSource
from app.core.config import Settings
from app.models.agent import AgentRun, AgentStep
from app.models.chat import ChatMessage
from evals.common import EVAL_DIR, HTTP_TIMEOUT, EvalError

ATTEMPT_TIMEOUT = 180
STEP_FIELDS = ("seq", "role", "status", "elapsed_ms", "summary")
REFERENCE_FIELDS = ("index", "chunk_id", "document_id", "artifact_id", "source_kind")
CAPTURED_EVENTS = frozenset(("agent_run", "agent_done", "delta", "references", "completed", "error", "interrupted"))
STREAM_MEDIA_TYPE = "text/event-stream"


@dataclass
class StreamCapture:
    """保存流中实际见过的信号，每次发问重新创建。"""

    run_id: int | None = None
    done: dict | None = None
    answer_chars: int = 0
    references: list = field(default_factory=list)
    terminal: bool = False
    error: str | None = None


# 做什么：解码一个完整的 SSE 载荷
# 入参：帧内的全部 data 行
# 返回：事件对象；无效载荷抛出格式错误
def frame_payload(body_lines):
    payload = json.loads("\n".join(body_lines))
    if not isinstance(payload, dict):
        raise ValueError("SSE 载荷不是对象")
    return payload


# 新手注意：SSE 的空行像段落分隔符，只有读完整段才交给事件处理。
# 做什么：只按 SSE 的换行标记读取文本行
# 入参：HTTP 流响应，字节可能从任意位置切开
# 返回：完整 UTF-8 行，兼容 LF 和 CRLF
async def stream_lines(response):
    remaining = b""
    async for chunk in response.aiter_bytes():
        *lines, remaining = (remaining + chunk).split(b"\n")
        for line in lines:
            yield line.removesuffix(b"\r").decode("utf-8")


# 做什么：从 SSE 文本流拆出所需的完整 JSON 帧
# 入参：HTTP 流响应
# 返回：异步产生事件名和载荷；不完整或无关帧不交给调用方
async def stream_frames(response):
    event_name = ""
    body_lines = []
    async for line in stream_lines(response):
        if not line and event_name in CAPTURED_EVENTS and body_lines:
            yield event_name, frame_payload(body_lines)
        if not line:
            event_name, body_lines = "", []
            continue
        field_name, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field_name == "event":
            event_name = value
        elif field_name == "data":
            body_lines.append(value)


# 做什么：在内存中累计这次请求的流信号
# 入参：流快照、事件名、事件载荷
# 返回：无；更新快照，增量正文只计算字符数
def record_frame(capture, event_name, payload):
    if event_name == "agent_run":
        capture.run_id = payload["run_id"]
    elif event_name == "agent_done":
        capture.done = payload
        capture.run_id = payload["run_id"]
    elif event_name == "delta":
        capture.answer_chars += len(payload["content"])
    elif event_name == "references":
        capture.references = compact_references(payload["items"])
    elif event_name == "completed":
        capture.terminal = True
    elif event_name in ("error", "interrupted"):
        capture.terminal = True
        capture.error = event_name


# 做什么：发问并消费服务端事件流
# 入参：客户端、消息路径、问题参数和本次流快照
# 返回：无；非 SSE 响应写入错误，读取异常交给调用方
async def consume_answer(client, route, question_payload, capture):
    async with client.stream("POST", route, json=question_payload,
                             headers={"Accept": STREAM_MEDIA_TYPE}, timeout=None) as response:
        response.raise_for_status()
        if not response.headers.get("content-type", "").startswith(STREAM_MEDIA_TYPE):
            capture.error = "unexpected_content_type"
            return
        async for event_name, payload in stream_frames(response):
            record_frame(capture, event_name, payload)


# 做什么：在绝对时间上限内发问并读取 SSE
# 入参：授权客户端、会话、请求编号与题目
# 返回：已收到的流信号和安全错误标识，即使流未完成也可据此查库
async def capture_answer(client, session_id, request_id, question):
    capture = StreamCapture()
    route = f"/chat/sessions/{session_id}/messages"
    try:
        async with asyncio.timeout(ATTEMPT_TIMEOUT):
            await consume_answer(client, route, {"request_id": request_id, "content": question}, capture)
    except TimeoutError:
        capture.error = f"timeout_{ATTEMPT_TIMEOUT}s"
    except httpx.HTTPStatusError as error:
        capture.error = f"stream_http_{error.response.status_code}"
    except httpx.HTTPError as error:
        capture.error = f"stream_{type(error).__name__}"
    except (ValueError, KeyError, TypeError, AttributeError):
        capture.error = "invalid_sse"
    if not capture.terminal and capture.error is None:
        capture.error = "stream_ended_before_terminal_event"
    return capture


# 做什么：创建评测用的只读查询入口并检查工单表可读
# 入参：已在当前进程提供的应用 DB_* 环境变量，通过 Settings 读取
# 返回：SQLAlchemy 会话工厂；失败时报安全错误，不展开配置内容
def open_read_sessions():
    try:
        # 与后端读同一份仓库根 .env（不依赖当前目录），JWT 字段仅满足配置模型；
        # 此进程只查库，禁用持久连接池。
        settings = Settings(_env_file=EVAL_DIR.parent / ".env", jwt_secret="")
        url = URL.create("mysql+pymysql", username=settings.db_user, password=settings.db_password,
                         host=settings.db_host, port=settings.db_port, database=settings.db_name,
                         query={"charset": "utf8mb4"})
        engine = create_engine(url, poolclass=NullPool,
                               connect_args={"connect_timeout": HTTP_TIMEOUT, "read_timeout": HTTP_TIMEOUT})
        sessions = sessionmaker(bind=engine, autoflush=False)
        with sessions() as session:
            session.execute(select(AgentRun.id).limit(1)).first()
    except (ValueError, SQLAlchemyError) as error:
        raise EvalError(f"业务库只读查询不可用（{type(error).__name__}）。请提供 8081 对应的 DB_* 进程环境配置。") from None
    return sessions


# 做什么：按指定字段压缩引用快照
# 入参：数据库或 SSE 中的引用对象列表
# 返回：仅包含编号、来源和关联 ID 的记录列表
def compact_references(references):
    compacted = []
    for item in references:
        reference = {key: item.get(key) for key in REFERENCE_FIELDS}
        # 老版快照省略来源字段，业务模型把它解释为知识库文档。
        reference["source_kind"] = item.get("source_kind", ReferenceSource.DOCUMENT)
        compacted.append(reference)
    return compacted


# 做什么：把第 4 步的报告变成扁平快照
# 入参：第 4 步 ORM 对象，可为空
# 返回：核对报告；未登记第 4 步时为空
def verify_snapshot(step):
    if step is None:
        return None
    report = json.loads(step.detail) if step.detail else {}
    return {"step_status": step.status, "summary": step.summary, "total": report.get("total"),
            "cited": report.get("cited"), "supported": report.get("supported"),
            "missing": report.get("missing", []), "uncited": report.get("uncited", []),
            "truncated": report.get("truncated", False)}


# 做什么：读取工单所属工序、工具调用和助手消息并投影为安全字段
# 入参：只读会话和已验证归属的工单
# 返回：扁平明细与工单的实际用量
def project_run(session, run):
    steps = session.scalars(select(AgentStep).filter_by(run_id=run.id, owner_id=run.owner_id).order_by(AgentStep.seq)).all()
    message = session.scalar(select(ChatMessage).filter_by(
        id=run.assistant_id, session_id=run.session_id, request_id=run.request_id, role=MessageRole.ASSISTANT,
    ))
    verify_step = next((step for step in steps if step.seq == VERIFY_SEQUENCE), None)
    references = json.loads(message.references_json) if message and message.references_json else []
    detail = {
        "run_id": run.id, "status": run.status, "degrade_reason": run.degrade_reason,
        "elapsed_ms": run.elapsed_ms, "step_count": run.step_count, "evidence_count": run.evidence_count,
        "steps": [{key: getattr(step, key) for key in STEP_FIELDS} for step in steps],
        "verify": verify_snapshot(verify_step),
        "answer_chars": len(message.content) if message else None,
        "references": compact_references(references), "model": message.model if message else None,
    }
    usage = {"prompt_tokens": run.prompt_tokens, "completion_tokens": run.completion_tokens}
    return detail, usage


# 做什么：定位本次工单，即使 SSE 未提供工单编号也尝试查询
# 入参：会话工厂、授权用户、会话、请求编号和 SSE 工单编号
# 返回：数据库权威快照及用量；找不到工单时返回两个空值
def lookup_run(sessions, owner_id, session_id, request_id, run_id):
    with sessions() as session:
        query = select(AgentRun).filter_by(owner_id=owner_id, session_id=session_id, request_id=request_id)
        run = session.scalar(query.filter_by(id=run_id)) if run_id is not None else None
        if run is None:
            run = session.scalar(query.order_by(AgentRun.id.desc()).limit(1))
        if run is not None:
            return project_run(session, run)
    return None, None
