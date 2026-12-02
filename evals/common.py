"""评测脚本共用的文件路径、时间和 HTTP 请求。"""
import argparse
import json
import os
import re
from pathlib import Path, PureWindowsPath

EVAL_DIR = Path(__file__).resolve().parent
CORPUS_FILE = EVAL_DIR / "corpus.json"
RUN_DIR = EVAL_DIR / "runs"
USAGE_DIR = RUN_DIR / "usage"
REPORT_DIR = EVAL_DIR / "reports"
BASE_URL = "http://127.0.0.1:8081"
HTTP_TIMEOUT = 15
BATCH_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


class EvalError(Exception):
    """可以直接向使用者显示的评测错误。"""


# 做什么：校验批次编号能安全用作文件名
# 入参：命令行批次编号
# 返回：原编号；不合法时抛出 argparse 参数错误
def batch_id(value):
    if not BATCH_PATTERN.fullmatch(value) or PureWindowsPath(f"{value}.jsonl").is_reserved():
        raise argparse.ArgumentTypeError("批次编号只允许字母、数字、点、下划线和连字符，并以字母或数字开头")
    return value


# 做什么：读取使用者提供的评测凭证
# 入参：命令行选项，可为空
# 返回：凭证；缺失时抛出不含敏感信息的错误
def read_token(option):
    token = option or os.getenv("FX_EVAL_TOKEN")
    if not token:
        raise EvalError("缺少 --token 或 FX_EVAL_TOKEN")
    return token


# 做什么：将项目约定的北京时间格式化为评测时间戳
# 入参：无
# 返回：精确到秒的 ISO 时间字符串
def timestamp():
    from app.services.chat_history import current_chat_time

    return current_chat_time().isoformat(timespec="seconds")


# 做什么：解析 JSONL 中的一行对象
# 入参：文件路径、行号和正文
# 返回：JSON 对象；解析失败时只显示文件名和行号
def parse_row(path, number, line):
    try:
        row = json.loads(line)
    except ValueError:
        row = None
    if not isinstance(row, dict):
        raise EvalError(f"{path.name} 第 {number} 行不是 JSON 对象")
    return row


# 做什么：读取 JSONL 批次或题库
# 入参：文件路径
# 返回：按文件顺序排列的对象列表；无效内容报出行号
def read_rows(path):
    with path.open(encoding="utf-8") as source:
        return [parse_row(path, number, line) for number, line in enumerate(source, start=1) if line.strip()]


# 做什么：追加一条明细并立即刷新文件缓冲
# 入参：打开的 JSONL 文件、可序列化对象
# 返回：无；磁盘异常交由调用方处理
def append_row(destination, row):
    destination.write(json.dumps(row, ensure_ascii=False) + "\n")
    destination.flush()


# 做什么：解析统一 API 响应
# 入参：HTTP 响应对象
# 返回：业务载荷；失败时只显示安全状态码
def response_payload(response):
    response.raise_for_status()
    try:
        envelope = response.json()
        if envelope["code"] == 0:
            return envelope["data"]
    except (ValueError, TypeError, KeyError):
        raise EvalError("后端响应格式错误") from None
    raise EvalError("后端返回业务错误")
