"""核对回答中的引用编号与实际送给模型的资料编号。"""
import json
import logging
import re
from collections.abc import Mapping, Sequence
from time import monotonic

from app.core.agent import (
    BRIEF_DETAIL_LENGTH, CITATION_OUT_OF_RANGE, VERIFY_MISSING, VERIFY_MIXED, VERIFY_NO_MARKS, VERIFY_OK,
    VERIFY_SEQUENCE, VERIFY_SKIPPED, VERIFY_SKIPPED_NO_EVIDENCE, VERIFY_UNCITED, AgentRole, AgentStepStatus,
)
from app.schemas.chat import PreparedTurn
from app.services.agent_pipeline import ActiveStep, PipelineEvent, PipelineOutcome, elapsed_since, step_event
from app.services.agent_runs import finish_step, start_step
from app.services.chat_history import SessionFactory

logger = logging.getLogger(__name__)
CITATION_MARK = re.compile(r"\[(\d+)\]")
CITATION_CONTEXT_LENGTH = 12
CITATION_CONTEXT_LIMIT = 20


# 新手注意：编号核对像核对目录页码，只确认标号指向本轮资料。
# 做什么：逐条核对不同的引用编号，并保留短上下文以便定位
# 入参：完整回答和真正送给模型的编号资料
# 返回：引用统计、无对应资料及未引用编号和逐条判定
def collect_verdicts(content: str, references: Sequence[Mapping]) -> dict:
    first_positions = {}
    for mark in CITATION_MARK.finditer(content):
        first_positions.setdefault(int(mark.group(1)), mark.start())
    known = {item["index"] for item in references}
    missing = [index for index in first_positions if index not in known]
    used = [index for index in first_positions if index in known]
    verdicts = []
    for index, position in first_positions.items():
        preceding_text = content[max(0, position - CITATION_CONTEXT_LENGTH):position]
        context = " ".join(preceding_text.splitlines())[:CITATION_CONTEXT_LIMIT]
        verdict = "supported" if index in known else "missing"
        verdicts.append({"index": index, "verdict": verdict, "at": context})
    return {"kind": "citation", "total": len(references), "cited": len(first_positions),
            "supported": len(used), "missing": missing, "uncited": sorted(known - set(used)), "verdicts": verdicts}


# 做什么：根据编号核对结果选择工序状态和公开摘要
# 入参：引用完整性报告
# 返回：跳过或成功状态，以及对应中文摘要
def summarize_verdicts(report: dict) -> tuple[AgentStepStatus, str]:
    total, cited = report["total"], report["cited"]
    missing, uncited = len(report["missing"]), len(report["uncited"])
    if total == 0:
        return AgentStepStatus.SKIPPED, VERIFY_SKIPPED
    if cited == 0:
        return AgentStepStatus.SUCCEEDED, VERIFY_NO_MARKS.format(total)
    if missing and uncited:
        return AgentStepStatus.SUCCEEDED, VERIFY_MIXED.format(missing, uncited)
    if missing:
        return AgentStepStatus.SUCCEEDED, VERIFY_MISSING.format(missing)
    if uncited:
        return AgentStepStatus.SUCCEEDED, VERIFY_UNCITED.format(cited, uncited)
    return AgentStepStatus.SUCCEEDED, VERIFY_OK.format(cited)


# 做什么：序列化核对报告，超长时仅截断回放中的明细
# 入参：用于计算摘要的完整报告
# 返回：符合工序长度上限的 JSON；截断时带标记且总数保留
def serialize_verdicts(report: dict) -> str:
    detail = json.dumps(report, ensure_ascii=False, separators=(",", ":"))
    if len(detail) < BRIEF_DETAIL_LENGTH:
        return detail
    # 只截断逐条判定这一大块；总数和两个编号列表保持完整，报表可直接按列表统计。
    preview = {**report, "verdicts": [], "truncated": True}
    detail = json.dumps(preview, ensure_ascii=False, separators=(",", ":"))
    # 二分找能写入完整 JSON 的最长判定前缀，避免直接裁断字符串。
    minimum, maximum = 1, len(report["verdicts"])
    while minimum <= maximum:
        preview_size = (minimum + maximum) // 2
        preview["verdicts"] = report["verdicts"][:preview_size]
        candidate = json.dumps(preview, ensure_ascii=False, separators=(",", ":"))
        if len(candidate) < BRIEF_DETAIL_LENGTH:
            detail = candidate
            minimum = preview_size + 1
        else:
            maximum = preview_size - 1
    return detail


# 做什么：把越界编号翻译成工单降级原因
# 入参：引用完整性报告
# 返回：有编号对不上资料时返回降级原因，否则 None
def citation_degrade_reason(report: dict) -> str | None:
    # 新手注意：越界编号是硬失败，不能只在摘要里提一句就跟成功一起收尾。
    return CITATION_OUT_OF_RANGE if report["missing"] else None


# 做什么：登记核对，零命中且只有成果引用时跳过，返回已写入的工序事件
# 入参：会话工厂、对话轮次、工单交接、回答正文与实际编号资料
# 返回：已产生的事件；异常仅记安全告警，不阻断工单收尾
def run_verification(
    sessions: SessionFactory, turn: PreparedTurn, outcome: PipelineOutcome, content: str,
    references: Sequence[Mapping],
) -> list[PipelineEvent]:
    events = []
    try:
        started_at = monotonic()
        step_id = start_step(sessions, outcome.run_id, turn.user_id, VERIFY_SEQUENCE, AgentRole.VERIFY)
        step = ActiveStep(step_id, VERIFY_SEQUENCE, AgentRole.VERIFY, started_at)
        events.append(("agent_step", step_event(outcome.run_id, step, AgentStepStatus.RUNNING)))
        if outcome.evidence_count == 0 and references:
            report = None
            status, summary = AgentStepStatus.SKIPPED, VERIFY_SKIPPED_NO_EVIDENCE
        else:
            report = collect_verdicts(content, references)
            status, summary = summarize_verdicts(report)
        # 取材原因优先保留；越界只补空位，工单收尾时按降级处理。
        if report is not None and outcome.reason is None:
            outcome.reason = citation_degrade_reason(report)
        detail = serialize_verdicts(report) if report is not None else None
        elapsed_ms = elapsed_since(started_at)
        if finish_step(sessions, step_id, status, summary, detail, elapsed_ms, artifact_id=None):
            payload = step_event(outcome.run_id, step, status)
            payload.update(summary=summary, elapsed_ms=elapsed_ms)
            events.append(("agent_step", payload))
    except Exception as error:
        logger.warning("核对工序写入失败 | run_id=%s | owner_id=%s | error_type=%s",
                       outcome.run_id, turn.user_id, type(error).__name__)
    return events
