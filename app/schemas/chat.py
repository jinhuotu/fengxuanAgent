"""对话接口和服务之间交换的明确结构。"""
from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, model_serializer, model_validator

from app.core.chat import CHAT_DEFAULT_PAGE_SIZE, CHAT_INPUT_LENGTH, CHAT_MAX_PAGE_SIZE, ReferenceSource


class ChatPageQuery(BaseModel):
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=CHAT_DEFAULT_PAGE_SIZE, ge=1, le=CHAT_MAX_PAGE_SIZE)


class ChatSendRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    request_id: UUID
    content: str = Field(min_length=1, max_length=CHAT_INPUT_LENGTH)
    retry_of_request_id: UUID | None = None


class ChatSessionKnowledgeBaseUpdate(BaseModel):
    knowledge_base_id: int | None


class ChatSessionPlanProjectUpdate(BaseModel):
    """选择一个计划，或解除会话的计划选择。"""

    project_id: int | None


class ChatSessionItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    title: str
    created_at: datetime
    updated_at: datetime
    history_version: int
    active_request_id: str | None
    generation_expires_at: datetime | None
    knowledge_base_id: int | None = None
    plan_project_id: int | None = None


class ChatMessageReference(BaseModel):
    index: int
    chunk_id: int
    document_id: int | None
    heading_path: str
    char_start: int
    char_end: int
    score: float = Field(allow_inf_nan=False)
    source_kind: ReferenceSource = ReferenceSource.DOCUMENT
    artifact_id: int | None = None

    # 做什么：校验引用类别与其来源编号一致
    # 入参：经字段解析后的引用
    # 返回：来源一致时返回引用，否则抛校验异常
    @model_validator(mode="after")
    def validate_source(self) -> Self:
        if self.source_kind == ReferenceSource.DOCUMENT:
            valid = self.document_id is not None and self.artifact_id is None
        else:
            valid = self.artifact_id is not None and self.document_id is None
        if not valid:
            raise ValueError("引用类别与来源编号不一致")
        return self

    # 做什么：保持升级前引用快照的字段形状
    # 入参：Pydantic 内置序列化函数
    # 返回：新快照含来源字段，旧快照保持原字段
    @model_serializer(mode="wrap")
    def serialize_source(self, serialize: SerializerFunctionWrapHandler) -> dict:
        fields = serialize(self)
        for field_name in ("source_kind", "artifact_id"):
            if field_name not in self.model_fields_set:
                fields.pop(field_name, None)
        return fields


class ChatMessageItem(BaseModel):
    id: int
    request_id: str
    role: Literal["user", "assistant"]
    content: str
    status: Literal["generating", "completed", "failed", "interrupted"]
    model: str | None
    finish_reason: str | None
    error_code: str | None
    created_at: datetime
    references: list[ChatMessageReference] = Field(default_factory=list)
    agent_run_id: int | None = None


class PreparedTurn(BaseModel):
    user_id: int
    session_id: int
    request_id: str
    assistant_id: int
    history_version: int
    content: str
    knowledge_base_id: int | None = None
    plan_project_id: int | None = None


class ChatRequestResult(BaseModel):
    request_id: str
    question: ChatMessageItem
    answer: ChatMessageItem
    session_busy: bool
    can_retry: bool
    history_version: int
    active_request_id: str | None


class ContextMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1)


class ContextCandidates(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    messages: list[ContextMessage]
    history_truncated: bool
    latest_round_omitted: bool


class ContextPlan(BaseModel):
    messages: list[ContextMessage]
    history_truncated: bool
    latest_round_omitted: bool
    estimated_input_tokens: int
    input_token_budget: int
    reference_block: str = ""
    reference_bytes: int = 0
    work_context: str = ""


class TurnResult(BaseModel):
    content: str = ""
    status: int
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    finish_reason: str | None = None
    error_code: str | None = None
    references: list[dict] = Field(default_factory=list)


class ChatDeleteResult(BaseModel):
    session_id: int
    deleted_messages: int


class ChatClearResult(BaseModel):
    deleted_sessions: int
    deleted_messages: int

