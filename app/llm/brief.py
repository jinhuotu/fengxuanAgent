"""把取材模型的流收齐，再校验机器可读的子问题。"""
import asyncio
import json
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path

import httpx

from app.core.agent import BRIEF_DETAIL_LENGTH, BRIEF_QUERY_LENGTH, BRIEF_QUESTION_LIMIT, MILLISECONDS_PER_SECOND
from app.core.chat_errors import ModelUnavailableError
from app.core.config import get_settings
from app.llm.client import ModelUsage, SUPPORTED_FINISH_REASONS, model_payload, open_model_stream, read_model_chunks
from app.llm.tokens import ensure_request_budget

BRIEF_PROMPT = Path(__file__).with_name("prompts").joinpath("brief.txt").read_text(encoding="utf-8").strip()
JSON_FENCE = "```"
JSON_LANGUAGE = "json"


class BriefInvalidError(ValueError):
    """取材响应不符合子问题格式。"""


@dataclass(frozen=True)
class BriefResult:
    questions: list[dict[str, str]]
    usage: ModelUsage | None = None


# 做什么：用统一的布局拼接模型输入，预算计算也复用这份布局
# 入参：计划标题、说明、任务摘要、成果标题和用户问题
# 返回：单条模型用户消息的内容
def format_brief_input(
    plan_title: str, plan_description: str, tasks: list[str], artifacts: list[str], question: str,
) -> str:
    task_lines = "\n".join(tasks)
    artifact_lines = "\n".join(artifacts)
    return (f"计划：{plan_title}\n说明：{plan_description}\n近况任务：\n{task_lines}"
            f"\n近期成果：\n{artifact_lines}\n用户问题：\n{question}")


# 做什么：提取允许的 JSON 围栏内容并校验每个子问题
# 入参：模型返回的完整文本和允许的最大条数
# 返回：校验并裁剪后的子问题列表；不合法时抛 BriefInvalidError
def parse_brief(text: str, maximum: int) -> list[dict[str, str]]:
    text = text.strip()
    if text.startswith(JSON_FENCE) and text.endswith(JSON_FENCE):
        text = text[len(JSON_FENCE):-len(JSON_FENCE)].strip()
        text = text.removeprefix(JSON_LANGUAGE).strip()
    try:
        questions = json.loads(text)
    except (ValueError, RecursionError) as error:
        raise BriefInvalidError() from error
    if not isinstance(questions, list) or not 1 <= len(questions) <= maximum:
        raise BriefInvalidError()
    valid_questions = [validate_question(question) for question in questions]
    if len(json.dumps(valid_questions, ensure_ascii=False)) > BRIEF_DETAIL_LENGTH:
        raise BriefInvalidError()
    return valid_questions


# 做什么：校验单条子问题，并只保留约定的两个字段
# 入参：从 JSON 解码出的单条产物
# 返回：去空白的问句和限长检索词；类型错误或空字符串抛 BriefInvalidError
def validate_question(question: object) -> dict[str, str]:
    if not isinstance(question, dict):
        raise BriefInvalidError()
    question_text = question.get("question")
    query_text = question.get("query")
    if not isinstance(question_text, str) or not isinstance(query_text, str):
        raise BriefInvalidError()
    if not question_text.strip() or not query_text.strip():
        raise BriefInvalidError()
    # 转义的孤立代理字符虽然能通过 JSON 解码，却无法写入 UTF-8 数据库。
    if not all(part.isprintable() or part.isspace() for part in question_text + query_text):
        raise BriefInvalidError()
    return {"question": question_text.strip(), "query": query_text.strip()[:BRIEF_QUERY_LENGTH]}


# 做什么：在同一模型客户端内等待取材响应，只在结束后解析
# 入参：经过编排层限长的计划、任务、成果和用户问题
# 返回：校验后的子问题与模型用量；超时或模型异常交给编排层降级
async def request_brief(
    plan_title: str, plan_description: str, tasks: list[str], artifacts: list[str], question: str,
) -> BriefResult:
    settings = get_settings()
    if not settings.llm_api_key.get_secret_value():
        raise ModelUnavailableError()
    user_text = format_brief_input(plan_title, plan_description, tasks, artifacts, question)
    ensure_request_budget(BRIEF_PROMPT, [], user_text)
    payload = model_payload([], "")
    payload["messages"] = [{"role": "system", "content": BRIEF_PROMPT}, {"role": "user", "content": user_text}]
    timeout_seconds = settings.agent_brief_timeout_ms / MILLISECONDS_PER_SECOND
    async with asyncio.timeout(timeout_seconds), httpx.AsyncClient(timeout=timeout_seconds, trust_env=False) as client:
        response = await open_model_stream(client, payload)
        try:
            text, usage = await read_brief_response(response)
        finally:
            await response.aclose()
    return BriefResult(parse_brief(text, min(settings.agent_brief_max_questions, BRIEF_QUESTION_LIMIT)), usage)


# 做什么：积累有界输出，保留末尾的模型用量
# 入参：模型客户端打开的 SSE 响应
# 返回：完整取材文本及可选用量；超长或异常结束抛 BriefInvalidError
async def read_brief_response(response: httpx.Response) -> tuple[str, ModelUsage | None]:
    text = ""
    usage = None
    async with aclosing(read_model_chunks(response)) as chunks:
        async for chunk in chunks:
            if chunk.usage is not None:
                usage = chunk.usage
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            if choice.finish_reason is not None and choice.finish_reason not in SUPPORTED_FINISH_REASONS:
                raise BriefInvalidError()
            text += choice.delta.content or ""
            if len(text) > BRIEF_DETAIL_LENGTH:
                raise BriefInvalidError()
    return text, usage
