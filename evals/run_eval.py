"""串行执行批次评测，增量保存可用于复核的精简明细。"""
import argparse
import asyncio
import json
import sys
from pathlib import Path
from time import monotonic
from uuid import uuid4

import httpx
from sqlalchemy.exc import SQLAlchemyError

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.agent import AgentRunStatus
from evals.common import (
    BASE_URL, CORPUS_FILE, EVAL_DIR, HTTP_TIMEOUT, RUN_DIR, USAGE_DIR, EvalError, append_row,
    batch_id, read_rows, read_token, response_payload, timestamp,
)
from evals.eval_capture import StreamCapture, capture_answer, lookup_run, open_read_sessions

DEFAULT_REPEAT = 3
ATTEMPT_INTERVAL = 0.5
EXPECTATIONS = frozenset(("citations", "empty_evidence", "open"))


# 做什么：验证重复次数和题数上限
# 入参：命令行文本
# 返回：正整数；不合法时由 argparse 拒绝
def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("必须为正整数")
    return number


# 做什么：读题、校验并应用题号和题数过滤
# 入参：命令行参数
# 返回：沿用题库顺序的待评测题目列表
def select_cases(options):
    cases = read_rows(options.cases)
    seen = set()
    for number, case in enumerate(cases, start=1):
        if not case.get("case_id") or not case.get("question") or case.get("expect") not in EXPECTATIONS:
            raise EvalError(f"题库第 {number} 条缺少题号或问题，或期望类型无效")
        if case.get("project_ref") != "eval" or case["case_id"] in seen:
            raise EvalError(f"题库第 {number} 条的计划引用无效或题号重复")
        seen.add(case["case_id"])
    selected = [case for case in cases if options.only is None or case["case_id"] == options.only]
    if not selected:
        raise EvalError("没有匹配的评测题")
    return selected[:options.limit]


# 做什么：从已有明细确定仍需执行的题次
# 入参：命令行参数、题目列表、批次文件路径
# 返回：待执行的（题目，重复编号），按题目与重复编号递增
def scheduled_attempts(options, cases, path):
    rows = read_rows(path) if path.exists() and not options.force else []
    complete = {(row["case_id"], row["repeat"]) for row in rows}
    attempts = []
    for case in cases:
        attempts.extend((case, repeat) for repeat in range(1, options.repeat + 1)
                        if (case["case_id"], repeat) not in complete)
    return attempts


# 做什么：建立独立会话、切换计划，然后发问
# 入参：授权客户端、目标计划、题目及本次唯一请求编号
# 返回：会话编号和流快照；建会话或选计划失败时也保留安全错误
async def start_attempt(client, project_id, question, request_id):
    session_id = None
    try:
        session_id = response_payload(await client.post("/chat/sessions"))["id"]
        selection = await client.put(f"/chat/sessions/{session_id}/plan-project", json={"project_id": project_id})
        response_payload(selection)
    except (EvalError, httpx.HTTPError) as error:
        return session_id, StreamCapture(error=f"session_setup_{type(error).__name__}")
    return session_id, await capture_answer(client, session_id, request_id, question)


# 做什么：以数据库快照为准组装一次明细，并保留流错误
# 入参：批次题次元数据、授权用户、会话工厂和 SSE 快照
# 返回：规定字段的 JSONL 对象与单独的令牌用量
def finish_attempt(row, owner_id, sessions, capture):
    detail, usage = None, None
    read_error = None
    if row["session_id"] is not None:
        try:
            detail, usage = lookup_run(sessions, owner_id, row["session_id"], row["request_id"], capture.run_id)
        except (SQLAlchemyError, ValueError, TypeError, KeyError, AttributeError) as error:
            read_error = f"snapshot_{type(error).__name__}"
    if detail is None:
        detail = {
            "run_id": capture.run_id, "status": None, "degrade_reason": None, "elapsed_ms": None,
            "step_count": None, "evidence_count": None, "steps": [], "verify": None,
            "answer_chars": capture.answer_chars, "references": capture.references, "model": None,
        }
        read_error = read_error or ("run_not_found" if row["session_id"] is not None else None)
    errors = [error for error in (capture.error, read_error) if error]
    return {**row, **detail, "checked_at": timestamp(), "stream_error": " | ".join(errors) or None}, usage


