"""通过业务 API 准备评测用语料与计划。"""
import argparse
import json
import sys
from pathlib import Path
from time import monotonic, sleep

import httpx

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.knowledge import DocumentStatus
from evals.common import (
    BASE_URL, CORPUS_FILE, EVAL_DIR, HTTP_TIMEOUT, EvalError, read_token, response_payload, timestamp,
)

BASE_ROUTE = "/knowledge-bases"
PROJECT_ROUTE = "/plan/projects"
BASE_NAME = "【评测】引用核对语料"
BASE_DESCRIPTION = "评测专用，勿删"
PROJECT_NAME = "【评测】引用核对"
PROJECT_DESCRIPTION = "本计划用于评估引用完整性核对，语料为五份文物保护修复作业规程。"
POLL_INTERVAL = 3
INDEX_TIMEOUT = 300
UPLOAD_TIMEOUT = 300
ONE_ITEM = 1


# 做什么：遍历业务接口返回的分页对象
# 入参：HTTP 客户端与分页路由
# 返回：逐条提供当前账号可见的记录
def list_items(client, route):
    page = ONE_ITEM
    while True:
        payload = response_payload(client.get(route, params={"page": page}))
        yield from payload["items"]
        if page * payload["page_size"] >= payload["total"]:
            return
        page += 1


# 做什么：沿用同名知识库，找不到时创建
# 入参：授权客户端
# 返回：知识库编号
def ensure_base(client):
    for base in list_items(client, BASE_ROUTE):
        if base["name"] == BASE_NAME:
            return base["id"]
    payload = response_payload(client.post(BASE_ROUTE, json={"name": BASE_NAME, "description": BASE_DESCRIPTION}))
    return payload["id"]


# 做什么：复用同名文档，只上传还缺的语料
# 入参：授权客户端、文档路由、语料路径
# 返回：标题到文档编号的映射
def ensure_documents(client, route, files):
    existing = {item["title"]: item["id"] for item in list_items(client, route)}
    documents = {}
    for path in files:
        title = path.stem
        if title not in existing:
            payload = response_payload(client.post(
                route, json={"title": title, "content": path.read_text(encoding="utf-8")}, timeout=UPLOAD_TIMEOUT,
            ))
            existing[title] = payload["id"]
        documents[title] = existing[title]
    return documents


