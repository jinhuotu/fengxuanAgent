"""编排工单、工序与工具调用的存储结构。"""
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Index, Integer, SmallInteger, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.orm import Mapped, mapped_column

from app.core.agent import PROJECT_TITLE_LENGTH
from app.db.base import Base
from app.models.chat import IDENTIFIER_TYPE

STATUS_TYPE = SmallInteger().with_variant(Integer, "sqlite")
DETAIL_TYPE = Text().with_variant(MEDIUMTEXT, "mysql")


class AgentRun(Base):
    __tablename__ = "agent_runs"
    __table_args__ = (
        Index("idx_agent_runs_owner", "owner_id", "id"),
        Index("idx_agent_runs_request", "session_id", "request_id"),
        {"comment": "智能体工单：记录单轮编排的范围、状态和用量"},
    )

    id: Mapped[int] = mapped_column(IDENTIFIER_TYPE, primary_key=True, autoincrement=True, comment="工单编号，自增")
    owner_id: Mapped[int] = mapped_column(BigInteger, comment="归属用户编号")
    session_id: Mapped[int] = mapped_column(BigInteger, comment="所属对话会话编号")
    request_id: Mapped[str] = mapped_column(String(36), comment="与对话一致的客户端请求编号")
    assistant_id: Mapped[int] = mapped_column(BigInteger, comment="当轮助手消息编号")
    kind: Mapped[int] = mapped_column(STATUS_TYPE, comment="工单类型，一表示按计划汇报")
    project_id: Mapped[int | None] = mapped_column(BigInteger, comment="针对的计划编号")
    project_title: Mapped[str] = mapped_column(String(PROJECT_TITLE_LENGTH), comment="编排开始时的计划标题快照")
    scope_bases: Mapped[str] = mapped_column(DETAIL_TYPE, comment="生效知识库编号的 JSON 数组文本")
    status: Mapped[int] = mapped_column(STATUS_TYPE, comment="工单状态：一运行、二成功、三降级、四失败、五中断")
    degrade_reason: Mapped[str | None] = mapped_column(String(64), comment="安全的降级原因标识")
    step_count: Mapped[int] = mapped_column(Integer, server_default="0", comment="已经建立的工序数")
    evidence_count: Mapped[int] = mapped_column(Integer, server_default="0", comment="去重和限量后的证据条数")
    elapsed_ms: Mapped[int | None] = mapped_column(Integer, comment="编排总耗时，单位毫秒")
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, comment="取材模型输入令牌数")
    completion_tokens: Mapped[int | None] = mapped_column(Integer, comment="取材模型输出令牌数")
    error_code: Mapped[int | None] = mapped_column(Integer, comment="内部错误编号，不对外公开")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), comment="工单创建时间")
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), comment="工单更新时间")


class AgentStep(Base):
    __tablename__ = "agent_steps"
    __table_args__ = (
        UniqueConstraint("run_id", "seq", name="uk_agent_steps_run"),
        Index("idx_agent_steps_owner", "owner_id", "run_id"),
        {"comment": "智能体工序：记录工单中的有序步骤、摘要和结构化产物"},
    )

    id: Mapped[int] = mapped_column(IDENTIFIER_TYPE, primary_key=True, autoincrement=True, comment="工序编号，自增")
    run_id: Mapped[int] = mapped_column(BigInteger, comment="所属工单编号")
    owner_id: Mapped[int] = mapped_column(BigInteger, comment="归属用户编号")
    seq: Mapped[int] = mapped_column(STATUS_TYPE, comment="工序顺序，从一开始")
    role: Mapped[int] = mapped_column(STATUS_TYPE, comment="工序角色：一取材、二查资料、三起草、四校对")
    status: Mapped[int] = mapped_column(STATUS_TYPE, comment="工序状态：一运行、二成功、三失败、四跳过")
    attempt: Mapped[int] = mapped_column(STATUS_TYPE, server_default="1", comment="尝试次数，从一开始")
    summary: Mapped[str | None] = mapped_column(String(500), comment="面向用户的简短摘要，无资料正文")
    detail: Mapped[str | None] = mapped_column(DETAIL_TYPE, comment="结构化产物的 JSON 文本，最多八千字符")
    artifact_id: Mapped[int | None] = mapped_column(BigInteger, comment="自动存档的成果编号，无成果为空")
    elapsed_ms: Mapped[int | None] = mapped_column(Integer, comment="工序耗时，单位毫秒")
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, comment="工序模型输入令牌数")
    completion_tokens: Mapped[int | None] = mapped_column(Integer, comment="工序模型输出令牌数")
    error_code: Mapped[int | None] = mapped_column(Integer, comment="内部错误编号，不对外公开")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), comment="工序创建时间")
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), comment="工序更新时间")


class AgentToolCall(Base):
    __tablename__ = "agent_tool_calls"
    __table_args__ = (
        Index("idx_agent_tool_calls_step", "step_id"),
        Index("idx_agent_tool_calls_owner", "owner_id", "id"),
        {"comment": "智能体工具调用：记录工序的检索范围、命中数和耗时"},
    )

    id: Mapped[int] = mapped_column(IDENTIFIER_TYPE, primary_key=True, autoincrement=True, comment="工具调用编号，自增")
    run_id: Mapped[int] = mapped_column(BigInteger, comment="所属工单编号")
    step_id: Mapped[int] = mapped_column(BigInteger, comment="所属工序编号")
    owner_id: Mapped[int] = mapped_column(BigInteger, comment="归属用户编号")
    name: Mapped[str] = mapped_column(String(32), comment="调用的工具名称")
    params: Mapped[str] = mapped_column(String(500), comment="库编号范围和截断过的检索词摘要")
    result_count: Mapped[int] = mapped_column(Integer, comment="此次调用返回的结果数")
    elapsed_ms: Mapped[int] = mapped_column(Integer, comment="此次调用耗时，单位毫秒")
    status: Mapped[int] = mapped_column(STATUS_TYPE, comment="调用状态，沿用工序状态编号")
    error_code: Mapped[int | None] = mapped_column(Integer, comment="内部错误编号，不对外公开")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), comment="调用记录创建时间")