# 做什么：发起一次独立问答并收集可落盘的快照
# 入参：客户端、用户与计划编号、会话工厂、批次与题次信息
# 返回：规范明细和可选用量
async def perform_attempt(client, owner_id, project_id, sessions, batch, case, repeat):
    request_id = str(uuid4())
    session_id, capture = await start_attempt(client, project_id, case["question"], request_id)
    pending = {"batch_id": batch, "case_id": case["case_id"], "repeat": repeat,
               "expect": case["expect"], "session_id": session_id, "request_id": request_id}
    row, usage = finish_attempt(pending, owner_id, sessions, capture)
    return row, ({"request_id": request_id, **usage} if usage is not None else None)


# 做什么：逐条执行新会话，及时保存到同一批次
# 入参：授权客户端、用户及配置、待跑题次和批次明细文件路径
# 返回：本次执行的各状态计数；中断前已经落盘的行可以续跑
async def write_attempts(client, owner_id, batch, attempts, path):
    projects = {"eval": json.loads(CORPUS_FILE.read_text(encoding="utf-8"))["project_id"]}
    sessions = open_read_sessions()
    counts = {}
    USAGE_DIR.mkdir(parents=True, exist_ok=True)
    usage_path = USAGE_DIR / path.name
    with path.open("a", encoding="utf-8") as detail_output, usage_path.open("a", encoding="utf-8") as usage_output:
        for number, (case, repeat) in enumerate(attempts):
            await pause_before_attempt(number)
            row, usage = await perform_attempt(client, owner_id, projects[case["project_ref"]], sessions, batch, case, repeat)
            save_usage(usage_output, usage)
            append_row(detail_output, row)
            status = row["status"]
            counts[status] = counts.get(status, 0) + 1
    return counts


# 做什么：在相邻两次评测之间停顿
# 入参：本次执行从零开始的顺序编号
# 返回：无；第一条直接开始
async def pause_before_attempt(number):
    if number:
        await asyncio.sleep(ATTEMPT_INTERVAL)


# 做什么：只追加已找到工单的令牌记录
# 入参：独立用量文件和可选的用量明细
# 返回：无；有用量明细时立即刷新文件
def save_usage(output, usage):
    if usage is not None:
        append_row(output, usage)


# 做什么：验证账号并执行待跑题次
# 入参：连接选项、令牌、题次列表与明细路径
# 返回：本次各状态计数
async def execute_batch(options, token, attempts, path):
    async with httpx.AsyncClient(base_url=options.base_url, headers={"Authorization": f"Bearer {token}"},
                                 timeout=HTTP_TIMEOUT) as client:
        user = response_payload(await client.get("/auth/me"))
        return await write_attempts(client, user["id"], options.batch_id, attempts, path)


# 做什么：连接现有后端并打印本次执行概要
# 入参：命令行参数
# 返回：无；没有待执行题次时跳过联网
def run_batch(options):
    started = monotonic()
    path = RUN_DIR / f"{options.batch_id}.jsonl"
    attempts = scheduled_attempts(options, select_cases(options), path)
    counts = {}
    if attempts:
        token = read_token(options.token)
        if not CORPUS_FILE.is_file():
            raise EvalError("缺少 evals/corpus.json，请先运行 setup_corpus.py")
        counts = asyncio.run(execute_batch(options, token, attempts, path))
    status_labels = {AgentRunStatus.SUCCEEDED: "成功", AgentRunStatus.DEGRADED: "降级",
                     AgentRunStatus.FAILED: "失败", AgentRunStatus.INTERRUPTED: "中断"}
    totals = [f"{label} {counts.get(status, 0)}" for status, label in status_labels.items()]
    unfinished = sum(count for status, count in counts.items() if status not in status_labels)
    print(f"执行 {len(attempts)} 条，{' / '.join(totals)}，其他或未取得终态 {unfinished}，耗时 {monotonic() - started:.2f} 秒")
    print(f"明细文件：{path}")
    if attempts:
        print(f"用量文件：{USAGE_DIR / path.name}")


# 做什么：解析跑批参数并启动串行执行
# 入参：本进程命令行参数
# 返回：成功为 0，失败时退出并给出安全错误
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-id", type=batch_id, required=True)
    parser.add_argument("--repeat", type=positive_int, default=DEFAULT_REPEAT)
    parser.add_argument("--base-url", default=BASE_URL)
    parser.add_argument("--token")
    parser.add_argument("--cases", type=Path, default=EVAL_DIR / "cases.jsonl")
    parser.add_argument("--only")
    parser.add_argument("--limit", type=positive_int)
    parser.add_argument("--force", action="store_true")
    try:
        run_batch(parser.parse_args())
    except (EvalError, OSError) as error:
        parser.exit(1, f"{error}\n")
    except (httpx.HTTPError, ValueError, KeyError) as error:
        parser.exit(1, f"跑批失败（{type(error).__name__}）\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
