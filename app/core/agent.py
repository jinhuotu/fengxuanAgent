"""编排记录的状态及取材、检索的约束。"""
from enum import IntEnum

MILLISECONDS_PER_SECOND = 1000
AGENT_STEP_TOTAL = 4
PIPELINE_STEP_SHARE = 2
BRIEF_SEQUENCE = 1
RETRIEVE_SEQUENCE = 2
DRAFT_SEQUENCE = 3
VERIFY_SEQUENCE = 4
BRIEF_QUESTION_LIMIT = 3
BRIEF_QUERY_LENGTH = 30
BRIEF_INPUT_LENGTH = 4000
BRIEF_DETAIL_LENGTH = 8000
PROJECT_TITLE_LENGTH = 100
PROJECT_DESCRIPTION_LENGTH = 200
TASK_LOOKBACK_DAYS = 7
TASK_LIMIT = 20
TASK_TITLE_LENGTH = 30
ARTIFACT_LOOKBACK_DAYS = 30
ARTIFACT_LIMIT = 10
ARTIFACT_TITLE_LENGTH = 100
TOOL_QUERY_SUMMARY_LENGTH = 40
DOCUMENT_SEARCH_TOOL = "search_documents"
NO_LIBRARY = "no_library"
BRIEF_INVALID = "brief_invalid"
BRIEF_UNAVAILABLE = "brief_unavailable"
RETRIEVAL_FAILED = "retrieval_failed"
EMPTY_EVIDENCE = "empty_evidence"
CITATION_OUT_OF_RANGE = "citation_out_of_range"
PIPELINE_TIMEOUT = "timeout"
FIRST_ATTEMPT = 1
DRAFT_SUCCEEDED = "起草完成：{characters} 字"
DRAFT_ARCHIVED = "起草完成：{characters} 字，已存档为成果"
DRAFT_UNARCHIVED = "起草完成：{characters} 字，未存档"
DRAFT_UNARCHIVED_NO_EVIDENCE = "起草完成：{characters} 字，未存档（本轮未命中资料）"
DRAFT_FAILED = "起草未完成"
DRAFT_INTERRUPTED = "起草中断"
STEP_INTERRUPTED = "编排中断"
VERIFY_OK = "核对完成：{} 条引用均有据"
VERIFY_MISSING = "核对完成：{} 处引用无对应资料"
VERIFY_UNCITED = "核对完成：{} 条引用有据，{} 条资料未引用"
VERIFY_MIXED = "核对完成：{} 处引用无对应资料，{} 条资料未引用"
VERIFY_NO_MARKS = "核对完成：回答未标注引用，{} 条资料未引用"
VERIFY_SKIPPED = "核对跳过：本轮没有可核对资料"
VERIFY_SKIPPED_NO_EVIDENCE = "核对跳过：本轮未命中资料"


class AgentRunKind(IntEnum):
    REPORT = 1


class AgentRole(IntEnum):
    BRIEF = 1
    RETRIEVE = 2
    DRAFT = 3
    VERIFY = 4


class AgentRunStatus(IntEnum):
    RUNNING = 1
    SUCCEEDED = 2
    DEGRADED = 3
    FAILED = 4
    INTERRUPTED = 5


class AgentStepStatus(IntEnum):
    RUNNING = 1
    SUCCEEDED = 2
    FAILED = 3
    SKIPPED = 4


STEP_EVENT_STATUS = {
    AgentStepStatus.RUNNING: "running",
    AgentStepStatus.SUCCEEDED: "ok",
    AgentStepStatus.FAILED: "failed",
    AgentStepStatus.SKIPPED: "skipped",
}