# 做什么：读取单个文档的索引进度并检查等待限额
# 入参：客户端、文档路由、当前标题、其余待处理的标题和截止时间
# 返回：无；文档可检索时从待处理列表移除，失败或超时报错
def poll_document(client, document_route, title, pending, deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise EvalError("索引等待超时：" + "、".join(pending))
    try:
        status = response_payload(client.get(f"{document_route}/status", timeout=min(HTTP_TIMEOUT, remaining)))
    except httpx.TimeoutException:
        raise EvalError("读取索引状态超时：" + "、".join(pending)) from None
    if status["status"] == DocumentStatus.FAILED:
        raise EvalError(f"索引失败：{title}")
    if status["status"] == DocumentStatus.READY:
        del pending[title]


# 新手注意：状态轮询像查快递进度，同一文档收到可检索状态后便停止查询。
# 做什么：等待语料可检索，并从切片分页元数据拿到总数
# 入参：授权客户端、文档路由、标题到编号映射
# 返回：文档配置列表；索引失败或超时列出对应文档
def wait_for_index(client, route, documents):
    pending = dict(documents)
    deadline = monotonic() + INDEX_TIMEOUT
    while pending:
        for title, document_id in list(pending.items()):
            poll_document(client, f"{route}/{document_id}", title, pending, deadline)
        if pending:
            sleep(max(0, min(POLL_INTERVAL, deadline - monotonic())))
    indexed = []
    for title, document_id in documents.items():
        payload = response_payload(client.get(f"{route}/{document_id}/chunks", params={"page_size": ONE_ITEM}))
        indexed.append({"name": title, "document_id": document_id, "chunks": payload["total"]})
    return indexed


# 做什么：找到或新建评测计划，并在需要时关联语料库
# 入参：授权客户端、语料库编号
# 返回：计划编号
def ensure_project(client, base_id):
    projects = response_payload(client.get(PROJECT_ROUTE))["items"]
    project = next((item for item in projects if item["title"] == PROJECT_NAME), None)
    if project is None:
        project = response_payload(client.post(PROJECT_ROUTE, json={
            "title": PROJECT_NAME, "description": PROJECT_DESCRIPTION,
        }))
    project_id = project["id"]
    route = f"{PROJECT_ROUTE}/{project_id}/bases"
    base_ids = response_payload(client.get(route))["knowledge_base_ids"]
    if base_id not in base_ids:
        response_payload(client.put(route, json={"knowledge_base_ids": [*base_ids, base_id]}))
    return project_id


# 做什么：逐项展示 dry-run 的操作顺序和输出位置
# 入参：后端地址、语料路径列表、是否授权重建
# 返回：无；只输出到终端
def print_plan(base_url, files, force):
    print(f"[dry-run] 后端：{base_url}")
    print(f"[dry-run] 创建或复用知识库：{BASE_NAME}（{BASE_DESCRIPTION}）")
    for path in files:
        print(f"[dry-run] 按标题复用或上传：{path.stem}")
    print("[dry-run] 每 3 秒查询索引状态，最多等待 300 秒")
    print(f"[dry-run] 创建或复用计划并关联知识库：{PROJECT_NAME}")
    print(f"[dry-run] 计划说明：{PROJECT_DESCRIPTION}")
    action = "复用现有配置" if CORPUS_FILE.exists() and not force else "写入配置"
    print(f"[dry-run] {action}：{CORPUS_FILE.name}（位于 evals/）")


# 做什么：展示现有配置并处理重建选择
# 入参：已解析的命令行参数
# 返回：是否执行准备操作；默认复用现有配置
def rebuild_requested(options):
    if not CORPUS_FILE.exists():
        return True
    print(CORPUS_FILE.read_text(encoding="utf-8"))
    if options.force or options.dry_run:
        return options.force
    if sys.stdin.isatty():
        input("是否重建？默认不重建。需要重建时请用 --force。按 Enter 复用现有配置。")
    print("复用现有配置。需要重建时请传 --force。")
    return False


# 做什么：经 API 准备语料并在全部成功后落盘
# 入参：命令行参数与五份语料路径
# 返回：无；准备失败时保留原有配置
def prepare_corpus(options, files):
    if not files:
        raise EvalError("evals/corpus 下没有 Markdown 语料")
    token = read_token(options.token)
    with httpx.Client(base_url=options.base_url, headers={"Authorization": f"Bearer {token}"}, timeout=HTTP_TIMEOUT) as client:
        response_payload(client.get("/auth/me"))
        base_id = ensure_base(client)
        route = f"{BASE_ROUTE}/{base_id}/documents"
        documents = wait_for_index(client, route, ensure_documents(client, route, files))
        project_id = ensure_project(client, base_id)
    corpus = {"base_id": base_id, "project_id": project_id, "created_at": timestamp(), "documents": documents}
    staged = CORPUS_FILE.with_suffix(".json.tmp")
    staged.write_text(json.dumps(corpus, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    staged.replace(CORPUS_FILE)
    print(f"评测语料已就绪：{CORPUS_FILE}")


# 做什么：运行语料准备命令
# 入参：本进程命令行参数
# 返回：成功为 0，准备失败交给 argparse 显示安全错误
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--base-url", default=BASE_URL)
    parser.add_argument("--token")
    options = parser.parse_args()
    files = sorted((EVAL_DIR / "corpus").glob("*.md"))
    try:
        should_rebuild = rebuild_requested(options)
        if options.dry_run:
            print_plan(options.base_url, files, options.force)
        elif should_rebuild:
            prepare_corpus(options, files)
    except (EvalError, OSError) as error:
        parser.exit(1, f"{error}\n")
    except (ValueError, TypeError, KeyError) as error:
        parser.exit(1, f"后端载荷无效（{type(error).__name__}）\n")
    except httpx.HTTPError as error:
        parser.exit(1, f"后端请求失败（{type(error).__name__}）\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
